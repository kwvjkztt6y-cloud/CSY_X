"""FastAPI 应用：选股器 / 个股分析 / 每日信号 / 回测。"""
import io
import json
import logging
import math
import re
import threading
from datetime import datetime
from urllib.parse import quote

import numpy as np
import pandas as pd
from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import (backfill_monitor, backtest, channels, config, db, indicators, market,
               midday, portfolio, push_api, refresh, scan, scheduler, screener, sources,
               strategies, tactics, trading_calendar)
from .auth import AuthError, log_state as log_auth_state

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(name)s %(message)s")
logger = logging.getLogger("ashare.main")

app = FastAPI(title="A股选股与个股分析", version="1.0")


@app.exception_handler(AuthError)
async def _auth_error_handler(request, exc):
    return JSONResponse(status_code=exc.status,
                        content={"detail": exc.message, "code": exc.code},
                        headers={"WWW-Authenticate": "Bearer"})


@app.exception_handler(portfolio.ApiError)
async def _portfolio_error_handler(request, exc):
    content = {"detail": exc.detail, "code": exc.code}
    if exc.field:
        content["field"] = exc.field
    return JSONResponse(status_code=exc.status, content=content)


app.include_router(push_api.router)
db.init_db()
log_auth_state()
channels.load_from_env()

_pledge_cache = {"date": None, "map": {}}


def _clean(obj):
    if isinstance(obj, dict):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating, float)):
        f = float(obj)
        return None if (math.isnan(f) or math.isinf(f)) else round(f, 4)
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (pd.Timestamp,)):
        return str(obj)
    if isinstance(obj, float) and math.isnan(obj):
        return None
    return obj


@app.get("/")
def index():
    return FileResponse(str(config.WEB_DIR / "index.html"))


@app.get("/api/status")
def status(backfill_days: int = 10):
    conn = db.get_conn()
    counts = {
        "stocks": conn.execute("SELECT COUNT(*) c FROM stock").fetchone()["c"],
        "snapshot": conn.execute("SELECT COUNT(*) c FROM snapshot").fetchone()["c"],
        "daily": conn.execute("SELECT COUNT(*) c FROM daily").fetchone()["c"],
        "financial": conn.execute("SELECT COUNT(*) c FROM financial").fetchone()["c"],
        "signals": conn.execute("SELECT COUNT(*) c FROM signals").fetchone()["c"],
    }
    meta = db.get_meta_all()
    return _clean({
        "counts": counts,
        "data_date": refresh.data_date(),
        "latest_trade_date": refresh.latest_trade_date(),
        "snapshot_at": meta.get("snapshot_at"),
        "quote": midday.quote(),
        "daily": {"as_of": refresh.data_date()},
        "financial_period": meta.get("financial_period"),
        "financial_at": meta.get("financial_at"),
        "history_at": meta.get("history_at"),
        "last_refresh_at": meta.get("last_refresh_at"),
        "last_scan_at": meta.get("last_scan_at"),
        "last_scan_date": meta.get("last_scan_date"),
        "disclaimer": config.DISCLAIMER,
        "today": datetime.now().strftime("%Y-%m-%d"),
        "calendar": trading_calendar.calendar_status(),
        "backfill": backfill_monitor.status(days=backfill_days),
        "sources": [
            "行情快照/日线：腾讯财经（前复权）",
            "财务：东方财富业绩报表、资产负债表、现金流量表（akshare）",
            "资金：同花顺个股资金流向（akshare）",
            "估值分位：百度股市通（akshare）",
            "质押/解禁：东方财富（akshare）",
            "板块热点：东财行业归属（本地聚合日线）",
            "板块资金流：同花顺行业/概念资金流（全口径净额）",
            "涨停/炸板/跌停池：东方财富（push2ex）",
        ],
    })


@app.post("/api/refresh")
def api_refresh(body: dict = Body(default={})):
    if refresh.progress()["running"]:
        return {"ok": False, "message": "刷新任务正在运行"}
    full = bool(body.get("full"))

    def run():
        refresh.refresh_all(full=full)
    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "message": "已开始刷新" + ("（全量）" if full else "（增量）")}


@app.get("/api/refresh/progress")
def api_refresh_progress():
    p = refresh.progress()
    est = 0
    if p["running"] and p["phase"] == "history" and p["total"]:
        est = int(p["total"] * refresh.ESTIMATE["history_per_stock_sec"] / 8)
    return _clean(dict(p, estimate_total_sec=est))


@app.get("/api/conditions")
def api_conditions():
    return _clean({"conditions": screener.condition_meta(),
                   "defaults": screener.DEFAULT_CONDITIONS,
                   "strategies": strategies.STRATEGIES,
                   "financial_period": db.get_meta("financial_period"),
                   "new_stock_bars": config.NEW_STOCK_BARS})


@app.get("/api/industries")
def api_industries():
    rows = db.query("SELECT industry, COUNT(*) c FROM stock WHERE industry IS NOT NULL "
                    "AND industry != '' GROUP BY industry ORDER BY c DESC")
    return _clean([{"industry": r["industry"], "count": r["c"]} for r in rows])


@app.get("/api/market/sentiment")
def api_market_sentiment(force: bool = Query(False)):
    data = market.sentiment(force=force)
    q = midday.quote()
    if q["session"] == "midday":
        data = midday.sentiment_overlay(data)
    data = dict(data, quote=q)
    return _clean(data)


@app.get("/api/market/boards")
def api_market_boards(force: bool = Query(False)):
    data = market.sector_heat(force=force)
    q = midday.quote()
    if q["session"] == "midday":
        data = midday.boards_overlay(data)
    return _clean({
        "boards": [{k: v for k, v in b.items() if k != "members"} for b in data["boards"]],
        "as_of": data.get("as_of"), "dates": data.get("dates"),
        "caliber": data.get("caliber"),
        "quote": q,
        "today_caliber": "midday" if q["session"] == "midday" else "close",
        "history_caliber": "daily@%s" % (refresh.data_date() or "-"),
    })


@app.get("/api/market/limits")
def api_market_limits(force: bool = Query(False)):
    q = midday.quote()
    if q["session"] == "midday":
        data = midday.limit_lists()
    else:
        data = dict(market.limit_lists(force=force), pool_source="snapshot+eastmoney")
    data = dict(data, quote=q)
    return _clean(data)


@app.get("/api/market/boards/export")
def api_market_boards_export():
    data = market.sector_heat()
    cols = [("name", "板块"), ("pct_chg", "今日涨跌%"), ("pct_5d", "5日涨跌%"),
            ("pct_10d", "10日涨跌%"), ("streak", "连续走强天数"), ("up", "上涨家数"),
            ("down", "下跌家数"), ("limit_up", "涨停家数"), ("count", "成分股数"),
            ("amount_yi", "成交额(亿)"), ("net_yi", "资金净额(亿)"), ("leader_name", "领涨股"),
            ("leader_pct", "领涨股涨跌%")]
    rows = []
    for b in data["boards"]:
        leader = b.get("leader") or {}
        row = dict(b, leader_name=leader.get("name"), leader_pct=leader.get("pct_chg"))
        rows.append({zh: row.get(k) for k, zh in cols})
    df = pd.DataFrame(rows) if rows else pd.DataFrame(columns=[zh for _, zh in cols])
    note = "%s ｜ 数据日期 %s ｜ %s" % (config.DISCLAIMER, data.get("as_of"), data.get("caliber"))
    return _df_to_xlsx(df, "板块热点_%s.xlsx" % (data.get("as_of") or "latest"), note)


@app.get("/api/market/boards/{name}")
def api_market_board_members(name: str):
    res = market.board_members(name)
    if not res:
        raise HTTPException(404, "未找到板块 %s" % name)
    return _clean(res)


@app.get("/api/market/fundflow")
def api_market_fundflow(kind: str = "industry", period: str = "即时",
                        force: bool = Query(False)):
    return _clean(market.sector_fundflow(kind, period, force=force))


@app.get("/api/portfolio")
def api_portfolio():
    return _clean(portfolio.portfolio_list())


@app.post("/api/portfolio", status_code=201)
def api_portfolio_create(body: dict = Body(default={})):
    return _clean(portfolio.create_position(body))


# 明细路由需在 /api/portfolio/{pid} 之前注册（契约 §5.1）
@app.post("/api/portfolio/{pid}/lots", status_code=201)
def api_portfolio_lot_add(pid: int, body: dict = Body(default={})):
    return _clean(portfolio.add_lot(pid, body))


@app.patch("/api/portfolio/{pid}/lots/{lot_id}")
def api_portfolio_lot_patch(pid: int, lot_id: int, body: dict = Body(default={})):
    return _clean(portfolio.patch_lot(pid, lot_id, body))


@app.delete("/api/portfolio/{pid}/lots/{lot_id}")
def api_portfolio_lot_delete(pid: int, lot_id: int):
    return _clean(portfolio.delete_lot(pid, lot_id))


@app.patch("/api/portfolio/{pid}")
def api_portfolio_patch(pid: int, body: dict = Body(default={})):
    return _clean(portfolio.patch_position(pid, body))


@app.delete("/api/portfolio/{pid}")
def api_portfolio_delete(pid: int):
    return portfolio.delete_position(pid)


@app.get("/api/tactics")
def api_tactics():
    lib = tactics.load_library()
    stat = {"yes": 0, "partial": 0, "no": 0}
    for t in lib["tactics"]:
        for r in t.get("rules", []):
            stat[r.get("implementable", "yes")] = stat.get(r.get("implementable", "yes"), 0) + 1
    auto = [t for t in lib["tactics"] if t.get("auto")]
    sel = scan.selected_tactic_ids()
    return _clean({
        "books": lib["books"], "tactics": lib["tactics"],
        "manual_hints": lib.get("manual_hints", []),
        "stats": {"rules_total": sum(stat.values()), "yes": stat.get("yes", 0),
                  "partial": stat.get("partial", 0), "no": stat.get("no", 0),
                  "auto_tactics": len(auto)},
        "selection": {"ids": sel, "saved_at": db.get_meta("selected_tactics_at"),
                      "mode": "custom" if sel is not None else "default"},
    })


@app.get("/api/tactics/selection")
def api_tactic_selection():
    sel = scan.selected_tactic_ids()
    return _clean({"ids": sel or [], "saved_at": db.get_meta("selected_tactics_at"),
                   "mode": "custom" if sel is not None else "default"})


@app.post("/api/tactics/selection")
def api_tactic_selection_save(body: dict = Body(default={})):
    lib = tactics.tactics_map()
    ids = [i for i in (body.get("ids") or []) if i in lib and lib[i].get("auto")]
    db.set_meta("selected_tactics", json.dumps(ids, ensure_ascii=False))
    db.set_meta("selected_tactics_at", db.now_str())
    logger.info("战法选择已保存：%d 个（每日扫描将按此列表执行）", len(ids))
    return _clean({"ok": True, "count": len(ids), "ids": ids,
                   "saved_at": db.get_meta("selected_tactics_at"),
                   "scan_groups": [i for i in scan.all_group_ids() if i in lib]})


@app.post("/api/screener/run")
def api_screener(body: dict = Body(default={})):
    conditions = body.get("conditions") or {}
    strategies_sel = [s for s in (body.get("strategies") or []) if s in strategies.STRATEGY_MAP]
    lib = tactics.tactics_map()
    tactics_sel = [t for t in (body.get("tactics") or []) if t in lib]
    res = screener.run_screener(
        conditions,
        strategies_sel=strategies_sel,
        tactics_sel=tactics_sel,
        sort_by=body.get("sort_by", "hits"),
        sort_dir=body.get("sort_dir", "desc"),
        page=int(body.get("page", 1)),
        page_size=int(body.get("page_size", 20)),
        strategy_params=body.get("strategy_params"),
        tactic_params=body.get("tactic_params"),
        recent_days=int(body.get("recent_days", 3)),
    )
    res["manual_hints"] = tactics.manual_hints() if tactics_sel else []
    return _clean(res)


def _df_to_xlsx(df, filename, note=None):
    bio = io.BytesIO()
    with pd.ExcelWriter(bio, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="结果")
        if note:
            pd.DataFrame({"说明": [note]}).to_excel(writer, index=False, sheet_name="免责声明")
    bio.seek(0)
    headers = {"Content-Disposition": "attachment; filename*=UTF-8''%s"
               % quote(filename)}
    return StreamingResponse(
        bio, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers)


@app.post("/api/screener/export")
def api_screener_export(body: dict = Body(default={})):
    conditions = body.get("conditions") or {}
    strategies_sel = [s for s in (body.get("strategies") or []) if s in strategies.STRATEGY_MAP]
    lib = tactics.tactics_map()
    tactics_sel = [t for t in (body.get("tactics") or []) if t in lib]
    res = screener.run_screener(conditions, strategies_sel=strategies_sel,
                               tactics_sel=tactics_sel,
                               sort_by=body.get("sort_by", "hits"),
                               sort_dir=body.get("sort_dir", "desc"),
                               strategy_params=body.get("strategy_params"),
                               tactic_params=body.get("tactic_params"),
                               recent_days=int(body.get("recent_days", 3)),
                               need_all_rows=True)
    rows = res.get("rows", [])
    cols = [("code", "代码"), ("name", "名称"), ("industry", "行业"), ("price", "现价"),
            ("pct_chg", "涨跌幅%"), ("total_mv", "总市值(亿)"), ("pe", "PE"), ("pb", "PB"),
            ("turnover", "换手率%"), ("volume_ratio", "量比"), ("net_inflow", "资金净额(元)"),
            ("hits", "命中条件数"), ("hit_detail", "命中条件"), ("roe", "ROE%"),
            ("gross_margin", "毛利率%"), ("debt_ratio", "资产负债率%"),
            ("revenue_yoy", "营收同比%"), ("profit_yoy", "净利同比%"),
            ("ocf_profit", "现金流/净利"), ("growth_quarters", "连续增长季度"),
            ("fin_period", "财务报告期"), ("pe_pct", "PE历史分位%")]
    df = pd.DataFrame([{zh: (("、".join(r.get(k) or []) if isinstance(r.get(k), list)
                              else r.get(k))) for k, zh in cols} for r in rows])
    if df.empty:
        df = pd.DataFrame(columns=[zh for _, zh in cols])
    note = "%s ｜ 数据日期 %s ｜ 财报期 %s ｜ 战法规则来自用户提供的《超短之王》《金鼎必杀技》总结" % (
        config.DISCLAIMER, res.get("data_date"), res.get("financial_period"))
    name = "选股结果_%s.xlsx" % datetime.now().strftime("%Y%m%d_%H%M")
    return _df_to_xlsx(df, name, note)


@app.get("/api/strategies")
def api_strategies():
    return _clean(strategies.STRATEGIES)


def _resample(df, period):
    if period == "daily":
        return df
    d = df.copy()
    d["date"] = pd.to_datetime(d["date"])
    d = d.set_index("date")
    rule = "W-FRI" if period == "weekly" else "ME"
    agg_map = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    if "amount" in d.columns:
        agg_map["amount"] = "sum"
    d["trade_date"] = d.index           # 用周期内最后一个真实交易日作标签，避免出现未来日期
    agg_map["trade_date"] = "last"
    agg = d.resample(rule).agg(agg_map)
    agg = agg.dropna(subset=["close"]).reset_index(drop=True)
    agg["date"] = agg["trade_date"].dt.strftime("%Y-%m-%d")
    if "amount" not in agg.columns or agg["amount"].isna().all():
        agg["amount"] = agg["close"] * agg["volume"] * 100
    return agg


def _pledge_map():
    if _pledge_cache["date"] != refresh.today_str():
        try:
            _pledge_cache["map"] = sources.fetch_pledge_ratio()
            _pledge_cache["date"] = refresh.today_str()
        except Exception as e:
            logger.warning("质押数据失败：%s", e)
    return _pledge_cache["map"]


def _save_unlocks(code, rows):
    if not rows:
        return
    now = db.now_str()
    recs = [(code, r.get("date"), r.get("shares"), r.get("value_yi"),
             r.get("ratio_pct"), r.get("type"), "eastmoney", now) for r in rows
            if r.get("date")]
    conn = db.get_conn()
    with db._write_lock:
        conn.executemany(
            "INSERT OR REPLACE INTO stock_unlock(code,date,shares_yi,value_yi,ratio_pct,"
            "type,source,updated_at) VALUES(?,?,?,?,?,?,?,?)", recs)
        conn.commit()


def _unlocks_from_db(code):
    return [{"date": r["date"], "shares": r["shares_yi"], "value_yi": r["value_yi"],
             "ratio_pct": r["ratio_pct"], "type": r["type"]}
            for r in db.query("SELECT * FROM stock_unlock WHERE code=? "
                              "ORDER BY date LIMIT 5", (code,))]


def _stock_risks(code, name, fin_row, snapshot_row, goodwill, pledge, unlocks):
    risks = []
    nm = name or ""
    if "ST" in nm.upper():
        risks.append({"type": "ST 风险", "level": "高",
                      "detail": "当前简称含 ST，涨跌幅限制 ±5%，存在退市风险警示"})
    if "退" in nm:
        risks.append({"type": "退市整理", "level": "高", "detail": "简称含「退」，处于退市整理期"})
    if not risks:
        risks.append({"type": "ST / 退市", "level": "无", "detail": "简称未含 ST/退"})

    if goodwill is None:
        risks.append({"type": "商誉", "level": "未知",
                      "detail": "数据源不提供（东财资产负债表接口未返回该字段）"})
    elif goodwill < 1e6:
        risks.append({"type": "商誉", "level": "无", "detail": "最新报表商誉可忽略（< 0.01 亿元）"})
    else:
        risks.append({"type": "商誉", "level": "提示",
                      "detail": "最新报表商誉 %.2f 亿元（仅为报表科目，需结合总资产与减值测试判断）"
                                % (goodwill / 1e8)})

    if pledge is None:
        risks.append({"type": "股权质押", "level": "未知", "detail": "数据源未返回该股质押记录"})
    else:
        lvl = "高" if (pledge.get("ratio") or 0) >= 50 else ("中" if (pledge.get("ratio") or 0) >= 20 else "低")
        risks.append({"type": "股权质押", "level": lvl,
                      "detail": "质押比例 %.2f%%（数据日期 %s）" % (pledge.get("ratio") or 0,
                                                            pledge.get("date"))})

    if unlocks:
        u = unlocks[0]
        risks.append({"type": "限售解禁", "level": "提示",
                      "detail": "未来解禁 %d 条，最近 %s：%.2f 亿股，市值约 %.2f 亿元，占总市值 %.2f%%（%s）"
                                % (len(unlocks), u.get("date"), u.get("shares") or 0,
                                   u.get("value_yi") or 0, u.get("ratio_pct") or 0, u.get("type"))})
    else:
        risks.append({"type": "限售解禁", "level": "无/未知",
                      "detail": "东财解禁队列无未来记录（可能确无解禁，也可能该股无记录）"})

    risks.append({"type": "大股东减持", "level": "未知",
                  "detail": "数据源不提供（akshare 无稳定的按个股减持明细接口）"})
    return risks


@app.get("/api/stock/{code}")
def api_stock(code: str, period: str = Query("daily"), bars: int = Query(240)):
    code = code.strip().zfill(6)
    name_row = db.query("SELECT name, industry FROM stock WHERE code=?", (code,))
    name = name_row[0]["name"] if name_row else ""
    industry = name_row[0]["industry"] if name_row else None
    try:
        refresh.ensure_stock_data(code)
    except Exception as e:
        logger.warning("个股数据刷新失败 %s：%s", code, e)

    rows = db.query("SELECT date,open,high,low,close,volume,amount FROM daily WHERE code=? "
                    "ORDER BY date", (code,))
    if not rows:
        raise HTTPException(404, "未找到 %s 的日线数据，请先刷新缓存" % code)
    raw = pd.DataFrame([dict(r) for r in rows])
    df_all = indicators.prepare(raw, code=code, name=name)
    df = _resample(df_all[["date", "open", "high", "low", "close", "volume", "amount"]], period)
    d = indicators.prepare(df, code=code, name=name) if period != "daily" else df_all

    disp = d.tail(max(30, min(bars, len(d)))).reset_index(drop=True)

    def arr(col):
        return [None if (v is None or (isinstance(v, float) and math.isnan(v))) else round(float(v), 3)
                for v in disp[col].values]

    snap = {}
    q = midday.quote()
    try:
        if q["session"] == "midday":
            rows = db.query("SELECT * FROM snapshot_midday WHERE code=? AND date=?",
                            (code, q["date"]))
        else:
            rows = db.query("SELECT * FROM snapshot WHERE code=?", (code,))
    except Exception:
        rows = db.query("SELECT * FROM snapshot WHERE code=?", (code,))
    snap = db.row_to_dict(rows[0]) if rows else {}

    # 换手率：日线历史不含换手率字段，用「成交量 / 当前流通股本」估算（口径在界面标注）
    float_shares = None
    try:
        if snap.get("circ_mv") and snap.get("price"):
            float_shares = float(snap["circ_mv"]) * 1e8 / float(snap["price"])
    except Exception:
        float_shares = None
    turnover_arr = []
    for v in disp["volume"].values:
        if float_shares and v is not None and not (isinstance(v, float) and math.isnan(v)):
            turnover_arr.append(round(float(v) * 10000.0 / float_shares, 2))
        else:
            turnover_arr.append(None)

    kline = {
        "dates": [str(x) for x in disp["date"].values],
        "open": arr("open"), "high": arr("high"), "low": arr("low"), "close": arr("close"),
        "volume": arr("volume"), "amount": arr("amount"), "prev_close": arr("prev_close"),
        "turnover": turnover_arr, "turnover_estimated": float_shares is not None,
        "ma5": arr("ma5"), "ma10": arr("ma10"), "ma20": arr("ma20"), "ma60": arr("ma60"),
        "dif": arr("dif"), "dea": arr("dea"), "macd": arr("macd"),
        "k": arr("k"), "d": arr("d"), "j": arr("j"),
        "rsi6": arr("rsi6"), "rsi12": arr("rsi12"), "rsi24": arr("rsi24"),
        "pct": arr("pct"), "ampl": arr("ampl"),
    }

    fin_rows = db.query("SELECT * FROM financial WHERE code=? ORDER BY period DESC LIMIT 8", (code,))
    fin_list = []
    for r in fin_rows:
        fin_list.append({
            "period": r["period"], "revenue": r["revenue"], "revenue_yoy": r["revenue_yoy"],
            "net_profit": r["net_profit"], "profit_yoy": r["profit_yoy"],
            "gross_margin": r["gross_margin"], "roe": r["roe"], "eps": r["eps"],
            "debt_ratio": r["debt_ratio"], "ocf": r["ocf"],
        })
    fin_list.reverse()
    latest_fin = fin_rows[0] if fin_rows else None

    # 估值分位
    val_ok = refresh.ensure_valuation(code)
    valuation = {"available": val_ok}
    if val_ok:
        vrows = db.query("SELECT date, pe_ttm, pb FROM valuation WHERE code=? ORDER BY date", (code,))
        vdf = pd.DataFrame([dict(r) for r in vrows])
        if len(vdf):
            pe_now = snap.get("pe")
            pb_now = snap.get("pb")
            pe_pct = refresh.percentile_of(code, "pe_ttm", float(pe_now) if pe_now else None)
            pb_pct = refresh.percentile_of(code, "pb", float(pb_now) if pb_now else None)
            pe_vals = vdf["pe_ttm"].dropna()
            pb_vals = vdf["pb"].dropna()
            valuation.update({
                "dates": [str(x) for x in vdf["date"].values],
                "pe": [None if pd.isna(v) else round(float(v), 2) for v in vdf["pe_ttm"].values],
                "pb": [None if pd.isna(v) else round(float(v), 2) for v in vdf["pb"].values],
                "pe_now": pe_now, "pb_now": pb_now,
                "pe_pct": pe_pct, "pb_pct": pb_pct,
                "pe_p20": round(float(pe_vals.quantile(0.2)), 2) if len(pe_vals) else None,
                "pe_p50": round(float(pe_vals.quantile(0.5)), 2) if len(pe_vals) else None,
                "pe_p80": round(float(pe_vals.quantile(0.8)), 2) if len(pe_vals) else None,
                "pb_p20": round(float(pb_vals.quantile(0.2)), 2) if len(pb_vals) else None,
                "pb_p50": round(float(pb_vals.quantile(0.5)), 2) if len(pb_vals) else None,
                "pb_p80": round(float(pb_vals.quantile(0.8)), 2) if len(pb_vals) else None,
            })

    # 行业对比
    peers = {"available": False}
    if industry:
        prows = db.query(
            "SELECT s.code, s.name, s.industry, f.roe, f.revenue_yoy, f.profit_yoy,"
            " f.gross_margin, f.period FROM stock s LEFT JOIN financial f"
            " ON f.code=s.code AND f.period=(SELECT MAX(period) FROM financial WHERE code=s.code)"
            " WHERE s.industry=?", (industry,))
        plist = [dict(r) for r in prows if r["roe"] is not None]
        plist.sort(key=lambda x: -x["roe"])
        rank = next((i + 1 for i, x in enumerate(plist) if x["code"] == code), None)
        avg = round(float(np.mean([x["roe"] for x in plist])), 2) if plist else None
        peers = {"available": True, "industry": industry, "count": len(plist),
                 "rank": rank, "avg_roe": avg, "list": plist[:10]}

    # 风险
    pledge = _pledge_map().get(code)
    try:
        goodwill = sources.fetch_goodwill(code)
    except Exception:
        goodwill = None
    try:
        unlocks = sources.fetch_unlock(code)
    except Exception:
        unlocks = []
    _save_unlocks(code, unlocks)
    unlocks = _unlocks_from_db(code)
    risks = _stock_risks(code, name, latest_fin, snap, goodwill, pledge, unlocks)

    # 策略命中
    stg_out = []
    recent_signals = []
    for sid, sdef in strategies.STRATEGY_MAP.items():
        checker = strategies.CHECKERS[sid]
        try:
            chk = checker(df_all, len(df_all) - 1)
        except Exception as e:
            chk = {"ok": False, "rules": [{"name": "计算失败", "pass": False, "detail": str(e)}],
                   "info": {}}
        try:
            sigs = strategies.detect_one(sid, df_all, code, name, None,
                                         since=max(0, len(df_all) - 20))
        except Exception:
            sigs = []
        recent_signals.extend(sigs)
        stg_out.append({"id": sid, "name": sdef["name"], "hit": bool(chk["ok"]),
                        "rules": chk["rules"], "info": chk["info"],
                        "signals": sigs[-5:]})
    recent_signals.sort(key=lambda x: x["trigger_date"], reverse=True)

    kdj = {"k": kline["k"], "d": kline["d"], "j": kline["j"]}
    return _clean({
        "code": code, "name": name, "industry": industry,
        "period": period,
        "snapshot": snap,
        "kline": kline, "indicators": {"kdj": kdj},
        "financial": fin_list, "financial_period": db.get_meta("financial_period"),
        "valuation": valuation, "peers": peers, "risks": risks,
        "strategies": stg_out, "recent_signals": recent_signals,
        "quote": q,
        "meta": {"data_date": refresh.data_date(),
                 "quote_as_of": q.get("as_of"),
                 "daily_as_of": refresh.data_date(),
                 "updated_at": db.get_meta("snapshot_at") or db.get_meta("history_at"),
                 "snapshot_at": snap.get("updated"),
                 "financial_period": db.get_meta("financial_period"),
                 "disclaimer": config.DISCLAIMER,
                 "note": "财务为年初至今累计口径；技术指标为前复权日线计算。"},
    })


@app.get("/api/signals")
def api_signals(date: str = None, strategy: str = None, source: str = None):
    items = market.enrich_signals(scan.query_signals(date=date, strategy=strategy, source=source))
    target = date or (items[0]["date"] if items else None)
    mkt = db.get_meta("scan_market")
    return _clean({"date": target,
                   "items": items, "dates": scan.signal_dates(),
                   "market": json.loads(mkt) if mkt else None,
                   "scanned_at": db.get_meta("last_scan_at"),
                   "scanned_date": db.get_meta("last_scan_date"),
                   "manual_hints": tactics.manual_hints(),
                   "disclaimer": config.DISCLAIMER})


@app.get("/api/signals/export")
def api_signals_export(date: str = None, strategy: str = None, source: str = None):
    items = scan.query_signals(date=date, strategy=strategy, source=source)
    rows = []
    for it in items:
        for s in it["strategies"]:
            rows.append({
                "日期": it["date"], "来源": s.get("source") or "", "代码": it["code"],
                "名称": it["name"], "战法/策略ID": s["id"], "状态": s["status"],
                "买入参考价": s["buy_ref"], "止盈线": s["take_profit"], "止损价": s["stop_loss"],
                "形态评分": s["score"], "触发原因": "；".join(it["reasons"][:8]),
            })
    df = pd.DataFrame(rows)
    note = "%s ｜ 战法规则来自《超短之王》《金鼎必杀技》总结 ｜ 数据日期 %s" % (
        config.DISCLAIMER, items[0]["date"] if items else "-")
    return _df_to_xlsx(df, "每日信号_%s.xlsx" % (date or "latest"), note)


@app.post("/api/scan/run")
def api_scan_run(body: dict = Body(default={})):
    if scan.SCAN_PROGRESS.get("running"):
        return {"ok": False, "message": "扫描任务正在运行"}
    valid = set(scan.all_group_ids())
    groups = [g for g in (body.get("groups") or scan.all_group_ids()) if g in valid]
    force = bool(body.get("force", True))

    def run():
        scan.run_daily(refresh_data=bool(body.get("refresh", False)), groups=groups,
                       force=force, filters=body.get("filters") or [])
    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "message": "已开始扫描 %d 组（含战法库）" % len(groups)}


@app.get("/api/scan/progress")
def api_scan_progress():
    return _clean(scan.scan_progress())


@app.post("/api/backtest")
def api_backtest(body: dict = Body(default={})):
    sids = [s for s in (body.get("strategies") or ["s1", "s2", "s3"]) if s in strategies.STRATEGY_MAP]
    start = body.get("start") or "2025-01-01"
    end = body.get("end") or (refresh.data_date() or "2026-12-31")
    universe = body.get("universe", "top")
    limit = int(body.get("limit", 300))
    codes = body.get("codes")
    params = body.get("params") or {}
    res = backtest.run_backtest(sids, start, end, universe=universe, limit=limit,
                                params=params, codes=codes)
    res["disclaimer"] = config.DISCLAIMER
    return _clean(res)


@app.get("/api/backtest/export")
def api_backtest_export(strategies_q: str = "s1,s2,s3", start: str = "2025-01-01",
                        end: str = None, universe: str = "top", limit: int = 300):
    sids = [s for s in strategies_q.split(",") if s in strategies.STRATEGY_MAP]
    end = end or (refresh.data_date() or "2026-12-31")
    res = backtest.run_backtest(sids, start, end, universe=universe, limit=limit)
    df = pd.DataFrame(res["trades"])
    if not df.empty:
        df = df[["strategy_name", "code", "name", "trigger_date", "entry_date", "entry",
                 "exit_date", "exit", "ret", "days", "reason", "score"]]
        df.columns = ["策略", "代码", "名称", "触发日", "买入日", "买入价", "卖出日",
                      "卖出价", "收益%", "持有天数", "卖出原因", "形态分"]
    return _df_to_xlsx(df, "回测明细_%s.xlsx" % start, res["note"] + " ｜ " + config.DISCLAIMER)


@app.get("/api/schedule")
def api_schedule():
    from pathlib import Path
    plist = Path.home() / "Library/LaunchAgents/com.ashare.screener.daily.plist"
    log = config.LOG_DIR / "launchd.out.log"
    installed = plist.exists()
    log_tail = ""
    last_run = None
    if log.exists():
        last_run = datetime.fromtimestamp(log.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        with open(log, "r", errors="ignore") as f:
            lines = f.readlines()[-15:]
            log_tail = "".join(lines)
    err_log = config.LOG_DIR / "launchd.err.log"
    tcc_blocked = False
    if err_log.exists():
        with open(err_log, "r", errors="ignore") as f:
            err_tail = "".join(f.readlines()[-20:])
        tcc_blocked = "Operation not permitted" in err_tail
        if tcc_blocked:
            log_tail = (log_tail + "\n" + err_tail).strip()
    return _clean({"installed": installed, "plist": str(plist),
                   "schedule": "交易日 07:50 盘前生成 / 15:30 盘后 draft / 16:10 发布",
                   "log": str(log), "last_run": last_run, "log_tail": log_tail,
                   "in_app": scheduler.status(),
                   "tcc_blocked": tcc_blocked})


app.mount("/static", StaticFiles(directory=str(config.WEB_DIR)), name="static")


@app.on_event("startup")
def _startup():
    logger.info("A股选股器启动：http://%s:%s", config.HOST, config.PORT)
    scheduler.start()
