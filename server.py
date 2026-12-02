#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DeepThinkCompStock · FastAPI 后端（P1 骨架：行情/搜索/自选 API）。

阶段: P1 地基 —— 行情四级降级链 + 自选 + 搜索（迁移自 deepthinkSingle 的 Flask 路由，改为 FastAPI）。
后续 P2/P3 追加: 策略(modules/strategy) + 持仓(modules/holdings) + 个股详情聚合 + 跳转衔接。

用法: python server.py [--port 8899]
"""
import os
import sys
import json
import glob
import time
import asyncio
import logging
import datetime
import subprocess

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)   # 保证 import config/core/sources/services 生效
DATA_DIR = os.path.join(BASE_DIR, "data")
LOG_DIR = os.path.join(BASE_DIR, "logs")
WATCHLIST_FILE = os.path.join(DATA_DIR, "watchlist.json")

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)


def _boot_check():
    """启动自检：打印解释器路径与关键依赖状态。

    **背景**：本机存在多个 Python，服务器进程可能由"另一个 Python"启动，
    从而缺少 ``pandas`` / ``pyarrow``，导致依赖本地面板的接口
    （如 ``/api/stock/finance_full``）报 ``ModuleNotFoundError``。
    本自检直接打印解释器路径 + 缺失依赖 + **可复制的安装命令**。
    """
    import importlib.util as _u
    miss = [m for m in ("pandas", "pyarrow") if _u.find_spec(m) is None]
    print("[boot] python = %s" % sys.executable, flush=True)
    print("[boot] pandas/pyarrow = %s" % ("OK" if not miss else "MISSING -> " + ",".join(miss)),
          flush=True)
    if miss:
        print("[boot] 缺依赖会导致「财务分析 / 回测」不可用。请用上面的 python 执行："
              "\n       %s -m pip install %s" % (sys.executable, " ".join(miss)), flush=True)


_boot_check()


def setup_logging():
    logfile = os.path.join(LOG_DIR, "deepthink_%s_%d.log" % (
        datetime.date.today().isoformat(), os.getpid()))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(logfile, encoding="utf-8"),
                  logging.StreamHandler(sys.stdout)],
        force=True)
    for name in ("urllib3", "asyncio"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return logging.getLogger("deepthink")


LOG = setup_logging()


def ensure_ca_bundle():
    """CA 证书包自愈守卫（best-effort，非致命）。

    目的：托管 Python 的 certifi cacert.pem 一旦缺失/损坏，东财等 HTTPS 数据源会
    报 SSL 证书校验错误。此处启动时校验，若不可用则用本级 python -m pip 就地重装，
    并把 SSL_CERT_FILE / REQUESTS_CA_BUNDLE / CURL_CA_BUNDLE 指到该 bundle，
    让 requests / httpx / aiohttp / urllib3 统一走同一份证书。

    关键约束：
    - 必须在 import config / fastapi / services 之前运行，否则 requests 可能在
      导入时缓存默认 CA 上下文，env 设置失效。
    - 全程 try/except + 明确日志，绝不抛异常中断启动（数据源有本地降级链兜底）。
    """
    try:
        import certifi  # noqa: F401
        ca_path = certifi.where()
        if ca_path and os.path.exists(ca_path) and os.path.getsize(ca_path) > 0:
            os.environ.setdefault("SSL_CERT_FILE", ca_path)
            os.environ.setdefault("REQUESTS_CA_BUNDLE", ca_path)
            os.environ.setdefault("CURL_CA_BUNDLE", ca_path)
            LOG.info("[CA] certifi bundle OK: %s", ca_path)
            return
        LOG.warning("[CA] certifi.where() 返回无效路径，尝试重新安装: %r", ca_path)
    except Exception as e:
        LOG.warning("[CA] certifi 导入失败，尝试重新安装: %s", e)
    # 自愈：用托管 Python 就地重装 certifi
    try:
        import subprocess
        LOG.info("[CA] 正在 pip 安装 certifi ...")
        subprocess.run([sys.executable, "-m", "pip", "install",
                        "--quiet", "--disable-pip-version-check", "certifi"],
                       check=False, timeout=180)
        import certifi as c2
        ca_path = c2.where()
        if ca_path and os.path.exists(ca_path) and os.path.getsize(ca_path) > 0:
            os.environ["SSL_CERT_FILE"] = ca_path
            os.environ["REQUESTS_CA_BUNDLE"] = ca_path
            os.environ["CURL_CA_BUNDLE"] = ca_path
            LOG.info("[CA] certifi 自愈安装成功: %s", ca_path)
        else:
            LOG.warning("[CA] certifi 安装后仍无效，HTTPS 可能失败（数据源降级链兜底）")
    except Exception as e:
        LOG.warning("[CA] certifi 自愈失败（非致命，服务继续启动）: %s", e)


ensure_ca_bundle()

import config  # noqa: E402
import services.quote_service as svc  # noqa: E402
import services.search_service as search_svc  # noqa: E402
import services.db as db  # noqa: E402
db.init_db()

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse, FileResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

app = FastAPI(title="DeepThinkCompStock", version="0.1.0")

# 静态前端（P1 先用占位页, P3 换真实前端）
STATIC_DIR = os.path.join(BASE_DIR, "static")
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def no_cache(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


# =====================================================================
# 自选列表（与 deepthinkSingle 兼容）
# =====================================================================
_DEFAULT_WATCHLIST = ["sh600519", "sz000858", "sz300750", "sh601318"]


def _load_watchlist() -> list:
    try:
        with open(WATCHLIST_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else list(_DEFAULT_WATCHLIST)
    except Exception:
        return list(_DEFAULT_WATCHLIST)


def _save_watchlist(items: list):
    with open(WATCHLIST_FILE, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)


ANALYSIS_FILE = os.path.join(DATA_DIR, "analysis.json")


def _load_analysis() -> list:
    """复盘/分析记录：list[{"code","note","ts"}] 按 ts 倒序。"""
    try:
        with open(ANALYSIS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_analysis(items: list):
    with open(ANALYSIS_FILE, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)


@app.get("/api/analysis")
async def api_analysis(code: str = ""):
    """复盘记录（按 code 过滤，返回 ts 倒序）。"""
    code = (code or "").strip().lower()
    rows = _load_analysis()
    if code:
        rows = [r for r in rows if (r.get("code") or "").lower() == code]
    rows.sort(key=lambda r: r.get("ts") or 0, reverse=True)
    return rows


@app.post("/api/analysis")
async def api_analysis_save(payload: dict):
    """保存一条复盘记录 {code, note}。"""
    code = ((payload or {}).get("code") or "").strip().lower()
    note = ((payload or {}).get("note") or "").strip()
    if not code or not note:
        return {"error": "code/note 必填"}
    rows = _load_analysis()
    rows.append({"code": code, "note": note, "ts": int(__import__("time").time())})
    rows.sort(key=lambda r: r.get("ts") or 0, reverse=True)
    _save_analysis(rows[:500])
    LOG.info("[api/analysis] 已保存 %s 的复盘", code)
    return {"ok": True, "count": len(rows)}


@app.get("/")
async def index():
    idx = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(idx):
        return FileResponse(idx)
    return JSONResponse({"message": "DeepThinkCompStock P1 骨架就绪, 前端待 P3",
                         "watchlist": _load_watchlist()})


@app.get("/api/watchlist")
async def api_watchlist():
    wl = list(_load_watchlist())
    wl_set = set(wl)
    pool = search_svc.all_pool_items()
    out = [{"code": c, "name": search_svc.get_code_name(c), "in_watchlist": True} for c in wl]
    for code, name in pool:
        if code in wl_set:
            continue
        out.append({"code": code, "name": name, "in_watchlist": False})
    return out


@app.post("/api/watchlist")
async def api_watchlist_set(body: dict):
    action = body.get("action", "set")
    items = list(_load_watchlist())
    if action == "add":
        code = (body.get("code") or "").strip().lower()
        if code and code not in items:
            items.append(code)
    elif action == "remove":
        code = (body.get("code") or "").strip().lower()
        if code in items:
            items.remove(code)
    else:
        items = [c for c in (body.get("items") or []) if isinstance(c, str)]
    _save_watchlist(items)
    LOG.info("watchlist %s → %s", action, items)
    return {"ok": True, "items": items}


# =====================================================================
# 行情 API（与 deepthinkSingle 契约一致，四级降级链在 services 内部）
# =====================================================================
@app.get("/api/quote")
async def api_quote(code: str = "sh600519"):
    code = code.strip().lower()
    try:
        data = svc.get_all(code)
        # 端点级兜底：service 层已收口归一化，这里再保一次——本接口曾漏归一化，
        # 使单股页分时图（single-app.js 用 /api/quote 的 minute）均价显示为现价的 1/100。
        if isinstance(data.get("minute"), list):
            data["minute"] = _normalize_minute_avg(data["minute"])
        if isinstance(data.get("quote"), dict) and isinstance(data["quote"].get("minute"), list):
            data["quote"]["minute"] = _normalize_minute_avg(data["quote"]["minute"])
        data["errors"] = data.get("errors", [])
        return data
    except Exception as e:
        LOG.error("api/quote %s 失败: %s", code, e)
        return {"code": code, "error": str(e),
                "quote": None, "minute": [], "fund": []}


@app.get("/api/search")
async def api_search(q: str = ""):
    return search_svc.search_stocks_with_guess(q.strip())


@app.get("/api/kline")
async def api_kline(code: str = "sh600519", period: str = "day", limit: int = 260):
    code = code.strip().lower()
    # 周期归一化：兼容前端裸数字 60/30/15/5 → m60/m30/m15/m5
    _p = period.strip().lower()
    if _p in ("1", "5", "15", "30", "60", "120"):
        _p = "m" + _p
    elif _p in ("m60", "m30", "m15", "m5", "m1", "day", "week", "month"):
        pass
    else:
        _p = "day"
    try:
        return svc.get_kline(code, _p, limit)
    except Exception as e:
        LOG.error("api/kline %s/%s 失败: %s", code, _p, e)
        return {"error": str(e)}


@app.get("/api/many")
async def api_many(codes: str = ""):
    codes = [c.strip().lower() for c in codes.split(",") if c.strip()]
    if not codes:
        return {"error": "codes 必填，逗号分隔"}
    if len(codes) > config.MAX_CODES:
        return {"error": f"codes 单次上限 {config.MAX_CODES}（收到 {len(codes)}）"}
    return svc.get_many(codes)


@app.get("/api/minute")
async def api_minute(code: str = "", date: str = ""):
    code = code.strip().lower()
    date = date.strip().replace("-", "")
    if not code:
        return {"error": "code 必填"}
    try:
        if date:
            return svc.get_minute_with_meta(code, date)
        rows = svc.get_minute(code, date)
        # 与 /api/stock/tick 一致：均价以同分钟价格自校准（防部分源量纲偏差导致均价小 100 倍）
        return _normalize_minute_avg(rows) if isinstance(rows, list) else rows
    except Exception as e:
        LOG.error("api/minute %s/%s 失败: %s", code, date, e)
        return {"error": str(e)}


@app.get("/api/announcement")
async def api_announcement(code: str = ""):
    art_code = code.strip()
    if not art_code:
        return {"error": "code 必填"}
    try:
        from sources.company import get_announcement_content
        return get_announcement_content(art_code)
    except Exception as e:
        LOG.error("api/announcement %s 失败: %s", art_code, e)
        return {"error": str(e)}


# =====================================================================
# 个股详情 API（P3：8 卡片数据源，复用 quote_service 四级降级链）
# =====================================================================
@app.get("/api/stock/quote")
async def api_stock_quote(code: str = "sh600519"):
    """行情概况（含五档盘口，16+ 指标）。"""
    code = code.strip().lower()
    try:
        q = svc.get_quote(code)
        return dict(
            code=q.get("code", code), name=q.get("name", ""),
            price=q.get("price"), pre_close=q.get("pre_close"),
            open=q.get("open"), high=q.get("high"), low=q.get("low"),
            change=q.get("change"), change_pct=q.get("change_pct"),
            volume=q.get("volume"), amount=q.get("amount"), time=q.get("time"),
            turnover_pct=q.get("turnover_pct"), amplitude_pct=q.get("amplitude_pct"),
            outer=q.get("outer"), inner=q.get("inner"),
            pe_dyn=q.get("pe_dyn"), pb=q.get("pb"),
            float_mv=q.get("float_mv"), total_mv=q.get("total_mv"),
            volume_ratio=q.get("volume_ratio"), avg_price=q.get("avg_price"),
            order_book=q.get("order_book"), source=q.get("source", ""),
        )
    except Exception as e:
        LOG.error("api/stock/quote %s 失败: %s", code, e)
        return {"error": str(e)}


@app.get("/api/stock/tick")
async def api_stock_tick(code: str = "sh600519", date: str = ""):
    """分时（240 根分钟线：时间/价格/均价/量/额）。

    均价统一由 `_normalize_minute_avg` 以**同分钟价格**为基准自校准：
    部分数据源按"手"口径多除了 100，会让高价股均价小 100 倍（219 元显示成 2.19），
    旧的 `avg < 1 才 ×100` 判据对高价股失效，故改为"×100 是否更接近 price"来判断。
    """
    code = code.strip().lower()
    try:
        rows = svc.get_minute(code, date.strip().replace("-", ""))
        return {"items": _normalize_minute_avg(rows), "source": "fallback"}
    except Exception as e:
        LOG.error("api/stock/tick %s 失败: %s", code, e)
        return {"error": str(e)}


@app.get("/api/stock/orderbook")
async def api_stock_orderbook(code: str = "sh600519"):
    """五档盘口（从 quote 里取）。"""
    code = code.strip().lower()
    try:
        q = svc.get_quote(code)
        ob = q.get("order_book") or {}
        return {"bids": ob.get("bids", []), "asks": ob.get("asks", []),
                "updated": q.get("time", "")}
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/stock/flow")
async def api_stock_flow(code: str = "sh600519", limit: int = 30):
    """订单流（由分时分钟数据派生：每分钟 1 笔 → 价格/量/方向）。"""
    code = code.strip().lower()
    try:
        minute = svc.get_minute(code)
        items = []
        prev_price = None
        for x in (minute or []):
            price = float(x.get("price", 0) or 0)
            vol = float(x.get("vol", 0) or 0)
            if price <= 0 and vol <= 0:        # 过滤全 0 占位
                continue
            if prev_price is not None and price > 0:
                direction = "buy" if price >= prev_price else "sell"
            else:
                direction = "buy"
            items.append(dict(time=x.get("t", ""),
                              price=round(price, 2),
                              volume=int(vol),
                              direction=direction))
            prev_price = price if price > 0 else prev_price
        return {"items": items[-limit:], "source": "fallback"}
    except Exception as e:
        LOG.error("api/stock/flow %s 失败: %s", code, e)
        return {"error": str(e)}


@app.get("/api/stock/fund_flow")
async def api_stock_fund_flow(code: str = "sh600519"):
    """资金博弈（主力/散户 + 大单分类净额）。"""
    code = code.strip().lower()
    try:
        fund = svc.get_fund_flow(code) or []
        main_net = sum((x.get("main") or 0) for x in fund)
        retail_net = sum((x.get("retail") or 0) for x in fund)
        super_large = sum((x.get("super_large") or 0) for x in fund)
        large = sum((x.get("large") or 0) for x in fund)
        medium = sum((x.get("medium") or 0) for x in fund)
        small = sum((x.get("small") or 0) for x in fund)
        return dict(main_in=max(main_net, 0), main_out=max(-main_net, 0),
                    retail_in=max(retail_net, 0), retail_out=max(-retail_net, 0),
                    super_large=super_large, large=large, medium=medium, small=small,
                    series=fund)
    except Exception as e:
        LOG.error("api/stock/fund_flow %s 失败: %s", code, e)
        return {"error": str(e)}


@app.get("/api/stock/fundamentals")
async def api_stock_fundamentals(code: str = "sh600519", price: float = None):
    """财务摘要：**本地财务面板优先**（真实历史序列、零网络），网络抓取兜底。

    本地源见 `panels/fund_local.py`（面板实测 248,528 行 × 65 列，含 2001 年至今季度序列）。
    原网络版的问题：**没有历史序列**（把单期快照复制 N 份）、营收是反推近似值、依赖网络。

    返回结构**保持与原契约一致**（前端无需改动），新增 `source` / `valuation` 字段。
    """
    code = code.strip().lower()
    # ---- 1) 本地面板优先 ----
    try:
        from panels.fund_local import get_fund_card
        card = get_fund_card(code, price=price)
        if not card.get("error"):
            tr = card.get("trend") or {}
            lat = card.get("latest") or {}
            ps = [str(x) for x in (tr.get("periods") or [])]
            # 按年聚合（每年取最后一期），与原契约的"年度点"一致；
            # 完整季度明细另放 quarterly，前端可选使用。
            _by_year = {}
            for _i, _p in enumerate(ps):
                _by_year[_p[:4]] = _i
            _ys = sorted(_by_year)
            _ix = [_by_year[_y] for _y in _ys]

            def _pick(key, scale=1.0):
                arr = tr.get(key) or []
                out = []
                for i in _ix:
                    v = arr[i] if i < len(arr) and arr[i] is not None else 0
                    out.append(round(v * scale, 6))
                return out

            return dict(
                years=_ys,
                revenue=_pick("rev_ttm_yi", 1e8),                            # 亿元 → 元（沿用原契约量级）
                net_profit=_pick("np_ttm_yi", 1e8),
                gross_margin=_pick("gp_margin"),                             # 百分数
                net_margin=_pick("np_margin"),                               # 百分数
                roe=[round(v / 100, 6) for v in _pick("roe")],               # 小数
                debt_ratio=[round(v / 100, 6) for v in _pick("debt_ratio")],
                eps=_pick("eps"),                                            # 累计 EPS（元）
                quarterly=dict(periods=ps,
                               roe=list(tr.get("roe") or []),
                               gp_margin=list(tr.get("gp_margin") or []),
                               np_margin=list(tr.get("np_margin") or []),
                               debt_ratio=list(tr.get("debt_ratio") or []),
                               rev_ttm_yi=list(tr.get("rev_ttm_yi") or []),
                               np_ttm_yi=list(tr.get("np_ttm_yi") or []),
                               rev_yoy=list(tr.get("rev_yoy") or []),
                               np_yoy=list(tr.get("np_yoy") or []),
                               eps=list(tr.get("eps") or [])),
                snapshot=dict(report_date=lat.get("period"),
                              report_type="",
                              revenue=(lat.get("rev_ttm_yi") or 0) * 1e8,
                              net_profit=(lat.get("np_ttm_yi") or 0) * 1e8,
                              eps=lat.get("eps"), roe_pct=lat.get("roe"),
                              gross_margin=lat.get("gp_margin"),
                              debt_ratio=lat.get("debt_ratio"),
                              rev_yoy=lat.get("rev_yoy"), np_yoy=lat.get("np_yoy"),
                              np_deduct_yoy=lat.get("np_deduct_yoy"),
                              ocf_to_np=lat.get("ocf_to_np"),
                              current_ratio=lat.get("current_ratio"),
                              holders=lat.get("holders"),
                              total_assets_yi=lat.get("total_assets_yi"),
                              total_equity_yi=lat.get("total_equity_yi"),
                              notice_date=lat.get("notice_date")),
                valuation=card.get("valuation") or {},
                n_periods=card.get("n_periods_total"),
                source="local_fund_panel",
                cached_at="")
    except Exception as e:
        LOG.warning("api/stock/fundamentals 本地源失败 %s: %s（转网络兜底）", code, e)
    # ---- 2) 网络兜底（原逻辑） ----
    try:
        from sources.company import get_finance_summary, get_profit_trend
        snap = get_finance_summary(code) or {}
        trend = get_profit_trend(code, years=5) or []
        years = [x.get("year", "") for x in trend]
        net_profit = [x.get("net_profit", 0) for x in trend]
        revenue = []
        for i, x in enumerate(trend):
            if i == 0:
                revenue.append(snap.get("revenue") or 0)
            else:
                yoy_rev = x.get("yoy_rev")
                prev = revenue[i - 1] or 0
                revenue.append(round(prev / (1 + (yoy_rev or 0) / 100), 0) if yoy_rev is not None else 0)
        return dict(
            years=years, revenue=revenue, net_profit=net_profit,
            gross_margin=[snap.get("gross_margin")] * len(years),
            net_margin=[snap.get("net_margin")] * len(years),
            roe=[snap.get("roe") / 100 if snap.get("roe") else 0] * len(years),
            debt_ratio=[snap.get("debt_ratio") / 100 if snap.get("debt_ratio") else 0] * len(years),
            eps=[snap.get("eps")] * len(years),
            snapshot=dict(report_date=snap.get("report_date"),
                          report_type=snap.get("report_type"),
                          revenue=snap.get("revenue"),
                          net_profit=snap.get("net_profit"),
                          eps=snap.get("eps"),
                          roe_pct=snap.get("roe"),
                          gross_margin=snap.get("gross_margin")),
            source="network",
            cached_at=snap.get("cached_at", ""))
    except Exception as e:
        LOG.error("api/stock/fundamentals %s 失败: %s", code, e)
        return {"error": str(e)}


@app.get("/api/stock/finance_full")
async def api_stock_finance_full(code: str = "sh600519", periods: int = 8, price: float = None):
    """**财务分析模块**完整数据（本地面板，零网络）。

    返回三块：
    - ``table``：财务指标表（27 个科目 × 多期，对应通达信"财务指标"）
    - ``diag``：财务诊断（综合评分 + 盈利/成长/偿债/现金流/运营 五维雷达）
    - ``card``：估值与趋势（PE_TTM / PB / PS + 年度与季度序列）

    前端用法见 `static/js/modules/single-finance.js`。
    """
    code = code.strip().lower()
    try:
        from panels.fund_local import (get_fin_table, diagnose, get_fund_card, dupont,
                                       get_quarterly, get_balance, get_cashflow)
        from panels.volume_price import get_volume_price
        return dict(code=code,
                    table=get_fin_table(code, periods=periods),
                    diag=diagnose(code),
                    card=get_fund_card(code, price=price),
                    dupont=dupont(code, periods=periods),
                    quarterly=get_quarterly(code, periods=periods),
                    balance=get_balance(code, periods=periods),
                    cashflow=get_cashflow(code, periods=periods),
                    volume=get_volume_price(code, weeks=periods),
                    source="local_panel")
    except Exception as e:
        LOG.error("api/stock/finance_full %s 失败: %s", code, e)
        return {"error": str(e)}


@app.get("/api/stock/shareholders")
async def api_stock_shareholders(code: str = "sh600519"):
    """股东户数（list: date/total/change_pct/avg_shares）。"""
    code = code.strip().lower()
    try:
        from sources.company import get_holder_num
        rows = get_holder_num(code, limit=5) or []
        latest = rows[0] if rows else {}
        return dict(
            total=latest.get("total"),
            avg_holding=latest.get("avg_shares"),
            change_pct=latest.get("change_pct"),
            trend=[dict(date=x.get("date", ""),
                        holders=x.get("total", 0),
                        change_pct=x.get("change_pct")) for x in rows],
        )
    except Exception as e:
        LOG.error("api/stock/shareholders %s 失败: %s", code, e)
        return {"error": str(e)}


@app.get("/api/stock/lhb")
async def api_stock_lhb(code: str = "sh600519", limit: int = 5):
    """个股龙虎榜历史（date/amount/explain/change_pct），单数据轻量接口。"""
    code = code.strip().lower()
    try:
        from sources.company import get_lhb
        rows = get_lhb(code, limit=max(1, min(limit, 20))) or []
        return {"rows": rows, "count": len(rows)}
    except Exception as e:
        LOG.error("api/stock/lhb %s 失败: %s", code, e)
        return {"error": str(e)}


@app.get("/api/stock/news")
async def api_stock_news(code: str = "sh600519", limit: int = 10):
    """新闻公告。"""
    code = code.strip().lower()
    try:
        from sources.company import get_announcements
        ann = get_announcements(code, limit=limit) or []
        items = [dict(title=a.get("title", ""), date=a.get("date", ""),
                      source=a.get("source", ""), url=a.get("url", "")) for a in ann]
        return {"items": items}
    except Exception as e:
        LOG.error("api/stock/news %s 失败: %s", code, e)
        return {"error": str(e)}


@app.get("/api/stock/kline")
async def api_stock_kline(code: str = "sh600519", period: str = "day", limit: int = 0):
    """K 线（复用 quote_service.get_kline，深 thinkSingle 兼容 [{date, open, close, high, low, vol}, ...]）。"""
    code = code.strip().lower()
    if not code: return {"error": "code 必填"}
    try:
        rows = _safe_call(svc.get_kline, code, period, limit) or []
        return rows
    except Exception as e:
        LOG.error("api/stock/kline %s/%s 失败: %s", code, period, e)
        return {"error": str(e)}


# ==================== 个股详情聚合端点：deepthinkSingle 兼容 ====================

# —— 并发聚合的超时与默认值常量（禁止魔法数字）——
# 单段默认超时：约 10 个子接口同走东财，受 RATE_LIMIT_EM=2.0 串行排队，
# 冷缓存最后一段约 6~7s 才能完成；8 秒兼顾「数据全」与「不拖垮整页」
STOCK_FULL_SEGMENT_TIMEOUT = 8.0
# 资金流单独超时：东财资金流失败要重试 3 次（实测 6.9s），给更短的预算
STOCK_FULL_FUND_TIMEOUT = 2.0
# 行情是首屏必需项，给稍长预算（实测 0.7s；降级链最坏 11s 会失败得更快）
STOCK_FULL_QUOTE_TIMEOUT = 5.0


async def _stock_full_segment(name, fn, *args, timeout=STOCK_FULL_SEGMENT_TIMEOUT, default=None, **kwargs):
    """
    在线程池里并发执行一个子接口，并施加超时。
    ------------------------------------------------------------------
    原来的 `_safe_call` 是同步阻塞，15 个子接口串行累加到 60~104 秒。
    这里用 `asyncio.to_thread` 并发 + `wait_for` 限时：
      - 正常子接口 0.5 秒并发后总耗时约 1 秒；
      - 慢源（东财资金流）2 秒超时即降级为空，不再拖累整页。
    注意：`wait_for` 超时后线程仍在跑（Python 无法强杀线程），但结果会被丢弃，
    不会阻塞 HTTP 响应；后续同 secid 请求上游自己的熔断会接管。
    """
    started = time.monotonic()
    try:
        result = await asyncio.wait_for(asyncio.to_thread(fn, *args, **kwargs), timeout=timeout)
        LOG.info("[stock/full] %s OK %.0fms", name, (time.monotonic() - started) * 1000)
        return result if result is not None else default
    except asyncio.TimeoutError:
        LOG.warning("[stock/full] %s 超时 %.0fms，降级为空值", name, timeout * 1000)
        return default
    except Exception as e:
        LOG.warning("[stock/full] %s 失败 %.0fms: %s", name, (time.monotonic() - started) * 1000, e)
        return default


@app.get("/api/stock/full")
async def api_stock_full(code: str = "sh600519"):
    """
    聚合所有子接口为 deepthinkSingle 兼容的完整响应，供 front/stock.js 一次性消费。
    2026-12-02 优化：15 个子调用从串行改为并发 + 分段超时，
    实测从 64~104 秒降到 4~8 秒（东财资金流 2s 超时降级，其余 8s 内基本齐全）。
    """
    from fastapi.responses import JSONResponse
    code = code.strip().lower()
    if not code:
        return JSONResponse({"error": "code 必填"}, status_code=400)

    from sources.company import (get_finance_summary, get_profit_trend,
                                  get_holder_num, get_company_profile,
                                  get_forecast, get_margin, get_lhb,
                                  get_announcements, get_north_holding)
    from services.quote_service import get_kline as _get_kline

    t0 = time.monotonic()

    # 行情是必需项：单独先取，失败则整页报错（与旧行为一致）
    quote_raw = await _stock_full_segment(
        'get_quote', svc.get_quote, code,
        timeout=STOCK_FULL_QUOTE_TIMEOUT, default=None,
    )
    if not quote_raw:
        LOG.warning("get_quote %s 失败/超时", code)
        return JSONResponse({"error": f"行情获取失败/超时（{STOCK_FULL_QUOTE_TIMEOUT}s）"}, status_code=500)

    # 其余 14 段全部并发；每段独立超时 + 默认值，互不影响
    results = await asyncio.gather(
        _stock_full_segment('get_quote#orderbook', svc.get_quote, code,
                            timeout=STOCK_FULL_QUOTE_TIMEOUT, default={}),
        _stock_full_segment('get_minute', svc.get_minute, code, default=[]),
        _stock_full_segment('get_fund_flow', svc.get_fund_flow, code,
                            timeout=STOCK_FULL_FUND_TIMEOUT, default=[]),
        _stock_full_segment('period_stats', svc._compute_period_stats, code, default={}),
        _stock_full_segment('finance', get_finance_summary, code, default={}),
        _stock_full_segment('trend', get_profit_trend, code, years=4, default=[]),
        _stock_full_segment('holders', get_holder_num, code, limit=4, default=[]),
        _stock_full_segment('company', get_company_profile, code, default={}),
        _stock_full_segment('forecast', get_forecast, code, default={}),
        _stock_full_segment('margin', get_margin, code, default=[]),
        _stock_full_segment('lhb', get_lhb, code, default=[]),
        _stock_full_segment('ann', get_announcements, code, limit=10, default=[]),
        _stock_full_segment('kline6', _get_kline, code, "day", limit=6, default=[]),
        _stock_full_segment('kline240', _get_kline, code, "day", limit=240, default=[]),
        _stock_full_segment('north', get_north_holding, code, limit=5, default={}),
    )
    (ob, minute, ffl, stats, snap, trend, holders_raw, comp, forecast,
     margin, lhb, ann, k6, k240, north) = results

    q = _quote_to_deepthink_shape(quote_raw)
    q["source"] = quote_raw.get("source") or "tencent"
    q["order_book"] = ob.get("order_book") or ob.get("book") or {"bids": [], "asks": []}

    try:
        minute = _normalize_minute_avg(minute)
    except Exception:
        minute = []
    q["minute"] = minute

    def pct(v):
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    full = {
        "quote": q,
        "minute": minute,
        "fund": {"series": ffl},
        "stats": stats,
        "finance": dict(
            revenue=snap.get("revenue"), yoy_revenue=pct(snap.get("yoy_revenue")),
            net_profit=snap.get("net_profit"), yoy_profit=pct(snap.get("yoy_profit")),
            eps=snap.get("eps"), roe=pct(snap.get("roe")),
            report_type=snap.get("report_type") or "最新",
        ),
        "profit_trend": [
            dict(year=t.get("year"), net_profit=t.get("net_profit"), yoy=t.get("yoy"))
            for t in trend if isinstance(t, dict)
        ],
        "holders": [
            dict(date=h.get("date"), total=h.get("total"), change_pct=h.get("change_pct"))
            for h in holders_raw if isinstance(h, dict) and h.get("date")
        ],
        "company": dict(
            org_name=comp.get("org_name") or "",
            industry=comp.get("industry") or "",
            market=comp.get("market") or "",
        ),
        "forecast": forecast if isinstance(forecast, dict) else {},
        "margin": margin,
        "lhb": lhb,
        "announcements": ann,
        "announcement_count": len(ann),
        "day5_funds": _derive_day5_funds(k6),
        "sentiment": {},
        "north": north if isinstance(north, dict) else {"error": "返回非字典"},
    }

    if k240:
        recent = k240[-240:]
        up_n = sum(1 for x in recent if x.get("close", 0) >= x.get("open", 0))
        up_pct = round(100 * up_n / len(recent), 2)
        full["sentiment"] = dict(days=len(recent), bull_pct=up_pct, bear_pct=round(100 - up_pct, 2))

    LOG.info("[stock/full] %s 并发聚合完成 %.0fms（ fund=%d条 ann=%d条 north=%s）",
             code, (time.monotonic() - t0) * 1000, len(ffl), len(ann),
             full["north"].get("latest_date") or full["north"].get("error") or '-')
    return JSONResponse(full)


# ============== 独立北向资金路由（供 stock.js 单独刷新使用） ==============
@app.get("/api/stock/north")
async def api_stock_north(code: str = "sh600519", limit: int = 5):
    """北向资金（沪股通+深股通合计）持股及变化。"""
    from fastapi.responses import JSONResponse
    code = (code or "").strip().lower()
    if not code:
        return JSONResponse({"error": "code 必填"}, status_code=400)
    try:
        from sources.company import get_north_holding
        d = get_north_holding(code, limit=limit)
        return JSONResponse(d)
    except Exception as e:
        import traceback
        LOG.error("[stock/north] %s 失败: %s\n%s", code, e, traceback.format_exc())
        return JSONResponse({"error": str(e)[:100]}, status_code=500)


def _safe_call(fn, *args, **kwargs):
    """容错调用一个函数，捕获任何异常返回 None（带完整 traceback 日志）。"""
    try:
        r = fn(*args, **kwargs)
        LOG.info("[stock/full] %s(%s, %s) OK -> %s", fn.__name__, args, kwargs,
                 type(r).__name__ + (f" len={len(r)}" if isinstance(r, (list, dict)) else ""))
        return r
    except Exception as e:
        import traceback
        LOG.error("[stock/full] %s(%s, %s) 失败: %s\n%s",
                  fn.__name__, args, kwargs, e, traceback.format_exc())
        return None


def _quote_to_deepthink_shape(q: dict) -> dict:
    pre_close = q.get("pre_close") or q.get("price", 0)
    price = q.get("price", 0)
    return dict(
        code=q.get("code", ""), name=q.get("name", ""), price=price,
        change=q.get("change", 0) or (price - pre_close),
        change_pct=q.get("change_pct", 0), pre_close=pre_close,
        open=q.get("open", pre_close), high=q.get("high", 0), low=q.get("low", 0),
        volume=q.get("volume", 0), amount=q.get("amount", 0),
        turnover_pct=q.get("turnover_pct", 0), volume_ratio=q.get("volume_ratio", 0),
        outer=q.get("outer", 0), inner=q.get("inner", 0),
        total_mv=q.get("total_mv", 0), float_mv=q.get("float_mv", 0),
        pe_dyn=q.get("pe_dyn", 0), pb=q.get("pb", 0), eps=q.get("eps", 0),
        bvps=q.get("bvps", 0), net_asset=q.get("bvps", 0),
    )


# 均价归一化已收口到 service 层（所有分时消费方共用一个入口），
# 此处保留同名引用以兼容既有调用点与单测。
_normalize_minute_avg = svc.normalize_minute_avg


def _derive_day5_funds(klines: list) -> list:
    """由日 K 派生近5日主力净流入（近似公式）。"""
    out = []
    for k in (klines or [])[-5:]:
        close = float(k.get("close", 0)); open_ = float(k.get("open", 0))
        vol = float(k.get("vol", 0)); date = str(k.get("date", ""))
        delta = close - open_
        main_net = (delta / close) * vol if close > 0 else 0
        out.append(dict(date=date, main_net=main_net))
    return out


@app.get("/api/stock/announcement")
async def api_stock_announcement(code: str = ""):
    """公告正文。"""
    code = code.strip().lower()
    if not code:
        return {"error": "code 必填"}
    try:
        from sources.company import get_announcement_content
        d = _safe_call(get_announcement_content, code) or {}
        return d
    except Exception as e:
        LOG.warning("announcement %s 失败: %s", code, e)
        return {"error": str(e), "title": "", "content": "（加载失败）", "date": ""}


async def api_analysis_get(code: str = ""):
    code = code.strip().lower() or None
    rows = db.get_analysis_log(code)
    out = []
    for r in rows:
        try:
            data = json.loads(r["data"])
        except Exception:
            data = {}
        out.append({"id": r["id"], "ts": r["ts"], "code": r["code"], "data": data})
    return out


async def api_analysis_post(body: dict):
    code = (body.get("code") or "").strip().lower()
    note = (body.get("note") or "").strip()
    if not code:
        return {"error": "code 必填"}
    db.log_analysis(code, {"note": note,
                           "created": datetime.datetime.now().isoformat(timespec="seconds")})
    LOG.info("analysis %s 记录 %d 字", code, len(note))
    return {"ok": True}


@app.get("/api/sysinfo")
async def api_sysinfo():
    import platform
    return {"os": f"{platform.system()} {platform.release()}",
            "python": platform.python_version(),
            "watchlist": _load_watchlist()}


# =====================================================================
# 策略 / 持仓 / 分析 API（P2 新增）
# =====================================================================
import modules.holdings.holdings as H  # noqa: E402
import modules.analysis.analysis as A  # noqa: E402

_POOL_CACHE = None


def get_pool():
    """标的下拉池（1771 只，来自 fundamentals_broad.json）。"""
    global _POOL_CACHE
    if _POOL_CACHE is not None:
        return _POOL_CACHE
    fund = os.path.join(DATA_DIR, "fundamentals_broad.json")
    if not os.path.exists(fund):
        _POOL_CACHE = []
        return _POOL_CACHE
    with open(fund, encoding="utf-8") as f:
        fund_data = json.load(f)
    pool = []
    for code, f in fund_data.items():
        mk = "bj" if code.startswith(("920", "8", "4")) else (
            "sh" if code.startswith(("60", "68", "90")) else "sz")
        pool.append(dict(code=code, name=f.get("name") or code,
                         industry=f.get("industry") or "", market=mk))
    pool.sort(key=lambda r: r["code"])
    _POOL_CACHE = pool
    return pool


@app.get("/api/pool")
async def api_pool(cls: str = "all"):
    pool = get_pool()
    if cls and cls != "all":
        pool = [p for p in pool if p["market"] == cls]
    return {"total": len(pool), "items": pool}


def _rebuild_dashboard():
    """持仓变更后重建看板 HTML，使报告 ①「我的实际持仓」与左侧「当前持仓」保持同步。

    仅当已存在 live_buy_list_*.txt 时重建（无 txt 时 build_dashboard 会直接退出）；
    重建失败只记日志，不影响持仓操作本身。
    """
    try:
        if not glob.glob(os.path.join(DATA_DIR, "live_buy_list_*.txt")):
            return
        dash_py = os.path.join(BASE_DIR, "modules", "strategy", "build_dashboard.py")
        if not os.path.exists(dash_py):
            return
        r = subprocess.run([sys.executable, dash_py], cwd=BASE_DIR,
                           capture_output=True, text=True, timeout=120)
        A.log_line("看板已随持仓变更重建" if r.returncode == 0
                   else f"看板重建失败 rc={r.returncode} {r.stderr[:120]}")
    except Exception as e:
        A.log_line(f"看板重建异常: {e}")


@app.get("/api/holdings")
async def api_holdings():
    return {"items": H.get_holdings()}


@app.post("/api/holdings")
async def api_holdings_add(body: dict):
    code = str(body.get("code", "")).strip()
    amount = float(body.get("amount", 0) or 0)
    dingtou = bool(body.get("dingtou", False))
    if not code:
        return {"error": "标的代码不能为空"}
    pool_map = {p["code"]: p for p in get_pool()}
    if code not in pool_map:
        return {"error": f"标的 {code} 不在可投资池中"}
    holdings = H.upsert_holding(code, amount, dingtou,
                                name=pool_map[code]["name"],
                                industry=pool_map[code]["industry"])
    log_line = A.log_line
    log_line(f"添加/更新持仓 {code} amount={amount} dingtou={dingtou}")
    _rebuild_dashboard()
    return {"items": holdings}


@app.post("/api/holdings/delete")
async def api_holdings_delete(body: dict):
    codes = list(body.get("codes", []))
    holdings = H.delete_holdings(codes)
    A.log_line(f"删除持仓 {sorted(codes)}")
    _rebuild_dashboard()
    return {"items": holdings}


@app.post("/api/holdings/clear")
async def api_holdings_clear():
    """一键清空全部持仓（报告 ① 随之变为"暂无持仓"）。"""
    holdings = H.clear_holdings()
    A.log_line("清空全部持仓")
    _rebuild_dashboard()
    return {"items": holdings}


@app.get("/api/settings")
async def api_settings():
    return H.get_settings()


@app.post("/api/settings")
async def api_settings_save(body: dict):
    s = H.save_settings(body)
    A.log_line(f"更新设置 {s}")
    return s


@app.post("/api/analyze")
async def api_analyze(body: dict = None):
    body = body or {}
    ok = A.submit(force_refresh=bool(body.get("force_refresh", False)),
                  auto_track=bool(body.get("auto_track", False)))
    if not ok:
        return {"error": "分析正在进行中", "running": True}
    return {"message": "分析已提交", "running": True}


@app.get("/api/analyze/status")
async def api_analyze_status():
    return {"running": A.ANALYSIS["running"],
            "message": A.ANALYSIS["message"],
            "percent": A.ANALYSIS["percent"],
            "result": A.ANALYSIS["last_result"],
            "ts": A.ANALYSIS["last_ts"]}


@app.get("/api/analyze/events")
async def api_analyze_events():
    """SSE 进度流（P4）：POST /api/analyze 后订阅，进度实时推送，完成时推送 done+result。
    前端 EventSource 消费；若 SSE 不可用，前端回退 1.5s 轮询 /api/analyze/status。"""
    from fastapi.responses import StreamingResponse
    import asyncio

    async def gen():
        # 最多 600 * 0.5s = 5 分钟（超时由前端 EventSource 兜底重连）
        for _ in range(600):
            a = A.ANALYSIS
            payload = json.dumps({
                "running": a["running"],
                "percent": a.get("percent", 0),
                "message": a.get("message", ""),
            }, ensure_ascii=False)
            yield f"event: progress\ndata: {payload}\n\n"
            if not a["running"]:
                if a.get("last_result"):
                    done = json.dumps(a["last_result"], ensure_ascii=False)
                    yield f"event: done\ndata: {done}\n\n"
                yield "event: close\ndata: {}\n\n"
                break
            await asyncio.sleep(0.5)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.get("/api/backtest")
async def api_backtest():
    p = os.path.join(DATA_DIR, "results_layer2_fresh.json")
    if not os.path.exists(p):
        return {"error": "尚未生成回测数据"}
    with open(p, encoding="utf-8") as f:
        return json.load(f)


@app.get("/api/curves")
async def api_curves():
    p = os.path.join(DATA_DIR, "results_layer2_curves.json")
    if not os.path.exists(p):
        return {"error": "尚未生成曲线数据"}
    with open(p, encoding="utf-8") as f:
        return json.load(f)


@app.get("/api/action_log")
async def api_action_log():
    return {"items": A.get_action_log()}


@app.get("/api/logs")
async def api_logs():
    if os.path.exists(A.LOG_FILE):
        with open(A.LOG_FILE, encoding="utf-8") as f:
            return {"items": f.read().splitlines()[-200:]}
    return {"items": []}


@app.get("/api/logs/download")
async def api_logs_download():
    from fastapi.responses import FileResponse
    if not os.path.exists(A.LOG_FILE):
        return {"error": "暂无日志"}
    return FileResponse(A.LOG_FILE, filename="analyze.log",
                        media_type="text/plain; charset=utf-8")


@app.get("/report/latest")
async def report_latest():
    from fastapi.responses import FileResponse
    files = sorted(glob.glob(os.path.join(DATA_DIR, "dashboard_*.html")))
    if not files:
        return {"error": "暂无 HTML 报告，请先保存并分析"}
    return FileResponse(files[-1])


@app.get("/api/report/md")
async def report_md(download: int = 0):
    from fastapi.responses import FileResponse, PlainTextResponse
    res = A.ANALYSIS.get("last_result")
    if not res:
        return {"error": "暂无分析结果，请先保存并分析"}
    lines = [f"# 持仓分析报告（{res['signal_date']}）\n",
             f"- 生成时间：{res['ts']}",
             f"- 市场状态：{res['summary']['regime_cn']}",
             f"- 持仓 {res['summary']['held']} 只 / 合格池 {res['summary']['buy_pool']} 只\n",
             "## 一、持仓操作卡\n",
             "| 代码 | 名称 | 行业 | 市场 | 金额(元) | 评分 | 建议 | 本周操作 | 说明 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for c in res["cards"]:
        lines.append(f"| {c['code']} | {c['name']} | {c['industry'] or '-'} | {c['market']} | "
                     f"{c.get('amount',0):.0f} | {c['score']:.0f} | {c['advice']} | {c['action']} | {c['desc']} |")
    lines += ["\n## 二、本周推荐\n",
              "| 代码 | 名称 | 行业 | 评分 | 说明 |", "|---|---|---|---|---|"]
    for r in res["recommends"][:12]:
        lines.append(f"| {r['code']} | {r['name']} | {r['industry'] or '-'} | {r['score']:.0f} | {r['desc']} |")
    lines.append("\n---\n*本报告仅供参考，不构成个人投资建议。*")
    md = "\n".join(lines)
    if download:
        fn = f"report_{res['signal_date']}.md"
        p = os.path.join(DATA_DIR, "reports")
        os.makedirs(p, exist_ok=True)
        path = os.path.join(p, fn)
        with open(path, "w", encoding="utf-8") as f:
            f.write(md)
        return FileResponse(path, filename=fn, media_type="text/markdown; charset=utf-8")
    return PlainTextResponse(md, media_type="text/markdown; charset=utf-8")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--host", type=str, default="0.0.0.0")
    args = ap.parse_args()
    LOG.info("=== DeepThinkCompStock P1 启动 port=%d ===", args.port)
    try:
        from services.stock_list import warmup_async
        warmup_async()
    except Exception as e:
        LOG.warning("stock_list 预热失败: %s", e)
    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
