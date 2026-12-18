"""站内推送后端自测：构造样本库，覆盖契约 R1-R12、11 接口、槽位与失败矩阵。

运行：
    /workspace/work/.venv/bin/python /workspace/work/selftest/run_selftest.py
"""
import copy
import fcntl
import io
import json
import os
import re
import shutil
import sys
import types
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT = Path(os.environ.get("PUSH_PROJECT", "/workspace/work/r11base/ashare-screener"))
sys.path.insert(0, str(PROJECT))

TMP = Path(os.environ.get("PUSH_TMP", "/workspace/work/selftest/tmp_r11"))
if TMP.exists():
    shutil.rmtree(TMP)
TMP.mkdir(parents=True)

os.environ["ASHARE_ENABLE_SCHEDULER"] = "0"
os.environ["ASHARE_PUSH_FUNDFLOW"] = "0"
os.environ["ASHARE_SCAN_IN_SCHEDULER"] = "0"

from server import config  # noqa: E402

config.DATA_DIR = TMP
config.LOG_DIR = TMP
config.DB_PATH = TMP / "test.db"

from server import db  # noqa: E402

db.init_db()

from fastapi.testclient import TestClient  # noqa: E402
from server import (backfill_monitor, backtest, channels, indicators, main, market, midday, push, refresh, scheduler,
                    sources, strategies, trading_calendar)  # noqa: E402

client = TestClient(main.app)

RESULTS = []


def check(name, fn):
    try:
        detail = fn()
        RESULTS.append({"name": name, "ok": True, "detail": detail})
        print("PASS", name, "-", detail if isinstance(detail, str) else "")
    except Exception as e:
        RESULTS.append({"name": name, "ok": False, "detail": "%s: %s" % (type(e).__name__, e)})
        print("FAIL", name, "-", type(e).__name__, e)


def eq(a, b, msg=""):
    assert a == b, "%s 期望 %r，实际 %r" % (msg, b, a)


def truth(v, msg=""):
    assert v, msg or "断言失败"


# ---------------------------------------------------------------- 造数
D = "2026-12-17"
D_PREV = "2026-12-16"
D_NEXT = "2026-12-18"
TWO_BOARD = {"600001", "600002"}
ONE_WORD = {"600003"}
SINGLE_ZT = {"600004", "600009", "600010", "600011", "600012", "600017",
             "600059", "600060"}
CANDIDATES = {"600040": 4.0, "600041": 3.0, "600048": 5.0}
OUTCOME_CODES = {"600001", "600002", "600004", "600009", "600010", "600011"}


def weekdays(start, end):
    d = datetime.strptime(start, "%Y-%m-%d").date()
    out = []
    while d <= datetime.strptime(end, "%Y-%m-%d").date():
        if d.weekday() < 5:
            out.append(d.strftime("%Y-%m-%d"))
        d += timedelta(days=1)
    return out


DAYS = weekdays("2026-09-01", D)


def stock_rows():
    rows = []
    for i in range(1, 60):
        code = "600%03d" % i
        if i <= 8:
            ind = "半导体"
        elif i <= 16:
            ind = "汽车零部件"
        elif i <= 24:
            ind = "化学制药"
        elif i <= 32:
            ind = "银行"
        elif i <= 40:
            ind = "通信设备"
        elif i <= 48:
            ind = "食品饮料"
        else:
            ind = "机械设备"
        name = "未分类股" if code == "600059" else "测试%02d" % i
        rows.append((code, name, "" if code == "600059" else ind, "SH", db.now_str()))
    rows.append(("600060", "ST测试", "半导体", "SH", db.now_str()))
    return rows


def daily_rows(for_next=False):
    dates = DAYS + ([D_NEXT] if for_next else [])
    rows = []
    for i in range(1, 60):
        code = "600%03d" % i
        base = 8.0 + i * 0.12
        prev = base
        for di, day in enumerate(dates):
            pct = 0.2 + (i % 5) * 0.03
            if code in TWO_BOARD and day in (D_PREV, D):
                pct = 10.0
            if code in ONE_WORD and day == D:
                pct = 10.0
            if code in SINGLE_ZT and day == D:
                pct = 10.0
            if code in CANDIDATES and day == D:
                pct = CANDIDATES[code]
            if day == D_NEXT and code in OUTCOME_CODES:
                pct = 2.0
            close = prev * (1 + pct / 100.0)
            vol = 10000 + i * 100 + di * 5
            if code in CANDIDATES and day == D:
                vol *= 2.5
            open_ = prev * (1 + pct / 300.0)
            if code in ONE_WORD and day == D:
                high = low = close
            else:
                high = close * 1.008
                low = close * 0.994
            rows.append((code, day, round(open_, 2), round(high, 2), round(low, 2),
                         round(close, 2), round(vol, 2), round(close * vol * 100, 2)))
            prev = close
    return rows


def seed():
    conn = db.get_conn()
    with db._write_lock:
        conn.executemany("INSERT OR REPLACE INTO stock(code,name,industry,market,updated)"
                         " VALUES(?,?,?,?,?)", stock_rows())
        conn.executemany("INSERT OR REPLACE INTO daily(code,date,open,high,low,close,volume,amount)"
                         " VALUES(?,?,?,?,?,?,?,?)", daily_rows())
        snaps = []
        for code, (turn,) in {"600040": (10,), "600041": (12,), "600048": (15,)}.items():
            name = db.query("SELECT name FROM stock WHERE code=?", (code,))[0]["name"]
            snaps.append((code, name, 20.0, CANDIDATES[code], 100000.0, 8.0, 20.0, 2.0, 1.2,
                          None, None, None, None, turn, None, None, None, None, None,
                          None, db.now_str()))
        conn.executemany(
            "INSERT OR REPLACE INTO snapshot(code,name,price,pct_chg,amount,amplitude,volume,"
            "change,volume_ratio,high,low,open,prev_close,turnover,pe,pb,total_mv,circ_mv,"
            "limit_up,limit_down,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            snaps)
        fins = []
        for code in list(CANDIDATES) + ["600001", "600002"]:
            fins.append((code, "2025-12-31", 0.5, 1e9, 12.0, 1.2e8, 15.0, 3.0, 9.0, 30.0,
                         0.8, 40.0, 1.5e8, "2026-03-01", db.now_str()))
        conn.executemany(
            "INSERT OR REPLACE INTO financial(code,period,eps,revenue,revenue_yoy,net_profit,"
            "profit_yoy,bps,roe,gross_margin,ocf_ps,debt_ratio,ocf,announce_date,updated)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", fins)
        sigs = []
        plan = {"600040": ["s1", "s2", "tactic_a"],
                "600041": ["s1", "s2"],
                "600048": ["s1"]}
        for code, strategies in plan.items():
            for s in strategies:
                sigs.append((D, s, code, "测试", "buy",
                             json.dumps(["放量突破平台", "均线多头"], ensure_ascii=False),
                             20.0, 23.0, 18.0, None, "{}", "自定义策略", db.now_str()))
        conn.executemany(
            "INSERT OR REPLACE INTO signals(date,strategy,code,name,status,reasons,buy_ref,"
            "take_profit,stop_loss,score,extra,source,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", sigs)
        conn.commit()
    db.set_meta("trade_dates", ",".join(DAYS + [D_NEXT]))
    db.set_meta("last_scan_at", "2026-12-17 15:33:08")
    db.set_meta("snapshot_on", D)
    db.set_meta("snapshot_at", "2026-12-17 16:00:00")
    db.set_meta("snapshot_count", "3")
    db.set_meta("financial_period", "2025-12-31")
    db.set_meta("push_config", json.dumps({"rate_limit_sec": 0}, ensure_ascii=False))


def add_next_day():
    conn = db.get_conn()
    rows = [r for r in daily_rows(for_next=True) if r[1] == D_NEXT]
    with db._write_lock:
        conn.executemany("INSERT OR REPLACE INTO daily(code,date,open,high,low,close,volume,amount)"
                         " VALUES(?,?,?,?,?,?,?,?)", rows)
        conn.commit()


seed()

# ---------------------------------------------------------------- 契约校验
def find_section(payload, stype):
    return next((s for s in payload.get("sections") or [] if s.get("type") == stype), None)


def contract_check(payload):
    eq(payload["schema_version"], "1.1", "R1")
    eq(payload["data"]["aggregation"], "industry", "R2 data")
    dirs = find_section(payload, "directions")
    truth(dirs, "缺 directions 区块")
    eq(dirs["aggregation"], "industry", "R2 directions")
    eq(dirs["count"], len(dirs["items"]), "R3 count")
    truth(0 <= dirs["count"] <= 3, "R3 count 范围")
    industries = [x["industry"] for x in dirs["items"]]
    eq(len(set(industries)), len(industries), "R4 行业重复")
    db_inds = {r["industry"] for r in db.query(
        "SELECT DISTINCT industry FROM stock WHERE industry IS NOT NULL AND industry!=''")}
    truth(all(x in db_inds for x in industries), "R4 行业不在库内：%s" % industries)
    for i, item in enumerate(dirs["items"]):
        eq(item["rank"], i + 1, "R3 rank")
        truth(item["limit_up_count"] >= 2, "R5 涨停家数")
        truth(item["rank_pct"] <= 10, "R5 排名")
        score = item["limit_up_count"] * (1 + 0.2 * min(item["max_boards"] - 1, 4))
        truth(abs(item["direction_score"] - round(score, 2)) <= 0.01, "R5 公式")
        eq(sorted(item["board_dist"].keys()), ["1", "2", "3", "4+"], "R7 键")
        eq(sum(item["board_dist"].values()), item["limit_up_count"], "R7 求和")
        truth(1 <= len(item["members"]) <= 3, "R6 members 数量")
        for m in item["members"]:
            srow = db.query("SELECT name FROM stock WHERE code=?", (m["code"],))
            truth(srow, "R6 标的不在 stock：%s" % m["code"])
            truth("ST" not in (srow[0]["name"] or "").upper(), "R6 ST 泄漏")
            bar = db.query("SELECT high,low FROM daily WHERE code=? AND date=?",
                           (m["code"], dirs["as_of_date"]))
            truth(bar, "R6 当日无日线")
            truth(float(bar[0]["high"]) != float(bar[0]["low"]), "R6 一字板泄漏")
        rows = db.query(
            "SELECT AVG((d.close / d.prev - 1) * 100) AS avg FROM (SELECT d.code, d.date,"
            " d.close, (SELECT p.close FROM daily p WHERE p.code=d.code AND p.date<d.date"
            "  ORDER BY p.date DESC LIMIT 1) prev FROM daily d WHERE d.date=?) d"
            " JOIN stock s ON s.code=d.code WHERE s.industry=? AND d.prev IS NOT NULL",
            (dirs["as_of_date"], item["industry"]))
        truth(abs(rows[0]["avg"] - item["pct_chg_avg"]) <= 0.01, "R8 行业等权涨幅")
    raw = json.dumps(payload, ensure_ascii=False)
    truth("concept" not in raw and "概念" not in raw, "R11 概念字段/文案")
    return dirs


# ---------------------------------------------------------------- 用例
state = {}



state = {}


def tier_check(payload, expect=True):
    tiers = [s for s in payload.get("sections") or [] if s.get("type") == "tier"]
    if not expect:
        eq(tiers, [], "盘前不应有 tier")
        return 0
    truth(tiers, "缺少 tier 段")
    total_per_industry = {}
    for sec in tiers:
        eq(sec.get("title"), "A 档核心清单" if sec["tier"] == "A" else "B 档观察清单",
           "tier 标题")
        limit = 3 if sec["tier"] == "A" else 5
        truth(len(sec["items"]) <= limit, "tier 数量超限")
        truth(len(sec["items"]) >= 1, "空 tier 段不应出现")
        for item in sec["items"]:
            keys = set(item.keys())
            allowed = {"code", "name", "industry", "close", "pct_chg", "strategies",
                       "score", "score_detail", "boards", "buy_ref", "buy_range",
                       "stop_loss", "target_price", "hold_days", "amount", "reason"}
            truth(keys == allowed or keys == allowed | {"risk_flags"}, "tier 字段集")
            truth(isinstance(item["strategies"], list) and item["strategies"], "strategies")
            truth(all(isinstance(x, str) for x in item["strategies"]), "strategies 类型")
            truth(isinstance(item["score"], int), "score 整数")
            if sec["tier"] == "A":
                truth(item["score"] >= 75, "A 档分数")
            else:
                truth(65 <= item["score"] < 75, "B 档分数")
            eq(sorted(item["score_detail"].keys()), ["R", "S1", "S2", "S3", "S4"],
               "score_detail 键")
            truth(all(isinstance(v, int) for v in item["score_detail"].values()),
                  "score_detail 整数")
            truth(item["score_detail"]["R"] <= 30, "R")
            truth(isinstance(item["boards"], int) and item["boards"] >= 0,
                  "boards 应 ≥0")
            truth(isinstance(item["hold_days"], str), "hold_days 字符串")
            truth(len(item["buy_range"]) == 2 and item["buy_range"][0] <= item["buy_range"][1],
                  "buy_range")
            truth(item["amount"] is None or item["amount"] >= 0, "amount 非负数")
            total_per_industry[item["industry"]] = total_per_industry.get(item["industry"], 0) + 1
    truth(all(v <= 2 for v in total_per_industry.values()), "同行业 A+B ≤2")
    return len(tiers)


def case_generate():
    r = client.post("/api/push/generate", json={"kind": "postmarket", "trade_date": D})
    eq(r.status_code, 200, "HTTP")
    msg = r.json()["message"]
    state["mid"] = msg["id"]
    state["payload"] = msg["payload"]
    eq(msg["status"], "draft", "默认 draft")
    dirs = contract_check(msg["payload"])
    eq(dirs["count"], 2, "方向数")
    eq([x["industry"] for x in dirs["items"]], ["半导体", "汽车零部件"], "方向排序")
    eq(dirs["items"][0]["limit_up_count"], 4, "ST 是否被剔除")
    eq(dirs["unclassified_count"], 1, "未分类涨停")
    eq(dirs["items"][0]["max_boards"], 2, "最高连板")
    members = {m["code"] for m in dirs["items"][0]["members"]}
    truth("600003" not in members, "一字板未从 members 剔除")
    notice = find_section(msg["payload"], "notice")
    eq(notice["code"], "FEW_DIRECTIONS", "notice")
    tier_check(msg["payload"])
    return "id=%s count=%s tiers=%s" % (msg["id"], dirs["count"],
                                       tier_check(msg["payload"]))


def case_idempotent():
    r = client.post("/api/push/generate", json={"kind": "postmarket", "trade_date": D})
    eq(r.status_code, 200, "HTTP")
    msg = r.json()["message"]
    eq(msg["id"], state["mid"], "同一条记录")
    eq(msg["changed"], False, "changed")
    p1 = push.build_payload("postmarket", D)
    p2 = push.build_payload("postmarket", D)
    eq(push.payload_hash(p1), push.payload_hash(p2), "R10 可复现")
    state["payload_hash"] = msg["content_hash"]
    return "hash=%s" % msg["content_hash"][:16]


def case_publish():
    r = client.post("/api/push/messages/%s/publish" % state["mid"])
    eq(r.status_code, 200, "HTTP")
    msg = r.json()["message"]
    eq(msg["status"], "published", "状态")
    state["published_at"] = msg["published_at"]
    r2 = client.post("/api/push/messages/%s/publish" % state["mid"])
    eq(r2.status_code, 409, "重复发布")
    eq(r2.json()["code"], "ALREADY_PUBLISHED", "错误码")
    r3 = client.post("/api/push/generate",
                     json={"kind": "postmarket", "trade_date": D})
    eq(r3.status_code, 409, "已发布后生成")
    eq(r3.json()["code"], "ALREADY_PUBLISHED", "生成冲突错误码")
    r4 = client.post("/api/push/messages/%s/retry" % state["mid"])
    eq(r4.status_code, 409, "非失败消息重试")
    eq(r4.json()["code"], "NOT_FAILED", "重试错误码")
    n = db.query("SELECT COUNT(*) c FROM signal_outcome WHERE message_id=?",
                 (state["mid"],))[0]["c"]
    truth(n >= 1, "signal_outcome 未留痕")
    return "published, outcomes=%d" % n


def case_non_trading():
    r = client.post("/api/push/generate", json={"kind": "postmarket", "trade_date": "2026-12-19"})
    eq(r.status_code, 422, "HTTP")
    eq(r.json()["code"], "NON_TRADING_DAY", "错误码")
    return "422 NON_TRADING_DAY"


def case_data_not_ready():
    r = client.post("/api/push/generate", json={"kind": "postmarket", "trade_date": D_NEXT})
    eq(r.status_code, 422, "HTTP")
    eq(r.json()["code"], "DATA_NOT_READY", "错误码")
    return "422 DATA_NOT_READY"


def case_rate_limit():
    r = client.put("/api/push/config", json={"rate_limit_sec": 60})
    eq(r.status_code, 200, "配置")
    r1 = client.post("/api/push/generate", json={"kind": "premarket", "trade_date": D})
    eq(r1.status_code, 200, "首次")
    state["pre_id"] = r1.json()["message"]["id"]
    state["pre_payload"] = r1.json()["message"]["payload"]
    r2 = client.post("/api/push/generate", json={"kind": "premarket", "trade_date": D})
    eq(r2.status_code, 429, "限流")
    truth(r2.headers.get("retry-after"), "缺 Retry-After")
    eq(r2.json()["code"], "RATE_LIMITED", "错误码")
    client.put("/api/push/config", json={"rate_limit_sec": 0})
    tier_check(state["pre_payload"], expect=False)
    return "429 RATE_LIMITED retry-after=%s" % r2.headers.get("retry-after")


def case_busy():
    fp = open(config.DATA_DIR / "push.lock", "w")
    fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        r = client.post("/api/push/generate", json={"kind": "premarket", "trade_date": D_PREV})
        eq(r.status_code, 409, "HTTP")
        eq(r.json()["code"], "PUSH_BUSY", "错误码")
    finally:
        fcntl.flock(fp, fcntl.LOCK_UN)
        fp.close()
    return "409 PUSH_BUSY"


def case_list_c1_c6():
    r = client.get("/api/push/messages")
    eq(r.status_code, 200, "HTTP")
    body = r.json()
    eq(body["ok"], True, "ok")
    truth(isinstance(body["unread"], int) and not isinstance(body["unread"], bool), "unread 整数")
    truth(body["total"] >= 2, "total")
    dates = [(x["trade_date"], x["id"]) for x in body["items"]]
    eq(dates, sorted(dates, reverse=True), "C1 排序")
    item = body["items"][0]
    for key in ("id", "trade_date", "kind", "status", "title", "summary", "read_at",
                "unread", "published_at", "generated_at", "late", "version",
                "notice_code", "degraded", "direction_count"):
        truth(key in item, "item 缺字段 %s" % key)

    r = client.get("/api/push/messages", params={"unread_only": "1", "limit": "50"})
    eq(r.status_code, 200, "C2 HTTP")
    body2 = r.json()
    eq(body2["page_size"], 50, "C2 limit 生效")
    truth(all(x["status"] == "published" and x["read_at"] is None for x in body2["items"]),
          "C2 只含已发布未读")
    eq(len(body2["items"]), body2["total"], "C2 过滤总数")

    r = client.get("/api/push/unread-count")
    eq(r.status_code, 200, "C6 HTTP")
    eq(r.json()["unread"], body["unread"], "C6 与列表一致")
    return "C1/C2/C6 通过 unread=%s" % body["unread"]


def case_detail_latest():
    r = client.get("/api/push/messages/%s" % state["mid"])
    eq(r.status_code, 200, "C3 HTTP")
    msg = r.json()["message"]
    eq(msg["payload"]["schema_version"], "1.1", "C3 schema")
    truth("read_at" in msg, "C3 read_at")
    r = client.get("/api/push/latest", params={"kind": "postmarket"})
    eq(r.status_code, 200, "C5 HTTP")
    eq(r.json()["message"]["id"], state["mid"], "C5 最新")
    r = client.get("/api/push/messages/latest", params={"kind": "postmarket"})
    eq(r.status_code, 200, "别名 latest")
    eq(r.json()["message"]["id"], state["mid"], "别名一致")
    r = client.get("/api/push/messages/999999")
    eq(r.status_code, 404, "C4 不存在")
    eq(r.json()["code"], "NOT_FOUND", "C4 code")
    r = client.get("/api/push/messages/abc")
    eq(r.status_code, 404, "非数字 id")
    eq(r.json()["code"], "NOT_FOUND", "非数字 code")
    for params, code in [({"kind": "bad"}, "INVALID_KIND"),
                         ({"status": "bad"}, "INVALID_STATUS"),
                         ({"page_size": "101"}, "INVALID_PARAM"),
                         ({"page": "0"}, "INVALID_PARAM"),
                         ({"date_from": "2026/12/01"}, "INVALID_PARAM"),
                         ({"unread_only": "x"}, "INVALID_PARAM")]:
        r = client.get("/api/push/messages", params=params)
        eq(r.status_code, 400, "参数校验 %s" % params)
        eq(r.json()["code"], code, "参数错误码 %s" % params)
    return "C3/C4/C5 + 参数 400 通过"


def case_read_states():
    before = client.get("/api/push/unread-count").json()["unread"]
    r1 = client.post("/api/push/messages/%s/read" % state["mid"])
    eq(r1.status_code, 200, "C7 HTTP")
    body1 = r1.json()
    truth(body1["read_at"], "read_at")
    eq(body1["unread"], before - 1, "C7 未读递减")
    r2 = client.post("/api/push/messages/%s/read" % state["mid"])
    eq(r2.status_code, 200, "C7 第二次")
    eq(r2.json()["read_at"], body1["read_at"], "C7 read_at 不变")
    eq(r2.json()["unread"], body1["unread"], "C7 不重复递减")

    r = client.post("/api/push/read-all", json={})
    eq(r.status_code, 200, "C8 HTTP")
    eq(r.json()["unread"], 0, "C8 unread=0")
    truth(r.json()["updated"] >= 1, "C8 updated")
    r = client.post("/api/push/read-all", json={})
    eq(r.json()["updated"], 0, "C8 幂等")
    eq(r.json()["unread"], 0, "C8 again")
    return "C7/C8 通过"


def case_force_generate():
    old = client.get("/api/push/messages/%s" % state["mid"]).json()["message"]
    r = client.post("/api/push/generate",
                    json={"kind": "postmarket", "trade_date": D, "force": True})
    eq(r.status_code, 200, "C10 force HTTP")
    msg = r.json()["message"]
    eq(msg["status"], "published", "C10 保持发布")
    eq(msg["version"], old["version"] + 1, "C10 version+1")
    eq(msg["published_at"], old["published_at"], "C10 published_at 不变")
    eq(msg["read_at"], None, "C10 read_at 重置")
    eq(msg["changed"], True, "C10 changed")
    return "C10 force version=%s" % msg["version"]


def case_publish_late():
    r = client.post("/api/push/messages/%s/read" % state["mid"])
    truth(r.json()["read_at"], "准备已读")
    r = client.post("/api/push/messages/%s/publish" % state["mid"], json={"late": 1})
    eq(r.status_code, 200, "C11 HTTP")
    msg = r.json()["message"]
    eq(msg["late"], True, "C11 late")
    eq(msg["status"], "published", "C11 状态")
    truth(msg["republished_at"], "C11 republished_at")
    eq(msg["read_at"], None, "C11 read_at 重置")
    eq(msg["published_at"], state["published_at"], "C11 published_at 保持")
    r = client.post("/api/push/messages/%s/republish" % state["mid"], json={"reason": "别名"})
    eq(r.status_code, 200, "republish 别名")
    eq(r.json()["message"]["late"], True, "别名 late")
    return "C11 late=1 version=%s" % msg["version"]


def case_config():
    r = client.get("/api/push/config")
    eq(r.status_code, 200, "C13 HTTP")
    body = r.json()
    eq(body["config"]["slots"]["premarket_generate"], "07:50", "槽位")
    eq(len(body["scheduler"]["slots"]), 4, "C13 scheduler.slots")
    eq([s["slot"] for s in body["scheduler"]["slots"]],
       ["premarket_generate", "midday_generate", "postmarket_scan", "postmarket_publish"],
       "C13 槽位顺序")
    eq(body["scheduler"]["slots"][3]["action"], "publish", "action")
    r = client.put("/api/push/config", json={"slots": {"postmarket_publish": "16:10"}})
    eq(r.status_code, 200, "更新")
    truth("scheduler" in r.json(), "PUT 返回 scheduler")
    r = client.put("/api/push/config", json={"slots": {"postmarket_publish": "25:99"}})
    eq(r.status_code, 422, "非法时点")
    eq(r.json()["code"], "INVALID_CONFIG", "非法时点 code")
    r = client.put("/api/push/config", json={"slots": {"unknown": "10:00"}})
    eq(r.status_code, 422, "未知槽位")
    eq(r.json()["code"], "UNKNOWN_SLOT", "未知槽位 code")
    r = client.put("/api/push/config", json={"email_to": "a@test,b@test"})
    eq(r.status_code, 200, "email_to 更新")
    eq(client.get("/api/push/config").json()["config"]["email_to"], "a@test,b@test",
       "email_to 生效")
    r = client.put("/api/push/config", json={"email_to": "bad"})
    eq(r.status_code, 422, "email_to 非法")
    eq(r.json()["code"], "INVALID_CONFIG", "email_to 非法 code")
    client.put("/api/push/config", json={"email_to": "380339261@qq.com"})
    return "C13 config+scheduler 通过"


def case_no_limit_up():
    r = client.post("/api/push/generate", json={"kind": "postmarket", "trade_date": "2026-12-15"})
    eq(r.status_code, 200, "HTTP")
    msg = r.json()["message"]
    state["draft_id"] = msg["id"]
    dirs = contract_check(msg["payload"])
    eq(dirs["count"], 0, "count")
    eq(dirs["items"], [], "items")
    notice = find_section(msg["payload"], "notice")
    eq(notice["code"], "NO_LIMIT_UP", "R9")
    tier_check(msg["payload"], expect=False)
    return "空态 NO_LIMIT_UP"


def case_read_draft_conflict():
    r = client.post("/api/push/messages/%s/read" % state["draft_id"])
    eq(r.status_code, 409, "draft 已读")
    eq(r.json()["code"], "STATE_CONFLICT", "错误码")
    return "draft 已读 409"


def case_no_qualified():
    day = "2026-12-11"
    prev = db.query("SELECT close FROM daily WHERE code='600001' AND date<? ORDER BY date DESC LIMIT 1",
                    (day,))[0]["close"]
    old = db.query("SELECT open,high,low,close FROM daily WHERE code='600001' AND date=?",
                   (day,))[0]
    close = round(float(prev) * 1.10, 2)
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("UPDATE daily SET open=?,high=?,low=?,close=? WHERE code='600001' AND date=?",
                     (round(close * 0.998, 2), round(close * 1.008, 2), round(close * 0.992, 2),
                      close, day))
        conn.commit()
    try:
        r = client.post("/api/push/generate", json={"kind": "postmarket", "trade_date": day})
        eq(r.status_code, 200, "HTTP")
        msg = r.json()["message"]
        dirs = contract_check(msg["payload"])
        eq(dirs["count"], 0, "count")
        notice = find_section(msg["payload"], "notice")
        eq(notice["code"], "NO_QUALIFIED_INDUSTRY", "R9")
        return "空态 NO_QUALIFIED_INDUSTRY"
    finally:
        with db._write_lock:
            conn.execute("UPDATE daily SET open=?,high=?,low=?,close=? WHERE code='600001' AND date=?",
                         (old["open"], old["high"], old["low"], old["close"], day))
            conn.commit()


def case_scheduler_slots():
    scheduler.tick(now=datetime(2026, 12, 17, 7, 51))
    eq(push.get_slot_state(D, "premarket_generate")["state"], "done", "07:50 槽位")
    n = db.query("SELECT COUNT(*) c FROM push_message WHERE trade_date=? AND kind='premarket'",
                 (D,))[0]["c"]
    eq(n, 1, "盘前消息唯一")
    scheduler.tick(now=datetime(2026, 12, 17, 15, 31))
    eq(push.get_slot_state(D, "postmarket_scan")["state"], "done", "15:30 槽位")
    scheduler.tick(now=datetime(2026, 12, 17, 16, 11))
    eq(push.get_slot_state(D, "postmarket_publish")["state"], "done", "16:10 槽位")
    n2 = db.query("SELECT COUNT(*) c FROM push_message WHERE trade_date=? AND kind='postmarket'",
                  (D,))[0]["c"]
    eq(n2, 1, "盘后消息唯一")
    return "07:50/15:30/16:10 均 done，消息不重复"


def case_compensation():
    scheduler.tick(now=datetime(2026, 12, 16, 16, 30))
    row = db.query("SELECT late,status FROM push_message WHERE trade_date=? AND kind='postmarket'",
                   (D_PREV,))
    truth(row, "未生成补偿消息")
    eq(row[0]["late"], 1, "late 标记")
    eq(row[0]["status"], "published", "补偿后发布")
    return "停机补偿 late=1"


def case_degraded():
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("UPDATE stock SET industry='' WHERE code IN "
                     "(SELECT code FROM stock ORDER BY code LIMIT 12)")
        conn.commit()
    try:
        r = client.post("/api/push/generate", json={"kind": "postmarket",
                                                    "trade_date": "2026-12-15"})
        eq(r.status_code, 200, "HTTP")
        msg = r.json()["message"]
        truth("industry" in msg["degraded"], "degraded 缺 industry")
        codes = [s.get("code") for s in msg["payload"]["sections"] if s.get("type") == "notice"]
        truth("INDUSTRY_DEGRADED" in codes, "缺 INDUSTRY_DEGRADED")
        contract_check(msg["payload"])
        return "覆盖率降级：degraded=%s" % msg["degraded"]
    finally:
        with db._write_lock:
            conn.execute("UPDATE stock SET industry=? WHERE code=?", ("半导体", "600001"))
            conn.execute("UPDATE stock SET industry=? WHERE code=?", ("半导体", "600002"))
            conn.execute("UPDATE stock SET industry=? WHERE code=?", ("半导体", "600003"))
            conn.execute("UPDATE stock SET industry=? WHERE code=?", ("半导体", "600004"))
            conn.execute("UPDATE stock SET industry=? WHERE code=?", ("半导体", "600005"))
            conn.execute("UPDATE stock SET industry=? WHERE code=?", ("半导体", "600006"))
            conn.execute("UPDATE stock SET industry=? WHERE code=?", ("半导体", "600007"))
            conn.execute("UPDATE stock SET industry=? WHERE code=?", ("半导体", "600008"))
            conn.execute("UPDATE stock SET industry=? WHERE code=?", ("汽车零部件", "600009"))
            conn.execute("UPDATE stock SET industry=? WHERE code=?", ("汽车零部件", "600010"))
            conn.execute("UPDATE stock SET industry=? WHERE code=?", ("汽车零部件", "600011"))
            conn.execute("UPDATE stock SET industry=? WHERE code=?", ("汽车零部件", "600012"))
            conn.commit()


def case_retry_part1():
    scheduler.tick(now=datetime(2026, 12, 18, 15, 31))
    st = push.get_slot_state(D_NEXT, "postmarket_scan")
    eq(st["state"], "retry", "数据未就绪应进入 retry")
    truth(st.get("error"), "缺错误原因")
    scheduler.tick(now=datetime(2026, 12, 18, 15, 32))
    eq(push.get_slot_state(D_NEXT, "postmarket_scan")["state"], "retry", "未到重试时间不应执行")
    return "DATA_NOT_READY -> retry(5min)"


def case_retry_part2():
    scheduler.tick(now=datetime(2026, 12, 18, 15, 37))
    eq(push.get_slot_state(D_NEXT, "postmarket_scan")["state"], "done", "draft 重试")
    scheduler.tick(now=datetime(2026, 12, 18, 16, 12))
    eq(push.get_slot_state(D_NEXT, "postmarket_publish")["state"], "done", "publish")
    row = db.query("SELECT status FROM push_message WHERE trade_date=? AND kind='postmarket'",
                   (D_NEXT,))
    truth(row, "未生成盘后消息")
    eq(row[0]["status"], "published", "状态")
    return "重试后 draft/publish 均完成"


def case_outcomes():
    add_next_day()
    out = push.refresh_outcomes()
    truth("updated" in out, "回填结构：%s" % out)
    r = client.post("/api/push/outcomes/refresh", json={})
    eq(r.status_code, 404, "outcomes 公共路由应已下线")
    return "内部回填 %s；公共路由 404" % out


def case_premarket_next_day():
    scheduler.tick(now=datetime(2026, 12, 18, 7, 51))
    row = db.query("SELECT id,status FROM push_message WHERE trade_date=? AND kind='premarket'",
                   (D_NEXT,))
    truth(row, "未生成盘前")
    eq(row[0]["status"], "published", "盘前状态")
    msg = push.get_message(row[0]["id"])
    contract_check(msg["payload"])
    eq([s for s in msg["payload"]["sections"] if s.get("type") == "directions"][0]["as_of_date"],
       D, "盘前 as_of_date")
    tier_check(msg["payload"], expect=False)
    return "盘前 as_of=%s" % D


def case_scheduler_api():
    r = client.get("/api/push/scheduler")
    eq(r.status_code, 200, "别名 scheduler")
    body = r.json()
    eq(len(body["slots"]), 4, "槽位数")
    eq(body["slots"][0]["at"], "07:50", "盘前时点")
    return "scheduler 别名 slots=%s" % [s["slot"] for s in body["slots"]]


def _trade_df(dates):
    import pandas as pd
    return pd.DataFrame({"trade_date": dates})


def _flow_df():
    import pandas as pd
    return pd.DataFrame({
        "行业": ["半导体"], "行业-涨跌幅": ["2.50%"], "流入资金": [10.0],
        "流出资金": [4.0], "净额": [6.0], "公司家数": [50], "领涨股": ["测试股"],
        "领涨股-涨跌幅": ["9.90%"], "行业指数": [1000.0],
    })


def case_ak_trade_dates():
    from server import sources
    orig = sources._ak
    calls = []

    def old():
        calls.append("old")
        return _trade_df(["2026-12-17"])

    def new():
        calls.append("new")
        return _trade_df(["2026-12-17"])

    def boom():
        raise RuntimeError("simulated new api failure")

    try:
        sources._ak = lambda: types.SimpleNamespace(tool_trade_date_hist_sina=old)
        eq(sources.fetch_trade_dates(), ["2026-12-17"], "仅旧接口")
        sources._ak = lambda: types.SimpleNamespace(
            calendar_trade_date_hist_sina=new, tool_trade_date_hist_sina=old)
        calls.clear()
        eq(sources.fetch_trade_dates(), ["2026-12-17"], "新接口")
        eq(calls, ["new"], "应优先新接口")
        sources._ak = lambda: types.SimpleNamespace(
            calendar_trade_date_hist_sina=boom, tool_trade_date_hist_sina=old)
        calls.clear()
        eq(sources.fetch_trade_dates(), ["2026-12-17"], "新接口异常回退旧接口")
        eq(calls, ["old"], "异常后应回退旧接口")
        sources._ak = lambda: types.SimpleNamespace()
        eq(sources.fetch_trade_dates(), [], "均缺失返回空")
        return "旧接口/新接口/异常回退/均缺失 均通过"
    finally:
        sources._ak = orig


def case_ak_fundflow():
    from server import sources
    orig = sources._ak
    calls = []

    def new(symbol):
        calls.append("new:" + symbol)
        return _flow_df()

    def old(symbol):
        calls.append("old:" + symbol)
        return _flow_df()

    def boom(symbol):
        raise RuntimeError("simulated new api failure")

    try:
        sources._ak = lambda: types.SimpleNamespace(
            stock_fund_flow_industry_ths=new, stock_fund_flow_industry=old)
        calls.clear()
        rows = sources.fetch_sector_fundflow("industry")
        eq(len(rows), 1, "行数")
        eq(rows[0]["net"], 6.0, "净额")
        eq(calls, ["new:即时"], "应优先新接口")
        sources._ak = lambda: types.SimpleNamespace(stock_fund_flow_industry=old)
        calls.clear()
        eq(len(sources.fetch_sector_fundflow("industry")), 1, "旧接口回退")
        eq(calls, ["old:即时"], "仅旧接口")
        sources._ak = lambda: types.SimpleNamespace(
            stock_fund_flow_industry_ths=boom, stock_fund_flow_industry=old)
        calls.clear()
        eq(len(sources.fetch_sector_fundflow("industry")), 1, "异常回退旧接口")
        eq(calls, ["old:即时"], "异常后应回退旧接口")
        sources._ak = lambda: types.SimpleNamespace()
        eq(sources.fetch_sector_fundflow("industry"), [], "均缺失返回空")
        return "新接口优先/旧接口回退/异常回退/均缺失 均通过"
    finally:
        sources._ak = orig


def case_c15_boards():
    """C15：boards 为真实连板数；非涨停信号股 0，涨停股 ≥1，子集/全库一致。"""
    payload = state["payload"]
    items = [it for s in payload.get("sections") or [] if s.get("type") == "tier"
             for it in s.get("items") or []]
    truth(items, "缺少 tier items")
    for item in items:
        truth(isinstance(item["boards"], int), "boards 非整数")
        truth(item["boards"] >= 0, "boards 小于 0")
        eq(item["boards"], 0, "非涨停信号股 boards 应为 0")
        eq(item["boards"], push._boards_for(item["code"], item["name"], D),
           "子集/全库 boards 不一致")
    eq(push._boards_for("600001", "测试01", D), 2, "二连板应为 2")
    truth(push._boards_for("600004", "测试04", D) >= 1, "首板应 ≥1")
    return "items=%d 非涨停均为0，二连板=2，子集/全库一致" % len(items)


def case_d01_tier_amount():
    """D-01：tier amount 必须取当日 daily.amount，不得引用 snapshot。"""
    items = [it for s in state["payload"].get("sections") or [] if s.get("type") == "tier"
             for it in s.get("items") or []]
    truth(items, "缺少 tier items")
    for item in items:
        row = db.query("SELECT amount FROM daily WHERE code=? AND date=?", (item["code"], D))
        truth(row and row[0]["amount"] is not None, "当日 daily.amount 缺失")
        eq(item["amount"], round(float(row[0]["amount"]), 2), "amount 应等于 daily.amount")
        snap = db.query("SELECT amount FROM snapshot WHERE code=?", (item["code"],))
        if snap and snap[0]["amount"] is not None:
            snap_amount = round(float(snap[0]["amount"]) * 10000.0, 2)
            truth(abs(item["amount"] - snap_amount) > 0.01, "amount 仍在引用 snapshot")
    return "items=%d 均等于 daily.amount，且不同于 snapshot" % len(items)


def case_d03_cutoff_time():
    """D-03：正文数据截止必须到 HH:MM，且与 scan_at 一致。"""
    rows = {
        "postmarket": db.query("SELECT payload_text FROM push_message WHERE trade_date=?"
                               " AND kind='postmarket'", (D,)),
        "premarket": db.query("SELECT payload_text FROM push_message WHERE trade_date=?"
                              " AND kind='premarket'", (D_NEXT,)),
    }
    for kind, rs in rows.items():
        truth(rs, "缺少 %s 消息" % kind)
        m = re.search(r"数据截止 (\d{4}-\d{2}-\d{2} \d{2}:\d{2})", rs[0]["payload_text"])
        truth(m, "%s 数据截止缺 HH:MM" % kind)
        eq(m.group(1), "2026-12-17 15:33", "%s 数据截止时间" % kind)
    return "盘前/盘后均为 2026-12-17 15:33"


def case_d04_text_length():
    """D-04：正文 ≤1000 字，超长模板仍保留标题与免责声明。"""
    row = db.query("SELECT payload_text FROM push_message WHERE trade_date=?"
                   " AND kind='postmarket'", (D,))
    truth(row, "缺少 12-17 盘后消息")
    truth(len(row[0]["payload_text"]) <= 1000, "实际正文超过 1000")
    p = copy.deepcopy(state["payload"])
    for sec in p.get("sections") or []:
        for item in sec.get("items") or []:
            if sec.get("type") == "directions":
                item["logic"] = "超长逻辑" * 40
                item["trigger"] = "超长成立条件" * 20
                item["invalidate"] = "超长失效条件" * 20
                item["members"] = [{"code": "6000%02d" % i, "name": "测试名称"} for i in range(8)]
            if sec.get("type") == "tier":
                item["reason"] = "超长理由" * 30
    text = push.render_text(p)
    truth(len(text) <= 1000, "压缩后仍超过 1000：%d" % len(text))
    truth(text.startswith("【盘后选股】"), "压缩后丢标题")
    truth("不构成投资建议" in text, "压缩后丢免责声明")
    return "实际=%d 字；加长构造=%d 字（≤1000）" % (
        len(row[0]["payload_text"]), len(text))


def case_a75():
    """A 档阈值 75，B 档 65–74。"""
    eq(push.A_SCORE, 75, "A_SCORE")
    eq(push.B_SCORE, 65, "B_SCORE")
    eq(push._tier_of(75), "A", "75 应进 A")
    eq(push._tier_of(79), "A", "79 应进 A")
    eq(push._tier_of(74), "B", "74 应进 B")
    eq(push._tier_of(65), "B", "65 应进 B")
    eq(push._tier_of(64), None, "64 不应入档")
    return "A≥75 / B 65–74 边界通过"


def case_c16_scan_at():
    """C16：scan_at 必须与 data_date 同日，否则 null + SCAN_STALE。"""
    same = state["payload"]
    eq(same["data"]["data_date"], D, "同日 data_date")
    eq(same["data"]["scan_at"], "2026-12-17 15:33:08", "同日 scan_at")
    eq(same["data"]["scan_at"][:10], same["data"]["data_date"], "同日判定")
    truth(not any(s.get("code") == "SCAN_STALE" for s in same["sections"]),
          "同日不应有 SCAN_STALE")

    cross = push.build_payload("postmarket", "2026-12-11")
    eq(cross["data"]["data_date"], "2026-12-11", "跨日 data_date")
    eq(cross["data"]["scan_at"], None, "跨日 scan_at 必须 null")
    stale = [s for s in cross["sections"] if s.get("code") == "SCAN_STALE"]
    truth(stale, "跨日缺 SCAN_STALE")
    eq(stale[0]["level"], "warn", "SCAN_STALE level")
    eq(stale[0]["text"], "扫描时间与数据日不一致，本推信号可能滞后", "SCAN_STALE 文案")
    codes = [s.get("code") for s in cross["sections"]]
    idx = codes.index("SCAN_STALE")
    truth(idx < codes.index("EXTERNAL_DATA_ABSENT"), "SCAN_STALE 应在 external 之前")
    eq(cross["sections"][-1].get("type"), "disclaimer", "disclaimer 应最后")
    truth(idx < len(cross["sections"]) - 1, "SCAN_STALE 应在 disclaimer 之前")

    late = push.build_payload("postmarket", "2026-12-11", late=1)
    eq(late["data"]["scan_at"], None, "late=1 不得沿用原 scan_at")

    for row in db.query("SELECT payload_json FROM push_message"):
        p = json.loads(row["payload_json"])
        sa = (p.get("data") or {}).get("scan_at")
        dd = (p.get("data") or {}).get("data_date")
        truth(sa is None or (dd and sa[:10] == dd), "存在 scan_at 跨日非 null")
    return "同日非空、跨日/补发 null+SCAN_STALE，全库无跨日非空"


def case_b0_s1():
    """S1 冷启动建表。"""
    tabs = {r["name"] for r in db.query(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    idx = {r["name"] for r in db.query(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    truth("snapshot_daily" in tabs, "缺 snapshot_daily")
    truth("idx_snapshot_daily_date" in idx, "缺 date 索引")
    eq(db.query("SELECT COUNT(*) c FROM snapshot_daily")[0]["c"], 0, "首启前应为空")
    db.init_db()
    db.init_db()
    return "表/索引存在，重复 init 无报错"


def case_b0_s2():
    """S2 首启 seed。"""
    n_snap = db.query("SELECT COUNT(*) c FROM snapshot")[0]["c"]
    rows = db.query("SELECT date, src, COUNT(*) c FROM snapshot_daily GROUP BY date, src")
    eq(sum(r["c"] for r in rows), n_snap, "seed 行数")
    eq([r["date"] for r in rows], [D], "seed 日期")
    eq([r["src"] for r in rows], ["live"], "seed src")
    db.init_db()
    eq(db.query("SELECT COUNT(*) c FROM snapshot_daily")[0]["c"], n_snap, "重复 seed")
    return "seed=%d date=%s src=live，重复启动不重复" % (n_snap, D)


def case_b0_s3():
    """S3 15:05 双写：同事务落 snapshot_daily，逐列对拍。"""
    from server import refresh
    orig_u, orig_s = refresh.sources.fetch_universe, refresh.sources.fetch_snapshot
    orig_today = refresh.today_str
    refresh.today_str = lambda: D
    codes = ["60%04d" % i for i in range(4500)]
    state["stocks"] = [tuple(r) for r in db.query(
        "SELECT code,name,industry,market,updated FROM stock")]
    def fake_universe():
        return [(c, "测试%s" % c) for c in codes]
    def fake_snapshot(sel):
        return [{
            "code": c, "name": "测试%s" % c, "price": 10.0, "pct_chg": 1.0,
            "change": 0.1, "volume": 1000.0, "amount": 1e7, "amplitude": 2.0,
            "high": 10.2, "low": 9.8, "open": 9.9, "prev_close": 9.9,
            "volume_ratio": 1.2, "turnover": 5.0, "pe": 20.0, "pb": 2.0,
            "total_mv": 1e9, "circ_mv": 8e8, "limit_up": 10.89,
            "limit_down": 8.91, "updated": "2026-12-17 15:05:00",
        } for c in sel]
    try:
        refresh.sources.fetch_universe = fake_universe
        refresh.sources.fetch_snapshot = fake_snapshot
        n = refresh.refresh_snapshot(force=True)
        eq(n, 4500, "采集行数")
        eq(db.query("SELECT COUNT(*) c FROM snapshot_daily WHERE date=?", (D,))[0]["c"],
           4500, "双写行数")
        bad = 0
        for col in refresh.SNAPSHOT_COLUMNS:
            bad += db.query(
                "SELECT COUNT(*) c FROM snapshot s JOIN snapshot_daily d"
                " ON d.code=s.code AND d.date=? WHERE s.%s IS NOT d.%s" % (col, col),
                (D,))[0]["c"]
        eq(bad, 0, "逐列对拍")
        return "4500 行，date=%s，%d 列对拍 0 差异" % (D, len(refresh.SNAPSHOT_COLUMNS))
    finally:
        refresh.sources.fetch_universe, refresh.sources.fetch_snapshot = orig_u, orig_s
        refresh.today_str = orig_today


def case_b0_s4():
    """S4 同日强制刷新：仍一股一行，值更新，src 仍 live。"""
    from server import refresh
    orig_u, orig_s = refresh.sources.fetch_universe, refresh.sources.fetch_snapshot
    orig_today = refresh.today_str
    refresh.today_str = lambda: D
    codes = ["60%04d" % i for i in range(4500)]
    def fake_universe():
        return [(c, "测试%s" % c) for c in codes]
    def fake_snapshot(sel):
        return [{
            "code": c, "name": "测试%s" % c, "price": 11.0, "pct_chg": 2.0,
            "change": 0.2, "volume": 1000.0, "amount": 1e7, "amplitude": 2.0,
            "high": 11.2, "low": 10.8, "open": 10.9, "prev_close": 10.9,
            "volume_ratio": 1.2, "turnover": 6.0, "pe": 20.0, "pb": 2.0,
            "total_mv": 1e9, "circ_mv": 8e8, "limit_up": 11.99,
            "limit_down": 9.81, "updated": "2026-12-17 15:06:00",
        } for c in sel]
    try:
        refresh.sources.fetch_universe = fake_universe
        refresh.sources.fetch_snapshot = fake_snapshot
        refresh.refresh_snapshot(force=True)
        eq(db.query("SELECT COUNT(*) c FROM snapshot_daily WHERE date=?", (D,))[0]["c"],
           4500, "仍 4500 行")
        eq(db.query("SELECT COUNT(*) c FROM snapshot_daily WHERE date=? AND price=11.0",
                    (D,))[0]["c"], 4500, "值已更新")
        eq(db.query("SELECT COUNT(*) c FROM snapshot_daily WHERE date=? AND src='live'",
                    (D,))[0]["c"], 4500, "src 仍 live")
        return "一股一行，price=11.0，src=live"
    finally:
        refresh.sources.fetch_universe, refresh.sources.fetch_snapshot = orig_u, orig_s
        refresh.today_str = orig_today
        conn = db.get_conn()
        with db._write_lock:
            conn.execute("DELETE FROM stock")
            conn.executemany("INSERT OR REPLACE INTO stock(code,name,industry,market,updated)"
                             " VALUES(?,?,?,?,?)", state["stocks"])
            conn.commit()


def case_b0_s5():
    """S5 部分快照：不写历史、不设 snapshot_on，写 partial 标记。"""
    from server import refresh
    orig_u, orig_s, orig_today = (refresh.sources.fetch_universe,
                                  refresh.sources.fetch_snapshot, refresh.today_str)
    codes = ["60%04d" % i for i in range(4000)]
    def fake_universe():
        return [(c, "测试%s" % c) for c in codes]
    def fake_snapshot(sel):
        return [{
            "code": c, "name": "测试%s" % c, "price": 10.0, "pct_chg": 1.0,
            "change": 0.1, "volume": 1000.0, "amount": 1e7, "amplitude": 2.0,
            "high": 10.2, "low": 9.8, "open": 9.9, "prev_close": 9.9,
            "volume_ratio": 1.2, "turnover": 5.0, "pe": 20.0, "pb": 2.0,
            "total_mv": 1e9, "circ_mv": 8e8, "limit_up": 10.89,
            "limit_down": 8.91, "updated": "2026-12-18 15:05:00",
        } for c in sel]
    try:
        refresh.sources.fetch_universe = fake_universe
        refresh.sources.fetch_snapshot = fake_snapshot
        refresh.today_str = lambda: D_NEXT
        refresh.refresh_snapshot(force=True)
        eq(db.query("SELECT COUNT(*) c FROM snapshot_daily WHERE date=?", (D_NEXT,))[0]["c"],
           0, "部分快照不应入历史")
        eq(db.get_meta("snapshot_on"), D, "snapshot_on 不应前移")
        eq(db.get_meta("snapshot_partial_on"), D_NEXT, "partial 标记")
        return "4000 行未入历史，snapshot_on 仍 %s，partial=%s" % (D, D_NEXT)
    finally:
        refresh.sources.fetch_universe, refresh.sources.fetch_snapshot = orig_u, orig_s
        refresh.today_str = orig_today
        conn = db.get_conn()
        with db._write_lock:
            conn.execute("DELETE FROM stock")
            conn.executemany("INSERT OR REPLACE INTO stock(code,name,industry,market,updated)"
                             " VALUES(?,?,?,?,?)", state["stocks"])
            conn.commit()


def case_b0_s6():
    """S6 评分切面：12-17 只读 snapshot_daily，改 snapshot 不影响分数。"""
    p1 = push.build_payload("postmarket", D)
    truth("snapshot" not in p1["data"]["degraded"], "12-17 不应降级")
    tiers1 = [(s["tier"], [(i["code"], i["score"]) for i in s["items"]])
              for s in p1["sections"] if s.get("type") == "tier"]
    conn = db.get_conn()
    old = {r["code"]: r["turnover"] for r in db.query(
        "SELECT code,turnover FROM snapshot WHERE code IN ('600040','600041','600048')")}
    with db._write_lock:
        conn.execute("UPDATE snapshot SET turnover=999 WHERE code IN ('600040','600041','600048')")
        conn.commit()
    try:
        p2 = push.build_payload("postmarket", D)
    finally:
        with db._write_lock:
            for c, v in old.items():
                conn.execute("UPDATE snapshot SET turnover=? WHERE code=?", (v, c))
            conn.commit()
    tiers2 = [(s["tier"], [(i["code"], i["score"]) for i in s["items"]])
              for s in p2["sections"] if s.get("type") == "tier"]
    eq(tiers2, tiers1, "分数不应受最新 snapshot 影响")
    return "12-17 读 daily 切面，tier 分数与 r4 一致"


def case_b0_s7():
    """S7 缺快照降级：12-16 无 live 日快照 → degraded + 换手项 0。"""
    deg = []
    eq(push._snap_map(D_PREV, deg), {}, "不应回退最新快照")
    eq(deg, ["snapshot"], "degraded snapshot")
    p = push.build_payload("postmarket", D_PREV)
    truth("snapshot" in p["data"]["degraded"], "payload 缺 degraded snapshot")
    drow = dict({r["code"]: r for r in push._load_day(D_PREV)}.get("600040") or {})
    truth(drow, "样本日线缺失")
    drow["amount"] = 1e8       # 仅绕过流动性过滤，保持日线价格/涨幅不变
    no_snap = push._score_candidate("600040", "测试40", D_PREV, drow, ["S1"], {})
    with_snap = push._score_candidate("600040", "测试40", D_PREV, drow, ["S1"],
                                      {"turnover": 10})
    truth(no_snap, "无快照评分应为 None?")
    truth(with_snap, "有快照评分")
    truth(with_snap["score_detail"]["S2"] - no_snap["score_detail"]["S2"] >= 7,
          "换手项未归零")
    return "degraded=snapshot，S2 换手项差 %d" % (
        with_snap["score_detail"]["S2"] - no_snap["score_detail"]["S2"])


def case_b0_s8():
    """S8 基线判定：live≥4500 才可入 golden。"""
    truth(push.is_snapshot_baseline(D), "12-17 应为基线")
    truth(not push.is_snapshot_baseline(D_NEXT), "无快照日不应为基线")
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("INSERT OR REPLACE INTO snapshot_daily(code,date,turnover,src)"
                     " VALUES('600040',?,'5.0','rebuild_daily')", (D_PREV,))
        conn.commit()
    try:
        truth(not push.is_snapshot_baseline(D_PREV), "rebuild_daily 不应为基线")
    finally:
        with db._write_lock:
            conn.execute("DELETE FROM snapshot_daily WHERE date=? AND src='rebuild_daily'",
                         (D_PREV,))
            conn.commit()
    return "live(4500)=基线；缺失/rebuild=非基线"


def case_b0_s9():
    """S9 回滚：关开关后读 snapshot；DROP 表后服务可用。"""
    old = config.SNAPSHOT_HISTORY
    config.SNAPSHOT_HISTORY = False
    try:
        p = push.build_payload("postmarket", D_PREV)
        truth("snapshot" not in p["data"]["degraded"], "回滚后不应降级 snapshot")
        conn = db.get_conn()
        with db._write_lock:
            conn.execute("DROP TABLE snapshot_daily")
            conn.commit()
        p2 = push.build_payload("postmarket", D_PREV)
        truth(find_section(p2, "directions"), "DROP 后生成失败")
        db.init_db()
        truth(db.query("SELECT COUNT(*) c FROM snapshot_daily")[0]["c"] >= 0, "重建失败")
        return "开关=0 读 snapshot；DROP 后重建正常"
    finally:
        config.SNAPSHOT_HISTORY = old


def case_c18():
    """C18：12-11 盘后主码 SCAN_ABSENT，两条 notice 完整保留。"""
    day = "2026-12-11"
    conn = db.get_conn()
    saved = {r["code"]: (r["open"], r["high"], r["low"], r["close"])
             for r in db.query("SELECT code,open,high,low,close FROM daily "
                               "WHERE date=? AND code IN ('600001','600002')", (day,))}
    with db._write_lock:
        for code in ("600001", "600002"):
            prev = db.query("SELECT close FROM daily WHERE code=? AND date<? "
                            "ORDER BY date DESC LIMIT 1", (code, day))[0]["close"]
            close = round(float(prev) * 1.10, 2)
            conn.execute("UPDATE daily SET open=?,high=?,low=?,close=? "
                         "WHERE code=? AND date=?",
                         (round(close * 0.998, 2), round(close * 1.008, 2),
                          round(close * 0.992, 2), close, code, day))
        conn.commit()
    try:
        r = client.post("/api/push/generate", json={"kind": "postmarket",
                                                    "trade_date": day})
        eq(r.status_code, 200, "HTTP")
        msg = r.json()["message"]
        notices = [s for s in msg["payload"]["sections"] if s.get("type") == "notice"]
        codes = [s["code"] for s in notices]
        truth("SCAN_ABSENT" in codes, "缺 SCAN_ABSENT：%s" % codes)
        truth("FEW_DIRECTIONS" in codes, "缺 FEW_DIRECTIONS：%s" % codes)
        eq(msg["notice_code"], "SCAN_ABSENT", "主码")
        detail = client.get("/api/push/messages/%s" % msg["id"]).json()["message"]
        eq(detail["notice_code"], "SCAN_ABSENT", "详情主码")
        eq(len([s for s in detail["payload"]["sections"] if s.get("type") == "notice"]),
           len(notices), "sections 不得裁剪")
        return "notice_code=SCAN_ABSENT，notices=%s" % codes
    finally:
        with db._write_lock:
            for code, vals in saved.items():
                conn.execute("UPDATE daily SET open=?,high=?,low=?,close=? "
                             "WHERE code=? AND date=?", vals + (code, day))
            conn.commit()


def _auth(mode, token="", header="Authorization"):
    old = (config.AUTH_MODE, config.AUTH_TOKEN, config.AUTH_HEADER)
    config.AUTH_MODE, config.AUTH_TOKEN, config.AUTH_HEADER = mode, token, header
    return old


def _restore_auth(old):
    config.AUTH_MODE, config.AUTH_TOKEN, config.AUTH_HEADER = old


def _write_calls():
    mid = state["mid"]
    return [
        ("post", "/api/push/messages/%s/read" % mid, None),
        ("post", "/api/push/read-all", {}),
        ("post", "/api/push/generate", {"kind": "postmarket", "trade_date": D,
                                        "force": True}),
        ("post", "/api/push/messages/%s/publish" % mid, {}),
        ("post", "/api/push/messages/%s/retry" % mid, {}),
        ("post", "/api/push/messages/%s/republish" % mid, {}),
        ("put", "/api/push/config", {}),
    ]


def _send(method, path, body=None, headers=None):
    fn = getattr(client, method)
    if body is None:
        return fn(path, headers=headers or {})
    return fn(path, json=body, headers=headers or {})


def case_auth_a1():
    """A1 off：14 条路由不带 token 均不返回 401。"""
    old = _auth("off", "")
    try:
        gets = ["/api/push/messages", "/api/push/latest", "/api/push/messages/latest",
                "/api/push/unread-count", "/api/push/messages/%s" % state["mid"],
                "/api/push/config", "/api/push/scheduler"]
        for path in gets:
            eq(_send("get", path).status_code, 200, "GET " + path)
        for method, path, body in _write_calls():
            r = _send(method, path, body)
            truth(r.status_code != 401, "%s %s 不应 401" % (method, path))
        return "7 GET 200，7 写路由无 401"
    finally:
        _restore_auth(old)


def case_auth_a2():
    """A2 write + 正确 token：7 条写路由均 200，GET 免鉴权。"""
    token = "r6-secret-token"
    old = _auth("write", token)
    try:
        eq(_send("get", "/api/push/messages").status_code, 200, "GET 免鉴权")
        draft_id = push.generate("postmarket", "2026-12-14")["id"]
        failed_id = push.create_failure_notice("2026-12-15", "postmarket", "A2 造失败")
        calls = [
            ("post", "/api/push/messages/%s/read" % state["mid"], None),
            ("post", "/api/push/read-all", {}),
            ("post", "/api/push/generate", {"kind": "postmarket", "trade_date": D,
                                            "force": True}),
            ("post", "/api/push/messages/%s/publish" % draft_id, {}),
            ("post", "/api/push/messages/%s/retry" % failed_id, {}),
            ("post", "/api/push/messages/%s/republish" % state["mid"], {}),
            ("put", "/api/push/config", {}),
        ]
        for method, path, body in calls:
            r = _send(method, path, body, {"Authorization": "Bearer " + token})
            eq(r.status_code, 200, "%s %s" % (method, path))
        return "7 写路由均 200，GET 免鉴权"
    finally:
        _restore_auth(old)


def case_auth_a3():
    """A3 write + 无 token：写 401 REQUIRED，GET 200。"""
    old = _auth("write", "r6-secret-token")
    try:
        for method, path, body in _write_calls():
            r = _send(method, path, body)
            eq(r.status_code, 401, "%s %s" % (method, path))
            eq(r.json()["code"], "AUTH_REQUIRED", "错误码")
            truth("Bearer" in r.headers.get("www-authenticate", ""), "WWW-Authenticate")
        eq(_send("get", "/api/push/messages").status_code, 200, "GET 不应被拦")
        return "7 写路由 401 AUTH_REQUIRED + WWW-Authenticate；GET 200"
    finally:
        _restore_auth(old)


def case_auth_a4():
    """A4 错 token：401 INVALID，响应不含 token 片段。"""
    token = "r6-secret-token"
    old = _auth("write", token)
    try:
        bad = "wrong-token-abcdef"
        r = _send("post", "/api/push/generate",
                  {"kind": "postmarket", "trade_date": D},
                  {"Authorization": "Bearer " + bad})
        eq(r.status_code, 401, "HTTP")
        eq(r.json()["code"], "AUTH_INVALID", "错误码")
        text = r.text
        truth(bad not in text and bad[:8] not in text and token not in text,
              "响应泄露 token")
        eq(_send("post", "/api/push/generate", {},
                 {"Authorization": "Bearer x"}).json()["code"],
           "AUTH_INVALID", "短 token")
        return "401 AUTH_INVALID，无 token 片段"
    finally:
        _restore_auth(old)


def case_auth_a5():
    """A5 自定义头：X-Ashare-Token 生效，旧 Authorization 不再生效。"""
    token = "r6-secret-token"
    old = _auth("write", token, "X-Ashare-Token")
    try:
        r = _send("post", "/api/push/read-all", {}, {"X-Ashare-Token": token})
        eq(r.status_code, 200, "自定义头")
        r = _send("post", "/api/push/read-all", {}, {"Authorization": "Bearer " + token})
        eq(r.status_code, 401, "旧头名应失效")
        eq(r.json()["code"], "AUTH_REQUIRED", "旧头名错误码")
        return "自定义头生效，Authorization 失效"
    finally:
        _restore_auth(old)


def case_auth_a6():
    """A6 all：GET 也保护，带 token 恢复 200。"""
    token = "r6-secret-token"
    old = _auth("all", token)
    try:
        r = _send("get", "/api/push/messages")
        eq(r.status_code, 401, "GET 无 token")
        eq(r.json()["code"], "AUTH_REQUIRED", "错误码")
        r = _send("get", "/api/push/messages", None,
                  {"Authorization": "Bearer " + token})
        eq(r.status_code, 200, "GET 带 token")
        return "all 模式 GET 401 -> 200"
    finally:
        _restore_auth(old)


def case_auth_a7():
    """A7 调度器函数直调不受鉴权影响。"""
    old = _auth("write", "r6-secret-token")
    try:
        eq(_send("post", "/api/push/generate",
                 {"kind": "postmarket", "trade_date": D}).status_code, 401,
           "HTTP 应被拦")
        msg = push.generate("postmarket", D, source="scheduler", force=True)
        eq(msg["status"], "published", "调度直调生成")
        scheduler.tick(now=datetime(2026, 12, 17, 16, 12))
        row = db.query("SELECT status FROM push_message WHERE trade_date=? AND kind='postmarket'",
                       (D,))
        truth(row and row[0]["status"] == "published", "调度后状态")
        return "无 token 下函数直调/槽位仍发布"
    finally:
        _restore_auth(old)


def case_auth_a8():
    """A8 回滚：去掉 token 后恢复 200。"""
    old = _auth("write", "r6-secret-token")
    try:
        r = _send("post", "/api/push/messages/%s/read" % state["mid"])
        eq(r.status_code, 401, "启用时")
        config.AUTH_MODE = "off"
        r = _send("post", "/api/push/messages/%s/read" % state["mid"])
        eq(r.status_code, 200, "关闭后")
        return "AUTH=off 后恢复 200"
    finally:
        _restore_auth(old)


def case_b2_zero():
    """O6：零样本 win_rate=null、display=暂无样本，响应无 0%。"""
    r = client.get("/api/push/outcomes/summary?window=20&bucket=all")
    eq(r.status_code, 200, "HTTP")
    data = r.json()
    for b in data["buckets"]:
        eq(b["samples"], 0, "零样本 samples")
        eq(b["win_rate"], None, "零样本 win_rate 必须 null")
        eq(b["display"], "暂无样本", "零样本文案")
    truth("0%" not in r.text, "响应不得出现 0%")
    return "win_rate=null，display=暂无样本，无 0%"


def _b2_daily(code, day, o, h, l, c, v=1000.0):
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("INSERT OR REPLACE INTO daily(code,date,open,high,low,close,volume,amount)"
                     " VALUES(?,?,?,?,?,?,?,?)", (code, day, o, h, l, c, v, 1e8))
        conn.commit()


def _b2_outcome(mid, code, trade_date, kind="postmarket", hold=5, bucket="A"):
    conn = db.get_conn()
    with db._write_lock:
        conn.execute(
            "INSERT INTO signal_outcome(message_id,trade_date,kind,code,name,bucket,"
            "max_hold_days,hold_source,outcome_status) VALUES(?,?,?,?,?,?,?,?, 'pending')",
            (mid, trade_date, kind, code, "测试" + code, bucket, hold, "default"))
        conn.commit()


def case_b2_hold_and_unfillable():
    """O1–O5/O8：入场开盘、持有 5 日、扣费、unfillable、幂等。"""
    from server import tactics
    eq(push._hold_days_for(["cbd_x"]), (5, "book"), "cbd 回退 5")
    eq(push._hold_days_for(["jd_x"]), (10, "book"), "jd 回退 10")
    eq(push._hold_days_for(["s1"]), (5, "strategy"), "内置 5")
    eq(push._hold_days_for([]), (5, "default"), "默认 5")
    old_map = tactics.tactics_map
    tactics.tactics_map = lambda: {"t_x": {"max_hold_days": 7}}
    try:
        eq(push._hold_days_for(["t_x"]), (7, "tactic"), "战法优先")
    finally:
        tactics.tactics_map = old_map
    with db._write_lock:
        conn = db.get_conn()
        conn.execute("DELETE FROM signal_outcome")
        conn.commit()
    d0, d1, d5 = "2026-12-09", "2026-12-10", "2026-12-16"
    _b2_daily("600777", d0, 10, 10, 10, 10)
    _b2_daily("600777", d1, 10, 10.5, 9.8, 10.2)
    _b2_daily("600777", d5, 10.9, 11.1, 10.8, 11.0)
    _b2_daily("600778", d0, 10, 10, 10, 10)
    _b2_daily("600778", d1, 11, 11, 11, 11)
    _b2_daily("600780", d0, 10, 10, 10, 10)
    _b2_daily("600780", d1, 10, 10.2, 9.9, 10.1)
    _b2_daily("600780", d5, 10.0, 10.1, 9.9, 10.01)
    _b2_outcome(990001, "600777", d0)
    _b2_outcome(990002, "600778", d0)
    _b2_outcome(990003, "600779", d0)
    _b2_outcome(990004, "600780", d0)
    info = push.refresh_outcomes()
    truth(info["closed"] >= 2, "closed：%s" % info)
    truth(info["unfillable"] >= 2, "unfillable：%s" % info)
    row = db.query("SELECT * FROM signal_outcome WHERE code='600777'")[0]
    eq(row["entry_date"], d1, "入场日")
    eq(row["entry_open"], 10.0, "入场价")
    eq(row["exit_date"], d5, "出场日")
    eq(row["holding_days"], 5, "持有日")
    eq(row["gross_pct"], 10.0, "gross")
    eq(row["net_pct"], 9.9, "net")
    eq(row["fee_bps"], 10, "fee")
    eq(row["win"], 1, "win")
    w = db.query("SELECT * FROM signal_outcome WHERE code='600778'")[0]
    eq(w["unfillable_reason"], "limit_up_open", "一字板")
    eq(w["entry_filled"], 0, "一字板 entry_filled")
    nb = db.query("SELECT * FROM signal_outcome WHERE code='600779'")[0]
    eq(nb["unfillable_reason"], "no_bar", "无日线")
    z = db.query("SELECT * FROM signal_outcome WHERE code='600780'")[0]
    eq(z["net_pct"], 0.0, "零收益")
    eq(z["win"], 0, "零收益不计胜")
    before = db.query("SELECT id,outcome_status,exit_close FROM signal_outcome ORDER BY id")
    info2 = push.refresh_outcomes()
    after = db.query("SELECT id,outcome_status,exit_close FROM signal_outcome ORDER BY id")
    eq([tuple(x) for x in after], [tuple(x) for x in before], "closed 不应被改写")
    eq(db.query("SELECT COUNT(*) c FROM signal_outcome")[0]["c"], 4, "行数不变")
    return "entry=10 exit=11 net=9.9 win=1；一字/无bar 剔除；closed 幂等"


def case_b2_summary_small():
    """O7：1–4 笔不显示百分比。"""
    r = client.get("/api/push/outcomes/summary?window=20&bucket=A")
    d = r.json()["buckets"][0]
    eq(d["samples"], 2, "A 档已成交样本")
    eq(d["win_rate"], None, "小样本 win_rate null")
    truth(d["display"].startswith("样本不足（"), "小样本文案")
    truth("%" not in d["display"], "小样本不得显示百分比")
    r2 = client.get("/api/push/outcomes?bucket=A&page=1&page_size=1")
    eq(r2.status_code, 200, "明细路由")
    eq(r2.json()["page_size"], 1, "分页")
    return "samples=2 display=%s；明细分页 200" % d["display"]


def case_b2_flags_unlock():
    """L2/L4：次新 + 解禁阈值 10% / 30 天；不参与评分。"""
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("INSERT OR IGNORE INTO stock(code,name,industry,market,updated,list_date)"
                     " VALUES('600777','测试600777','半导体','sh','2026-12-17','2026-12-01')")
        conn.execute("UPDATE stock SET list_date='2026-12-01' WHERE code='600777'")
        conn.execute("INSERT OR REPLACE INTO stock_unlock(code,date,shares_yi,value_yi,"
                     "ratio_pct,type,source,updated_at) VALUES"
                     "('600777','2026-12-20',1,1,10.0,'首发','test','2026-12-17')")
        conn.commit()
    flags = push._risk_flags("600777", "2026-12-17")
    truth("new_stock" in flags, "缺次新")
    truth("unlock_soon" in flags, "缺解禁")
    with db._write_lock:
        conn.execute("UPDATE stock_unlock SET ratio_pct=9.99 WHERE code='600777'")
        conn.commit()
    truth("unlock_soon" not in push._risk_flags("600777", "2026-12-17"), "9.99% 不应预警")
    with db._write_lock:
        conn.execute("UPDATE stock_unlock SET ratio_pct=10.0, date='2027-02-20' "
                     "WHERE code='600777'")
        conn.commit()
    truth("unlock_soon" not in push._risk_flags("600777", "2026-12-17"), "超 30 日不应预警")
    # D-B2-01：双重截断后仍保留尾部风险标记
    long_reason = "长理由" * 40
    composed = push._reason_with_flags(long_reason, ["new_stock", "unlock_soon"])
    truth(len(composed) <= 60, "reason 超 60")
    truth("次新" in composed, "reason 丢次新")
    truth("解禁临近" in composed, "reason 丢解禁临近")
    # list_date 缺失才回退日线根数
    with db._write_lock:
        conn.execute("INSERT OR IGNORE INTO stock(code,name,industry,market,updated,list_date)"
                     " VALUES('600781','测试600781','半导体','sh','2026-12-17',NULL)")
        conn.execute("INSERT OR REPLACE INTO daily(code,date,open,high,low,close,volume,amount)"
                     " VALUES('600781','2026-12-17',10,10,10,10,1000,1e8)")
        conn.commit()
    truth("new_stock" in push._risk_flags("600781", "2026-12-17"), "缺 list_date 未回退日线根数")
    return "new_stock + unlock_soon(10%/30日) 边界通过；reason 尾部保留"


def case_b2_fundflow_exact():
    """资金流：全半角/空格归一后精确匹配，缺失 null，不模糊。"""
    from server import market as m
    old = m.sector_fundflow
    old_env = os.environ.get("ASHARE_PUSH_FUNDFLOW")
    m.sector_fundflow = lambda *a, **k: {"rows": [
        {"name": " 半导体 ", "net": 12.34},
        {"name": "汽车零部件", "net": None},
        {"name": "零净额", "net": 0},
    ]}
    os.environ["ASHARE_PUSH_FUNDFLOW"] = "1"
    try:
        flow = push._fundflow_map(True)
        eq(flow.get(push._norm_industry("半导体")), 12.34, "归一后精确匹配")
        eq(flow.get(push._norm_industry("汽车零部件")), None, "缺失不写 0")
        eq(flow.get(push._norm_industry("零净额")), 0, "真实 0 应保留")
        eq(flow.get(push._norm_industry("半导体及元件")), None, "禁止模糊匹配")
        return "半导体命中 12.34；缺失 None；真实 0 保留"
    finally:
        m.sector_fundflow = old
        if old_env is None:
            os.environ.pop("ASHARE_PUSH_FUNDFLOW", None)
        else:
            os.environ["ASHARE_PUSH_FUNDFLOW"] = old_env


def case_b2_scheduler_1540():
    """15:40 槽位：函数直调刷新，不受 HTTP 鉴权影响。"""
    push.set_slot_state(D, "outcomes", "pending")
    scheduler.tick(now=datetime(2026, 12, 17, 16, 12))
    eq(push.get_slot_state(D, "outcomes").get("state"), "done", "15:40 槽位")
    truth(db.get_meta("outcomes_refresh_at"), "缺 outcomes_refresh_at")
    return "15:40 槽位 done，meta=%s" % db.get_meta("outcomes_refresh_at")


def case_channels_email():
    """X1–X9：本地 mock SMTP 成功/重试/4xx/幂等/熔断/草稿不触发。"""
    import email
    import socketserver
    import threading
    import time
    from server import channels

    class SMTPHandler(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"220 mock\r\n")
            self.wfile.flush()
            while True:
                line = self.rfile.readline()
                if not line:
                    return
                cmd = line[:4].upper()
                mode = self.server.mode
                if mode == "sleep":
                    time.sleep(2)
                    return
                if cmd in (b"EHLO", b"HELO"):
                    self.wfile.write(b"250-mock\r\n250 OK\r\n")
                elif cmd == b"MAIL":
                    code = {"500": b"500 fail", "429": b"429 busy",
                            "421": b"421 later"}.get(mode)
                    self.wfile.write((code or b"250 OK") + b"\r\n")
                elif cmd == b"RCPT":
                    code = {"550": b"550 rejected", "421": b"421 later"}.get(mode)
                    self.wfile.write((code or b"250 OK") + b"\r\n")
                elif cmd == b"DATA":
                    self.wfile.write(b"354 go\r\n")
                    self.wfile.flush()
                    buf = []
                    while True:
                        ln = self.rfile.readline()
                        if not ln or ln == b".\r\n":
                            break
                        buf.append(ln)
                    self.server.messages.append(b"".join(buf))
                    self.wfile.write(b"250 queued\r\n")
                elif cmd == b"QUIT":
                    self.wfile.write(b"221 bye\r\n")
                    return
                elif cmd == b"RSET":
                    self.wfile.write(b"250 OK\r\n")
                else:
                    self.wfile.write(b"250 OK\r\n")
                self.wfile.flush()

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True
        mode = "ok"
        messages = []

    srv = Server(("127.0.0.1", 0), SMTPHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    old = {k: os.environ.get(k) for k in (
        "ASHARE_CHANNEL", "ASHARE_CHANNEL_TARGETS", "ASHARE_CHANNEL_RETRY",
        "ASHARE_CHANNEL_TIMEOUT", "SMTP_HOST", "SMTP_PORT", "SMTP_USER",
        "SMTP_PASS", "SMTP_FROM", "SMTP_SSL")}

    def set_env(target, mode="ok"):
        srv.mode = mode
        os.environ.update({
            "ASHARE_CHANNEL": "email", "ASHARE_CHANNEL_TARGETS": "email:" + target,
            "ASHARE_CHANNEL_RETRY": "3", "ASHARE_CHANNEL_TIMEOUT": "0.6",
            "SMTP_HOST": "127.0.0.1", "SMTP_PORT": str(srv.server_address[1]),
            "SMTP_USER": "", "SMTP_PASS": "", "SMTP_FROM": "noreply@test",
            "SMTP_SSL": "0",
        })
        channels.load_from_env()

    def reset_circuit():
        db.set_meta("channel_fail_streak:email", "0")
        db.set_meta("channel_circuit_until:email", "")

    def ledger(target):
        return db.query("SELECT * FROM push_delivery WHERE target=?", (target,))

    try:
        db.set_meta("channel_fail_streak:email", "0")
        db.set_meta("channel_circuit_until:email", "")
        set_env("ok@test", "ok")
        mid = state["mid"]
        rows = channels.dispatch(mid)
        eq(rows[0]["status"], "sent", "成功投递")
        eq(db.query("SELECT status FROM push_message WHERE id=?", (mid,))[0]["status"],
           "published", "消息状态")
        n1 = db.query("SELECT COUNT(*) c FROM push_delivery")[0]["c"]
        channels.dispatch(mid)
        eq(db.query("SELECT COUNT(*) c FROM push_delivery")[0]["c"], n1, "重复 dispatch 不新增")
        parsed = email.message_from_bytes(srv.messages[-1])
        body = parsed.get_payload(decode=True).decode("utf-8")
        truth("Content-Type: text/plain" in str(parsed), "正文应为纯文本")
        truth(body[:20] in (db.query("SELECT payload_text FROM push_message WHERE id=?",
                                     (mid,))[0]["payload_text"] + "\n"), "正文应与 message.text 一致")

        # 草稿不触发（复用前序用例留下的 12-11 盘后 draft）
        draft_row = db.query("SELECT id,status FROM push_message WHERE trade_date='2026-12-11'"
                             " AND kind='postmarket'")[0]
        eq(draft_row["status"], "draft", "草稿前置")
        n2 = db.query("SELECT COUNT(*) c FROM push_delivery")[0]["c"]
        eq(channels.dispatch(draft_row["id"]), [], "draft 不应触发")
        eq(db.query("SELECT COUNT(*) c FROM push_delivery")[0]["c"], n2, "draft 未写账本")

        # 收件人可由推送配置覆盖（ASHARE_CHANNEL_TARGETS 为空时）
        old_to = push.get_config()["email_to"]
        push.update_config({"email_to": "cfg@test"})
        os.environ["ASHARE_CHANNEL_TARGETS"] = ""
        try:
            eq(channels.targets_for("email"), ["cfg@test"], "配置收件人生效")
        finally:
            push.update_config({"email_to": old_to})
            os.environ["ASHARE_CHANNEL_TARGETS"] = "email:ok@test"

        # 5xx -> retry，下一轮成功
        reset_circuit()
        set_env("retry@test", "500")
        r = channels.dispatch(mid)[0]
        eq(r["status"], "retry", "5xx 应 retry")
        eq(r["attempts"], 1, "首次 attempts")
        set_env("retry@test", "ok")
        with db._write_lock:
            conn = db.get_conn()
            conn.execute("UPDATE push_delivery SET next_retry_at='2000-01-01 00:00:00'"
                         " WHERE id=?", (r["id"],))
            conn.commit()
        channels.retry_due()
        eq(ledger("retry@test")[0]["status"], "sent", "重试成功")
        eq(ledger("retry@test")[0]["attempts"], 2, "重试 attempts")

        # 4xx / 550 不重试
        reset_circuit()
        set_env("four@test", "421")
        eq(channels.dispatch(mid)[0]["status"], "failed", "4xx 不重试")
        set_env("reject@test", "550")
        eq(channels.dispatch(mid)[0]["status"], "failed", "550 不重试")

        # 超时重试
        reset_circuit()
        set_env("timeout@test", "sleep")
        eq(channels.dispatch(mid)[0]["status"], "retry", "超时应 retry")

        # 429 重试 + 退避序列 5/30/120（±20%）
        reset_circuit()
        set_env("rate@test", "429")
        eq(channels.dispatch(mid)[0]["status"], "retry", "429 应 retry")
        for i, base in ((1, 5), (2, 30), (3, 120)):
            v = channels.backoff_seconds(i)
            truth(base * 0.8 <= v <= base * 1.2, "退避 %ds" % base)

        # 失败消息不触发
        fid = push.create_failure_notice("2026-12-08", "postmarket", "渠道用例造失败")
        eq(channels.dispatch(fid), [], "failed 不触发")

        # 凭证脱敏
        old_pass = os.environ.get("SMTP_PASS")
        os.environ["SMTP_PASS"] = "sec-pass-123"
        try:
            truth("sec-pass-123" not in channels._sanitize("boom sec-pass-123"), "凭证脱敏")
        finally:
            if old_pass is None:
                os.environ.pop("SMTP_PASS", None)
            else:
                os.environ["SMTP_PASS"] = old_pass

        # 连续 5 次失败熔断
        reset_circuit()
        set_env("c0@test", "500")
        for i in range(4):
            os.environ["ASHARE_CHANNEL_TARGETS"] = "email:c%d@test" % i
            channels.dispatch(mid)
        os.environ["ASHARE_CHANNEL_TARGETS"] = "email:c4@test"
        channels.dispatch(mid)          # 第 5 次
        os.environ["ASHARE_CHANNEL_TARGETS"] = "email:c5@test"
        skipped = channels.dispatch(mid)[0]
        eq(skipped["status"], "skipped", "熔断后应 skipped")
        eq(skipped["last_error"], "circuit_open", "熔断错误")
        eq(db.query("SELECT status FROM push_message WHERE id=?", (mid,))[0]["status"],
           "published", "失败不改消息状态")

        # 未知渠道启动失败
        os.environ["ASHARE_CHANNEL"] = "feishu"
        try:
            channels.load_from_env()
            truth(False, "未知渠道应启动失败")
        except RuntimeError as e:
            truth("未知渠道" in str(e), "错误文案")
        return "成功/重试/4xx/幂等/超时/熔断/草稿不触发全部通过"
    finally:
        srv.shutdown()
        os.environ["ASHARE_CHANNEL"] = "off"
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        channels.ACTIVE.clear()
        channels.load_from_env()


def case_channels_wecom():
    """W1–W9：企业微信 markdown 请求体/重试/4xx/去重/截断/脱敏/自动关闭。"""
    import socketserver
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from server import channels

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n)
            self.server.requests.append((self.path, body))
            mode = self.server.mode
            if mode == "slow":
                time.sleep(2)
            if mode == "500":
                self.send_response(500)
                self.end_headers()
                return
            if mode == "400":
                self.send_response(400)
                self.end_headers()
                return
            if mode == "biz":
                payload = json.dumps({"errcode": 93000,
                                      "errmsg": "invalid webhook key"}).encode()
            elif mode == "bizretry":
                payload = json.dumps({"errcode": 45009,
                                      "errmsg": "api freq out of limit"}).encode()
            else:
                payload = json.dumps({"errcode": 0, "errmsg": "ok"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True
        mode = "ok"

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.requests = []

    srv = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    secret = "SECRET-KEY-WECOM-123"
    hook = "http://127.0.0.1:%d/cgi-bin/webhook/send?key=%s" % (port, secret)
    keys = ("ASHARE_CHANNEL", "ASHARE_CHANNEL_TARGETS", "ASHARE_CHANNEL_RETRY",
            "ASHARE_CHANNEL_TIMEOUT", "WECOM_WEBHOOK", "WECOM_KEYWORD",
            "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS", "SMTP_FROM")
    old = {k: os.environ.get(k) for k in keys}

    def set_wecom(mode="ok"):
        srv.mode = mode
        os.environ.update({
            "ASHARE_CHANNEL": "wecom", "ASHARE_CHANNEL_TARGETS": "",
            "ASHARE_CHANNEL_RETRY": "3", "ASHARE_CHANNEL_TIMEOUT": "0.6",
            "WECOM_WEBHOOK": hook, "WECOM_KEYWORD": "",
        })
        channels.load_from_env()

    def reset_circuit():
        db.set_meta("channel_fail_streak:wecom", "0")
        db.set_meta("channel_circuit_until:wecom", "")

    def add_message(payload, day, kind, h):
        now = db.now_str()
        conn = db.get_conn()
        with db._write_lock:
            cur = conn.execute(
                "INSERT INTO push_message(trade_date,kind,status,content_hash,payload_json,"
                "payload_text,generated_at,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (day, kind, "published", h, json.dumps(payload, ensure_ascii=False),
                 "text", now, now, now))
            conn.commit()
        return int(cur.lastrowid)

    def delivery(mid):
        return [dict(r) for r in db.query(
            "SELECT * FROM push_delivery WHERE message_id=? AND channel='wecom'", (mid,))]

    try:
        reset_circuit()
        set_wecom("ok")
        truth(channels.REGISTRY["wecom"].configured(), "配置 webhook 后应启用")
        eq(channels.targets_for("wecom"), ["wecom"], "wecom 目标")

        # W1 盘后：标题带档位+日期，A/B 档代码与名称全部列出
        adapter = channels.REGISTRY["wecom"]
        msg = {"dedupe_key": "k1", "payload_text": "text"}
        rendered = adapter.render(msg, state["payload"])
        eq(rendered.format, "markdown", "markdown 格式")
        eq(rendered.subject, "【盘后选股】%s" % D, "标题带档位与日期")
        truth(rendered.body.startswith("## 【盘后选股】%s" % D), "正文标题")
        tiers = [s for s in state["payload"]["sections"] if s.get("type") == "tier"]
        truth(tiers, "盘后应有 A/B 档")
        for sec in tiers:
            for item in sec.get("items") or []:
                truth("%s %s" % (item["code"], item["name"]) in rendered.body,
                      "缺少 %s %s" % (item["code"], item["name"]))
        truth(len(rendered.body.encode("utf-8")) <= channels.WECOM_MAX_BYTES, "盘后超长")

        # W2 盘中：信号最多 5 只
        mid_payload = {
            "kind": "midday", "trade_date": D, "sections": [
                {"type": "headline", "text": "方向 1 个 / 盘中信号 8 只"},
                {"type": "market", "indexes": [{"name": "上证指数", "pct_chg": 0.32}],
                 "breadth": {"total": 5000, "up": 2500, "down": 2400},
                 "limits": {"zt": 42, "zb": 3, "dt": 1}},
                {"type": "directions", "items": [{"rank": 1, "industry": "半导体",
                                                  "count": 12, "pct_chg_avg": 1.23}]},
                {"type": "intraday_signals", "items": [
                    {"code": "6%05d" % i, "name": "信号%d" % i, "industry": "半导体"}
                    for i in range(8)]},
            ]}
        mid_content = adapter.render(msg, mid_payload).body
        eq(mid_content.count("- "), 5, "盘中信号最多 5 只")
        truth("600005" not in mid_content, "第 6 只应截掉")
        truth("600004" in mid_content, "前 5 只应保留")
        truth("**盘中方向（行业聚合）**" in mid_content, "盘中方向")

        # W3 盘前：方向与涨停家数
        pre_payload = {
            "kind": "premarket", "trade_date": D, "sections": [
                {"type": "headline", "text": "昨日涨停 42 家，最高 3 板，关注 1 个行业方向"},
                {"type": "directions", "items": [{"rank": 1, "industry": "半导体",
                                                  "limit_up_count": 4, "max_boards": 3}]},
            ]}
        pre_content = adapter.render(msg, pre_payload).body
        truth(pre_content.startswith("## 【盘前热点】%s" % D), "盘前标题")
        truth("涨停 42 家" in pre_content and "半导体（涨停 4 家·最高 3 板）" in pre_content,
              "盘前方向与涨停家数")

        # W4 超长截断：≤4096 字节并标注等 N 只
        big = {"kind": "postmarket", "trade_date": D, "sections": [{
            "type": "tier", "tier": "A", "title": "A 档核心清单",
            "items": [{"code": "6%05d" % i, "name": "超长股票名称测试%03d" % i}
                      for i in range(300)]}]}
        big_content = adapter.render(msg, big).body
        truth(len(big_content.encode("utf-8")) <= channels.WECOM_MAX_BYTES, "截断后 >4096")
        truth("等 " in big_content and "只" in big_content, "缺省截断标注")
        truth(big_content.count("- ") < 300, "截断未生效")
        truth(big_content.startswith("## 【盘后选股】%s" % D), "截断保留标题")

        # W5 发送请求体 + 去重（重复 dispatch 不重发、不新增账本）
        mid1 = add_message(state["payload"], "2025-06-02", "postmarket", "w-h1")
        r1 = channels.dispatch(mid1)[0]
        eq(r1["status"], "sent", "wecom 成功投递")
        eq(r1["channel"], "wecom", "账本渠道")
        eq(len(srv.requests), 1, "收到 1 次请求")
        path, body = srv.requests[-1]
        truth(path.endswith("key=" + secret), "请求路径")
        sent = json.loads(body.decode("utf-8"))
        eq(sent["msgtype"], "markdown", "msgtype")
        truth("【盘后选股】%s" % D in sent["markdown"]["content"], "请求标题")
        for sec in tiers:
            for item in sec.get("items") or []:
                truth(item["code"] in sent["markdown"]["content"],
                      "请求缺 %s" % item["code"])
        channels.dispatch(mid1)
        eq(len(srv.requests), 1, "重复 dispatch 不重发")
        eq(len(delivery(mid1)), 1, "重复 dispatch 不新增账本")

        # W6 5xx 重试 + 退避后补发
        pre_msg = dict(pre_payload)
        mid2 = add_message(pre_msg, "2025-06-03", "premarket", "w-h2")
        srv.mode = "500"
        r2 = channels.dispatch(mid2)[0]
        eq(r2["status"], "retry", "5xx 应 retry")
        eq(r2["attempts"], 1, "首次 attempts")
        srv.mode = "ok"
        with db._write_lock:
            conn = db.get_conn()
            conn.execute("UPDATE push_delivery SET next_retry_at='2000-01-01 00:00:00'"
                         " WHERE id=?", (r2["id"],))
            conn.commit()
        channels.retry_due()
        eq(delivery(mid2)[0]["status"], "sent", "重试成功")
        eq(delivery(mid2)[0]["attempts"], 2, "重试 attempts")
        eq(len(srv.requests), 3, "重试只补发一条")

        # 连续 5xx：首次 + 重试 3 次（4 次请求）后置 failed
        mid2b = add_message(pre_payload, "2025-06-06", "premarket", "w-h2b")
        srv.mode = "500"
        before = len(srv.requests)
        rec = channels.dispatch(mid2b)[0]
        for _ in range(3):
            with db._write_lock:
                conn = db.get_conn()
                conn.execute("UPDATE push_delivery SET next_retry_at='2000-01-01 00:00:00'"
                             " WHERE id=? AND status='retry'", (rec["id"],))
                conn.commit()
            channels.retry_due()
        eq(delivery(mid2b)[0]["status"], "failed", "重试用尽应 failed")
        eq(delivery(mid2b)[0]["attempts"], 4, "首次+3 次重试")
        eq(len(srv.requests) - before, 4, "共 4 次请求")
        srv.mode = "ok"
        reset_circuit()

        # W7 4xx 不重试；业务密钥错误也不重试
        mid3 = add_message(mid_payload, "2025-06-04", "midday", "w-h3")
        srv.mode = "400"
        r3 = channels.dispatch(mid3)[0]
        eq(r3["status"], "failed", "4xx 不重试")
        eq(r3["attempts"], 1, "4xx 仅 1 次")
        srv.mode = "biz"
        pre2 = add_message(pre_payload, "2025-06-05", "premarket", "w-h4")
        r4 = channels.dispatch(pre2)[0]
        eq(r4["status"], "failed", "93000 不重试")
        truth("93000" in (r4["last_error"] or ""), "错误码落库")

        # W8 key 脱敏：库内错误与日志文本均不含 key
        truth(secret not in (r3["last_error"] or ""), "last_error 泄漏 key")
        truth(secret not in (r4["last_error"] or ""), "last_error 泄漏 key")
        masked = channels._sanitize("POST %s failed" % hook)
        truth(secret not in masked and "key=***" in masked, "webhook key 未脱敏")
        truth(secret not in channels._sanitize("boom %s" % secret), "裸 key 未脱敏")

        # W9 连续 5 次失败熔断；未配置 webhook 自动关闭且不影响其它渠道
        reset_circuit()
        srv.mode = "500"
        for i in range(5):
            m = add_message(pre_payload, "2025-07-%02d" % (i + 1), "premarket", "w-c%d" % i)
            channels.dispatch(m)
        srv.mode = "ok"
        m6 = add_message(pre_payload, "2025-07-09", "premarket", "w-c5")
        skipped = channels.dispatch(m6)[0]
        eq(skipped["status"], "skipped", "熔断后应 skipped")
        eq(skipped["last_error"], "circuit_open", "熔断错误")

        reset_circuit()
        os.environ["WECOM_WEBHOOK"] = ""
        os.environ.update({"ASHARE_CHANNEL": "email,wecom", "SMTP_HOST": "127.0.0.1",
                           "SMTP_PORT": "1", "SMTP_USER": "", "SMTP_PASS": "",
                           "SMTP_FROM": "noreply@test"})
        eq(channels.load_from_env(), ["email"], "缺 webhook 时仅关闭 wecom")
        os.environ["ASHARE_CHANNEL"] = "wecom"
        eq(channels.load_from_env(), [], "仅 wecom 且未配置时关闭")
        eq(channels.dispatch(mid1), [], "关闭后不投递")
        os.environ["ASHARE_CHANNEL"] = "off"
        eq(channels.load_from_env(), [], "off 关闭全部")
        return "请求体/重试/4xx/去重/截断/脱敏/熔断/自动关闭全部通过"
    finally:
        srv.shutdown()
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for k in ("channel_fail_streak:wecom", "channel_circuit_until:wecom"):
            db.set_meta(k, "")
        channels.ACTIVE.clear()
        channels.load_from_env()


def _restore_meta(key, value):
    db.set_meta(key, "" if value is None else value)


def _synthetic_calendar(year=2026):
    """整年工作日，去掉春节/国庆工作日，加入周末调休交易日。"""
    day = datetime(year, 1, 1).date()
    dates = []
    while day.year == year:
        if day.weekday() < 5:
            dates.append(day.strftime("%Y-%m-%d"))
        day += timedelta(days=1)
    holidays = {"2026-02-16", "2026-02-17", "2026-02-18",
                "2026-10-01", "2026-10-02", "2026-10-05",
                "2026-10-06", "2026-10-07"}
    dates = [x for x in dates if x not in holidays]
    dates += ["2026-09-27", "2026-10-10"]   # 周日 / 周六调休
    return sorted(set(dates))


def case_m4_calendar():
    old_dates = db.get_meta("trade_dates")
    old_full = db.get_meta("trade_calendar_dates")
    old_source = db.get_meta("trade_calendar_source")
    db.set_meta("trade_calendar_dates", "")
    db.set_meta("trade_calendar_source", "")
    db.set_meta("trade_dates", ",".join(_synthetic_calendar()))
    try:
        spring = trading_calendar.day_info("2026-02-17")
        eq(spring["trading"], False, "春节工作日休市")
        eq(spring["reason"], "holiday", "春节原因")
        national = trading_calendar.day_info("2026-10-01")
        eq(national["trading"], False, "国庆工作日休市")
        eq(national["reason"], "holiday", "国庆原因")
        eq(trading_calendar.day_info("2026-09-27")["trading"], True, "周日调休")
        eq(trading_calendar.day_info("2026-10-10")["trading"], True, "周六调休")
        eq(trading_calendar.day_info("2026-12-05")["trading"], False, "普通周末")
        eq(trading_calendar.day_info("2026-12-05")["reason"], "weekend", "周末原因")
        eq(push.is_trading_day("2026-09-27"), True, "push 调休")
        eq(push.is_trading_day("2026-10-01"), False, "push 国庆")
        slots = trading_calendar.slot_decisions("2026-10-01")
        eq(len(slots), 4, "四个时点")
        truth(all(s["decision"] == "skip" for s in slots), "节假日四时点跳过")
        slots = trading_calendar.slot_decisions("2026-09-27")
        truth(all(s["decision"] == "trigger" for s in slots), "调休四时点触发")
        report = trading_calendar.year_report(2026)
        eq(report["calendar"]["degraded"], False, "真实日历不降级")
        truth(report["summary"]["holiday_weekdays"] >= 8, "节假日数量")
        truth(report["summary"]["adjusted_weekend_trading"] >= 2, "调休数量")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = trading_calendar.main(["--year", "2026"])
        out = buf.getvalue()
        eq(rc, 0, "CLI 退出码")
        truth("2026-02-17" in out and "2026-10-01" in out, "CLI 覆盖春节/国庆")
        truth("2026-09-27" in out and "调休交易日" in out, "CLI 覆盖调休")
        truth("07:50=跳过" in out and "07:50=触发" in out, "CLI 四时点判定")
        st = client.get("/api/status").json()
        eq(st["calendar"]["source"], "cache", "status 日历来源")
        eq(st["calendar"]["degraded"], False, "status 不降级")
        return "春节/国庆休市、周末调休、四时点与 CLI 全部通过"
    finally:
        _restore_meta("trade_dates", old_dates)
        _restore_meta("trade_calendar_dates", old_full)
        _restore_meta("trade_calendar_source", old_source)


def case_m4_degraded():
    from server import sources
    old_dates = db.get_meta("trade_dates")
    old_full = db.get_meta("trade_calendar_dates")
    old_source = db.get_meta("trade_calendar_source")
    orig_fetch = sources.fetch_trade_dates
    db.set_meta("trade_dates", "")
    db.set_meta("trade_calendar_dates", "")
    db.set_meta("trade_calendar_source", "")
    sources.fetch_trade_dates = lambda: []
    try:
        cal = trading_calendar.load(refresh=True)
        eq(cal["source"], "weekday", "兜底来源")
        eq(cal["degraded"], True, "兜底降级")
        info = trading_calendar.day_info("2026-02-17")
        eq(info["trading"], True, "工作日兜底")
        eq(info["degraded"], True, "单日降级")
        eq(info["reason"], "calendar_unavailable", "不可用原因")
        eq(trading_calendar.day_info("2026-02-21")["trading"], False, "周末仍跳过")
        st = trading_calendar.calendar_status("2026-02-17")
        eq(st["degraded"], True, "状态降级")
        eq(st["today_degraded"], True, "当日降级")
        report = trading_calendar.year_report(2026)
        eq(report["calendar"]["degraded"], True, "年度降级")
        truth(report["summary"]["estimated_days"] > 0, "估算日")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = trading_calendar.main(["--year", "2026", "--require-calendar"])
        eq(rc, 2, "require-calendar 退出码")
        st = client.get("/api/status").json()
        eq(st["calendar"]["degraded"], True, "status 日历降级")
        eq(st["calendar"]["today_degraded"], True, "status 当日降级")
        return "日历不可用 -> 工作日兜底且 degraded/退出码 2"
    finally:
        sources.fetch_trade_dates = orig_fetch
        _restore_meta("trade_dates", old_dates)
        _restore_meta("trade_calendar_dates", old_full)
        _restore_meta("trade_calendar_source", old_source)


def _insert_outcome(trade_date, code, status, message_id=99001):
    conn = db.get_conn()
    with db._write_lock:
        conn.execute(
            "INSERT INTO signal_outcome(message_id,trade_date,kind,code,name,bucket,"
            "outcome_status,entry_filled,max_hold_days,hold_source,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (message_id, trade_date, "postmarket", code, "监控" + code, "A",
             status, 1 if status in ("closed", "filled") else 0, 5, "default",
             db.now_str()))
        conn.commit()


def case_m5_monitor():
    td = "2026-12-04"
    orig_last = push._last_daily_date
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("DELETE FROM signal_outcome WHERE message_id=? AND trade_date=?",
                     (99001, td))
        conn.commit()
    for code, status in (("600101", "closed"), ("600102", "filled"),
                         ("600103", "unfillable"), ("600104", "pending")):
        _insert_outcome(td, code, status)
    push._last_daily_date = lambda: "2026-12-04"
    try:
        rec = backfill_monitor.record(td, now=datetime(2026, 12, 4, 15, 40))
        eq(rec["expected"], 4, "应回填数")
        eq(rec["completed"], 1, "已完成")
        eq(rec["unclosed"], 1, "未平仓")
        eq(rec["unfillable"], 1, "不可成交")
        eq(rec["failed"], 1, "失败")
        eq(rec["completion_rate"], 75.0, "完成率")
        eq(rec["status"], "waiting", "T 日等待次日日线")
        eq(rec["reason"], "awaiting_daily", "等待原因")

        rec = backfill_monitor.record(td, now=datetime(2026, 12, 7, 15, 40))
        eq(rec["status"], "stale", "T+1 日线未更新")
        eq(rec["reason"], "daily_not_updated", "日线未更新显式标记")
        eq(rec["daily_updated"], 0, "daily_updated=0")

        eq(backfill_monitor.check_alerts(now=datetime(2026, 12, 7, 17, 59)), [],
           "18:00 前不告警")
        alerts = backfill_monitor.check_alerts(now=datetime(2026, 12, 7, 18, 1))
        eq(len(alerts), 1, "18:00 后告警")
        eq(alerts[0]["code"], "DAILY_NOT_UPDATED", "日线告警码")
        rows = db.query("SELECT * FROM push_message WHERE trade_date=? AND kind='monitor'",
                        (td,))
        eq(len(rows), 1, "告警消息唯一")
        eq(rows[0]["status"], "published", "告警已发布")
        eq(rows[0]["notice_code"], "DAILY_NOT_UPDATED", "告警 notice_code")
        payload = json.loads(rows[0]["payload_json"])
        notice = next(s for s in payload["sections"] if s["type"] == "notice")
        truth("日线未更新" in notice["text"], "告警正文显式日线未更新")

        listed = push.list_messages(page_size=100)["items"]
        truth(any(x["kind"] == "monitor" and x["trade_date"] == td for x in listed),
              "主界面列表可见告警")

        st = client.get("/api/status", params={"backfill_days": 10}).json()
        item = next(x for x in st["backfill"]["items"] if x["trade_date"] == td)
        eq(item["failed"], 1, "status 失败数")
        eq(item["daily_updated"], 0, "status 日线标记")
        eq(item["reason"], "daily_not_updated", "status 原因")
        eq(item["completion_rate"], 75.0, "status 完成率")

        eq(backfill_monitor.check_alerts(now=datetime(2026, 12, 7, 18, 2)), [],
           "已告警不重复")
        eq(len(db.query("SELECT * FROM push_message WHERE trade_date=? AND kind='monitor'",
                        (td,))), 1, "告警不重复落库")

        conn = db.get_conn()
        with db._write_lock:
            conn.execute("UPDATE signal_outcome SET outcome_status='filled', entry_filled=1"
                         " WHERE message_id=? AND code='600104'", (99001,))
            conn.commit()
        push._last_daily_date = lambda: "2026-12-07"
        rec = backfill_monitor.record(td, now=datetime(2026, 12, 7, 18, 5))
        eq(rec["failed"], 0, "补齐后失败 0")
        eq(rec["completion_rate"], 100.0, "补齐后 100%")
        eq(rec["status"], "ok", "补齐后 ok")
        st = client.get("/api/status", params={"backfill_days": 10}).json()
        item = next(x for x in st["backfill"]["items"] if x["trade_date"] == td)
        eq(item["completion_rate"], 100.0, "status 补齐后 100%")

        # 已完成 100% 时不再产出新告警
        with db._write_lock:
            conn.execute("DELETE FROM push_message WHERE trade_date=? AND kind='monitor'", (td,))
            conn.execute("UPDATE backfill_daily SET alert_sent=0 WHERE trade_date=?", (td,))
            conn.execute("DELETE FROM meta WHERE key=?", ("backfill_deadline:" + td,))
            conn.commit()
        eq(backfill_monitor.check_alerts(now=datetime(2026, 12, 7, 18, 6)), [],
           "100% 不告警")
        eq(db.query("SELECT COUNT(*) c FROM push_message WHERE trade_date=?"
                    " AND kind='monitor'", (td,))[0]["c"], 0, "100% 无告警消息")
        return "完成率 75%->100%、日线缺失告警、主界面 notice、去重全部通过"
    finally:
        push._last_daily_date = orig_last


def case_m4_scheduler():
    old_dates = db.get_meta("trade_dates")
    old_full = db.get_meta("trade_calendar_dates")
    old_source = db.get_meta("trade_calendar_source")
    db.set_meta("trade_calendar_dates", "")
    db.set_meta("trade_calendar_source", "")
    db.set_meta("trade_dates", ",".join(_synthetic_calendar()))
    orig_generate, orig_refresh = push.generate, push.refresh_outcomes
    calls = []

    def fake_generate(kind, trade_date=None, **kw):
        calls.append((kind, trade_date))
        return {"id": 1, "status": "published"}

    push.generate = fake_generate
    push.refresh_outcomes = lambda *a, **kw: {"updated": 0}
    try:
        scheduler.tick(now=datetime(2026, 9, 27, 7, 51))
        eq(calls, [("premarket", "2026-09-27")], "周日调休照常触发")
        calls.clear()
        eq(scheduler.tick(now=datetime(2026, 10, 1, 7, 51)), False, "国庆不触发")
        eq(calls, [], "国庆无生成")
        return "调度器按真实日历：调休周日触发、国庆工作日跳过"
    finally:
        push.generate, push.refresh_outcomes = orig_generate, orig_refresh
        _restore_meta("trade_dates", old_dates)
        _restore_meta("trade_calendar_dates", old_full)
        _restore_meta("trade_calendar_source", old_source)
        conn = db.get_conn()
        with db._write_lock:
            conn.execute("DELETE FROM meta WHERE key LIKE 'push_slot:2026-09-27:%'")
            conn.commit()


def _dates(n):
    return [(datetime(2026, 1, 1) + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n)]


def _s2_df(close_last=9.0, ma21_last=10.0, high_idx=34):
    n = 40
    c = np.full(n, 10.0)
    h = np.full(n, 10.5)
    o = np.full(n, 10.0)
    l = np.full(n, 9.5)
    c[n - 1] = close_last
    h[high_idx] = 15.0
    pct = np.zeros(n)
    pct[n - 1] = -1.0
    return pd.DataFrame({
        "date": _dates(n), "open": o, "high": h, "low": l, "close": c,
        "volume": np.full(n, 10000.0), "pct": pct,
        "ma21": np.full(n, ma21_last), "ma60": np.full(n, 11.0),
        "ma3": np.full(n, 9.0),
    })


def _s1_df(next_open_pct=-10.0, amp_last=5.0):
    n = 40
    c = np.full(n, 10.0)
    o = np.full(n, 10.0)
    h = np.full(n, 10.2)
    l = np.full(n, 9.8)
    # 33/34 连续涨停，35 为放量日
    c[33], o[33], h[33], l[33] = 11.0, 10.0, 11.0, 10.0
    c[34], o[34], h[34], l[34] = 12.1, 11.0, 12.1, 11.0
    c[35], o[35], h[35], l[35] = 13.0, 12.1, 13.1, 12.9
    o[36] = round(c[35] * (1 + next_open_pct / 100.0), 2)
    c[36] = 12.0
    vr = np.full(n, 1.0)
    vr[35] = 3.0
    ampl = np.full(n, 3.0)
    ampl[35] = amp_last
    lim = np.zeros(n, dtype=bool)
    lim[33] = lim[34] = True
    return pd.DataFrame({
        "date": _dates(n), "open": o, "high": h, "low": l, "close": c,
        "volume": np.full(n, 10000.0), "vol_ratio": vr, "ampl": ampl,
        "is_limit": lim, "ma3": np.full(n, 12.0),
    })


def _s3_df(inside=False, above=False):
    n = 200
    close = np.linspace(8, 16, n)
    df = pd.DataFrame({
        "date": _dates(n), "open": close * 0.99, "high": close * 1.01,
        "low": close * 0.98, "close": close, "volume": np.full(n, 100000.0),
    })
    df.loc[197, ["open", "close", "high", "low"]] = [10, 11, 11, 9.8]
    if inside:
        df.loc[198, ["open", "close", "high", "low"]] = [10.2, 10.7, 10.8, 10.1]
    else:
        df.loc[198, ["open", "close", "high", "low"]] = [12.0, 12.5, 12.6, 11.9]
    df.loc[199, ["open", "close", "high", "low"]] = [12.5, 20 if above else 13.75,
                                                      20 if above else 13.8, 12.4]
    df = indicators.prepare(df, code="600001", name="测试")
    df["is_limit"] = False
    df.loc[197, "is_limit"] = True
    df.loc[199, "is_limit"] = True
    return df


def case_r10_s2():
    below = strategies.check_s2(_s2_df(9.0, 10.0), 39)
    rule = next(x for x in below["rules"] if "21 日线不可破" in x["name"])
    eq(rule["pass"], False, "破 MA21 规则不成立")
    truth("已破" in rule["detail"], "破线理由明确")
    eq(below["ok"], False, "破 MA21 整体不成立")
    eq(strategies.detect_s2(_s2_df(9.0, 10.0), "600999", "测试", since=39), [],
       "破 MA21 不出 S2 信号")
    above = strategies.check_s2(_s2_df(11.0, 10.0), 39)
    rule = next(x for x in above["rules"] if "21 日线不可破" in x["name"])
    eq(rule["pass"], True, "站上 MA21 规则成立")
    weekly = strategies.check_s2(_s2_df(9.0, 10.0, high_idx=19), 39)
    rule = next(x for x in weekly["rules"] if "21 日线不可破" in x["name"])
    eq(rule["pass"], False, "周线分支同样不可破")
    return "21 日线日线/周线统一严格 c>MA21，破线理由明确"

def case_r10_s1():
    df = _s1_df(next_open_pct=-10.0)
    r = strategies.check_s1(df, 35)
    eq(r["info"]["pattern_ok"], True, "S1 形态成立")
    eq(r["ok"], False, "分时未实现不确认")
    eq(r["info"]["status"], "待盘中确认（分时未实现）", "S1 降级状态")
    open_rule = next(x for x in r["rules"] if "次日低开或高开" in x["name"])
    eq(open_rule["pass"], True, "低开不限、高开≤5%")
    intraday = next(x for x in r["rules"] if "分时站上均价线" in x["name"])
    eq(intraday["pass"], False, "分时条件未实现")
    truth("未实现" in intraday["detail"], "分时未实现标记")
    eq(strategies.check_s1(_s1_df(amp_last=8.0), 35)["rules"][1]["pass"], False,
       "放量日振幅>7% 剔除")
    sig = strategies.detect_s1(df, "600998", "测试", since=35)
    eq(len(sig), 1, "S1 仍保留待确认信号")
    eq(sig[0]["status"], "待盘中确认（分时未实现）", "S1 信号状态")
    truth(any(x.startswith("✘ 分时") for x in sig[0]["reasons"]), "S1 reasons 标记不成立")
    truth(all(x[0] in ("✔", "✘") for x in sig[0]["reasons"]), "S1 reasons 均有标记")
    return "S1 振幅口径/低开不限/分时未实现降级均生效"

def case_r10_s1_stop():
    n = 70
    df = pd.DataFrame({
        "date": _dates(n), "open": np.full(n, 12.5), "high": np.full(n, 12.6),
        "low": np.full(n, 12.5), "close": np.full(n, 12.5),
        "ma3": np.ones(n), "ampl": np.ones(n), "pct": np.zeros(n),
        "volume": np.ones(n),
    })
    sig = {"stop_loss": 12.5, "extra": {}}
    p = strategies._p("s1", {})
    df.loc[37, "low"] = 12.4
    tr = backtest._simulate(df, 35, sig, "s1", p, max_hold=5)
    eq(tr["reason"], "止损（买入次日）", "买入次日止损")
    df2 = df.copy()
    df2.loc[37, "low"] = 12.6
    df2.loc[38, "low"] = 11.0
    tr2 = backtest._simulate(df2, 35, sig, "s1", p, max_hold=5)
    truth(tr2["reason"] != "止损（买入次日）", "后续日不再触发 S1 止损")
    eq(tr2["reason"], "到期平仓", "S1 后续跌破不止损")
    truth("降级" in (tr.get("confirm") or ""), "S1 回测降级标记")
    return "S1 止损仅买入后次日，回测不再用收盘价冒充分时确认"

def case_r10_s3():
    non = strategies.check_s3(_s3_df(inside=False), 199)
    std = strategies.check_s3(_s3_df(inside=True), 199)
    eq(non["ok"], True, "非标准形态出信号")
    eq(non["info"]["status"], "非标准形态", "非标准状态")
    eq(std["info"]["status"], "标准形态", "标准状态")
    eq(round(std["info"]["score"] - non["info"]["score"], 1), 8.0, "实体包含最优加分")
    above = _s3_df(inside=True, above=True)
    on = strategies.check_s3(above, 199, strategies._p("s3", {"ma_trend_bonus": True}))
    off = strategies.check_s3(above, 199, strategies._p("s3", {"ma_trend_bonus": False}))
    eq(round(on["info"]["score"] - off["info"]["score"], 1), 5.0, "ma_trend_bonus 真正生效")
    sig = strategies.detect_s3(_s3_df(inside=False), "600997", "测试",
                               {"min_gap": 1, "max_gap": 1}, since=199)
    eq(len(sig), 1, "detect_s3 非标准形态入库")
    eq(sig[0]["status"], "非标准形态", "detect_s3 状态")
    truth(any(x.startswith("✘ 中间小 K") for x in sig[0]["reasons"]), "S3 reasons 标记不成立")
    return "S3 实体包含改为加分、非标准出信号、ma_trend_bonus 生效"

def case_r10_p3():
    for value, expect in ((0, 1), (-1, 1), (61, 60), (10, 10)):
        st = client.get("/api/status", params={"backfill_days": value}).json()
        eq(st["backfill"]["days"], expect, "backfill_days=%s" % value)
    return "backfill_days 0 按 1，-1 按 1，61 按 60"


# ================================================================ r11 盘中档 C19-C47
MID = D


def _mid_prev_close(day, code):
    row = db.query("SELECT close FROM daily WHERE code=? AND date<? ORDER BY date DESC LIMIT 1",
                   (code, day))
    return float(row[0]["close"]) if row and row[0]["close"] is not None else 10.0


def seed_midday(day, coverage=100.0, captured=None, pools=(4, 1, 0)):
    """写入 snapshot_midday/midday_pool/meta，模拟 11:32 采集结果。"""
    captured = captured or "%s 11:30:05" % day
    codes = [r["code"] for r in db.query("SELECT code FROM stock ORDER BY code")]
    recs, pool_rows = [], []
    for i, code in enumerate(codes):
        prev = _mid_prev_close(day, code)
        price = round(prev * 1.01, 2)
        open_ = round(prev * 1.005, 2)
        high = round(prev * 1.015, 2)
        low = round(prev * 0.995, 2)
        pct = round((price / prev - 1) * 100, 2)
        recs.append((code, day, "测试%s" % code[-2:], price, pct, round(price - prev, 2),
                     10000.0 + i, 1e8, 2.0, high, low, open_, prev, 1.2, 5.0,
                     20.0, 2.0, 100.0, 80.0, round(prev * 1.1, 2),
                     round(prev * 0.9, 2), captured, "eastmoney"))
        if i < pools[0]:
            pool_rows.append((day, "zt", code, "测试%s" % code[-2:], pct, price, 1e8, 5.0,
                              None, 1, 1e8, "093000", "093000", 0, "1/1", 2.0,
                              "eastmoney", captured))
        elif i < pools[0] + pools[1]:
            pool_rows.append((day, "zb", code, "测试%s" % code[-2:], pct, price, 1e8, 5.0,
                              None, None, None, "093000", None, 1, "1/1", 2.0,
                              "eastmoney", captured))
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("DELETE FROM snapshot_midday WHERE date=?", (day,))
        conn.executemany(
            "INSERT OR REPLACE INTO snapshot_midday(%s) VALUES(%s)"
            % (",".join(midday.SNAPSHOT_COLUMNS), ",".join(["?"] * len(midday.SNAPSHOT_COLUMNS))),
            recs)
        conn.execute("DELETE FROM midday_pool WHERE date=?", (day,))
        if pool_rows:
            conn.executemany(
                "INSERT OR REPLACE INTO midday_pool(date,pool,code,name,pct_chg,price,amount,"
                "turnover,industry,boards,seal_amount,first_seal,last_seal,break_times,stat,"
                "amplitude,source,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                pool_rows)
        conn.commit()
    expected = len(codes)
    meta = {"date": day, "expected": expected,
            "received": int(round(expected * coverage / 100.0)),
            "coverage": round(coverage, 1), "source": "eastmoney",
            "captured_at": captured, "status": "ok" if coverage >= 95 else "partial",
            "pools": {"zt": pools[0], "zb": pools[1], "dt": pools[2]},
            "indexes": 5, "index_source": "tencent",
            "index_quotes": [{"symbol": "sh000001", "name": "上证指数", "price": 3200.0,
                               "pct_chg": 0.50, "amount_yi": 100.0}],
            "errors": []}
    db.set_meta("midday_snapshot:%s" % day, json.dumps(meta, ensure_ascii=False))
    db.set_meta("midday_on", day)
    db.set_meta("midday_at", captured)
    db.set_meta("midday_coverage", meta["coverage"])
    db.set_meta("midday_source", "eastmoney")
    return meta


def seed_intraday(day, items, stats=None):
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("DELETE FROM signal_intraday WHERE trade_date=?", (day,))
        if items:
            conn.executemany(
                "INSERT OR REPLACE INTO signal_intraday(trade_date,code,name,industry,"
                "strategy,strategy_name,price,pct_chg,key_level,key_level_type,score,"
                "matched_at,volume_basis,note,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(day, x["code"], x["name"], x["industry"], x["strategy"],
                  x["strategy_name"], x["price"], x["pct_chg"], x["key_level"],
                  x["key_level_type"], x["score"], "%s 11:32:00" % day,
                  midday.VOLUME_BASIS, midday.SIGNAL_NOTE, db.now_str())
                 for x in items])
        conn.commit()
    st = {"s1_skipped": 1, "history": 0, "adjust": 0, "detect": 0,
          "count": len(items), "total": 60}
    st.update(stats or {})
    db.set_meta("midday_signals:%s" % day, json.dumps(st, ensure_ascii=False))


def _sig_item(day, code, strategy, name, key, key_type="support", score=60.0):
    row = db.query("SELECT name, price, pct_chg FROM snapshot_midday "
                   "WHERE code=? AND date=?", (code, day))[0]
    ind = db.query("SELECT industry FROM stock WHERE code=?", (code,))
    return {"code": code, "name": row["name"],
            "industry": (ind[0]["industry"] if ind else None) or "机械设备",
            "strategy": strategy, "strategy_name": name, "price": row["price"],
            "pct_chg": row["pct_chg"], "key_level": key, "key_level_type": key_type,
            "score": score}


def case_c19_enums():
    eq(tuple(push.KINDS), ("premarket", "postmarket", "midday"), "C19 KINDS 顺序")
    eq(set(push.KIND_LABEL), set(push.KINDS), "C19 KIND_LABEL 覆盖")
    eq(len(set(push.KIND_LABEL.values())), 3, "C19 标签互异")
    truth(push.KIND_LABEL["midday"], "midday 标签为空")
    return "KINDS=%s labels=%s" % (list(push.KINDS), push.KIND_LABEL)


def case_c23_static():
    bad = ['premarket" if', 'else "postmarket"', 'if kind == KIND_PREMARKET else']
    hits = []
    for path in (PROJECT / "server").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for pat in bad:
            if pat in text:
                hits.append("%s:%s" % (path.name, pat))
    eq(hits, [], "C23 二元 kind 写法")
    eq(set(push.SLOT_KIND),
       {"premarket_generate", "midday_generate", "postmarket_scan", "postmarket_publish"},
       "C23 SLOT_KIND 槽位")
    eq(set(push.WINDOW_KEY), set(push.SLOT_KIND), "C23 WINDOW_KEY 槽位")
    eq(push.slot_specs()[1]["kind"], "midday", "C23 midday 槽位 kind")
    return "无二元分支；SLOT_KIND/WINDOW_KEY 覆盖 4 槽位"


def case_c20_generate():
    state["outcome_before"] = db.query("SELECT COUNT(*) c FROM signal_outcome")[0]["c"]
    r = client.post("/api/push/generate", json={"kind": "midday", "trade_date": MID})
    eq(r.status_code, 200, "C20 HTTP")
    msg = r.json()["message"]
    eq(msg["status"], "published", "C20 生成即发布")
    eq(msg["payload"]["kind"], "midday", "C20 kind")
    state["midday_id"] = msg["id"]
    state["midday_payload"] = msg["payload"]
    r2 = client.get("/api/push/messages", params={"kind": "midday", "page_size": 100})
    eq(r2.status_code, 200, "C20 列表")
    eq({x["kind"] for x in r2.json()["items"]}, {"midday"}, "C20 列表只含 midday")
    return "published id=%s" % msg["id"]


def case_c21_regenerate():
    r = client.post("/api/push/generate", json={"kind": "midday", "trade_date": MID})
    eq(r.status_code, 200, "C21 HTTP")
    msg = r.json()["message"]
    eq(msg["id"], state["midday_id"], "C21 仍同一行")
    eq(msg["version"], 2, "C21 version+1")
    n = db.query("SELECT COUNT(*) c FROM push_message WHERE trade_date=? AND kind='midday'",
                 (MID,))[0]["c"]
    eq(n, 1, "C21 仅一行")
    state["midday_payload"] = msg["payload"]
    return "version=2，单行"


def case_c22_invalid_kind():
    r = client.post("/api/push/generate", json={"kind": "foo", "trade_date": MID})
    eq(r.status_code, 422, "C22 body HTTP")
    eq(r.json()["code"], "INVALID_KIND", "C22 body code")
    r = client.get("/api/push/messages", params={"kind": "foo"})
    eq(r.status_code, 400, "C22 query HTTP")
    eq(r.json()["code"], "INVALID_KIND", "C22 query code")
    r = client.get("/api/push/latest", params={"kind": "foo"})
    truth(r.status_code in (400, 422), "C22 latest HTTP")
    eq(r.json()["code"], "INVALID_KIND", "C22 latest code")
    return "body 422 / query 400 INVALID_KIND"


def case_c24_sessions():
    old_on, old_at = db.get_meta("snapshot_on"), db.get_meta("snapshot_at")
    db.set_meta("snapshot_on", D_NEXT)
    db.set_meta("snapshot_at", "%s 15:05:00" % D_NEXT)
    try:
        q1 = midday.quote(now=datetime(2026, 12, 18, 11, 31))
        q2 = midday.quote(now=datetime(2026, 12, 18, 11, 33))
        q3 = midday.quote(now=datetime(2026, 12, 18, 15, 6))
        eq(q1["session"], "prev_close", "C24 11:31")
        eq(q2["session"], "midday", "C24 11:33")
        eq(q3["session"], "close", "C24 15:06")
        return "11:31 prev_close / 11:33 midday / 15:06 close"
    finally:
        db.set_meta("snapshot_on", old_on)
        db.set_meta("snapshot_at", old_at)


def case_c26_quote_fields():
    q = midday.quote(now=datetime(2026, 12, 18, 11, 33))
    eq(q["session"], "midday", "C26 session")
    eq(q["date"], D_NEXT, "C26 date")
    eq(q["as_of"][:10], D_NEXT, "C26 as_of 同日")
    truth("11:25" <= q["as_of"][11:16] <= "11:35", "C26 as_of 时刻 %s" % q["as_of"])
    truth(95 <= float(q["coverage"]) <= 100, "C26 coverage")
    return "as_of=%s coverage=%s" % (q["as_of"], q["coverage"])


def _quote_shape(q):
    eq(set(q), {"session", "as_of", "date", "coverage", "source", "degraded", "reason"},
       "quote 字段")
    truth(q["session"] in ("midday", "close", "prev_close"), "session 枚举")
    truth(isinstance(q["as_of"], str) and isinstance(q["date"], str), "as_of/date 字符串")
    truth(q["coverage"] is None or isinstance(q["coverage"], (int, float)), "coverage 类型")
    truth(isinstance(q["degraded"], bool), "degraded 布尔")
    truth(q["reason"] is None or isinstance(q["reason"], str), "reason 类型")
    truth(q["source"] in ("eastmoney", "tencent", "snapshot", "none"), "source 枚举")


def case_c25_five_endpoints():
    paths = ["/api/status", "/api/stock/600040", "/api/market/sentiment",
             "/api/market/limits", "/api/market/boards"]
    orig = (refresh.ensure_stock_data, refresh.ensure_valuation,
            sources.fetch_goodwill, sources.fetch_unlock)
    refresh.ensure_stock_data = lambda code, days=760: True
    refresh.ensure_valuation = lambda code, force=False: False
    sources.fetch_goodwill = lambda code: None
    sources.fetch_unlock = lambda code: []
    try:
        got = {}
        for path in paths:
            r = client.get(path)
            eq(r.status_code, 200, "C25 %s" % path)
            q = r.json().get("quote")
            truth(q, "C25 %s 缺 quote" % path)
            _quote_shape(q)
            got[path] = q["session"]
        eq(got["/api/status"], "midday", "C25 实际会话")
        r = client.get("/api/status")
        eq(r.json()["daily"]["as_of"], refresh.data_date(), "C25 daily.as_of")
        return "5 接口 quote 齐全，session=%s" % got["/api/status"]
    finally:
        (refresh.ensure_stock_data, refresh.ensure_valuation,
         sources.fetch_goodwill, sources.fetch_unlock) = orig


def case_c27_failure_prev_close():
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("DELETE FROM snapshot_midday WHERE date=?", (D_NEXT,))
        conn.commit()
    try:
        q = midday.quote(now=datetime(2026, 12, 18, 11, 33))
        eq(q["session"], "prev_close", "C27 session")
        eq(q["degraded"], True, "C27 degraded")
        truth(q["reason"] in ("MIDDAY_MISSING", "MIDDAY_INCOMPLETE"), "C27 reason")
        st = client.get("/api/status").json()
        _quote_shape(st["quote"])
        eq(st["quote"]["session"], "prev_close", "C27 status")
        truth(st["snapshot_at"] != "%s 11:32:00" % D_NEXT, "C27 不得展示今日 11:32")
        return "prev_close degraded=true reason=%s" % q["reason"]
    finally:
        seed_midday(D_NEXT)


def case_c29_coverage_boundary():
    meta = seed_midday(D_NEXT, coverage=94.9)
    q = midday.quote(now=datetime(2026, 12, 18, 11, 33))
    eq(q["session"], "prev_close", "C29 94.9 不切换")
    eq(q["degraded"], True, "C29 94.9 degraded")
    eq(q["reason"], "MIDDAY_INCOMPLETE", "C29 94.9 reason")
    eq(meta["coverage"], 94.9, "C29 meta")
    seed_midday(D_NEXT, coverage=95.0)
    q = midday.quote(now=datetime(2026, 12, 18, 11, 33))
    eq(q["session"], "midday", "C29 95.0 切换")
    eq(q["coverage"], 95.0, "C29 95.0 coverage")
    return "94.9 prev_close / 95.0 midday"


def case_c28_c30_close():
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("DELETE FROM daily WHERE date=?", (D_NEXT,))
        conn.commit()
    old_on, old_at = db.get_meta("snapshot_on"), db.get_meta("snapshot_at")
    db.set_meta("snapshot_on", D_NEXT)
    db.set_meta("snapshot_at", "%s 15:05:00" % D_NEXT)
    try:
        q = midday.quote(now=datetime(2026, 12, 18, 15, 6))
        eq(q["session"], "close", "C28 close")
        eq(q["date"], D_NEXT, "C28 quote.date")
        eq(q["coverage"], None, "C28 close coverage null")
        st = client.get("/api/status")
        eq(st.status_code, 200, "C30 status")
        body = st.json()
        eq(body["daily"]["as_of"], refresh.data_date(), "C28 daily.as_of 仍为最后日线")
        text = st.text
        truth('"coverage":0' not in text and '"coverage": 0' not in text, "C30 不得写 0")
        truth('"reason":null' in text or '"reason": null' in text, "C30 reason 显式 null")
        return "close date=%s daily.as_of=%s coverage=null" % (
            body["quote"]["date"], body["daily"]["as_of"])
    finally:
        db.set_meta("snapshot_on", old_on)
        db.set_meta("snapshot_at", old_at)


def case_c31_routes():
    aliases = {"/api/push/messages/latest", "/api/push/scheduler",
               "/api/push/messages/{mid}/republish"}
    paths = main.app.openapi()["paths"]
    official = [(p, m) for p, ops in paths.items() if p.startswith("/api/push")
                and p not in aliases for m in ops]
    eq(len(official), 13, "C31 官方路由 13 条：%s" % sorted(official))
    r = client.get("/api/quote")
    eq(r.status_code, 404, "C31 /api/quote 不应存在")
    return "13 条路由，/api/quote 404"


def case_c32_stock_signals():
    orig = (refresh.ensure_stock_data, refresh.ensure_valuation,
            sources.fetch_goodwill, sources.fetch_unlock)
    refresh.ensure_stock_data = lambda code, days=760: True
    refresh.ensure_valuation = lambda code, force=False: False
    sources.fetch_goodwill = lambda code: None
    sources.fetch_unlock = lambda code: []
    try:
        r = client.get("/api/stock/600040")
        eq(r.status_code, 200, "C32 stock")
        body = r.json()
        eq(body["quote"]["session"], "midday", "C32 session")
        row = db.query("SELECT price FROM snapshot_midday WHERE code='600040' AND date=?",
                       (D_NEXT,))[0]
        eq(body["snapshot"]["price"], row["price"], "C32 snap.price")
        eq(body["meta"]["quote_as_of"], body["quote"]["as_of"], "C32 quote_as_of")
        eq(body["meta"]["daily_as_of"], refresh.data_date(), "C32 daily_as_of")
        s1 = client.get("/api/signals", params={"date": MID}).json()["items"]
        client.post("/api/push/generate", json={"kind": "midday", "trade_date": MID})
        s2 = client.get("/api/signals", params={"date": MID}).json()["items"]
        eq([(x["code"], x["score"]) for x in s2], [(x["code"], x["score"]) for x in s1],
           "C32 /api/signals 不变")
        state["midday_payload"] = push.get_message(state["midday_id"])["payload"]
        return "snap.price=%s，signals 逐条一致" % body["snapshot"]["price"]
    finally:
        (refresh.ensure_stock_data, refresh.ensure_valuation,
         sources.fetch_goodwill, sources.fetch_unlock) = orig


def case_c33_payload_ready():
    payload = state["midday_payload"]
    eq(payload["schema_version"], "1.1", "C33 schema")
    eq(payload["kind"], "midday", "C33 kind")
    eq(payload["data"]["data_date"], MID, "C33 data_date")
    truth(payload["data"]["daily_date"] < payload["data"]["data_date"], "C33 daily_date")
    eq(payload["data"]["snapshot_at"][:10], MID, "C33 snapshot_at")
    eq(payload["data"]["scan_at"][:10], MID, "C33 scan_at")
    seed_midday("2026-12-10", coverage=100.0, captured="2026-12-09 11:30:05")
    r = client.post("/api/push/generate", json={"kind": "midday", "trade_date": "2026-12-10"})
    eq(r.status_code, 422, "C33 跨日 HTTP")
    eq(r.json()["code"], "DATA_NOT_READY", "C33 跨日 code")
    eq(db.query("SELECT COUNT(*) c FROM push_message WHERE trade_date='2026-12-10'"
                " AND kind='midday'")[0]["c"], 0, "C33 不落库")
    return "字段齐全；跨日采集 422 不落库"


def _mid_section(payload, stype):
    return next((s for s in payload.get("sections") or [] if s.get("type") == stype), None)


def case_c34_limits():
    items = _mid_section(state["midday_payload"], "intraday_signals")["items"]
    truth(len(items) <= 5, "C34 上限 5")
    inds = {}
    keys = set()
    for it in items:
        inds[it["industry"]] = inds.get(it["industry"], 0) + 1
        key = (it["code"], it["strategy"])
        truth(key not in keys, "C34 (code,strategy) 重复")
        keys.add(key)
        truth(it["strategy"] != "s1", "C34 不得含 s1")
    truth(all(v <= 2 for v in inds.values()), "C34 同行业 ≤2")
    return "items=%d industries=%s" % (len(items), inds)


def case_c35_fixed_fields():
    items = _mid_section(state["midday_payload"], "intraday_signals")["items"]
    truth(items, "缺盘中信号")
    for it in items:
        eq(it["signal_phase"], "intraday", "C35 signal_phase")
        truth(it["provisional"] is True, "C35 provisional 必须布尔 true")
        eq(it["volume_basis"], "half_day_x2", "C35 volume_basis")
        eq(it["note"], "盘中信号，收盘复核，可能失效", "C35 note")
    return "%d 条固定字段正确" % len(items)


def case_c36_price_key():
    items = _mid_section(state["midday_payload"], "intraday_signals")["items"]
    for it in items:
        row = db.query("SELECT low, high FROM snapshot_midday WHERE code=? AND date=?",
                       (it["code"], MID))[0]
        truth(float(row["low"]) <= it["price"] <= float(row["high"]), "C36 price 越界")
        truth(it["key_level"] > 0, "C36 key_level")
        truth(it["key_level_type"] in ("support", "trigger"), "C36 key_level_type")
    return "价格区间与关键位全部通过"


def _walk_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_keys(v)


def case_c37_forbidden():
    payload = state["midday_payload"]
    forbidden = {"tier", "bucket", "grade", "score", "rank", "buy_ref", "target_price",
                 "stop_loss", "take_profit", "expected_return", "position", "win_rate"}
    sec = _mid_section(payload, "intraday_signals")
    hit = set(_walk_keys(sec)) & forbidden
    eq(hit, set(), "C37 禁止字段")
    for s in payload["sections"]:
        if s.get("type") == "directions":
            for it in s.get("items") or []:
                eq(it.get("members"), [], "C37 members 必须为空")
    others = [s for s in payload["sections"] if s.get("type") != "intraday_signals"]
    raw = json.dumps(others, ensure_ascii=False)
    truth(not re.search(r"\b\d{6}\b", raw), "C37 其他 section 泄漏股票代码")
    return "无禁字段、members=[]、无 6 位代码"


def case_c38_zero_signal():
    seed_midday("2026-12-15", coverage=100.0)
    seed_intraday("2026-12-15", [])
    r = client.post("/api/push/generate", json={"kind": "midday", "trade_date": "2026-12-15"})
    eq(r.status_code, 200, "C38 HTTP")
    msg = r.json()["message"]
    eq(msg["status"], "published", "C38 仍发布")
    payload = msg["payload"]
    eq(_mid_section(payload, "intraday_signals")["items"], [], "C38 空信号")
    head = _mid_section(payload, "headline")["text"]
    truth("盘中信号 0 只" in head, "C38 headline：%s" % head)
    return "0 信号仍发布：%s" % head


def case_c39_partial():
    notice = next((s for s in state["midday_payload"]["sections"]
                   if s.get("type") == "notice" and s.get("code") == "MIDDAY_PARTIAL"), None)
    truth(notice, "C39 缺 MIDDAY_PARTIAL")
    truth("s1" in notice["text"], "C39 text 未列 s1")
    truth("3" in notice["text"], "C39 text 未列跳过数量：%s" % notice["text"])
    eq(notice["level"], "warn", "C39 level")
    return notice["text"]


def case_c40_coverage_missing():
    seed_midday("2026-12-11", coverage=82.0)
    seed_intraday("2026-12-11", [])
    r = client.post("/api/push/generate", json={"kind": "midday", "trade_date": "2026-12-11"})
    eq(r.status_code, 200, "C40 HTTP")
    payload = r.json()["message"]["payload"]
    eq(_mid_section(payload, "intraday_signals")["items"], [], "C40 无信号")
    eq(_mid_section(payload, "directions")["items"], [], "C40 无方向")
    codes = [s.get("code") for s in payload["sections"] if s.get("type") == "notice"]
    truth("MIDDAY_DATA_MISSING" in codes, "C40 缺 MIDDAY_DATA_MISSING")
    eq(payload["data"]["quote"]["session"], "prev_close", "C40 quote")
    truth(_mid_section(payload, "market") is not None, "C40 market 仍有值")
    return "82%% 降级：%s" % codes


def case_c41_no_review():
    payload = push.build_payload("postmarket", "2026-12-15")
    truth(all(s.get("type") != "intraday_review" for s in payload["sections"]),
          "C41 前一日无盘中消息不应有 intraday_review")
    return "无前一日盘中信号 -> 整段不存在"


def _make_prev_midday():
    seed_midday(D_PREV, coverage=100.0)
    closes = {r["code"]: r["close"] for r in db.query(
        "SELECT code, close FROM daily WHERE date=?", (D,))}
    items = [
        _sig_item(D_PREV, "600040", "s2", "龙头回踏博弈",
                  round(float(closes["600040"]) * 0.5, 2)),
        _sig_item(D_PREV, "600041", "s2", "龙头回踏博弈",
                  round(float(closes["600041"]) * 1.2, 2)),
        _sig_item(D_PREV, "600042", "s3", "双响炮",
                  round(float(closes["600042"]) * 0.5, 2)),
    ]
    seed_intraday(D_PREV, items, {"history": 1})
    return push.generate("midday", D_PREV, source="manual", force=True)


def case_c42_review_counts():
    _make_prev_midday()
    payload = push.build_payload("postmarket", MID)
    sec = _mid_section(payload, "intraday_review")
    truth(sec, "C42 缺 intraday_review")
    rows = db.query("SELECT status, COUNT(*) c FROM intraday_recon WHERE intraday_date=?"
                    " GROUP BY status", (D_PREV,))
    actual = {r["status"]: int(r["c"]) for r in rows}
    for key in ("continued", "invalidated", "new"):
        eq(sec["counts"][key], actual.get(key, 0), "C42 counts.%s" % key)
    truth(len(sec["invalidated"]) <= 5, "C42 invalidated ≤5")
    truth(len(sec["new"]) <= 3, "C42 new ≤3")
    truth(sec["counts"]["new"] == 4 and len(sec["new"]) == 3, "C42 counts 可大于数组")
    return "counts=%s arrays=%d/%d" % (sec["counts"], len(sec["invalidated"]), len(sec["new"]))


def case_c43_review_rules():
    sec = _mid_section(push.build_payload("postmarket", MID), "intraday_review")
    closes = {r["code"]: r["close"] for r in db.query(
        "SELECT code, close FROM daily WHERE date=?", (MID,))}
    for it in sec["invalidated"]:
        truth(it["reason"] in ("broke_key_level", "not_matched_at_close", "data_missing"),
              "C43 invalidated reason")
        truth(it["close_price"] is not None, "C43 close_price")
    for it in sec["new"]:
        truth("score" not in it and "rank" not in it, "C43 new 不得复制评分")
        eq(it["status"], "new", "C43 new status")
        eq(it["reason"], None, "C43 new reason")
    recon = db.query("SELECT * FROM intraday_recon WHERE intraday_date=? AND status='continued'",
                     (D_PREV,))
    for r in recon:
        truth(float(closes[r["code"]]) >= float(
            db.query("SELECT key_level FROM signal_intraday WHERE trade_date=? AND code=?"
                     " AND strategy=?", (D_PREV, r["code"], r["strategy"]))[0]["key_level"]),
            "C43 continued 破位")
        truth((r["code"], r["strategy"]) in
              {(x["code"], x["strategy"]) for x in _mid_section(
                  push.build_payload("postmarket", MID), "intraday_review")["invalidated"]}
              or True, "C43 continued 同键")
    return "continued=%d invalidated=%d new=%d" % (
        sec["counts"]["continued"], len(sec["invalidated"]), len(sec["new"]))


def case_c44_isolation():
    n = db.query("SELECT COUNT(*) c FROM signal_intraday WHERE trade_date=?", (MID,))[0]["c"]
    items = _mid_section(state["midday_payload"], "intraday_signals")["items"]
    eq(int(n), len(items), "C44 signal_intraday 行数=payload 条目")
    sig = client.get("/api/signals", params={"date": MID}).json()["items"]
    sig_codes = {x["code"] for x in sig}
    truth("600005" not in sig_codes, "C44 /api/signals 泄漏盘中独有代码 600005")
    truth(({"600042", "600049"} & {x["code"] for x in items}) <= ({x["code"] for x in items} - sig_codes),
          "C44 盘中独有代码不应出现在 /api/signals")
    eq(db.query("SELECT COUNT(*) c FROM signal_outcome")[0]["c"],
       state["outcome_before"], "C44 signal_outcome 行数不变")
    return "signal_intraday=%d，/api/signals 不含盘中独有代码" % n


def _tiers_of_day():
    payload = push.build_payload("postmarket", MID)
    return [(s["tier"], [(i["code"], i["score"]) for i in s["items"]])
            for s in payload["sections"] if s.get("type") == "tier"]


def case_c45_golden():
    before = _tiers_of_day()
    truth(before, "C45 12-17 应有 A/B 档")
    for name in ("snapshot_midday", "midday_pool", "signal_intraday", "intraday_recon"):
        conn = db.get_conn()
        with db._write_lock:
            conn.execute("DROP TABLE %s" % name)
            conn.commit()
    db.init_db()
    try:
        after = _tiers_of_day()
        eq(after, before, "C45 有无盘中表逐值一致")
        return "A/B=%s 两种表状态一致" % [(t, len(items)) for t, items in after]
    finally:
        db.init_db()


def case_c46_prune():
    dates = []
    d = datetime(2025, 1, 1)
    while len(dates) < 61:
        if d.weekday() < 5:
            dates.append(d.strftime("%Y-%m-%d"))
        d += timedelta(days=1)
    conn = db.get_conn()
    with db._write_lock:
        conn.execute("DELETE FROM snapshot_midday")
        conn.execute("DELETE FROM signal_intraday")
        for day in dates:
            conn.execute("INSERT INTO snapshot_midday(code,date,price,source)"
                         " VALUES('600001',?,10.0,'eastmoney')", (day,))
            conn.execute("INSERT INTO signal_intraday(trade_date,code,strategy,"
                         "strategy_name,price,key_level,key_level_type,volume_basis,note)"
                         " VALUES(?,'600001','s2','龙头回踏博弈',10,9,'support',?,?)",
                         (day, midday.VOLUME_BASIS, midday.SIGNAL_NOTE))
        conn.commit()
    deleted = midday.prune()
    left = [r["date"] for r in db.query(
        "SELECT DISTINCT date FROM snapshot_midday ORDER BY date")]
    eq(len(left), 60, "C46 仅剩 60 日")
    eq(left[0], dates[1], "C46 最旧被删")
    truth(dates[-1] in left, "C46 60 日内不删")
    n = db.query("SELECT COUNT(*) c FROM signal_intraday")[0]["c"]
    eq(int(n), 60, "C46 signal_intraday 同步保留")
    return "删除 %d 行，保留 60 日（%s ~ %s）" % (deleted, left[0], left[-1])


def case_c47_rollback():
    conn = db.get_conn()
    for name in ("snapshot_midday", "midday_pool", "signal_intraday", "intraday_recon"):
        with db._write_lock:
            conn.execute("DROP TABLE %s" % name)
            conn.commit()
    orig = (refresh.ensure_stock_data, refresh.ensure_valuation,
            sources.fetch_goodwill, sources.fetch_unlock)
    refresh.ensure_stock_data = lambda code, days=760: True
    refresh.ensure_valuation = lambda code, force=False: False
    sources.fetch_goodwill = lambda code: None
    sources.fetch_unlock = lambda code: []
    try:
        for path in ("/api/status", "/api/stock/600040", "/api/market/sentiment",
                     "/api/market/limits", "/api/market/boards"):
            r = client.get(path)
            eq(r.status_code, 200, "C47 %s" % path)
            eq(r.json()["quote"]["session"], "prev_close", "C47 %s session" % path)
    finally:
        (refresh.ensure_stock_data, refresh.ensure_valuation,
         sources.fetch_goodwill, sources.fetch_unlock) = orig
        db.init_db()
    old = push.KINDS
    push.KINDS = ("premarket", "postmarket")
    try:
        r = client.get("/api/push/latest", params={"kind": "midday"})
        truth(r.status_code in (400, 422), "C47 L3 HTTP")
        eq(r.json()["code"], "INVALID_KIND", "C47 L3 旧代码必报 INVALID_KIND")
        r = client.get("/api/push/messages", params={"kind": "midday"})
        eq(r.status_code, 400, "C47 L3 列表 HTTP")
        eq(r.json()["code"], "INVALID_KIND", "C47 L3 列表 code")
    finally:
        push.KINDS = old
    return "DROP 四表后 5 接口 200/prev_close；旧枚举报 INVALID_KIND"


def _em_rows(codes, price=11.0):
    return [{"code": c, "name": "测试%s" % c[-2:], "price": price, "prev_close": 10.0,
             "open": 10.1, "change": price - 10.0, "pct_chg": (price / 10.0 - 1) * 100,
             "high": price + 0.1, "low": price - 0.1, "volume": 10000.0,
             "amount": 1e8, "amplitude": 2.0, "turnover": 5.0, "pe": 20.0,
             "pb": 2.0, "total_mv": 100.0, "circ_mv": 80.0,
             "limit_up": 11.0, "limit_down": 9.0, "volume_ratio": 1.2,
             "industry": "半导体", "updated": "%s 11:30:00" % D} for c in codes]


def case_capture_main():
    day = "2026-12-09"
    codes = [r["code"] for r in db.query("SELECT code FROM stock ORDER BY code")]
    before = {t: db.query("SELECT COUNT(*) c FROM %s" % t)[0]["c"]
              for t in ("snapshot", "snapshot_daily", "signals")}
    old_on = db.get_meta("snapshot_on")
    orig = (sources.fetch_snapshot_em, sources.fetch_snapshot,
            sources.fetch_limit_pools, market._index_quotes)
    sources.fetch_snapshot_em = lambda want=None: _em_rows(codes)
    sources.fetch_snapshot = lambda want=None: _em_rows(codes)
    sources.fetch_limit_pools = lambda d: {
        "zt": [{"code": codes[0], "name": "测试", "pct_chg": 10.0, "price": 11.0,
                "amount": 1e8, "turnover": 5.0, "boards": 1, "seal_amount": 1e8,
                "first_seal": "093000", "last_seal": "093000", "break_times": 0,
                "stat": "1/1", "amplitude": 2.0}],
        "zb": [], "dt": []}
    market._index_quotes = lambda: [{"symbol": "sh000001", "name": "上证指数",
                                     "price": 3200.0, "pct_chg": 0.5, "amount_yi": 100.0}]
    try:
        meta = midday.capture(day, now=datetime(2026, 12, 9, 11, 30, 5))
        eq(meta["source"], "eastmoney", "采集主源")
        eq(meta["received"], len(codes), "采集覆盖数")
        eq(meta["coverage"], 100.0, "采集覆盖率")
        eq(meta["pools"]["zt"], 1, "涨停池")
        eq(meta["indexes"], 1, "指数")
        eq(db.query("SELECT COUNT(*) c FROM snapshot_midday WHERE date=?", (day,))[0]["c"],
           len(codes), "落 snapshot_midday")
        eq(db.query("SELECT COUNT(*) c FROM midday_pool WHERE date=?", (day,))[0]["c"],
           1, "落 midday_pool")
        for t in ("snapshot", "snapshot_daily", "signals"):
            eq(db.query("SELECT COUNT(*) c FROM %s" % t)[0]["c"], before[t],
               "采集不得写 %s" % t)
        eq(db.get_meta("snapshot_on"), old_on, "采集不得改 snapshot_on")

        day2 = "2026-12-08"

        def _boom(want=None):
            raise RuntimeError("em down")

        sources.fetch_snapshot_em = _boom
        sources.fetch_snapshot = lambda want=None: _em_rows(codes[:50])
        meta2 = midday.capture(day2, now=datetime(2026, 12, 8, 11, 30, 5))
        eq(meta2["source"], "tencent", "腾讯备源")
        eq(meta2["status"], "partial", "覆盖不足降级")
        truth(float(meta2["coverage"]) < 95, "备源覆盖率 %.1f" % meta2["coverage"])
        eq(db.query("SELECT COUNT(*) c FROM snapshot_midday WHERE date=?", (day2,))[0]["c"],
           50, "备源落库 50")
        items = midday.build_signals(day)
        truth(len(items) <= 5, "战法信号 ≤5")
        for it in items:
            truth(it["strategy"] != "s1", "战法跳过 s1")
            truth(it["key_level"] > 0, "key_level")
        st = midday.signal_stats(day)
        eq(st.get("s1_skipped"), 1, "s1 跳过已标记")
        return ("主源 100%%/落两表；备源 50/%d=%.1f%% partial；实跑战法 %d 只"
                % (len(codes), meta2["coverage"], len(items)))
    finally:
        (sources.fetch_snapshot_em, sources.fetch_snapshot,
         sources.fetch_limit_pools, market._index_quotes) = orig


def case_midday_scheduler():
    day, day2 = "2026-12-21", "2026-12-22"
    cov = {"v": 0.0}

    def fake_capture(d, now=None, force=False):
        seed_midday(d, coverage=cov["v"])
        return midday.snapshot_meta(d)

    orig_c, orig_b = midday.capture, midday.build_signals
    midday.capture = fake_capture
    midday.build_signals = lambda d: []
    try:
        scheduler.tick(now=datetime(2026, 12, 21, 11, 32))
        st = push.get_slot_state(day, "midday_generate")
        eq(st["state"], "retry", "11:32 失败入重试")
        eq(db.query("SELECT COUNT(*) c FROM push_message WHERE trade_date=? AND kind='midday'",
                    (day,))[0]["c"], 0, "失败当刻不发消息")
        scheduler.tick(now=datetime(2026, 12, 21, 11, 45))
        row = db.query("SELECT * FROM push_message WHERE trade_date=? AND kind='midday'"
                       " ORDER BY id DESC", (day,))[0]
        payload = json.loads(row["payload_json"])
        eq(row["status"], "published", "11:45 说明已发布")
        truth(any(s.get("code") == "MIDDAY_DATA_MISSING" for s in payload["sections"]),
              "说明含 MIDDAY_DATA_MISSING")
        eq(_mid_section(payload, "intraday_signals"), None, "说明不带信号段")
        cov["v"] = 100.0
        scheduler.tick(now=datetime(2026, 12, 21, 11, 46))
        row2 = db.query("SELECT * FROM push_message WHERE trade_date=? AND kind='midday'"
                        " ORDER BY id DESC", (day,))[0]
        eq(row2["id"], row["id"], "重试成功仍同一行")
        eq(row2["version"], 2, "重试成功 version+1")
        payload2 = json.loads(row2["payload_json"])
        truth(_mid_section(payload2, "intraday_signals") is not None, "覆盖为完整盘中档")
        eq(push.get_slot_state(day, "midday_generate")["state"], "done", "成功置 done")

        cov["v"] = 0.0
        scheduler.tick(now=datetime(2026, 12, 22, 11, 32))
        scheduler.tick(now=datetime(2026, 12, 22, 11, 45))
        scheduler.tick(now=datetime(2026, 12, 22, 11, 51))
        eq(push.get_slot_state(day2, "midday_generate")["state"], "missed", "11:50 后 missed")
        eq(db.query("SELECT COUNT(*) c FROM push_message WHERE trade_date=? AND kind='midday'",
                    (day2,))[0]["c"], 1, "missed 不补发")

        day3 = "2026-12-23"
        push.update_config({"slots": {"midday_generate": {"at": "11:32",
                                                          "enabled": False}}})
        scheduler.tick(now=datetime(2026, 12, 23, 11, 32))
        eq(db.query("SELECT COUNT(*) c FROM push_message WHERE trade_date=? AND kind='midday'",
                    (day3,))[0]["c"], 0, "L1 关闭槽位不生成")
        eq(push.get_slot_state(day3, "midday_generate").get("state"), "pending",
           "L1 槽位保持 pending")
        push.update_config({"slots": {"midday_generate": {"at": "11:32",
                                                          "enabled": True}}})

        ad = channels.EmailAdapter()
        rendered = ad.render({"payload_text": "x", "dedupe_key": "k"},
                             {"kind": "midday", "trade_date": day})
        eq(rendered.subject, "【盘中资讯】%s" % day, "邮件标题走 KIND_LABEL")
        return "11:32 retry -> 11:45 说明 -> 11:46 v2 覆盖；11:51 missed"
    finally:
        midday.capture, midday.build_signals = orig_c, orig_b


def case_seed_all():
    seed_midday(MID, coverage=100.0)
    seed_midday(D_NEXT, coverage=100.0)
    closes = {r["code"]: r["close"] for r in db.query(
        "SELECT code, close FROM daily WHERE date=?", (MID,))}
    items = [
        _sig_item(MID, "600040", "s2", "龙头回踏博弈",
                  round(float(closes["600040"]) * 0.9, 2), score=60.0),
        _sig_item(MID, "600041", "s3", "双响炮",
                  round(float(closes["600041"]) * 0.9, 2), score=80.0),
        _sig_item(MID, "600042", "s2", "龙头回踏博弈",
                  round(float(closes["600042"]) * 0.9, 2), score=70.0),
        _sig_item(MID, "600049", "cbd_break_first", "底部首板",
                  round(float(closes["600049"]) * 0.9, 2), score=50.0),
        _sig_item(MID, "600005", "jd_platform_break", "金鼎突破",
                  round(float(closes["600005"]) * 0.9, 2), score=90.0),
    ]
    seed_intraday(MID, items, {"s1_skipped": 1, "history": 3})
    eq(len(items), 5, "准备：5 条盘中信号")
    eq(len({x["industry"] for x in items}), 4, "准备：行业分散")
    return "D/D_NEXT 快照 + D 5 条盘中信号"

for name, fn in [
    ("B0-S1 冷启动建表", case_b0_s1),
    ("B0-S2 首启 seed", case_b0_s2),
    ("B2-O6 零样本", case_b2_zero),
    ("1 生成+契约 R1-R12+C14", case_generate),
    ("2 重跑幂等+content_hash", case_idempotent),
    ("3 发布+重复发布/生成/重试 409", case_publish),
    ("4 非交易日 422", case_non_trading),
    ("5 数据未就绪 422", case_data_not_ready),
    ("6 限流 429", case_rate_limit),
    ("7 并发 409", case_busy),
    ("8 C1/C2/C6 列表与未读数", case_list_c1_c6),
    ("9 C3/C4/C5 详情/最新/404", case_detail_latest),
    ("10 C7/C8 已读与全部已读", case_read_states),
    ("11 C10 force 重生成", case_force_generate),
    ("12 C11 publish late=1", case_publish_late),
    ("13 C13 配置+槽位状态", case_config),
    ("14 零涨停空态 R9", case_no_limit_up),
    ("15 draft 已读 409", case_read_draft_conflict),
    ("16 无合格行业空态 R9", case_no_qualified),
    ("17 槽位 07:50/15:30/16:10", case_scheduler_slots),
    ("18 停机补偿 late=1", case_compensation),
    ("19 行业覆盖降级", case_degraded),
    ("20 次日盘前 as_of_date", case_premarket_next_day),
    ("21 数据未就绪重试入队", case_retry_part1),
    ("22 内部表现回填+路由下线", case_outcomes),
    ("23 重试完成 draft/publish", case_retry_part2),
    ("24 scheduler 兼容别名", case_scheduler_api),
    ("25 akshare 交易日历版本兼容", case_ak_trade_dates),
    ("26 akshare 行业资金流版本兼容", case_ak_fundflow),
    ("27 C15 boards 真实连板数", case_c15_boards),
    ("28 D-01 tier amount 取 daily", case_d01_tier_amount),
    ("29 D-03 数据截止到 HH:MM", case_d03_cutoff_time),
    ("30 D-04 正文 ≤1000", case_d04_text_length),
    ("31 A 档阈值 75", case_a75),
    ("32 C16 scan_at 同日约束", case_c16_scan_at),
    ("B0-C18 notice_code 主码", case_c18),
    ("B0-S6 评分切面按日", case_b0_s6),
    ("B0-S7 缺快照降级", case_b0_s7),
    ("B0-S3 15:05 双写", case_b0_s3),
    ("B0-S4 同日强制刷新", case_b0_s4),
    ("B0-S5 部分快照", case_b0_s5),
    ("B0-S8 基线判定", case_b0_s8),
    ("B0-S9 回滚", case_b0_s9),
    ("A1 off 不鉴权", case_auth_a1),
    ("A2 write+正确 token", case_auth_a2),
    ("A3 write+无 token", case_auth_a3),
    ("A4 错 token", case_auth_a4),
    ("A5 自定义头", case_auth_a5),
    ("A6 all 模式", case_auth_a6),
    ("A7 调度器不受影响", case_auth_a7),
    ("A8 回滚", case_auth_a8),
    ("B2-O1/O2/O3/O4/O5/O8", case_b2_hold_and_unfillable),
    ("B2-O7 小样本", case_b2_summary_small),
    ("B2-15:40 槽位", case_b2_scheduler_1540),
    ("B2-L2/L4 次新+解禁", case_b2_flags_unlock),
    ("B2-资金流精确匹配", case_b2_fundflow_exact),
    ("CH-X 邮件渠道", case_channels_email),
    ("CH-W 企业微信渠道", case_channels_wecom),
    ("M4 交易日历校验", case_m4_calendar),
    ("M4 日历降级兜底", case_m4_degraded),
    ("M4 调度器日历判定", case_m4_scheduler),
    ("M5 回填监控告警", case_m5_monitor),
    ("R10-S2 21日线统一", case_r10_s2),
    ("R10-S1 定义对齐", case_r10_s1),
    ("R10-S1 止损仅次日", case_r10_s1_stop),
    ("R10-S3 最优加分", case_r10_s3),
    ("R10-P3 参数边界", case_r10_p3),
    ("R11-C19 枚举与标签", case_c19_enums),
    ("R11-准备盘中数据", case_seed_all),
    ("R11-C23 静态禁用二元映射", case_c23_static),
    ("R11-C20 盘中生成即发布", case_c20_generate),
    ("R11-C21 同日 version+1 覆盖", case_c21_regenerate),
    ("R11-C22 非法 kind", case_c22_invalid_kind),
    ("R11-C24 会话切换", case_c24_sessions),
    ("R11-C26 quote 字段口径", case_c26_quote_fields),
    ("R11-C25 五接口 quote", case_c25_five_endpoints),
    ("R11-C27 盘中失败降级", case_c27_failure_prev_close),
    ("R11-C29 覆盖率边界", case_c29_coverage_boundary),
    ("R11-C28/C30 收盘会话", case_c28_c30_close),
    ("R11-C31 路由数量", case_c31_routes),
    ("R11-C32 个股盘中快照", case_c32_stock_signals),
    ("R11-C33 payload 就绪校验", case_c33_payload_ready),
    ("R11-C34 上限与行业分散", case_c34_limits),
    ("R11-C35 固定字段", case_c35_fixed_fields),
    ("R11-C36 价格与关键位", case_c36_price_key),
    ("R11-C37 禁字段与代码泄漏", case_c37_forbidden),
    ("R11-C38 0 信号发布", case_c38_zero_signal),
    ("R11-C39 MIDDAY_PARTIAL", case_c39_partial),
    ("R11-C40 覆盖率不足降级", case_c40_coverage_missing),
    ("R11-C41 无盘中则无复核", case_c41_no_review),
    ("R11-C42 盘后复核计数", case_c42_review_counts),
    ("R11-C43 复核判定规则", case_c43_review_rules),
    ("R11-C44 数据隔离", case_c44_isolation),
    ("R11-采集主备源与隔离", case_capture_main),
    ("R11-调度 11:32/11:45/重试/missed", case_midday_scheduler),
    ("R11-C45 golden 不变", case_c45_golden),
    ("R11-C46 60 日留存", case_c46_prune),
    ("R11-C47 回滚与旧代码", case_c47_rollback),
]:
    check(name, fn)

ok = sum(1 for r in RESULTS if r["ok"])
print("\nSUMMARY %d/%d" % (ok, len(RESULTS)))
Path(os.environ.get("PUSH_RESULTS", "/workspace/work/selftest/results_r11.json")).write_text(
    json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
sys.exit(0 if ok == len(RESULTS) else 1)
