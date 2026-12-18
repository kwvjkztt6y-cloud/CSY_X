#!/usr/bin/env python3
"""M4 交易日历校验入口。

用法：
  python run_calendar.py --year 2026
  python run_calendar.py --year 2026 --refresh
  python run_calendar.py --year 2026 --json
  python run_calendar.py --year 2026 --require-calendar

输出全年每个交易日的 07:50/15:30/15:40/16:10 触发判定，
并单列工作日休市（春节/国庆等）、周末调休交易日、日历未覆盖的估算日。
"""
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
os.chdir(BASE)

from server import db, trading_calendar  # noqa: E402

db.init_db()


if __name__ == "__main__":
    sys.exit(trading_calendar.main())
