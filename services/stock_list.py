# -*- coding: utf-8 -*-
"""
全 A 股清单服务：启动时从东财拉取（含代码/中文名/拼音首字母）→ 本地 JSON → 搜索匹配。
- 全 A 股约 5549 条（含沪深主板/创业板/科创板/北交所）
- 拼音首字母：预计算存本地（避免搜索时计算 5k+ 次）
- 启动策略：本地 JSON 不存在或 >24h → 后台拉取一次（不阻塞首屏）

数据源降级链（2026-12-01 加固）：
    东财 clist（主通道）→ 新浪 Market_Center.getHQNodeData（降级通道）
    两个在线源都失败时，**过期本地清单兜底**（stale-while-revalidate）：
    股票清单变化极少（仅 IPO/退市/更名），旧清单远比空结果强；
    使用过期数据时日志 INFO 标注天数，后台异步刷新。

单页失败处理：RemoteDisconnected / 403 属瞬时抖动，每页重试 _PAGE_RETRIES 次
（退避 _PAGE_RETRY_BACKOFF），全部失败才放弃该页并中止当前通道。
"""
import json
import logging
import os
import threading
import time
from typing import Optional

import config
from sources.base import http_get

LOG = logging.getLogger(__name__)

DATA_DIR = os.path.join(config.DATA_DIR if hasattr(config, "DATA_DIR") else "data", "")
STOCK_LIST_FILE = os.path.join(DATA_DIR, "stock_list.json")
STOCK_LIST_TTL = 86400  # 24h

_FIELDS = "f12,f14"  # 代码 + 中文名
_MKT_FILTERS = (
    "m:0+t:6,m:0+t:13,m:0+t:80,"  # 深主板/创业板/北交所
    "m:1+t:2,m:1+t:23,m:1+t:14"  # 沪主板/科创板/北交所
)
_EM_BASE_URL = "https://push2delay.eastmoney.com/api/qt/clist/get"
_EM_HEADERS = {"Referer": "https://quote.eastmoney.com/", "User-Agent": config.USER_AGENT}
_PAGE_SIZE = 100
_PAGES_NEEDED = 60  # 东财硬限制每页 ~100 条，全 A 股 5549 条需要 ~56 页

# 新浪降级通道（与 tanghulu-web/server/fallback.mjs 的 sinaUniverse 同源同参数，已实战验证）
_SINA_BASE_URL = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                  "Market_Center.getHQNodeData")
_SINA_NODE = "hs_a"  # 沪深京 A 股全量
_SINA_HEADERS = {"Referer": "https://finance.sina.com.cn/", "User-Agent": config.USER_AGENT}
# 清单分页的页级重试：瞬时断连（RemoteDisconnected）重试 2 次通常即可恢复
_PAGE_RETRIES = 2
_PAGE_RETRY_BACKOFF = (0.5, 1.0)  # 指数退避前缀（s）
# 预热/刷新失败后的延时重试（s）：只重试一次，防无限循环放大请求量
_WARMUP_RETRY_DELAY = 60.0
# 拉不到总数时的清单条数硬顶（全 A 股 ~5549 条）
_LIST_HARD_CAP = 5500


def _to_pinyin_abbr(name: str) -> str:
    """中文名 → 拼音首字母（'中微公司' → 'zwgs'）。去非中文字符。"""
    if not name or any(ord(c) < 0x4E00 or ord(c) > 0x9FA5 for c in name):
        return ""
    try:
        from pypinyin import lazy_pinyin
        return "".join(s[0] for s in lazy_pinyin(name) if s and s[0].isalpha()).lower()
    except Exception:
        return ""


def _to_em_prefix(code: str, name: str) -> str:
    """6位代码 → sh/sz/bj 前缀（按 code 首位或名称含 ST/BJ 区分）。"""
    if code.startswith("6") or code.startswith("9"):
        return "sh" + code
    if code.startswith("0") or code.startswith("3"):
        return "sz" + code
    if code.startswith("4") or code.startswith("8"):
        return "bj" + code
    return "sh" + code


def _fetch_page_with_retry(url: str, headers: dict, params: Optional[dict],
                           limiter_name: str, rate: float):
    """单页 GET + 瞬时抖动重试。返回 requests.Response；全失败抛最后一次异常。"""
    last_err: Optional[Exception] = None
    for attempt in range(_PAGE_RETRIES + 1):
        try:
            return http_get(url, headers, params=params,
                            limiter_name=limiter_name, rate=rate)
        except Exception as e:  # noqa: BLE001 —— 瞬时网络错误按重试处理
            last_err = e
            if attempt < _PAGE_RETRIES:
                backoff = (_PAGE_RETRY_BACKOFF[attempt]
                           if attempt < len(_PAGE_RETRY_BACKOFF)
                           else _PAGE_RETRY_BACKOFF[-1])
                LOG.warning("stock_list 页请求失败(第%d次), %.1fs 后重试: %s",
                            attempt + 1, backoff, e)
                time.sleep(backoff)
    raise last_err  # type: ignore[misc] —— 全部重试失败，交由调用方决定降级


def _append_items(out: list, raw_items: list) -> int:
    """把上游行规范化（code/name/pinyin）追加进 out，返回本页有效条数。"""
    n = 0
    for it in raw_items:
        code = (it.get("code") or "").strip()
        name = (it.get("name") or "").strip()
        if not code or not name:
            continue
        out.append({"code": _to_em_prefix(code, name), "name": name,
                    "pinyin": _to_pinyin_abbr(name)})
        n += 1
    return n


def _fetch_all_stocks_em(limit_pages: int) -> list:
    """从东财 clist 拉全 A 股（分页）。"""
    out = []
    for pn in range(1, limit_pages + 1):
        params = {"pn": pn, "pz": _PAGE_SIZE, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                  "fid": "f12", "fs": _MKT_FILTERS, "fields": _FIELDS}  # fid=f12 按代码升序，覆盖所有股票不漏
        try:
            r = _fetch_page_with_retry(_EM_BASE_URL, _EM_HEADERS, params,
                                       limiter_name="eastmoney", rate=config.RATE_LIMIT_EM)
            j = r.json()
            data = j.get("data") or {}
            page_items = data.get("diff", []) or []
            if not page_items:
                LOG.info("stock_list[em] 拉取 pn=%d 空，停止", pn)
                break
            _append_items(out, page_items)
            total = data.get("total") or 0
            LOG.info("stock_list[em] 拉取 pn=%d, 已收 %d/%d", pn, len(out), total)
            if len(out) >= total or len(out) >= _LIST_HARD_CAP:
                break
            time.sleep(0.1)  # 限流保护
        except Exception as e:
            LOG.warning("stock_list[em] 拉取 pn=%d 失败: %s", pn, e)
            break
    return out


def _fetch_all_stocks_sina(limit_pages: int) -> list:
    """从新浪 Market_Center 拉沪深京 A 股清单（降级通道）。

    新浪 symbol 形如 sh600519/sz000001/bj430047，直接就是带前缀的 code；
    name/拼音与东财通道同构，产出结构完全一致，上层无需区分来源。
    """
    out = []
    for pn in range(1, limit_pages + 1):
        params = {"page": pn, "num": _PAGE_SIZE, "sort": "symbol", "asc": 1,
                  "node": _SINA_NODE}
        try:
            r = _fetch_page_with_retry(_SINA_BASE_URL, _SINA_HEADERS, params,
                                       limiter_name="sina", rate=config.RATE_LIMIT_SINA)
            rows = r.json()
            # json_v2.php 对异常返回 null / dict，而不是数组 —— 如实按失败处理
            if not isinstance(rows, list) or not rows:
                LOG.info("stock_list[sina] 拉取 pn=%d 空，停止", pn)
                break
            _append_items(out, rows)
            LOG.info("stock_list[sina] 拉取 pn=%d, 已收 %d", pn, len(out))
            if len(out) >= _LIST_HARD_CAP:
                break
            time.sleep(0.15)  # 新浪限流更敏感，页间隔略大
        except Exception as e:
            LOG.warning("stock_list[sina] 拉取 pn=%d 失败: %s", pn, e)
            break
    return out


def fetch_all_stocks(limit_pages: int = _PAGES_NEEDED) -> list:
    """兼容旧入口：按降级链拉全 A 股（东财 → 新浪）。"""
    return fetch_all_stocks_any(limit_pages)[0]


def fetch_all_stocks_any(limit_pages: int = _PAGES_NEEDED) -> tuple:
    """东财主通道 → 新浪降级通道。返回 (items, source)；两者都失败返回 ([], 'none')。"""
    items = _fetch_all_stocks_em(limit_pages)
    if len(items) >= 100:  # 全 A 股 ~5549 条，第一页就该满 100 条 —— 少于它说明东财异常
        return items, "eastmoney"
    LOG.warning("stock_list 东财通道结果不足(len=%d)，切新浪降级", len(items))
    sina = _fetch_all_stocks_sina(limit_pages)
    if len(sina) >= 100:
        return sina, "sina"
    LOG.warning("stock_list 新浪通道也失败(len=%d)，本次拉取放弃", len(sina))
    return (items or sina), "none"


def save_local(items: list):
    """写本地 JSON（含 pinyin）。"""
    os.makedirs(os.path.dirname(STOCK_LIST_FILE), exist_ok=True)
    payload = {"updated_at": int(time.time()), "count": len(items), "items": items}
    with open(STOCK_LIST_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))


def load_local() -> Optional[list]:
    """读本地 JSON，过期返回 None。"""
    got = _load_local_any()
    return None if got is None else got[0]


def _load_local_any() -> Optional[tuple]:
    """读本地 JSON 不看 TTL，返回 (items, 年龄小时)；文件不存在/损坏返回 None。

    供 stale-while-revalidate 使用：过期的清单（IPO/退市/更名极少发生）
    依然比「空清单」有用得多，宁可用旧数据也不能让搜索直接空转。
    """
    if not os.path.exists(STOCK_LIST_FILE):
        return None
    try:
        with open(STOCK_LIST_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("items") or []
        if not items:
            return None
        age_h = (int(time.time()) - data.get("updated_at", 0)) / 3600.0
        return items, age_h
    except Exception as e:
        LOG.warning("stock_list 本地 JSON 读取失败: %s", e)
        return None


_CACHED: Optional[list] = None
_LOADED_AT: float = 0
_LOCK = threading.Lock()


def _refresh_async():
    """后台全量刷新清单（stale-while-revalidate 的刷新半边），成功则落盘+换缓存。"""
    def _bg():
        global _CACHED, _LOADED_AT
        try:
            items, source = fetch_all_stocks_any()
            if items:
                save_local(items)
                with _LOCK:
                    _CACHED = items
                    _LOADED_AT = time.time()
                LOG.info("stock_list 后台刷新完成(%s): %d 条", source, len(items))
            else:
                LOG.warning("stock_list 后台刷新失败: 两个在线源均未取到清单")
        except Exception as e:
            LOG.warning("stock_list 后台刷新异常: %s", e)
    t = threading.Thread(target=_bg, daemon=True)
    t.start()


def _ensure_loaded() -> list:
    """懒加载：内存为空/过期 → 读本地（含过期兜底）或拉取。返回当前可用列表。"""
    global _CACHED, _LOADED_AT
    with _LOCK:
        if _CACHED and time.time() - _LOADED_AT < STOCK_LIST_TTL:
            return _CACHED
    # 本地有（即使过期）→ 先用旧数据兜底，再后台刷新（不阻塞搜索请求）
    stale = _load_local_any()
    if stale:
        items, age_h = stale
        with _LOCK:
            _CACHED = items
            _LOADED_AT = time.time()
        if age_h * 3600 >= STOCK_LIST_TTL:
            LOG.info("stock_list 使用过期本地清单兜底（%.1f 天前），后台刷新中", age_h / 24.0)
            _refresh_async()
        return items
    # 本地无 → 立即同步拉前 3 页（≈1.6s，覆盖头部热门），失败则返回空
    LOG.info("stock_list 本地无清单 → 同步拉前 3 页")
    items, source = fetch_all_stocks_any(limit_pages=3)
    if items:
        save_local(items)
        with _LOCK:
            _CACHED = items
            _LOADED_AT = time.time()
        LOG.info("stock_list 同步拉取完成(%s): %d 条", source, len(items))
    return items


def warmup_async():
    """应用启动时后台异步预热（不阻塞首屏）；失败延时重试一次。"""
    def _bg(attempt: int = 1):
        global _CACHED, _LOADED_AT
        if _CACHED and time.time() - _LOADED_AT < STOCK_LIST_TTL:
            return
        local = _load_local_any()
        if local:
            items, age_h = local
            with _LOCK:
                _CACHED = items
                _LOADED_AT = time.time()
            # 过期清单先用起来，再异步刷新，绝不因预热失败让搜索空转
            if age_h * 3600 >= STOCK_LIST_TTL:
                LOG.info("stock_list 预热: 本地清单已过期(%.1f 天)，先加载再后台刷新",
                         age_h / 24.0)
                _refresh_async()
            return
        try:
            items, source = fetch_all_stocks_any()
            if items:
                save_local(items)
                with _LOCK:
                    _CACHED = items
                    _LOADED_AT = time.time()
                LOG.info("stock_list 后台预热完成(%s): %d 条", source, len(items))
            elif attempt == 1:
                # 瞬时抖动（如启动瞬间 RemoteDisconnected）：60s 后重试一次
                LOG.warning("stock_list 预热失败，%ds 后重试一次", int(_WARMUP_RETRY_DELAY))
                t = threading.Timer(_WARMUP_RETRY_DELAY, _bg, kwargs={"attempt": 2})
                t.daemon = True
                t.start()
            else:
                LOG.warning("stock_list 预热重试仍失败，等下次搜索触发懒加载")
        except Exception as e:
            LOG.warning("stock_list 后台预热失败: %s", e)
    t = threading.Thread(target=_bg, daemon=True)
    t.start()


def search(keyword: str, limit: int = 20) -> list:
    """本地全 A 股搜索：code / name / pinyin 首字母。"""
    items = _ensure_loaded()
    kw = keyword.strip().lower().replace(" ", "")
    if not kw:
        # 空关键词返回前 limit 条（用作热门默认）
        return [{"code": it["code"], "name": it["name"], "pinyin": it.get("pinyin", "")}
                for it in items[:limit]]
    out = []
    for it in items:
        code_l = it["code"].lower()
        code_pure = code_l[2:] if code_l.startswith(("sh", "sz", "bj")) else code_l
        py = it.get("pinyin") or ""
        if (kw in code_l or kw in it["name"] or kw in py
                or (kw.isdigit() and kw == code_pure)):
            out.append({"code": it["code"], "name": it["name"], "pinyin": py})
            if len(out) >= limit:
                break
    return out
