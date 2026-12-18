"""r7-front 冒烟数据：一条已发布盘后推送（tier 含 risk_flags）+ 分层 outcome 样本。"""
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from server import db, config  # noqa: E402

db.init_db()
conn = sqlite3.connect(str(config.DB_PATH))
conn.row_factory = sqlite3.Row
cur = conn.cursor()
now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

payload = {
    "schema_version": "1.1",
    "kind": "postmarket",
    "trade_date": "2026-12-17",
    "title": "盘后选股",
    "generated_at": "2026-12-17 16:10:00",
    "data": {"data_date": "2026-12-17", "scan_at": "2026-12-17 15:05:00",
             "scanned": 60, "universe": 60},
    "sections": [
        {"type": "headline", "title": "盘后选股", "text": "r7 冒烟样本：分层表现与风险标记。"},
        {"type": "tier", "tier": "A", "title": "A 档核心清单", "items": [
            {"code": "600110", "name": "半导体示例10", "industry": "半导体", "score": 88,
             "close": 18.5, "pct_chg": 5.0, "strategies": ["s1"],
             "risk_flags": ["new_stock", "unlock_soon", "mystery_flag"]},
            {"code": "600111", "name": "半导体示例11", "industry": "半导体", "score": 81,
             "close": 19.2, "pct_chg": 4.1, "strategies": ["s2"]},
            {"code": "600112", "name": "半导体示例12", "industry": "半导体", "score": 76,
             "close": 20.1, "pct_chg": 3.4, "strategies": ["s1"], "risk_flags": []},
        ]},
        {"type": "tier", "tier": "B", "title": "B 档观察清单", "items": [
            {"code": "600210", "name": "汽车零部件示例10", "industry": "汽车零部件", "score": 70,
             "close": 15.3, "pct_chg": 2.2, "strategies": ["s3"]},
        ]},
    ],
}
payload_json = json.dumps(payload, ensure_ascii=False)
cur.execute("DELETE FROM push_message")
cur.execute("DELETE FROM signal_outcome")
cur.execute(
    "INSERT INTO push_message(trade_date,kind,status,schema_version,content_hash,payload_json,"
    " data_date,scan_at,late,version,source,generated_at,published_at,created_at,updated_at)"
    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
    ("2026-12-17", "postmarket", "published", 11, "seed-r7", payload_json,
     "2026-12-17", "2026-12-17 15:05:00", 0, 1, "selftest",
     "2026-12-17 16:10:00", "2026-12-17 16:12:00", now, now))
mid = cur.lastrowid

rows = []


def add(code, name, bucket, trade_date, status, filled, net, rank=1):
    rows.append((mid, trade_date, "postmarket", code, name, bucket, "半导体", rank,
                 None, None, None, 5, "default", status, filled,
                 None if net is None else round(net + 0.1, 2),  # gross
                 net, 10, 1 if (net or 0) > 0 else 0 if net is not None else None))


# direction：5 笔已平仓，3 胜 2 负 → win_rate 60%
for i, (d, net) in enumerate([("2026-12-11", 2.5), ("2026-12-12", -1.2), ("2026-12-15", 3.1),
                              ("2026-12-16", 0.8), ("2026-12-17", -0.5)]):
    add("60040%d" % (i + 1), "软件开发示例%02d" % (i + 1), "direction", d, "closed", 1, net, i + 1)
# A：2 笔已平仓，1 胜 → 样本不足（2/5）
add("600110", "半导体示例10", "A", "2026-12-15", "closed", 1, 1.5)
add("600111", "半导体示例11", "A", "2026-12-16", "closed", 1, -2.0)
# 明细额外：pending / unfillable
add("600410", "软件开发示例10", "direction", "2026-12-17", "pending", 0, None, 11)
add("600411", "软件开发示例11", "A", "2026-12-17", "unfillable", 0, None, 2)

cur.executemany(
    "INSERT INTO signal_outcome(message_id,trade_date,kind,code,name,bucket,industry,rank,"
    " base_close,stop_price,target_price,max_hold_days,hold_source,outcome_status,entry_filled,"
    " entry_date,exit_date,holding_days,gross_pct,net_pct,fee_bps,win,computed_at,updated_at)"
    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
    [(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], 18.0, 17.0, 20.0, r[11], r[12], r[13],
      r[14], ("2026-12-18" if r[13] == "closed" else None),
      ("2026-12-24" if r[13] == "closed" else None),
      (5 if r[13] == "closed" else None),
      r[15], r[16], r[17], r[18], now, now) for r in rows])

conn.commit()
print("message_id=%s outcomes=%d" % (mid, len(rows)))
for r in cur.execute("SELECT bucket, outcome_status, entry_filled, COUNT(*) c, SUM(win) w"
                     " FROM signal_outcome GROUP BY 1,2,3"):
    print(dict(r))
conn.close()
