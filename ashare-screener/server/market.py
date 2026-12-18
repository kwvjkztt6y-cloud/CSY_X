"""操盘视角的市场层：情绪温度 / 板块热点 / 板块资金流 / 昨日复盘 / 持仓触发 / 信号可执行性。

口径（页面上同步展示）：
- 情绪：涨跌家数、成交额来自腾讯快照（本地 snapshot 表）；涨停/炸板/跌停家数与连板高度来自
  东方财富涨停池（push2ex 域，本机可用）；昨日涨停今日表现按「昨日涨停池成分 × 今日快照涨跌幅」计算。
- 板块热点：行业归属取东财业绩报表「所处行业」（stock.industry），涨跌幅为板块内个股等权平均，
  5/10 日涨幅为成分股区间涨幅均值，连续走强 = 板块等权日涨幅连续为正的天数（最多 10 天）。
  概念板块没有可用的成分股接口，只做资金流排行，不做下钻。
- 板块资金流：同花顺行业/概念资金流，单位为亿元，口径是「流入-流出」的全口径净额，
  不是主力单口径；行业 90 个、概念 387 个左右，盘中为实时快照，收盘后为当日值。
"""
import json
import logging
import threading
import time

import numpy as np

from . import db, indicators, refresh, sources

logger = logging.getLogger("ashare.market")

_CACHE = {}
_LOCK = threading.Lock()

INDEXES = [("sh000001", "上证指数"), ("sz399001", "深证成指"), ("sz399006", "创业板指"),
           ("sh000688", "科创50"), ("sh000300", "沪深300")]

FUNDFLOW_PERIODS = {"即时": "今日", "3日排行": "近 3 日", "5日排行": "近 5 日",
                    "10日排行": "近 10 日", "20日排行": "近 20 日"}


def _cached(key, ttl, fn):
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    val = fn()
    with _LOCK:
        _CACHE[key] = (now + ttl, val)
    return val


def _drop_cache(*prefixes):
    with _LOCK:
        for k in list(_CACHE):
            if any(k.startswith(p) for p in prefixes):
                _CACHE.pop(k, None)


def _trade_dates():
    return [d for d in (db.get_meta("trade_dates") or "").split(",") if d]


def _pool_for(day):
    """涨跌停池：历史日期落库固化（避免复盘数字随接口抖动），当日走短缓存。"""
    if not day:
        return {"zt": [], "zb": [], "dt": []}
    if str(day) < refresh.today_str():
        key = "limit_pool_" + str(day)
        raw = db.get_meta(key)
        if raw:
            try:
                return json.loads(raw)
            except Exception:
                pass
        data = sources.fetch_limit_pools(day)
        if data.get("zt"):
            db.set_meta(key, json.dumps(data, ensure_ascii=False))
        return data
    return _cached("limit_pools_" + str(day), 300, lambda: sources.fetch_limit_pools(day))


def prev_trade_date(day):
    past = [d for d in _trade_dates() if d < day]
    return max(past) if past else None


def _market_dates(n):
    rows = db.query("SELECT DISTINCT date FROM daily ORDER BY date DESC LIMIT ?", (int(n),))
    return sorted(r["date"] for r in rows)


# ---------------------------------------------------------------- 指数
def _index_quotes():
    def build():
        try:
            r = sources._get("https://qt.gtimg.cn/q=" + ",".join(c for c, _ in INDEXES))
            r.encoding = "gbk"
        except Exception as e:
            logger.warning("指数行情失败：%s", e)
            return []
        got = {}
        for line in r.text.split(";"):
            if "~" not in line or "=" not in line:
                continue
            sym = line.split("=")[0].strip().replace("v_", "")
            f = line.split("~")
            if len(f) < 40:
                continue
            got[sym] = {"price": sources._f(f[3]), "change": sources._f(f[31]),
                        "pct_chg": sources._f(f[32]), "amount": sources._f(f[37])}
        return [{"symbol": sym, "name": name, "price": got.get(sym, {}).get("price"),
                 "change": got.get(sym, {}).get("change"),
                 "pct_chg": got.get(sym, {}).get("pct_chg"),
                 "amount_yi": (got.get(sym, {}).get("amount") or 0) / 1e4} for sym, name in INDEXES]
    return _cached("index_quotes", 60, build)


# ---------------------------------------------------------------- 情绪温度
def _rating(zt, zb, dt, break_rate, y_avg):
    """规则化情绪判定（阈值与战法库「情绪过滤」同一套思路，仅作仓位与频率参考）。"""
    if (y_avg is not None and y_avg <= -3) or (dt >= 15 and zt < 30):
        return "冰点", "接力亏钱效应扩散、跌停成片，只做观察，等情绪修复的首板确认"
    if (y_avg is not None and y_avg < -1) or break_rate >= 50:
        return "退潮", "昨日涨停今日不赚钱或炸板率高，降低仓位与频率，优先低位首板"
    if zt >= 60 and break_rate <= 30 and (y_avg is None or y_avg >= 1):
        return "亢奋", "涨停多且封板质量高，注意高位股分歧，跟风票快进快出"
    if dt >= 6 or break_rate >= 40:
        return "分歧", "涨停与跌停并存、炸板率偏高，只做主线前排，回避后排跟风"
    if zt >= 30:
        return "修复", "赚钱效应尚可，可做主线前排与低位补涨，控制单笔仓位"
    return "弱势", "涨停家数偏少、题材不集中，以观察和低吸为主"


def _local_boards(code, name):
    """用本地日线数连板（用于东财池未覆盖的 ST / 北交所个股）。"""
    rows = db.query("SELECT close FROM daily WHERE code=? ORDER BY date DESC LIMIT 15", (code,))
    closes = [r["close"] for r in reversed(rows)]
    lim = indicators.limit_pct(code, name or "")
    n = 0
    for i in range(len(closes) - 1, 0, -1):
        if closes[i - 1] and (closes[i] / closes[i - 1] - 1) * 100 >= lim - 0.15:
            n += 1
        else:
            break
    return n


def _limit_sets(day):
    """涨停/跌停/炸板「全市场」集合：腾讯快照按涨跌停价判定为主，东财池补北交所与连板/封单信息。

    东财涨停池/跌停池本身不含 ST（实测 12-17 跌停池仅 8 家，同期快照有 25 家收盘在跌停价），
    因此不能直接用池子条数当市场家数，只能作为补充字段来源。
    """
    def build():
        snaps = [dict(r) for r in db.query(
            "SELECT code,name,price,pct_chg,amount,high,low,open,prev_close,limit_up,limit_down "
            "FROM snapshot")]
        live = [s for s in snaps if s.get("price") and s.get("pct_chg") is not None]
        snap_lu = [s for s in live if s.get("limit_up") and s["price"] >= s["limit_up"] - 0.005]
        snap_ld = [s for s in live if s.get("limit_down") and s["price"] <= s["limit_down"] + 0.005]
        snap_zb = [s for s in live if s.get("limit_up") and (s.get("high") or 0) >= s["limit_up"] - 0.005
                   and s["price"] < s["limit_up"] - 0.005]
        pools = _pool_for(day)
        em = {"zt": {it["code"]: it for it in (pools.get("zt") or [])},
              "zb": {it["code"]: it for it in (pools.get("zb") or [])},
              "dt": {it["code"]: it for it in (pools.get("dt") or [])}}

        def merge(primary, em_map, kind):
            out = {}
            for s in primary:
                it = em_map.get(s["code"]) or {}
                out[s["code"]] = {
                    "code": s["code"], "name": s.get("name"), "pct_chg": s.get("pct_chg"),
                    "price": s.get("price"),
                    "limit_price": s.get("limit_up") if kind != "dt" else s.get("limit_down"),
                    "boards": it.get("boards") if kind != "zb" else None,
                    "seal_yi": round((it.get("seal_amount") or 0) / 1e8, 2) if kind == "zt" else None,
                    "last_seal": it.get("last_seal") if kind in ("zt", "dt") else None,
                    "in_snapshot": True, "in_pool": bool(it),
                    "is_st": "ST" in (s.get("name") or "").upper(),
                    "source": "快照+东财池" if it else "腾讯快照",
                }
            for code, it in em_map.items():
                if code in out:
                    continue
                out[code] = {
                    "code": code, "name": it.get("name"), "pct_chg": it.get("pct_chg"),
                    "price": it.get("price"), "limit_price": None,
                    "boards": it.get("boards") if kind != "zb" else None,
                    "seal_yi": round((it.get("seal_amount") or 0) / 1e8, 2) if kind == "zt" else None,
                    "last_seal": it.get("last_seal") if kind in ("zt", "dt") else None,
                    "in_snapshot": False, "in_pool": True,
                    "is_st": "ST" in (it.get("name") or "").upper(),
                    "source": "东财池（本机行情池未覆盖，多为北交所）",
                }
            return out

        up = merge(snap_lu, em["zt"], "zt")
        dn = merge(snap_ld, em["dt"], "dt")
        zb = merge(snap_zb, em["zb"], "zb")
        for it in up.values():
            if not it.get("boards"):
                it["boards"] = _local_boards(it["code"], it.get("name")) or 1
        return {"snaps": snaps, "live": live, "up": up, "dn": dn, "zb": zb,
                "snap_lu": snap_lu, "snap_ld": snap_ld, "snap_zb": snap_zb,
                "pool": {"zt": len(em["zt"]), "zb": len(em["zb"]), "dt": len(em["dt"])}}
    return _cached("limit_sets_" + str(day), 120, build)


def sentiment(force=False):
    if force:
        _drop_cache("sentiment_", "limit_sets_", "limit_pools_", "index_quotes")

    def build():
        day = refresh.data_date()
        prev = prev_trade_date(day) if day else None
        ls = _limit_sets(day)
        snaps, live = ls["snaps"], ls["live"]
        up = sum(1 for s in live if s["pct_chg"] > 0)
        down = sum(1 for s in live if s["pct_chg"] < 0)
        flat = len(live) - up - down
        amount_yi = sum((s.get("amount") or 0) for s in live) / 1e4
        up_map, dn_map, zb_map = ls["up"], ls["dn"], ls["zb"]
        zt, zb, dt = len(up_map), len(zb_map), len(dn_map)
        break_rate = round(zb / (zt + zb) * 100, 1) if (zt + zb) else None

        dist = {"1板": 0, "2板": 0, "3板": 0, "4板+": 0}
        for it in up_map.values():
            b = it.get("boards") or 1
            dist["1板" if b <= 1 else ("2板" if b == 2 else ("3板" if b == 3 else "4板+"))] += 1
        max_board = max([it.get("boards") or 0 for it in up_map.values()], default=0)
        seal_yi = sum((it.get("seal_yi") or 0) for it in up_map.values())
        breakdown = {
            "zt": {"total": zt, "snapshot": len(ls["snap_lu"]), "pool": ls["pool"]["zt"],
                   "pool_only": sum(1 for x in up_map.values() if not x["in_snapshot"]),
                   "st": sum(1 for x in up_map.values() if x["is_st"]),
                   "not_in_pool": sum(1 for x in up_map.values() if not x["in_pool"])},
            "dt": {"total": dt, "snapshot": len(ls["snap_ld"]), "pool": ls["pool"]["dt"],
                   "pool_only": sum(1 for x in dn_map.values() if not x["in_snapshot"]),
                   "st": sum(1 for x in dn_map.values() if x["is_st"]),
                   "not_in_pool": sum(1 for x in dn_map.values() if not x["in_pool"])},
            "zb": {"total": zb, "snapshot": len(ls["snap_zb"]), "pool": ls["pool"]["zb"],
                   "pool_only": sum(1 for x in zb_map.values() if not x["in_snapshot"]),
                   "st": sum(1 for x in zb_map.values() if x["is_st"]),
                   "not_in_pool": sum(1 for x in zb_map.values() if not x["in_pool"])},
        }

        # 昨日涨停今日表现（接力/亏钱效应）
        y_pool = _pool_for(prev) if prev else {"zt": []}
        y_zt = y_pool.get("zt") or []
        snap_map = {s["code"]: s for s in live}
        today_zt_codes = set(up_map)
        y_items, y_pcts, promote = [], [], 0
        for it in y_zt:
            s = snap_map.get(it["code"])
            pct = s["pct_chg"] if s else None
            if pct is not None:
                y_pcts.append(pct)
            if it["code"] in today_zt_codes:
                promote += 1
            y_items.append({"code": it["code"], "name": it.get("name"), "boards": it.get("boards"),
                            "industry": it.get("industry"), "today_pct": pct,
                            "promoted": it["code"] in today_zt_codes})
        y_items.sort(key=lambda x: (-(x.get("boards") or 0), -(x.get("today_pct") or -99)))
        y_avg = round(float(np.mean(y_pcts)), 2) if y_pcts else None
        y_red = round(sum(1 for p in y_pcts if p > 0) / len(y_pcts) * 100, 1) if y_pcts else None
        promote_rate = round(promote / len(y_zt) * 100, 1) if y_zt else None

        # 昨日信号今日表现（战法复盘）
        sig_items = []
        if prev:
            rows = db.query("SELECT strategy, code, name FROM signals WHERE date=?", (prev,))
            by_stg = {}
            for r in rows:
                s = snap_map.get(r["code"])
                pct = s["pct_chg"] if s else None
                by_stg.setdefault(r["strategy"], {"n": 0, "pcts": [], "codes": []})
                by_stg[r["strategy"]]["n"] += 1
                by_stg[r["strategy"]]["codes"].append(r["code"])
                if pct is not None:
                    by_stg[r["strategy"]]["pcts"].append(pct)
            for sid, v in by_stg.items():
                ps = v["pcts"]
                sig_items.append({
                    "strategy": sid, "count": v["n"], "valid": len(ps),
                    "avg_pct": round(float(np.mean(ps)), 2) if ps else None,
                    "win_rate": round(sum(1 for p in ps if p > 0) / len(ps) * 100, 1) if ps else None,
                })
            sig_items.sort(key=lambda x: -(x["avg_pct"] if x["avg_pct"] is not None else -999))

        net_all = db.query("SELECT SUM(net_inflow) s FROM fundflow")[0]["s"] or 0
        rating, advice = _rating(zt, zb, dt, break_rate or 0, y_avg)
        return {
            "date": day, "prev_date": prev,
            "snapshot_at": db.get_meta("snapshot_at"),
            "fundflow_at": db.get_meta("fundflow_at"),
            "indices": _index_quotes(),
            "breadth": {"total": len(live), "up": up, "down": down, "flat": flat,
                        "up_ratio": round(up / len(live) * 100, 1) if live else None,
                        "amount_yi": round(amount_yi, 1)},
            "limits": {"zt": zt, "zb": zb, "dt": dt, "break_rate": break_rate,
                       "max_board": max_board, "board_dist": dist,
                       "seal_yi": round(seal_yi, 1),
                       "source": "腾讯快照涨跌停价（主口径）+ 东财涨跌停池（连板/封单/北交所补充）",
                       "pool_counts": ls["pool"], "breakdown": breakdown,
                       "stat_time": db.get_meta("snapshot_at"),
                       "method": "涨停/跌停按收盘价是否等于交易所涨跌停价判定（含 ST、含一字板、含 20%/30% 板）；"
                                 "东财涨停池/跌停池不含 ST，故不能直接当市场家数；"
                                 "北交所个股不在本机行情池，由东财池补入；"
                                 "低价股/ST 的涨跌停价按交易所规则四舍五入，可能出现收盘价等于跌停价但涨跌幅不足 -9.9% 的情况，"
                                 "本面板按价格计入（按幅度统计的软件可能少 1-2 家）；统计时点为行情快照时间。"},
            "net_inflow_yi": round(float(net_all) / 1e8, 1),
            "rating": rating, "advice": advice,
            "rating_rules": "评级为规则化判定（阈值可自行调整）：昨日涨停今日均跌≥3% 或 跌停≥15 且涨停<30 → 冰点；"
                            "昨日涨停今日均跌1%+ 或 炸板率≥50% → 退潮；涨停≥60 且炸板率≤30% → 亢奋；"
                            "跌停≥6 或 炸板率≥40% → 分歧；涨停≥30 → 修复。",
            "review": {
                "yesterday_zt_count": len(y_zt),
                "yesterday_zt_avg_pct": y_avg,
                "yesterday_zt_red_rate": y_red,
                "promote_rate": promote_rate,
                "yesterday_zt": y_items[:30],
                "yesterday_signals": sig_items,
            },
            "caliber": "涨跌家数/成交额取行情快照；涨停/跌停/炸板按收盘价与涨跌停价判定（含 ST），"
                       "连板数与封板资金来自东财池；资金净额为同花顺全口径净额。",
        }
    return _cached("sentiment_" + str(refresh.data_date()), 120, build)


def limit_lists(force=False):
    """涨停/跌停/炸板名单（与情绪面板同一口径），供页面核对数字。"""
    if force:
        _drop_cache("limit_sets_")
    day = refresh.data_date()
    ls = _limit_sets(day)
    out = {}
    for key, label in (("up", "涨停"), ("dn", "跌停"), ("zb", "炸板")):
        items = sorted(ls[key].values(),
                       key=lambda x: (-(x.get("boards") or 0), -(x.get("pct_chg") or -99)))
        out[key] = [{**{k: v for k, v in x.items() if k != "extra"}, "type": label} for x in items]
    return {"date": day, "stat_time": db.get_meta("snapshot_at"),
            "up": out["up"], "dn": out["dn"], "zb": out["zb"],
            "counts": {"zt": len(out["up"]), "dt": len(out["dn"]), "zb": len(out["zb"])}}


# ---------------------------------------------------------------- 板块热点（行业，本地口径）
def _industry_map():
    return {r["code"]: (r["industry"] or "未分类")
            for r in db.query("SELECT code,industry FROM stock")}


def sector_heat(days=10, force=False):
    if force:
        _drop_cache("sector_heat_")

    def build():
        as_of = refresh.data_date()
        dates = _market_dates(days + 1)
        if not dates or not as_of:
            return {"boards": [], "dates": dates, "as_of": as_of}
        cutoff = dates[0]
        ind_map = _industry_map()
        snaps = {r["code"]: dict(r) for r in db.query(
            "SELECT code,name,price,pct_chg,amount,turnover,limit_up,limit_down FROM snapshot")}
        flows = {r["code"]: r["net_inflow"] for r in db.query(
            "SELECT code,net_inflow FROM fundflow WHERE net_inflow IS NOT NULL")}
        rows = db.query("SELECT code,date,close FROM daily WHERE date>=? ORDER BY code,date", (cutoff,))
        series = {}
        for r in rows:
            series.setdefault(r["code"], []).append((r["date"], r["close"]))

        agg = {}
        for code, arr in series.items():
            ind = ind_map.get(code)
            if not ind or ind == "未分类" or len(arr) < 2:
                continue
            closes = [x[1] for x in arr]
            dts = [x[0] for x in arr]
            if not closes[-2]:
                continue
            snap = snaps.get(code) or {}
            pct_today = (snap["pct_chg"] / 100.0) if snap.get("pct_chg") is not None \
                else (closes[-1] / closes[-2] - 1)
            a = agg.setdefault(ind, {
                "count": 0, "pct_sum": 0.0, "pct_n": 0, "d5": [], "d10": [],
                "up": 0, "down": 0, "flat": 0, "limit_up": 0, "limit_down": 0,
                "amount_yi": 0.0, "net_yi": 0.0, "daily": {}, "members": [],
            })
            a["count"] += 1
            a["pct_sum"] += pct_today
            a["pct_n"] += 1
            if len(closes) >= 6 and closes[-6]:
                a["d5"].append(closes[-1] / closes[-6] - 1)
            if len(closes) >= 11 and closes[-11]:
                a["d10"].append(closes[-1] / closes[-11] - 1)
            for i in range(1, len(closes)):
                if closes[i - 1]:
                    s = a["daily"].setdefault(dts[i], [0.0, 0])
                    s[0] += closes[i] / closes[i - 1] - 1
                    s[1] += 1
            amt = (snap.get("amount") or 0) / 1e4
            net = (flows.get(code) or 0) / 1e8
            a["amount_yi"] += amt
            a["net_yi"] += net
            lim = indicators.limit_pct(code, snap.get("name") or "")
            is_lu = bool(snap.get("limit_up") and snap.get("price")
                         and snap["price"] >= snap["limit_up"] - 0.005)
            is_ld = bool(snap.get("limit_down") and snap.get("price")
                         and snap["price"] <= snap["limit_down"] + 0.005)
            if pct_today > 0:
                a["up"] += 1
            elif pct_today < 0:
                a["down"] += 1
            else:
                a["flat"] += 1
            if is_lu:
                a["limit_up"] += 1
            if is_ld:
                a["limit_down"] += 1
            a["members"].append({
                "code": code, "name": snap.get("name") or "", "price": snap.get("price"),
                "pct_chg": round(pct_today * 100, 2), "amount_yi": round(amt, 2),
                "net_yi": round(net, 2), "turnover": snap.get("turnover"),
                "is_limit_up": is_lu, "is_limit_down": is_ld,
                "is_limit": pct_today * 100 >= lim - 0.15,
            })

        boards = []
        for ind, a in agg.items():
            if not a["pct_n"]:
                continue
            pct = a["pct_sum"] / a["pct_n"] * 100
            streak = 0
            for dt in reversed(dates):
                s = a["daily"].get(dt)
                if not s or not s[1]:
                    break
                if s[0] / s[1] > 0:
                    streak += 1
                else:
                    break
            members = sorted(a["members"], key=lambda x: -(x["pct_chg"] or -999))
            boards.append({
                "name": ind, "count": a["count"],
                "pct_chg": round(pct, 2),
                "pct_5d": round(float(np.mean(a["d5"])) * 100, 2) if a["d5"] else None,
                "pct_10d": round(float(np.mean(a["d10"])) * 100, 2) if a["d10"] else None,
                "streak": streak,
                "up": a["up"], "down": a["down"], "flat": a["flat"],
                "limit_up": a["limit_up"], "limit_down": a["limit_down"],
                "amount_yi": round(a["amount_yi"], 1), "net_yi": round(a["net_yi"], 1),
                "leader": members[0] if members else None,
                "members": members,
            })
        boards.sort(key=lambda x: -(x["pct_chg"] if x["pct_chg"] is not None else -999))
        return {"boards": boards, "dates": dates, "as_of": as_of,
                "caliber": "行业归属为东财业绩报表「所处行业」；板块涨跌幅为成分股等权平均；"
                           "5/10 日涨幅为成分股区间涨幅均值；连续走强 = 板块等权日涨幅连续为正的天数"
                           "（最多 %d 天）；资金净额为同花顺全口径净额合计。" % days}
    return _cached("sector_heat_" + str(refresh.data_date()), 180, build)


def board_members(name):
    data = sector_heat()
    for b in data["boards"]:
        if b["name"] == name:
            return {"board": {k: v for k, v in b.items() if k != "members"},
                    "members": b["members"], "as_of": data["as_of"], "caliber": data["caliber"]}
    return None


# ---------------------------------------------------------------- 板块资金流（同花顺）
def sector_fundflow(kind="industry", period="即时", force=False):
    kind = "concept" if kind == "concept" else "industry"
    period = period if period in FUNDFLOW_PERIODS else "即时"
    if force:
        _drop_cache("fundflow_")

    def build():
        try:
            rows = sources.fetch_sector_fundflow(kind, period)
        except Exception as e:
            logger.warning("板块资金流 %s/%s 失败：%s", kind, period, e)
            return {"rows": [], "error": str(e)}
        for r in rows:
            pct, net = r.get("pct_chg"), r.get("net")
            if pct is None or net is None:
                r["consistency"] = "未知"
            elif (pct > 0 and net > 0) or (pct < 0 and net < 0):
                r["consistency"] = "同向"
            elif pct == 0 or net == 0:
                r["consistency"] = "中性"
            else:
                r["consistency"] = "背离"
        inflows = sorted([r for r in rows if r.get("net") is not None],
                         key=lambda x: -x["net"])[:10]
        outflows = sorted([r for r in rows if r.get("net") is not None],
                          key=lambda x: x["net"])[:10]
        return {"kind": kind, "period": period, "rows": rows,
                "inflow_top": inflows, "outflow_top": outflows,
                "updated": db.now_str(),
                "caliber": "同花顺%s资金流（%s），单位亿元；净额 = 流入资金 - 流出资金，为全口径净额，"
                           "不是「主力单」口径；概念板块无可用成分股接口，仅做排行不下钻。"
                           % ("概念" if kind == "concept" else "行业", FUNDFLOW_PERIODS[period])}
    return _cached("fundflow_%s_%s" % (kind, period), 240, build)


# ---------------------------------------------------------------- 信号可执行性 / 次日复盘
def _exec_verdict(sig, cur, nxt, is_yizi, amount_yi):
    buy_ref = sig.get("buy_ref")
    stop = sig.get("stop_loss")
    close = cur["close"] if cur else None
    if nxt:
        if buy_ref and nxt["open"] > buy_ref * 1.05:
            return "warn", "次日高开 %.1f%%（相对买点），追高风险大" % ((nxt["open"] / buy_ref - 1) * 100)
        if stop and nxt["open"] <= stop:
            return "bad", "次日开盘跌破止损价 %.2f，按纪律放弃" % stop
        return "ok", "次日开盘可执行"
    if is_yizi:
        return "bad", "信号日一字板，次日大概率买不到"
    if amount_yi is not None and amount_yi < 0.5:
        return "warn", "成交额仅 %.2f 亿，流动性不足" % amount_yi
    if buy_ref and close and close > buy_ref * 1.03:
        return "warn", "收盘已高于买点 %.1f%%，次日需回踩" % ((close / buy_ref - 1) * 100)
    return "wait", "待次日开盘验证"


def enrich_signals(items):
    """为 /api/signals 的合并结果补充：信号日收盘/成交额、买点距收盘、次日开盘与表现、可执行性。"""
    if not items:
        return items
    day = items[0].get("date")
    lo = prev_trade_date(day) or day
    codes = [it["code"] for it in items]
    qmarks = ",".join(["?"] * len(codes))
    rows = db.query("SELECT code,date,open,high,low,close,volume,amount FROM daily "
                    "WHERE code IN (%s) AND date>=? ORDER BY code,date" % qmarks, (*codes, lo))
    by_code = {}
    for r in rows:
        by_code.setdefault(r["code"], []).append(dict(r))
    snap = {r["code"]: dict(r) for r in db.query(
        "SELECT code,price,pct_chg,amount,limit_up FROM snapshot WHERE code IN (%s)" % qmarks,
        tuple(codes))}
    for it in items:
        bars = by_code.get(it["code"]) or []
        idx = next((i for i, b in enumerate(bars) if b["date"] == day), None)
        cur = bars[idx] if idx is not None else None
        prev = bars[idx - 1] if (idx is not None and idx > 0) else None
        nxt = next((b for b in bars if b["date"] > day), None)
        s = snap.get(it["code"]) or {}
        buy_ref = it.get("buy_ref")
        exec_info = {"verdict": "unknown", "detail": "缺少信号日行情", "level": "wait"}
        if cur:
            close = cur["close"]
            lim = indicators.limit_pct(it["code"], it.get("name") or "")
            amount_yi = (cur.get("amount") or 0) / 1e8
            day_pct = round((close / prev["close"] - 1) * 100, 2) \
                if (prev and prev.get("close")) else None
            is_yizi = bool(close and cur.get("high") and cur.get("low")
                           and abs(cur["high"] - cur["low"]) < 1e-6
                           and day_pct is not None and day_pct >= lim - 0.15)
            level, detail = _exec_verdict(it, cur, nxt, is_yizi, amount_yi)
            exec_info = {
                "verdict": "next_day" if nxt else "pending",
                "level": level, "detail": detail,
                "close": round(close, 2) if close else None,
                "amount_yi": round(amount_yi, 2),
                "buy_gap_pct": round((buy_ref / close - 1) * 100, 2) if (buy_ref and close) else None,
                "is_yizi": is_yizi,
                "day_pct": day_pct,
                "limit_pct": lim,
            }
            if nxt:
                exec_info.update({
                    "next_date": nxt["date"],
                    "next_open": round(nxt["open"], 2) if nxt.get("open") else None,
                    "next_open_gap_pct": round((nxt["open"] / close - 1) * 100, 2)
                    if (nxt.get("open") and close) else None,
                    "next_open_vs_buy_pct": round((nxt["open"] / buy_ref - 1) * 100, 2)
                    if (nxt.get("open") and buy_ref) else None,
                    "next_close_pct": round((nxt["close"] / close - 1) * 100, 2)
                    if (nxt.get("close") and close) else None,
                    "next_max_gap_pct": round((nxt["high"] / buy_ref - 1) * 100, 2)
                    if (nxt.get("high") and buy_ref) else None,
                })
        it["exec"] = exec_info
    return items


# ---------------------------------------------------------------- 持仓 / 自选
PORTFOLIO_RULES = [
    {"type": "跌破 3 日线", "level": "warn", "action": "止盈/减仓", "caliber": "收盘价 < MA3"},
    {"type": "振幅超 10%", "level": "warn", "action": "止盈/降波动", "caliber": "当日振幅 ≥ 10%（快照）"},
    {"type": "跌破 21 日线", "level": "alert", "action": "止损", "caliber": "收盘价 < MA21"},
    {"type": "跌破涨停日低点", "level": "alert", "action": "止损", "caliber": "收盘价 < 最近一次涨停日最低价"},
]


def _position_metrics(code, name, cost):
    rows = db.query("SELECT date,open,high,low,close,volume,amount FROM daily "
                    "WHERE code=? ORDER BY date DESC LIMIT 60", (code,))
    if not rows:
        return None
    import pandas as pd
    df = indicators.prepare(pd.DataFrame([dict(r) for r in reversed(rows)]), code=code, name=name)
    last = df.iloc[-1]
    snap = db.query("SELECT price,pct_chg,amplitude,turnover,amount FROM snapshot WHERE code=?",
                    (code,))
    snap = db.row_to_dict(snap[0]) if snap else {}
    price = snap.get("price") or last["close"]
    live = bool(snap.get("price"))
    m = {
        "code": code, "name": name,
        "price": round(float(price), 2) if price else None,
        "pct_chg": snap.get("pct_chg"),
        "data_date": str(last["date"]),
        "live": live,
        "ma3": round(float(last["ma3"]), 2),
        "ma21": round(float(last["ma21"]), 2),
        "amplitude": snap.get("amplitude"),
        "turnover": snap.get("turnover"),
        "cost": cost,
    }
    lims = df[df["is_limit"]]
    if len(lims):
        ll = lims.iloc[-1]
        m["limit_day"] = str(ll["date"])
        m["limit_low"] = round(float(ll["low"]), 2)
    else:
        m["limit_day"] = None
        m["limit_low"] = None
    if cost and price:
        m["pnl_pct"] = round((float(price) / float(cost) - 1) * 100, 2)
    signals = []
    if price and last["ma3"] and price < float(last["ma3"]):
        signals.append({"type": "跌破 3 日线", "level": "warn", "action": "止盈/减仓",
                        "detail": "现价 %.2f < MA3 %.2f" % (price, last["ma3"])})
    if snap.get("amplitude") is not None and snap["amplitude"] >= 10:
        signals.append({"type": "振幅超 10%", "level": "warn", "action": "止盈/降波动",
                        "detail": "当日振幅 %.2f%%" % snap["amplitude"]})
    if price and last["ma21"] and price < float(last["ma21"]):
        signals.append({"type": "跌破 21 日线", "level": "alert", "action": "止损",
                        "detail": "现价 %.2f < MA21 %.2f" % (price, last["ma21"])})
    if price and m.get("limit_low") and price < m["limit_low"]:
        signals.append({"type": "跌破涨停日低点", "level": "alert", "action": "止损",
                        "detail": "现价 %.2f < %s 涨停日低点 %.2f"
                                  % (price, m["limit_day"], m["limit_low"])})
    m["triggers"] = signals
    return m


def portfolio_list():
    rows = [dict(r) for r in db.query("SELECT * FROM portfolio ORDER BY id")]
    items = []
    for r in rows:
        try:
            m = _position_metrics(r["code"], r.get("name") or "", r.get("cost"))
        except Exception as e:
            logger.warning("持仓计算 %s 失败：%s", r["code"], e)
            m = {"code": r["code"], "name": r.get("name"), "triggers": [],
                 "error": str(e)[:80]}
        if m is None:
            m = {"code": r["code"], "name": r.get("name"), "triggers": [], "error": "无日线缓存"}
        m.update({"id": r["id"], "shares": r.get("shares"), "note": r.get("note"),
                  "created_at": r.get("created_at")})
        if r.get("shares") and m.get("price"):
            m["position_value"] = round(m["price"] * r["shares"], 2)
            if r.get("cost"):
                m["pnl_amount"] = round((m["price"] - r["cost"]) * r["shares"], 2)
        items.append(m)
    items.sort(key=lambda x: (-len(x.get("triggers") or []), x["code"]))
    alerts = [x for x in items if x.get("triggers")]
    return {"items": items, "alerts": len(alerts),
            "holds": sum(1 for x in items if x.get("cost")),
            "watches": sum(1 for x in items if not x.get("cost")),
            "rules": PORTFOLIO_RULES, "as_of": refresh.data_date(),
            "caliber": "止盈止损为规则化提醒，按本地缓存的最新日线与快照计算；"
                       "「涨停日低点」取最近 60 个交易日内最近一次涨停 K 线的最低价；"
                       "未填成本价的条目仅作自选跟踪。"}


def save_position(code, cost=None, shares=None, note=None):
    code = str(code).zfill(6)
    row = db.query("SELECT name FROM stock WHERE code=?", (code,))
    if not row:
        raise ValueError("股票池中没有 %s，请先刷新行情" % code)
    name = row[0]["name"]
    now = db.now_str()
    conn = db.get_conn()
    with db._write_lock:
        conn.execute(
            "INSERT INTO portfolio(code,name,cost,shares,note,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET cost=excluded.cost, "
            "shares=excluded.shares, note=excluded.note, updated_at=excluded.updated_at",
            (code, name, cost, shares, note, now, now))
        conn.commit()
    return {"ok": True, "code": code, "name": name}


def delete_position(pid):
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("DELETE FROM portfolio WHERE id=?", (pid,))
        conn.commit()
    return {"ok": True}
