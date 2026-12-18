"""盘中档（kind=midday）：11:32 采集、临时 K 线战法、quote 会话与盘后复核。

口径（契约 v1.6.0）：
- 11:32 以东财全量快照为主源、腾讯为备源，落 snapshot_midday / midday_pool；
- 只写 snapshot_midday / midday_pool / signal_intraday / intraday_recon，绝不写
  snapshot / snapshot_daily / signals / signal_outcome，也不改 snapshot_on；
- 盘中战法用「今开 + 上午高低 + 现价」拼内存临时 K 线（半日量 ×2），跳过 S1；
- quote 段实时计算会话，不缓存。
"""
import json
import logging
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from . import config, db, indicators, strategies, tactics

logger = logging.getLogger("ashare.midday")

KIND = "midday"
MIDDAY_MINUTE = 11 * 60 + 32
NOTICE_MINUTE = 11 * 60 + 45
LATE_END_MINUTE = 11 * 60 + 50
CLOSE_MINUTE = 15 * 60 + 5

COVERAGE_MIN = 95.0
SIGNAL_LIMIT = 5
SAME_INDUSTRY_MAX = 2
VOLUME_BASIS = "half_day_x2"
SIGNAL_NOTE = "盘中信号，收盘复核，可能失效"
ADJUST_TOL = 0.20
RETENTION_DAYS = 60

SNAPSHOT_COLUMNS = [
    "code", "date", "name", "price", "pct_chg", "change", "volume", "amount",
    "amplitude", "high", "low", "open", "prev_close", "volume_ratio", "turnover",
    "pe", "pb", "total_mv", "circ_mv", "limit_up", "limit_down", "updated", "source",
]

POOL_TABLES = {"zt": "涨停", "zb": "炸板", "dt": "跌停"}
_POOL_FIELDS = ("name", "pct_chg", "price", "amount", "turnover", "industry", "boards",
                "seal_amount", "first_seal", "last_seal", "break_times", "stat",
                "amplitude")


def today_str():
    return datetime.now().strftime("%Y-%m-%d")


def _now_min(now):
    return now.hour * 60 + now.minute


def _r1(v):
    return None if v is None else round(float(v), 1)


def _r2(v):
    return None if v is None else round(float(v), 2)


def _meta_key(day):
    return "midday_snapshot:%s" % day


def snapshot_meta(day):
    raw = db.get_meta(_meta_key(day))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _snapshot_rows(day):
    try:
        row = db.query("SELECT COUNT(*) c FROM snapshot_midday WHERE date=?", (day,))
        return int(row[0]["c"]) if row else 0
    except Exception:
        return 0


def coverage_of(day, meta=None):
    meta = meta if meta is not None else snapshot_meta(day)
    if meta and meta.get("coverage") is not None:
        return _r1(meta["coverage"])
    n = _snapshot_rows(day)
    total = int((meta or {}).get("expected") or 0)
    if not total:
        try:
            total = int(db.query("SELECT COUNT(*) c FROM stock")[0]["c"])
        except Exception:
            total = 0
    if not total:
        return None
    return _r1(n / float(total) * 100.0)


def _prev_trade_date(day):
    from . import push
    return push._prev_trade_date(day)


def has_midday_data(day):
    return _snapshot_rows(day) > 0


# ---------------------------------------------------------------- quote 段
def _prev_close_as_of(prev):
    snap_on = db.get_meta("snapshot_on")
    snap_at = str(db.get_meta("snapshot_at") or "")
    if snap_on == prev and snap_at[:10] == prev:
        return snap_at
    return "%s 15:00:00" % prev


def quote(now=None):
    """§2.1 quote 段：服务端每次请求实时计算。"""
    now = now or datetime.now()
    from . import push
    today = now.strftime("%Y-%m-%d")
    now_min = _now_min(now)
    trading = push.is_trading_day(today)

    snap_on = db.get_meta("snapshot_on")
    snap_at = str(db.get_meta("snapshot_at") or "")
    snap_min = 0
    try:
        snap_min = int(snap_at[11:13]) * 60 + int(snap_at[14:16])
    except Exception:
        snap_min = 0
    close_ok = bool(snap_on == today and snap_at[:10] == today
                    and snap_min >= 15 * 60 and now_min >= CLOSE_MINUTE)

    meta = snapshot_meta(today)
    rows = _snapshot_rows(today) if trading else 0
    cov = coverage_of(today, meta) if meta else None
    captured_ok = str((meta or {}).get("captured_at") or "")[:10] == today
    midday_ok = bool(trading and rows > 0 and cov is not None and captured_ok
                     and float(cov) >= COVERAGE_MIN and now_min >= MIDDAY_MINUTE)

    pools = (meta or {}).get("pools") or {}
    pool_missing = bool(meta and rows and all(int(pools.get(k) or 0) == 0
                                              for k in ("zt", "zb", "dt")))
    index_missing = bool(meta and rows and not (meta or {}).get("indexes"))

    if close_ok:
        return {"session": "close", "as_of": snap_at, "date": snap_on,
                "coverage": None, "source": "snapshot", "degraded": False,
                "reason": None}
    if midday_ok:
        reason = "POOL_MISSING" if pool_missing else ("INDEX_MISSING" if index_missing else None)
        return {"session": "midday", "as_of": meta.get("captured_at"),
                "date": today, "coverage": cov,
                "source": meta.get("source") or "eastmoney",
                "degraded": bool(reason), "reason": reason}

    prev = _prev_trade_date(today) or today
    result = {"session": "prev_close", "as_of": _prev_close_as_of(prev), "date": prev,
              "coverage": None,
              "source": "snapshot" if db.get_meta("snapshot_on") == prev else "none",
              "degraded": False, "reason": None}
    if not trading:
        result["reason"] = "NO_TRADING_DAY"
        return result
    if now_min >= MIDDAY_MINUTE:
        result["degraded"] = True
        if not meta or rows == 0 or cov is None:
            result["reason"] = "MIDDAY_MISSING"
        elif float(cov) < COVERAGE_MIN:
            result["reason"] = "MIDDAY_INCOMPLETE"
        else:
            result["reason"] = "MIDDAY_MISSING"
    return result


def payload_quote(day):
    """payload 内 quote：盘中数据可用时固定 midday，否则 prev_close。"""
    meta = snapshot_meta(day)
    cov = coverage_of(day, meta) if meta else None
    if meta and cov is not None and float(cov) >= COVERAGE_MIN:
        pools = (meta or {}).get("pools") or {}
        pool_missing = all(int(pools.get(k) or 0) == 0 for k in ("zt", "zb", "dt"))
        index_missing = not (meta or {}).get("indexes")
        reason = "POOL_MISSING" if pool_missing else ("INDEX_MISSING" if index_missing else None)
        return {"session": "midday", "as_of": meta.get("captured_at"), "date": day,
                "coverage": cov, "source": meta.get("source") or "eastmoney",
                "degraded": bool(reason), "reason": reason}
    prev = _prev_trade_date(day) or day
    return {"session": "prev_close", "as_of": _prev_close_as_of(prev), "date": prev,
            "coverage": None, "source": "snapshot" if db.get_meta("snapshot_on") == prev
            else "none", "degraded": True,
            "reason": "MIDDAY_INCOMPLETE" if meta else "MIDDAY_MISSING"}


# ---------------------------------------------------------------- 11:32 采集
def _expected_codes():
    rows = db.query("SELECT code, name FROM stock ORDER BY code")
    codes = [r["code"] for r in rows]
    if codes:
        return codes
    try:
        from . import sources
        universe = sources.fetch_universe()
        codes = [c for c, _ in universe if str(c).startswith(config.A_SHARE_PREFIX)]
    except Exception as e:
        logger.warning("盘中股票池获取失败：%s", e)
    return codes


def _snapshot_records(rows, codes, source, now, day):
    names = set(codes)
    recs = []
    for r in rows:
        code = str(r.get("code") or "").zfill(6)
        if code not in names:
            continue
        amount = r.get("amount")
        if source == "tencent" and amount is not None:
            amount = float(amount) * 10000.0     # 腾讯成交额为万元
        recs.append((
            code, day, r.get("name"), r.get("price"), r.get("pct_chg"), r.get("change"),
            r.get("volume"), amount, r.get("amplitude"), r.get("high"), r.get("low"),
            r.get("open"), r.get("prev_close"), r.get("volume_ratio"), r.get("turnover"),
            r.get("pe"), r.get("pb"), r.get("total_mv"), r.get("circ_mv"),
            r.get("limit_up"), r.get("limit_down"), now, source,
        ))
    return recs


def _write_pools(day, pools, now):
    recs = []
    for pool, items in (pools or {}).items():
        if pool not in POOL_TABLES:
            continue
        for it in items or []:
            code = str(it.get("code") or "").zfill(6)
            recs.append((day, pool, code, it.get("name"), it.get("pct_chg"),
                         it.get("price"), it.get("amount"), it.get("turnover"),
                         it.get("industry"), it.get("boards"), it.get("seal_amount"),
                         it.get("first_seal"), it.get("last_seal"),
                         it.get("break_times"), it.get("stat"), it.get("amplitude"),
                         "eastmoney", now))
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("DELETE FROM midday_pool WHERE date=?", (day,))
        if recs:
            conn.executemany(
                "INSERT OR REPLACE INTO midday_pool(date,pool,code,name,pct_chg,price,amount,"
                "turnover,industry,boards,seal_amount,first_seal,last_seal,break_times,stat,"
                "amplitude,source,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", recs)
        conn.commit()
    return {k: len(v or []) for k, v in (pools or {}).items() if k in POOL_TABLES}


def capture(trade_date=None, now=None, force=False):
    """11:32 拉取快照/指数/池子并落 midday 表；不触碰 snapshot*。"""
    now = now or datetime.now()
    day = trade_date or now.strftime("%Y-%m-%d")
    from . import push
    if not push.is_trading_day(day):
        raise push.NonTradingDay("%s 非交易日，不执行盘中采集" % day)
    meta = snapshot_meta(day)
    if meta and not force:
        return dict(meta, skipped=True)

    codes = _expected_codes()
    expected = len(codes)
    rows, source, errors = [], None, []
    try:
        from . import sources
        rows = sources.fetch_snapshot_em(codes)
        source = "eastmoney"
    except Exception as e:
        errors.append("eastmoney:%s" % str(e)[:80])
        logger.warning("东财快照失败，切换腾讯备源：%s", e)
    if not rows or (expected and len(rows) < expected * 0.95):
        try:
            from . import sources
            backup = sources.fetch_snapshot(codes)
            if len(backup or []) > len(rows):
                rows, source = backup, "tencent"
        except Exception as e:
            errors.append("tencent:%s" % str(e)[:80])
            logger.error("腾讯备源快照失败：%s", e)
    if not rows:
        source = "none"

    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    recs = _snapshot_records(rows, codes, source or "none", now_str, day)
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("DELETE FROM snapshot_midday WHERE date=?", (day,))
        if recs:
            conn.executemany(
                "INSERT OR REPLACE INTO snapshot_midday(%s) VALUES(%s)"
                % (",".join(SNAPSHOT_COLUMNS), ",".join(["?"] * len(SNAPSHOT_COLUMNS))),
                recs)
        conn.commit()

    pools = {}
    try:
        from . import sources
        pools = sources.fetch_limit_pools(day)
    except Exception as e:
        errors.append("pools:%s" % str(e)[:80])
        logger.warning("盘中涨跌停池获取失败：%s", e)
    pool_counts = _write_pools(day, pools, now_str)

    indexes, index_source = [], "none"
    try:
        from . import market
        indexes = market._index_quotes() or []
        index_source = "tencent"
    except Exception as e:
        errors.append("indexes:%s" % str(e)[:80])
        logger.warning("盘中指数获取失败：%s", e)

    received = len(recs)
    coverage = _r1(received / float(expected) * 100.0) if expected else None
    status = "ok" if coverage is not None and coverage >= COVERAGE_MIN else "partial"
    if received == 0:
        status = "failed"
    meta = {
        "date": day, "expected": expected, "received": received,
        "coverage": coverage, "source": source or "none", "captured_at": now_str,
        "status": status, "pools": pool_counts, "indexes": len(indexes),
        "index_source": index_source, "index_quotes": indexes,
        "errors": errors,
    }
    db.set_meta(_meta_key(day), json.dumps(meta, ensure_ascii=False))
    db.set_meta("midday_on", day)
    db.set_meta("midday_at", now_str)
    db.set_meta("midday_coverage", "" if coverage is None else coverage)
    db.set_meta("midday_source", source or "none")
    prune()
    return meta


# ---------------------------------------------------------------- 临时 K 线 + 战法
def _daily_bars(codes, daily_date):
    start = (datetime.strptime(daily_date, "%Y-%m-%d") - timedelta(days=800)
             ).strftime("%Y-%m-%d")
    rows = db.query(
        "SELECT code,date,open,high,low,close,volume,amount FROM daily "
        "WHERE code IN (%s) AND date>=? AND date<=? ORDER BY code,date"
        % ",".join(["?"] * len(codes)), tuple(codes) + (start, daily_date))
    out = {}
    for r in rows:
        out.setdefault(r["code"], []).append(dict(r))
    return out


def _temp_frame(bars, snap, ratio, trade_date):
    recs = []
    for b in bars:
        recs.append({
            "date": b["date"],
            "open": (b["open"] or 0) * ratio, "high": (b["high"] or 0) * ratio,
            "low": (b["low"] or 0) * ratio, "close": (b["close"] or 0) * ratio,
            "volume": b["volume"], "amount": b["amount"],
        })
    vol = float(snap["volume"] or 0) * 2.0          # 半日量 ×2
    recs.append({
        "date": trade_date, "open": snap["open"], "high": snap["high"],
        "low": snap["low"], "close": snap["price"], "volume": vol,
        "amount": float(snap["amount"] or 0) * 2.0,
    })
    return pd.DataFrame(recs)


def _boards_at(df):
    lim = df["is_limit"].values
    n, i = 0, len(df) - 1
    while i >= 0 and bool(lim[i]):
        n += 1
        i -= 1
    return n


def _ctx_for(code, df, snap, pool_meta):
    boards = _boards_at(df)
    return {
        "code": code,
        "board_rank": {code: 1 if boards > 0 else 999},
        "boards": {code: boards},
        "turnover_map": {code: snap.get("turnover")},
        "turnover": snap.get("turnover"),
        "market": {"limit_up": int((pool_meta or {}).get("zt") or 0),
                   "limit_down": int((pool_meta or {}).get("dt") or 0)},
    }


def _candidate(code, name, industry, strategy, strategy_name, score, key, key_type,
               snap, matched_at):
    return {
        "code": code, "name": name or "", "industry": industry or "未分类",
        "strategy": strategy, "strategy_name": strategy_name or strategy,
        "price": _r2(snap["price"]), "pct_chg": _r2(snap["pct_chg"]),
        "key_level": _r2(key), "key_level_type": key_type,
        "score": round(float(score or 0), 2), "matched_at": matched_at,
        "signal_phase": "intraday", "provisional": True,
        "volume_basis": VOLUME_BASIS, "note": SIGNAL_NOTE,
    }


def build_signals(trade_date, chunk=400):
    """用今开 + 上午高低 + 现价拼临时 K 线（仅内存），跑 S2/S3 与书内战法。"""
    from . import push
    day = trade_date
    row = db.query("SELECT MAX(date) AS d FROM daily WHERE date<?", (day,))
    daily_date = row[0]["d"] if row else None
    if not daily_date:
        raise push.DataNotReady("%s 之前无日线数据，盘中数据未就绪" % day)
    snaps = [dict(r) for r in db.query(
        "SELECT * FROM snapshot_midday WHERE date=? ORDER BY code", (day,))]
    meta = snapshot_meta(day) or {}
    matched_at = meta.get("captured_at") or "%s 11:32:00" % day
    stats = {"s1_skipped": 1, "history": 0, "adjust": 0, "detect": 0, "anomaly": 0,
             "count": 0, "total": len(snaps)}
    if not snaps:
        _save_signals(day, [], stats)
        return []

    lib = {k: v for k, v in tactics.tactics_map().items()
           if v.get("auto") and v.get("output") == "buy"}
    ind_map = {r["code"]: (r["industry"] or "未分类")
               for r in db.query("SELECT code, industry FROM stock")}
    pool_meta = meta.get("pools") or {}
    picked = []
    for i in range(0, len(snaps), chunk):
        part = snaps[i:i + chunk]
        codes = [s["code"] for s in part]
        bars_map = _daily_bars(codes, daily_date)
        for snap in part:
            code = snap["code"]
            name = snap.get("name") or ""
            industry = ind_map.get(code) or "未分类"
            price = snap.get("price")
            high, low, open_ = snap.get("high"), snap.get("low"), snap.get("open")
            prev = snap.get("prev_close")
            if price is None or open_ is None or high is None or low is None or not prev:
                stats["anomaly"] += 1
                continue
            if not (float(low) <= float(price) <= float(high)):
                stats["anomaly"] += 1
                continue
            bars = bars_map.get(code) or []
            if len(bars) < 30:
                stats["history"] += 1
                continue
            last_close = bars[-1].get("close")
            if not last_close:
                stats["history"] += 1
                continue
            ratio = float(prev) / float(last_close)
            if abs(ratio - 1.0) > ADJUST_TOL:
                stats["adjust"] += 1
                continue
            try:
                raw = _temp_frame(bars, snap, ratio, day)
                df = indicators.prepare(raw, code=code, name=name)
            except Exception:
                stats["detect"] += 1
                continue
            last = len(df) - 1
            ctx = _ctx_for(code, df, snap, pool_meta)
            found = []
            try:
                if len(df) >= 32:
                    r2 = strategies.check_s2(df, last)
                    if r2.get("ok"):
                        info = r2["info"]
                        found.append(("s2", strategies.STRATEGY_MAP["s2"]["name"],
                                      info.get("ma21") or info.get("support"),
                                      "support", 60.0))
            except Exception:
                stats["detect"] += 1
            try:
                if len(df) >= 131:
                    r3 = strategies.check_s3(df, last)
                    if r3.get("info"):
                        info = r3["info"]
                        found.append(("s3", strategies.STRATEGY_MAP["s3"]["name"],
                                      info.get("stop_loss"), "support",
                                      float(info.get("score") or 0)))
            except Exception:
                stats["detect"] += 1
            for tid, t in lib.items():
                try:
                    sigs = tactics.run_tactic(t, df, code, name, None, ctx, since=last)
                except Exception:
                    stats["detect"] += 1
                    continue
                for sig in sigs:
                    key = sig.get("stop_loss")
                    if key is None or float(key) <= 0:
                        key = float(min(df["low"].values[-5:]))
                    found.append((tid, t.get("name") or tid, key, "support",
                                  float(sig.get("score") or 0)))
            seen = set()
            for sid, sname, key, ktype, score in found:
                if sid == "s1" or sid in seen:
                    continue
                if key is None or float(key) <= 0:
                    continue
                seen.add(sid)
                picked.append(_candidate(code, name, industry, sid, sname, score,
                                         key, ktype, snap, matched_at))

    picked.sort(key=lambda x: (-x["score"], x["code"]))
    items, per_ind = [], {}
    for cand in picked:
        if len(items) >= SIGNAL_LIMIT:
            break
        ind = cand["industry"]
        if per_ind.get(ind, 0) >= SAME_INDUSTRY_MAX:
            continue
        if any(x["code"] == cand["code"] and x["strategy"] == cand["strategy"]
               for x in items):
            continue
        items.append(cand)
        per_ind[ind] = per_ind.get(ind, 0) + 1
    stats["count"] = len(items)
    _save_signals(day, items, stats)
    logger.info("盘中信号 %s：%d 只（跳过 s1；历史不足 %d / 复权异常 %d / 检测异常 %d）",
                day, len(items), stats["history"], stats["adjust"], stats["detect"])
    return items


def _save_signals(day, items, stats):
    now = db.now_str()
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("DELETE FROM signal_intraday WHERE trade_date=?", (day,))
        if items:
            conn.executemany(
                "INSERT OR REPLACE INTO signal_intraday(trade_date,code,name,industry,"
                "strategy,strategy_name,price,pct_chg,key_level,key_level_type,score,"
                "matched_at,volume_basis,note,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(day, x["code"], x["name"], x["industry"], x["strategy"],
                  x["strategy_name"], x["price"], x["pct_chg"], x["key_level"],
                  x["key_level_type"], x["score"], x["matched_at"], x["volume_basis"],
                  x["note"], now) for x in items])
        conn.commit()
    db.set_meta("midday_signals:%s" % day, json.dumps(stats, ensure_ascii=False))


def signal_stats(day):
    raw = db.get_meta("midday_signals:%s" % day)
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {}


def load_signals(day):
    try:
        rows = db.query("SELECT * FROM signal_intraday WHERE trade_date=? "
                        "ORDER BY score DESC, code", (day,))
    except Exception:
        return []
    out, per_ind = [], {}
    for r in rows:
        if r["strategy"] == "s1":
            continue
        if len(out) >= SIGNAL_LIMIT:
            break
        ind = r["industry"] or "未分类"
        if per_ind.get(ind, 0) >= SAME_INDUSTRY_MAX:
            continue
        per_ind[ind] = per_ind.get(ind, 0) + 1
        out.append({k: r[k] for k in (
            "code", "name", "industry", "strategy", "strategy_name", "price",
            "pct_chg", "key_level", "key_level_type", "matched_at", "signal_phase",
            "provisional", "volume_basis", "note") if k in r.keys()})
        item = out[-1]
        item.setdefault("signal_phase", "intraday")
        item["provisional"] = True
        item.setdefault("volume_basis", VOLUME_BASIS)
        item.setdefault("note", SIGNAL_NOTE)
    return out


# ---------------------------------------------------------------- 盘后复核
def reconcile(intraday_date, close_date):
    """(code,strategy) 匹配盘中与盘后，落 intraday_recon；返回条目。"""
    msg = db.query("SELECT payload_json FROM push_message WHERE trade_date=? AND kind='midday'"
                   " AND status='published' ORDER BY id DESC LIMIT 1", (intraday_date,))
    intraday = []
    if msg:
        try:
            payload = json.loads(msg[0]["payload_json"])
            sec = next((s for s in payload.get("sections") or []
                        if s.get("type") == "intraday_signals"), None)
            intraday = (sec or {}).get("items") or []
        except Exception:
            intraday = []
    if not intraday:
        try:
            conn = db.get_conn()
            with db._write_lock:
                conn.execute("DELETE FROM intraday_recon WHERE intraday_date=?",
                             (intraday_date,))
                conn.commit()
        except Exception:
            pass
        return []

    close_rows = db.query("SELECT code, close FROM daily WHERE date=?", (close_date,))
    closes = {r["code"]: r["close"] for r in close_rows}
    sig_rows = db.query("SELECT code, name, strategy, score FROM signals WHERE date=?",
                        (close_date,))
    close_keys = {(r["code"], r["strategy"]) for r in sig_rows}
    names = {r["code"]: r["name"] for r in sig_rows}
    inds = {r["code"]: r["industry"] for r in db.query("SELECT code, industry FROM stock")}

    rows = []
    keys = set()
    for it in intraday:
        code, sid = it["code"], it["strategy"]
        keys.add((code, sid))
        price = it.get("price")
        close = closes.get(code)
        key_level = it.get("key_level") or 0
        if close is None:
            status, reason = "invalidated", "data_missing"
        elif close < float(key_level):
            status, reason = "invalidated", "broke_key_level"
        elif (code, sid) in close_keys:
            status, reason = "continued", None
        else:
            status, reason = "invalidated", "not_matched_at_close"
        diff = (abs(float(close) / float(price) - 1.0)
                if close is not None and price else None)
        rows.append((intraday_date, close_date, code, it.get("name") or names.get(code),
                     it.get("industry") or inds.get(code), sid, price, _r2(close),
                     status, reason, round(diff, 4) if diff is not None else None,
                     db.now_str()))
    for r in sig_rows:
        if (r["code"], r["strategy"]) in keys:
            continue
        close = closes.get(r["code"])
        rows.append((intraday_date, close_date, r["code"], r["name"],
                     inds.get(r["code"]), r["strategy"], None,
                     _r2(close), "new", None, None, db.now_str()))
    conn = db.get_conn()
    try:
        with db._write_lock:
            conn.execute("DELETE FROM intraday_recon WHERE intraday_date=?", (intraday_date,))
            conn.executemany(
                "INSERT OR REPLACE INTO intraday_recon(intraday_date,trade_date,code,name,"
                "industry,strategy,intraday_price,close_price,status,reason,abs_diff,"
                "computed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            conn.commit()
    except Exception as e:
        logger.warning("盘后复核落库失败（表未就绪，仅返回内存结果）：%s", e)
    return rows


def build_review(intraday_date, close_date):
    """盘后 intraday_review 段；前一日无盘中信号时返回 None。"""
    try:
        rows = [dict(r) for r in db.query(
            "SELECT * FROM intraday_recon WHERE intraday_date=?", (intraday_date,))]
    except Exception:
        rows = []
    if not rows:
        rows = [dict(zip(
            ("intraday_date", "trade_date", "code", "name", "industry", "strategy",
             "intraday_price", "close_price", "status", "reason", "abs_diff", "computed_at"),
            r)) for r in reconcile(intraday_date, close_date)]
    if not rows:
        return None
    counts = {"continued": 0, "invalidated": 0, "new": 0}
    for r in rows:
        if r["status"] in counts:
            counts[r["status"]] += 1
    invalidated = [r for r in rows if r["status"] == "invalidated"]
    invalidated.sort(key=lambda x: -(x.get("abs_diff") or 0))
    new = [r for r in rows if r["status"] == "new"]
    scores = {(r["code"], r["strategy"]): (r["score"] or 0)
              for r in db.query("SELECT code, strategy, score FROM signals WHERE date=?",
                                (close_date,))}
    new.sort(key=lambda x: (-(scores.get((x["code"], x["strategy"])) or 0), x["code"]))
    prev_close = {}
    prow = db.query("SELECT MAX(date) d FROM daily WHERE date<?", (close_date,))
    prev_day = prow[0]["d"] if prow else None
    if prev_day:
        for r in db.query("SELECT code, close FROM daily WHERE date=?", (prev_day,)):
            prev_close[r["code"]] = r["close"]

    def item(r):
        out = {"code": r["code"], "name": r["name"], "industry": r["industry"],
               "strategy": r["strategy"], "status": r["status"],
               "intraday_price": r.get("intraday_price"),
               "close_price": r.get("close_price"), "reason": r.get("reason")}
        if r["status"] == "new":
            out["intraday_price"] = None
            if r.get("close_price") is not None and prev_close.get(r["code"]):
                out["pct_chg"] = round(
                    (float(r["close_price"]) / float(prev_close[r["code"]]) - 1) * 100, 2)
        return out

    return {"type": "intraday_review", "date": intraday_date, "counts": counts,
            "invalidated": [item(r) for r in invalidated[:5]],
            "new": [item(r) for r in new[:3]]}


# ---------------------------------------------------------------- 接口数据切换
def limit_lists():
    """盘中涨跌停池视图（与 market.limit_lists 同构）。"""
    day = today_str()
    rows = db.query("SELECT * FROM midday_pool WHERE date=? ORDER BY pool, boards DESC",
                    (day,))
    out = {"up": [], "dn": [], "zb": []}
    for r in rows:
        key = {"zt": "up", "dt": "dn", "zb": "zb"}.get(r["pool"])
        if not key:
            continue
        out[key].append({
            "code": r["code"], "name": r["name"], "pct_chg": r["pct_chg"],
            "price": r["price"], "limit_price": None,
            "boards": r["boards"], "seal_yi": round((r["seal_amount"] or 0) / 1e8, 2)
            if r["seal_amount"] is not None else None,
            "last_seal": r["last_seal"], "is_st": "ST" in (r["name"] or "").upper(),
            "source": "东财盘中池", "type": POOL_TABLES.get(r["pool"], r["pool"]),
        })
    return {"date": day, "stat_time": "%s 11:32:00" % day,
            "up": out["up"], "dn": out["dn"], "zb": out["zb"],
            "counts": {"zt": len(out["up"]), "dt": len(out["dn"]), "zb": len(out["zb"])},
            "pool_source": "midday_pool"}


def sentiment_overlay(data):
    day = today_str()
    rows = db.query("SELECT code, name, pct_chg, amount, limit_up, limit_down, price "
                    "FROM snapshot_midday WHERE date=?", (day,))
    live = [r for r in rows if r["pct_chg"] is not None]
    up = sum(1 for s in live if s["pct_chg"] > 0)
    down = sum(1 for s in live if s["pct_chg"] < 0)
    flat = len(live) - up - down
    amount_yi = sum((s["amount"] or 0) for s in live) / 1e8
    meta = snapshot_meta(day) or {}
    pools = meta.get("pools") or {}
    data = dict(data)
    data["date"] = day
    data["snapshot_at"] = meta.get("captured_at")
    data["breadth"] = {"total": len(live), "up": up, "down": down, "flat": flat,
                       "up_ratio": round(up / len(live) * 100, 1) if live else None,
                       "amount_yi": round(amount_yi, 1)}
    limits = dict(data.get("limits") or {})
    limits.update({"zt": int(pools.get("zt") or 0), "zb": int(pools.get("zb") or 0),
                   "dt": int(pools.get("dt") or 0),
                   "stat_time": meta.get("captured_at"),
                   "source": "东财盘中快照 + 涨停/炸板/跌停池"})
    data["limits"] = limits
    if meta.get("index_quotes"):
        data["indices"] = meta["index_quotes"]
    return data


def boards_overlay(data):
    """盘中当日强弱改用 11:32 快照；5/10 日仍用 daily。"""
    day = today_str()
    rows = db.query("SELECT code, pct_chg FROM snapshot_midday WHERE date=?", (day,))
    if not rows:
        return data
    inds = {r["code"]: (r["industry"] or "未分类")
            for r in db.query("SELECT code, industry FROM stock")}
    pool = db.query("SELECT pool, code FROM midday_pool WHERE date=?", (day,))
    zt_codes = {r["code"] for r in pool if r["pool"] == "zt"}
    dt_codes = {r["code"] for r in pool if r["pool"] == "dt"}
    agg = {}
    for r in rows:
        if r["pct_chg"] is None:
            continue
        ind = inds.get(r["code"])
        if not ind or ind == "未分类":
            continue
        a = agg.setdefault(ind, {"sum": 0.0, "n": 0, "up": 0, "down": 0,
                                 "limit_up": 0, "limit_down": 0})
        a["sum"] += r["pct_chg"]
        a["n"] += 1
        if r["pct_chg"] > 0:
            a["up"] += 1
        elif r["pct_chg"] < 0:
            a["down"] += 1
        if r["code"] in zt_codes:
            a["limit_up"] += 1
        if r["code"] in dt_codes:
            a["limit_down"] += 1
    data = dict(data)
    boards = []
    for b in data.get("boards") or []:
        a = agg.get(b["name"])
        item = dict(b)
        if a and a["n"]:
            item["pct_chg"] = round(a["sum"] / a["n"], 2)
            item["up"] = a["up"]
            item["down"] = a["down"]
            item["limit_up"] = a["limit_up"]
            item["limit_down"] = a["limit_down"]
        boards.append(item)
    boards.sort(key=lambda x: -(x["pct_chg"] if x["pct_chg"] is not None else -999))
    data["boards"] = boards
    data["as_of"] = day
    return data


# ---------------------------------------------------------------- 留存
def prune(keep=RETENTION_DAYS):
    """snapshot_midday / signal_intraday / midday_pool / intraday_recon 仅留最近 60 日。"""
    try:
        dates = [r["date"] for r in db.query(
            "SELECT DISTINCT date FROM snapshot_midday ORDER BY date DESC")]
    except Exception:
        return 0
    if len(dates) <= keep:
        return 0
    cutoff = dates[keep - 1]
    conn = db.get_conn()
    deleted = 0
    with db._write_lock:
        for sql, params in (
            ("DELETE FROM snapshot_midday WHERE date<?", (cutoff,)),
            ("DELETE FROM midday_pool WHERE date<?", (cutoff,)),
            ("DELETE FROM signal_intraday WHERE trade_date<?", (cutoff,)),
            ("DELETE FROM intraday_recon WHERE intraday_date<?", (cutoff,)),
        ):
            cur = conn.execute(sql, params)
            deleted += max(0, cur.rowcount)
        conn.commit()
    return deleted
