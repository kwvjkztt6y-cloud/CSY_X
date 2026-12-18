"""站内推送：payload 生成、快照持久化、幂等、槽位调度与表现留痕。

设计约束（与架构契约 v1.1 对齐）：
- 只新增 push_message / signal_outcome 两张表，不改动现有表；
- 方向聚合维度唯一为 industry，payload 内不出现概念字段；
- 幂等四道锁：槽位（meta）、进程锁（fcntl + 线程锁）、唯一键（trade_date+kind）、content_hash；
- 站内推送只落库，不接邮件/飞书等外部通道。
"""
import copy
import fcntl
import hashlib
import json
import logging
import os
import re
import threading
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta

from . import config, db, indicators, scan, tactics

logger = logging.getLogger("ashare.push")

SCHEMA_VERSION = "1.1"
SCHEMA_VERSION_INT = 11

KIND_PREMARKET = "premarket"
KIND_POSTMARKET = "postmarket"
KIND_MIDDAY = "midday"
KINDS = (KIND_PREMARKET, KIND_POSTMARKET, KIND_MIDDAY)
KIND_LABEL = {
    KIND_PREMARKET: "盘前热点",
    KIND_POSTMARKET: "盘后选股",
    KIND_MIDDAY: "盘中资讯",
}
AUTO_PUBLISH_KINDS = {KIND_PREMARKET, KIND_MIDDAY}

# 槽位 -> kind / 迟到窗口键（禁止二元映射）
SLOT_KIND = {
    "premarket_generate": KIND_PREMARKET,
    "midday_generate": KIND_MIDDAY,
    "postmarket_scan": KIND_POSTMARKET,
    "postmarket_publish": KIND_POSTMARKET,
}
WINDOW_KEY = {
    "premarket_generate": KIND_PREMARKET,
    "midday_generate": KIND_MIDDAY,
    "postmarket_scan": KIND_POSTMARKET,
    "postmarket_publish": KIND_POSTMARKET,
}
# 方向文案：盘前看昨日，盘中/盘后看今日
DIRECTION_DAY_WORD = {KIND_PREMARKET: "昨日", KIND_POSTMARKET: "今日", KIND_MIDDAY: "今日"}
DIRECTION_TITLE = {KIND_PREMARKET: "今日关注方向", KIND_POSTMARKET: "次日方向",
                   KIND_MIDDAY: "盘中方向"}
MIDDAY_TEXT_MAX = 600

DIRECTION_LIMIT = 3
MIN_LIMIT_UP = 2
RANK_PCT_MAX = 10
INDUSTRY_COVERAGE_MIN = 0.95
A_SCORE = 75
B_SCORE = 65
A_LIMIT = 3
B_LIMIT = 5
SAME_INDUSTRY_MAX = 2
DEFAULT_DISCLAIMER = "本内容为量化统计结果，不构成投资建议"

DEFAULT_CONFIG = {
    "enabled": True,
    "slots": {
        "premarket_generate": "07:50",
        "midday_generate": "11:32",
        "postmarket_scan": "15:30",
        "postmarket_publish": "16:10",
    },
    "rate_limit_sec": 10,
    "fundflow_enabled": True,
    "retention_days": 365,
    "late_window_min": {"premarket": 100, "midday": 18, "postmarket": 180},
    "email_to": "380339261@qq.com",
}

STATUS_DRAFT = "draft"
STATUS_PUBLISHED = "published"
STATUS_FAILED = "failed"

_LOCK = threading.Lock()
_LOCK_FILE = config.DATA_DIR / "push.lock"


# ---------------------------------------------------------------- 错误语义
class PushError(Exception):
    status = 400
    code = "PUSH_ERROR"

    def __init__(self, message, code=None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code


class BadRequest(PushError):
    status = 400
    code = "INVALID_PARAM"


class PushBusy(PushError):
    status = 409
    code = "PUSH_BUSY"


class AlreadyPublished(PushError):
    status = 409
    code = "ALREADY_PUBLISHED"


class MessageStateConflict(PushError):
    status = 409
    code = "STATE_CONFLICT"


class MessageNotFound(PushError):
    status = 404
    code = "NOT_FOUND"


class NonTradingDay(PushError):
    status = 422
    code = "NON_TRADING_DAY"


class DataNotReady(PushError):
    status = 422
    code = "DATA_NOT_READY"


class InvalidConfig(PushError):
    status = 422
    code = "INVALID_CONFIG"


class RateLimited(PushError):
    status = 429
    code = "RATE_LIMITED"

    def __init__(self, message, retry_after=1):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


# ---------------------------------------------------------------- 基础工具
def _today():
    return datetime.now().strftime("%Y-%m-%d")


def _now():
    return db.now_str()


def _r2(v):
    if v is None:
        return None
    return round(float(v), 2)


def _parse_day(text):
    try:
        return datetime.strptime(str(text), "%Y-%m-%d").date()
    except Exception:
        raise InvalidConfig("日期格式必须为 YYYY-MM-DD：%s" % text, "INVALID_DATE")


def _hhmm(text):
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", str(text or "")):
        raise InvalidConfig("时点格式必须为 HH:MM：%s" % text, "INVALID_CONFIG")
    h, m = str(text).split(":")
    return int(h) * 60 + int(m)


def _calendar_dates():
    from . import trading_calendar
    return trading_calendar.load()["dates"]


def is_trading_day(day):
    """交易日判定：真实日历优先；日历不可用时按工作日兜底并标记 degraded。"""
    from . import trading_calendar
    day = str(day)
    _parse_day(day)
    return trading_calendar.is_trading_day(day)


def _prev_trade_date(day):
    cal = [d for d in _calendar_dates() if d < day]
    if cal:
        return max(cal)
    from . import trading_calendar
    return trading_calendar.prev_weekday(day)


def _next_trade_date(day):
    cal = [d for d in _calendar_dates() if d > day]
    if cal:
        return min(cal)
    from . import trading_calendar
    return trading_calendar.next_weekday(day)


def _stock_count():
    row = db.query("SELECT COUNT(*) AS c FROM stock")
    return int(row[0]["c"]) if row else 0


# ---------------------------------------------------------------- 配置
def _slot_conf(value):
    """槽位配置兼容 "HH:MM" 与 {"at":"HH:MM","enabled":bool}。"""
    if isinstance(value, dict):
        return {"at": value.get("at"), "enabled": bool(value.get("enabled", True))}
    return {"at": value, "enabled": True}


def slot_at(cfg, slot):
    return _slot_conf((cfg.get("slots") or {}).get(slot)).get("at")


def slot_enabled(cfg, slot):
    return _slot_conf((cfg.get("slots") or {}).get(slot)).get("enabled", True)


def get_config():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    raw = db.get_meta("push_config")
    if raw:
        try:
            saved = json.loads(raw)
        except Exception:
            saved = {}
        if isinstance(saved.get("slots"), dict):
            slots = saved["slots"]
            # 旧槽位名迁移：postmarket_draft -> postmarket_scan
            if "postmarket_draft" in slots and "postmarket_scan" not in slots:
                slots["postmarket_scan"] = slots.pop("postmarket_draft")
            cfg["slots"].update({k: v for k, v in slots.items() if k in cfg["slots"]})
            saved.pop("slots", None)
        for k, v in saved.items():
            if k not in cfg:
                continue
            if k == "late_window_min" and isinstance(v, dict):
                cfg[k].update({kk: vv for kk, vv in v.items()
                               if kk in ("premarket", "midday", "postmarket")})
            else:
                cfg[k] = v
    for k in cfg["slots"]:
        _hhmm(slot_at(cfg, k))
    return cfg


def update_config(patch):
    if not isinstance(patch, dict):
        raise InvalidConfig("配置必须是 JSON 对象")
    allowed = set(DEFAULT_CONFIG.keys())
    unknown = [k for k in patch if k not in allowed]
    if unknown:
        raise InvalidConfig("不支持的配置项：%s" % ", ".join(unknown), "UNKNOWN_CONFIG")
    cfg = get_config()
    for k, v in patch.items():
        if k == "slots":
            if not isinstance(v, dict):
                raise InvalidConfig("slots 必须是对象")
            for sk, sv in v.items():
                if sk not in cfg["slots"]:
                    raise InvalidConfig("不支持的槽位：%s" % sk, "UNKNOWN_SLOT")
                if isinstance(sv, dict):
                    if set(sv) - {"at", "enabled"}:
                        raise InvalidConfig("槽位仅支持 at/enabled：%s" % sk)
                    at = sv.get("at", slot_at(cfg, sk))
                    _hhmm(at)
                    cfg["slots"][sk] = {"at": at, "enabled": bool(sv.get("enabled", True))}
                else:
                    _hhmm(sv)
                    cfg["slots"][sk] = {"at": sv,
                                        "enabled": slot_enabled(cfg, sk)}
        elif k == "enabled":
            cfg["enabled"] = bool(v)
        elif k == "fundflow_enabled":
            cfg["fundflow_enabled"] = bool(v)
        elif k == "rate_limit_sec":
            try:
                n = int(v)
            except Exception:
                raise InvalidConfig("rate_limit_sec 必须是整数")
            if n < 0 or n > 600:
                raise InvalidConfig("rate_limit_sec 取值范围 0-600")
            cfg["rate_limit_sec"] = n
        elif k == "retention_days":
            try:
                n = int(v)
            except Exception:
                raise InvalidConfig("retention_days 必须是整数")
            if n < 1:
                raise InvalidConfig("retention_days 必须 ≥1")
            cfg["retention_days"] = n
        elif k == "late_window_min":
            if not isinstance(v, dict):
                raise InvalidConfig("late_window_min 必须是对象")
            for sk, sv in v.items():
                if sk not in ("premarket", "midday", "postmarket"):
                    raise InvalidConfig("late_window_min 仅支持 premarket/midday/postmarket")
                try:
                    n = int(sv)
                except Exception:
                    raise InvalidConfig("late_window_min 值必须是整数")
                if n < 0 or n > 1440:
                    raise InvalidConfig("late_window_min 取值范围 0-1440")
                cfg["late_window_min"][sk] = n
        elif k == "email_to":
            if not isinstance(v, str):
                raise InvalidConfig("email_to 必须是字符串")
            targets = [x.strip() for x in v.split(",") if x.strip()]
            if not targets or any("@" not in x for x in targets):
                raise InvalidConfig("email_to 必须是逗号分隔的邮箱地址")
            cfg["email_to"] = ",".join(targets)
    db.set_meta("push_config", json.dumps(cfg, ensure_ascii=False))
    return cfg


# ---------------------------------------------------------------- 进程锁
def _acquire_file_lock():
    try:
        fp = open(_LOCK_FILE, "w")
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fp.write("%d %s\n" % (os.getpid(), _now()))
        fp.flush()
        return fp
    except OSError:
        return None


@contextmanager
def _exclusive():
    if not _LOCK.acquire(blocking=False):
        raise PushBusy("推送任务正在运行，请稍后重试")
    fp = _acquire_file_lock()
    if fp is None:
        _LOCK.release()
        raise PushBusy("另一进程正在生成推送，请稍后重试")
    try:
        yield
    finally:
        try:
            fcntl.flock(fp, fcntl.LOCK_UN)
            fp.close()
        except Exception:
            pass
        _LOCK.release()


# ---------------------------------------------------------------- 行情取数
def _load_day(day):
    """取某交易日全部日线，并计算当日涨幅（前复权收盘 / 前一交易日收盘）。"""
    rows = db.query(
        "SELECT d.code, d.open, d.high, d.low, d.close, d.volume, d.amount,"
        " s.name, s.industry,"
        " (SELECT p.close FROM daily p WHERE p.code=d.code AND p.date<d.date"
        "  ORDER BY p.date DESC LIMIT 1) AS prev_close"
        " FROM daily d LEFT JOIN stock s ON s.code=d.code WHERE d.date=?",
        (day,))
    out = []
    for r in rows:
        prev = r["prev_close"]
        close = r["close"]
        pct = None
        if prev not in (None, 0) and close is not None:
            pct = (float(close) / float(prev) - 1.0) * 100.0
        out.append({
            "code": r["code"], "name": r["name"] or "", "industry": r["industry"] or "",
            "open": r["open"], "high": r["high"], "low": r["low"], "close": close,
            "volume": r["volume"], "amount": r["amount"], "prev_close": prev, "pct": pct,
        })
    return out


def _is_st(name):
    name = name or ""
    return ("ST" in name.upper()) or ("退" in name)


def _is_limit_up(row):
    if row["pct"] is None or _is_st(row["name"]):
        return False
    return row["pct"] >= indicators.limit_pct(row["code"], row["name"]) - 0.15


def _boards_for(code, name, day):
    rows = db.query("SELECT date, close FROM daily WHERE code=? AND date<=? "
                    "ORDER BY date DESC LIMIT 30", (code, day))
    lim = indicators.limit_pct(code, name)
    n = 0
    for i in range(len(rows) - 1):
        cur, prev = rows[i]["close"], rows[i + 1]["close"]
        if not prev:
            break
        if (cur / prev - 1.0) * 100.0 >= lim - 0.15:
            n += 1
        else:
            break
    return n


def _industry_coverage():
    total = _stock_count()
    row = db.query("SELECT COUNT(*) AS c FROM stock WHERE industry IS NOT NULL "
                   "AND TRIM(industry)!=''")
    covered = int(row[0]["c"]) if row else 0
    return covered, total


def _norm_industry(name):
    return unicodedata.normalize("NFKC", str(name or "")).strip()


def _fundflow_map(enabled):
    if not enabled or os.environ.get("ASHARE_PUSH_FUNDFLOW") == "0":
        return {}
    try:
        from . import market
        data = market.sector_fundflow("industry")
        return {_norm_industry(r.get("name")): r.get("net")
                for r in (data.get("rows") or [])
                if r.get("name") and r.get("net") is not None}
    except Exception as e:
        logger.warning("行业资金流不可用，net_inflow_yi 置 null：%s", e)
        return {}


# ---------------------------------------------------------------- 方向聚合
def _industry_stats(day_rows):
    agg = {}
    for r in day_rows:
        ind = (r["industry"] or "").strip()
        if not ind or ind == "未分类" or r["pct"] is None:
            continue
        a = agg.setdefault(ind, {"sum": 0.0, "n": 0})
        a["sum"] += r["pct"]
        a["n"] += 1
    stats = {}
    for ind, a in agg.items():
        if a["n"]:
            stats[ind] = {"avg": a["sum"] / a["n"], "n": a["n"]}
    ordered = sorted(stats.items(), key=lambda kv: kv[1]["avg"], reverse=True)
    for ind, s in stats.items():
        s["rank_pct"] = 1 + sum(1 for _, o in ordered if o["avg"] > s["avg"])
    return stats


def _member_sort_key(z):
    return (-z["boards"], -(z["pct"] if z["pct"] is not None else -999),
            -(z["amount"] or 0), z["code"])


def _direction_item(industry, zt_items, stat, rank_pct, net_yi, day_word):
    boards = [_boards_for(z["code"], z["name"], z["as_of"]) for z in zt_items]
    for z, b in zip(zt_items, boards):
        z["boards"] = b
    dist = {"1": 0, "2": 0, "3": 0, "4+": 0}
    for b in boards:
        key = "4+" if b >= 4 else str(max(1, b))
        dist[key] += 1
    max_boards = max(boards) if boards else 1
    n = len(zt_items)
    score = round(n * (1 + 0.2 * min(max_boards - 1, 4)), 2)

    tradable = [z for z in zt_items
                if not _is_st(z["name"])
                and z["high"] is not None and z["low"] is not None
                and float(z["high"]) != float(z["low"])]
    tradable.sort(key=_member_sort_key)
    members = [{"code": z["code"], "name": z["name"], "boards": z["boards"],
                "pct_chg": _r2(z["pct"]), "close": _r2(z["close"])}
               for z in tradable[:3]]
    if not members:
        return None

    day_word = day_word or "今日"
    if max_boards >= 2:
        logic = "%s %d 只涨停，其中最高 %d 连板，板块等权涨幅 %.2f%%（行业第 %d）" % (
            day_word, n, max_boards, stat["avg"], rank_pct)
        trigger = "板块高开 >1% 且龙头竞价不炸"
        invalidate = "龙头竞价跌 >3%"
    else:
        logic = "%s %d 只涨停，均为首板，板块等权涨幅 %.2f%%（行业第 %d）" % (
            day_word, n, stat["avg"], rank_pct)
        trigger = "首板晋级率 >50% 且板块放量"
        invalidate = "首板集体低开翻绿"

    return {
        "industry": industry,
        "direction_score": score,
        "limit_up_count": n,
        "max_boards": max_boards,
        "board_dist": dist,
        "pct_chg_avg": _r2(stat["avg"]),
        "rank_pct": int(rank_pct),
        "net_inflow_yi": _r2(net_yi) if net_yi is not None else None,
        "logic": logic[:60],
        "members": members,
        "trigger": trigger[:40],
        "invalidate": invalidate[:40],
    }


def _build_directions(kind, as_of, coverage, fundflow_enabled):
    day_rows = _load_day(as_of)
    zt_rows = [r for r in day_rows if _is_limit_up(r)]
    for r in zt_rows:
        r["as_of"] = as_of
    stats = _industry_stats(day_rows)
    flow = _fundflow_map(fundflow_enabled)

    unclassified = sum(1 for r in zt_rows
                       if not (r["industry"] or "").strip()
                       or (r["industry"] or "").strip() == "未分类")
    candidates = []
    for ind, stat in stats.items():
        if stat["rank_pct"] > RANK_PCT_MAX:
            continue
        group = [z for z in zt_rows if (z["industry"] or "").strip() == ind]
        if len(group) < MIN_LIMIT_UP:
            continue
        item = _direction_item(ind, group, stat, stat["rank_pct"],
                               flow.get(_norm_industry(ind)),
                               DIRECTION_DAY_WORD.get(kind, "今日"))
        if item is not None:
            candidates.append(item)

    candidates.sort(key=lambda x: (-x["direction_score"], -x["limit_up_count"],
                                   -x["max_boards"], -x["pct_chg_avg"], x["industry"]))
    items = candidates[:DIRECTION_LIMIT]
    for i, item in enumerate(items):
        item["rank"] = i + 1
    # 按契约字段顺序输出（rank 放最前，便于前端渲染）
    ordered = []
    for item in items:
        ordered.append({k: item[k] for k in (
            "rank", "industry", "direction_score", "limit_up_count", "max_boards",
            "board_dist", "pct_chg_avg", "rank_pct", "net_inflow_yi", "logic",
            "members", "trigger", "invalidate")})

    candidates_count = len(candidates)
    notice = None
    if not zt_rows:
        notice = {"code": "NO_LIMIT_UP", "level": "info",
                  "text": "今日无涨停股，未形成方向"}
    elif candidates_count == 0:
        notice = {"code": "NO_QUALIFIED_INDUSTRY", "level": "info",
                  "text": "今日有涨停但无行业满足「涨停 ≥2 家且行业涨幅前 10」"}
    elif len(ordered) < DIRECTION_LIMIT:
        notice = {"code": "FEW_DIRECTIONS", "level": "info",
                  "text": "今日仅 %d 个行业形成梯队，未形成第三方向" % len(ordered)}

    section = {
        "type": "directions",
        "aggregation": "industry",
        "as_of_date": as_of,
        "limit": DIRECTION_LIMIT,
        "count": len(ordered),
        "candidates_count": candidates_count,
        "unclassified_count": unclassified,
        "items": ordered,
    }
    meta = {"zt_count": len(zt_rows), "max_boards": max(
        [_boards_for(z["code"], z["name"], as_of) for z in zt_rows] or [0]),
        "coverage": coverage}
    return section, notice, meta


# ---------------------------------------------------------------- A/B 档
def _bars(code, day, limit=70):
    rows = db.query("SELECT date, open, high, low, close, volume, amount FROM daily "
                    "WHERE code=? AND date<=? ORDER BY date DESC LIMIT ?",
                    (code, day, limit))
    return list(reversed([dict(r) for r in rows]))


def _sma(vals, n):
    if not vals:
        return None
    part = vals[-n:]
    return sum(part) / len(part)


def _pct_between(cur, prev):
    if prev in (None, 0) or cur is None:
        return None
    return (float(cur) / float(prev) - 1.0) * 100.0


def _financial_veto(code):
    rows = db.query("SELECT period, revenue, net_profit FROM financial WHERE code=? "
                    "ORDER BY period DESC LIMIT 12", (code,))
    annual = [r for r in rows if str(r["period"]).endswith("12-31")][:2]
    if annual:
        latest = annual[0]
        if latest["revenue"] is not None and float(latest["revenue"]) < 1e8:
            return "营收 < 1 亿"
        if len(annual) == 2 and all(r["net_profit"] is not None and float(r["net_profit"]) < 0
                                    for r in annual):
            return "连续两年净利润为负"
    return None


def _score_candidate(code, name, day, day_row, strategies, snap):
    bars = _bars(code, day)
    if len(bars) < 21 or bars[-1]["date"] != day:
        return None
    closes = [float(b["close"]) for b in bars]
    highs = [float(b["high"]) for b in bars]
    lows = [float(b["low"]) for b in bars]
    vols = [float(b["volume"] or 0) for b in bars]
    close = closes[-1]
    pct = day_row["pct"]
    st = day_row.get("industry") or ""
    limit = indicators.limit_pct(code, name)
    veto_pct = 15.0 if limit >= 19 else 9.0

    if pct is None:
        return None
    if pct > veto_pct:
        return None
    if len(closes) >= 61 and _pct_between(close, closes[-61]) is not None \
            and _pct_between(close, closes[-61]) > 80:
        return None
    veto_fin = _financial_veto(code)
    if veto_fin:
        return None
    day_amount = day_row.get("amount")
    if day_amount is not None and float(day_amount) < 5000 * 10000:
        return None
    if close < 2.0:
        return None

    ma5, ma10, ma20 = _sma(closes, 5), _sma(closes, 10), _sma(closes, 20)
    ma20_prev = _sma(closes[:-5], 20) if len(closes) > 25 else None
    ma20_up = bool(ma20 is not None and ma20_prev is not None and ma20 > ma20_prev)
    conds = [close > ma5, ma5 > ma10, ma10 > ma20, ma20_up]
    s3 = max(0, 25 - 8 * sum(0 if c else 1 for c in conds))

    prior_high = max(highs[-21:-1]) if len(highs) >= 21 else None
    bias = (close / ma20 - 1.0) * 100.0 if ma20 else 0.0
    if bias > 15:
        s4 = 0
    elif prior_high and close > prior_high:
        s4 = 12
    elif prior_high and (prior_high - close) / prior_high < 0.05:
        s4 = 8
    else:
        s4 = 0

    vr = None
    if len(vols) >= 6 and sum(vols[-6:-1]) > 0:
        vr = vols[-1] / (sum(vols[-6:-1]) / 5.0)
    turnover = snap.get("turnover")
    slope = None
    if len(vols) >= 8 and sum(vols[-8:-3]) > 0:
        slope = (sum(vols[-3:]) / 3.0) / (sum(vols[-8:-3]) / 5.0) - 1.0
    s2 = 0.0
    s2 += min(max((vr or 0) / 3.0, 0), 1) * 10
    s2 += min(max((float(turnover or 0)) / 10.0, 0), 1) * 8
    s2 += min(max(((slope or -0.5) + 0.5), 0), 1) * 7
    s2 = round(s2, 2)

    n_strategy = max(1, len(strategies))
    s1 = round(30 * (1 - 0.5 ** n_strategy), 2)

    boards = _boards_for(code, name, day)
    risk = 0
    if 7 <= pct <= veto_pct:
        risk += 10
    if boards >= 3:
        risk += 10
    if bias > 15:
        risk += 8
    if len(highs) >= 6:
        amplitude = (max(highs[-5:]) / min(lows[-5:]) - 1.0) * 100.0 if min(lows[-5:]) else 0
        if amplitude > 25:
            risk += 5
    fin_rows = db.query("SELECT profit_yoy FROM financial WHERE code=? "
                        "ORDER BY period DESC LIMIT 1", (code,))
    if fin_rows and fin_rows[0]["profit_yoy"] is not None \
            and float(fin_rows[0]["profit_yoy"]) < -50:
        risk += 5
    risk = min(risk, 30)

    score = int(max(0, min(100, round(s1 + s2 + s3 + s4 - risk))))
    amount = None
    if day_amount is not None:
        amount = _r2(float(day_amount))   # 当日 daily.amount，单位：元
    return {
        "code": code, "name": name, "industry": st or "未分类", "close": _r2(close),
        "pct_chg": _r2(pct), "strategies": strategies, "score": score,
        "score_detail": {"S1": int(round(s1)), "S2": int(round(s2)),
                         "S3": int(round(s3)), "S4": int(round(s4)), "R": int(risk)},
        "boards": boards,
        "buy_ref": _r2(close * 0.995),
        "buy_range": [_r2(close * 0.99), _r2(close * 1.01)],
        "stop_loss": _r2(close * 0.95),
        "target_price": _r2(close * 1.10),
        "hold_days": "3-8 个交易日",
        "amount": amount,
    }


def _tier_of(score):
    if score >= A_SCORE:
        return "A"
    if score >= B_SCORE:
        return "B"
    return None


def _snap_map(as_of, degraded):
    """评分快照切面：只读 data_date 当日的 live 快照；缺失降级，不回退最新。"""
    if not config.SNAPSHOT_HISTORY:
        return {r["code"]: dict(r) for r in db.query(
            "SELECT code, turnover, volume_ratio FROM snapshot")}
    rows = db.query("SELECT code, turnover, volume_ratio FROM snapshot_daily "
                    "WHERE date=? AND src='live'", (as_of,))
    if rows:
        return {r["code"]: dict(r) for r in rows}
    # 过渡兼容：仅同日且历史表尚无该日行（首启 seed 前窗口）才回退
    if db.get_meta("snapshot_on") == as_of:
        rows = db.query("SELECT code, turnover, volume_ratio FROM snapshot")
        if rows:
            return {r["code"]: dict(r) for r in rows}
    if "snapshot" not in degraded:
        degraded.append("snapshot")
    return {}


def is_snapshot_baseline(date):
    """基线日：该日有 live 快照且行数 ≥4500。"""
    row = db.query("SELECT COUNT(*) AS c FROM snapshot_daily "
                   "WHERE date=? AND src='live'", (date,))
    return bool(row and int(row[0]["c"]) >= config.SNAPSHOT_MIN_ROWS)


def _risk_flags(code, as_of):
    flags = []
    row = db.query("SELECT list_date FROM stock WHERE code=?", (code,))
    ld = row[0]["list_date"] if row else None
    if ld and ld <= as_of:
        days = [d for d in _calendar_dates() if ld <= d <= as_of]
        if not days:
            days = [x["date"] for x in db.query(
                "SELECT DISTINCT date FROM daily WHERE code=? AND date>=? AND date<=?",
                (code, ld, as_of))]
        if len(days) < 60:
            flags.append("new_stock")
    elif not ld:
        # 契约 §4.2：list_date 缺失才回退日线根数判定；不得用最早日线冒充上市日
        bars = db.query("SELECT COUNT(*) c FROM daily WHERE code=? AND date<=?",
                        (code, as_of))[0]["c"]
        if int(bars) < config.NEW_STOCK_BARS:
            flags.append("new_stock")
    unlock = db.query(
        "SELECT 1 FROM stock_unlock WHERE code=? AND date>=? AND date<=?"
        " AND ratio_pct>=? LIMIT 1",
        (code, as_of, (datetime.strptime(as_of, "%Y-%m-%d")
                       + timedelta(days=config.UNLOCK_ALERT_DAYS)).strftime("%Y-%m-%d"),
         config.UNLOCK_ALERT_PCT))
    if unlock:
        flags.append("unlock_soon")
    return flags


def _reason_with_flags(reason, flags):
    """风险尾标预留空间，保证 60 字内保留「次新」「解禁临近」。"""
    tails = []
    if "new_stock" in flags:
        tails.append("次新")
    if "unlock_soon" in flags:
        tails.append("解禁临近")
    reason = str(reason or "").rstrip("；")
    if not tails:
        return reason[:60]
    suffix = "；".join(tails)
    room = 60 - len(suffix) - (1 if reason else 0)
    base = reason[:max(0, room)]
    return ((base + "；" + suffix) if base else suffix)[:60]


def _build_tiers(as_of, degraded, snaps=None):
    rows = db.query("SELECT code, name, strategy, reasons, source FROM signals "
                    "WHERE date=?", (as_of,))
    if not rows:
        degraded.append("signals")
        return None, None, 0
    grouped = {}
    for r in rows:
        g = grouped.setdefault(r["code"], {"name": r["name"], "strategies": [], "reasons": []})
        if r["strategy"] not in g["strategies"]:
            g["strategies"].append(r["strategy"])
        try:
            for x in json.loads(r["reasons"] or "[]"):
                # 只把成立依据带进 tier 文案，未满足项（✘）不作为推荐逻辑展示
                if str(x).startswith("✘"):
                    continue
                if x not in g["reasons"]:
                    g["reasons"].append(x)
        except Exception:
            pass
    day_map = {r["code"]: r for r in _load_day(as_of)}
    snaps = snaps or {}
    candidates = []
    for code, g in grouped.items():
        drow = day_map.get(code)
        if not drow or not g["name"]:
            continue
        if _is_st(g["name"]):
            continue
        item = _score_candidate(code, g["name"], as_of, drow, g["strategies"],
                                snaps.get(code) or {})
        if item is None:
            continue
        reasons = g["reasons"][:3]
        flags = _risk_flags(code, as_of)
        item["reason"] = _reason_with_flags(
            ("；".join(reasons) if reasons else
             "共振 %d、涨幅 %.2f%%、量能/趋势达标"
             % (len(g["strategies"]), item["pct_chg"])), flags)
        if flags:
            item["risk_flags"] = flags
        candidates.append(item)

    candidates.sort(key=lambda x: (-x["score"], -len(x["strategies"]),
                                   -(x["amount"] or 0), x["code"]))
    picked_a, picked_b = [], []
    per_industry = {}
    for item in candidates:
        ind = item["industry"] or "未分类"
        if per_industry.get(ind, 0) >= SAME_INDUSTRY_MAX:
            continue
        tier = _tier_of(item["score"])
        if tier == "A":
            if len(picked_a) < A_LIMIT:
                picked_a.append(item)
                per_industry[ind] = per_industry.get(ind, 0) + 1
        elif tier == "B" and len(picked_b) < B_LIMIT:
            picked_b.append(item)
            per_industry[ind] = per_industry.get(ind, 0) + 1
    return picked_a, picked_b, len(candidates)


# ---------------------------------------------------------------- payload
def _as_of_date(kind, trade_date):
    if kind == KIND_PREMARKET:
        prev = _prev_trade_date(trade_date)
        if not prev:
            raise DataNotReady("未找到 %s 之前的交易日数据" % trade_date)
        return prev
    return trade_date


def _scan_at_for(data_date):
    """仅当 last_scan_at 与 data_date 同日且格式完整时返回，否则 null。"""
    raw = db.get_meta("last_scan_at")
    raw = str(raw or "")
    if not data_date or not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", raw):
        return None
    return raw if raw[:10] == str(data_date) else None


def _check_data_ready(as_of, universe):
    rows = db.query("SELECT COUNT(*) AS c FROM daily WHERE date=?", (as_of,))
    scanned = int(rows[0]["c"]) if rows else 0
    if scanned == 0:
        raise DataNotReady("%s 无日线数据，数据未就绪" % as_of)
    if universe and scanned < max(50, int(universe * 0.5)):
        raise DataNotReady("%s 仅 %d/%d 只有日线，数据未就绪" % (as_of, scanned, universe))
    if as_of != _today():
        gap = (_parse_day(_today()) - _parse_day(as_of)).days
        if gap > 12:
            raise DataNotReady("%s 数据已过期 %d 天，数据未就绪" % (as_of, gap))
    return scanned


def _tone(zt_count, coverage, degraded):
    if "industry" in degraded:
        return "防守"
    if zt_count >= 80:
        return "进攻"
    if zt_count >= 30:
        return "均衡"
    return "防守"


def build_payload(kind, trade_date, late=0):
    """按契约 v1.1 生成 payload（纯读，不落库）。"""
    if kind not in KINDS:
        raise InvalidConfig("kind 仅支持 premarket / postmarket / midday", "INVALID_KIND")
    if kind == KIND_MIDDAY:
        return _build_midday_payload(trade_date, late=late)
    cfg = get_config()
    as_of = _as_of_date(kind, trade_date)
    universe = _stock_count()
    scanned = _check_data_ready(as_of, universe)
    covered, total = _industry_coverage()
    degraded = []
    if total and covered / float(total) < INDUSTRY_COVERAGE_MIN:
        degraded.append("industry")

    directions, dir_notice, dir_meta = _build_directions(
        kind, as_of, {"covered": covered, "total": total}, cfg.get("fundflow_enabled", True))
    if kind == KIND_POSTMARKET:
        snaps = _snap_map(as_of, degraded)
        tier_a, tier_b, candidate_total = _build_tiers(as_of, degraded, snaps)
    else:
        tier_a, tier_b, candidate_total = [], [], 0
    tier_a = tier_a or []
    tier_b = tier_b or []
    scan_at = _scan_at_for(as_of)

    sections = []
    tone = _tone(dir_meta["zt_count"], (covered, total), degraded)
    if kind == KIND_PREMARKET:
        headline_text = "昨日涨停 %d 家，最高 %d 板，关注 %d 个行业方向" % (
            dir_meta["zt_count"], dir_meta["max_boards"], directions["count"])
    else:
        headline_text = "今日涨停 %d 家，形成 %d 个行业方向，A 档 %d 只 / B 档 %d 只" % (
            dir_meta["zt_count"], directions["count"], len(tier_a), len(tier_b))
    sections.append({"type": "headline", "title": KIND_LABEL[kind], "tone": tone,
                     "text": headline_text})
    sections.append(directions)

    if tier_a:
        sections.append({"type": "tier", "tier": "A", "title": "A 档核心清单",
                         "items": tier_a})
    if tier_b:
        sections.append({"type": "tier", "tier": "B", "title": "B 档观察清单",
                         "items": tier_b})

    if kind == KIND_POSTMARKET:
        from . import midday
        prev = _prev_trade_date(trade_date)
        if prev:
            review = midday.build_review(prev, trade_date)
            if review:
                sections.append(review)

    if dir_notice:
        sections.append(dict(dir_notice, type="notice"))
    if "industry" in degraded:
        sections.append({"type": "notice", "code": "INDUSTRY_DEGRADED", "level": "warn",
                         "text": "行业数据覆盖不足，方向可能不完整"})
    if late:
        sections.append({"type": "notice", "code": "DELAYED", "level": "warn",
                         "text": "本次推送为停机补偿，生成时间晚于计划时点"})
    if "signals" in degraded and kind == KIND_POSTMARKET:
        sections.append({"type": "notice", "code": "SCAN_ABSENT", "level": "warn",
                         "text": "今日扫描结果缺失，A/B 档清单本次未生成"})
    if scan_at is None:
        sections.append({"type": "notice", "code": "SCAN_STALE", "level": "warn",
                         "text": "扫描时间与数据日不一致，本推信号可能滞后"})
    sections.append({"type": "notice", "code": "EXTERNAL_DATA_ABSENT", "level": "info",
                     "text": "外部资讯未接入，本推仅基于本地行情与财务数据"})
    sections.append({"type": "disclaimer",
                     "text": "方向按东财行业分类聚合，不代表建议买入。%s" % DEFAULT_DISCLAIMER})

    payload = {
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
        "trade_date": trade_date,
        "generated_at": _now(),
        "data": {
            "data_date": as_of,
            "scan_at": scan_at,
            "universe": universe,
            "scanned": scanned,
            "aggregation": "industry",
            "industry_coverage": {"covered": covered, "total": total},
            "degraded": sorted(set(degraded)),
            "disclaimer": DEFAULT_DISCLAIMER,
        },
        "sections": sections,
    }
    if candidate_total == 0 and kind == KIND_POSTMARKET and "signals" not in degraded:
        payload["data"]["degraded"] = sorted(set(degraded + ["tier"]))
    return payload


# ---------------------------------------------------------------- 盘中 payload
def _midday_market(meta, rows):
    live = [r for r in rows if r["pct_chg"] is not None]
    up = sum(1 for r in live if r["pct_chg"] > 0)
    down = sum(1 for r in live if r["pct_chg"] < 0)
    amount_yi = sum((r["amount"] or 0) for r in live) / 1e8 if live else None
    pools = meta.get("pools") if "pools" in meta else None
    indexes = []
    for it in meta.get("index_quotes") or []:
        indexes.append({"name": it.get("name"), "price": _r2(it.get("price")),
                        "pct_chg": _r2(it.get("pct_chg"))})
    return {
        "type": "market",
        "indexes": indexes,
        "breadth": {"total": len(live), "up": up, "down": down,
                    "flat": len(live) - up - down,
                    "amount_yi": _r2(amount_yi)},
        "limits": {"zt": (pools or {}).get("zt") if pools is not None else None,
                   "zb": (pools or {}).get("zb") if pools is not None else None,
                   "dt": (pools or {}).get("dt") if pools is not None else None},
        "stat_time": meta.get("captured_at"),
    }


def _midday_directions(day, rows):
    ind_map = {r["code"]: (r["industry"] or "未分类")
               for r in db.query("SELECT code, industry FROM stock")}
    agg = {}
    for r in rows:
        if r["pct_chg"] is None:
            continue
        ind = ind_map.get(r["code"]) or "未分类"
        if ind == "未分类":
            continue
        a = agg.setdefault(ind, {"sum": 0.0, "n": 0})
        a["sum"] += r["pct_chg"]
        a["n"] += 1
    ordered = sorted(agg.items(), key=lambda kv: -(kv[1]["sum"] / kv[1]["n"]))
    items = []
    for i, (ind, a) in enumerate(ordered[:3]):
        items.append({"rank": i + 1, "industry": ind, "count": a["n"],
                      "pct_chg_avg": _r2(a["sum"] / a["n"]), "members": []})
    return {"type": "directions", "aggregation": "industry", "as_of_date": day,
            "limit": DIRECTION_LIMIT, "count": len(items), "items": items}


def _build_midday_payload(trade_date, late=0):
    """盘中 payload：数据未就绪抛 DATA_NOT_READY；覆盖率不足走 MIDDAY_DATA_MISSING。"""
    from . import midday
    day = str(trade_date)
    row = db.query("SELECT MAX(date) AS d FROM daily WHERE date<?", (day,))
    daily_date = row[0]["d"] if row else None
    if not daily_date:
        raise DataNotReady("%s 之前无日线数据，盘中数据未就绪" % day)
    meta = midday.snapshot_meta(day)
    if not meta:
        raise DataNotReady("%s 无 11:32 快照采集记录，盘中数据未就绪" % day)
    captured = str(meta.get("captured_at") or "")
    if captured[:10] != day:
        raise DataNotReady("盘中快照采集时刻 %s 与交易日 %s 不一致" % (captured, day))
    scan_at = "%s 11:32:00" % day
    if scan_at[:10] != day:
        raise DataNotReady("盘中判定时刻与交易日不一致")

    rows = [dict(r) for r in db.query(
        "SELECT * FROM snapshot_midday WHERE date=? ORDER BY code", (day,))]
    cov = midday.coverage_of(day, meta)
    missing = cov is None or float(cov) < midday.COVERAGE_MIN
    quote = midday.payload_quote(day)
    if not missing and quote.get("session") != "midday":
        quote = dict(quote, session="midday")

    signals = [] if missing else midday.load_signals(day)
    valid = []
    snap_map = {r["code"]: r for r in rows}
    for s in signals:
        snap = snap_map.get(s["code"])
        if not snap or snap.get("low") is None or snap.get("high") is None:
            continue
        if not (float(snap["low"]) <= float(s["price"]) <= float(snap["high"])):
            continue
        if s.get("strategy") == "s1":
            continue
        if not s.get("key_level") or float(s["key_level"]) <= 0:
            continue
        valid.append(s)
    directions = (_midday_directions(day, rows) if not missing
                  else {"type": "directions", "aggregation": "industry",
                        "as_of_date": day, "limit": DIRECTION_LIMIT, "count": 0,
                        "items": []})

    notices = []
    if missing:
        notices.append({"type": "notice", "code": "MIDDAY_DATA_MISSING", "level": "warn",
                        "text": "盘中快照覆盖率 %s%%（<95%%），本次不生成盘中信号，页面保持上一交易日收盘口径"
                                % ("-" if cov is None else cov)})
    else:
        stats = midday.signal_stats(day)
        skipped = int(stats.get("s1_skipped") or 0)
        history = int(stats.get("history") or 0)
        adjust = int(stats.get("adjust") or 0)
        detect = int(stats.get("detect") or 0)
        if skipped or history or adjust or detect:
            notices.append({
                "type": "notice", "code": "MIDDAY_PARTIAL", "level": "warn",
                "text": "已跳过 %d 个战法：s1（需次日确认）；历史不足 %d 只、复权异常 %d 只、检测异常 %d 只"
                        % (skipped, history, adjust, detect)})

    headline = "方向 %d 个 / 盘中信号 %d 只" % (directions["count"], len(valid))
    sections = [
        {"type": "headline", "title": KIND_LABEL[KIND_MIDDAY], "tone": "均衡",
         "text": headline},
        _midday_market(meta, rows),
        directions,
        {"type": "intraday_signals", "items": valid},
    ]
    sections.extend(notices[:2])

    degraded = []
    if missing:
        degraded.append("midday")
    if quote.get("reason") == "POOL_MISSING":
        degraded.append("pools")
    if quote.get("reason") == "INDEX_MISSING":
        degraded.append("indexes")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "kind": KIND_MIDDAY,
        "trade_date": day,
        "generated_at": _now(),
        "data": {
            "data_date": day,
            "daily_date": daily_date,
            "snapshot_at": captured,
            "scan_at": scan_at,
            "quote": quote,
            "late": bool(late),
            "universe": int(meta.get("expected") or _stock_count()),
            "scanned": int(meta.get("received") or len(rows)),
            "aggregation": "industry",
            "industry_coverage": {"covered": len(rows),
                                  "total": int(meta.get("expected") or _stock_count())},
            "degraded": sorted(set(degraded)),
            "disclaimer": DEFAULT_DISCLAIMER,
        },
        "sections": sections,
    }
    return payload


# ---------------------------------------------------------------- 文本渲染
TEXT_MAX = 1000


def _clip_text(text, limit):
    s = str(text or "").replace("\n", " ").strip()
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"


def _data_cutoff(data, fallback_date):
    """数据截止展示到 HH:MM；scan_at 为空时明确标注未知，不回退其它时间。"""
    scan = str(data.get("scan_at") or "")
    scan_date = scan[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", scan) else None
    day = data.get("data_date") or scan_date or fallback_date or "-"
    m = re.search(r"([01]\d|2[0-3]):[0-5]\d", scan)
    if not m:
        return "%s 扫描时间未知" % day
    return "%s %s" % (day, m.group(0))


def render_text(payload):
    kind = payload["kind"]
    trade_date = payload["trade_date"]
    data = payload.get("data") or {}
    limit = MIDDAY_TEXT_MAX if kind == KIND_MIDDAY else TEXT_MAX
    head = "【%s】%s｜数据截止 %s｜生成 %s" % (
        KIND_LABEL.get(kind, "推送"), trade_date,
        _data_cutoff(data, trade_date),
        (payload.get("generated_at") or "")[11:16] or "-")
    lines = [head]
    for sec in payload.get("sections") or []:
        stype = sec.get("type")
        if stype == "headline":
            lines.append("%s：%s" % (sec.get("title"), _clip_text(sec.get("text"), 80)))
        elif stype == "directions":
            if kind == KIND_MIDDAY:
                lines.append("盘中方向（行业聚合）")
                for item in sec.get("items") or []:
                    lines.append("%d) %s（%d 只·均涨 %.2f%%）" % (
                        item["rank"], item["industry"], item["count"],
                        item.get("pct_chg_avg") or 0))
                if not (sec.get("items") or []):
                    lines.append("  盘中未形成方向")
                continue
            lines.append(DIRECTION_TITLE.get(kind, "方向"))
            for item in sec.get("items") or []:
                lines.append("%d) %s（涨停 %d 家·最高 %d 板）" % (
                    item["rank"], item["industry"], item["limit_up_count"], item["max_boards"]))
                lines.append("  逻辑：%s" % _clip_text(item["logic"], 70))
                if item.get("net_inflow_yi") is not None:
                    lines.append("  资金净额：%.2f 亿" % item["net_inflow_yi"])
                members = "、".join("%s %s" % (m["code"], m["name"]) for m in item["members"])
                lines.append("  代表：%s" % _clip_text(members, 90))
                lines.append("  成立：%s｜失效：%s" % (
                    _clip_text(item["trigger"], 35), _clip_text(item["invalidate"], 35)))
            if not (sec.get("items") or []):
                lines.append("  今日未形成方向")
        elif stype == "market":
            parts = []
            for it in sec.get("indexes") or []:
                if it.get("pct_chg") is not None:
                    parts.append("%s %+.2f%%" % (it.get("name"), it["pct_chg"]))
            breadth = sec.get("breadth") or {}
            if breadth.get("total") is not None:
                parts.append("涨 %s / 跌 %s" % (breadth.get("up"), breadth.get("down")))
            limits = sec.get("limits") or {}
            if limits.get("zt") is not None:
                parts.append("涨停 %s / 炸板 %s / 跌停 %s" % (
                    limits.get("zt"), limits.get("zb"), limits.get("dt")))
            lines.append("市场：" + ("｜".join(parts) if parts else "指数与涨跌家数缺失"))
        elif stype == "intraday_signals":
            items = sec.get("items") or []
            lines.append("盘中信号（%d 只）" % len(items))
            for item in items:
                lines.append("  %s %s｜%s｜%s｜现价 %.2f｜关键位 %.2f" % (
                    item["code"], item["name"], item.get("industry"),
                    item.get("strategy_name"), item["price"], item["key_level"]))
            if items:
                lines.append("  " + (items[0].get("note") or ""))
        elif stype == "tier":
            lines.append("%s（%d 只）" % (sec.get("title"), len(sec.get("items") or [])))
            for item in sec.get("items") or []:
                lines.append("  %s %s｜%s｜%d分｜%s" % (
                    item["code"], item["name"], item["industry"], item["score"],
                    _clip_text(item["reason"], 30)))
        elif stype == "intraday_review":
            counts = sec.get("counts") or {}
            lines.append("盘中信号复核：延续 %s / 失效 %s / 新增 %s" % (
                counts.get("continued"), counts.get("invalidated"), counts.get("new")))
            for item in (sec.get("invalidated") or [])[:3]:
                lines.append("  失效 %s %s｜%s" % (
                    item.get("code"), item.get("name"), item.get("reason") or ""))
        elif stype == "notice":
            lines.append(_clip_text(sec.get("text"), 60))
        elif stype == "disclaimer":
            lines.append(DEFAULT_DISCLAIMER)
    text = "\n".join(lines)
    if kind == KIND_MIDDAY:
        if len(text) > limit:
            text = text[:limit - 1].rstrip() + "…"
        return text
    if len(text) <= limit:
        return text
    # 超长时保留末行免责声明，压缩正文并在行边界收尾
    tail = lines[-1] if lines else ""
    body = "\n".join(lines[:-1])
    budget = limit - len(tail) - 2
    if budget > 0:
        if len(body) > budget:
            body = body[:budget]
            cut = body.rfind("\n")
            if cut > budget * 0.6:
                body = body[:cut]
            body = body.rstrip() + "…"
        text = body + "\n" + tail
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text


# ---------------------------------------------------------------- 哈希 / 落库
def _round_all(obj):
    if isinstance(obj, dict):
        return {k: _round_all(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_round_all(v) for v in obj]
    if isinstance(obj, float):
        return round(obj, 2)
    return obj


def payload_hash(payload):
    p = copy.deepcopy(payload)
    p.pop("generated_at", None)
    p.pop("published_at", None)
    p.pop("republished_at", None)
    if isinstance(p.get("data"), dict):
        p["data"].pop("scan_at", None)
    p = _round_all(p)
    raw = json.dumps(p, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _row(mid):
    rows = db.query("SELECT * FROM push_message WHERE id=?", (mid,))
    return dict(rows[0]) if rows else None


def _find(trade_date, kind):
    rows = db.query("SELECT * FROM push_message WHERE trade_date=? AND kind=?",
                    (trade_date, kind))
    return dict(rows[0]) if rows else None


NOTICE_LEVEL_ORDER = {"error": 0, "warn": 1, "info": 2}
NOTICE_CODE_ORDER = {
    # error
    "DATA_NOT_READY": 0,
    # warn：MIDDAY_DATA_MISSING > MIDDAY_PARTIAL > SCAN_ABSENT > INDUSTRY_DEGRADED
    #        > DELAYED > SCAN_STALE
    "MIDDAY_DATA_MISSING": 0, "MIDDAY_PARTIAL": 1, "SCAN_ABSENT": 2,
    "INDUSTRY_DEGRADED": 3, "DELAYED": 4, "SCAN_STALE": 5,
    # info
    "NO_LIMIT_UP": 0, "NO_QUALIFIED_INDUSTRY": 1, "FEW_DIRECTIONS": 2,
    "EXTERNAL_DATA_ABSENT": 3,
}


def _notice_code(payload):
    """主 notice：error > warn > info；同级按契约固定顺序，再按出现顺序。"""
    notices = []
    for idx, sec in enumerate(payload.get("sections") or []):
        if sec.get("type") == "notice":
            notices.append((NOTICE_LEVEL_ORDER.get(sec.get("level"), 3),
                            NOTICE_CODE_ORDER.get(sec.get("code"), 99), idx,
                            sec.get("code")))
    if not notices:
        return None
    return min(notices, key=lambda x: (x[0], x[1], x[2]))[3]


def _write_message(trade_date, kind, payload, status, source, late, error=None,
                   existing=None, reset_read=False):
    text = render_text(payload)
    h = payload_hash(payload)
    now = _now()
    degraded = json.dumps((payload.get("data") or {}).get("degraded") or [],
                          ensure_ascii=False)
    if existing:
        mid = existing["id"]
        version = int(existing["version"]) + 1
        published_at = existing["published_at"]
        republished_at = existing["republished_at"]
        read_at = None if reset_read else existing["read_at"]
        if existing["status"] == STATUS_PUBLISHED and status != STATUS_PUBLISHED:
            republished_at = now
        conn = db.get_conn()
        with db._write_lock:
            conn.execute(
                "UPDATE push_message SET status=?, schema_version=?, content_hash=?,"
                " payload_json=?, payload_text=?, data_date=?, scan_at=?, notice_code=?,"
                " degraded=?, late=?, version=?, source=?, error=?, generated_at=?,"
                " published_at=?, republished_at=?, read_at=?, updated_at=? WHERE id=?",
                (status, SCHEMA_VERSION_INT, h, json.dumps(payload, ensure_ascii=False),
                 text, payload["data"].get("data_date"), payload["data"].get("scan_at"),
                 _notice_code(payload), degraded, int(late), version, source, error,
                 payload["generated_at"], published_at, republished_at, read_at, now, mid))
            conn.commit()
        return mid
    conn = db.get_conn()
    with db._write_lock:
        cur = conn.execute(
            "INSERT INTO push_message(trade_date, kind, status, schema_version, content_hash,"
            " payload_json, payload_text, data_date, scan_at, notice_code, degraded, late,"
            " version, source, error, generated_at, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (trade_date, kind, status, SCHEMA_VERSION_INT, h,
             json.dumps(payload, ensure_ascii=False), text,
             payload["data"].get("data_date"), payload["data"].get("scan_at"),
             _notice_code(payload), degraded, int(late), 1, source, error,
             payload["generated_at"], now, now))
        conn.commit()
        return int(cur.lastrowid)


def _dispatch_published(mid, payload, trigger="publish"):
    try:
        from . import channels
        channels.dispatch(mid, payload, trigger)
    except Exception as e:
        logger.warning("外部渠道投递触发失败（不影响发布）：%s", e)


def _publish_row(mid, payload):
    now = _now()
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("UPDATE push_message SET status=?, published_at=?, updated_at=? "
                     "WHERE id=?", (STATUS_PUBLISHED, now, now, mid))
        conn.commit()
    _record_outcomes(mid, payload)
    try:
        refresh_outcomes(message_id=mid)
    except Exception as e:
        logger.warning("发布后回填表现失败（不影响发布）：%s", e)
    _dispatch_published(mid, payload)


def _hold_days_for(strategies):
    """持有期四级回退：tactic -> book -> strategy -> default。"""
    ids = [s for s in (strategies or []) if isinstance(s, str)]
    if ids:
        tmap = tactics.tactics_map()
        for sid in ids:
            t = tmap.get(sid) or {}
            v = t.get("max_hold_days")
            if isinstance(v, int) and v > 0:
                return v, "tactic"
        for sid in ids:
            if sid.startswith("cbd_"):
                return 5, "book"
            if sid.startswith("jd_"):
                return 10, "book"
            if sid in ("s1", "s2", "s3"):
                return 5, "strategy"
    return 5, "default"


def _record_outcomes(mid, payload):
    rows = []
    trade_date = payload["trade_date"]
    kind = payload["kind"]
    for sec in payload.get("sections") or []:
        if sec.get("type") == "directions":
            for item in sec.get("items") or []:
                for m in item.get("members") or []:
                    hold, src = _hold_days_for(item.get("strategies"))
                    rows.append((mid, trade_date, kind, m["code"], m.get("name"),
                                 "direction", item.get("industry"), item.get("rank"),
                                 m.get("close"), None, None, hold, src))
        elif sec.get("type") == "tier":
            for item in sec.get("items") or []:
                hold, src = _hold_days_for(item.get("strategies"))
                rows.append((mid, trade_date, kind, item["code"], item.get("name"),
                             sec.get("tier"), item.get("industry"), None,
                             item.get("close"), item.get("stop_loss"),
                             item.get("target_price"), hold, src))
    if not rows:
        return
    conn = db.get_conn()
    now = _now()
    with db._write_lock:
        conn.executemany(
            "INSERT INTO signal_outcome(message_id, trade_date, kind, code, name,"
            " bucket, industry, rank, base_close, stop_price, target_price,"
            " max_hold_days, hold_source, outcome_status, computed_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)"
            " ON CONFLICT(message_id, code, bucket) DO UPDATE SET"
            " trade_date=excluded.trade_date, kind=excluded.kind, name=excluded.name,"
            " industry=excluded.industry, rank=excluded.rank, base_close=excluded.base_close,"
            " stop_price=excluded.stop_price, target_price=excluded.target_price,"
            " max_hold_days=COALESCE(signal_outcome.max_hold_days, excluded.max_hold_days),"
            " hold_source=COALESCE(signal_outcome.hold_source, excluded.hold_source),"
            " updated_at=excluded.updated_at",
            [r + (now, now) for r in rows])
        conn.commit()


def _entry_day(row):
    if row["kind"] == KIND_PREMARKET:
        return row["trade_date"]
    return _next_trade_date(row["trade_date"])


def _bar_for(code, day):
    rows = db.query(
        "SELECT d.open,d.high,d.low,d.close,d.volume,"
        " (SELECT p.close FROM daily p WHERE p.code=d.code AND p.date<d.date"
        "  ORDER BY p.date DESC LIMIT 1) AS prev_close"
        " FROM daily d WHERE d.code=? AND d.date=?", (code, day))
    return rows[0] if rows else None


def _last_daily_date():
    r = db.query("SELECT MAX(date) AS d FROM daily")
    return r[0]["d"] if r else None


def _unfillable(conn, row, reason):
    conn.execute("UPDATE signal_outcome SET entry_filled=0, unfillable_reason=?,"
                 " outcome_status='unfillable', updated_at=?, computed_at=? WHERE id=?",
                 (reason, _now(), _now(), row["id"]))


def refresh_outcomes(message_id=None, limit=5000, recompute=False, rounds=3):
    """状态机回填：pending -> filled -> closed；unfillable 不计分母。"""
    updated = pending = unfillable = closed = 0
    seen = set()
    for _ in range(max(1, rounds)):
        sql = ("SELECT * FROM signal_outcome WHERE (outcome_status IS NULL"
               " OR outcome_status IN ('pending','filled'))")
        params = []
        if recompute:
            sql = ("SELECT * FROM signal_outcome WHERE (outcome_status IS NULL"
                   " OR outcome_status IN ('pending','filled','closed','unfillable'))")
        if message_id is not None:
            sql += " AND message_id=?"
            params.append(message_id)
        rows = db.query(sql + " ORDER BY id LIMIT ?", tuple(params + [limit]))
        rows = [r for r in rows if r["id"] not in seen]
        if not rows:
            break
        conn = db.get_conn()
        touched = 0
        for r in rows:
            seen.add(r["id"])
            try:
                status = r["outcome_status"] or "pending"
                if not r["max_hold_days"]:
                    conn.execute("UPDATE signal_outcome SET max_hold_days=5,"
                                 " hold_source='default', updated_at=? WHERE id=?",
                                 (_now(), r["id"]))
                    conn.commit()
                    r = {**dict(r), "max_hold_days": 5, "hold_source": "default"}
                if status == "closed" and not recompute:
                    continue
                entry_date = r["entry_date"] or _entry_day(r)
                if not entry_date:
                    pending += 1
                    continue
                bar = _bar_for(r["code"], entry_date)
                last = _last_daily_date()
                if not bar:
                    if last and entry_date <= last:
                        _unfillable(conn, r, "no_bar")
                        unfillable += 1
                    else:
                        conn.execute("UPDATE signal_outcome SET outcome_status='pending',"
                                     " unfillable_reason='no_bar', updated_at=? WHERE id=?",
                                     (_now(), r["id"]))
                        pending += 1
                    conn.commit()
                    touched += 1
                    continue
                if status == "pending" or not r["entry_filled"]:
                    high, low = bar["high"], bar["low"]
                    prev = bar["prev_close"]
                    pct = ((float(bar["close"]) / float(prev) - 1.0) * 100.0
                           if prev not in (None, 0) and bar["close"] is not None else None)
                    reason = None
                    if bar["open"] is None or float(bar["open"]) <= 0 \
                            or bar["volume"] in (None, 0):
                        reason = "suspended"
                    elif high is not None and low is not None \
                            and float(high) == float(low) and pct is not None \
                            and pct >= indicators.limit_pct(r["code"], r["name"]) - 0.15:
                        reason = "limit_up_open"
                    if reason:
                        _unfillable(conn, r, reason)
                        unfillable += 1
                        conn.commit()
                        touched += 1
                        continue
                    conn.execute(
                        "UPDATE signal_outcome SET entry_date=?, entry_open=?,"
                        " entry_filled=1, unfillable_reason=NULL, outcome_status='filled',"
                        " fee_bps=?, updated_at=?, computed_at=? WHERE id=?",
                        (entry_date, _r2(bar["open"]), config.FEE_BPS, _now(), _now(), r["id"]))
                    conn.commit()
                    updated += 1
                    touched += 1
                    r = {**dict(r), "entry_date": entry_date,
                         "entry_open": bar["open"], "entry_filled": 1,
                         "outcome_status": "filled", "fee_bps": config.FEE_BPS}
                    status = "filled"

                if not r["entry_filled"]:
                    pending += 1
                    continue
                hold = int(r["max_hold_days"] or 5)
                cal = [d for d in _calendar_dates() if d >= entry_date]
                if not cal:
                    cal = [x["date"] for x in db.query(
                        "SELECT DISTINCT date FROM daily WHERE date>=? ORDER BY date",
                        (entry_date,))]
                if len(cal) < hold:
                    pending += 1
                    continue
                exit_date = cal[hold - 1]
                ebar = _bar_for(r["code"], exit_date)
                if not ebar or ebar["close"] is None:
                    pending += 1
                    continue
                entry_open = float(r["entry_open"] or bar["open"])
                gross = (float(ebar["close"]) / entry_open - 1.0) * 100.0
                fee = int(r["fee_bps"] or config.FEE_BPS)
                net = gross - fee / 100.0
                net_r = _r2(net)
                win = 1 if net_r > 0 else 0
                conn.execute(
                    "UPDATE signal_outcome SET exit_date=?, exit_close=?, holding_days=?,"
                    " gross_pct=?, net_pct=?, fee_bps=?, win=?, outcome_status='closed',"
                    " updated_at=?, computed_at=? WHERE id=?",
                    (exit_date, _r2(ebar["close"]), hold, _r2(gross), net_r, fee, win,
                     _now(), _now(), r["id"]))
                conn.commit()
                closed += 1
                touched += 1
            except Exception as e:
                logger.warning("outcome %s 回填失败：%s", r["id"], e)
                pending += 1
                try:
                    conn.execute("UPDATE signal_outcome SET outcome_status='pending',"
                                 " updated_at=? WHERE id=?", (_now(), r["id"]))
                    conn.commit()
                except Exception:
                    pass
        if touched == 0:
            break
    total_pending = db.query(
        "SELECT COUNT(*) c FROM signal_outcome WHERE outcome_status IN ('pending','filled')"
        " OR outcome_status IS NULL")[0]["c"]
    info = {"updated": updated, "pending": pending, "unfillable": unfillable,
            "closed": closed, "total_pending": int(total_pending)}
    db.set_meta("outcomes_refresh_at", _now())
    logger.info("表现回填：%s", info)
    return info


def outcomes_summary(window=20, bucket="all"):
    bucket = (bucket or "all").lower()
    where = "WHERE outcome_status='closed' AND entry_filled=1"
    params = []
    if bucket == "direction":
        where += " AND bucket='direction'"
    elif bucket in ("a", "b"):
        where += " AND bucket=?"
        params.append(bucket.upper())
    cutoff = None
    if window and window > 0:
        dates = db.query("SELECT DISTINCT trade_date FROM signal_outcome "
                         "ORDER BY trade_date DESC LIMIT 1 OFFSET ?", (int(window) - 1,))
        if dates:
            cutoff = dates[0]["trade_date"]
            where += " AND trade_date>=?"
            params.append(cutoff)
    buckets = ["direction", "A", "B"] if bucket == "all" else [bucket]
    out = []
    for b in buckets:
        q = where
        p = list(params)
        if b == "direction":
            q += " AND bucket='direction'"
        else:
            q += " AND bucket=?"
            p.append(b.upper() if b in ("a", "b") else b)
        row = db.query("SELECT COUNT(*) samples, COALESCE(SUM(win),0) wins FROM signal_outcome "
                       + q, tuple(p))[0]
        n, wins = int(row["samples"]), int(row["wins"])
        min_n = int(config.WINRATE_MIN_SAMPLES)
        if n == 0:
            rate, display = None, "暂无样本"
        elif n < min_n:
            rate, display = None, "样本不足（%d/%d）" % (n, min_n)
        else:
            rate = int(round(wins * 100.0 / n))
            display = "%d%%" % rate
        out.append({"bucket": b, "samples": n, "wins": wins,
                    "win_rate": rate, "display": display})
    return {"ok": True, "window": window, "cutoff": cutoff,
            "fee_bps": int(config.FEE_BPS), "buckets": out}


def outcomes_list(message_id=None, bucket=None, status=None, page=1, page_size=50):
    page = max(1, int(page or 1))
    page_size = min(200, max(1, int(page_size or 50)))
    where, params = [], []
    if message_id is not None:
        where.append("message_id=?")
        params.append(message_id)
    if bucket:
        where.append("bucket=?")
        params.append(str(bucket).upper() if str(bucket).lower() in ("a", "b")
                     else str(bucket))
    if status:
        where.append("outcome_status=?")
        params.append(status)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    total = db.query("SELECT COUNT(*) c FROM signal_outcome" + clause, tuple(params))[0]["c"]
    rows = db.query("SELECT * FROM signal_outcome" + clause + " ORDER BY id DESC LIMIT ? OFFSET ?",
                    tuple(params + [page_size, (page - 1) * page_size]))
    return {"ok": True, "total": int(total), "page": page, "page_size": page_size,
            "items": [dict(r) for r in rows]}


# ---------------------------------------------------------------- 限流 / 槽位
def _check_rate_limit(kind):
    cfg = get_config()
    interval = int(cfg.get("rate_limit_sec") or 0)
    if interval <= 0:
        return
    key = "push_rate:%s" % kind
    last = db.get_meta(key)
    now_ts = datetime.now().timestamp()
    if last:
        try:
            delta = now_ts - float(last)
        except Exception:
            delta = interval
        if delta < interval:
            raise RateLimited("同一类推送 %.0f 秒内只允许生成一次" % interval,
                              retry_after=interval - delta)
    db.set_meta(key, "%.3f" % now_ts)


def slot_specs(cfg=None):
    cfg = cfg or get_config()
    actions = {"premarket_generate": "generate_publish",
               "midday_generate": "midday_generate",
               "postmarket_scan": "scan_generate_draft",
               "postmarket_publish": "publish"}
    specs = []
    for slot, kind in SLOT_KIND.items():
        specs.append({"slot": slot, "kind": kind, "at": slot_at(cfg, slot),
                      "enabled": slot_enabled(cfg, slot),
                      "action": actions[slot]})
    return specs


def _slot_meta_key(trade_date, slot):
    return "push_slot:%s:%s" % (trade_date, slot)


def _retry_key(trade_date, slot):
    return "push_retry:%s:%s" % (trade_date, slot)


def get_slot_state(trade_date, slot):
    raw = db.get_meta(_slot_meta_key(trade_date, slot))
    if not raw:
        return {"state": "pending"}
    try:
        return json.loads(raw)
    except Exception:
        return {"state": raw}


def set_slot_state(trade_date, slot, state, **kw):
    data = {"state": state, "at": _now()}
    data.update(kw)
    db.set_meta(_slot_meta_key(trade_date, slot), json.dumps(data, ensure_ascii=False))
    return data


def schedule_retry(trade_date, slot, minutes=5, now=None):
    base = now or datetime.now()
    at = (base + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
    db.set_meta(_retry_key(trade_date, slot), at)
    return at


def retry_at(trade_date, slot):
    return db.get_meta(_retry_key(trade_date, slot))


def clear_retry(trade_date, slot):
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("DELETE FROM meta WHERE key=?", (_retry_key(trade_date, slot),))
        conn.commit()


# ---------------------------------------------------------------- 对外服务
def generate(kind, trade_date=None, source="manual", late=0, publish=None, force=False):
    """生成一条推送。premarket 默认直接发布，postmarket 默认只生成 draft。"""
    if kind not in KINDS:
        raise InvalidConfig("kind 仅支持 premarket / postmarket / midday", "INVALID_KIND")
    trade_date = (trade_date or _today()).strip()
    _parse_day(trade_date)
    if not is_trading_day(trade_date):
        raise NonTradingDay("%s 非交易日，不生成推送" % trade_date)
    publish = (kind in AUTO_PUBLISH_KINDS) if publish is None else bool(publish)
    if source == "manual":
        _check_rate_limit(kind)

    with _exclusive():
        existing = _find(trade_date, kind)
        if kind == KIND_MIDDAY and existing and existing["status"] == STATUS_PUBLISHED:
            # 契约 §1.2：同日重复 generate -> version+1 覆盖，不新增第二行
            force = True
        if existing and existing["status"] == STATUS_PUBLISHED and not force:
            raise AlreadyPublished("%s %s 已发布，如需重发请使用 publish(late=1)" % (trade_date, kind))
        payload = build_payload(kind, trade_date, late=late)
        h = payload_hash(payload)
        if existing and existing["content_hash"] == h and not force:
            if publish and existing["status"] != STATUS_PUBLISHED:
                _publish_row(existing["id"], payload)
            row = _row(existing["id"])
            return _public(row, payload=json.loads(row["payload_json"]), changed=False)
        if existing and existing["status"] == STATUS_PUBLISHED:
            # force 覆盖已发布内容：version+1，published_at 不变，read_at 重置
            _write_message(trade_date, kind, payload, STATUS_PUBLISHED,
                           source, late, existing=existing, reset_read=True)
            _record_outcomes(existing["id"], payload)
            _dispatch_published(existing["id"], payload, "republish")
            row = _row(existing["id"])
            return _public(row, payload=json.loads(row["payload_json"]), changed=True)
        mid = _write_message(trade_date, kind, payload, STATUS_DRAFT, source, late,
                             existing=existing)
        if publish:
            _publish_row(mid, payload)
        row = _row(mid)
        return _public(row, payload=json.loads(row["payload_json"]), changed=True)


def generate_midday(trade_date=None, late=0, force_capture=True):
    """11:32 槽位：采集 -> 临时 K 线战法 -> 生成并发布（同日覆盖 version+1）。"""
    from . import midday
    day = (trade_date or _today()).strip()
    info = midday.capture(day, force=force_capture)
    cov = info.get("coverage")
    if cov is None or float(cov) < midday.COVERAGE_MIN:
        raise DataNotReady("盘中快照覆盖率 %s%% 低于 95%%，本次不生成盘中信号"
                           % ("-" if cov is None else cov))
    midday.build_signals(day)
    return generate(KIND_MIDDAY, day, source="scheduler", late=late,
                    publish=True, force=True)


def create_midday_notice(trade_date, message, now=None):
    """11:45 失败说明：先发一条已发布说明，11:46–11:50 重试成功后 version+1 覆盖。"""
    from . import midday
    now = now or datetime.now()
    day = str(trade_date)
    meta = midday.snapshot_meta(day) or {}
    captured = meta.get("captured_at") or "%s 11:32:00" % day
    payload = {
        "schema_version": SCHEMA_VERSION,
        "kind": KIND_MIDDAY,
        "trade_date": day,
        "generated_at": _now(),
        "data": {
            "data_date": day,
            "daily_date": (_last_daily_date() or day),
            "snapshot_at": captured,
            "scan_at": "%s 11:45:00" % day,
            "quote": midday.payload_quote(day),
            "late": False,
            "universe": int(meta.get("expected") or _stock_count()),
            "scanned": int(meta.get("received") or 0),
            "aggregation": "industry",
            "industry_coverage": {"covered": int(meta.get("received") or 0),
                                  "total": int(meta.get("expected") or _stock_count())},
            "degraded": ["midday"],
            "disclaimer": DEFAULT_DISCLAIMER,
        },
        "sections": [
            {"type": "headline", "title": KIND_LABEL[KIND_MIDDAY], "tone": "防守",
             "text": "盘中数据未就绪，本次未生成盘中信号"},
            {"type": "notice", "code": "MIDDAY_DATA_MISSING", "level": "warn",
             "text": "截至 11:45 盘中数据仍不可用：%s；页面保持上一交易日收盘口径，11:46–11:50 将重试"
                     % _clip_text(message, 80)},
        ],
    }
    with _exclusive():
        existing = _find(day, KIND_MIDDAY)
        if existing and existing["status"] == STATUS_PUBLISHED:
            return existing["id"]
        mid = _write_message(day, KIND_MIDDAY, payload, STATUS_PUBLISHED,
                             "scheduler", 0, existing=existing, reset_read=True)
        if not existing or not existing.get("published_at"):
            conn = db.get_conn()
            with db._write_lock:
                conn.execute("UPDATE push_message SET published_at=?, updated_at=?"
                             " WHERE id=?", (_now(), _now(), mid))
                conn.commit()
    return mid


def publish(mid, late=0, force=False):
    """发布 draft；已发布时 late=1（或 force）走补发语义。"""
    late = 1 if late else 0
    with _exclusive():
        row = _row(mid)
        if not row:
            raise MessageNotFound("推送 %s 不存在" % mid)
        if row["status"] == STATUS_FAILED:
            raise MessageStateConflict("失败消息请使用 retry 重新生成后再发布", "MESSAGE_FAILED")
        if row["status"] == STATUS_PUBLISHED:
            if not late and not force:
                raise AlreadyPublished("推送 %s 已发布" % mid)
            late = 1
            if not is_trading_day(row["trade_date"]):
                raise NonTradingDay("原交易日 %s 非交易日，无法补发" % row["trade_date"])
            payload = build_payload(row["kind"], row["trade_date"], late=1)
            _write_message(row["trade_date"], row["kind"], payload, STATUS_PUBLISHED,
                           "republish", 1, existing=row, reset_read=True)
            now = _now()
            conn = db.get_conn()
            with db._write_lock:
                conn.execute("UPDATE push_message SET late=1, republished_at=?, updated_at=? "
                             "WHERE id=?", (now, now, mid))
                conn.commit()
            _record_outcomes(mid, payload)
            try:
                refresh_outcomes(message_id=mid)
            except Exception as e:
                logger.warning("补发后回填表现失败（不影响补发）：%s", e)
            _dispatch_published(mid, payload, "republish")
            row = _row(mid)
            return _public(row, payload=json.loads(row["payload_json"]), changed=True)
        if late:
            raise MessageStateConflict("消息从未发布，无法补发；请先 publish", "NOT_PUBLISHED")
        payload = json.loads(row["payload_json"])
        _publish_row(mid, payload)
        row = _row(mid)
        return _public(row, payload=json.loads(row["payload_json"]), changed=True)


def publish_due(trade_date):
    """16:10 发布槽位：无 draft 时补生成；draft 缺少扫描结果且扫描已补齐时先重生成。"""
    row = _find(trade_date, KIND_POSTMARKET)
    if row and row["status"] == STATUS_PUBLISHED:
        return _public(row, payload=json.loads(row["payload_json"]), changed=False)
    if row and row["status"] == STATUS_DRAFT:
        degraded = json.loads(row["degraded"] or "[]")
        if "signals" in degraded and db.get_meta("last_scan_date") == trade_date:
            return generate(KIND_POSTMARKET, trade_date, source="scheduler",
                            late=int(row["late"]), publish=True, force=True)
        return publish(row["id"])
    if row and row["status"] == STATUS_FAILED:
        return retry(row["id"])
    return generate(KIND_POSTMARKET, trade_date, source="scheduler", late=1, publish=True)


def republish(mid):
    """兼容别名（v1.3 移除）：等价于 publish(late=1)。"""
    return publish(mid, late=1)


def retry(mid):
    with _exclusive():
        row = _row(mid)
        if not row:
            raise MessageNotFound("推送 %s 不存在" % mid)
        if row["status"] != STATUS_FAILED:
            raise MessageStateConflict("仅失败消息支持 retry", "NOT_FAILED")
        if not is_trading_day(row["trade_date"]):
            raise NonTradingDay("%s 非交易日" % row["trade_date"])
        payload = build_payload(row["kind"], row["trade_date"], late=1)
        _write_message(row["trade_date"], row["kind"], payload, STATUS_DRAFT,
                       "retry", 1, existing=row)
        _publish_row(mid, payload)
        row = _row(mid)
        return _public(row, payload=json.loads(row["payload_json"]), changed=True)


def create_failure_notice(trade_date, kind, message):
    """数据始终未就绪时落一条可见的失败消息，避免静默失败。"""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
        "trade_date": trade_date,
        "generated_at": _now(),
        "data": {
            "data_date": None, "scan_at": None,
            "universe": _stock_count(), "scanned": 0,
            "aggregation": "industry",
            "industry_coverage": {"covered": _industry_coverage()[0],
                                  "total": _industry_coverage()[1]},
            "degraded": ["data"],
            "disclaimer": DEFAULT_DISCLAIMER,
        },
        "sections": [
            {"type": "headline", "title": KIND_LABEL.get(kind, "推送"), "tone": "防守",
             "text": "数据未就绪，本次推送生成失败"},
            {"type": "notice", "code": "DATA_NOT_READY", "level": "error",
             "text": "截至计划时点数据仍未就绪：%s" % message},
            {"type": "disclaimer", "text": DEFAULT_DISCLAIMER},
        ],
    }
    with _exclusive():
        existing = _find(trade_date, kind)
        if existing and existing["status"] == STATUS_PUBLISHED:
            return existing["id"]
        return _write_message(trade_date, kind, payload, STATUS_FAILED, "scheduler", 1,
                              error=message, existing=existing)


def create_monitor_notice(trade_date, code, level, text, title="回填监控告警",
                          data_date=None, degraded=None):
    """M5：以 published + notice 段落落一条主界面可见告警（kind=monitor）。"""
    now = _now()
    payload = {
        "schema_version": SCHEMA_VERSION,
        "kind": "monitor",
        "trade_date": trade_date,
        "generated_at": now,
        "data": {
            "data_date": data_date,
            "scan_at": None,
            "universe": _stock_count(),
            "scanned": 0,
            "aggregation": "industry",
            "degraded": list(degraded or ["backfill"]),
            "disclaimer": DEFAULT_DISCLAIMER,
        },
        "sections": [
            {"type": "headline", "title": title, "tone": "防守", "text": text},
            {"type": "notice", "code": code, "level": level, "text": text},
            {"type": "disclaimer", "text": DEFAULT_DISCLAIMER},
        ],
    }
    with _exclusive():
        existing = _find(trade_date, "monitor")
        mid = _write_message(trade_date, "monitor", payload, STATUS_PUBLISHED,
                             "monitor", 0, existing=existing, reset_read=True)
        if not existing or not existing.get("published_at"):
            conn = db.get_conn()
            with db._write_lock:
                conn.execute("UPDATE push_message SET published_at=?, updated_at=?"
                             " WHERE id=?", (now, now, mid))
                conn.commit()
    return mid


def _public(row, payload=None, changed=False):
    data = {
        "id": row["id"],
        "trade_date": row["trade_date"],
        "kind": row["kind"],
        "status": row["status"],
        "schema_version": SCHEMA_VERSION,
        "content_hash": row["content_hash"],
        "late": bool(row["late"]),
        "version": row["version"],
        "source": row["source"],
        "error": row["error"],
        "notice_code": row["notice_code"],
        "degraded": json.loads(row["degraded"] or "[]"),
        "generated_at": row["generated_at"],
        "published_at": row["published_at"],
        "republished_at": row["republished_at"],
        "read_at": row["read_at"],
        "changed": changed,
        "text": row["payload_text"],
    }
    if payload is not None:
        data["payload"] = payload
    return data


def get_message(mid):
    row = _row(mid)
    if not row:
        raise MessageNotFound("推送 %s 不存在" % mid)
    return _public(row, payload=json.loads(row["payload_json"]))


def unread_count():
    row = db.query("SELECT COUNT(*) AS c FROM push_message "
                   "WHERE status='published' AND read_at IS NULL")
    return int(row[0]["c"]) if row else 0


def mark_read(mid):
    """单条已读：幂等；draft/failed 不可标记。"""
    row = _row(mid)
    if not row:
        raise MessageNotFound("推送 %s 不存在" % mid)
    if row["status"] != STATUS_PUBLISHED:
        raise MessageStateConflict("仅已发布消息可标记已读", "STATE_CONFLICT")
    if row["read_at"]:
        return {"unread": unread_count(), "read_at": row["read_at"]}
    read_at = _now()
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("UPDATE push_message SET read_at=?, updated_at=? "
                     "WHERE id=? AND read_at IS NULL", (read_at, read_at, mid))
        conn.commit()
    row = _row(mid)
    return {"unread": unread_count(), "read_at": (row or {}).get("read_at") or read_at}


def mark_all_read(before=None):
    """全部已读：只处理 published 且未读；before 可选（含当日）。"""
    if before:
        try:
            datetime.strptime(str(before), "%Y-%m-%d")
        except Exception:
            raise BadRequest("before 必须是 YYYY-MM-DD", "INVALID_PARAM")
    sql = ("UPDATE push_message SET read_at=?, updated_at=? "
           "WHERE status='published' AND read_at IS NULL")
    params = [_now(), _now()]
    if before:
        sql += " AND trade_date<=?"
        params.append(before)
    conn = db.get_conn()
    with db._write_lock:
        cur = conn.execute(sql, tuple(params))
        conn.commit()
        updated = cur.rowcount
    return {"unread": unread_count(), "updated": int(updated)}


def list_messages(kind=None, status=None, date_from=None, date_to=None,
                  unread_only=False, page=1, page_size=20):
    if kind and kind not in KINDS:
        raise BadRequest("kind 仅支持 premarket / postmarket / midday", "INVALID_KIND")
    if status and status not in (STATUS_DRAFT, STATUS_PUBLISHED, STATUS_FAILED):
        raise BadRequest("status 仅支持 draft / published / failed", "INVALID_STATUS")
    try:
        page = int(page or 1)
        page_size = int(page_size or 20)
    except Exception:
        raise BadRequest("page/page_size 必须为整数", "INVALID_PARAM")
    if page < 1 or page_size < 1 or page_size > 100:
        raise BadRequest("page ≥1 且 page_size 取值 1-100", "INVALID_PARAM")
    for key, val in (("date_from", date_from), ("date_to", date_to)):
        if val:
            try:
                datetime.strptime(str(val), "%Y-%m-%d")
            except Exception:
                raise BadRequest("%s 必须是 YYYY-MM-DD" % key, "INVALID_PARAM")
    where, params = ["1=1"], []
    if kind:
        where.append("kind=?")
        params.append(kind)
    if status:
        where.append("status=?")
        params.append(status)
    if unread_only:
        where.append("status='published' AND read_at IS NULL")
    if date_from:
        where.append("trade_date>=?")
        params.append(date_from)
    if date_to:
        where.append("trade_date<=?")
        params.append(date_to)
    cond = " AND ".join(where)
    total = db.query("SELECT COUNT(*) AS c FROM push_message WHERE " + cond,
                     tuple(params))[0]["c"]
    rows = db.query("SELECT * FROM push_message WHERE " + cond +
                    " ORDER BY trade_date DESC, id DESC LIMIT ? OFFSET ?",
                    tuple(params + [page_size, (page - 1) * page_size]))
    items = []
    for r in rows:
        row = dict(r)
        pub = _public(row)
        title, summary, direction_count = None, None, None
        try:
            payload = json.loads(row["payload_json"])
            head = next((s for s in payload.get("sections") or []
                         if s.get("type") == "headline"), None)
            if head:
                title = head.get("title") or None
                summary = head.get("text") or None
            dirs = next((s for s in payload.get("sections") or []
                         if s.get("type") == "directions"), None)
            direction_count = dirs.get("count") if dirs else None
        except Exception:
            pass
        pub.update({
            "title": title or KIND_LABEL.get(row["kind"], "推送"),
            "summary": summary,
            "headline": summary,          # 过渡别名，v1.3 删除
            "read_at": row["read_at"],
            "unread": not bool(row["read_at"]) and row["status"] == STATUS_PUBLISHED,
            "direction_count": direction_count,
        })
        items.append(pub)
    return {"items": items, "total": int(total), "page": page, "page_size": page_size,
            "unread": unread_count()}


def latest_message(kind=None):
    if kind and kind not in KINDS:
        raise InvalidConfig("kind 仅支持 premarket / postmarket / midday", "INVALID_KIND")
    sql = "SELECT * FROM push_message"
    params = []
    if kind:
        sql += " WHERE kind=?"
        params.append(kind)
    rows = db.query(sql + " ORDER BY trade_date DESC, id DESC LIMIT 1", tuple(params))
    if not rows:
        raise MessageNotFound("暂无推送记录")
    row = dict(rows[0])
    return _public(row, payload=json.loads(row["payload_json"]))


def scheduler_status():
    today = _today()
    cfg = get_config()
    slots = []
    for spec in slot_specs(cfg):
        st = get_slot_state(today, spec["slot"])
        state = st.get("state")
        if state == "running":      # 对前端暴露为 retry，契约状态集不含 running
            state = "retry"
        slots.append(dict(spec, state=state, state_at=st.get("at"),
                          error=st.get("error"), late=bool(st.get("late")),
                          retry_at=retry_at(today, spec["slot"])))
    return {
        "enabled": bool(cfg.get("enabled")),
        "today": today,
        "trading_day": is_trading_day(today),
        "slots": slots,
        "config": cfg,
        "next_run": _next_run(cfg),
    }


def _next_run(cfg):
    now = datetime.now()
    candidates = []
    day = now.date()
    for _ in range(10):
        if is_trading_day(day.strftime("%Y-%m-%d")):
            for spec in slot_specs(cfg):
                h, m = map(int, spec["at"].split(":"))
                dt = datetime.combine(day, datetime.min.time()).replace(hour=h, minute=m)
                if dt > now:
                    candidates.append((dt, spec["slot"]))
        if candidates:
            break
        day = day + timedelta(days=1)
    if not candidates:
        return None
    dt, slot = min(candidates)
    return {"at": dt.strftime("%Y-%m-%d %H:%M"), "slot": slot}
