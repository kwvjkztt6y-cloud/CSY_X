"""M4 交易日历：真实日历优先，不可用时按工作日兜底并显式标记 degraded。

真实日历来自 `sources.fetch_trade_dates()`（akshare 新旧接口兼容）。
缓存优先级：
1. `trade_calendar_dates`（本模块拉取的全量日历）；
2. `trade_dates`（既有调度/刷新缓存）；
3. 全部不可用 -> 工作日近似，`degraded=True`。
"""
import argparse
import json
import logging
import sys
from datetime import datetime, timedelta

from . import db

logger = logging.getLogger("ashare.calendar")

META_FULL = "trade_calendar_dates"
META_AT = "trade_calendar_at"
META_SOURCE = "trade_calendar_source"

WEEKDAYS = "一二三四五六日"
SLOTS = (
    {"slot": "premarket_generate", "at": "07:50", "action": "generate_publish",
     "label": "盘前生成并发布"},
    {"slot": "postmarket_scan", "at": "15:30", "action": "scan_generate_draft",
     "label": "盘后扫描并生成草稿"},
    {"slot": "outcomes", "at": "15:40", "action": "backfill_outcomes",
     "label": "表现回填"},
    {"slot": "postmarket_publish", "at": "16:10", "action": "publish",
     "label": "盘后发布"},
)

_WARNED = set()


def _norm(day):
    text = str(day or "")[:10]
    try:
        datetime.strptime(text, "%Y-%m-%d")
        return text
    except Exception:
        return None


def _split(raw):
    out = []
    for part in str(raw or "").split(","):
        day = _norm(part.strip())
        if day:
            out.append(day)
    return sorted(set(out))


def _cached():
    full = _split(db.get_meta(META_FULL) or "")
    if full:
        return full, (db.get_meta(META_SOURCE) or "akshare")
    legacy = _split(db.get_meta("trade_dates") or "")
    if legacy:
        return legacy, "cache"
    return [], "weekday"


def _fetch():
    """拉取真实日历；失败返回 []，由调用方决定是否 degraded。"""
    db.set_meta(META_AT, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    try:
        from . import sources
        raw = sources.fetch_trade_dates()
    except Exception as e:
        logger.warning("交易日历获取失败：%s", e)
        return []
    dates = sorted({d for d in (_norm(x) for x in (raw or [])) if d})
    if dates:
        db.set_meta(META_FULL, ",".join(dates))
        db.set_meta(META_SOURCE, "akshare")
    return dates


def _recent_attempt(minutes=10):
    at = db.get_meta(META_AT)
    if not at:
        return False
    try:
        return (datetime.now() - datetime.strptime(at, "%Y-%m-%d %H:%M:%S")
                ).total_seconds() < minutes * 60
    except Exception:
        return False


def load(refresh=False):
    """返回日历快照。

    source: akshare（新拉取）| cache（既有真实缓存）| weekday（工作日兜底）
    失败拉取做 10 分钟负缓存，避免 /api/status 反复打网络。
    """
    dates, source = _cached()
    should_fetch = refresh or not dates
    if should_fetch and not refresh and _recent_attempt():
        should_fetch = False
    if should_fetch:
        fetched = _fetch()
        if fetched:
            dates, source = fetched, "akshare"
        elif not dates:
            source = "weekday"
    dates = sorted(set(dates))
    degraded = source == "weekday"
    if degraded and "weekday" not in _WARNED:
        _WARNED.add("weekday")
        logger.warning("交易日历不可用，回落到工作日判定（degraded=true）")
    return {
        "dates": dates,
        "set": set(dates),
        "source": source,
        "degraded": degraded,
        "reason": None if dates else "calendar_unavailable",
        "min_date": dates[0] if dates else None,
        "max_date": dates[-1] if dates else None,
        "count": len(dates),
        "fetched_at": db.get_meta(META_AT),
    }


def load_year(year, refresh=False):
    """加载并尽量覆盖指定年份；覆盖不足时仍返回已有日历，按日标记 estimated。"""
    cal = load(refresh=refresh)
    start, end = "%04d-01-01" % year, "%04d-12-31" % year
    covered = bool(cal["dates"] and cal["min_date"] <= start and cal["max_date"] >= end)
    if not refresh and cal["dates"] and not covered:
        fetched = _fetch()
        if fetched:
            cal = load()
    return cal


def day_info(day, cal=None):
    day = _norm(day)
    if not day:
        raise ValueError("日期格式必须为 YYYY-MM-DD")
    cal = cal or load()
    weekday = datetime.strptime(day, "%Y-%m-%d").weekday()
    in_cal = day in cal["set"]
    covered = bool(cal["dates"] and cal["min_date"] <= day <= cal["max_date"])
    if in_cal:
        return {"date": day, "weekday": weekday, "trading": True, "status": "trading",
                "reason": None, "source": cal["source"], "degraded": False,
                "covered": True}
    if covered:
        status = "weekend" if weekday >= 5 else "holiday"
        return {"date": day, "weekday": weekday, "trading": False, "status": status,
                "reason": status, "source": cal["source"], "degraded": False,
                "covered": True}
    trading = weekday < 5
    reason = "calendar_unavailable" if not cal["dates"] else "outside_coverage"
    key = ("estimated", cal["source"])
    if key not in _WARNED:
        _WARNED.add(key)
        logger.warning("交易日历未覆盖 %s，按工作日估算（degraded=true）", day)
    return {"date": day, "weekday": weekday, "trading": trading,
            "status": "estimated_trading" if trading else "estimated_skip",
            "reason": reason, "source": "weekday", "degraded": True, "covered": False}


def is_trading_day(day):
    return bool(day_info(day)["trading"])


def prev_weekday(day):
    d = datetime.strptime(_norm(day) or str(day), "%Y-%m-%d").date()
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def next_weekday(day):
    d = datetime.strptime(_norm(day) or str(day), "%Y-%m-%d").date()
    d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def slot_decisions(day, info=None):
    info = info or day_info(day)
    out = []
    for spec in SLOTS:
        decision = "trigger" if info["trading"] else "skip"
        reason = None if info["trading"] else info["reason"]
        out.append(dict(spec, decision=decision, reason=reason))
    return out


def calendar_status(day=None):
    cal = load()
    today = _norm(day) or datetime.now().strftime("%Y-%m-%d")
    info = day_info(today, cal)
    return {
        "source": cal["source"],
        "degraded": bool(cal["degraded"] or info["degraded"]),
        "reason": cal["reason"] or info["reason"],
        "count": cal["count"],
        "min_date": cal["min_date"],
        "max_date": cal["max_date"],
        "fetched_at": cal["fetched_at"],
        "today": today,
        "today_trading": info["trading"],
        "today_status": info["status"],
        "today_degraded": info["degraded"],
        "today_reason": info["reason"],
        "slots": slot_decisions(today, info),
    }


def year_report(year, refresh=False):
    year = int(year)
    if year < 1990 or year > 2100:
        raise ValueError("year 取值范围 1990-2100")
    cal = load_year(year, refresh=refresh)
    entries = []
    for month in range(1, 13):
        for day_no in range(1, 32):
            try:
                day = "%04d-%02d-%02d" % (year, month, day_no)
                datetime.strptime(day, "%Y-%m-%d")
            except Exception:
                continue
            info = day_info(day, cal)
            info["slots"] = slot_decisions(day, info)
            entries.append(info)
    trading = [e for e in entries if e["trading"]]
    holidays = [e for e in entries if e["status"] == "holiday"]
    adjusted = [e for e in entries if e["trading"] and e["weekday"] >= 5]
    estimated = [e for e in entries if e["degraded"]]
    start, end = "%04d-01-01" % year, "%04d-12-31" % year
    full = bool(cal["dates"] and cal["min_date"] <= start and cal["max_date"] >= end)
    return {
        "year": year,
        "calendar": {
            "source": cal["source"], "degraded": cal["degraded"],
            "reason": cal["reason"], "count": cal["count"],
            "min_date": cal["min_date"], "max_date": cal["max_date"],
            "full_year_covered": full, "fetched_at": cal["fetched_at"],
        },
        "summary": {
            "calendar_days": len(entries),
            "trading_days": len(trading),
            "holiday_weekdays": len(holidays),
            "adjusted_weekend_trading": len(adjusted),
            "estimated_days": len(estimated),
            "degraded": cal["degraded"] or bool(estimated),
        },
        "trading_days": trading,
        "holidays": holidays,
        "adjusted_weekends": adjusted,
        "estimated": estimated,
    }


def _slot_text(entry):
    return " ".join("%s=%s" % (s["at"], "触发" if s["decision"] == "trigger" else "跳过")
                    for s in entry["slots"])


def _line(entry, tag):
    mark = " [degraded]" if entry["degraded"] else ""
    reason = "" if entry["trading"] else "（%s）" % (entry["reason"] or "非交易日")
    return "%s 周%s %s%s%s %s" % (entry["date"], WEEKDAYS[entry["weekday"]], tag,
                                  reason, mark, _slot_text(entry))


def print_report(report):
    cal = report["calendar"]
    sm = report["summary"]
    print("交易日历校验：%d 年" % report["year"])
    print("来源=%s degraded=%s 覆盖=%s~%s 全年版图=%s" % (
        cal["source"], cal["degraded"], cal["min_date"] or "-",
        cal["max_date"] or "-", "是" if cal["full_year_covered"] else "否"))
    print("交易日=%d 工作日休市=%d 周末调休=%d 估算日=%d" % (
        sm["trading_days"], sm["holiday_weekdays"],
        sm["adjusted_weekend_trading"], sm["estimated_days"]))
    print("")
    print("== 交易日（四个时点均触发）==")
    for entry in report["trading_days"]:
        print(_line(entry, "交易日"))
    print("")
    print("== 工作日休市（四个时点均跳过）==")
    for entry in report["holidays"]:
        print(_line(entry, "休市"))
    if not report["holidays"]:
        print("（无）")
    print("")
    print("== 周末调休交易日（四个时点均触发）==")
    for entry in report["adjusted_weekends"]:
        print(_line(entry, "调休交易日"))
    if not report["adjusted_weekends"]:
        print("（无）")
    print("")
    print("== 日历未覆盖、按工作日估算 ==")
    for entry in report["estimated"]:
        print(_line(entry, "估算"))
    if not report["estimated"]:
        print("（无）")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="交易日历校验：输出指定年份交易日与 07:50/15:30/15:40/16:10 判定")
    parser.add_argument("--year", type=int, default=datetime.now().year,
                        help="年份，默认当前年")
    parser.add_argument("--refresh", action="store_true", help="强制重新拉取真实日历")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--require-calendar", action="store_true",
                        help="日历 degraded 时以退出码 2 结束")
    args = parser.parse_args(argv)
    try:
        report = year_report(args.year, refresh=args.refresh)
    except ValueError as e:
        print("参数错误：%s" % e, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_report(report)
    if args.require_calendar and (report["calendar"]["degraded"]
                                  or report["summary"]["estimated_days"]):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
