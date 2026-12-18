#!/usr/bin/env python3
"""收盘信号简报：把当天 signals 表里的战法命中结果整理成适合手机阅读的文本。

只统计战法（战法书）与自定义策略；只取当天信号，不用历史信号凑数；默认选股组不进入简报。
价格口径：收=触发日收盘价，盈/损=该战法规则算出的参考线。

用法：
  python scripts/daily_digest.py                 # 取今天（北京时间）的信号
  python scripts/daily_digest.py --date 2026-12-17
  python scripts/daily_digest.py --no-wait        # 不等扫描完成，直接出简报
  python scripts/daily_digest.py --per-strategy 5

输出直接打到 stdout（纯文本），由调用方决定怎么推送。
当天无信号时输出一句说明；非交易日不输出（不推送）。
扫描（15:30 launchd）尚未结束时，脚本会等到扫描落库再生成，最多等 --max-wait 秒。
"""
import argparse
import fcntl
import json
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover - 老环境兜底
    TZ = None

DISCLAIMER = "仅供研究参考，不构成投资建议"
WEEKDAYS = "一二三四五六日"


def now():
    return datetime.now(TZ) if TZ else datetime.now()


def fmt_price(v):
    if v is None:
        return None
    try:
        return "%.2f" % float(v)
    except (TypeError, ValueError):
        return None


def load_meta(db_path):
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=10)
    try:
        return {r[0]: r[1] for r in conn.execute("SELECT key, value FROM meta")}
    finally:
        conn.close()


def load_rows(db_path, date):
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT strategy, source, code, name, status, buy_ref, take_profit, stop_loss, "
            "score, extra FROM signals WHERE date=? ORDER BY code", (date,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def daily_coverage(db_path, date):
    """当日日线落库数量 / 股票总数，用于提示行情是否只更新了一部分。"""
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=10)
    try:
        n = conn.execute("SELECT COUNT(*) FROM daily WHERE date=?", (date,)).fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM stock").fetchone()[0]
        return int(n), int(total)
    finally:
        conn.close()


def load_catalog():
    """战法书 / 战法名 / 内置策略名，用于分组与排序。"""
    books, tactics = [], {}
    try:
        lib = json.loads((BASE / "config" / "tactics.json").read_text(encoding="utf-8"))
        books = [b["name"] for b in lib.get("books", [])]
        for t in lib.get("tactics", []):
            tactics[t["id"]] = {"name": t.get("name") or t["id"], "book": t.get("book")}
    except Exception:
        pass
    custom = {"s1": "龙头中位介入", "s2": "龙头回踏博弈", "s3": "双响炮"}
    try:
        sys.path.insert(0, str(BASE))
        from server.strategies import STRATEGY_MAP  # noqa: E402
        custom = {k: v["name"] for k, v in STRATEGY_MAP.items()}
    except Exception:
        pass
    return books, tactics, custom


def lock_is_free(lock_path):
    """扫描进程用 flock 独占 data/scan.lock，能加上锁说明当前没有扫描在跑。"""
    try:
        fp = open(lock_path, "a+")
    except OSError:
        return True
    try:
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fp, fcntl.LOCK_UN)
        return True
    except OSError:
        return False
    finally:
        fp.close()


def wait_for_scan(db_path, lock_path, today, max_wait):
    """等到「锁已释放且今天收盘后的扫描已落库」再出简报；非交易日直接返回。"""
    waited = 0
    while True:
        meta = load_meta(db_path)
        free = lock_is_free(lock_path) if lock_path.exists() else True
        scanned = ((meta.get("last_scan_at") or "") >= today + " 15:00:00"
                   or meta.get("last_scan_date") == today
                   or bool(load_rows(db_path, today)))
        if free and scanned:
            return waited
        if is_trading_day(meta, today) is False:
            return waited
        if waited >= max_wait:
            return waited
        time.sleep(15)
        waited += 15


def is_trading_day(meta, date):
    if datetime.strptime(date, "%Y-%m-%d").weekday() >= 5:
        return False
    if meta.get("trade_date_on") == date and meta.get("trade_date") == date:
        return True
    dates = set((meta.get("trade_dates") or "").split(","))
    if date in dates:
        return True
    if meta.get("last_scan_date") == date:
        return True
    return None


def compose(date, rows, per_strategy, max_entries, note=None):
    books, tactics, custom = load_catalog()

    groups = {}  # 来源 -> {策略id: [rows]}
    for r in rows:
        src = r.get("source") or "其他"
        groups.setdefault(src, {}).setdefault(r["strategy"], []).append(r)

    def strat_name(sid):
        if sid in custom:
            return custom[sid]
        if sid in tactics:
            return tactics[sid]["name"]
        return sid

    def strat_order(sid):
        lib_order = list(tactics.keys())
        if sid in lib_order:
            return (0, lib_order.index(sid))
        if sid in custom:
            return (1, list(custom.keys()).index(sid))
        return (2, sid)

    # 来源顺序：战法书按配置顺序 → 自定义策略 → 其他
    def group_order(src):
        if src in books:
            return (0, books.index(src))
        if src == "自定义策略":
            return (1, 0)
        return (2, 0)

    total = len(rows)
    n_strategies = len({r["strategy"] for r in rows})
    n_codes = len({r["code"] for r in rows})
    wd = WEEKDAYS[datetime.strptime(date, "%Y-%m-%d").weekday()]

    lines = ["【A股收盘信号简报】%s 周%s" % (date, wd)]
    lines.append("%d 套策略命中 %d 条（去重 %d 只）" % (n_strategies, total, n_codes))
    lines.append("价格口径：收=触发日收盘价，盈/损=该战法规则的参考线。")
    lines.append("")

    used = 0
    omitted_total = 0
    conflict = 0
    for src in sorted(groups.keys(), key=group_order):
        block = groups[src]
        src_total = sum(len(v) for v in block.values())
        header = "▍%s（%d 只）" % (src, src_total)
        body = []
        omitted = {}
        for sid in sorted(block.keys(), key=strat_order):
            items = block[sid]
            items.sort(key=lambda r: (-(r["score"] or 0), r["code"]))
            head = items[:per_strategy]
            cut = 0
            for r in head:
                if used >= max_entries:
                    cut += 1
                    continue
                parts = [strat_name(sid), r["code"], r["name"] or ""]
                price = fmt_price(r.get("buy_ref"))
                tp = fmt_price(r.get("take_profit"))
                sl = fmt_price(r.get("stop_loss"))
                px = r.get("buy_ref")
                if price:
                    parts.append("收%s" % price)
                bad = False
                if tp:
                    if px and r.get("take_profit") is not None and r["take_profit"] <= px:
                        bad = True
                    parts.append("盈%s" % tp)
                if sl:
                    if px and r.get("stop_loss") is not None and r["stop_loss"] >= px:
                        bad = True
                    parts.append("损%s" % sl)
                if bad:
                    parts[-1] += "*"
                    conflict += 1
                body.append(" ".join(p for p in parts if p))
                used += 1
            cut += max(0, len(items) - per_strategy)
            if cut:
                omitted[strat_name(sid)] = cut
        if body:
            lines.append(header)
            lines.extend(body)
            if omitted:
                detail = "、".join("%s %d 只" % (k, v) for k, v in omitted.items())
                lines.append("…未列出：%s" % detail)
                omitted_total += sum(omitted.values())
            lines.append("")

    if conflict:
        lines.append("* 该止盈/止损已越过收盘价（战法规则与当日走势冲突，需人工复核）。")
    if omitted_total:
        cap = "每策略最多列 %d 只" % per_strategy
        if max_entries < 10 ** 9:
            cap += "、全文最多 %d 条" % max_entries
        lines.append("共 %d 只，%s（网页可看全部）。" % (total, cap))
    if note:
        lines.append(note)
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="信号日期 YYYY-MM-DD，默认今天（北京时间）")
    ap.add_argument("--per-strategy", type=int, default=10, help="每个策略最多列几只")
    ap.add_argument("--max-entries", type=int, default=0, help="简报总条目上限，0 表示不限")
    ap.add_argument("--max-wait", type=int, default=2400,
                    help="等待当天 15:30 扫描完成的最长秒数（默认 40 分钟）")
    ap.add_argument("--no-wait", action="store_true", help="不等待扫描完成，直接出简报")
    ap.add_argument("--db", default=os.environ.get("ASHARE_DB", str(BASE / "data" / "ashare.db")))
    args = ap.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        print("数据库不存在：%s" % db_path, file=sys.stderr)
        return 2

    lock_path = db_path.parent / "scan.lock"
    today = now().strftime("%Y-%m-%d")
    if not args.no_wait and not args.date:
        wait_for_scan(db_path, lock_path, today, args.max_wait)

    meta = load_meta(db_path)
    target = args.date or today

    # 只取目标日当天的信号，不拿历史信号凑数
    rows = load_rows(db_path, target)
    rows = [r for r in rows if r["strategy"] != "default"]
    n_bar, n_stock = daily_coverage(db_path, target)
    partial = "提示：当日行情仅落库 %d/%d 只，信号可能不全。" % (n_bar, n_stock) \
        if n_stock and n_bar < n_stock * 0.8 else None

    if not rows:
        wd = WEEKDAYS[datetime.strptime(target, "%Y-%m-%d").weekday()]
        if is_trading_day(meta, target) is False:
            return 0  # 非交易日不推送
        lines = ["【A股收盘信号简报】%s 周%s" % (target, wd)]
        if not n_bar:
            lines.append("%s 收盘行情尚未落库，暂无当日信号。" % target)
        else:
            lines.append("%s 无信号（当日没有战法命中）。" % target)
        if partial:
            lines.append(partial)
        lines.append(DISCLAIMER)
        print("\n".join(lines))
        return 0

    print(compose(target, rows, max(1, args.per_strategy),
                  args.max_entries if args.max_entries > 0 else 10 ** 9, partial))
    return 0


if __name__ == "__main__":
    sys.exit(main())
