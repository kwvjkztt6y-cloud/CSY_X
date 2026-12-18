"""战法库：把《超短之王》《金鼎必杀技》的规则做成可配置、可勾选的自动检测器。

- 规则与参数放在 config/tactics.json（结构化，便于调参与复盘），代码只做引擎实现。
- 「部分可实现」的战法使用估算阈值，界面会标注「阈值为估算，可回测校准」。
- 「纯定性」规则不自动判定，作为人工复核提示返回。
"""
import json
import math
from pathlib import Path

import numpy as np

from . import config

_PATH = config.BASE_DIR / "config" / "tactics.json"
_cache = {"mtime": None, "data": None}

OUTPUT_LABEL = {"buy": "买入信号", "sell": "卖出信号", "filter": "过滤条件", "aux": "辅助计算", "manual": "人工/纪律"}


def load_library(force=False):
    mtime = _PATH.stat().st_mtime if _PATH.exists() else 0
    if not force and _cache["data"] is not None and _cache["mtime"] == mtime:
        return _cache["data"]
    with open(_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    for t in data["tactics"]:
        t["output_label"] = OUTPUT_LABEL.get(t.get("output"), "")
        t["book_name"] = next((b["name"] for b in data["books"] if b["id"] == t["book"]), t["book"])
        t["auto"] = t.get("output") in ("buy", "sell") and t.get("engine") not in (None, "manual")
    _cache.update({"mtime": mtime, "data": data})
    return data


def tactics_map():
    return {t["id"]: t for t in load_library()["tactics"]}


def params_of(tactic, overrides=None):
    p = dict(tactic.get("params") or {})
    if overrides:
        for k, v in overrides.items():
            if k in p and v is not None:
                p[k] = v
    return p


# ---------------------------------------------------------------- 工具
def _arr(df, col):
    return df[col].values


def _boards_at(df, i):
    lim = df["is_limit"].values
    n = 0
    j = i
    while j >= 0 and lim[j]:
        n += 1
        j -= 1
    return n


def _swing_high(df, i, lookback):
    h = df["high"].values
    w0 = max(0, i - lookback + 1)
    return w0 + int(np.argmax(h[w0:i + 1])), float(np.max(h[w0:i + 1]))


def _vol_ratio(df, i):
    v = df["volume"].values
    if i < 6:
        return None
    base = float(np.mean(v[i - 5:i]))
    return float(v[i] / base) if base > 0 else None


def _signal(t, i, df, status, reasons, buy_ref=None, take_profit=None, stop_loss=None, extra=None):
    return {
        "strategy": (t or {}).get("id"), "strategy_name": (t or {}).get("name"),
        "source": (t or {}).get("book_name"), "book": (t or {}).get("book_name"),
        "code": None, "name": None,
        "status": status, "trigger_date": str(df["date"].values[i]),
        "buy_ref": None if buy_ref is None else round(float(buy_ref), 2),
        "take_profit": None if take_profit is None else round(float(take_profit), 2),
        "stop_loss": None if stop_loss is None else round(float(stop_loss), 2),
        "score": None, "reasons": reasons, "extra": extra or {},
    }


# ---------------------------------------------------------------- 各战法引擎
def chk_one_stroke(df, i, p, ctx):
    if i < 3:
        return None
    boards = _boards_at(df, i)
    if boards < int(p.get("min_boards", 3)):
        return None
    rank = ctx.get("board_rank", {}).get(ctx.get("code", ""), 999)
    if rank > int(p.get("height_rank_top", 3)):
        return None
    c = df["close"].values[i]
    return _signal(None, i, df, "连板%d板 高度第%d" % (boards, rank),
                   ["连续涨停 %d 板" % boards, "连板高度排名第 %d（只做高度最高者）" % rank],
                   c, c * (1 + p.get("take_profit_pct", 5) / 100),
                   c * (1 + p.get("stop_loss_pct", -4.3) / 100),
                   {"boards": boards, "rank": rank})


def chk_two_stars(df, i, p, ctx):
    stars = int(p.get("stars", 2))
    j = i - stars - 1
    if j < 1:
        return None
    o, c, h, l, pct = (df[k].values for k in ("open", "close", "high", "low", "pct"))
    if pct[j] < float(p.get("long_yang_pct", 7)):
        return None
    body_hi, body_lo = max(o[j], c[j]), min(o[j], c[j])
    for k in range(j + 1, i):
        body = abs(c[k] - o[k]) / max(c[k - 1], 1e-9) * 100
        if body > float(p.get("star_max_body_pct", 3)):
            return None
        if not (body_lo * 0.98 <= min(o[k], c[k]) <= body_hi * 1.02 and
                body_lo * 0.98 <= max(o[k], c[k]) <= body_hi * 1.02):
            return None
    stop = (body_hi + body_lo) / 2 if p.get("stop_half_body", True) else body_lo
    return _signal(None, i, df, "第2颗星次日买入",
                   ["长阳（%.1f%%）后连续 %d 根小实体星线" % (pct[j], stars),
                    "星线实体位于长阳实体内，下影线短"],
                   c[i], c[i] * 1.05, stop,
                   {"long_yang_pct": round(float(pct[j]), 2), "stop_basis": "长阳实体中线"})


def chk_beauty_shoulder(df, i, p, ctx):
    o, c, h, l = (df[k].values for k in ("open", "close", "high", "low"))
    if i < 6:
        return None
    dmax = int(p.get("adjust_days_max", 4))
    dmin = int(p.get("adjust_days_min", 1))
    vol = df["volume"].values
    amount = df["amount"].values
    found = None
    for d in range(dmin, dmax + 1):
        b = i - d  # 最后一个涨停日
        if b < 5:
            continue
        if _boards_at(df, b) < int(p.get("limit_ups", 3)):
            continue
        lows = l[b + 1:i]
        if len(lows) < 1:
            continue
        rising = all(lows[k] >= lows[k - 1] * 0.98 for k in range(1, len(lows)))
        if not rising:
            continue
        found = b
        break
    if found is None:
        return None
    # 前两日成交均价
    prev2_avg = float(np.sum(amount[i - 2:i]) / max(np.sum(vol[i - 2:i]) * 100, 1e-9))
    high_open = o[i] > c[i - 1]
    vol_ok = (_vol_ratio(df, i) or 0) >= float(p.get("vol_ratio", 1.2))
    if not (high_open or vol_ok) or c[i] <= prev2_avg:
        return None
    stop = float(np.min(l[found + 1:i + 1])) if i > found else float(l[i])
    return _signal(None, i, df, "美人肩成立",
                   ["前置 %d 连板后调整 %d 个交易日，低点抬高" % (int(p.get("limit_ups", 3)), i - found - 1),
                    "收盘站上前两日成交均价 %.2f（%s）" % (prev2_avg, "高开" if high_open else "放量")],
                   c[i], c[i] * 1.05, stop,
                   {"prev2_avg": round(prev2_avg, 2)})


def chk_wave567(df, i, p, ctx):
    if i < 30:
        return None
    hp, peak = _swing_high(df, i, int(p.get("peak_lookback", 30)))
    days = i - hp
    if not (int(p.get("days_min", 5)) <= days <= int(p.get("days_max", 7))):
        return None
    if _boards_at(df, hp) < 2:
        return None
    vol = df["volume"].values
    shrink = float(np.mean(vol[i - 2:i + 1])) / max(vol[hp], 1e-9)
    if shrink > float(p.get("shrink_ratio", 0.6)):
        return None
    if vol[i] < vol[i - 1]:
        return None
    stop = float(np.min(df["low"].values[hp + 1:i + 1]))
    return _signal(None, i, df, "回调第%d日" % days,
                   ["妖股（高点前 %d 连板）回调第 %d 日" % (_boards_at(df, hp), days),
                    "量能缩至高点日 %.0f%%，当日量能回升（换手拐点用成交量近似）" % (shrink * 100)],
                   df["close"].values[i], df["close"].values[i] * 1.05, stop,
                   {"days": days, "shrink_pct": round(shrink * 100, 1)})


def chk_flag(df, i, p, ctx):
    if i < 20:
        return None
    c = df["close"].values
    h = df["high"].values
    l = df["low"].values
    vol = df["volume"].values
    ma20 = df["ma20"].values
    best = None
    for n in range(int(p.get("platform_max", 15)), int(p.get("platform_min", 8)) - 1, -1):
        j = i - n
        if j < 20:
            continue
        box_hi = float(np.max(h[j:i]))
        box_lo = float(np.min(l[j:i]))
        amp = (box_hi - box_lo) / max(box_lo, 1e-9) * 100
        if amp > 16:
            continue
        if c[j] < ma20[j]:
            continue
        shrink = float(np.mean(vol[j:i])) / max(float(np.mean(vol[max(0, j - 20):j])), 1e-9)
        if shrink > float(p.get("shrink_ratio", 0.7)):
            continue
        if c[i] > box_hi and (_vol_ratio(df, i) or 0) >= float(p.get("breakout_vol", 1.5)):
            best = (n, box_hi, box_lo, amp, shrink)
            break
    if best is None:
        return None
    n, box_hi, box_lo, amp, shrink = best
    return _signal(None, i, df, "旗面突破",
                   ["上涨趋势中横盘 %d 日，振幅 %.1f%%，量能缩至 %.0f%%" % (n, amp, shrink * 100),
                    "收盘 %.2f 突破旗面上沿 %.2f，量比 %.2f" % (c[i], box_hi, _vol_ratio(df, i) or 0)],
                   c[i], c[i] * 1.10, box_lo,
                   {"platform_days": n, "box": [round(box_lo, 2), round(box_hi, 2)]})


def chk_yizi_open(df, i, p, ctx):
    if i < 3:
        return None
    o, h, l, c = (df[k].values for k in ("open", "high", "low", "close"))
    pct = df["pct"].values
    yizi = 0
    j = i - 1
    while j >= 0:
        prev = c[j - 1] if j > 0 else c[j]
        tight = abs(h[j] - l[j]) / max(prev, 1e-9) < 0.005
        if tight and df["is_limit"].values[j]:
            yizi += 1
            j -= 1
        else:
            break
    if yizi < int(p.get("min_yizi", 2)):
        return None
    if df["is_limit"].values[i]:
        return None  # 仍封板，未开板
    open_gap = (o[i] / c[i - 1] - 1) * 100
    return _signal(None, i, df, "一字开板首日",
                   ["连续 %d 个一字板后首次打开" % yizi,
                    "开板日高开 %.1f%%，量比 %.2f（分时均价条件需盘中确认）"
                    % (open_gap, _vol_ratio(df, i) or 0)],
                   c[i], c[i] * 1.05, min(o[i], l[i]),
                   {"yizi_count": yizi, "open_gap_pct": round(open_gap, 2)})


def chk_earth_sky(df, i, p, ctx):
    ampl = df["ampl"].values[i]
    if ampl < float(p.get("min_amplitude", 19)) or not df["is_limit"].values[i]:
        return None
    c = df["close"].values[i]
    return _signal(None, i, df, "地天板",
                   ["当日振幅 %.1f%%，收盘涨停（跌停附近拉板，分时需盘中确认）" % ampl],
                   c, c * 1.05, c * (1 + p.get("stop_loss_pct", -4.3) / 100),
                   {"amplitude": round(float(ampl), 2)})


def chk_seven_yang(df, i, p, ctx):
    need = int(p.get("min_yang", 7))
    if i < max(need, 120):
        return None
    o, c, pct = df["open"].values, df["close"].values, df["pct"].values
    for k in range(i - need + 1, i + 1):
        if c[k] <= o[k] or pct[k] > float(p.get("max_daily_pct", 5)):
            return None
    if c[i] <= df["ma60"].values[i] or c[i] <= df["ma120"].values[i]:
        return None
    ma5 = df["ma5"].values[i]
    return _signal(None, i, df, "七连阳成立",
                   ["连续 %d 根小阳线，收盘站上 60/120 日线" % need],
                   c[i], c[i] * 1.06, ma5,
                   {"yang_count": need})


def chk_high_propeller(df, i, p, ctx):
    o, h, l, c = (df[k].values for k in ("open", "high", "low", "close"))
    rng = h[i] - l[i]
    if rng <= 0:
        return None
    body = abs(c[i] - o[i])
    shadow = rng - body
    recent_limits = int(np.sum(df["is_limit"].values[max(0, i - 10):i]))
    if recent_limits < int(p.get("recent_limit_ups", 2)):
        return None
    if body / rng > 0.35 or shadow < float(p.get("shadow_ratio", 2)) * max(body, 1e-9):
        return None
    return _signal(None, i, df, "高位螺旋桨（卖出提示）",
                   ["近 10 日 %d 个涨停后出现小实体长影线（影线/实体 %.1f）" % (recent_limits, shadow / max(body, 1e-9)),
                    "跌破螺旋桨最低价 %.2f 即离场" % l[i]],
                   c[i], None, l[i], {"body_ratio": round(body / rng, 2)})


def chk_death_turnover(df, i, p, ctx):
    if i != len(df) - 1:
        return None
    turnover = ctx.get("turnover")
    if turnover is None or turnover < float(p.get("min_turnover", 70)):
        return None
    c = df["close"].values[i]
    return _signal(None, i, df, "死亡换手",
                   ["换手率 %.2f%% ≥ %.0f%%（工具用交易所换手率近似真实换手，需剔除 5%% 以上股东）"
                    % (turnover, p.get("min_turnover", 70))],
                   c, c * 1.03, c * 0.957, {"turnover": turnover})


def chk_review_rank(df, i, p, ctx):
    if i != len(df) - 1:
        return None
    boards = _boards_at(df, i)
    if boards < 1:
        return None
    rank = ctx.get("board_rank", {}).get(ctx.get("code", ""), 999)
    if rank > int(p.get("top_n", 4)):
        return None
    c = df["close"].values[i]
    return _signal(None, i, df, "连板高度榜第%d" % rank,
                   ["连板 %d 板，按连板高度排序保留前 %d" % (boards, p.get("top_n", 4))],
                   c, c * 1.05, c * 0.96, {"boards": boards, "rank": rank})


def chk_auction_gap(df, i, p, ctx):
    o, c = df["open"].values, df["close"].values
    if i < 2:
        return None
    gap = (o[i] / c[i - 1] - 1) * 100
    target = float(p.get("gap_pct", 7))
    tol = float(p.get("gap_tol", 1.5))
    if abs(gap - target) > tol:
        return None
    if _boards_at(df, i - 1) < int(p.get("min_boards", 1)):
        return None
    return _signal(None, i, df, "竞价高开 %.1f%%" % gap,
                   ["高开 %.1f%%（目标 %.1f%%±%.1f%%），前一日 %d 连板；竞价量能与预期差需人工确认"
                    % (gap, target, tol, _boards_at(df, i - 1))],
                   c[i], c[i] * 1.05, c[i] * 0.96, {"gap_pct": round(gap, 2)})


def chk_ceiling_break(df, i, p, ctx):
    look = int(p.get("platform_days", 250))
    if i < 60:
        return None
    w0 = max(0, i - look)
    h, l, c = df["high"].values, df["low"].values, df["close"].values
    box_hi = float(np.max(h[w0:i]))
    box_lo = float(np.min(l[w0:i]))
    amp = (box_hi - box_lo) / max(box_lo, 1e-9) * 100
    if amp > float(p.get("platform_amp", 40)):
        return None
    if c[i] <= box_hi or (_vol_ratio(df, i) or 0) < float(p.get("breakout_vol", 1.8)):
        return None
    return _signal(None, i, df, "平台放量突破",
                   ["近 %d 日区间振幅 %.0f%%（%.2f~%.2f）" % (i - w0, amp, box_lo, box_hi),
                    "收盘 %.2f 放量突破上沿，量比 %.2f" % (c[i], _vol_ratio(df, i) or 0)],
                   c[i], c[i] * (1 + p.get("target_pct", 30) / 100), box_hi,
                   {"box": [round(box_lo, 2), round(box_hi, 2)], "amplitude": round(amp, 1)})


def chk_hidden_army(df, i, p, ctx):
    if i < 8:
        return None
    o, h, l, c = (df[k].values for k in ("open", "high", "low", "close"))
    win = int(p.get("window", 10))
    for j in range(max(1, i - win), i):
        huge = (o[j] > c[j - 1] * 1.005 and c[j] < o[j]
                and _vol_ratio(df, j) and _vol_ratio(df, j) >= 1.5)
        if not huge:
            continue
        if df["is_limit"].values[i] and c[i] > h[j]:
            return _signal(None, i, df, "暗度陈仓反包",
                           ["%s 高开低走巨量阴线（最高 %.2f）" % (df["date"].values[j], h[j]),
                            "今日放量涨停越过阴线最高价 %.2f" % h[j]],
                           c[i], c[i] * 1.10, c[j],
                           {"yin_date": str(df["date"].values[j])})
    return None


def chk_triple_shot(df, i, p, ctx):
    lim = df["is_limit"].values
    if not lim[i]:
        return None
    ids = [j for j in range(max(0, i - int(p.get("max_span", 45))), i + 1) if lim[j]]
    if len(ids) < 3:
        return None
    a, b, cc = ids[-3], ids[-2], ids[-1]
    tol = int(p.get("spacing_tol", 4))
    if abs((b - a) - (cc - b)) > tol:
        return None
    close = df["close"].values
    prices = [close[a], close[b], close[cc]]
    if (max(prices) - min(prices)) / max(min(prices), 1e-9) > float(p.get("price_tol", 0.05)):
        return None
    return _signal(None, i, df, "三连发第三次涨停",
                   ["%s / %s / %s 三次同位置放量涨停，间隔约 %d 日"
                    % (df["date"].values[a], df["date"].values[b], df["date"].values[cc], b - a),
                    "回踩低吸，跌破第三次涨停起点 %.2f 止损" % df["open"].values[cc]],
                   close[i], close[i] * 1.10, df["open"].values[cc],
                   {"dates": [str(df["date"].values[a]), str(df["date"].values[b]), str(df["date"].values[cc])]})


def chk_island(df, i, p, ctx):
    h, l, c = df["high"].values, df["low"].values, df["close"].values
    if i < 6:
        return None
    gap_tol = float(p.get("gap_same_tol", 0.06))
    for u in [i]:
        if l[u] <= h[u - 1]:
            continue
        for d in range(max(1, u - int(p.get("max_island_days", 15))), u - 1):
            if h[d] >= l[d - 1]:
                continue
            down_zone = (h[d], l[d - 1])
            up_zone = (h[u - 1], l[u])
            mid1 = (down_zone[0] + down_zone[1]) / 2
            mid2 = (up_zone[0] + up_zone[1]) / 2
            if abs(mid1 - mid2) / max(mid2, 1e-9) <= gap_tol:
                return _signal(None, i, df, "岛型反转向上跳空",
                               ["%s 向下跳空、%s 向上跳空，两缺口同区域（%.2f~%.2f）"
                                % (df["date"].values[d], df["date"].values[u], up_zone[0], up_zone[1]),
                                "缺口回补即失效"],
                               c[i], c[i] * 1.15, h[u - 1],
                               {"island_days": u - d})
    return None


def chk_fake_yin(df, i, p, ctx):
    o, h, l, c = (df[k].values for k in ("open", "high", "low", "close"))
    if i < 2:
        return None
    if not (h[i] > h[i - 1] and l[i] > l[i - 1] and c[i] < o[i] and l[i] > c[i - 1]):
        return None
    gap = (o[i] / c[i - 1] - 1) * 100
    if gap < float(p.get("min_gap_pct", 1.0)):
        return None
    low60 = float(np.min(l[max(0, i - 60):i + 1]))
    gain = (c[i] / low60 - 1) * 100
    if gain > 80:
        return None
    return _signal(None, i, df, "假阴真阳",
                   ["高开 %.1f%% 低走收阴，但最高/最低均高于前日（收阴实涨）" % gap,
                    "距 60 日低点 %+.0f%%（替代「位置不高」阈值）" % gain],
                   c[i], c[i] * 1.10, c[i - 1],
                   {"gap_pct": round(gap, 2), "gain_from_low": round(gain, 1)})


def chk_dragon_return(df, i, p, ctx):
    if i < 70:
        return None
    hp, peak = _swing_high(df, i, 120)
    days = i - hp
    if not (int(p.get("adjust_days_min", 3)) <= days <= int(p.get("adjust_days_max", 10))):
        return None
    l = df["low"].values
    c = df["close"].values
    low_before = float(np.min(l[max(0, hp - 120):hp + 1]))
    gain = (peak / max(low_before, 1e-9) - 1) * 100
    if gain < float(p.get("prior_gain_pct", 100)):
        return None
    vol = df["volume"].values
    shrink = float(np.mean(vol[hp + 1:i + 1])) / max(float(np.mean(vol[max(0, hp - 20):hp + 1])), 1e-9)
    if shrink > float(p.get("shrink_ratio", 0.6)):
        return None
    near_ma = min(abs(c[i] - df["ma20"].values[i]), abs(c[i] - df["ma60"].values[i])) / c[i] * 100
    if near_ma > 3:
        return None
    box_hi = float(np.max(df["high"].values[hp + 1:i])) if i > hp + 1 else float(df["high"].values[i])
    if not (c[i] > box_hi and (_vol_ratio(df, i) or 0) >= 1.5):
        return None
    return _signal(None, i, df, "龙回头突破",
                   ["前期涨幅 %.0f%%，高点后调整 %d 日" % (gain, days),
                    "回调缩量至 %.0f%%，在均线附近止跌后放量突破整理上沿 %.2f" % (shrink * 100, box_hi)],
                   c[i], c[i] * 1.15, float(np.min(l[hp + 1:i + 1])),
                   {"prior_gain": round(gain, 1), "adjust_days": days})


def chk_limit_smash(df, i, p, ctx):
    if i < 2:
        return None
    o, h, l, c = (df[k].values for k in ("open", "high", "low", "close"))
    j = i - 1
    lim_pct = 19.8 if str(ctx.get("code", "")).startswith(("30", "68")) else 9.8
    if h[j] < c[j - 1] * (1 + (lim_pct - 0.3) / 100):
        return None
    if df["pct"].values[j] > float(p.get("max_close_pct", 5)):
        return None
    if (_vol_ratio(df, j) or 0) < 1.5:
        return None
    gap = (o[i] / c[j] - 1) * 100
    if gap > float(p.get("low_open_pct", -3)):
        return None
    if c[i] <= o[i]:
        return None
    return _signal(None, i, df, "涨停被砸次日低开企稳",
                   ["%s 涨停被砸开，收盘仅 %+.1f%%" % (df["date"].values[j], df["pct"].values[j]),
                    "次日低开 %.1f%% 后收阳（企稳需盘中确认）" % gap],
                   c[i], c[i] * 1.10, l[j],
                   {"gap_pct": round(gap, 2)})


def chk_double_sword(df, i, p, ctx):
    lim = df["is_limit"].values
    if not (lim[i] and i >= 3 and lim[i - 1]):
        return None
    ids = [j for j in range(max(0, i - int(p.get("max_window", 60))), i + 1) if lim[j]]
    if len(ids) < 4:
        return None
    pairs = []
    for k in range(len(ids) - 1):
        if ids[k + 1] == ids[k] + 1:
            pairs.append(ids[k])
    if len(pairs) < 2:
        return None
    p1, p2 = pairs[0], pairs[-1]
    c = df["close"].values
    if c[p2] <= c[p1] * (1 - float(p.get("price_tol", 0.03))):
        return None
    return _signal(None, i, df, "双剑合璧",
                   ["%s 起连续两涨停，%s 起再连续两涨停，重心上移"
                    % (df["date"].values[p1], df["date"].values[p2]),
                    "跌回第一个双剑平台 %.2f 下方止损" % df["low"].values[p1]],
                   c[i], c[i] * 1.15, df["low"].values[p1],
                   {"first_pair": str(df["date"].values[p1])})


def chk_top_bottom(df, i, p, ctx):
    if i < 25:
        return None
    c, l = df["close"].values, df["low"].values
    ma20 = df["ma20"].values
    if c[i] < ma20[i] and c[i] < float(np.min(l[i - 5:i])):
        return _signal(None, i, df, "顶部双破位（卖出提示）",
                       ["收盘跌破 20 日线，且跌破近 5 日低点（双破位）"],
                       c[i], None, float(np.max(df["high"].values[i - 5:i + 1])),
                       {"break": "MA20+前低"})
    return None


def chk_bottom_top(df, i, p, ctx):
    if i < 21:
        return None
    h, l, v = df["high"].values, df["low"].values, df["volume"].values
    rng = (float(np.max(h[i - 20:i])) - float(np.min(l[i - 20:i]))) / max(float(np.min(l[i - 20:i])), 1e-9) * 100
    if rng <= float(p.get("range_pct", 20)):
        return None
    vol_mult = float(np.mean(v[i - 2:i + 1])) / max(float(np.mean(v[i - 20:i - 2])), 1e-9)
    if vol_mult < float(p.get("vol_mult", 1.5)):
        return None
    return _signal(None, i, df, "底后有顶（卖出提示）",
                   ["近 20 日震荡幅度 %.0f%% 且放量 %.1f 倍，底部转顶部" % (rng, vol_mult)],
                   df["close"].values[i], None, float(np.min(l[i - 5:i])),
                   {"range_pct": round(rng, 1)})


ENGINES = {
    "one_stroke": chk_one_stroke, "two_stars": chk_two_stars,
    "beauty_shoulder": chk_beauty_shoulder, "wave567": chk_wave567, "flag": chk_flag,
    "yizi_open": chk_yizi_open, "earth_sky": chk_earth_sky, "seven_yang": chk_seven_yang,
    "high_propeller": chk_high_propeller, "death_turnover": chk_death_turnover,
    "review_rank": chk_review_rank, "auction_gap": chk_auction_gap,
    "ceiling_break": chk_ceiling_break, "hidden_army": chk_hidden_army,
    "triple_shot": chk_triple_shot, "island_reversal": chk_island,
    "fake_yin": chk_fake_yin, "dragon_return": chk_dragon_return,
    "limit_smash": chk_limit_smash, "double_sword": chk_double_sword,
    "top_bottom": chk_top_bottom, "bottom_top": chk_bottom_top,
}


# ---------------------------------------------------------------- 过滤类战法
def passes_time_window(df, params):
    fib = [int(x) for x in params.get("fib", [5, 8, 13, 21, 34, 55, 89])]
    tol = int(params.get("tol", 1))
    i = len(df) - 1
    hp, _ = _swing_high(df, i, 120)
    lp = int(np.argmin(df["low"].values[max(0, i - 120):i + 1])) + max(0, i - 120)
    days_high = i - hp
    days_low = i - lp
    return any(abs(days_high - f) <= tol for f in fib) or any(abs(days_low - f) <= tol for f in fib)


def passes_ma_structure(df, params):
    i = len(df) - 1
    if i < 30:
        return False
    converge = float(params.get("converge_pct", 2.0))
    ma5, ma10, ma20, ma30 = (df["ma%d" % n].values[i] for n in (5, 10, 20, 30))
    short = (ma5 + ma10) / 2
    mid = (ma20 + ma30) / 2
    return abs(short - mid) / max(mid, 1e-9) * 100 <= converge and ma5 >= ma10


FILTERS = {"jd_time_window": passes_time_window, "jd_ma_structure": passes_ma_structure}


def market_gate(market, params):
    """情绪市况：跌停家数警戒。返回 (pass, message)。"""
    ld = market.get("limit_down", 0)
    lu = market.get("limit_up", 0)
    alert = params.get("limit_down_alert", 6)
    if ld >= alert:
        return False, "跌停 %d 家 ≥ 警戒线 %d，情绪偏弱，建议降低仓位" % (ld, alert)
    return True, "跌停 %d 家，涨停 %d 家" % (ld, lu)


# ---------------------------------------------------------------- 上下文
def build_market_ctx(frames, turnover_map=None):
    """连板数、连板高度排名、涨跌停家数。frames: {code: (name, df)}"""
    boards = {}
    limit_down = 0
    for code, (name, df) in frames.items():
        n = 0
        j = len(df) - 1
        while j >= 0 and bool(df["is_limit"].values[j]):
            n += 1
            j -= 1
        boards[code] = n
        if len(df) and bool(df["is_down_limit"].values[-1]):
            limit_down += 1
    ordered = sorted(boards.items(), key=lambda x: -x[1])
    rank = {}
    prev_b, prev_rank = None, 0
    for idx, (code, b) in enumerate(ordered, 1):
        if b != prev_b:
            prev_rank, prev_b = idx, b
        rank[code] = prev_rank
    return {"boards": boards, "board_rank": rank,
            "market": {"limit_up": sum(1 for v in boards.values() if v > 0),
                       "limit_down": limit_down},
            "turnover_map": turnover_map or {}}


# ---------------------------------------------------------------- 运行
def run_tactic(tactic, df, code, name, params=None, ctx=None, since=None):
    engine = ENGINES.get(tactic.get("engine"))
    if engine is None or len(df) < 25:
        return []
    p = params_of(tactic, params)
    ctx = dict(ctx or {})
    ctx["code"] = code
    out = []
    start = max(1, since if since is not None else 1)
    for i in range(start, len(df)):
        try:
            sig = engine(df, i, p, ctx)
        except Exception:
            sig = None
        if sig:
            sig["code"] = code
            sig["name"] = name
            sig["strategy"] = tactic["id"]
            sig["strategy_name"] = tactic["name"]
            sig["source"] = tactic["book_name"]
            sig["book"] = tactic["book_name"]
            sig["extra"] = sig.get("extra") or {}
            sig["extra"]["book"] = tactic["book_name"]
            sig["extra"]["tactic_id"] = tactic["id"]
            out.append(sig)
    return out


def manual_hints():
    return load_library()["manual_hints"]
