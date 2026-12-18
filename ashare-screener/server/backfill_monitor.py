"""M5 回填监控：记录 15:40 回填完成情况，T+1 18:00 未完成时产出站内告警。

口径：
- 应回填数 = signal_outcome 中该 trade_date 的全部行；
- 已完成 = outcome_status=closed；
- 未平仓 = outcome_status=filled（已入场、持有期未结束）；
- 不可成交 = outcome_status=unfillable（不计失败）；
- 失败 = pending/NULL/未知状态；
- 完成率 = (应回填 - 失败) / 应回填。
日线未更新（data_date < 应到日期）单独标记 daily_updated=false，不静默跳过。
"""
import logging
from datetime import datetime

from . import db, push

logger = logging.getLogger("ashare.backfill")

DEFAULT_DAYS = 10
DEADLINE_HOUR = 18


def _now():
    return db.now_str()


def _today(now=None):
    return (now or datetime.now()).strftime("%Y-%m-%d")


def _rows(trade_date):
    return db.query("SELECT * FROM signal_outcome WHERE trade_date=? ORDER BY id",
                    (trade_date,))


def _entry(row):
    try:
        return row["entry_date"] or push._entry_day(row)
    except Exception:
        return None


def _counts(rows):
    counts = {"expected": len(rows), "completed": 0, "unclosed": 0,
              "unfillable": 0, "failed": 0}
    for r in rows:
        status = r["outcome_status"] or "pending"
        if status == "closed":
            counts["completed"] += 1
        elif status == "filled":
            counts["unclosed"] += 1
        elif status == "unfillable":
            counts["unfillable"] += 1
        else:
            counts["failed"] += 1
    return counts


def record(trade_date, now=None):
    """计算并 upsert 单日回填完成情况。"""
    trade_date = str(trade_date)
    rows = _rows(trade_date)
    data_date = push._last_daily_date()
    counts = _counts(rows)
    entry_dates = [d for d in (_entry(r) for r in rows) if d]
    required_date = max(entry_dates) if entry_dates else trade_date
    daily_updated = bool(data_date and data_date >= required_date)
    today = _today(now)
    expected = counts["expected"]
    if expected == 0:
        status, reason, rate = "empty", "no_signals", None
    elif counts["failed"] == 0:
        status, reason, rate = "ok", None, 100.0
    else:
        rate = round((expected - counts["failed"]) * 100.0 / expected, 1)
        if not daily_updated:
            if required_date <= today:
                status, reason = "stale", "daily_not_updated"
            else:
                status, reason = "waiting", "awaiting_daily"
        else:
            status, reason = "incomplete", "pending_rows"
    checked_at = _now()
    conn = db.get_conn()
    with db._write_lock:
        conn.execute(
            "INSERT INTO backfill_daily(trade_date, expected, completed, unclosed,"
            " unfillable, failed, completion_rate, data_date, required_date,"
            " daily_updated, status, reason, checked_at, alert_sent, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)"
            " ON CONFLICT(trade_date) DO UPDATE SET expected=excluded.expected,"
            " completed=excluded.completed, unclosed=excluded.unclosed,"
            " unfillable=excluded.unfillable, failed=excluded.failed,"
            " completion_rate=excluded.completion_rate, data_date=excluded.data_date,"
            " required_date=excluded.required_date, daily_updated=excluded.daily_updated,"
            " status=excluded.status, reason=excluded.reason, checked_at=excluded.checked_at,"
            " updated_at=excluded.updated_at",
            (trade_date, expected, counts["completed"], counts["unclosed"],
             counts["unfillable"], counts["failed"], rate, data_date, required_date,
             int(daily_updated), status, reason, checked_at, checked_at))
        conn.commit()
    return _row(trade_date)


def _row(trade_date):
    rows = db.query("SELECT * FROM backfill_daily WHERE trade_date=?", (trade_date,))
    return dict(rows[0]) if rows else None


def record_recent(days=5, now=None):
    """15:40 回填后调用：记录今天及最近 N 个有信号交易日。"""
    today = _today(now)
    rows = db.query("SELECT DISTINCT trade_date FROM signal_outcome WHERE trade_date<=?"
                    " ORDER BY trade_date DESC LIMIT ?", (today, max(1, int(days))))
    dates = [r["trade_date"] for r in rows]
    if today not in dates:
        dates.insert(0, today)
    return [record(d, now=now) for d in dates]


def status(days=DEFAULT_DAYS):
    if days is None:
        days = DEFAULT_DAYS
    days = max(1, min(60, int(days)))
    rows = db.query("SELECT * FROM backfill_daily ORDER BY trade_date DESC LIMIT ?", (days,))
    items = [dict(r) for r in rows]
    total = {k: sum(int(it.get(k) or 0) for it in items)
             for k in ("expected", "completed", "unclosed", "unfillable", "failed")}
    rate = (round((total["expected"] - total["failed"]) * 100.0 / total["expected"], 1)
            if total["expected"] else None)
    return {
        "days": days,
        "items": items,
        "summary": dict(total, days=len(items), completion_rate=rate),
        "alerts": sum(int(it.get("alert_sent") or 0) for it in items),
    }


def _alert_text(rec):
    base = ("%s 回填未完成：应回填 %d，已完成 %d，未平仓 %d，不可成交 %d，失败 %d；"
            "完成率 %s%%。" % (
                rec["trade_date"], rec["expected"], rec["completed"], rec["unclosed"],
                rec["unfillable"], rec["failed"],
                "%.1f" % rec["completion_rate"] if rec["completion_rate"] is not None else "-"))
    if not rec["daily_updated"]:
        base += " 数据截止 %s，应到 %s，日线未更新。" % (
            rec["data_date"] or "无", rec["required_date"] or "-")
    else:
        base += " 数据截止 %s，日线已更新，仍有待回填（可能个股缺日线）。" % (
            rec["data_date"] or "无")
    return base


def _deadline_marker(trade_date):
    return "backfill_deadline:%s" % trade_date


def check_alerts(now=None, deadline_hour=DEADLINE_HOUR):
    """T+1 18:00 检查上一交易日回填；未完成 100% 时写站内 notice。"""
    now = now or datetime.now()
    if now.hour < deadline_hour:
        return []
    today = now.strftime("%Y-%m-%d")
    if not push.is_trading_day(today):
        return []
    prev = push._prev_trade_date(today)
    if not prev:
        return []
    marker = _deadline_marker(prev)
    if db.get_meta(marker):
        return []
    rec = record(prev, now=now)
    if not rec or int(rec.get("expected") or 0) == 0:
        db.set_meta(marker, now.strftime("%Y-%m-%d %H:%M:%S"))
        return []
    if int(rec.get("failed") or 0) == 0 and rec.get("daily_updated"):
        db.set_meta(marker, now.strftime("%Y-%m-%d %H:%M:%S"))
        return []
    if int(rec.get("alert_sent") or 0):
        db.set_meta(marker, now.strftime("%Y-%m-%d %H:%M:%S"))
        return []
    existing = push._find(prev, "monitor")
    code = "DAILY_NOT_UPDATED" if not rec.get("daily_updated") else "BACKFILL_INCOMPLETE"
    level = "error" if code == "DAILY_NOT_UPDATED" else "warn"
    title = ("回填监控告警：日线未更新" if code == "DAILY_NOT_UPDATED"
             else "回填监控告警：回填未完成")
    text = _alert_text(rec)
    mid = push.create_monitor_notice(
        prev, code, level, text, title=title, data_date=rec.get("data_date"),
        degraded=["daily"] if code == "DAILY_NOT_UPDATED" else ["backfill"])
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("UPDATE backfill_daily SET alert_sent=1, updated_at=? WHERE trade_date=?",
                     (_now(), prev))
        conn.commit()
    db.set_meta(marker, now.strftime("%Y-%m-%d %H:%M:%S"))
    logger.warning("回填告警 %s：%s", prev, text)
    return [{"trade_date": prev, "message_id": mid, "code": code,
             "level": level, "text": text, "existing": bool(existing)}]
