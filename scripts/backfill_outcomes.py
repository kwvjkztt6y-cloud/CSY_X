#!/usr/bin/env python3
"""signal_outcome 历史回填：按消息重算，停在日线最后一日，之后保持 pending。"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import db, push  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start", required=True)
    ap.add_argument("--to", dest="end", required=True)
    ap.add_argument("--recompute", action="store_true")
    args = ap.parse_args()
    db.init_db()
    rows = db.query("SELECT id FROM push_message WHERE trade_date BETWEEN ? AND ? "
                    "ORDER BY id", (args.start, args.end))
    total = {"updated": 0, "pending": 0, "unfillable": 0, "closed": 0}
    for r in rows:
        info = push.refresh_outcomes(message_id=r["id"], recompute=args.recompute)
        for k in total:
            total[k] += info.get(k, 0)
    print(total)


if __name__ == "__main__":
    main()
