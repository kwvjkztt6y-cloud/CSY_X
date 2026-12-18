"""历史回测：按三套策略的买卖规则逐笔模拟。

规则口径与实盘一致：
- 次日开盘买入（策略一仅要求高开 ≤5%，低开不限）；
- 止盈：收盘跌破 MA3，或当日振幅 > 10%（两者任一触发，按收盘价卖出）；
- 止损：按各策略规则（盘中最低价触发则按止损价成交，收盘触发按收盘价）；
- 策略一止损仅检查买入后次日，不扩展到整个持有期；
- 最长持有 30 个交易日，到期按收盘价平仓。

误差说明：策略要求的「分时站上昨日均价线」需要 1 分钟数据，本工具未接入该数据，
策略一信号统一标记「待盘中确认（分时未实现）」并按次日开盘价成交（降级口径）。
"""
import numpy as np
import pandas as pd

from . import config, db, refresh, strategies


def _codes_for(universe, limit, codes=None):
    if codes:
        return [c.strip().zfill(6) for c in codes if c.strip()]
    rows = db.query("SELECT code, total_mv FROM snapshot WHERE total_mv IS NOT NULL "
                    "ORDER BY total_mv DESC")
    all_codes = [r["code"] for r in rows]
    if not all_codes:
        all_codes = [r["code"] for r in db.query("SELECT code FROM stock ORDER BY code")]
    if universe == "all":
        return all_codes
    return all_codes[:int(limit)]


def _simulate(df, i, sig, sid, p, max_hold=30):
    """返回一笔交易或 None（无法买入）。"""
    n = len(df)
    if i + 1 >= n:
        return None
    o = df["open"].values
    c = df["close"].values
    h = df["high"].values
    l = df["low"].values
    ampl = df["ampl"].values
    ma3 = df["ma3"].values
    pct = df["pct"].values
    vol = df["volume"].values

    entry_i = i + 1
    entry = float(o[entry_i])
    if entry <= 0:
        return None
    if sid == "s1":
        gap = (entry / c[i] - 1) * 100
        if gap > p["confirm_open_high"]:
            return {"skipped": True, "reason": "次日高开超过 +5%"}
    ref_stop = sig["stop_loss"]
    exit_i, exit_px, reason = None, None, None
    for t in range(entry_i + (1 if sid == "s1" else 0), min(entry_i + max_hold, n)):
        # 止损优先（保守口径）
        if sid == "s3":
            if c[t] < ref_stop:
                exit_i, exit_px, reason = t, float(min(c[t], o[t])), "跌破第一根涨停最低价"
                break
            if t > i and pct[t] < 0 and vol[t] > sig.get("extra", {}).get("vol_ref", 1e18):
                exit_i, exit_px, reason = t, float(c[t]), "下跌放量"
                break
        elif sid == "s1":
            # 定义：止损仅看「买入后次日」，不扩展到整个持有期
            if t == entry_i + 1 and l[t] < ref_stop:
                exit_i, exit_px, reason = t, float(min(ref_stop, o[t])), "止损（买入次日）"
                break
        else:
            if l[t] < ref_stop:
                # 盘中跌破止损价：按止损价与开盘价中较低者成交（跳空缺口不优于开盘价）
                exit_i, exit_px, reason = t, float(min(ref_stop, o[t])), "止损"
                break
        if c[t] < ma3[t]:
            exit_i, exit_px, reason = t, float(c[t]), "跌破3日线止盈"
            break
        if ampl[t] > 10:
            exit_i, exit_px, reason = t, float(c[t]), "振幅>10%止盈"
            break
    if exit_i is None:
        exit_i = min(entry_i + max_hold, n) - 1
        exit_px = float(c[exit_i])
        reason = "到期平仓"
    ret = (exit_px / entry - 1) * 100
    return {"skipped": False, "entry_date": str(df["date"][entry_i]), "entry": round(entry, 2),
            "exit_date": str(df["date"][exit_i]), "exit": round(exit_px, 2),
            "ret": round(ret, 2), "days": int(exit_i - entry_i), "reason": reason,
            "confirm": ("分时均价线未实现，按次日开盘成交（降级）" if sid == "s1" else None)}


def run_backtest(strategy_ids, start, end, universe="top", limit=300, params=None,
                 codes=None, max_hold=30):
    codes_sel = _codes_for(universe, limit, codes)
    frames = _load_frames(codes_sel)
    results = {}
    all_trades = []
    for sid in strategy_ids:
        p = strategies._p(sid, (params or {}).get(sid))
        signals, trades, skipped = 0, [], 0
        for code, (name, df) in frames.items():
            if len(df) < 60:
                continue
            idx = df.index[(df["date"] >= start) & (df["date"] <= end)]
            if len(idx) == 0:
                continue
            first = int(idx[0])
            sigs = strategies.detect_one(sid, df, code, name, p, since=max(0, first - 1))
            for s in sigs:
                if not (start <= s["trigger_date"] <= end):
                    continue
                signals += 1
                i = int(df.index[df["date"] == s["trigger_date"]][0])
                tr = _simulate(df, i, s, sid, p, max_hold)
                if tr is None:
                    continue
                if tr.get("skipped"):
                    skipped += 1
                    continue
                tr.update({"code": code, "name": name, "strategy": sid,
                           "strategy_name": s["strategy_name"], "trigger_date": s["trigger_date"],
                           "buy_ref": s["buy_ref"], "stop_loss": s["stop_loss"],
                           "take_profit": s["take_profit"], "score": s.get("score")})
                trades.append(tr)
        metrics = _metrics(trades)
        metrics.update({"signals": signals, "trades": len(trades), "skipped": skipped,
                        "strategy": sid, "strategy_name": strategies.STRATEGY_MAP[sid]["name"]})
        if sid == "s1":
            metrics["degraded"] = ["intraday"]
            metrics["confirm_note"] = "分时均价线未接入，按次日开盘成交（降级）"
        results[sid] = metrics
        all_trades.extend(trades)

    all_trades.sort(key=lambda x: x["exit_date"], reverse=True)
    return {
        "range": [start, end], "universe": universe, "universe_size": len(frames),
        "results": results,
        "trades": all_trades[:300],
        "note": ("分时条件（站上昨日均价线≥1分钟）用「次日收盘价≥放量日收盘价」近似，"
                 "与真实盘中确认存在误差；回测按次日开盘成交，未计手续费与滑点。"),
    }


def _load_frames(codes):
    names = {r["code"]: r["name"] for r in db.query("SELECT code,name FROM stock")}
    qmarks = ",".join(["?"] * len(codes))
    if not codes:
        return {}
    rows = db.query("SELECT code,date,open,high,low,close,volume FROM daily WHERE code IN (%s) "
                    "ORDER BY code,date" % qmarks, tuple(codes))
    df = pd.DataFrame([dict(r) for r in rows])
    out = {}
    if len(df) == 0:
        return out
    for code, g in df.groupby("code", sort=False):
        nm = names.get(code, "")
        out[code] = (nm, strategies.indicators.prepare(g, code=code, name=nm))
    return out


def _metrics(trades):
    if not trades:
        return {"win_rate": None, "avg_ret": None, "profit_loss_ratio": None,
                "max_drawdown": None, "avg_days": None, "hold_dist": {},
                "total_return": None, "avg_win": None, "avg_loss": None}
    rets = np.array([t["ret"] for t in trades], dtype=float)
    wins = rets[rets > 0]
    losses = rets[rets <= 0]
    equity = np.cumprod(1 + rets / 100.0)
    peak = np.maximum.accumulate(equity)
    dd = float(np.max(1 - equity / peak) * 100) if len(equity) else 0.0
    days = np.array([t["days"] for t in trades])
    buckets = {"1-3日": int(np.sum(days <= 3)), "4-7日": int(np.sum((days > 3) & (days <= 7))),
               "8-15日": int(np.sum((days > 7) & (days <= 15))),
               "16-30日": int(np.sum(days > 15))}
    return {
        "win_rate": round(float(len(wins) / len(rets) * 100), 1),
        "avg_ret": round(float(np.mean(rets)), 2),
        "avg_win": round(float(np.mean(wins)), 2) if len(wins) else None,
        "avg_loss": round(float(np.mean(losses)), 2) if len(losses) else None,
        "profit_loss_ratio": (round(float(np.mean(wins) / abs(np.mean(losses))), 2)
                              if len(wins) and len(losses) and np.mean(losses) != 0 else None),
        "max_drawdown": round(dd, 2),
        "avg_days": round(float(np.mean(days)), 1),
        "hold_dist": buckets,
        "total_return": round(float(np.sum(rets)), 2),
    }
