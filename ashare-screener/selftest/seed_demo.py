"""合成行情灌库脚本（仅联调验证用，不代表真实行情）。

生成 60 只股票、70 个交易日的日线，2026-12-17 部分涨停，并写入 12 条信号，
用于跑通后端 generate/publish 与前端 tier 渲染。交付包不会包含该数据库。
"""
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

DB = Path(__file__).resolve().parents[1] / "data" / "ashare.db"

INDUSTRIES = [
    ("半导体", 600101),
    ("汽车零部件", 600201),
    ("通用设备", 600301),
    ("软件开发", 600401),
]

# 12-16 涨停（盘前方向用）
LIMIT_16 = {600101, 600102, 600201, 600202}
# 12-17 涨停（盘后方向用）
LIMIT_17 = {600101, 600102, 600103, 600201, 600202, 600203,
            600301, 600302, 600303, 600401, 600402, 600403}
# 12-17 信号候选（非涨停，+5%）
SIGNAL_CODES = {600110, 600111, 600112, 600210, 600211, 600212,
                600310, 600311, 600312, 600410, 600411, 600412}

END = datetime(2026, 12, 17)
DATES = []
d = END
while len(DATES) < 70:
    if d.weekday() < 5:
        DATES.append(d.strftime("%Y-%m-%d"))
    d -= timedelta(days=1)
DATES.reverse()

stocks = []
for ind, base in INDUSTRIES:
    for i in range(15):
        code = str(base + i)
        stocks.append((code, "%s示例%02d" % (ind, i + 1), ind))

conn = sqlite3.connect(str(DB))
cur = conn.cursor()
for table in ("stock", "snapshot", "daily", "signals", "push_message", "signal_outcome"):
    cur.execute("DELETE FROM " + table)
cur.execute("DELETE FROM meta WHERE key LIKE 'push_%'")

for code, name, ind in stocks:
    cur.execute("INSERT OR REPLACE INTO stock(code,name,industry,market,updated) VALUES(?,?,?,?,?)",
                (code, name, ind, "SH", datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    series = []
    px = 12.0 + (int(code) % 7) * 1.3
    for day in DATES:
        prev = px
        if day == "2026-12-16" and int(code) in LIMIT_16:
            px = round(prev * 1.10, 2)
        elif day == "2026-12-17" and int(code) in LIMIT_17:
            px = round(prev * 1.10, 2)
        elif day == "2026-12-17" and int(code) in SIGNAL_CODES:
            px = round(prev * 1.05, 2)
        else:
            px = round(prev * 1.004, 2)
        # 控制历史涨幅，避免 _score_candidate 的 60 日 >80% 否决
        if px > 60:
            px = round(prev * 1.001, 2)
        if day in ("2026-12-16", "2026-12-17") and int(code) in (LIMIT_16 | LIMIT_17):
            o = round(prev * 1.02, 2)
            hi = px
            lo = round(prev * 1.005, 2)
            vol = 2_600_000
        else:
            o = round(prev * 1.001, 2)
            hi = round(px * 1.012, 2)
            lo = round(prev * 0.988, 2)
            vol = 2_500_000 if (day == "2026-12-17" and int(code) in SIGNAL_CODES) else 1_000_000
        series.append((code, day, o, hi, lo, px, vol, round(px * vol, 2)))
    cur.executemany("INSERT INTO daily(code,date,open,high,low,close,volume,amount) VALUES(?,?,?,?,?,?,?,?)", series)
    cur.execute("INSERT OR REPLACE INTO snapshot(code,name,price,pct_chg,amount,turnover,volume_ratio,updated) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (code, name, px, 5.0, 80000.0, 8.0, 2.5,
                 datetime.now().strftime("%Y-%m-%d %H:%M:%S")))

names = {int(c): n for c, n, _ in stocks}
for code in sorted(SIGNAL_CODES):
    name = names[code]
    for strat in ("s1", "s2"):
        cur.execute("INSERT OR REPLACE INTO signals(date,strategy,code,name,status,reasons,buy_ref,take_profit,stop_loss,score,extra,source,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("2026-12-17", strat, str(code), name, "buy",
                     json.dumps(["均线多头", "量价齐升"], ensure_ascii=False),
                     0, 0, 0, 80, "{}", "selftest",
                     datetime.now().strftime("%Y-%m-%d %H:%M:%S")))

conn.commit()
print("seeded stocks=%d daily=%d signals=%d dates=%s..%s" % (
    len(stocks), len(stocks) * len(DATES), len(SIGNAL_CODES) * 2, DATES[0], DATES[-1]))
conn.close()
