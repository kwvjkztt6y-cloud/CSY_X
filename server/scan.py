"""每日信号扫描 + 定时任务入口逻辑。"""
import fcntl
import json
import logging
import logging.handlers
import os
import threading
from datetime import datetime

from . import backtest, config, db, refresh, screener, strategies, tactics

logger = logging.getLogger("ashare.scan")

SCAN_LOCK = threading.Lock()
SCAN_PROGRESS = {"running": False, "phase": "idle", "message": "", "total": 0, "done": 0,
                 "started_at": None, "updated_at": None, "result": None}


def _log_setup():
    if logger.handlers:
        return
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = logging.handlers.RotatingFileHandler(config.LOG_DIR / "daily_job.log",
                                              maxBytes=2 * 1024 * 1024, backupCount=3,
                                              encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    logger.propagate = False


def _sp(**kw):
    SCAN_PROGRESS.update(kw)
    SCAN_PROGRESS["updated_at"] = db.now_str()


def is_trading_day(day=None):
    """真实交易日历优先；不可用时工作日兜底并在 /api/status 标记 degraded。"""
    from . import trading_calendar
    day = day or datetime.now().strftime("%Y-%m-%d")
    return trading_calendar.is_trading_day(day)


GROUPS = {
    "s1": "龙头中位介入",
    "s2": "龙头回踏博弈",
    "s3": "双响炮",
}


def selected_tactic_ids():
    """用户在「战法库」保存的选择；返回 None 表示未保存过（走默认全集）。"""
    raw = db.get_meta("selected_tactics")
    if raw is None:
        return None
    try:
        ids = json.loads(raw)
    except Exception:
        return None
    lib = tactics.tactics_map()
    return [i for i in ids if i in lib and lib[i].get("auto")]


def all_group_ids(include_sell=False):
    """默认扫描组：自定义策略 + 用户选择的战法（未保存选择时用全部买入型战法）。"""
    ids = list(GROUPS.keys())
    sel = selected_tactic_ids()
    if sel is not None:
        return ids + sel
    for t in tactics.load_library()["tactics"]:
        if not t.get("auto"):
            continue
        if t.get("output") == "sell" and not include_sell:
            continue
        ids.append(t["id"])
    return ids


def _market_ctx(frames):
    """连板数、连板高度排名、涨跌停家数。"""
    turnover = {r["code"]: r["turnover"] for r in db.query(
        "SELECT code, turnover FROM snapshot WHERE turnover IS NOT NULL")}
    return tactics.build_market_ctx(frames, turnover)


def _save_signals(date, items, strategies_scanned=None, prune=False):
    now = db.now_str()
    recs = []
    for it in items:
        recs.append((date, it["strategy"], it["code"], it.get("name"), it.get("status"),
                     json.dumps(it.get("reasons", []), ensure_ascii=False),
                     it.get("buy_ref"), it.get("take_profit"), it.get("stop_loss"),
                     it.get("score"), json.dumps(it.get("extra", {}), ensure_ascii=False),
                     it.get("source") or it.get("book") or "自定义策略", now))
    if prune:
        # 全量扫描：先清掉当天旧信号，避免取消勾选的战法残留
        conn = db.get_conn()
        with db._write_lock:
            conn.execute("DELETE FROM signals WHERE date=?", (date,))
            conn.commit()
    elif strategies_scanned:
        qmarks = ",".join(["?"] * len(strategies_scanned))
        conn = db.get_conn()
        with db._write_lock:
            conn.execute("DELETE FROM signals WHERE date=? AND strategy IN (%s)" % qmarks,
                         (date, *strategies_scanned))
            conn.commit()
    db.upsert_many("signals", ["date", "strategy", "code", "name", "status", "reasons",
                               "buy_ref", "take_profit", "stop_loss", "score", "extra",
                               "source", "created_at"], recs, on_conflict=True)
    return len(recs)


def scan_market(groups=None, params=None, recent_days=1, write=True, filters=None):
    """逐组扫描全市场，返回 {group: [signals]}。groups 可含自定义策略与战法库 id。"""
    full_scan = groups is None
    groups = groups or all_group_ids()
    lib = tactics.tactics_map()
    date = refresh.data_date() or refresh.latest_trade_date()
    out = {}

    custom_groups = [g for g in groups if g in strategies.STRATEGY_MAP]
    tactic_groups = [g for g in groups if g in lib and lib[g].get("auto")]
    frames = {}
    if custom_groups or tactic_groups:
        _sp(phase="scan", message="加载全市场日线并计算指标…")
        frames = screener.load_frames(None, bars=320)
    ctx = _market_ctx(frames) if frames else {"boards": {}, "board_rank": {}, "market": {}}
    if frames:
        # 只扫「最后一根 K 线就是扫描日」的股票：数据源当日K线还没落库的股票跳过，
        # 否则会用上一交易日的K线算出信号、却记成当天的信号（价格与当日收盘自相矛盾）
        fresh = {c: v for c, v in frames.items()
                 if len(v[1]) and str(v[1]["date"].iloc[-1]) == date}
        if len(fresh) < len(frames):
            logger.warning("行情未更新到 %s：%d/%d 只股票最后一根K线不是当日，已跳过",
                           date, len(frames) - len(fresh), len(frames))
            frames = fresh
    _sp(message="已加载 %d 只，市场涨停 %d 家 / 跌停 %d 家"
        % (len(frames), ctx["market"].get("limit_up", 0), ctx["market"].get("limit_down", 0)))

    # 过滤类战法
    filter_ids = [f for f in (filters or []) if f in tactics.FILTERS]
    allowed = None
    gate_msg = ""
    if "cbd_sentiment" in (filters or []):
        ok, gate_msg = tactics.market_gate(ctx["market"],
                                           tactics.params_of(lib["cbd_sentiment"],
                                                             (params or {}).get("cbd_sentiment")))
        if not ok:
            logger.warning(gate_msg)
    if filter_ids and frames:
        allowed = set()
        for code, (name, df) in frames.items():
            if all(tactics.FILTERS[fid](df, tactics.params_of(lib[fid], (params or {}).get(fid)))
                   for fid in filter_ids):
                allowed.add(code)

    total = len(frames) * max(1, len(custom_groups) + len(tactic_groups))
    done = 0
    for sid in custom_groups:
        p = strategies._p(sid, (params or {}).get(sid))
        sigs = []
        for code, (name, df) in frames.items():
            done += 1
            if len(df) < 130:
                continue
            if allowed is not None and code not in allowed:
                continue
            since = max(0, len(df) - int(recent_days))
            try:
                for s in strategies.detect_one(sid, df, code, name, p, since=since):
                    s["source"] = "自定义策略"
                    sigs.append(s)
            except Exception as e:
                logger.warning("策略 %s 检测 %s 失败：%s", sid, code, e)
            if done % 300 == 0:
                _sp(done=done, total=total, message="%s：%d/%d" % (sid, done, total))
        out[sid] = sigs
        logger.info("策略 %s 命中 %d 只", sid, len(sigs))

    for tid in tactic_groups:
        t = lib[tid]
        sigs = []
        for code, (name, df) in frames.items():
            done += 1
            if len(df) < 30:
                continue
            if name and ("ST" in name.upper() or "退" in name):
                continue  # 战法默认剔除 ST / 退市整理
            if allowed is not None and code not in allowed:
                continue
            c2 = dict(ctx)
            c2["turnover"] = ctx.get("turnover_map", {}).get(code)
            try:
                sigs.extend(tactics.run_tactic(t, df, code, name, (params or {}).get(tid),
                                               c2, since=len(df) - int(recent_days)))
            except Exception as e:
                logger.warning("战法 %s 检测 %s 失败：%s", tid, code, e)
            if done % 400 == 0:
                _sp(done=done, total=total, message="%s：%d/%d" % (t["name"], done, total))
        out[tid] = sigs
        logger.info("战法 %s（%s）命中 %d 只", t["name"], t["book_name"], len(sigs))

    if write:
        merged = []
        for g, items in out.items():
            merged.extend(items)
        _save_signals(date, merged, list(out.keys()), prune=full_scan)
        db.set_meta("scan_market", json.dumps(ctx["market"], ensure_ascii=False))
        logger.info("信号落库 %d 条，日期 %s", len(merged), date)
    return out


SCAN_LOCK_FILE = config.DATA_DIR / "scan.lock"


def _acquire_file_lock():
    """跨进程锁：launchd 与网页内置调度同时触发时只允许一个扫描。"""
    try:
        fp = open(SCAN_LOCK_FILE, "w")
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fp.write("%d %s\n" % (os.getpid(), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        fp.flush()
        return fp
    except OSError:
        return None


def run_daily(refresh_data=True, groups=None, force=False, filters=None):
    """定时任务入口：刷新缓存 → 扫描 → 落库。"""
    _log_setup()
    if not SCAN_LOCK.acquire(blocking=False):
        logger.warning("已有扫描任务在运行，跳过本次")
        return {"ok": False, "message": "已有任务在运行"}
    lock_fp = _acquire_file_lock()
    if lock_fp is None:
        SCAN_LOCK.release()
        logger.warning("另一进程正在扫描（launchd 或网页触发），跳过本次")
        _sp(running=False, phase="skipped", message="另一进程正在扫描，本次跳过")
        return {"ok": False, "skipped": True, "message": "另一进程正在扫描，本次跳过"}
    try:
        _sp(running=True, phase="refresh", message="开始刷新数据…", done=0, total=0,
            started_at=db.now_str(), result=None)
        today = datetime.now().strftime("%Y-%m-%d")
        if not force and not is_trading_day(today):
            logger.info("%s 非交易日，跳过", today)
            _sp(running=False, phase="skipped", message="%s 非交易日，未生成信号" % today)
            return {"ok": True, "skipped": True, "message": "%s 非交易日" % today}

        if refresh_data:
            refresh.refresh_all(full=False, workers=8)
        data_date = refresh.data_date()
        _sp(phase="scan", message="数据日期 %s，开始扫描…" % data_date)
        result = scan_market(groups=groups or all_group_ids(), recent_days=1, write=True,
                             filters=filters)
        summary = {g: len(v) for g, v in result.items()}
        _sp(running=False, phase="done", message="完成：%s" % summary, result=summary)
        db.set_meta("last_scan_at", db.now_str())
        db.set_meta("last_scan_date", data_date or "")
        logger.info("每日扫描完成 %s", summary)
        return {"ok": True, "date": data_date, "summary": summary}
    except Exception as e:
        logger.exception("每日扫描失败")
        _sp(running=False, phase="error", message="失败：%s" % e)
        return {"ok": False, "message": str(e)}
    finally:
        try:
            fcntl.flock(lock_fp, fcntl.LOCK_UN)
            lock_fp.close()
        except Exception:
            pass
        SCAN_LOCK.release()


def scan_progress():
    return dict(SCAN_PROGRESS)


def query_signals(date=None, strategy=None, code=None, source=None):
    sql = "SELECT * FROM signals WHERE 1=1"
    params = []
    if date:
        sql += " AND date=?"
        params.append(date)
    else:
        row = db.query("SELECT MAX(date) AS d FROM signals")
        if row and row[0]["d"]:
            sql += " AND date=?"
            params.append(row[0]["d"])
    if strategy:
        sql += " AND strategy=?"
        params.append(strategy)
    if code:
        sql += " AND code=?"
        params.append(code)
    if source:
        sql += " AND source=?"
        params.append(source)
    rows = db.query(sql + " ORDER BY code", tuple(params))
    merged = {}
    for r in rows:
        code = r["code"]
        item = merged.setdefault(code, {
            "code": code, "name": r["name"], "date": r["date"],
            "strategies": [], "reasons": [], "buy_ref": r["buy_ref"],
            "take_profit": r["take_profit"], "stop_loss": r["stop_loss"],
            "score": r["score"], "status": r["status"],
            "sources": [],
        })
        item["strategies"].append({"id": r["strategy"], "status": r["status"],
                                   "buy_ref": r["buy_ref"], "take_profit": r["take_profit"],
                                   "stop_loss": r["stop_loss"], "score": r["score"],
                                   "source": r["source"]})
        if r["source"] and r["source"] not in item["sources"]:
            item["sources"].append(r["source"])
        try:
            for x in json.loads(r["reasons"] or "[]"):
                if x not in item["reasons"]:
                    item["reasons"].append(x)
        except Exception:
            pass
        if r["score"] and (item["score"] is None or r["score"] > item["score"]):
            item["score"] = r["score"]
    out = list(merged.values())
    out.sort(key=lambda x: (-(x["score"] or 0), x["code"]))
    return out


def signal_dates():
    return [r["date"] for r in db.query("SELECT DISTINCT date FROM signals ORDER BY date DESC LIMIT 60")]
