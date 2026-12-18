#!/usr/bin/env python3
"""每日收盘后扫描入口（供 launchd 调用）。

执行内容：
1. 增量刷新行情快照 / 财务 / 资金 / 日线；
2. 扫描「三套内置策略 + 战法库」；
3. 信号落库（sqlite），日志写 logs/daily_job.log。

用法：
  python run_scan.py            # 增量刷新并扫描
  python run_scan.py --no-refresh  # 只用本地缓存扫描
  python run_scan.py --force       # 非交易日也强制扫描（调试用）
"""
import argparse
import json
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
os.chdir(BASE)
os.environ.setdefault("TQDM_DISABLE", "1")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-refresh", action="store_true", help="跳过数据刷新")
    parser.add_argument("--force", action="store_true", help="非交易日也执行")
    args = parser.parse_args()

    from server import scan
    result = scan.run_daily(refresh_data=not args.no_refresh, force=args.force)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
