#!/usr/bin/env python3
"""自测用 mock 服务（非产品后端），按契约 v1.2 的 11 个路由与包络返回。

用途：后端 v1.1 包未就绪时，供前端联调/截图。只读 fixtures + 最小配置占位，
      不实现选股、方向计算或发布逻辑，不连数据库，不属于交付功能。

启动：
    python3 dev/mock_server.py 8765
    # 打开 http://127.0.0.1:8765/#push
可选：
    python3 dev/mock_server.py 8766 --fixtures /path/to/messages.json
"""
import argparse
import json
import mimetypes
import re
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
FIXTURES = Path(__file__).with_name("fixtures") / "push_messages.json"

LOCK = threading.Lock()
MESSAGES = []

CONFIG = {
    "enabled": True,
    "slots": {"premarket_generate": "07:50", "postmarket_draft": "15:45", "postmarket_publish": "16:10"},
    "rate_limit_sec": 10,
    "fundflow_enabled": True,
    "retention_days": 365,
    "late_window_min": {"premarket": 30, "postmarket": 60},
}
SCHEDULER = {
    "enabled": True, "today": "2026-12-17", "trading_day": True,
    "slots": [
        {"slot": "premarket_generate", "kind": "premarket", "at": "07:50",
         "action": "generate_publish", "state": "done", "state_at": "2026-12-18 07:50:12",
         "error": None, "late": False, "retry_at": None},
        {"slot": "postmarket_draft", "kind": "postmarket", "at": "15:45",
         "action": "scan_generate_draft", "state": "pending", "state_at": None,
         "error": None, "late": False, "retry_at": None},
        {"slot": "postmarket_publish", "kind": "postmarket", "at": "16:10",
         "action": "publish", "state": "pending", "state_at": None,
         "error": None, "late": False, "retry_at": None},
    ],
    "next_run": "2026-12-18 07:50",
    "config": CONFIG,
}


def load_fixtures(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def now_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def unread_count():
    return sum(1 for m in MESSAGES if m.get("status") == "published" and not m.get("read_at"))


def sort_key(m):
    return (m.get("trade_date") or "", int(m["id"]))


def find_message(mid):
    return next((x for x in MESSAGES if str(x["id"]) == str(mid)), None)


def list_item(m):
    p = m.get("payload") or {}
    headline = next((s for s in (p.get("sections") or []) if s.get("type") == "headline"), {}) or {}
    data = p.get("data") or {}
    dirs = next((s for s in (p.get("sections") or []) if s.get("type") == "directions"), {}) or {}
    notices = [s for s in (p.get("sections") or []) if s.get("type") == "notice"]
    kind = m.get("kind")
    return {
        "id": m["id"],
        "trade_date": m.get("trade_date"),
        "kind": kind,
        "status": m.get("status"),
        "title": m.get("title") or headline.get("title") or ("盘前选股" if kind == "premarket" else "盘后选股"),
        "summary": m.get("summary") if m.get("summary") is not None else headline.get("text"),
        "read_at": m.get("read_at"),
        "unread": m.get("status") == "published" and not m.get("read_at"),
        "published_at": m.get("published_at"),
        "generated_at": m.get("generated_at"),
        "late": bool(m.get("late")),
        "version": m.get("version", 1),
        "notice_code": m.get("notice_code") or (notices[0].get("code") if notices else None),
        "degraded": m.get("degraded") or data.get("degraded") or [],
        "direction_count": dirs.get("count"),
    }


def message_detail(m):
    return {
        "id": m["id"],
        "trade_date": m.get("trade_date"),
        "kind": m.get("kind"),
        "status": m.get("status"),
        "schema_version": (m.get("payload") or {}).get("schema_version") or m.get("schema_version"),
        "content_hash": m.get("content_hash") or "mock-hash",
        "late": bool(m.get("late")),
        "version": m.get("version", 1),
        "source": "mock",
        "error": m.get("error"),
        "notice_code": list_item(m)["notice_code"],
        "degraded": list_item(m)["degraded"],
        "generated_at": m.get("generated_at"),
        "published_at": m.get("published_at"),
        "republished_at": m.get("republished_at"),
        "read_at": m.get("read_at"),
        "changed": False,
        "text": m.get("text") or "",
        "payload": m.get("payload"),
    }


# ---- 其余页面所需最小占位（仅为顶部卡片所在页面可截图，不是产品逻辑） ----
STATUS = {
    "data_date": "2026-12-17",
    "counts": {"stocks": 5223, "snapshot": 5218},
    "sources": ["自测 mock（非真实数据）"],
    "last_scan_at": "2026-12-17 15:33:08", "last_scan_date": "2026-12-17",
}
CONDITIONS = {"conditions": [], "defaults": {}, "strategies": []}
TACTICS = {"tactics": [], "books": [], "stats": {"rules_total": 0, "yes": 0, "partial": 0, "no": 0, "auto_tactics": 0},
           "selection": {"ids": []}, "manual_hints": []}
STRATEGIES = [
    {"id": "s1", "name": "龙头中位介入"},
    {"id": "s2", "name": "龙头回踏博弈"},
    {"id": "s3", "name": "双响炮"},
]
MARKET_SENTIMENT = {
    "date": "2026-12-17", "prev_date": "2026-12-16",
    "snapshot_at": "2026-12-17 15:30:00", "fundflow_at": "2026-12-17 15:36:00",
    "rating": "修复", "advice": "情绪小幅回暖，连板高度 4 板，成交额仍偏低，宜均衡不追高。",
    "rating_rules": "自测 mock：涨跌家数、涨停家数、连板高度、成交额综合。",
    "caliber": "自测 mock 数据，仅用于前端渲染验证。", "net_inflow_yi": -18.6,
    "indices": [
        {"name": "上证指数", "price": 3382.14, "pct_chg": 0.42},
        {"name": "深证成指", "price": 10866.52, "pct_chg": 0.68},
        {"name": "创业板指", "price": 2204.31, "pct_chg": 0.91},
    ],
    "breadth": {"up": 2864, "down": 2110, "up_ratio": 54.8, "amount_yi": 11240},
    "limits": {
        "zt": 58, "dt": 9, "zb": 14, "break_rate": 19.4, "max_board": 4, "seal_yi": 86.3,
        "stat_time": "2026-12-17 15:30:00", "board_dist": {"1": 38, "2": 12, "3": 5, "4+": 3},
        "breakdown": {
            "zt": {"pool": 56, "snapshot": 58, "pool_only": 2, "total": 58, "st": 3, "not_in_pool": 2},
            "dt": {"pool": 7, "snapshot": 9, "st": 2},
            "zb": {"pool": 12, "snapshot": 14, "total": 14},
        },
        "method": "自测 mock 口径说明。",
    },
    "review": {
        "yesterday_zt_count": 52, "yesterday_zt_avg_pct": 1.86, "yesterday_zt_red_rate": 61.5,
        "promote_rate": 43.2,
        "yesterday_zt": [
            {"code": "603501", "name": "韦尔股份", "boards": 2, "today_pct": 10.0, "promoted": True},
            {"code": "601689", "name": "拓普集团", "boards": 1, "today_pct": -1.24, "promoted": False},
        ],
        "yesterday_signals": [{"strategy": "s1", "count": 4, "avg_pct": 1.62, "win_rate": 50.0}],
    },
}
MARKET_BOARDS = {
    "as_of": "2026-12-17", "caliber": "自测 mock 数据。",
    "boards": [
        {"name": "半导体", "pct_chg": 3.82, "pct_5d": 7.21, "pct_10d": 9.84, "streak": 3,
         "up": 96, "down": 22, "limit_up": 4, "amount_yi": 826.4, "net_yi": 12.5,
         "leader": {"code": "603501", "name": "韦尔股份", "pct_chg": 10.0}},
        {"name": "汽车零部件", "pct_chg": 2.15, "pct_5d": 4.02, "pct_10d": 6.11, "streak": 2,
         "up": 118, "down": 54, "limit_up": 4, "amount_yi": 412.7, "net_yi": -3.2,
         "leader": {"code": "601689", "name": "拓普集团", "pct_chg": 10.01}},
        {"name": "电池", "pct_chg": 2.60, "pct_5d": 5.31, "pct_10d": 4.72, "streak": 1,
         "up": 58, "down": 31, "limit_up": 3, "amount_yi": 355.1, "net_yi": -3.2,
         "leader": {"code": "300750", "name": "宁德时代", "pct_chg": 9.99}},
    ],
}
FUNDFLOW = {
    "updated": "2026-12-17 15:36:00", "caliber": "自测 mock 数据。",
    "rows": [
        {"name": "半导体", "pct_chg": 3.82, "net": 12.5, "inflow": 86.2, "outflow": 73.7,
         "companies": 118, "leader": "韦尔股份", "leader_pct": 10.0, "consistency": "同向"},
        {"name": "汽车零部件", "pct_chg": 2.15, "net": -3.2, "inflow": 41.6, "outflow": 44.8,
         "companies": 172, "leader": "拓普集团", "leader_pct": 10.01, "consistency": "背离"},
    ],
    "inflow_top": [{"name": "半导体", "net": 12.5}],
    "outflow_top": [{"name": "汽车零部件", "net": -3.2}],
}
SIGNALS = {
    "dates": ["2026-12-17"], "date": "2026-12-17", "scanned_at": "2026-12-17 15:33:08",
    "items": [{
        "code": "603501", "name": "韦尔股份", "sources": ["超短之王"], "strategies": [{"id": "s1"}],
        "buy_ref": 126.5, "take_profit": 142.5, "stop_loss": 121.8, "score": 86,
        "reasons": ["放量突破平台", "均线多头排列"],
        "exec": {"level": "ok", "detail": "收盘在买点区间内", "close": 128.6, "buy_gap_pct": 1.66,
                 "amount_yi": 18.4, "next_date": None},
    }],
}
PORTFOLIO_RULES = [
    {"type": "跌破 3 日线", "level": "warn", "action": "止盈/减仓", "caliber": "收盘价 < MA3"},
    {"type": "振幅超 10%", "level": "warn", "action": "止盈/降波动", "caliber": "当日振幅 ≥ 10%（快照）"},
    {"type": "跌破 21 日线", "level": "alert", "action": "止损", "caliber": "收盘价 < MA21"},
    {"type": "跌破涨停日低点", "level": "alert", "action": "止损", "caliber": "收盘价 < 最近一次涨停日最低价"},
]
# 持仓 v2 mock（契约 v2.1 §5）：内存态，覆盖 多笔 / 单笔 / 自选 / 只填成本 / 无价 五种分支
MOCK_TODAY = "2026-12-18"
STOCK_NAMES = {
    "600519": "贵州茅台", "000063": "中兴通讯", "300750": "宁德时代",
    "603501": "韦尔股份", "002049": "紫光国微", "601689": "拓普集团",
}
PORTFOLIO_SEQ = {"item": 10, "lot": 100}
PORTFOLIO_ITEMS = [
    # 多笔：加权成本 1508.00，止盈已到价
    {"id": 3, "code": "600519", "name": "贵州茅台", "note": "底仓",
     "tp": 1512.0, "sl": 1400.0, "price": 1512.0, "pct_chg": 0.8, "live": True,
     "ma3": 1494.2, "ma21": 1470.5, "limit_day": "2026-12-05", "limit_low": 1450.0,
     "data_date": "2026-12-17", "amplitude": 2.1, "error": None,
     "lots": [{"id": 11, "buy_date": "2026-11-02", "price": 1500.0, "shares": 60},
              {"id": 12, "buy_date": "2026-12-01", "price": 1520.0, "shares": 40}],
     "triggers": [{"type": "跌破 3 日线", "level": "warn", "action": "止盈/减仓",
                   "detail": "现价 1512.00 < MA3 1494.20"}]},
    # 单笔
    {"id": 4, "code": "000063", "name": "中兴通讯", "note": "低吸",
     "tp": 30.0, "sl": 26.5, "price": 27.51, "pct_chg": -0.53, "live": True,
     "ma3": 27.8, "ma21": 27.2, "limit_day": None, "limit_low": None,
     "data_date": "2026-12-17", "amplitude": 1.4, "error": None,
     "lots": [{"id": 13, "buy_date": "2026-12-10", "price": 26.0, "shares": 5000}],
     "triggers": []},
    # 只填成本（无股数）：pnl_amount / position_value 为 null
    {"id": 5, "code": "603501", "name": "韦尔股份", "note": "",
     "tp": None, "sl": None, "price": 128.6, "pct_chg": 10.0, "live": True,
     "ma3": 122.0, "ma21": 118.4, "limit_day": "2026-12-17", "limit_low": 121.8,
     "data_date": "2026-12-17", "amplitude": 9.2, "error": None,
     "lots": [{"id": 14, "buy_date": None, "price": 120.0, "shares": None}],
     "triggers": []},
    # 自选（无 lot）
    {"id": 6, "code": "300750", "name": "宁德时代", "note": "观察",
     "tp": None, "sl": None, "price": 245.6, "pct_chg": -1.2, "live": True,
     "ma3": 248.0, "ma21": 240.1, "limit_day": None, "limit_low": None,
     "data_date": "2026-12-17", "amplitude": 2.6, "error": None,
     "lots": [], "triggers": []},
    # 无快照无日线：price/pnl 全 null
    {"id": 7, "code": "002049", "name": "紫光国微", "note": "",
     "tp": None, "sl": None, "price": None, "pct_chg": None, "live": False,
     "ma3": None, "ma21": None, "limit_day": None, "limit_low": None,
     "data_date": None, "amplitude": None, "error": "无快照与日线数据",
     "lots": [{"id": 15, "buy_date": "2026-11-20", "price": 95.0, "shares": 200}],
     "triggers": []},
]


class PortfolioError(Exception):
    def __init__(self, status, code, detail, field=None):
        self.status, self.code, self.detail, self.field = status, code, detail, field


def _pnum(v, field, allow_empty=True):
    """成本价：>0、≤2 位小数（契约 §5.6 INVALID_COST）。"""
    if v is None or v == "":
        if allow_empty:
            return None
        raise PortfolioError(400, "INVALID_COST", "成本价需大于 0，最多 2 位小数", field)
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise PortfolioError(400, "INVALID_COST", "成本价需大于 0，最多 2 位小数", field)
    if n <= 0:
        raise PortfolioError(400, "INVALID_COST", "成本价需大于 0，最多 2 位小数", field)
    if abs(n * 100 - round(n * 100)) > 1e-6:
        raise PortfolioError(400, "INVALID_COST", "成本价需大于 0，最多 2 位小数", field)
    return round(n, 2)


def _pshares(v, field="shares"):
    if v is None or v == "":
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise PortfolioError(400, "INVALID_SHARES", "股数需为正整数", field)
    if n <= 0 or abs(n - round(n)) > 1e-9:
        raise PortfolioError(400, "INVALID_SHARES", "股数需为正整数", field)
    return int(round(n))


def _pdate(v, field="buy_date"):
    if v is None or v == "":
        return None
    s = str(v)
    try:
        d = datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        raise PortfolioError(400, "INVALID_DATE", "买入日期不合法，且不能晚于今天", field)
    if d > datetime.strptime(MOCK_TODAY, "%Y-%m-%d").date():
        raise PortfolioError(400, "INVALID_DATE", "买入日期不合法，且不能晚于今天", field)
    return s


def _pnote(v):
    if v is None or v == "":
        return None
    s = str(v).strip()
    if len(s) > 50:
        raise PortfolioError(400, "INVALID_NOTE", "备注最多 50 字", "note")
    return s


def _derive(x):
    """按契约 §7.2–7.7 汇总一只标的。"""
    lots = x.get("lots") or []
    paired = [l for l in lots if (l.get("price") or 0) > 0 and (l.get("shares") or 0) > 0]
    priced = [l for l in lots if (l.get("price") or 0) > 0]
    shares_total = sum(l["shares"] for l in lots if (l.get("shares") or 0) > 0) or None
    shares_paired = sum(l["shares"] for l in paired) or None
    cost_basis = round(sum(l["price"] * l["shares"] for l in paired), 2) if paired else None
    if paired:
        avg_cost = round(cost_basis / shares_paired, 2)
    elif len(priced) == 1 and shares_total is None:
        avg_cost = round(priced[0]["price"], 2)
    else:
        avg_cost = None
    price = x.get("price")
    position_value = round(price * shares_total, 2) if (price and shares_total) else None
    pnl_amount = round(price * shares_paired - cost_basis, 2) if (price and paired) else None
    pnl_pct = round((price / avg_cost - 1) * 100, 2) if (price and avg_cost) else None
    pnl_partial = bool(shares_paired is not None and shares_total is not None
                       and shares_paired < shares_total)
    dates = [l["buy_date"] for l in lots if l.get("buy_date")]
    first_buy_date = min(dates) if dates else None
    hold_days = ((datetime.strptime(MOCK_TODAY, "%Y-%m-%d").date()
                  - datetime.strptime(first_buy_date, "%Y-%m-%d").date()).days
                 if first_buy_date else None)
    kind = "hold" if lots else "watch"
    hit_tp = bool(kind == "hold" and price and x.get("tp") and price >= x["tp"])
    hit_sl = bool(kind == "hold" and price and x.get("sl") and price <= x["sl"])
    return {
        "id": x["id"], "code": x["code"], "name": x["name"], "kind": kind,
        "note": x.get("note") or None,
        "cost": avg_cost, "avg_cost": avg_cost,
        "shares": shares_total, "cost_basis": cost_basis,
        "position_value": position_value, "pnl_amount": pnl_amount, "pnl_pct": pnl_pct,
        "pnl_partial": pnl_partial, "weight_pct": None,
        "lot_count": len(lots), "first_buy_date": first_buy_date, "hold_days": hold_days,
        "hold_days_partial": any(not l.get("buy_date") for l in lots),
        "take_profit_price": x.get("tp"), "stop_loss_price": x.get("sl"),
        "hit_take_profit": hit_tp, "hit_stop_loss": hit_sl,
        "target_state": ("stop_loss" if hit_sl else ("take_profit" if hit_tp else None)),
        "price": price,
        "price_source": ("snapshot" if price else None),
        "price_time": ("%s 14:52:00" % MOCK_TODAY) if price else None,
        "data_date": x.get("data_date"), "pct_chg": x.get("pct_chg"),
        "amplitude": x.get("amplitude"), "live": bool(x.get("live")),
        "ma3": x.get("ma3"), "ma21": x.get("ma21"),
        "limit_day": x.get("limit_day"), "limit_low": x.get("limit_low"),
        "triggers": x.get("triggers") or [], "lots": [
            {"id": l["id"], "buy_date": l.get("buy_date"), "price": l.get("price"),
             "shares": l.get("shares"), "created_at": "2026-12-01 10:00:00",
             "updated_at": "2026-12-01 10:00:00"} for l in sorted(lots, key=lambda a: a["id"])
        ],
        "error": x.get("error"),
    }


def _totals(items):
    mvs = [i["position_value"] for i in items if i["position_value"]]
    mv = round(sum(mvs), 2)
    cbs = [i["cost_basis"] for i in items if i["cost_basis"]]
    cb = round(sum(cbs), 2) if cbs else None
    pnls = [i["pnl_amount"] for i in items if i["pnl_amount"] is not None]
    pnl = round(sum(pnls), 2) if pnls else None
    return {
        "market_value": mv or None, "cost_basis": cb, "pnl_amount": pnl,
        "pnl_pct": round(pnl / cb * 100, 2) if (pnl is not None and cb) else None,
        "weight_basis": "market_value", "covered_items": len(mvs),
    }


def _portfolio_response():
    items = [_derive(x) for x in PORTFOLIO_ITEMS]
    t = _totals(items)
    for it in items:
        it["weight_pct"] = (round(it["position_value"] / t["market_value"] * 100, 2)
                            if (it["position_value"] and t["market_value"]) else None)
    items.sort(key=lambda i: (-len(i["triggers"]), i["code"]))
    return {
        "items": items,
        "alerts": sum(len(i["triggers"]) for i in items),
        "holds": sum(1 for i in items if i["kind"] == "hold"),
        "watches": sum(1 for i in items if i["kind"] == "watch"),
        "portfolio_total": t,
        "price_times": {"snapshot": "%s 14:52:00" % MOCK_TODAY, "daily": "2026-12-17"},
        "rules": PORTFOLIO_RULES, "as_of": "2026-12-17",
        "caliber": "自测 mock：多笔买入按股数加权计算成本价；仓位占比分母为组合总市值；"
                   "止盈止损为标的级，只做标记不发委托。",
    }


def _find_item(pid):
    return next((x for x in PORTFOLIO_ITEMS if str(x["id"]) == str(pid)), None)


def _payload(pid):
    resp = _portfolio_response()
    item = next(i for i in resp["items"] if str(i["id"]) == str(pid))
    return {"ok": True, "item": item, "totals": resp["portfolio_total"]}

SCHEDULE = {"installed": False, "in_app": {"enabled": False}, "log": "dev mock", "plist": "dev mock"}


class Handler(BaseHTTPRequestHandler):
    server_version = "AshareMock/1.2"

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def fail(self, code, detail, err_code):
        self.send_json({"detail": detail, "code": err_code}, code)

    def send_file(self, path):
        if not path.exists() or not path.is_file():
            self.send_json({"detail": "not found", "code": "NOT_FOUND"}, 404)
            return
        body = path.read_bytes()
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            return {}

    def do_GET(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        qs = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self.send_file(WEB / "index.html")
            return
        if path.startswith("/static/"):
            target = (WEB / path[len("/static/"):]).resolve()
            if WEB.resolve() not in target.parents:
                self.fail(403, "forbidden", "FORBIDDEN")
                return
            self.send_file(target)
            return

        if path == "/api/push/messages":
            kind = qs.get("kind", [None])[0]
            status = qs.get("status", [None])[0]
            unread_only = qs.get("unread_only", ["0"])[0] in ("1", "true")
            try:
                page = max(1, int(qs.get("page", ["1"])[0]))
                page_size = int(qs.get("page_size", [qs.get("limit", ["20"])[0]])[0])
            except ValueError:
                self.fail(400, "分页参数非法", "INVALID_PARAM")
                return
            page_size = min(100, max(1, page_size))
            with LOCK:
                rows = list(MESSAGES)
                if kind:
                    rows = [m for m in rows if m.get("kind") == kind]
                if status:
                    rows = [m for m in rows if m.get("status") == status]
                if unread_only:
                    rows = [m for m in rows if m.get("status") == "published" and not m.get("read_at")]
                rows.sort(key=sort_key, reverse=True)
                total = len(rows)
                start = (page - 1) * page_size
                items = [list_item(m) for m in rows[start:start + page_size]]
                self.send_json({"ok": True, "items": items, "total": total,
                                "page": page, "page_size": page_size, "unread": unread_count()})
            return

        if path == "/api/push/latest":
            kind = qs.get("kind", [None])[0]
            with LOCK:
                rows = [m for m in MESSAGES if not kind or m.get("kind") == kind]
                rows.sort(key=sort_key, reverse=True)
                if not rows:
                    self.fail(404, "暂无推送", "NOT_FOUND")
                    return
                self.send_json({"ok": True, "message": message_detail(rows[0])})
            return

        if path == "/api/push/unread-count":
            with LOCK:
                self.send_json({"ok": True, "unread": unread_count()})
            return

        m = re.match(r"^/api/push/messages/([^/]+)$", path)
        if m:
            with LOCK:
                msg = find_message(m.group(1))
                if not msg:
                    self.fail(404, "推送不存在", "NOT_FOUND")
                    return
                self.send_json({"ok": True, "message": message_detail(msg)})
            return

        if path == "/api/push/config":
            self.send_json({"ok": True, "config": CONFIG, "scheduler": SCHEDULER})
            return

        if path == "/api/portfolio":
            self.send_json(_portfolio_response())
            return

        stubs = {
            "/api/status": STATUS,
            "/api/conditions": CONDITIONS,
            "/api/tactics": TACTICS,
            "/api/strategies": STRATEGIES,
            "/api/market/sentiment": MARKET_SENTIMENT,
            "/api/market/boards": MARKET_BOARDS,
            "/api/market/fundflow": FUNDFLOW,
            "/api/signals": SIGNALS,
            "/api/schedule": SCHEDULE,
            "/api/industries": {"industries": []},
        }
        if path in stubs:
            self.send_json(stubs[path])
            return
        if path.startswith("/api/market/boards/"):
            name = path[len("/api/market/boards/"):]
            self.send_json({
                "as_of": "2026-12-17", "caliber": "自测 mock 数据。",
                "board": {"name": name, "count": 2, "pct_chg": 3.82, "pct_5d": 7.21,
                          "pct_10d": 9.84, "streak": 3, "net_yi": 12.5},
                "members": [
                    {"code": "603501", "name": "韦尔股份", "price": 128.6, "pct_chg": 10.0,
                     "amount_yi": 18.4, "net_yi": 6.1, "turnover": 8.4, "is_limit_up": True},
                    {"code": "002049", "name": "紫光国微", "price": 96.15, "pct_chg": 9.98,
                     "amount_yi": 12.2, "net_yi": 2.8, "turnover": 5.1, "is_limit_up": True},
                ],
            })
            return

        self.fail(404, "mock 未提供该接口：" + path, "NOT_FOUND")

    def do_POST(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        body = self.read_body()

        m = re.match(r"^/api/portfolio/(\d+)/lots$", path)
        if m:
            self.portfolio_add_lot(int(m.group(1)), body)
            return
        if path == "/api/portfolio":
            self.portfolio_create(body)
            return

        m = re.match(r"^/api/push/messages/([^/]+)/read$", path)
        if m:
            with LOCK:
                msg = find_message(m.group(1))
                if not msg:
                    self.fail(404, "推送不存在", "NOT_FOUND")
                    return
                if msg.get("status") != "published":
                    self.fail(409, "草稿或失败消息不可标记已读", "STATE_CONFLICT")
                    return
                if not msg.get("read_at"):
                    msg["read_at"] = now_text()
                self.send_json({"ok": True, "unread": unread_count(), "read_at": msg["read_at"]})
            return

        if path == "/api/push/read-all":
            with LOCK:
                stamp = now_text()
                updated = 0
                for msg in MESSAGES:
                    if msg.get("status") == "published" and not msg.get("read_at"):
                        msg["read_at"] = stamp
                        updated += 1
                self.send_json({"ok": True, "unread": 0, "updated": updated})
            return

        m = re.match(r"^/api/push/messages/([^/]+)/(publish|retry)$", path)
        if m:
            with LOCK:
                msg = find_message(m.group(1))
                if not msg:
                    self.fail(404, "推送不存在", "NOT_FOUND")
                    return
                self.send_json({"ok": True, "message": message_detail(msg)})
            return

        if path == "/api/push/generate":
            with LOCK:
                rows = [x for x in MESSAGES if x.get("kind") == body.get("kind")]
                rows.sort(key=sort_key, reverse=True)
                if not rows:
                    self.fail(404, "暂无该类推送", "NOT_FOUND")
                    return
                self.send_json({"ok": True, "message": message_detail(rows[0])})
            return

        self.fail(404, "mock 未提供该接口：" + path, "NOT_FOUND")

    def do_PUT(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        body = self.read_body()
        if path == "/api/push/config":
            for k, v in body.items():
                if k in ("enabled", "rate_limit_sec", "fundflow_enabled", "retention_days", "slots", "late_window_min"):
                    CONFIG[k] = v
            SCHEDULER["config"] = CONFIG
            self.send_json({"ok": True, "config": CONFIG, "scheduler": SCHEDULER})
            return
        self.fail(404, "mock 未提供该接口：" + path, "NOT_FOUND")

    # ---------- 持仓 v2（契约 v2.1 §5 / §14） ----------
    def portfolio_create(self, body):
        code = str(body.get("code") or "").strip()
        if not re.fullmatch(r"\d{6}", code):
            self.fail(400, "请输入 6 位股票代码", "INVALID_CODE")
            return
        if code not in STOCK_NAMES:
            self.fail(400, "股票池中没有该代码，请先刷新行情", "STOCK_NOT_FOUND")
            return
        if any(x["code"] == code for x in PORTFOLIO_ITEMS):
            self.fail(409, "该股票已在列表中，请点该行「编辑」修改", "PORTFOLIO_EXISTS")
            return
        try:
            cost = _pnum(body.get("cost"), "cost")
            shares = _pshares(body.get("shares"))
            note = _pnote(body.get("note"))
            buy_date = _pdate(body.get("buy_date"))
            tp = _pnum(body.get("take_profit_price"), "take_profit_price")
            sl = _pnum(body.get("stop_loss_price"), "stop_loss_price")
            if tp is not None and sl is not None and tp <= sl:
                raise PortfolioError(400, "INVALID_TARGET", "止盈价需大于止损价", "take_profit_price")
        except PortfolioError as e:
            self.fail(e.status, e.detail, e.code)
            return
        PORTFOLIO_SEQ["item"] += 1
        pid = PORTFOLIO_SEQ["item"]
        lots = []
        if cost is not None or shares is not None:
            PORTFOLIO_SEQ["lot"] += 1
            lots.append({"id": PORTFOLIO_SEQ["lot"], "buy_date": buy_date,
                         "price": cost, "shares": shares})
        PORTFOLIO_ITEMS.append({
            "id": pid, "code": code, "name": STOCK_NAMES[code], "note": note or "",
            "tp": tp, "sl": sl, "price": None, "pct_chg": None, "live": False,
            "ma3": None, "ma21": None, "limit_day": None, "limit_low": None,
            "data_date": None, "amplitude": None, "error": None,
            "lots": lots, "triggers": [],
        })
        self.send_json(_payload(pid), 201)

    def portfolio_patch(self, pid, body):
        allowed = {"note", "take_profit_price", "stop_loss_price", "cost", "shares", "buy_date", "id"}
        unknown = [k for k in body if k not in allowed]
        if unknown:
            self.fail(400, "不支持的字段：" + unknown[0], "UNKNOWN_FIELD")
            return
        if not any(k in body for k in allowed - {"id"}):
            self.fail(400, "没有需要保存的字段", "EMPTY_PATCH")
            return
        x = _find_item(pid)
        if not x:
            self.fail(404, "条目不存在，可能已被移除", "PORTFOLIO_NOT_FOUND")
            return
        lots = x["lots"]
        touch_lot = any(k in body for k in ("cost", "shares", "buy_date"))
        if touch_lot and len(lots) >= 2:
            self.fail(409, "该股票有多笔买入，请展开明细逐笔修改", "PORTFOLIO_MULTI_LOT")
            return
        try:
            note = _pnote(body.get("note")) if "note" in body else x.get("note")
            tp = _pnum(body.get("take_profit_price"), "take_profit_price") \
                if "take_profit_price" in body else x.get("tp")
            sl = _pnum(body.get("stop_loss_price"), "stop_loss_price") \
                if "stop_loss_price" in body else x.get("sl")
            if tp is not None and sl is not None and tp <= sl:
                raise PortfolioError(400, "INVALID_TARGET", "止盈价需大于止损价", "take_profit_price")
            new_lot = None
            drop_lot = False
            if touch_lot:
                if not lots:
                    cost = _pnum(body.get("cost"), "cost") if "cost" in body else None
                    shares = _pshares(body.get("shares")) if "shares" in body else None
                    buy_date = _pdate(body.get("buy_date")) if "buy_date" in body else None
                    if cost is not None or shares is not None:
                        new_lot = {"buy_date": buy_date, "price": cost, "shares": shares}
                else:
                    lot = lots[0]
                    price = _pnum(body.get("cost"), "cost") if "cost" in body else lot.get("price")
                    shares = _pshares(body.get("shares")) if "shares" in body else lot.get("shares")
                    buy_date = _pdate(body.get("buy_date")) if "buy_date" in body else lot.get("buy_date")
                    if price is None and shares is None:
                        drop_lot = True
                    else:
                        new_lot = {"buy_date": buy_date, "price": price, "shares": shares,
                                   "id": lot["id"]}
        except PortfolioError as e:
            self.fail(e.status, e.detail, e.code)
            return
        # 校验全部通过后才落库，避免半截数据
        x["note"] = note or ""
        x["tp"] = tp
        x["sl"] = sl
        if drop_lot:
            lots.pop(0)
        elif new_lot is not None:
            if "id" in new_lot:
                lots[0].update(new_lot)
            else:
                PORTFOLIO_SEQ["lot"] += 1
                new_lot["id"] = PORTFOLIO_SEQ["lot"]
                lots.append(new_lot)
        self.send_json(_payload(pid))

    def portfolio_add_lot(self, pid, body):
        x = _find_item(pid)
        if not x:
            self.fail(404, "条目不存在，可能已被移除", "PORTFOLIO_NOT_FOUND")
            return
        try:
            price = _pnum(body.get("price"), "price") if "price" in body else None
            shares = _pshares(body.get("shares")) if "shares" in body else None
            buy_date = _pdate(body.get("buy_date")) if "buy_date" in body else None
        except PortfolioError as e:
            self.fail(e.status, e.detail, e.code)
            return
        if price is None and shares is None:
            self.fail(400, "每笔至少填写成本价或股数", "LOT_EMPTY")
            return
        PORTFOLIO_SEQ["lot"] += 1
        x["lots"].append({"id": PORTFOLIO_SEQ["lot"], "buy_date": buy_date,
                          "price": price, "shares": shares})
        self.send_json(_payload(pid), 201)

    def portfolio_patch_lot(self, pid, lot_id, body):
        x = _find_item(pid)
        if not x:
            self.fail(404, "条目不存在，可能已被移除", "PORTFOLIO_NOT_FOUND")
            return
        lot = next((l for l in x["lots"] if l["id"] == lot_id), None)
        if not lot:
            self.fail(404, "该笔买入记录不存在", "LOT_NOT_FOUND")
            return
        try:
            price = _pnum(body.get("price"), "price") if "price" in body else lot.get("price")
            shares = _pshares(body.get("shares")) if "shares" in body else lot.get("shares")
            buy_date = _pdate(body.get("buy_date")) if "buy_date" in body else lot.get("buy_date")
        except PortfolioError as e:
            self.fail(e.status, e.detail, e.code)
            return
        if price is None and shares is None:
            self.fail(400, "每笔至少填写成本价或股数", "LOT_EMPTY")
            return
        lot.update({"price": price, "shares": shares, "buy_date": buy_date})
        self.send_json(_payload(pid))

    def portfolio_delete_lot(self, pid, lot_id):
        x = _find_item(pid)
        if not x:
            self.fail(404, "条目不存在，可能已被移除", "PORTFOLIO_NOT_FOUND")
            return
        idx = next((i for i, l in enumerate(x["lots"]) if l["id"] == lot_id), None)
        if idx is None:
            self.fail(404, "该笔买入记录不存在", "LOT_NOT_FOUND")
            return
        x["lots"].pop(idx)
        data = _payload(pid)
        data["deleted"] = 1
        self.send_json(data)

    def portfolio_delete(self, pid):
        x = _find_item(pid)
        if not x:
            self.fail(404, "条目不存在，可能已被移除", "PORTFOLIO_NOT_FOUND")
            return
        n = len(x["lots"])
        PORTFOLIO_ITEMS.remove(x)
        self.send_json({"ok": True, "deleted_lots": n})

    def do_PATCH(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        body = self.read_body()
        m = re.match(r"^/api/portfolio/(\d+)/lots/(\d+)$", path)
        if m:
            self.portfolio_patch_lot(int(m.group(1)), int(m.group(2)), body)
            return
        m = re.match(r"^/api/portfolio/(\d+)$", path)
        if m:
            self.portfolio_patch(int(m.group(1)), body)
            return
        self.fail(404, "mock 未提供该接口：" + path, "NOT_FOUND")

    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        m = re.match(r"^/api/portfolio/(\d+)/lots/(\d+)$", path)
        if m:
            self.portfolio_delete_lot(int(m.group(1)), int(m.group(2)))
            return
        m = re.match(r"^/api/portfolio/(\d+)$", path)
        if m:
            self.portfolio_delete(int(m.group(1)))
            return
        self.fail(404, "mock 未提供该接口：" + path, "NOT_FOUND")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("port", nargs="?", type=int, default=8765)
    parser.add_argument("--fixtures", default=str(FIXTURES))
    args = parser.parse_args()
    MESSAGES[:] = load_fixtures(args.fixtures)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"mock server: http://127.0.0.1:{args.port}/  fixtures={args.fixtures}")
    server.serve_forever()


if __name__ == "__main__":
    main()
