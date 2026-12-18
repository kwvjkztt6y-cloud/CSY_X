"""数据抓取层。

数据源（全部免费，无需 token）：
- 行情快照：腾讯财经 https://qt.gtimg.cn（批量，含 PE/PB/总市值/换手/量比）
- 日线：腾讯 https://web.ifzq.gtimg.cn（前复权）
- 财务：东方财富数据中心（经 akshare: 业绩报表 / 资产负债表 / 现金流量表）
- 资金：同花顺个股资金流向（经 akshare: stock_fund_flow_individual）
- 估值分位：百度股市通（经 akshare: stock_zh_valuation_baidu）
- 股权质押：东方财富（经 akshare: stock_gpzy_pledge_ratio_em）
- 解禁：东方财富（经 akshare: stock_restricted_release_queue_em）
- 交易日历：新浪（经 akshare: calendar_trade_date_hist_sina，旧版 tool_trade_date_hist_sina 回退）
- 板块资金流：同花顺（经 akshare: stock_fund_flow_industry_ths / stock_fund_flow_concept_ths，
  旧版 stock_fund_flow_industry / stock_fund_flow_concept 回退）

注：东方财富 push2 行情接口在本机网络下会被重置，故行情改用腾讯接口；
akshare 仅作为统一封装入口，所有字段口径在页面上标注。
"""
import json
import logging
import re
import time
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import requests

logger = logging.getLogger("ashare.sources")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
TX_HEADERS = {"User-Agent": UA, "Referer": "https://gu.qq.com/"}


def _ak():
    import akshare as ak
    return ak


def _get(url, params=None, headers=None, retries=3, timeout=12):
    last = None
    for i in range(retries):
        try:
            r = requests.get(url, params=params, headers=headers or TX_HEADERS, timeout=timeout)
            if r.status_code == 200:
                return r
            last = RuntimeError("HTTP %s" % r.status_code)
        except Exception as e:  # 网络抖动重试
            last = e
        time.sleep(0.4 * (i + 1))
    raise last


def _f(v):
    try:
        if v is None or v == "" or v == "-":
            return None
        return float(v)
    except Exception:
        return None


# 腾讯日线被限流时进入冷却，避免每只股票都先撞一次墙
_TX_BLOCK = {"until": 0.0}


def _tx_blocked():
    return time.time() < _TX_BLOCK["until"]


# ---------------------------------------------------------------- 股票池
def fetch_universe():
    """全 A 股代码与名称。返回 [(code, name)]。"""
    ak = _ak()
    try:
        df = ak.stock_info_a_code_name()
        df = df.rename(columns={"code": "code", "name": "name"})
        out = [(str(r["code"]).zfill(6), str(r["name"]).replace(" ", ""))
               for _, r in df.iterrows()]
        if len(out) > 3000:
            return out
    except Exception as e:
        logger.warning("stock_info_a_code_name 失败：%s", e)
    try:
        df = ak.stock_zh_a_spot()
        out = []
        for _, r in df.iterrows():
            code = str(r["代码"])[-6:]
            out.append((code, str(r["名称"]).replace(" ", "")))
        return out
    except Exception as e:
        logger.error("股票池获取失败：%s", e)
        return []


# ---------------------------------------------------------------- 腾讯快照
def fetch_snapshot(codes):
    """批量拉取实时快照。返回 [{code,name,price,...}]，市值单位：亿元。"""
    out = []
    for i in range(0, len(codes), 60):
        chunk = codes[i:i + 60]
        q = ",".join(("sh" if c.startswith(("6", "9")) else "sz") + c for c in chunk)
        try:
            r = _get("https://qt.gtimg.cn/q=" + q)
            r.encoding = "gbk"
            for line in r.text.split(";"):
                if "~" not in line:
                    continue
                f = line.split("~")
                if len(f) < 50:
                    continue
                code = f[2].strip()
                out.append({
                    "code": code,
                    "name": f[1].strip(),
                    "price": _f(f[3]),
                    "prev_close": _f(f[4]),
                    "open": _f(f[5]),
                    "change": _f(f[31]),
                    "pct_chg": _f(f[32]),
                    "high": _f(f[33]),
                    "low": _f(f[34]),
                    "volume": _f(f[36]),          # 手
                    "amount": _f(f[37]),          # 万元
                    "turnover": _f(f[38]),
                    "pe": _f(f[39]),
                    "amplitude": _f(f[43]),
                    "circ_mv": _f(f[44]),         # 亿元
                    "total_mv": _f(f[45]),        # 亿元
                    "pb": _f(f[46]),
                    "limit_up": _f(f[47]),
                    "limit_down": _f(f[48]),
                    "volume_ratio": _f(f[49]) if len(f) > 49 else None,
                    "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })
        except Exception as e:
            logger.warning("快照批次 %s 失败：%s", chunk[:3], e)
        time.sleep(0.05)
    return out


# ---------------------------------------------------------------- 东财全量快照（盘中主源）
EM_SNAPSHOT_URL = "https://push2.eastmoney.com/api/qt/clist/get"
EM_FIELDS = ("f12,f14,f2,f3,f4,f5,f6,f7,f8,f9,f10,f15,f16,f17,f18,"
             "f20,f21,f23,f100")
EM_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"


def _em_num(v, scale=1.0):
    try:
        if v in (None, "-", "", "--"):
            return None
        return float(v) / scale
    except Exception:
        return None


def _em_limit_prices(code, name, prev_close):
    if prev_close in (None, 0):
        return None, None
    # ST 5%，创业板/科创板 20%，北交所 30%，其余 10%
    from .indicators import limit_pct
    lim = limit_pct(code, name or "")
    return (round(float(prev_close) * (1 + lim / 100.0), 2),
            round(float(prev_close) * (1 - lim / 100.0), 2))


def fetch_snapshot_em(codes=None):
    """东财全 A 快照（主源）。返回字段与腾讯快照一致；失败抛异常。

    clist 接口价格/涨跌幅/换手等为 ×100 定点数；成交量单位为手、成交额为元、
    市值为元，这里统一换算为「亿元」，与本地 snapshot 口径一致。
    """
    want = set(codes) if codes else None
    out = []
    seen = set()
    page = 1
    while page <= 80:
        params = {
            "pn": page, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2,
            "fid": "f3", "fs": EM_FS, "fields": EM_FIELDS,
        }
        r = _get(EM_SNAPSHOT_URL, params=params, headers=TX_HEADERS, retries=2)
        data = (r.json() or {}).get("data") or {}
        diff = data.get("diff") or []
        if isinstance(diff, dict):
            diff = list(diff.values())
        if not diff:
            break
        for it in diff:
            code = str(it.get("f12") or "").zfill(6)
            if want is not None and code not in want:
                continue
            if code in seen:
                continue
            seen.add(code)
            name = str(it.get("f14") or "").strip()
            prev_close = _em_num(it.get("f18"), 100.0)
            limit_up, limit_down = _em_limit_prices(code, name, prev_close)
            out.append({
                "code": code,
                "name": name,
                "price": _em_num(it.get("f2"), 100.0),
                "prev_close": prev_close,
                "open": _em_num(it.get("f17"), 100.0),
                "change": _em_num(it.get("f4"), 100.0),
                "pct_chg": _em_num(it.get("f3"), 100.0),
                "high": _em_num(it.get("f15"), 100.0),
                "low": _em_num(it.get("f16"), 100.0),
                "volume": _em_num(it.get("f5")),
                "amount": _em_num(it.get("f6")),
                "turnover": _em_num(it.get("f8"), 100.0),
                "pe": _em_num(it.get("f9"), 100.0),
                "amplitude": _em_num(it.get("f7"), 100.0),
                "circ_mv": _em_num(it.get("f21"), 1e8),
                "total_mv": _em_num(it.get("f20"), 1e8),
                "pb": _em_num(it.get("f23"), 100.0),
                "volume_ratio": _em_num(it.get("f10"), 100.0),
                "limit_up": limit_up,
                "limit_down": limit_down,
                "industry": str(it.get("f100") or "").strip() or None,
                "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            })
        total = int(data.get("total") or 0)
        if total and page * 100 >= total:
            break
        page += 1
    if not out:
        raise RuntimeError("eastmoney snapshot empty")
    return out


# ---------------------------------------------------------------- 日线
def _kline_tencent(code, bars, start_date):
    if _tx_blocked():
        raise RuntimeError("tencent cooldown")
    mk = "sh" if code.startswith(("6", "9")) else "sz"
    if start_date:
        start = start_date
    else:
        start = (datetime.now() - timedelta(days=int(bars * 1.6) + 40)).strftime("%Y-%m-%d")
    end = datetime.now().strftime("%Y-%m-%d")
    url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s%s,day,%s,%s,%d,qfq"
           % (mk, code, start, end, bars))
    try:
        r = _get(url, retries=1)
    except Exception as e:
        if "501" in str(e) or "429" in str(e):
            _TX_BLOCK["until"] = time.time() + 600
        raise
    data = r.json().get("data", {}).get("%s%s" % (mk, code), {})
    rows = data.get("qfqday") or data.get("day") or []
    recs = []
    for it in rows:
        if len(it) < 6:
            continue
        recs.append({"date": it[0], "open": _f(it[1]), "close": _f(it[2]),
                     "high": _f(it[3]), "low": _f(it[4]), "volume": _f(it[5])})
    return pd.DataFrame(recs)


def _kline_sina(code, bars, start_date):
    ak = _ak()
    sym = ("sh" if code.startswith(("6", "9")) else "sz") + code
    df = ak.stock_zh_a_daily(symbol=sym, adjust="qfq")
    if df is None or len(df) == 0:
        return pd.DataFrame()
    df = df.rename(columns={"date": "date"})
    df["date"] = df["date"].astype(str)
    out = df[["date", "open", "high", "low", "close", "volume"]].copy()
    out["volume"] = pd.to_numeric(out["volume"], errors="coerce") / 100.0  # 股 → 手
    return out.tail(int(bars))


def _kline_em(code, bars, start_date):
    ak = _ak()
    start = (start_date or (datetime.now() - timedelta(days=int(bars * 1.6) + 40)).strftime("%Y%m%d"))
    start = start.replace("-", "")
    end = datetime.now().strftime("%Y%m%d")
    period = "daily"
    df = ak.stock_zh_a_hist(symbol=code, period=period, start_date=start, end_date=end, adjust="qfq")
    if df is None or len(df) == 0:
        return pd.DataFrame()
    df = df.rename(columns={"日期": "date", "开盘": "open", "收盘": "close",
                            "最高": "high", "最低": "low", "成交量": "volume"})
    df["date"] = df["date"].astype(str)
    out = df[["date", "open", "high", "low", "close", "volume"]].copy()
    return out.tail(int(bars))


def fetch_kline(code, bars=760, start_date=None):
    """前复权日线，多源容错：腾讯 → 新浪 → 东财。返回 DataFrame(date, open, high, low, close, volume)。"""
    df = pd.DataFrame()
    errors = []
    for name, fn in (("tencent", _kline_tencent), ("sina", _kline_sina), ("em", _kline_em)):
        try:
            df = fn(code, bars, start_date)
            if df is not None and len(df) > 0:
                break
        except Exception as e:
            errors.append("%s:%s" % (name, str(e)[:60]))
            df = pd.DataFrame()
        time.sleep(0.05)
    if df is None or len(df) == 0:
        raise RuntimeError("all sources failed " + " | ".join(errors))
    df = df.dropna(subset=["open", "high", "low", "close"]).sort_values("date").reset_index(drop=True)
    df["open"] = pd.to_numeric(df["open"], errors="coerce")
    df["high"] = pd.to_numeric(df["high"], errors="coerce")
    df["low"] = pd.to_numeric(df["low"], errors="coerce")
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0)
    df["amount"] = df["close"] * df["volume"] * 100
    return df


# ---------------------------------------------------------------- 财务（东财）
def fetch_yjbb(period):
    """业绩报表（累计口径）。返回 DataFrame（已重命名列）。"""
    ak = _ak()
    df = ak.stock_yjbb_em(date=period)
    if df is None or len(df) == 0:
        return pd.DataFrame()
    df = df.rename(columns={
        "股票代码": "code", "股票简称": "name", "每股收益": "eps",
        "营业总收入-营业总收入": "revenue", "营业总收入-同比增长": "revenue_yoy",
        "净利润-净利润": "net_profit", "净利润-同比增长": "profit_yoy",
        "每股净资产": "bps", "净资产收益率": "roe",
        "每股经营现金流量": "ocf_ps", "销售毛利率": "gross_margin",
        "所处行业": "industry", "最新公告日期": "announce_date",
    })
    keep = ["code", "name", "eps", "revenue", "revenue_yoy", "net_profit", "profit_yoy",
            "bps", "roe", "ocf_ps", "gross_margin", "industry", "announce_date"]
    for k in keep:
        if k not in df.columns:
            df[k] = None
    df = df[keep].copy()
    df["code"] = df["code"].astype(str).str.zfill(6)
    return df


def fetch_zcfz(period):
    ak = _ak()
    df = ak.stock_zcfz_em(date=period)
    if df is None or len(df) == 0:
        return pd.DataFrame()
    df = df.rename(columns={"股票代码": "code", "资产负债率": "debt_ratio"})
    df["code"] = df["code"].astype(str).str.zfill(6)
    return df[["code", "debt_ratio"]]


def fetch_xjll(period):
    ak = _ak()
    df = ak.stock_xjll_em(date=period)
    if df is None or len(df) == 0:
        return pd.DataFrame()
    df = df.rename(columns={"股票代码": "code",
                            "经营性现金流-现金流量净额": "ocf"})
    df["code"] = df["code"].astype(str).str.zfill(6)
    return df[["code", "ocf"]]


# ---------------------------------------------------------------- 资金（同花顺）
def _parse_cn_amount(s):
    """'1532.38万' / '-1.53亿' / '12.3' → 元。"""
    if s is None:
        return None
    s = str(s).strip().replace(",", "")
    if s in ("", "-", "--", "nan"):
        return None
    mult = 1.0
    if s.endswith("亿"):
        mult, s = 1e8, s[:-1]
    elif s.endswith("万"):
        mult, s = 1e4, s[:-1]
    try:
        return float(s) * mult
    except Exception:
        return None


def fetch_fundflow():
    """同花顺个股资金流向（全部资金口径）。返回 {code: {...}}"""
    ak = _ak()
    df = ak.stock_fund_flow_individual(symbol="即时")
    if df is None or len(df) == 0:
        return {}
    out = {}
    for _, r in df.iterrows():
        code = str(r["股票代码"]).zfill(6)
        out[code] = {
            "net_inflow": _parse_cn_amount(r.get("净额")),
            "amount": _parse_cn_amount(r.get("成交额")),
            "turnover": _parse_cn_amount(r.get("换手率")),
        }
    return out


def _pct(v):
    """'8.31%' / '-1.2%' / 2.46 → float"""
    if v is None:
        return None
    s = str(v).strip().replace("%", "")
    try:
        return float(s)
    except Exception:
        return None


def fetch_sector_fundflow(kind="industry", symbol="即时"):
    """同花顺板块资金流（行业/概念）。金额单位：亿元，全口径（流入-流出），非主力单口径。

    symbol: 即时 / 3日排行 / 5日排行 / 10日排行 / 20日排行
    返回 [{name, pct_chg, inflow, outflow, net, companies, leader, leader_pct, index_value}]
    """
    ak = _ak()
    names = (("stock_fund_flow_concept_ths", "stock_fund_flow_concept")
             if kind == "concept" else
             ("stock_fund_flow_industry_ths", "stock_fund_flow_industry"))
    df = None
    for name in names:
        fn = getattr(ak, name, None)
        if not callable(fn):
            continue
        try:
            df = fn(symbol=symbol)
            break
        except Exception as e:  # 新接口异常时继续尝试旧接口
            logger.warning("板块资金流 %s 不可用：%s", name, e)
    if df is None or len(df) == 0:
        return []
    out = []
    for _, r in df.iterrows():
        name = str(r.get("行业") or "").strip()
        if not name:
            continue
        out.append({
            "name": name,
            "pct_chg": _pct(r.get("行业-涨跌幅")) if "行业-涨跌幅" in df.columns
            else _pct(r.get("阶段涨跌幅")),
            "inflow": _f(r.get("流入资金")),
            "outflow": _f(r.get("流出资金")),
            "net": _f(r.get("净额")),
            "companies": int(r["公司家数"]) if _f(r.get("公司家数")) is not None else None,
            "leader": (str(r.get("领涨股")).strip() if r.get("领涨股") not in (None, "", "nan") else None)
            if "领涨股" in df.columns else None,
            "leader_pct": _pct(r.get("领涨股-涨跌幅")) if "领涨股-涨跌幅" in df.columns else None,
            "index_value": _f(r.get("行业指数")) or _f(r.get("指数")),
        })
    return out


# ---------------------------------------------------------------- 涨停 / 炸板 / 跌停池（东财）
def fetch_limit_pools(date):
    """东财涨停池/炸板池/跌停池（push2ex，非 push2 行情域名，本机可用）。

    返回 {"zt": [...], "zb": [...], "dt": [...]}，每项字段按池子差异略有不同。
    """
    ak = _ak()
    out = {"zt": [], "zb": [], "dt": []}
    date = str(date).replace("-", "")
    specs = (("zt", "stock_zt_pool_em"), ("zb", "stock_zt_pool_zbgc_em"),
             ("dt", "stock_zt_pool_dtgc_em"))
    for key, fname in specs:
        fn = getattr(ak, fname, None)
        if fn is None:
            continue
        try:
            df = fn(date=date)
        except Exception as e:
            logger.info("涨跌停池 %s %s 不可用：%s", key, date, e)
            continue
        if df is None or len(df) == 0:
            continue
        for _, r in df.iterrows():
            item = {
                "code": str(r.get("代码")).zfill(6),
                "name": str(r.get("名称") or "").strip(),
                "pct_chg": _f(r.get("涨跌幅")),
                "price": _f(r.get("最新价")),
                "amount": _f(r.get("成交额")),        # 元
                "turnover": _f(r.get("换手率")),
                "industry": str(r.get("所属行业") or "").strip() or None,
                "boards": int(_f(r.get("连板数")) or 0),
            }
            if key == "zt":
                item["seal_amount"] = _f(r.get("封板资金"))
                item["first_seal"] = str(r.get("首次封板时间") or "")
                item["last_seal"] = str(r.get("最后封板时间") or "")
                item["break_times"] = int(_f(r.get("炸板次数")) or 0)
                item["stat"] = str(r.get("涨停统计") or "")
            elif key == "zb":
                item["first_seal"] = str(r.get("首次封板时间") or "")
                item["break_times"] = int(_f(r.get("炸板次数")) or 0)
                item["stat"] = str(r.get("涨停统计") or "")
                item["amplitude"] = _f(r.get("振幅"))
            else:
                item["seal_amount"] = _f(r.get("封单资金"))
                item["last_seal"] = str(r.get("最后封板时间") or "")
                item["break_times"] = int(_f(r.get("开板次数")) or 0)
                item["boards"] = int(_f(r.get("连续跌停")) or 0)
            out[key].append(item)
    return out


# ---------------------------------------------------------------- 估值分位（百度）
def fetch_valuation(code, years=5):
    """近 5 年 PE(TTM)/PB 序列。返回 DataFrame(date, pe_ttm, pb)。"""
    ak = _ak()
    period = "近五年" if years >= 5 else "近三年"
    try:
        pe = ak.stock_zh_valuation_baidu(symbol=code, indicator="市盈率(TTM)", period=period)
    except Exception as e:
        logger.warning("百度PE %s 失败：%s", code, e)
        pe = None
    try:
        pb = ak.stock_zh_valuation_baidu(symbol=code, indicator="市净率", period=period)
    except Exception as e:
        logger.warning("百度PB %s 失败：%s", code, e)
        pb = None
    if pe is None or len(pe) == 0:
        return pd.DataFrame(columns=["date", "pe_ttm", "pb"])
    pe = pe.rename(columns={"date": "date", "value": "pe_ttm"})
    if pb is not None and len(pb) > 0:
        pb = pb.rename(columns={"date": "date", "value": "pb"})
        df = pd.merge(pe, pb, on="date", how="outer")
    else:
        df = pe.copy()
        df["pb"] = None
    df["date"] = df["date"].astype(str)
    return df.sort_values("date").reset_index(drop=True)


# ---------------------------------------------------------------- 风险字段
def fetch_pledge_ratio():
    """最新一期股权质押比例（东财）。返回 {code: pct}"""
    ak = _ak()
    import datetime as _dt
    year = datetime.now().year
    candidates = []
    for y in range(year, year - 3, -1):
        candidates.extend(["%d1231" % y, "%d0630" % y])
    candidates = [c for c in candidates if c <= datetime.now().strftime("%Y%m%d")]
    for q in candidates:
        try:
            df = ak.stock_gpzy_pledge_ratio_em(date=q)
            if df is not None and len(df) > 0:
                out = {}
                for _, r in df.iterrows():
                    code = str(r["股票代码"]).zfill(6)
                    out[code] = {
                        "ratio": _f(r.get("质押比例")),
                        "date": str(r.get("交易日期")),
                    }
                if len(out) > 100:
                    return out
        except Exception as e:
            logger.warning("质押比例 %s 失败：%s", q, e)
    return {}


def fetch_list_date(code):
    """东财个股信息中的上市时间（YYYY-MM-DD）；失败返回 None。"""
    ak = _ak()
    try:
        df = ak.stock_individual_info_em(symbol=code)
        if df is None or len(df) == 0:
            return None
        item = df[df["item"].astype(str).str.strip() == "上市时间"]
        if len(item) == 0:
            return None
        val = item.iloc[0]["value"]
        d = pd.to_datetime(val, errors="coerce")
        return d.strftime("%Y-%m-%d") if not pd.isna(d) else None
    except Exception as e:
        logger.info("上市日 %s 不可用：%s", code, e)
        return None


def fetch_unlock(code, months=12):
    """未来解禁队列（东财）。取不到或无记录返回空列表。"""
    ak = _ak()
    try:
        df = ak.stock_restricted_release_queue_em(symbol=code)
        if df is None or len(df) == 0:
            return []
        df = df.copy()
        df["解禁时间"] = pd.to_datetime(df["解禁时间"], errors="coerce")
        now = pd.Timestamp(datetime.now().date())
        fut = df[(df["解禁时间"].notna()) & (df["解禁时间"] >= now)].sort_values("解禁时间")
        out = []
        for _, r in fut.head(5).iterrows():
            def _num(v):
                try:
                    if v is None or pd.isna(v):
                        return None
                    return float(v)
                except Exception:
                    return None
            shares = _num(r.get("解禁数量"))
            value = _num(r.get("实际解禁数量市值"))
            ratio = _num(r.get("占总市值比例"))
            out.append({
                "date": r["解禁时间"].strftime("%Y-%m-%d"),
                "shares": round(shares / 1e8, 2) if shares is not None else None,
                "value_yi": round(value / 1e8, 2) if value is not None else None,
                "ratio_pct": round(ratio * 100, 2) if ratio is not None else None,
                "type": r.get("限售股类型"),
            })
        return out
    except Exception as e:
        logger.info("解禁 %s 不可用：%s", code, e)
        return []


def fetch_goodwill(code):
    """商誉（东财资产负债表）。取不到返回 None。"""
    ak = _ak()
    try:
        df = ak.stock_balance_sheet_by_report_em(symbol=("SH" if code.startswith("6") else "SZ") + code)
        if df is None or len(df) == 0:
            return None
        col = [c for c in df.columns if "GOODWILL" in c.upper() or "商誉" in c]
        if not col:
            return None
        ser = pd.to_numeric(df[col[0]], errors="coerce").dropna()
        return float(ser.iloc[0]) if len(ser) else None
    except Exception as e:
        logger.info("商誉 %s 不可用：%s", code, e)
        return None


# ---------------------------------------------------------------- 交易日历
def fetch_trade_dates():
    ak = _ak()
    candidates = ("calendar_trade_date_hist_sina", "tool_trade_date_hist_sina")
    for name in candidates:
        fn = getattr(ak, name, None)
        if not callable(fn):
            continue
        try:
            df = fn()
        except Exception as e:  # 新接口异常时继续尝试旧接口
            logger.error("交易日历 %s 获取失败：%s", name, e)
            continue
        if df is not None and "trade_date" in getattr(df, "columns", []):
            return [str(d) for d in df["trade_date"].tolist()]
        logger.error("交易日历 %s 返回列异常：%s", name,
                     getattr(df, "columns", None))
    return []
