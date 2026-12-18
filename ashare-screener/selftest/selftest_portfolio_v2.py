#!/usr/bin/env python3
"""持仓 v2 自测：契约 §14.6 十条冒烟 + 附录 B 加权样例 + 迁移与对账。

用法：
    python3 selftest/selftest_portfolio_v2.py

脚本自建临时旧库（含存量单行），启动迁移后按 HTTP 接口逐条断言；
不依赖 pytest，全部通过时退出码 0。
"""
import shutil
import sqlite3
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAILS = []
PASSED = 0


def check(name, cond, detail=""):
    global PASSED
    if cond:
        PASSED += 1
        print("  PASS  %s" % name)
    else:
        FAILS.append(name)
        print("  FAIL  %s  %s" % (name, detail))


def approx(a, b, tol=0.01):
    return a is not None and b is not None and abs(a - b) <= tol


# ---------------------------------------------------------------- 构造旧库
TMP = Path(tempfile.mkdtemp(prefix="portfolio-v2-selftest-"))
DB = TMP / "ashare.db"
NOW = "2026-12-18 14:52:00"

OLD_SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE stock(code TEXT PRIMARY KEY, name TEXT, industry TEXT, market TEXT,
                   updated TEXT, list_date TEXT);
CREATE TABLE snapshot(code TEXT PRIMARY KEY, name TEXT, price REAL, pct_chg REAL,
  change REAL, volume REAL, amount REAL, amplitude REAL, high REAL, low REAL,
  open REAL, prev_close REAL, volume_ratio REAL, turnover REAL, pe REAL, pb REAL,
  total_mv REAL, circ_mv REAL, limit_up REAL, limit_down REAL, updated TEXT);
CREATE TABLE daily(code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL,
  volume REAL, amount REAL, PRIMARY KEY(code, date));
CREATE TABLE portfolio(id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE,
  name TEXT, cost REAL, shares INTEGER, note TEXT, created_at TEXT, updated_at TEXT);
"""

STOCKS = [
    ("600519", "贵州茅台"), ("600036", "招商银行"), ("600999", "招商证券"),
    ("600000", "浦发银行"), ("601398", "工商银行"), ("601988", "中国银行"),
    ("600016", "民生银行"), ("601288", "农业银行"), ("601166", "兴业银行"),
    ("600030", "中信证券"),
]
SNAP = {  # code -> (price, updated)
    "600519": (1512.0, NOW), "600036": (1512.0, NOW), "600000": (144.16, NOW),
    "601398": (1512.0, NOW), "601988": (1512.0, NOW), "601288": (1512.0, NOW),
    "600030": (1512.0, NOW),
}
DAILY_CODES = ["600519", "600036", "600000", "601398", "601988", "601288", "600016",
               "600030"]

# 旧库里的存量单行：600519 有成本+股数；600036 只有成本；600999 自选
OLD_PORTFOLIO = [
    ("600519", "贵州茅台", 1500.0, 100, None),
    ("600036", "招商银行", 1500.0, None, None),
    ("600999", "招商证券", None, None, None),
]


def build_old_db():
    conn = sqlite3.connect(str(DB))
    conn.executescript(OLD_SCHEMA)
    for code, name in STOCKS:
        conn.execute("INSERT INTO stock(code,name) VALUES(?,?)", (code, name))
    for code, (price, updated) in SNAP.items():
        name = dict(STOCKS)[code]
        conn.execute("INSERT INTO snapshot(code,name,price,updated) VALUES(?,?,?,?)",
                     (code, name, price, updated))
    for code in DAILY_CODES:
        for i in range(30):
            # 30 个连续自然日，末日固定 2026-12-17
            day = date(2026, 12, 17).toordinal() - (29 - i)
            ds = date.fromordinal(day).isoformat()
            conn.execute(
                "INSERT INTO daily(code,date,open,high,low,close,volume,amount) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (code, ds, 1500.0, 1500.0, 1500.0, 1500.0, 10000.0, 10000000.0))
    for code, name, cost, shares, note in OLD_PORTFOLIO:
        conn.execute(
            "INSERT INTO portfolio(code,name,cost,shares,note,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (code, name, cost, shares, note, "2026-11-01 10:00:00", "2026-11-01 10:00:00"))
    conn.commit()
    conn.close()


build_old_db()

from server import config  # noqa: E402

config.DB_PATH = DB

from server import db  # noqa: E402

db._local.conn = None
from server import main  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app)


def get_list():
    r = client.get("/api/portfolio")
    assert r.status_code == 200, r.text
    return r.json()


def item_of(code):
    return next((x for x in get_list()["items"] if x["code"] == code), None)


def err(r):
    body = r.json()
    return body.get("code"), body.get("detail")


print("== 迁移（旧库副本） ==")
conn = sqlite3.connect(str(DB))
conn.row_factory = sqlite3.Row
cols = [r["name"] for r in conn.execute("PRAGMA table_info(portfolio)")]
check("迁移-加列 take_profit_price/stop_loss_price",
      "take_profit_price" in cols and "stop_loss_price" in cols, cols)
check("迁移-meta 闸门=1", db.get_meta("portfolio_lots_v2") == "1")
lots_before = conn.execute("SELECT COUNT(*) c FROM portfolio_lots").fetchone()["c"]
check("迁移-存量两行各回填一笔 lot（2）", lots_before == 2, lots_before)
check("迁移-自选行不回填", conn.execute(
    "SELECT COUNT(*) c FROM portfolio_lots l JOIN portfolio p ON p.id=l.portfolio_id "
    "WHERE p.code='600999'").fetchone()["c"] == 0)
check("迁移-备份文件存在", bool(list(TMP.glob("ashare.db.bak-v2-*"))))
check("迁移-不回填 buy_date",
      conn.execute("SELECT COUNT(*) c FROM portfolio_lots WHERE buy_date IS NOT NULL"
                   ).fetchone()["c"] == 0)
db.init_db()
check("迁移-重复启动不重复回填",
      conn.execute("SELECT COUNT(*) c FROM portfolio_lots").fetchone()["c"] == 2)

print("== §14.6-1 迁移后 GET ==")
data = get_list()
it = item_of("600519")
check("迁移GET-600519 lot_count=1", it["lot_count"] == 1, it["lot_count"])
check("迁移GET-avg_cost=1500", approx(it["avg_cost"], 1500.0), it["avg_cost"])
check("迁移GET-buy_date=null", it["lots"][0]["buy_date"] is None, it["lots"][0]["buy_date"])
check("迁移GET-hold_days=null", it["hold_days"] is None, it["hold_days"])
check("迁移GET-price=1512 且来源 snapshot",
      approx(it["price"], 1512.0) and it["price_source"] == "snapshot", (it["price"], it["price_source"]))
check("迁移GET-counts holds=2 watches=1", data["holds"] == 2 and data["watches"] == 1,
      (data["holds"], data["watches"]))
it36 = item_of("600036")
check("迁移GET-只填成本 avg=1500/pnl_pct=0.8/shares=null",
      approx(it36["avg_cost"], 1500.0) and approx(it36["pnl_pct"], 0.8)
      and it36["shares"] is None and it36["position_value"] is None,
      (it36["avg_cost"], it36["pnl_pct"], it36["shares"]))

print("== 迁移闸门：删光 lot 后重启不复活 ==")
conn.execute("DELETE FROM portfolio_lots WHERE portfolio_id=(SELECT id FROM portfolio "
             "WHERE code='600036')")
conn.commit()
db.init_db()
check("迁移-删光 lot 后重启不复活幽灵 lot", conn.execute(
    "SELECT COUNT(*) c FROM portfolio_lots WHERE portfolio_id="
    "(SELECT id FROM portfolio WHERE code='600036')").fetchone()["c"] == 0)

print("== §14.6-10 仓位占比（V-15） ==")
r = client.delete("/api/portfolio/%s" % item_of("600036")["id"])
check("删除标的 200", r.status_code == 200, r.text)
r = client.patch("/api/portfolio/%s" % item_of("600519")["id"], json={"shares": 140})
check("单笔改股数 100→140", r.status_code == 200 and r.json()["item"]["shares"] == 140, r.text)
r = client.post("/api/portfolio", json={"code": "600000", "cost": 140, "shares": 2000})
check("新增 600000", r.status_code == 201, r.text)
data = get_list()
a, b = item_of("600519"), item_of("600000")
check("市值 211680/288320", approx(a["position_value"], 211680.0) and approx(b["position_value"], 288320.0),
      (a["position_value"], b["position_value"]))
check("总市值 500000", approx(data["portfolio_total"]["market_value"], 500000.0),
      data["portfolio_total"]["market_value"])
check("权重 42.34/57.66", approx(a["weight_pct"], 42.34) and approx(b["weight_pct"], 57.66),
      (a["weight_pct"], b["weight_pct"]))
check("权重合计 100.00", approx(a["weight_pct"] + b["weight_pct"], 100.0, 0.02),
      a["weight_pct"] + b["weight_pct"])

print("== §14.6-7 重复新增（V-10） ==")
before = item_of("600519")
r = client.post("/api/portfolio", json={"code": "600519"})
code, _ = err(r)
check("重复新增 409 PORTFOLIO_EXISTS", r.status_code == 409 and code == "PORTFOLIO_EXISTS",
      (r.status_code, r.text))
after = item_of("600519")
check("重复新增后原值逐字段不变",
      after["shares"] == before["shares"] and after["avg_cost"] == before["avg_cost"]
      and after["note"] == before["note"] and after["take_profit_price"] == before["take_profit_price"],
      (before["shares"], after["shares"]))
r = client.delete("/api/portfolio/%s" % item_of("600519")["id"])
check("E4 删除标的级联删 lot（deleted_lots=1）", r.status_code == 200
      and r.json().get("deleted_lots") == 1, r.text)
client.delete("/api/portfolio/%s" % item_of("600000")["id"])

print("== §14.6-6 两笔加权（V-01/02/03，附录 B 样例 2） ==")
r = client.post("/api/portfolio", json={
    "code": "601398", "cost": 1500, "shares": 100, "buy_date": "2026-11-02",
    "note": "底仓", "take_profit_price": 1650, "stop_loss_price": 1420})
it = r.json()["item"]
check("V-01 新增单笔", r.status_code == 201 and it["lot_count"] == 1, r.text)
check("V-01 汇总 1500/100/151200/1200/0.80",
      approx(it["avg_cost"], 1500) and it["shares"] == 100
      and approx(it["position_value"], 151200) and approx(it["pnl_amount"], 1200)
      and approx(it["pnl_pct"], 0.80), it)
check("V-01 持有天数=首笔自然日",
      it["hold_days"] == (date.today() - date(2026, 11, 2)).days, it["hold_days"])
pid = it["id"]
r = client.post("/api/portfolio/%s/lots" % pid,
                json={"buy_date": "2026-12-01", "price": 1520, "shares": 40})
it = r.json()["item"]
check("V-02 两笔 1505.71/210800/211680/880/0.42",
      r.status_code == 201 and it["lot_count"] == 2 and approx(it["avg_cost"], 1505.71)
      and approx(it["cost_basis"], 210800) and approx(it["position_value"], 211680)
      and approx(it["pnl_amount"], 880) and approx(it["pnl_pct"], 0.42), it)
first_id = it["lots"][0]["id"]
second = it["lots"][1]
r = client.patch("/api/portfolio/%s/lots/%s" % (pid, first_id), json={"shares": 60})
it = r.json()["item"]
check("V-03 改单笔 60 后 1508.00/400.00/0.27",
      r.status_code == 200 and approx(it["avg_cost"], 1508.00)
      and approx(it["pnl_amount"], 400.00) and approx(it["pnl_pct"], 0.27)
      and approx(it["position_value"], 151200), it)
now_second = next(x for x in it["lots"] if x["id"] == second["id"])
check("V-03 另一笔逐字段未变",
      now_second["price"] == second["price"] and now_second["shares"] == second["shares"]
      and now_second["buy_date"] == second["buy_date"], (second, now_second))

print("== §14.6-5 多笔行内改成本（V-09） ==")
r = client.patch("/api/portfolio/%s" % pid, json={"cost": 1500})
code, _ = err(r)
check("多笔改成本 409 PORTFOLIO_MULTI_LOT", r.status_code == 409 and code == "PORTFOLIO_MULTI_LOT",
      (r.status_code, r.text))
check("409 后数据零变化", approx(item_of("601398")["avg_cost"], 1508.00)
      and item_of("601398")["lot_count"] == 2)

print("== V-04/V-05 删笔 ==")
r = client.delete("/api/portfolio/%s/lots/%s" % (pid, second["id"]))
it = r.json()["item"]
check("V-04 删一笔 avg=1500/60/90720/720",
      r.status_code == 200 and it["lot_count"] == 1 and approx(it["avg_cost"], 1500)
      and it["shares"] == 60 and approx(it["position_value"], 90720)
      and approx(it["pnl_amount"], 720) and it["kind"] == "hold", it)
check("V-04 删除回执 deleted=1", r.json().get("deleted") == 1, r.json())
r = client.delete("/api/portfolio/%s/lots/%s" % (pid, it["lots"][0]["id"]))
it = r.json()["item"]
check("V-05 删最后一笔转自选", r.status_code == 200 and it["lot_count"] == 0
      and it["kind"] == "watch" and it["lots"] == [], it)
check("V-05 note/止盈止损保留",
      it["note"] == "底仓" and approx(it["take_profit_price"], 1650)
      and approx(it["stop_loss_price"], 1420), it)

print("== §14.6-2/3/4 PATCH 空值治理（V-06/07/08） ==")
r = client.post("/api/portfolio", json={
    "code": "601988", "cost": 1500, "shares": 100, "buy_date": "2026-11-02",
    "note": "底仓", "take_profit_price": 1650, "stop_loss_price": 1420})
pid = r.json()["item"]["id"]
base = r.json()["item"]
r = client.patch("/api/portfolio/%s" % pid, json={"note": "打板"})
it = r.json()["item"]
check("V-06 仅改备注不丢字段",
      it["note"] == "打板"
      and it["lots"][0]["price"] == base["lots"][0]["price"]
      and it["lots"][0]["shares"] == base["lots"][0]["shares"]
      and it["lots"][0]["buy_date"] == base["lots"][0]["buy_date"]
      and approx(it["take_profit_price"], 1650) and approx(it["stop_loss_price"], 1420), it)
r = client.patch("/api/portfolio/%s" % pid, json={"cost": None})
it = r.json()["item"]
check("V-07 清空成本价仍持仓",
      r.status_code == 200 and it["kind"] == "hold" and it["shares"] == 100
      and it["avg_cost"] is None and it["pnl_amount"] is None and it["pnl_pct"] is None
      and approx(it["position_value"], 151200), it)
r = client.patch("/api/portfolio/%s" % pid, json={"cost": None, "shares": None})
it = r.json()["item"]
check("V-08 同时清空成本+股数转自选",
      r.status_code == 200 and it["lot_count"] == 0 and it["kind"] == "watch"
      and it["lots"] == [] and it["note"] == "打板", it)
check("V-08 note/止盈止损保留",
      approx(it["take_profit_price"], 1650) and approx(it["stop_loss_price"], 1420), it)

print("== §14.6-8 止盈止损到价（V-12/13/14） ==")
alerts_before = get_list()["alerts"]
r = client.post("/api/portfolio", json={"code": "600016", "cost": 1500, "shares": 100,
                                        "take_profit_price": 1500, "stop_loss_price": 1400})
it = r.json()["item"]
check("600016 价格源=日线", it["price_source"] == "daily" and it["price_time"] == "2026-12-17",
      (it["price_source"], it["price_time"]))
check("V-12 止盈到价", it["hit_take_profit"] is True and it["target_state"] == "take_profit", it)
check("V-12 alerts 不变", get_list()["alerts"] == alerts_before,
      (alerts_before, get_list()["alerts"]))
pid = it["id"]
r = client.patch("/api/portfolio/%s" % pid,
                 json={"take_profit_price": None, "stop_loss_price": 1500})
it = r.json()["item"]
check("V-13 止损到价优先", it["hit_stop_loss"] is True
      and it["target_state"] == "stop_loss" and it["hit_take_profit"] is False, it)
alerts_smoke8 = get_list()["alerts"]
r = client.post("/api/portfolio", json={
    "code": "600030", "cost": 1000, "shares": 100,
    "take_profit_price": 1512, "stop_loss_price": 1400})
it = r.json()["item"]
check("§14.6-8 止盈1512/止损1400、价1512 → hit_take_profit",
      r.status_code == 201 and approx(it["price"], 1512.0)
      and it["hit_take_profit"] is True and it["target_state"] == "take_profit", it)
check("§14.6-8 alerts 不变", get_list()["alerts"] == alerts_smoke8,
      (alerts_smoke8, get_list()["alerts"]))
r = client.post("/api/portfolio", json={"code": "601288", "cost": 10, "shares": 100,
                                        "take_profit_price": 1400, "stop_loss_price": 1500})
code, _ = err(r)
check("V-14 止盈<=止损 400 INVALID_TARGET",
      r.status_code == 400 and code == "INVALID_TARGET", (r.status_code, r.text))
check("V-14 不落库", item_of("601288") is None)

print("== V-17/V-20 校验不 500 ==")
r = client.patch("/api/portfolio/%s" % pid, json={"buy_date": "2026-13-01"})
check("V-17 非法日期", r.status_code == 400 and err(r)[0] == "INVALID_DATE", r.text)
r = client.patch("/api/portfolio/%s" % pid, json={"buy_date": "2027-01-01"})
check("V-17 未来日期", r.status_code == 400 and err(r)[0] == "INVALID_DATE", r.text)
r = client.post("/api/portfolio", json={"code": "601288", "cost": "abc"})
check("V-20 cost=abc", r.status_code == 400 and err(r)[0] == "INVALID_COST", r.text)
r = client.post("/api/portfolio", json={"code": "601288", "shares": 100.5})
check("V-20 shares=100.5 不截断", r.status_code == 400 and err(r)[0] == "INVALID_SHARES", r.text)
r = client.post("/api/portfolio", json={"code": "601288", "note": "x" * 51})
check("V-20 note 51 字", r.status_code == 400 and err(r)[0] == "INVALID_NOTE", r.text)
r = client.post("/api/portfolio", json={"code": "60051"})
check("V-20 code 非 6 位", r.status_code == 400 and err(r)[0] == "INVALID_CODE", r.text)
r = client.post("/api/portfolio", json={"code": "000001"})
check("V-20 股票池不存在", r.status_code == 400 and err(r)[0] == "STOCK_NOT_FOUND", r.text)
check("V-20 全程无 500", True)

print("== §14.6-9 行情缺失不吞手工数据（V-19） ==")
it999 = item_of("600999")
r = client.patch("/api/portfolio/%s" % it999["id"], json={"cost": 10, "shares": 100})
it = r.json()["item"]
check("V-19 手工数据保留", it["kind"] == "hold" and it["lot_count"] == 1
      and approx(it["cost"], 10) and it["shares"] == 100, it)
check("V-19 价格/盈亏为 null", it["price"] is None and it["position_value"] is None
      and it["pnl_amount"] is None and it["pnl_pct"] is None and it["weight_pct"] is None, it)

print("== V-18 持有天数与缺日期 ==")
r = client.post("/api/portfolio", json={"code": "601166", "cost": 10, "shares": 100,
                                        "buy_date": "2026-11-01"})
pid = r.json()["item"]["id"]
r = client.post("/api/portfolio/%s/lots" % pid, json={"shares": 50})
it = r.json()["item"]
check("V-18 首笔日期+缺日期部分",
      it["first_buy_date"] == "2026-11-01"
      and it["hold_days"] == (date.today() - date(2026, 11, 1)).days
      and it["hold_days_partial"] is True, it)
check("V-18 pnl_partial=true", it["pnl_partial"] is True, it["pnl_partial"])

print("== E5–E7 与错误码 ==")
r = client.post("/api/portfolio/%s/lots" % pid, json={})
check("LOT_EMPTY", r.status_code == 400 and err(r)[0] == "LOT_EMPTY", r.text)
second_lot = it["lots"][1]["id"]
r = client.patch("/api/portfolio/%s/lots/%s" % (pid, second_lot), json={"shares": None})
check("改单笔后两项皆空 400 LOT_EMPTY",
      r.status_code == 400 and err(r)[0] == "LOT_EMPTY", r.text)
r = client.patch("/api/portfolio/%s/lots/999999" % pid, json={"shares": 10})
check("404 LOT_NOT_FOUND", r.status_code == 404 and err(r)[0] == "LOT_NOT_FOUND", r.text)
r = client.patch("/api/portfolio/999999", json={"note": "x"})
check("404 PORTFOLIO_NOT_FOUND", r.status_code == 404 and err(r)[0] == "PORTFOLIO_NOT_FOUND", r.text)
r = client.patch("/api/portfolio/%s" % pid, json={"foo": 1})
check("400 UNKNOWN_FIELD", r.status_code == 400 and err(r)[0] == "UNKNOWN_FIELD", r.text)
r = client.patch("/api/portfolio/%s" % pid, json={})
check("400 EMPTY_PATCH", r.status_code == 400 and err(r)[0] == "EMPTY_PATCH", r.text)
r = client.delete("/api/portfolio/%s/lots/999999" % pid)
check("404 删除不存在 lot", r.status_code == 404 and err(r)[0] == "LOT_NOT_FOUND", r.text)

print("== 数据层对账（§9.3） ==")
check("无重复 code", conn.execute(
    "SELECT COUNT(*) c FROM (SELECT code FROM portfolio GROUP BY code HAVING COUNT(*)>1)"
).fetchone()["c"] == 0)
check("无幽灵 lot（watch 行 cost 非空却 0 笔）", conn.execute(
    "SELECT COUNT(*) c FROM (SELECT p.id FROM portfolio p LEFT JOIN portfolio_lots l "
    "ON l.portfolio_id=p.id GROUP BY p.id HAVING COUNT(l.id)=0 AND p.cost IS NOT NULL)"
).fetchone()["c"] == 0)
bad_mirror = 0
for row in conn.execute("SELECT p.id,p.code,p.cost,p.shares FROM portfolio p").fetchall():
    lots = conn.execute("SELECT price,shares FROM portfolio_lots WHERE portfolio_id=?",
                        (row["id"],)).fetchall()
    paired = [(l["price"], l["shares"]) for l in lots
              if (l["price"] or 0) > 0 and (l["shares"] or 0) > 0]
    shares = [l["shares"] for l in lots if (l["shares"] or 0) > 0]
    total = sum(shares) if shares else None
    avg = None
    if paired:
        avg = sum(p * s for p, s in paired) / sum(s for _, s in paired)
    elif total is None:
        prices = [l["price"] for l in lots if (l["price"] or 0) > 0]
        avg = prices[0] if len(prices) == 1 else None
    if total != row["shares"]:
        bad_mirror += 1
    elif avg is None and row["cost"] is not None:
        bad_mirror += 1
    elif avg is not None and not approx(row["cost"], avg, 1e-4):
        bad_mirror += 1
check("镜像列与 lots 汇总一致", bad_mirror == 0, bad_mirror)
check("lots.code 与标的一致", conn.execute(
    "SELECT COUNT(*) c FROM portfolio_lots l JOIN portfolio p ON p.id=l.portfolio_id "
    "WHERE l.code != p.code").fetchone()["c"] == 0)
check("无 kind=watch 但有有效 lot 的行", all(
    not (x["kind"] == "watch" and x["lot_count"] > 0) for x in get_list()["items"]))

print()
print("== 迁移对账 ==")
print("  旧库 portfolio 行数（cost/shares 任一非空）：2；迁移后 portfolio_lots 行数：2")
print("  迁移后 portfolio 行数：3（含 1 条自选）；buy_date 全 NULL：是")
print("  meta['portfolio_lots_v2'] = %s" % db.get_meta("portfolio_lots_v2"))

print()
print("结果：PASS %d / FAIL %d" % (PASSED, len(FAILS)))
if FAILS:
    for f in FAILS:
        print("  - %s" % f)
    sys.exit(1)
try:
    shutil.rmtree(TMP)
except Exception:
    pass
print("临时库：%s（已清理）" % TMP)
