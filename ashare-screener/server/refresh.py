"""本地缓存刷新：快照 / 财务 / 资金 / 日线（分批 + 进度可见）。"""
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

import pandas as pd

from . import config, db, sources

logger = logging.getLogger("ashare.refresh")

_lock = threading.Lock()
PROGRESS = {
    "running": False, "phase": "idle", "total": 0, "done": 0, "errors": 0,
    "message": "未开始", "started_at": None, "updated_at": None, "eta_sec": None,
}

ESTIMATE = {
    "history_per_stock_sec": 0.42,
    "snapshot_total_sec": 12,
    "financial_total_sec": 45,
}


def _p_start(phase, total, message):
    with _lock:
        PROGRESS.update({
            "running": True, "phase": phase, "total": int(total), "done": 0,
            "errors": 0, "message": message,
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "eta_sec": None,
        })


def _p_tick(err=False, step=1):
    with _lock:
        PROGRESS["done"] += step
        if err:
            PROGRESS["errors"] += 1
        PROGRESS["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        done, total = PROGRESS["done"], PROGRESS["total"]
        if done > 0 and PROGRESS["started_at"]:
            elapsed = (datetime.now() - datetime.strptime(PROGRESS["started_at"], "%Y-%m-%d %H:%M:%S")).total_seconds()
            if done >= 5 and elapsed > 0:
                PROGRESS["eta_sec"] = int(elapsed / done * (total - done))


def _p_msg(msg):
    with _lock:
        PROGRESS["message"] = msg
        PROGRESS["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _p_end(ok=True, msg="完成"):
    with _lock:
        PROGRESS.update({"running": False, "phase": "done" if ok else "error",
                         "message": msg, "eta_sec": 0,
                         "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})


def progress():
    with _lock:
        return dict(PROGRESS)


def today_str():
    return datetime.now().strftime("%Y-%m-%d")


def _drop_incomplete_bar(df):
    """盘中（15:05 前）丢弃当日未收盘 K 线，保证技术指标口径一致。"""
    if df is None or len(df) == 0:
        return df
    now = datetime.now()
    if now.hour * 100 + now.minute < 1505 and str(df["date"].iloc[-1]) == now.strftime("%Y-%m-%d"):
        return df.iloc[:-1].reset_index(drop=True)
    return df


# ---------------------------------------------------------------- 交易日
def latest_trade_date():
    """数据源最新交易日（<= 今天）。优先交易日历，其次日线表最大值。"""
    cached = db.get_meta("trade_date")
    if cached and db.get_meta("trade_date_on") == today_str():
        return cached
    dates = db.get_meta("trade_dates")
    if not dates:
        ds = sources.fetch_trade_dates()
        if ds:
            db.set_meta("trade_dates", ",".join(ds[-400:]))
            dates = ",".join(ds[-400:])
    today = today_str()
    result = None
    if dates:
        past = [d for d in dates.split(",") if d <= today]
        if past:
            result = max(past)
    if not result:
        rows = db.query("SELECT MAX(date) AS d FROM daily")
        result = rows[0]["d"] if rows and rows[0]["d"] else today
    db.set_meta("trade_date", result)
    db.set_meta("trade_date_on", today)
    return result


def data_date():
    """缓存里最新的日线日期（实际数据截止日）。"""
    rows = db.query("SELECT MAX(date) AS d FROM daily")
    return rows[0]["d"] if rows and rows[0]["d"] else None


def target_trade_date():
    """增量同步的目标交易日：盘中取上一交易日，收盘后取当日。"""
    t = latest_trade_date()
    now = datetime.now()
    if t == now.strftime("%Y-%m-%d") and now.hour * 100 + now.minute < 1505:
        dates = (db.get_meta("trade_dates") or "").split(",")
        prev = [d for d in dates if d and d < t]
        if prev:
            return max(prev)
    return t


# ---------------------------------------------------------------- 快照
SNAPSHOT_COLUMNS = [
    "code", "name", "price", "pct_chg", "change", "volume", "amount", "amplitude",
    "high", "low", "open", "prev_close", "volume_ratio", "turnover", "pe", "pb",
    "total_mv", "circ_mv", "limit_up", "limit_down", "updated",
]
SNAPSHOT_DAILY_SELECT = """
INSERT INTO snapshot_daily(code,date,name,price,pct_chg,change,volume,amount,
  amplitude,high,low,open,prev_close,volume_ratio,turnover,pe,pb,total_mv,circ_mv,
  limit_up,limit_down,updated,src)
SELECT code,? ,name,price,pct_chg,change,volume,amount,
  amplitude,high,low,open,prev_close,volume_ratio,turnover,pe,pb,total_mv,circ_mv,
  limit_up,limit_down,updated,'live'
FROM snapshot
WHERE true
ON CONFLICT(code,date) DO UPDATE SET
  name=excluded.name, price=excluded.price, pct_chg=excluded.pct_chg,
  change=excluded.change, volume=excluded.volume, amount=excluded.amount,
  amplitude=excluded.amplitude, high=excluded.high, low=excluded.low,
  open=excluded.open, prev_close=excluded.prev_close,
  volume_ratio=excluded.volume_ratio, turnover=excluded.turnover,
  pe=excluded.pe, pb=excluded.pb, total_mv=excluded.total_mv,
  circ_mv=excluded.circ_mv, limit_up=excluded.limit_up,
  limit_down=excluded.limit_down, updated=excluded.updated,
  src=CASE WHEN src='rebuild_daily' THEN 'live' ELSE src END
"""


def _set_meta_tx(conn, key, value):
    conn.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def _prune_snapshot_history():
    keep = int(config.SNAPSHOT_RETENTION_DAYS or 0)
    if keep <= 0:
        return 0
    conn = db.get_conn()
    with db._write_lock:
        cur = conn.execute(
            "DELETE FROM snapshot_daily WHERE date < ("
            "SELECT date FROM snapshot_daily GROUP BY date ORDER BY date DESC "
            "LIMIT 1 OFFSET ?)", (keep - 1,))
        conn.commit()
        return max(0, cur.rowcount)


def refresh_snapshot(force=False):
    if not force and db.get_meta("snapshot_on") == today_str():
        n = db.query("SELECT COUNT(*) AS c FROM snapshot")[0]["c"]
        if n > 100:
            _p_msg("快照当日已缓存，跳过（%d 只）" % n)
            return n
    _p_start("snapshot", 0, "拉取全市场行情快照…")
    universe = sources.fetch_universe()
    universe = [(c, n) for c, n in universe if c.startswith(config.A_SHARE_PREFIX)]
    if not universe:
        _p_end(False, "股票池为空，请检查网络")
        return 0
    names = dict(universe)
    _p_msg("股票池 %d 只，拉取行情…" % len(universe))

    rows = sources.fetch_snapshot([c for c, _ in universe])
    now = db.now_str()
    recs = []
    for r in rows:
        if r["code"] not in names:
            continue
        recs.append((r["code"], r["name"], r["price"], r["pct_chg"], r["change"],
                     r["volume"], r["amount"], r["amplitude"], r["high"], r["low"],
                     r["open"], r["prev_close"], r["volume_ratio"], r["turnover"],
                     r["pe"], r["pb"], r["total_mv"], r["circ_mv"], r["limit_up"],
                     r["limit_down"], r["updated"]))

    snapshot_on = today_str()
    full = len(recs) >= config.SNAPSHOT_MIN_ROWS
    conn = db.get_conn()
    history_error = None
    with db._write_lock:
        try:
            with conn:
                placeholders = ",".join(["?"] * len(SNAPSHOT_COLUMNS))
                conn.executemany(
                    "INSERT OR REPLACE INTO snapshot(%s) VALUES(%s)"
                    % (",".join(SNAPSHOT_COLUMNS), placeholders), recs)
                if not config.SNAPSHOT_HISTORY:
                    # L1 回滚：保持 v1.2.4 行为
                    _set_meta_tx(conn, "snapshot_on", snapshot_on)
                    _set_meta_tx(conn, "snapshot_at", now)
                    _set_meta_tx(conn, "snapshot_count", len(recs))
                elif not full:
                    # 部分快照：页面可用，但不入历史、不设 snapshot_on
                    _set_meta_tx(conn, "snapshot_partial_on", snapshot_on)
                    _set_meta_tx(conn, "snapshot_count", len(recs))
                else:
                    conn.execute("SAVEPOINT snapshot_daily")
                    try:
                        conn.execute(SNAPSHOT_DAILY_SELECT, (snapshot_on,))
                        conn.execute("RELEASE snapshot_daily")
                    except Exception as e:
                        conn.execute("ROLLBACK TO snapshot_daily")
                        conn.execute("RELEASE snapshot_daily")
                        history_error = e
                        logger.exception("snapshot_daily 双写失败")
                        _set_meta_tx(conn, "snapshot_history_error",
                                     "%s: %s" % (type(e).__name__, e))
                    if history_error is None:
                        _set_meta_tx(conn, "snapshot_on", snapshot_on)
                        _set_meta_tx(conn, "snapshot_at", now)
                        _set_meta_tx(conn, "snapshot_count", len(recs))
                        conn.execute("DELETE FROM meta WHERE key='snapshot_history_error'")
        except Exception:
            logger.exception("快照写入失败")
            _p_end(False, "行情快照写入失败")
            return 0

    stock_rows = []
    for code, name in universe:
        market = "sh" if code.startswith(("6", "9")) else "sz"
        stock_rows.append((code, name, market, now))
    db.upsert_many("stock", ["code", "name", "market", "updated"], stock_rows, on_conflict=True)

    if config.SNAPSHOT_HISTORY and full and history_error is None:
        _prune_snapshot_history()
    if history_error is not None:
        _p_end(False, "行情快照完成但历史双写失败：%s" % history_error)
        return len(recs)
    if not full:
        _p_end(True, "行情快照部分完成：%d 只（未达 %d，不入历史）"
               % (len(recs), config.SNAPSHOT_MIN_ROWS))
        logger.warning("snapshot 部分快照 %d 只，未写 snapshot_daily", len(recs))
        return len(recs)
    _p_end(True, "行情快照完成：%d 只" % len(recs))
    logger.info("snapshot 完成 %d 只", len(recs))
    return len(recs)


# ---------------------------------------------------------------- 财务
def refresh_financials(force=False, periods=None):
    periods = periods or config.recent_quarter_periods(8)
    cached = set((db.get_meta("fin_periods") or "").split(","))
    todo = [p for p in periods if force or (p not in cached and db.get_meta("fin_period_fail_" + p) != today_str())]
    if not todo:
        _p_msg("财务数据当日已缓存，跳过")
        return 0

    _p_start("financial", len(todo) + 2, "拉取财务数据（%d 个报告期）…" % len(todo))
    total = 0
    industries = {}
    for period in todo:
        try:
            _p_msg("业绩报表 %s…" % period)
            df = sources.fetch_yjbb(period)
            if len(df) == 0:
                _p_tick(err=True)
                continue
            recs = []
            for _, r in df.iterrows():
                recs.append((r["code"], period, r["eps"], r["revenue"], r["revenue_yoy"],
                             r["net_profit"], r["profit_yoy"], r["bps"], r["roe"],
                             r["gross_margin"], r["ocf_ps"], None, None,
                             str(r["announce_date"]) if r["announce_date"] else None, db.now_str()))
                ind = r.get("industry")
                if isinstance(ind, str) and ind.strip() and ind.strip() not in ("None", "nan"):
                    industries.setdefault(r["code"], ind.strip())
            db.upsert_many("financial", ["code", "period", "eps", "revenue", "revenue_yoy",
                                         "net_profit", "profit_yoy", "bps", "roe", "gross_margin",
                                         "ocf_ps", "debt_ratio", "ocf", "announce_date", "updated"],
                           recs, on_conflict=True)
            total += len(recs)
            cached.add(period)
            db.set_meta("fin_periods", ",".join(sorted(cached, reverse=True)))
            logger.info("financial %s 写入 %d 行", period, len(recs))
        except Exception as e:
            logger.error("financial %s 失败：%s", period, e)
            db.set_meta("fin_period_fail_" + period, today_str())
        _p_tick()

    # 资产负债率 / 经营现金流（最新一期）
    latest = periods[0]
    for label, fn, cols in (("资产负债表", sources.fetch_zcfz, ["debt_ratio"]),
                            ("现金流量表", sources.fetch_xjll, ["ocf"])):
        try:
            _p_msg("拉取%s %s…" % (label, latest))
            df = fn(latest)
            if len(df) > 0:
                col = cols[0]
                conn = db.get_conn()
                with db._write_lock:
                    conn.executemany("UPDATE financial SET %s=? WHERE code=? AND period=?" % col,
                                     [(r[col], r["code"], latest) for _, r in df.iterrows()])
                    conn.commit()
                logger.info("%s 更新 %d 行", label, len(df))
        except Exception as e:
            logger.error("%s 失败：%s", label, e)
        _p_tick()

    # 行业归属
    if industries:
        conn = db.get_conn()
        with db._write_lock:
            conn.executemany("UPDATE stock SET industry=? WHERE code=?",
                             [(v, k) for k, v in industries.items()])
            conn.commit()

    db.set_meta("financial_at", db.now_str())
    db.set_meta("financial_period", latest)
    _p_end(True, "财务数据完成：%d 行" % total)
    return total


# ---------------------------------------------------------------- 资金
def refresh_fundflow(force=False):
    if not force and db.get_meta("fundflow_on") == today_str():
        n = db.query("SELECT COUNT(*) AS c FROM fundflow")[0]["c"]
        if n > 100:
            _p_msg("资金数据当日已缓存，跳过")
            return n
    _p_start("fundflow", 1, "拉取同花顺个股资金流向…")
    try:
        flow = sources.fetch_fundflow()
        now = db.now_str()
        recs = [(c, v["net_inflow"], v["amount"], v["turnover"], now) for c, v in flow.items()]
        db.upsert_many("fundflow", ["code", "net_inflow", "amount", "turnover", "updated"],
                       recs, on_conflict=True)
        db.set_meta("fundflow_on", today_str())
        db.set_meta("fundflow_at", now)
        _p_tick()
        _p_end(True, "资金流向完成：%d 只" % len(recs))
        return len(recs)
    except Exception as e:
        logger.error("资金流向失败：%s", e)
        _p_end(False, "资金流向失败：%s" % e)
        return 0


# ---------------------------------------------------------------- 行业
def refresh_industries(force=False):
    """行业归属：从东财业绩报表「所处行业」回填（最新期可能为空，往前回溯）。"""
    if not force and db.get_meta("industry_at") == today_str():
        coverage = db.query("SELECT COUNT(*) c FROM stock WHERE industry IS NOT NULL AND industry!=''")[0]["c"]
        if coverage > 3000:
            return coverage
    total = 0
    for period in config.recent_quarter_periods(6):
        try:
            df = sources.fetch_yjbb(period)
            if len(df) == 0:
                continue
            mapping = {}
            for _, r in df.iterrows():
                ind = r.get("industry")
                if isinstance(ind, str) and ind.strip() and ind.strip() not in ("None", "nan"):
                    mapping[r["code"]] = ind.strip()
            if not mapping:
                continue
            conn = db.get_conn()
            with db._write_lock:
                conn.executemany("UPDATE stock SET industry=? WHERE code=?",
                                 [(v, k) for k, v in mapping.items()])
                conn.commit()
            total = max(total, len(mapping))
            coverage = db.query("SELECT COUNT(*) c FROM stock WHERE industry IS NOT NULL AND industry!=''")[0]["c"]
            logger.info("行业回填 %s：%d 条，覆盖 %d", period, len(mapping), coverage)
            if coverage > 4500:
                break
        except Exception as e:
            logger.warning("行业回填 %s 失败：%s", period, e)
    db.set_meta("industry_at", today_str())
    return db.query("SELECT COUNT(*) c FROM stock WHERE industry IS NOT NULL AND industry!=''")[0]["c"]


# ---------------------------------------------------------------- 日线
def _last_dates():
    rows = db.query("SELECT code, MAX(date) AS d FROM daily GROUP BY code")
    return {r["code"]: r["d"] for r in rows}


def refresh_history(full=False, codes=None, workers=8, bars=None):
    """分批拉取日线。full=True 全量；否则只补缺失/过期股票（增量）。"""
    bars = bars or config.HISTORY_BARS
    tdate = target_trade_date()
    all_codes = [r["code"] for r in db.query("SELECT code FROM stock ORDER BY code")]
    if codes:
        all_codes = [c for c in all_codes if c in set(codes)] or list(codes)
    last = _last_dates()

    if full:
        targets = all_codes
    else:
        targets = [c for c in all_codes if last.get(c) is None or last.get(c) < tdate]
    total = len(targets)
    if total == 0:
        _p_msg("日线数据已是最新（%s）" % tdate)
        return 0

    _p_start("history", total, "拉取日线：%d 只待补（并发 %d）" % (total, workers))
    conn = db.get_conn()
    done = 0

    def work(code):
        need_full = full or last.get(code) is None or (bars and len(str(last.get(code))) == 0)
        start = None
        n = bars
        if not need_full:
            try:
                start_dt = datetime.strptime(last[code], "%Y-%m-%d") - timedelta(days=8)
                start = start_dt.strftime("%Y-%m-%d")
                n = 40
            except Exception:
                start = None
        df = sources.fetch_kline(code, bars=n, start_date=start)
        df = _drop_incomplete_bar(df)
        if len(df) == 0:
            raise RuntimeError("empty kline")
        recs = [(code, r["date"], r["open"], r["high"], r["low"], r["close"],
                 r["volume"], r["amount"]) for _, r in df.iterrows()]
        with db._write_lock:
            conn.executemany(
                "INSERT INTO daily(code,date,open,high,low,close,volume,amount) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(code,date) DO UPDATE SET "
                "open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close, "
                "volume=excluded.volume, amount=excluded.amount", recs)
            conn.commit()
        return len(recs)

    ok = 0
    errs = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(work, c): c for c in targets}
        for fu in as_completed(futures):
            code = futures[fu]
            try:
                fu.result()
                ok += 1
                _p_tick()
            except Exception as e:
                errs.append(code)
                _p_tick(err=True)
                logger.warning("日线 %s 失败：%s", code, e)
                # 首次全量失败 -> 退避重试一次
                time.sleep(0.2)
    db.set_meta("history_at", db.now_str())
    db.set_meta("history_date", data_date() or "")
    _p_end(True, "日线完成：成功 %d / 失败 %d（最新交易日 %s）" % (ok, len(errs), tdate))
    logger.info("history 完成 ok=%d err=%d", ok, len(errs))
    return ok


def ensure_stock_data(code, days=760):
    """确保单只股票日线存在且新鲜（分析页用）。"""
    tdate = target_trade_date()
    row = db.query("SELECT MAX(date) AS d FROM daily WHERE code=?", (code,))
    d = row[0]["d"] if row and row[0]["d"] else None
    if d and d >= tdate:
        return True
    df = sources.fetch_kline(code, bars=days)
    df = _drop_incomplete_bar(df)
    if len(df) == 0:
        return False
    recs = [(code, r["date"], r["open"], r["high"], r["low"], r["close"], r["volume"], r["amount"])
            for _, r in df.iterrows()]
    db.upsert_many("daily", ["code", "date", "open", "high", "low", "close", "volume", "amount"],
                   recs, on_conflict=True)
    return True


def refresh_all(full=False, workers=8):
    """全量刷新（快照→财务→资金→日线）。供手动按钮与定时任务复用。"""
    try:
        _p_msg("1/4 行情快照…")
        refresh_snapshot(force=True)
        _p_msg("2/4 财务数据…")
        refresh_financials()
        refresh_industries()
        _p_msg("3/4 资金流向…")
        refresh_fundflow(force=True)
        _p_msg("4/4 日线历史…")
        refresh_history(full=full, workers=workers)
        db.set_meta("last_refresh_at", db.now_str())
        return {"ok": True, "message": "刷新完成"}
    except Exception as e:
        logger.exception("刷新失败")
        _p_end(False, "刷新失败：%s" % e)
        return {"ok": False, "message": str(e)}


# ---------------------------------------------------------------- 估值分位
def ensure_valuation(code, force=False):
    """缓存单只股票近 5 年 PE/PB 序列（当日只拉一次）。"""
    key = "valuation_on_" + code
    if not force and db.get_meta(key) == today_str():
        return True
    try:
        df = sources.fetch_valuation(code)
        if len(df) == 0:
            db.set_meta(key, today_str())
            return False
        recs = [(code, str(r["date"]), r["pe_ttm"], r["pb"]) for _, r in df.iterrows()]
        db.upsert_many("valuation", ["code", "date", "pe_ttm", "pb"], recs, on_conflict=True)
        # 只保留近 5 年
        db.get_conn().execute("DELETE FROM valuation WHERE code=? AND date < ?",
                              (code, str(int(today_str()[:4]) - 6) + today_str()[4:]))
        db.get_conn().commit()
        db.set_meta(key, today_str())
        return True
    except Exception as e:
        logger.warning("估值分位 %s 失败：%s", code, e)
        return False


def percentile_of(code, column, value=None):
    """当前值在近 5 年序列中的分位（0-100）。"""
    rows = db.query("SELECT %s AS v FROM valuation WHERE code=? AND %s IS NOT NULL ORDER BY date" % (column, column), (code,))
    vals = [r["v"] for r in rows if r["v"] is not None]
    if len(vals) < 60:
        return None
    if value is None:
        value = vals[-1]
    if value is None:
        return None
    import bisect
    vals_sorted = sorted(vals)
    pos = bisect.bisect_left(vals_sorted, value)
    return round(pos / len(vals_sorted) * 100, 1)
