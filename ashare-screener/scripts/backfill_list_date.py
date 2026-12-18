#!/usr/bin/env python3
"""stock.list_date 断点续跑回填：只补 NULL，限速 1.5s/只。"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import db, sources  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--sleep", type=float, default=1.5)
    args = ap.parse_args()
    db.init_db()
    rows = db.query("SELECT code FROM stock WHERE list_date IS NULL ORDER BY code")
    if args.limit:
        rows = rows[:args.limit]
    done = 0
    for r in rows:
        d = sources.fetch_list_date(r["code"])
        if d:
            conn = db.get_conn()
            with db._write_lock:
                conn.execute("UPDATE stock SET list_date=? WHERE code=?", (d, r["code"]))
                conn.commit()
            done += 1
        time.sleep(args.sleep)
    total = db.query("SELECT COUNT(*) c FROM stock")[0]["c"]
    covered = db.query("SELECT COUNT(*) c FROM stock WHERE list_date IS NOT NULL")[0]["c"]
    print("updated=%d coverage=%d/%d" % (done, covered, total))


if __name__ == "__main__":
    main()
