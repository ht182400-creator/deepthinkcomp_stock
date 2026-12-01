# -*- coding: utf-8 -*-
"""modules/analysis —— 分析管线（P2）。

job: 后台线程跑 current_candidates(B) → 持仓卡/推荐/自动调仓 → 落盘 txt/html/md
状态: ANALYSIS 全局 dict（running/message/percent/result），供 API 轮询
"""
import os
import sys
import json
import threading
import subprocess
from datetime import datetime

# 确保 modules/strategy 可导入
_HERE = os.path.dirname(os.path.abspath(__file__))       # .../modules/analysis
_MODULES = os.path.dirname(_HERE)                         # .../modules
_ROOT = os.path.dirname(_MODULES)                         # 项目根
_STRAT = os.path.join(_MODULES, "strategy")
for _p in (_ROOT, _STRAT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import regime_layer2_backtest as R  # noqa: E402
from modules.holdings import holdings as H  # noqa: E402

DATA_DIR = os.path.join(_ROOT, "data")
ACTION_LOG_FILE = os.path.join(DATA_DIR, "action_log.json")
LOG_FILE = os.path.join(DATA_DIR, "logs", "analyze.log")
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

ANALYSIS = {"running": False, "message": "", "percent": 0,
            "last_result": None, "last_ts": None}


def log_line(s):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {s}"
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    return line


def get_action_log():
    if os.path.exists(ACTION_LOG_FILE):
        try:
            with open(ACTION_LOG_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def _save_action_log(items):
    tmp = ACTION_LOG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ACTION_LOG_FILE)


def _auto_rebalance(cards, holdings, settings, res, actions):
    """自动跟踪：清仓→移除、加仓→+newpos，写 action_log。"""
    newpos = settings.get("newpos", 5000)
    holdings_map = {h["code"]: h for h in holdings}
    changed = []
    for card in cards:
        code = card["code"]
        if card["advice"] == "清仓":
            changed.append(dict(code=code, name=card["name"], op="卖出",
                                detail=f"金额 {card['amount']:.0f} → 0（清仓）"))
        elif card["advice"] == "加仓":
            old = holdings_map[code]["amount"]
            holdings_map[code]["amount"] = old + newpos
            changed.append(dict(code=code, name=card["name"], op="加仓",
                                detail=f"金额 {old:.0f} → {old+newpos:.0f}（+新建仓预算）"))
        else:
            changed.append(dict(code=code, name=card["name"], op="维持",
                                detail=f"金额 {card['amount']:.0f} 不变"))
    if changed:
        actions.append(dict(ts=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            signal=res["signal_date"], items=changed))
        holdings = [h for h in holdings if h["code"] not in
                    {c["code"] for c in cards if c["advice"] == "清仓"}]
        H._save(H.HOLDINGS_FILE, holdings)
    _save_action_log((actions + get_action_log())[:200])
    log_line(f"自动调仓: {len(changed)} 项变更")
    return holdings


def _persist_dashboard(res, txt, cmp_out=None):
    """落盘 txt + 生成 dashboard html（保持与老项目行为一致）。

    cmp_out 为外部已算好的 write_compare 结果（含 history）；传入时不再重复计算，
    否则会多跑 3 次历史周计算（每次都要遍历全市场）。
    """
    txt_path = os.path.join(DATA_DIR, f"live_buy_list_{res['signal_date']}.txt")
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(txt + "\n")
    log_line(f"已写 txt: {txt_path}")
    # 同步刷新"本周 vs 上周/前 3 周"对比：复用已算好的 res 只重算历史周，
    # 保证看板 ①③(本周) 与 ②(历史对比) 数据同源，避免混用过期 live_compare.json
    try:
        import live_compare as LC
        if cmp_out is None:
            cmp_out = LC.write_compare(res)
        log_line(f"live_compare.json 已刷新（history {len(cmp_out.get('history') or [])} 周）")
    except Exception as e:
        log_line(f"live_compare 刷新失败: {e}")
    try:
        dashboard_py = os.path.join(_ROOT, "modules", "strategy", "build_dashboard.py")
        if os.path.exists(dashboard_py):
            r = subprocess.run([sys.executable, dashboard_py],
                               cwd=_ROOT, capture_output=True, text=True, timeout=180)
            log_line("dashboard html 已刷新" if r.returncode == 0
                     else f"dashboard 刷新失败 rc={r.returncode} {r.stderr[:120]}")
        else:
            log_line("[warn] build_dashboard.py 未迁移，跳过 html 生成")
    except Exception as e:
        log_line(f"dashboard 落盘异常: {e}")


def _progress_heartbeat(stop_event, start=5, end=52, hint_seconds=24):
    """
    构建宇宙是同步阻塞调用（约 20 秒，首次读全市场 .day + gbbq 前复权），
    期间主流程不更新 ANALYSIS，前端 SSE 会一直收到 5%，用户误以为卡死。
    本线程在阻塞期间按估计时间推进进度并明示已耗时；current_candidates 返回后
    由 finally 里的 stop_event.set() 收回控制权，绝不覆盖后续真实进度。
    """
    import time
    t0 = time.time()
    while not stop_event.wait(0.8):
        elapsed = time.time() - t0
        pct = min(end, start + int(elapsed / hint_seconds * (end - start)))
        ANALYSIS["percent"] = pct
        ANALYSIS["message"] = (
            f"构建宇宙 (读取通达信 .day 前复权)... 已用 {int(elapsed)}s，首次约需 20-30s"
        )


def run_analyze(force_refresh=False, auto_track=False):
    """后台线程入口。"""
    try:
        ANALYSIS["running"] = True
        ANALYSIS["message"] = "构建宇宙 (读取通达信 .day 前复权)..."
        ANALYSIS["percent"] = 5
        log_line(f"开始分析 force_refresh={force_refresh} auto_track={auto_track}")

        settings = H.get_settings()
        cash = settings.get("cash", 50000)
        N = settings.get("N", 4)

        # 心跳线程只在 current_candidates 阻塞期间工作，之后立即停止
        stop_hb = threading.Event()
        hb = threading.Thread(target=_progress_heartbeat, args=(stop_hb,), daemon=True)
        hb.start()
        try:
            res = R.current_candidates(scheme="B", cash=cash, N=N)
        finally:
            stop_hb.set()
        ANALYSIS["percent"] = 60
        ANALYSIS["message"] = "生成持仓操作卡..."

        holdings = H.get_holdings()
        cards = H.build_cards(res, holdings)
        selected_recs, recommends = H.build_recommends(res, holdings, cash, N)

        actions = []
        if auto_track and settings.get("auto_track"):
            ANALYSIS["message"] = "自动跟踪调仓..."
            holdings = _auto_rebalance(cards, holdings, settings, res, actions)

        # 本周 vs 前 3 周：只算一次，Web「② 本周推荐」与 HTML 看板共用同一份数据。
        # 放在 result 构建前，便于把 history 一并返回给前端。
        ANALYSIS["percent"] = 80
        ANALYSIS["message"] = "生成历史周对比（前 3 周）..."
        cmp_out = {}
        try:
            import live_compare as LC
            cmp_out = LC.write_compare(res)
            log_line(f"live_compare 已刷新（history {len(cmp_out.get('history') or [])} 周）")
        except Exception as e:
            log_line(f"live_compare 生成失败: {e}")

        result = dict(
            ts=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            signal_date=res["signal_date"], regime_up=res["regime_up"],
            scheme=res["scheme"], n_stocks=res["n_stocks"],
            cards=cards, recommends=recommends,
            selected_recommends=selected_recs,
            summary=H.build_summary(res, cards, selected_recs, recommends),
            # 最近 4 个信号日快照（老 → 新），前端据此算"前 3 周进出"
            history=cmp_out.get("history") or [],
        )
        ANALYSIS["last_result"] = result
        ANALYSIS["last_ts"] = result["ts"]
        ANALYSIS["percent"] = 100
        ANALYSIS["message"] = "分析完成"
        log_line(f"分析完成 signal={res['signal_date']} 持仓{len(cards)} 推荐{len(recommends)}")

        # 落盘 txt + dashboard html
        try:
            txt = R.format_live_report(res)
            _persist_dashboard(res, txt, cmp_out)
        except Exception as e:
            log_line(f"落盘 dashboard 异常: {e}")
    except Exception as e:
        log_line(f"分析异常: {e}")
        ANALYSIS["message"] = f"异常: {e}"
    finally:
        ANALYSIS["running"] = False


def submit(force_refresh=False, auto_track=False):
    if ANALYSIS["running"]:
        return False
    t = threading.Thread(target=run_analyze,
                         args=(force_refresh, auto_track), daemon=True)
    t.start()
    log_line(f"提交分析任务 force_refresh={force_refresh} auto_track={auto_track}")
    return True
