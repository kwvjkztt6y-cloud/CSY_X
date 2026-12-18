"""三套内置交易策略：规则检测 + 形态评分。

策略来源：用户自定义的实战规则（见 STRATEGIES 中的规则说明），
所有阈值均可在页面调整，检测结果只做形态匹配，不构成投资建议。

统一约定：
- 触发日 = 形态成立当日（策略一为「放量观察日」）；
- 买入参考价 = 触发日收盘价（回测按次日开盘价成交）；
- 止盈线 = 3 日均线（收盘跌破卖出）；
- 止损价按各策略规则给出。
"""
import numpy as np
import pandas as pd

from . import indicators


DEFAULT_PARAMS = {
    "s1": {
        "consolidation_days": 15,     # 盘整区间回看天数（10-20）
        "consolidation_amp": 15.0,    # 盘整区间振幅上限 %
        "vol_ratio": 2.0,             # 放量日量比下限（前5日均量）
        "max_amplitude": 7.0,         # 放量日振幅上限 %
        "limit_lookback": 40,         # 涨停段搜索回看天数
        "limit_count_min": 2,         # 连续涨停根数下限
        "confirm_open_high": 5.0,     # 次日高开上限 %（低开不限）
    },
    "s2": {
        "high_lookback": 120,         # 阶段高点回看天数
        "drawdown_min": 30.0,         # 回落幅度下限 %
        "drawdown_max": 50.0,         # 回落幅度上限 %
        "support_tol": 2.0,           # 距支撑位容忍度 %
        "daily_days": [3, 5, 7, 9],   # 日线级别允许的高点后天数
        "weekly_days": 20,            # 周线级别约 20 个交易日
        "vol_shrink": 0.6,            # 末期均量 / 回落初期均量 上限
        "narrow_days": 3,             # 跌幅收窄观察天数
    },
    "s3": {
        "min_gap": 1,                 # 两根涨停之间最少间隔交易日
        "max_gap": 5,                 # 最多间隔交易日
        "inside_bonus": 8.0,          # 中间小K实体在前根涨停实体内：最优形态加分
        "ma_trend_bonus": True,       # 60/120 日线上方加分开关
    },
}


STRATEGIES = [
    {
        "id": "s1", "name": "龙头中位介入", "short": "S1",
        "desc": "连续涨停后的首个放量突破日介入，次日开盘确认。",
        "rules": [
            "盘整：涨停段前 10–20 个交易日区间振幅 ≤ 15%，高低点清晰",
            "突破：收盘价放量突破盘整区间上沿，突破前存在 ≥2 个连续涨停",
            "放量日：涨停后首个成交量 ≥ 前 5 日均量 2 倍的交易日；放量日振幅 > 7% 剔除",
            "次日确认：次日低开或高开 ≤ 5%；分时站上昨日均价线 ≥1 分钟（分时未接入，标记未实现并降级）",
        ],
        "exit": "止盈：收盘跌破 3 日均线，或当日振幅 > 10%；止损：买入次日价格低于放量日收盘价",
        "params": DEFAULT_PARAMS["s1"],
    },
    {
        "id": "s2", "name": "龙头回踏博弈", "short": "S2",
        "desc": "强势股回落 30%–50% 后在前高/均线/缺口处获得支撑并止跌。",
        "rules": [
            "回落幅度：(阶段高点 − 现价) / 阶段高点 ∈ [30%, 50%]",
            "支撑位：距 21 日线、60 日线、前高、前低、未回补缺口 ≤ 2%",
            "时间周期：日线距高点 3/5/7/9 日，或周线约 20 个交易日；21 日线统一不可破",
            "止跌确认：近 3 日跌幅收窄、量能缩至回落初期 60% 以下、出现长下影/十字星/阳包阴",
        ],
        "exit": "止盈：收盘跌破 3 日均线，或当日振幅 > 10%；止损：收盘破 21 日线",
        "params": DEFAULT_PARAMS["s2"],
    },
    {
        "id": "s3", "name": "双响炮", "short": "S3",
        "desc": "两根涨停之间夹 1–5 根缩量小 K 线，第二根涨停当日确认。",
        "rules": [
            "两根涨停 K 线之间夹 1–5 个交易日",
            "中间小 K 线实体位于第一根涨停 K 线实体内为「最优形态」，仅加分不作硬门槛",
            "股价在 60/120 日线上方为最优形态（由 ma_trend_bonus 开关控制加分）",
            "评分：中间 K 线越多、实体越小、量能越萎缩，形态分越高（0–100）",
        ],
        "exit": "止盈：收盘跌破 3 日均线，或当日振幅 > 10%；止损：跌破第一根涨停日最低价，或下跌日量能大于第一根涨停日量能",
        "params": DEFAULT_PARAMS["s3"],
    },
]

STRATEGY_MAP = {s["id"]: s for s in STRATEGIES}


def _p(strategy, params=None):
    p = dict(DEFAULT_PARAMS[strategy])
    if params:
        for k, v in params.items():
            if v is not None and k in p:
                p[k] = v
    return p


def _rule(name, passed, detail=""):
    return {"name": name, "pass": bool(passed), "detail": detail}


def _reason_lines(rules):
    """成立/不成立标记：✔ 成立依据，✘ 未满足项，避免把不成立理由当成逻辑依据。"""
    out = []
    for x in rules:
        text = x["name"] + ("：" + x["detail"] if x["detail"] else "")
        out.append(("✔ " if x["pass"] else "✘ ") + text)
    return out


def _candle_patterns(o, h, l, c, i):
    """长下影 / 十字星 / 阳包阴。"""
    rng = max(h[i] - l[i], 1e-9)
    body = abs(c[i] - o[i])
    lower_shadow = (min(o[i], c[i]) - l[i]) / rng
    doji = body / rng <= 0.15
    engulf = (i >= 1 and c[i] > o[i] and c[i - 1] < o[i - 1]
              and c[i] >= o[i - 1] and o[i] <= c[i - 1])
    flags = []
    if lower_shadow >= 0.4:
        flags.append("长下影")
    if doji:
        flags.append("十字星")
    if engulf:
        flags.append("阳包阴")
    return flags, {"lower_shadow": round(lower_shadow, 2), "body_ratio": round(body / rng, 2)}


# ---------------------------------------------------------------- 策略一
def check_s1(df, i, params=None, code="", name=""):
    p = _p("s1", params)
    n = len(df)
    if i < 25 or i >= n:
        return {"ok": False, "rules": [], "info": {}}
    o, h, l, c = (df[k].values for k in ("open", "high", "low", "close"))
    vol = df["volume"].values
    ampl = df["ampl"].values
    vr = df["vol_ratio"].values
    lim = df["is_limit"].values
    ma3 = df["ma3"].values

    rules = []
    # 1 放量
    vol_ok = vr[i] is not None and not np.isnan(vr[i]) and vr[i] >= p["vol_ratio"]
    rules.append(_rule("放量日：成交量 ≥ 前 5 日均量 %.1f 倍" % p["vol_ratio"], vol_ok,
                       "当日量比 %.2f" % (vr[i] if not np.isnan(vr[i]) else 0)))
    # 2 振幅：口径为「放量日振幅 > 7% 即剔除」，不再叠加近 10 日次数假设
    amp_ok = ampl[i] <= p["max_amplitude"]
    rules.append(_rule("振幅过滤：放量日振幅 ≤ %.0f%%" % p["max_amplitude"],
                       amp_ok, "当日振幅 %.2f%%，>%.0f%% 剔除"
                       % (ampl[i], p["max_amplitude"])))
    # 3 涨停段
    start = max(0, i - p["limit_lookback"])
    run_end, run_len = None, 0
    j = i - 1
    while j >= start:
        if lim[j]:
            if run_end is None:
                run_end = j
            run_len += 1
            j -= 1
        else:
            break
    run_start = (run_end - run_len + 1) if run_end is not None else None
    limit_ok = run_len >= p["limit_count_min"]
    rules.append(_rule("突破前 ≥%d 个连续涨停" % p["limit_count_min"], limit_ok,
                       ("涨停段 %s~%s 共 %d 根" % (df["date"][run_start], df["date"][run_end], run_len))
                       if limit_ok else "放量日前无连续涨停段"))
    # 4 盘整振幅
    cw = int(p["consolidation_days"])
    box_hi, box_lo = None, None
    box_ok = False
    if run_start is not None and run_start - cw >= 0:
        box_hi = float(np.max(h[run_start - cw:run_start]))
        box_lo = float(np.min(l[run_start - cw:run_start]))
        box_ok = (box_hi - box_lo) / max(box_lo, 1e-9) * 100 <= p["consolidation_amp"]
    rules.append(_rule("盘整：涨停段前 %d 日振幅 ≤ %.0f%%" % (cw, p["consolidation_amp"]), box_ok,
                       ("区间 %.2f~%.2f，振幅 %.1f%%" % (box_lo, box_hi, (box_hi - box_lo) / max(box_lo, 1e-9) * 100))
                       if box_ok or box_hi else "区间不足"))
    # 5 突破
    break_ok = box_hi is not None and c[i] > box_hi
    rules.append(_rule("放量突破盘整上沿", break_ok,
                       ("收盘 %.2f / 上沿 %.2f" % (c[i], box_hi)) if box_hi else "无盘整区间"))
    # 6 首次放量
    first_ok = False
    if limit_ok:
        seg = vr[run_end + 1:i]
        first_ok = not np.any(np.nan_to_num(seg) >= p["vol_ratio"])
    rules.append(_rule("涨停后首个放量日", first_ok, ""))
    # 7 次日确认：低开不限，高开 ≤5%；分时均价线无数据，显式标记未实现并降级
    confirm = "待盘中确认（次日数据未生成）"
    next_open_pct = None
    open_ok = False
    if i + 1 < n:
        next_open_pct = (o[i + 1] / c[i] - 1) * 100
        open_ok = next_open_pct <= p["confirm_open_high"]
        if not open_ok:
            confirm = "次日开盘不符"
        else:
            confirm = "待盘中确认（分时未实现）"
    rules.append(_rule("次日低开或高开 ≤ +%.0f%%" % p["confirm_open_high"], open_ok,
                       ("次日开盘 %+.2f%%" % next_open_pct) if next_open_pct is not None
                       else "次日数据未生成"))
    rules.append(_rule("分时站上均价线 ≥1 分钟", False,
                       "分时数据未接入，判定未实现（降级，待盘中确认）"))

    pattern_ok = all(r["pass"] for r in rules[:6])
    # 分时条件未实现，不能以收盘价近似冒充确认，信号只保留「待盘中确认」状态
    ok = False
    info = {
        "trigger_date": str(df["date"][i]),
        "buy_ref": round(float(c[i]), 2),
        "take_profit": round(float(ma3[i]), 2),
        "stop_loss": round(float(c[i]), 2),
        "status": confirm,
        "next_open_pct": None if next_open_pct is None else round(next_open_pct, 2),
        "box": None if box_hi is None else [round(box_lo, 2), round(box_hi, 2)],
        "pattern_ok": pattern_ok,
        "open_ok": bool(open_ok),
        "degraded": ["intraday"],
    }
    return {"ok": ok, "rules": rules, "info": info}


def detect_s1(df, code, name, params=None, since=None):
    p = _p("s1", params)
    out = []
    start = max(25, since if since is not None else 25)
    for i in range(start, len(df)):
        r = check_s1(df, i, p)
        if r["info"] and r["info"].get("pattern_ok"):
            status = ("次日确认失败" if r["info"]["status"] == "次日开盘不符"
                      else "待盘中确认（分时未实现）")
            out.append({
                "strategy": "s1", "strategy_name": "龙头中位介入",
                "code": code, "name": name, "status": status,
                "trigger_date": r["info"]["trigger_date"],
                "buy_ref": r["info"]["buy_ref"], "take_profit": r["info"]["take_profit"],
                "stop_loss": r["info"]["stop_loss"], "score": None,
                "reasons": _reason_lines(r["rules"]),
                "extra": {"box": r["info"]["box"], "degraded": r["info"].get("degraded", []),
                          "next_open_pct": r["info"].get("next_open_pct")},
            })
    return out


# ---------------------------------------------------------------- 策略二
def check_s2(df, i, params=None):
    p = _p("s2", params)
    n = len(df)
    if i < 30 or i >= n:
        return {"ok": False, "rules": [], "info": {}}
    o, h, l, c = (df[k].values for k in ("open", "high", "low", "close"))
    vol = df["volume"].values
    pct = df["pct"].values
    ma21 = df["ma21"].values
    ma60 = df["ma60"].values

    rules = []
    look = int(p["high_lookback"])
    w0 = max(0, i - look + 1)
    hp = w0 + int(np.argmax(h[w0:i + 1]))
    stage_high = float(h[hp])
    days = i - hp
    drawdown = (stage_high - c[i]) / max(stage_high, 1e-9) * 100
    dd_ok = p["drawdown_min"] <= drawdown <= p["drawdown_max"]
    rules.append(_rule("回落幅度 ∈ [%.0f%%, %.0f%%]" % (p["drawdown_min"], p["drawdown_max"]), dd_ok,
                       "阶段高点 %.2f（%s），现价 %.2f，回落 %.1f%%" % (stage_high, df["date"][hp], c[i], drawdown)))

    daily_window = days in [int(x) for x in p["daily_days"]]
    weekly_window = abs(days - int(p["weekly_days"])) <= 2
    period_ok = daily_window or weekly_window
    mode = "日线" if daily_window else ("周线" if weekly_window else "-")
    rules.append(_rule("时间周期：日线距高点 %s 日；或周线约 %d 日"
                       % (",".join(str(int(x)) for x in p["daily_days"]), int(p["weekly_days"])),
                       period_ok, "距高点 %d 日（%s）" % (days, mode if period_ok else "不满足")))
    ma_ok = bool(c[i] > ma21[i]) if not np.isnan(ma21[i]) else False
    dev = abs(c[i] / ma21[i] - 1) * 100 if ma21[i] else 0
    rules.append(_rule("21 日线不可破（日线/周线统一，收盘 > MA21）", ma_ok,
                       "收盘 %.2f / MA21 %.2f，%s %.1f%%"
                       % (c[i], ma21[i], "未破" if ma_ok else "已破", dev)))

    # 支撑位
    levels = [("21日线", float(ma21[i])), ("60日线", float(ma60[i]))]
    if hp > w0 + 10:
        levels.append(("前高", float(np.max(h[max(w0, hp - 60):hp]))))
    post_low = float(np.min(l[hp:i + 1])) if i > hp else float(l[i])
    levels.append(("前低", post_low))
    gap_edge = None
    for jj in range(hp + 1, i + 1):
        if l[jj] > h[jj - 1] * 1.001 and np.min(l[jj:i + 1]) > h[jj - 1]:
            gap_edge = float(h[jj - 1])
    if gap_edge:
        levels.append(("未回补缺口", gap_edge))
    dists = [(nm, abs(c[i] - lv) / c[i] * 100, lv) for nm, lv in levels if lv]
    dists.sort(key=lambda x: x[1])
    near = [d for d in dists if d[1] <= p["support_tol"]]
    rules.append(_rule("支撑位 ≤ %.0f%%（21/60日线、前高、前低、缺口）" % p["support_tol"],
                       bool(near), "；".join("%s %.2f 距 %.2f%%" % (nm, lv, d) for nm, d, lv in dists[:3])))
    below = [lv for nm, lv in levels if lv and lv < c[i]]
    support_level = max(below) if below else (min(lv for nm, lv in levels if lv) if levels else ma21[i])

    # 止跌：跌幅收窄
    nd = int(p["narrow_days"])
    seg = pct[max(0, i - nd + 1):i + 1]
    narrowing = len(seg) >= 2 and (pct[i] > pct[i - 1] or pct[i] > -1.5)
    rules.append(_rule("近 %d 日跌幅收窄" % nd, narrowing,
                       "近%d日涨跌幅 %s" % (nd, ", ".join("%.1f%%" % x for x in seg))))

    early = vol[hp + 1:min(hp + 6, i)] if i > hp + 2 else np.array([])
    late = vol[max(0, i - 2):i + 1]
    shrink = (np.mean(late) / np.mean(early)) if len(early) > 0 and np.mean(early) > 0 else 9
    shrink_ok = shrink <= p["vol_shrink"]
    rules.append(_rule("量能缩至回落初期 %.0f%% 以下" % (p["vol_shrink"] * 100), shrink_ok,
                       "末期均量/初期均量 = %.0f%%" % (shrink * 100)))

    flags, detail = _candle_patterns(o, h, l, c, i)
    rules.append(_rule("止跌 K 线（长下影/十字星/阳包阴）", bool(flags), "、".join(flags) or "无"))

    ok = all(r["pass"] for r in rules)
    info = {
        "trigger_date": str(df["date"][i]),
        "buy_ref": round(float(c[i]), 2),
        "take_profit": round(float(df["ma3"].values[i]), 2),
        "stop_loss": round(float(ma21[i]), 2),
        "status": "形态成立" if ok else "未命中",
        "mode": mode, "drawdown": round(float(drawdown), 1), "days": days,
        "support": round(float(support_level), 2),
        "ma21": round(float(ma21[i]), 2),
    }
    return {"ok": ok, "rules": rules, "info": info}


def detect_s2(df, code, name, params=None, since=None):
    p = _p("s2", params)
    out = []
    for i in range(max(30, since or 30), len(df)):
        r = check_s2(df, i, p)
        if r["ok"]:
            out.append({
                "strategy": "s2", "strategy_name": "龙头回踏博弈", "code": code, "name": name,
                "status": "形态成立", "trigger_date": r["info"]["trigger_date"],
                "buy_ref": r["info"]["buy_ref"], "take_profit": r["info"]["take_profit"],
                "stop_loss": r["info"]["stop_loss"], "score": None,
                "reasons": _reason_lines(r["rules"]),
                "extra": {"mode": r["info"]["mode"], "drawdown": r["info"]["drawdown"],
                          "ma21": r["info"].get("ma21")},
            })
    return out


# ---------------------------------------------------------------- 策略三
def _score_s3(gap, body_ratios, vol_ratio, above_ma, inside, p):
    body = float(np.mean(body_ratios)) if body_ratios else 1.0
    volr = float(np.mean(vol_ratio)) if vol_ratio else 1.0
    score = (30
             + 20 * min(gap, 5) / 5.0
             + 30 * max(0.0, 1 - min(body, 1.0))
             + 15 * max(0.0, 1 - min(volr, 1.0))
             + (float(p.get("inside_bonus", 8.0)) if inside else 0)
             + (5 if p.get("ma_trend_bonus") and above_ma else 0))
    return round(min(100.0, max(0.0, score)), 1)


def check_s3(df, i, params=None):
    p = _p("s3", params)
    n = len(df)
    if i < 130 or i >= n:
        return {"ok": False, "rules": [_rule("上市/数据不足 130 个交易日", False, "数据太短")], "info": {}}
    if not df["is_limit"].values[i]:
        return {"ok": False, "rules": [_rule("当日涨停", False,
                                             "最新交易日涨跌幅 %.2f%%，未涨停" % df["pct"].values[i])],
                "info": {}}
    o, h, l, c = (df[k].values for k in ("open", "high", "low", "close"))
    vol = df["volume"].values
    best = None
    rules = []
    for gap in range(int(p["min_gap"]), int(p["max_gap"]) + 1):
        j = i - gap - 1
        if j < 120 or not df["is_limit"].values[j]:
            continue
        body_hi = max(o[j], c[j])
        body_lo = min(o[j], c[j])
        mid_idx = list(range(j + 1, i))
        body_ratios = [abs(c[k] - o[k]) / max(body_hi - body_lo, 1e-9) for k in mid_idx]
        inside = all(min(o[k], c[k]) >= body_lo - 1e-6 and max(o[k], c[k]) <= body_hi + 1e-6 for k in mid_idx)
        above_ma = bool(c[i] > df["ma60"].values[i] and c[i] > df["ma120"].values[i])
        vol_ratio = [vol[k] / max(vol[j], 1e-9) for k in mid_idx]
        score = _score_s3(gap, body_ratios, vol_ratio, above_ma, inside, p)
        cand = {"gap": gap, "j": j, "inside": inside, "score": score, "above_ma": above_ma,
                "body_ratios": body_ratios, "vol_ratio": vol_ratio}
        if best is None or (cand["inside"], cand["score"]) > (best["inside"], best["score"]):
            best = cand
    if best is None:
        return {"ok": False, "rules": [_rule("前次涨停间隔 %d–%d 日" % (p["min_gap"], p["max_gap"]),
                                             False, "前 1–5 日内无涨停")], "info": {}}
    j = best["j"]
    rules.append(_rule("两根涨停间隔 %d–%d 个交易日" % (p["min_gap"], p["max_gap"]), True,
                       "第一根 %s，第二根 %s，间隔 %d 日" % (df["date"][j], df["date"][i], best["gap"])))
    rules.append(_rule("中间小 K 线实体在第一根涨停实体内（最优加分项）", best["inside"],
                       "中间实体/第一根实体均值 %.2f；%s"
                       % (np.mean(best["body_ratios"]) if best["body_ratios"] else 0,
                          "标准形态 +%.0f 分" % p.get("inside_bonus", 8.0)
                          if best["inside"] else "非标准形态，不加分")))
    rules.append(_rule("股价在 60/120 日线上方（加分项）", best["above_ma"],
                       "收盘 %.2f，MA60 %.2f，MA120 %.2f；加分开关=%s"
                       % (c[i], df["ma60"].values[i], df["ma120"].values[i],
                          "开" if p.get("ma_trend_bonus") else "关")))
    rules.append(_rule("形态评分", True, "%.1f 分（间隔越多、实体越小、量能越萎缩分越高）" % best["score"]))
    ok = True   # 实体包含为最优加分项，非标准形态同样出信号
    info = {
        "trigger_date": str(df["date"][i]),
        "buy_ref": round(float(c[i]), 2),
        "take_profit": round(float(df["ma3"].values[i]), 2),
        "stop_loss": round(float(l[j]), 2),
        "status": "标准形态" if best["inside"] else "非标准形态",
        "score": best["score"], "gap": best["gap"], "above_ma": best["above_ma"],
        "first_limit": str(df["date"][j]), "first_limit_idx": int(j)}
    return {"ok": ok, "rules": rules, "info": info}


def detect_s3(df, code, name, params=None, since=None):
    p = _p("s3", params)
    out = []
    for i in range(max(130, since or 130), len(df)):
        r = check_s3(df, i, p)
        if r["info"]:
            out.append({
                "strategy": "s3", "strategy_name": "双响炮", "code": code, "name": name,
                "status": r["info"]["status"], "trigger_date": r["info"]["trigger_date"],
                "buy_ref": r["info"]["buy_ref"], "take_profit": r["info"]["take_profit"],
                "stop_loss": r["info"]["stop_loss"], "score": r["info"]["score"],
                "reasons": _reason_lines(r["rules"]),
                "extra": {"gap": r["info"]["gap"], "above_ma": r["info"]["above_ma"],
                          "inside": r["info"]["status"] == "标准形态",
                          "vol_ref": float(df["volume"].values[r["info"]["first_limit_idx"]])},
            })
    return out


DETECTORS = {"s1": detect_s1, "s2": detect_s2, "s3": detect_s3}
CHECKERS = {"s1": check_s1, "s2": check_s2, "s3": check_s3}


def detect_one(strategy, df, code, name, params=None, since=None):
    return DETECTORS[strategy](df, code, name, params, since)
