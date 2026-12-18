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
PORTFOLIO = {"holds": 0, "watches": 0, "alerts": 0, "items": [], "caliber": "自测 mock 数据。", "as_of": "2026-12-17"}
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

        stubs = {
            "/api/status": STATUS,
            "/api/conditions": CONDITIONS,
            "/api/tactics": TACTICS,
            "/api/strategies": STRATEGIES,
            "/api/market/sentiment": MARKET_SENTIMENT,
            "/api/market/boards": MARKET_BOARDS,
            "/api/market/fundflow": FUNDFLOW,
            "/api/signals": SIGNALS,
            "/api/portfolio": PORTFOLIO,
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
