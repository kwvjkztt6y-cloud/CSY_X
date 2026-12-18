"""R10 重算：12-16 / 12-17 的 S1/S2/S3 与候选池、12-17 A/B 档。

数据：/trae/shared/.../data/ashare-test-60d-20261217.db（60 个交易日）
说明：S3 需要 130 根日线，测试库仅 60 根，无法重算；存量 12-16/17 的 S3 信号为 0。
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

PROJECT = Path(os.environ.get("PUSH_PROJECT", "/workspace/work/r10base/ashare-screener"))
SRC_DB = Path(os.environ.get(
    "PUSH_DB",
    "/trae/shared/agv2_6b0072e7435da87e9d7639b5d0eb70db3a5d4cb4/data/"
    "ashare-test-60d-20261217.db"))
OUT = Path(os.environ.get("PUSH_RECOMPUTE_OUT",
                          "/workspace/work/selftest/recompute_r10.json"))

sys.path.insert(0, str(PROJECT))
from server import config  # noqa: E402

tmpdir = Path(tempfile.mkdtemp(prefix="recompute_r10_"))
tmpdb = tmpdir / "ashare.db"
shutil.copy(SRC_DB, tmpdb)
config.DATA_DIR = tmpdir
config.LOG_DIR = tmpdir
config.DB_PATH = tmpdb

from server import db, push, screener, strategies  # noqa: E402

db.init_db()


def _rows(date):
    return [dict(r) for r in db.query(
        "SELECT date,strategy,code,name,status,reasons,buy_ref,take_profit,stop_loss,"
        "score,extra,source FROM signals WHERE date=? ORDER BY strategy,code", (date,))]


def _frame_sub(frames, date):
    out = {}
    for code, (name, df) in frames.items():
        sub = df[df["date"] <= date].reset_index(drop=True)
        if len(sub) >= 30:
            out[code] = (name, sub)
    return out


def _detect(frames, sid):
    hits = []
    for code, (name, sub) in frames.items():
        if not name or "ST" in name.upper() or "退" in name:
            continue
        try:
            sigs = strategies.detect_one(sid, sub, code, name, None, since=len(sub) - 1)
        except Exception:
            sigs = []
        hits.extend([s for s in sigs if s["trigger_date"] == sub["date"].iloc[-1]])
    return hits


def _sig_row(s):
    return (s["trigger_date"], s["strategy"], s["code"], s.get("name"), s.get("status"),
            json.dumps(s.get("reasons", []), ensure_ascii=False), s.get("buy_ref"),
            s.get("take_profit"), s.get("stop_loss"), s.get("score"),
            json.dumps(s.get("extra", {}), ensure_ascii=False),
            s.get("source") or "自定义策略", db.now_str())


def main():
    frames = screener.load_frames(None, bars=320)
    report = {"source_db": str(SRC_DB), "project": str(PROJECT), "dates": {}}
    for date in ("2026-12-16", "2026-12-17"):
        sub = _frame_sub(frames, date)
        before = _rows(date)
        s1_new = _detect(sub, "s1")
        s2_new = _detect(sub, "s2")
        s3_new = _detect(sub, "s3")
        codes_before = sorted({r["code"] for r in before})
        base_s2 = [r for r in before if r["strategy"] == "s2"]
        rejected = []
        for r in base_s2:
            if r["code"] not in sub:
                continue
            name, df = sub[r["code"]]
            i = int(df.index[df["date"] == date][0])
            chk = strategies.check_s2(df, i)
            rule = next(x for x in chk["rules"] if "21 日线不可破" in x["name"])
            rejected.append({"code": r["code"], "name": r["name"],
                             "signal_ok": chk["ok"], "ma_rule_pass": rule["pass"],
                             "detail": rule["detail"],
                             "stop_loss": chk["info"].get("stop_loss")})
        # 应用修复后的信号：保留非 s1/s2 存量，替换 s1/s2 为重算结果
        conn = db.get_conn()
        with db._write_lock:
            conn.execute("DELETE FROM signals WHERE date=? AND strategy IN ('s1','s2')", (date,))
            rows = [_sig_row(s) for s in s1_new + s2_new]
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO signals(date,strategy,code,name,status,reasons,"
                    "buy_ref,take_profit,stop_loss,score,extra,source,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            conn.commit()
        after = _rows(date)
        codes_after = sorted({r["code"] for r in after})
        tiers = None
        if date == "2026-12-17":
            deg = []
            snaps = push._snap_map(date, deg)
            a, b, cand = push._build_tiers(date, deg, snaps=snaps)
            tiers = {"candidates": cand,
                     "A": [[x["code"], x["name"], x["score"]] for x in (a or [])],
                     "B": [[x["code"], x["name"], x["score"]] for x in (b or [])],
                     "degraded": deg}
        report["dates"][date] = {
            "signals_before": len(before),
            "codes_before": len(codes_before),
            "by_strategy_before": {k: sum(1 for r in before if r["strategy"] == k)
                                   for k in sorted({r["strategy"] for r in before})},
            "s1_recomputed": [{"code": s["code"], "name": s["name"], "status": s["status"],
                               "stop_loss": s["stop_loss"], "reasons": s["reasons"]}
                              for s in s1_new],
            "s2_recomputed": [{"code": s["code"], "name": s["name"],
                               "status": s["status"], "stop_loss": s["stop_loss"],
                               "reasons": s["reasons"]} for s in s2_new],
            "s3_recomputed": len(s3_new),
            "s2_baseline": len(base_s2),
            "s2_rejected": rejected,
            "signals_after": len(after),
            "codes_after": len(codes_after),
            "by_strategy_after": {k: sum(1 for r in after if r["strategy"] == k)
                                  for k in sorted({r["strategy"] for r in after})},
            "tiers": tiers,
            "s3_note": "测试库仅 60 根日线，S3 需 130 根；存量 S3 信号为 0，无法重算",
        }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
