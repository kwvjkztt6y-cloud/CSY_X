"""选股器：条件定义（含取数口径）、特征计算、条件求值、结果排序分页。"""
import threading
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

from . import config, db, indicators, refresh, strategies, tactics


CONDITIONS = [
    # 财务质量
    {"id": "roe_min", "group": "财务质量", "label": "ROE 下限", "type": "num", "unit": "%",
     "default": 10, "caliber": "最新报告期净资产收益率（东财「业绩报表」，年初至今累计口径，非 TTM）"},
    {"id": "gross_margin_min", "group": "财务质量", "label": "毛利率下限", "type": "num", "unit": "%",
     "default": 20, "caliber": "最新报告期销售毛利率（累计口径）"},
    {"id": "debt_ratio_max", "group": "财务质量", "label": "资产负债率上限", "type": "num", "unit": "%",
     "default": 70, "caliber": "最新报告期资产负债率（东财资产负债表：总负债/总资产）"},
    {"id": "ocf_profit_min", "group": "财务质量", "label": "经营现金流/净利润 下限", "type": "num", "unit": "倍",
     "default": 0.8, "caliber": "最新报告期经营活动现金流净额 ÷ 净利润（累计口径）；净利润≤0 视为不达标"},
    # 成长
    {"id": "revenue_yoy_min", "group": "成长", "label": "营收同比下限", "type": "num", "unit": "%",
     "default": 10, "caliber": "最新报告期营业总收入同比（累计口径）"},
    {"id": "profit_yoy_min", "group": "成长", "label": "净利同比下限", "type": "num", "unit": "%",
     "default": 10, "caliber": "最新报告期净利润同比（累计口径）"},
    {"id": "growth_quarters_min", "group": "成长", "label": "连续同比增长季度数 ≥", "type": "num", "unit": "季",
     "default": 2, "caliber": "自最新报告期向前统计「净利润同比>0」的连续季度数（最多回看 8 个季度）"},
    # 估值
    {"id": "pe_min", "group": "估值", "label": "PE 下限", "type": "num", "unit": "倍",
     "default": 0, "caliber": "动态市盈率（腾讯行情 PE-TTM 口径，亏损股为空值）"},
    {"id": "pe_max", "group": "估值", "label": "PE 上限", "type": "num", "unit": "倍",
     "default": 40, "caliber": "同上"},
    {"id": "pb_max", "group": "估值", "label": "PB 上限", "type": "num", "unit": "倍",
     "default": 8, "caliber": "市净率（腾讯行情，最新价/每股净资产）"},
    {"id": "peg_max", "group": "估值", "label": "PEG 上限", "type": "num", "unit": "",
     "default": 1.5, "caliber": "PE ÷ 最新报告期净利同比增速（增速≤0 视为不达标）"},
    {"id": "pe_pct_max", "group": "估值", "label": "PE 历史分位上限", "type": "num", "unit": "%",
     "default": None, "caliber": "PE(TTM) 近 5 年分位（百度股市通序列）；初筛后逐只拉取，未开启则不请求"},
    # 技术形态
    {"id": "ma_bull", "group": "技术形态", "label": "均线多头排列", "type": "bool",
     "default": False, "caliber": "日线前复权：MA5 > MA10 > MA20 > MA60（最新一根）"},
    {"id": "macd_golden", "group": "技术形态", "label": "MACD 金叉", "type": "bool",
     "default": False, "caliber": "日线 MACD(12,26,9)：最近 3 个交易日内 DIF 上穿 DEA"},
    {"id": "above_ma", "group": "技术形态", "label": "站上 N 日均线", "type": "num", "unit": "日",
     "default": None, "choices": [5, 10, 20, 30, 60], "caliber": "收盘价 > N 日简单均线（日线，前复权）"},
    {"id": "breakout_n", "group": "技术形态", "label": "突破 N 日高点", "type": "num", "unit": "日",
     "default": None, "choices": [20, 60, 120, 250], "caliber": "收盘价 > 前 N 个交易日最高价（不含当日）"},
    {"id": "volume_ratio_min", "group": "技术形态", "label": "量比 ≥", "type": "num", "unit": "倍",
     "default": None, "caliber": "当日成交量 ÷ 前 5 个交易日均量（日线口径，非实时量比）"},
    # 资金
    {"id": "inflow_min", "group": "资金", "label": "资金净流入 ≥", "type": "num", "unit": "万元",
     "default": None, "caliber": "同花顺个股资金流向「净额」（全部资金口径，并非东财主力单口径）"},
    {"id": "turnover_min", "group": "资金", "label": "换手率下限", "type": "num", "unit": "%",
     "default": None, "caliber": "当日换手率（腾讯行情）"},
    {"id": "turnover_max", "group": "资金", "label": "换手率上限", "type": "num", "unit": "%",
     "default": None, "caliber": "同上"},
    # 其他
    {"id": "exclude_st", "group": "其他", "label": "排除 ST / 退市", "type": "bool",
     "default": True, "caliber": "名称含 ST、*ST、退 的剔除"},
    {"id": "exclude_new", "group": "其他", "label": "排除次新股", "type": "bool",
     "default": True, "caliber": "本地缓存日线不足 250 根视为次新（按数据可得性判定，非上市日期字段）"},
    {"id": "mv_min", "group": "其他", "label": "总市值下限", "type": "num", "unit": "亿元",
     "default": 50, "caliber": "总市值（腾讯行情，亿元）"},
    {"id": "mv_max", "group": "其他", "label": "总市值上限", "type": "num", "unit": "亿元",
     "default": None, "caliber": "同上"},
    {"id": "industries", "group": "其他", "label": "行业多选", "type": "list",
     "default": [], "caliber": "东财「业绩报表」所处行业分类"},
]

CONDITION_MAP = {c["id"]: c for c in CONDITIONS}

DEFAULT_CONDITIONS = {          # 网页默认只开这两条（避免用户以为只勾了 ROE，实际还有 7 条硬过滤）
    "exclude_st": True, "exclude_new": True,
}

_feat_lock = threading.Lock()
_feat_cache = {"key": None, "df": None, "fin": None}


def condition_meta():
    return CONDITIONS


# ---------------------------------------------------------------- 特征
def _recent_rows(bars=config.FEATURE_BARS):
    dates = [r["date"] for r in db.query(
        "SELECT DISTINCT date FROM daily ORDER BY date DESC LIMIT ?", (bars,))]
    if not dates:
        return pd.DataFrame()
    cutoff = min(dates)
    rows = db.query(
        "SELECT code,date,open,high,low,close,volume FROM daily WHERE date >= ? ORDER BY code,date",
        (cutoff,))
    return pd.DataFrame([dict(r) for r in rows])


def _financial_metrics():
    periods = config.recent_quarter_periods(8)
    rows = db.query("SELECT code, period, roe, gross_margin, debt_ratio, revenue_yoy, profit_yoy,"
                    " ocf, net_profit, eps, bps, revenue, gross_margin AS gm"
                    " FROM financial WHERE period >= ? ORDER BY code, period DESC", (periods[-1],))
    out = {}
    for r in rows:
        out.setdefault(r["code"], {})[r["period"]] = dict(r)
    metrics = {}
    for code, per in out.items():
        latest_period = periods[0]
        latest = per.get(latest_period)
        if latest is None:
            # 取最近一期有数据的
            for p in periods:
                if p in per:
                    latest_period, latest = p, per[p]
                    break
        if latest is None:
            continue
        consec = 0
        for p in periods:
            row = per.get(p)
            if row is None or row["profit_yoy"] is None:
                if p == latest_period:
                    continue
                break
            if row["profit_yoy"] > 0:
                consec += 1
            else:
                break
        ocf = latest.get("ocf")
        npf = latest.get("net_profit")
        ocf_ratio = (ocf / npf) if (ocf is not None and npf not in (None, 0) and npf > 0) else None
        metrics[code] = {
            "fin_period": latest_period,
            "roe": latest.get("roe"),
            "gross_margin": latest.get("gross_margin"),
            "debt_ratio": latest.get("debt_ratio"),
            "revenue_yoy": latest.get("revenue_yoy"),
            "profit_yoy": latest.get("profit_yoy"),
            "ocf_profit": ocf_ratio,
            "growth_quarters": consec,
        }
    return metrics


def _version_key():
    return (db.get_meta("history_at"), db.get_meta("financial_at"),
            refresh.data_date(), db.get_meta("snapshot_at"))


def build_features(force=False):
    """构建全市场特征表（内存缓存，数据版本变化时自动重建）。"""
    key = _version_key()
    with _feat_lock:
        if not force and _feat_cache["key"] == key and _feat_cache["df"] is not None:
            return _feat_cache["df"], _feat_cache["fin"]

    df = _recent_rows()
    if len(df) == 0:
        return pd.DataFrame(), {}
    total_bars = {r["code"]: r["c"] for r in db.query(
        "SELECT code, COUNT(*) c FROM daily GROUP BY code")}
    feats = []
    for code, g in df.groupby("code", sort=False):
        close = g["close"].values.astype(float)
        high = g["high"].values.astype(float)
        low = g["low"].values.astype(float)
        vol = g["volume"].values.astype(float)
        n = len(close)
        if n < 25:
            continue
        prev = close[-2]
        pct = (close[-1] / prev - 1) * 100 if prev else 0.0
        ampl = (high[-1] - low[-1]) / prev * 100 if prev else 0.0
        avg5 = float(np.mean(vol[-6:-1])) if n >= 6 else float(np.mean(vol))
        vol_ratio = float(vol[-1] / avg5) if avg5 > 0 else None
        ma = {}
        for nn in (3, 5, 10, 20, 30, 60, 120):
            ma[nn] = float(np.mean(close[-nn:])) if n >= min(nn, 5) else None
        ma_bull = all(ma[a] and ma[b] and ma[a] > ma[b]
                      for a, b in ((5, 10), (10, 20), (20, 60))) if n >= 60 else False
        sub = g.tail(80)
        sub = indicators.prepare(sub, code=code)
        golden = indicators.macd_golden_cross(sub, 3)
        high_max = {}
        for nn in (20, 60, 120, 250):
            if n > nn:
                high_max[nn] = float(np.max(high[-nn - 1:-1]))
            else:
                high_max[nn] = None
        feats.append({
            "code": code, "close": float(close[-1]), "pct": round(float(pct), 2),
            "amplitude": round(float(ampl), 2), "vol_ratio": vol_ratio,
            "ma5": ma[5], "ma10": ma[10], "ma20": ma[20], "ma30": ma[30],
            "ma60": ma[60], "ma120": ma[120], "ma3": ma[3], "ma_bull": ma_bull,
            "macd_golden": bool(golden), "bars": int(total_bars.get(code, n)),
            "high20": high_max[20], "high60": high_max[60],
            "high120": high_max[120], "high250": high_max[250],
        })
    feat_df = pd.DataFrame(feats).set_index("code")
    fin = _financial_metrics()
    with _feat_lock:
        _feat_cache.update({"key": key, "df": feat_df, "fin": fin})
    return feat_df, fin


def _base_table():
    """特征 + 快照 + 资金 + 行业，返回以 code 为索引的 DataFrame。"""
    feat, fin = build_features()
    if len(feat) == 0:
        return feat, fin
    snap = pd.DataFrame([dict(r) for r in db.query(
        "SELECT code,name,price,pct_chg,total_mv,circ_mv,pe,pb,turnover,volume_ratio,"
        "amount,amplitude FROM snapshot")])
    if len(snap):
        snap = snap.set_index("code")
    flow = pd.DataFrame([dict(r) for r in db.query(
        "SELECT code,net_inflow FROM fundflow")])
    if len(flow):
        flow = flow.set_index("code")
    ind = pd.DataFrame([dict(r) for r in db.query("SELECT code,industry,name FROM stock")])
    if len(ind):
        ind = ind.set_index("code").rename(columns={"name": "stock_name"})
    df = feat.join(snap, how="left", rsuffix="_snap").join(flow, how="left").join(ind, how="left")
    df["name"] = df.get("name").fillna(df.get("stock_name"))
    if "net_inflow" not in df.columns:
        df["net_inflow"] = None
    return df, fin


def _passes(row, fin_row, cond, industries_sel):
    """返回 (是否通过, 命中描述, 未通过原因)。"""
    cid, v = cond["id"], cond.get("value")
    if v is None or v == "" or v == []:
        return True, None, None
    f = fin_row or {}

    def num(x):
        try:
            if x is None or (isinstance(x, float) and np.isnan(x)):
                return None
            return float(x)
        except Exception:
            return None

    def fail(msg):
        return False, None, msg

    if cid == "roe_min":
        x = num(f.get("roe"))
        return (True, "ROE %.1f%%" % x, None) if x is not None and x >= v else fail("ROE 不足")
    if cid == "gross_margin_min":
        x = num(f.get("gross_margin"))
        return (True, "毛利率 %.1f%%" % x, None) if x is not None and x >= v else fail("毛利率不足")
    if cid == "debt_ratio_max":
        x = num(f.get("debt_ratio"))
        return (True, "资产负债率 %.1f%%" % x, None) if x is not None and x <= v else fail("负债率超标")
    if cid == "ocf_profit_min":
        x = num(f.get("ocf_profit"))
        return (True, "现金流/净利 %.2f" % x, None) if x is not None and x >= v else fail("现金流覆盖不足")
    if cid == "revenue_yoy_min":
        x = num(f.get("revenue_yoy"))
        return (True, "营收同比 %+.1f%%" % x, None) if x is not None and x >= v else fail("营收增速不足")
    if cid == "profit_yoy_min":
        x = num(f.get("profit_yoy"))
        return (True, "净利同比 %+.1f%%" % x, None) if x is not None and x >= v else fail("净利增速不足")
    if cid == "growth_quarters_min":
        x = num(f.get("growth_quarters"))
        return (True, "连续%d季增长" % x, None) if x is not None and x >= v else fail("连续增长季度不足")
    if cid == "pe_min":
        x = num(row.get("pe"))
        return (True, "PE %.1f" % x, None) if x is not None and x >= v else fail("PE 低于下限或无值")
    if cid == "pe_max":
        x = num(row.get("pe"))
        return (True, "PE %.1f" % x, None) if x is not None and 0 < x <= v else fail("PE 超上限或无值")
    if cid == "pb_max":
        x = num(row.get("pb"))
        return (True, "PB %.2f" % x, None) if x is not None and x <= v else fail("PB 超上限")
    if cid == "peg_max":
        pe, g = num(row.get("pe")), num(f.get("profit_yoy"))
        if pe and pe > 0 and g and g > 0:
            peg = pe / g
            return (True, "PEG %.2f" % peg, None) if peg <= v else fail("PEG 超上限")
        return fail("PEG 无法计算（增速≤0 或无 PE）")
    if cid == "ma_bull":
        return (True, "均线多头", None) if bool(row.get("ma_bull")) else fail("非多头排列")
    if cid == "macd_golden":
        return (True, "MACD金叉", None) if bool(row.get("macd_golden")) else fail("无 MACD 金叉")
    if cid == "above_ma":
        nn = int(v)
        key = "ma%d" % nn
        ma = num(row.get(key))
        px = num(row.get("close"))
        return (True, "站上%d日线" % nn, None) if ma and px and px > ma else fail("未站上 %d 日线" % nn)
    if cid == "breakout_n":
        nn = int(v)
        hi = num(row.get("high%d" % nn))
        px = num(row.get("close"))
        return (True, "破%d日新高" % nn, None) if hi and px and px > hi else fail("未突破 %d 日高点" % nn)
    if cid == "volume_ratio_min":
        x = num(row.get("vol_ratio"))
        return (True, "量比 %.2f" % x, None) if x is not None and x >= v else fail("量比不足")
    if cid == "inflow_min":
        x = num(row.get("net_inflow"))
        return (True, "净流入 %.0f万" % (x / 1e4), None) if x is not None and x / 1e4 >= v else fail("资金净流入不足")
    if cid == "turnover_min":
        x = num(row.get("turnover"))
        return (True, "换手 %.2f%%" % x, None) if x is not None and x >= v else fail("换手率低于下限")
    if cid == "turnover_max":
        x = num(row.get("turnover"))
        return (True, "换手 %.2f%%" % x, None) if x is not None and x <= v else fail("换手率高于上限")
    if cid == "exclude_st":
        name = str(row.get("name") or "")
        return (True, None, None) if not any(k in name for k in ("ST", "退")) else fail("ST/退市")
    if cid == "exclude_new":
        return (True, None, None) if int(row.get("bars") or 0) >= config.NEW_STOCK_BARS else fail("次新股")
    if cid == "mv_min":
        x = num(row.get("total_mv"))
        return (True, None, None) if x is not None and x >= v else fail("市值低于下限")
    if cid == "mv_max":
        x = num(row.get("total_mv"))
        return (True, None, None) if x is not None and x <= v else fail("市值高于上限")
    if cid == "industries":
        ind = row.get("industry")
        sel = v if isinstance(v, list) else [v]
        return (True, None, None) if ind in sel else fail("行业不符")
    if cid == "pe_pct_max":
        pct = row.get("pe_pct")
        return (True, "PE分位 %.0f%%" % pct, None) if pct is not None and pct <= v else fail("PE 分位过高/无数据")
    return True, None, None


def run_screener(conditions, strategies_sel=None, tactics_sel=None, sort_by="hits", sort_dir="desc",
                 page=1, page_size=20, strategy_params=None, tactic_params=None, recent_days=3,
                 need_all_rows=False):
    """执行选股。conditions: {id: value}；strategies_sel/tactics_sel: 需命中的战法 id。"""
    base, fin = _base_table()
    if len(base) == 0:
        return {"total": 0, "rows": [], "data_date": refresh.data_date(),
                "message": "本地缓存为空，请先刷新数据"}

    conds = []
    for c in CONDITIONS:
        v = conditions.get(c["id"])  # 只应用显式传入的条件，未传 = 不启用
        if isinstance(v, str) and v.strip() == "":
            v = None
        if isinstance(v, list) and not v:
            v = None
        conds.append({"id": c["id"], "value": v})

    industries_sel = next((c["value"] for c in conds if c["id"] == "industries"), None)
    rows = []
    for code, row in base.iterrows():
        f = fin.get(code)
        hits, fails = [], []
        ok = True
        for c in conds:
            passed, hit, why = _passes(row, f, c, industries_sel)
            if not passed:
                ok = False
                fails.append(why)
            elif hit:
                hits.append(hit)
        if not ok:
            continue
        rows.append({"code": code, "hits": list(dict.fromkeys(hits)), "fails": fails,
                     "fin": f or {}, "row": row})

    # 估值分位（按需）
    need_pct = [c for c in conds if c["id"] == "pe_pct_max" and c["value"] not in (None, "")]
    if need_pct:
        cand = rows[:300]
        targets = [r["code"] for r in cand]

        def fetch(code):
            refresh.ensure_valuation(code)
            return code
        try:
            with ThreadPoolExecutor(max_workers=4) as ex:
                list(ex.map(fetch, targets))
        except Exception:
            pass
        kept = []
        for r in rows:
            code = r["code"]
            pe_now = r["row"].get("pe")
            pct = refresh.percentile_of(code, "pe_ttm", float(pe_now) if pe_now else None)
            r["row"]["pe_pct"] = pct
            if pct is None:
                r["unverified"] = True
                # 数据不足：默认排除并标记
                continue
            thr = next(c["value"] for c in conds if c["id"] == "pe_pct_max")
            if pct <= thr:
                r["hits"].append("PE分位 %.0f%%" % pct)
                kept.append(r)
        rows = kept

    # 内置策略 / 战法过滤
    strategy_hits = {}
    recent_dates = _market_recent_dates(recent_days)
    pre_total = len(rows)
    if strategies_sel or tactics_sel:
        codes = [r["code"] for r in rows]
        if strategies_sel:
            strategy_hits = _strategy_scan_for(codes, strategies_sel, strategy_params,
                                               recent_days, dates=recent_dates)
        if tactics_sel:
            t_hits = _tactic_scan_for(codes, tactics_sel, tactic_params, recent_days)
            for code, items in t_hits.items():
                strategy_hits.setdefault(code, []).extend(items)
        rows = [r for r in rows if r["code"] in strategy_hits]
        for r in rows:
            for s in strategy_hits[r["code"]]:
                src = s.get("source") or ""
                r["hits"].append("%s%s（%s）" % (src + "·" if src else "", s["strategy_name"],
                                               s["trigger_date"]))

    def sort_key(r):
        row = r["row"]
        mapping = {
            "hits": len(r["hits"]), "code": r["code"], "name": str(row.get("name")),
            "industry": str(row.get("industry")), "price": row.get("price"),
            "pct_chg": row.get("pct_chg"), "total_mv": row.get("total_mv"),
            "pe": row.get("pe"), "pb": row.get("pb"), "roe": r["fin"].get("roe"),
            "revenue_yoy": r["fin"].get("revenue_yoy"), "profit_yoy": r["fin"].get("profit_yoy"),
            "turnover": row.get("turnover"), "net_inflow": row.get("net_inflow"),
        }
        v = mapping.get(sort_by)
        if isinstance(v, str) or v is None:
            return 0
        try:
            return float(v)
        except Exception:
            return 0

    rows.sort(key=sort_key, reverse=(sort_dir != "asc"))
    total = len(rows)
    diagnostics = None
    if total == 0 and strategies_sel:
        try:
            diagnostics = _diagnose(conds, industries_sel, strategies_sel, strategy_params,
                                    recent_days, recent_dates, pre_total)
        except Exception as e:
            diagnostics = {"error": str(e)}
    if need_all_rows:
        page_rows = rows
    else:
        start = max(0, (page - 1) * page_size)
        page_rows = rows[start:start + page_size]

    out = []
    for r in page_rows:
        row, f = r["row"], r["fin"]
        code = r["code"]
        item = {
            "code": code, "name": row.get("name"), "industry": row.get("industry"),
            "price": _round(row.get("price"), 2), "pct_chg": _round(row.get("pct_chg"), 2),
            "total_mv": _round(row.get("total_mv"), 1), "pe": _round(row.get("pe"), 2),
            "pb": _round(row.get("pb"), 2), "turnover": _round(row.get("turnover"), 2),
            "volume_ratio": _round(row.get("vol_ratio"), 2),
            "net_inflow": _round(row.get("net_inflow"), 0),
            "hits": len(r["hits"]), "hit_detail": r["hits"],
            "roe": _round(f.get("roe"), 1), "gross_margin": _round(f.get("gross_margin"), 1),
            "debt_ratio": _round(f.get("debt_ratio"), 1),
            "revenue_yoy": _round(f.get("revenue_yoy"), 1),
            "profit_yoy": _round(f.get("profit_yoy"), 1),
            "ocf_profit": _round(f.get("ocf_profit"), 2),
            "growth_quarters": f.get("growth_quarters"),
            "fin_period": f.get("fin_period"),
            "pe_pct": _round(row.get("pe_pct"), 1),
            "ma_bull": bool(row.get("ma_bull")),
            "macd_golden": bool(row.get("macd_golden")),
        }
        if code in strategy_hits:
            item["strategies"] = [{"id": s["strategy"], "name": s["strategy_name"],
                                   "source": s.get("source"), "trigger_date": s["trigger_date"],
                                   "score": s.get("score"), "buy_ref": s.get("buy_ref"),
                                   "stop_loss": s.get("stop_loss"),
                                   "take_profit": s.get("take_profit")}
                                  for s in strategy_hits[code]]
        out.append(item)
    return {"total": total, "rows": out, "data_date": refresh.data_date(),
            "financial_period": db.get_meta("financial_period"),
            "page": page, "page_size": page_size,
            "enabled_conditions": sum(1 for c in conds if c["value"] not in (None, "", [])),
            "recent_dates": recent_dates,
            "strategy_semantics": "OR（命中任一选中策略即可）" if strategies_sel else None,
            "pre_strategy_total": pre_total,
            "diagnostics": diagnostics,
            "excluded_unverified": 0}


_RAW_CACHE = {}


def _market_strategy_hits(sel, params, recent_days):
    """不做任何条件过滤，全市场跑选中策略（按数据日期缓存）。"""
    key = (refresh.data_date(), tuple(sorted(sel)), int(recent_days))
    if key in _RAW_CACHE:
        return _RAW_CACHE[key]
    base, _ = _base_table()
    hits = _strategy_scan_for(list(base.index), sel, params, recent_days)
    _RAW_CACHE[key] = hits
    return hits


def _diagnose(conds, industries_sel, sel, params, recent_days, recent_dates, pre_total):
    """结果为 0 时给出可解释诊断：各策略原始命中、按条件过滤的原因。"""
    base, fin = _base_table()
    hits = _market_strategy_hits(sel, params, recent_days)
    per = {}
    for code, sigs in hits.items():
        for s in sigs:
            d = per.setdefault(s["strategy"], {"id": s["strategy"],
                                               "name": s["strategy_name"], "stocks": []})
            d["stocks"].append({"code": code, "name": s.get("name"),
                                "trigger_date": s.get("trigger_date")})
    filtered = []
    for code, sigs in hits.items():
        if code not in base.index:
            continue
        row, f = base.loc[code], fin.get(code) or {}
        fails = []
        for c in conds:
            passed, _h, why = _passes(row, f, c, industries_sel)
            if not passed:
                fails.append(why)
        if fails:
            filtered.append({"code": code, "name": row.get("name"), "fails": fails,
                             "strategies": sorted({s["strategy_name"] for s in sigs})})
    return {
        "window": [recent_dates[0], recent_dates[-1]] if recent_dates else [],
        "recent_days": int(recent_days),
        "per_strategy": sorted(per.values(), key=lambda x: -len(x["stocks"])),
        "merged": len(hits),
        "pre_conditions": pre_total,
        "candidates": [{"code": c, "name": (hits[c][0].get("name") if hits[c] else "")}
                       for c in hits],
        "filtered": filtered[:12],
    }


def _round(v, n=2):
    try:
        if v is None:
            return None
        f = float(v)
        if np.isnan(f):
            return None
        return round(f, n)
    except Exception:
        return None


# ---------------------------------------------------------------- 策略扫描（用于选股器）
def load_frames(codes=None, bars=320):
    """加载日线并计算指标，返回 {code: (name, df)}。"""
    names = {r["code"]: r["name"] for r in db.query("SELECT code,name FROM stock")}
    if codes:
        qmarks = ",".join(["?"] * len(codes))
        rows = db.query("SELECT code,date,open,high,low,close,volume FROM daily WHERE code IN (%s) "
                        "ORDER BY code,date" % qmarks, tuple(codes))
    else:
        dates = [r["date"] for r in db.query(
            "SELECT DISTINCT date FROM daily ORDER BY date DESC LIMIT ?", (bars,))]
        cutoff = min(dates) if dates else "1900-01-01"
        rows = db.query("SELECT code,date,open,high,low,close,volume FROM daily WHERE date >= ? "
                        "ORDER BY code,date", (cutoff,))
    df = pd.DataFrame([dict(r) for r in rows])
    out = {}
    if len(df) == 0:
        return out
    for code, g in df.groupby("code", sort=False):
        nm = names.get(code, "")
        out[code] = (nm, indicators.prepare(g, code=code, name=nm))
    return out


def _market_recent_dates(n):
    """全市场最近 n 个交易日（而不是单只股票自己的最后 n 根 K 线）。"""
    rows = db.query("SELECT DISTINCT date FROM daily ORDER BY date DESC LIMIT ?", (int(n),))
    return sorted(r["date"] for r in rows)


def _since_index(df, dates):
    """返回 df 中第一个 date >= dates[0] 的位置；停牌股可能返回 len(df)。"""
    if not dates or len(df) == 0:
        return len(df)
    first = dates[0]
    arr = df["date"].tolist()
    lo, hi = 0, len(arr)
    while lo < hi:
        mid = (lo + hi) // 2
        if arr[mid] < first:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _strategy_scan_for(codes, strategies_sel, params, recent_days, dates=None):
    dates = dates or _market_recent_dates(recent_days)
    frames = load_frames(codes)
    hits = {}
    for code, (name, df) in frames.items():
        if len(df) < 30:
            continue
        since = _since_index(df, dates)
        if since >= len(df):
            continue  # 近 n 个交易日无成交（停牌），避免把历史信号算成近期
        for sid in strategies_sel:
            try:
                sigs = strategies.detect_one(sid, df, code, name,
                                             (params or {}).get(sid), since=since)
            except Exception:
                sigs = []
            for s in sigs:
                s.setdefault("source", "自定义策略")
                hits.setdefault(code, []).append(s)
    return hits


def _tactic_scan_for(codes, tactic_ids, params, recent_days):
    """在候选股上运行战法库引擎（用于选股器与战法筛选）。"""
    lib = tactics.tactics_map()
    frames = load_frames(codes)
    if not frames:
        return {}
    dates = _market_recent_dates(recent_days)
    ctx = tactics.build_market_ctx(frames)
    hits = {}
    for code, (name, df) in frames.items():
        if len(df) < 30:
            continue
        if name and ("ST" in name.upper() or "退" in name):
            continue
        since = _since_index(df, dates)
        if since >= len(df):
            continue
        c2 = dict(ctx)
        c2["turnover"] = ctx.get("turnover_map", {}).get(code)
        for tid in tactic_ids:
            t = lib.get(tid)
            if not t or not t.get("auto"):
                continue
            try:
                sigs = tactics.run_tactic(t, df, code, name, (params or {}).get(tid), c2,
                                          since=since)
            except Exception:
                sigs = []
            for s in sigs:
                hits.setdefault(code, []).append(s)
    return hits
