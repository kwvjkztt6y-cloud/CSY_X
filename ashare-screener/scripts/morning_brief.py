#!/usr/bin/env python3
"""次日早晨简报：补拉官方日线 → 重跑前一交易日扫描 → 生成该日简报。

流程（工作日 08:30 由定时任务调用）：
1. 取「前一个交易日」D（节假日自动回退，周一取上周五）；
2. 逐只增量拉取 D 的官方日线并 UPSERT（覆盖之前用收盘快照合成的行，主键去重不会重复插入）；
   官方日线覆盖不足 80% 时只输出一条数据提示，不生成简报，避免推错数据；
3. 用官方数据重跑 D 的扫描（先清空该日旧信号再写入，同一天重跑幂等）；
4. 调 daily_digest 生成 D 的简报并输出到 stdout。

用法：
  python scripts/morning_brief.py                      # 正常早晨流程
  python scripts/morning_brief.py --date 2026-12-16    # 指定 D（调试）
  python scripts/morning_brief.py --no-fetch           # 跳过官方日线补拉（调试）
"""
import argparse
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from zoneinfo import ZoneInfo  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
WEEKDAYS = "一二三四五六日"
DISCLAIMER = "仅供研究参考，不构成投资建议"


def today_str():
    return datetime.now(TZ).strftime("%Y-%m-%d")


def trade_calendar(meta):
    return sorted(d for d in (meta.get("trade_dates") or "").split(",") if d)


def fetch_official(db, sources, refresh, date, workers, batch):
    """拉取 date 当天的官方日线，UPSERT 进 daily；返回 (成功只数, 总只数)。"""
    codes = [r["code"] for r in db.query("SELECT code FROM stock ORDER BY code")]
    start = (datetime.strptime(date, "%Y-%m-%d") - timedelta(days=10)).strftime("%Y-%m-%d")
    conn = db.get_conn()

    def work(code):
        df = sources.fetch_kline(code, bars=40, start_date=start)
        df = refresh._drop_incomplete_bar(df)
        if df is None or len(df) == 0:
            return None
        df = df[df["date"].astype(str) == date]
        if len(df) == 0:
            return None
        r = df.iloc[0]
        return (code, date, float(r["open"]), float(r["high"]), float(r["low"]),
                float(r["close"]), float(r["volume"]), float(r["close"]) * float(r["volume"]) * 100)

    ok = 0
    buf = []
    for i in range(0, len(codes), batch):
        chunk = codes[i:i + batch]
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = [ex.submit(work, c) for c in chunk]
            for fu in as_completed(futures):
                try:
                    rec = fu.result()
                except Exception:
                    rec = None
                if rec:
                    buf.append(rec)
                    ok += 1
        if buf:
            with db._write_lock:
                conn.executemany(
                    "INSERT INTO daily(code,date,open,high,low,close,volume,amount) "
                    "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(code,date) DO UPDATE SET "
                    "open=excluded.open, high=excluded.high, low=excluded.low, "
                    "close=excluded.close, volume=excluded.volume, amount=excluded.amount", buf)
                conn.commit()
            buf = []
        time.sleep(1.0)
    return ok, len(codes)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="指定要生成简报的交易日 D（默认前一交易日）")
    ap.add_argument("--per-strategy", type=int, default=5, help="简报每策略最多列几只")
    ap.add_argument("--workers", type=int, default=6, help="并发拉取日线的线程数")
    ap.add_argument("--batch", type=int, default=500, help="每批拉取的股票数")
    ap.add_argument("--min-coverage", type=float, default=0.8, help="官方日线最低覆盖率")
    ap.add_argument("--no-fetch", action="store_true", help="不补拉官方日线（调试用）")
    ap.add_argument("--no-scan", action="store_true", help="不重跑扫描（调试用）")
    ap.add_argument("--db", default=str(BASE / "data" / "ashare.db"))
    args = ap.parse_args()

    from server import config, db, refresh, scan, sources  # noqa: E402

    db_path = Path(args.db)
    if not db_path.exists():
        print("数据库不存在：%s" % db_path, file=sys.stderr)
        return 2
    config.DB_PATH = db_path
    db._local.conn = None  # 让 get_conn 按新路径重连

    meta = db.get_meta_all()
    today = today_str()
    if args.date:
        target = args.date
    else:
        if today not in set(trade_calendar(meta)):
            return 0  # 今天不是交易日，不推送
        prev = [d for d in trade_calendar(meta) if d < today]
        if not prev:
            return 0
        target = max(prev)

    wd = WEEKDAYS[datetime.strptime(target, "%Y-%m-%d").weekday()]
    if not args.no_fetch:
        rows, total = fetch_official(db, sources, refresh, target, args.workers, args.batch)
        cover = rows / total if total else 0
        if cover < args.min_coverage:
            print("【A股收盘信号简报】%s 周%s" % (target, wd))
            print("官方日线尚未发布（当前覆盖 %d/%d 只，%.1f%%），本次不推简报。"
                  % (rows, total, cover * 100))
            print(DISCLAIMER)
            return 0

    if not args.no_scan:
        data_date = refresh.data_date()
        if data_date != target:
            print("【A股收盘信号简报】%s 周%s" % (target, wd))
            print("本地日线最新日期是 %s，与目标日 %s 不一致，已跳过扫描。" % (data_date, target))
            print(DISCLAIMER)
            return 0
        # groups=None → 整日信号先清后写，同一天重跑幂等
        scan.scan_market(groups=None, recent_days=1, write=True)

    out = subprocess.run(
        [sys.executable, str(BASE / "scripts" / "daily_digest.py"),
         "--date", target, "--per-strategy", str(args.per_strategy), "--db", str(db_path)],
        capture_output=True, text=True, cwd=str(BASE))
    if out.returncode != 0:
        print(out.stderr.strip(), file=sys.stderr)
        return out.returncode
    sys.stdout.write(out.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
