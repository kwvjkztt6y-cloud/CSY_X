"""应用内置调度：推送槽位化 + 每日扫描。

槽位（交易日，北京时间）：
- 07:50 盘前生成并发布
- 15:30 扫描（可让位给 launchd）完成后生成盘后 draft
- 16:10 发布盘后 draft

「扫描让位但推送始终启用」：检测到 launchd 任务（或 ASHARE_SCAN_IN_SCHEDULER=0）时，
本调度不再执行全市场扫描，但仍按时生成/发布推送；推送数据直接取本地库已有扫描结果。

补偿：进程在槽位时点离线时，启动后首次 tick 会对仍在补偿窗口内的槽位补跑并标记 late=1；
超过窗口则落一条可见的失败消息，避免静默。
"""
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import backfill_monitor, db, midday, push, scan, trading_calendar

logger = logging.getLogger("ashare.scheduler")

STATE = {"enabled": False, "next_run": None, "last_run": None, "last_result": None,
         "scan_enabled": None, "reason": None}
_lock = threading.Lock()


def _plist_path():
    return Path.home() / "Library/LaunchAgents/com.ashare.screener.daily.plist"


def scan_enabled():
    """扫描是否由本进程执行；launchd 已安装时让位。"""
    flag = os.environ.get("ASHARE_SCAN_IN_SCHEDULER")
    if flag == "1":
        return True
    if flag == "0":
        return False
    return not _plist_path().exists()


def _slot_minute(spec):
    h, m = spec["at"].split(":")
    return int(h) * 60 + int(m)


def _window(spec):
    cfg = push.get_config()
    key = push.WINDOW_KEY.get(spec["slot"], spec["kind"])
    return int((cfg.get("late_window_min") or {}).get(key, 100))


def _past_deadline(spec, now):
    return now.hour * 60 + now.minute > _slot_minute(spec) + _window(spec)


def _claim(trade_date, slot, late):
    """槽位锁：meta 唯一键，只有 pending/retry/failed 能被认领为 running。"""
    key = "push_slot:%s:%s" % (trade_date, slot)
    value = json.dumps({"state": "running", "at": db.now_str(), "late": int(late)},
                       ensure_ascii=False)
    conn = db.get_conn()
    with db._write_lock:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row:
            try:
                state = json.loads(row["value"]).get("state")
            except Exception:
                state = None
            if state in ("running", "done", "missed"):
                return False
            conn.execute("UPDATE meta SET value=? WHERE key=?", (value, key))
        else:
            conn.execute("INSERT INTO meta(key, value) VALUES(?, ?)", (key, value))
        conn.commit()
        return True


def _recover_stale(trade_date, slot):
    st = push.get_slot_state(trade_date, slot)
    if st.get("state") != "running" or not st.get("at"):
        return
    try:
        at = datetime.strptime(st["at"], "%Y-%m-%d %H:%M:%S")
    except Exception:
        return
    if datetime.now() - at > timedelta(minutes=15):
        conn = db.get_conn()
        with db._write_lock:
            conn.execute("DELETE FROM meta WHERE key=?",
                         ("push_slot:%s:%s" % (trade_date, slot),))
            conn.commit()
        logger.warning("槽位 %s/%s 状态 running 超时，已复位", trade_date, slot)


def _run_slot(spec, trade_date, late):
    action = spec["action"]
    if action == "generate_publish":
        try:
            push.refresh_outcomes()
        except Exception as e:
            logger.warning("盘前表现回填失败（不阻塞推送）：%s", e)
        try:
            return push.generate(push.KIND_PREMARKET, trade_date, source="scheduler",
                                 late=late, publish=True)
        except push.AlreadyPublished:
            return {"ok": True, "skipped": True, "message": "盘前推送已发布"}
    if action == "midday_generate":
        logger.info("11:32 槽位：拉取盘中快照并生成盘中资讯")
        return push.generate_midday(trade_date, late=late)
    if action == "scan_generate_draft":
        if scan_enabled():
            logger.info("15:30 槽位：开始刷新 + 全市场扫描")
            try:
                scan.run_daily(refresh_data=True, force=True)
            except Exception as e:
                logger.exception("扫描失败，仍尝试用现有数据生成盘后 draft：%s", e)
        else:
            logger.info("15:30 槽位：检测到 launchd/外部扫描，内置扫描让位，仅等待并生成推送")
            deadline = time.time() + 180
            while scan.SCAN_PROGRESS.get("running") and time.time() < deadline:
                time.sleep(5)
        prev = push._prev_trade_date(trade_date)
        if prev:
            try:
                midday.reconcile(prev, trade_date)
            except Exception as e:
                logger.warning("盘中信号盘后复核失败（不阻塞推送）：%s", e)
        try:
            return push.generate(push.KIND_POSTMARKET, trade_date, source="scheduler",
                                 late=late, publish=False)
        except push.AlreadyPublished:
            return {"ok": True, "skipped": True, "message": "盘后推送已发布"}
    if action == "publish":
        result = push.publish_due(trade_date)
        try:
            push.refresh_outcomes()
        except Exception as e:
            logger.warning("收盘后表现回填失败（不阻塞发布）：%s", e)
        return result
    raise RuntimeError("未知槽位动作：%s" % action)


def _mark_missed(spec, trade_date, reason):
    push.set_slot_state(trade_date, spec["slot"], "missed", error=reason)
    if spec["kind"] != push.KIND_MIDDAY:
        try:
            push.create_failure_notice(trade_date, spec["kind"], reason)
        except Exception as e:
            logger.warning("落失败通知失败：%s", e)
    logger.error("槽位 %s/%s 错过：%s", trade_date, spec["slot"], reason)


MIDDAY_RETRY_START = 11 * 60 + 46
MIDDAY_RETRY_END = 11 * 60 + 50


def _midday_retry_minutes(now_min):
    """11:32 失败 -> 11:46 起每分钟重试，11:50 截止。"""
    if now_min < MIDDAY_RETRY_START:
        return MIDDAY_RETRY_START - now_min
    if now_min < MIDDAY_RETRY_END:
        return 1
    return None


def _midday_notice(today, now_min, now):
    """11:45 失败先发已发布说明；重试成功后由 version+1 覆盖。"""
    if now_min < 11 * 60 + 45:
        return False
    key = "midday_notice:%s" % today
    if db.get_meta(key):
        return False
    st = push.get_slot_state(today, "midday_generate")
    if st.get("state") not in ("retry", "failed"):
        return False
    row = push._find(today, push.KIND_MIDDAY)
    if row and row["status"] == push.STATUS_PUBLISHED:
        try:
            payload = json.loads(row["payload_json"])
            quote = (payload.get("data") or {}).get("quote") or {}
            sec = next((s for s in payload.get("sections") or []
                        if s.get("type") == "intraday_signals"), None)
            if quote.get("session") == "midday" and sec is not None:
                db.set_meta(key, "done")
                return False
        except Exception:
            pass
    try:
        push.create_midday_notice(today, st.get("error") or "盘中快照或战法不可用", now=now)
        db.set_meta(key, "done")
        return True
    except Exception:
        logger.exception("盘中失败说明发布失败")
        return False


OUTCOMES_MINUTE = 15 * 60 + 40


def _run_outcomes_slot(today, now_min, now):
    if now_min < OUTCOMES_MINUTE:
        return False
    state = push.get_slot_state(today, "outcomes").get("state")
    if state in ("done", "running", "missed"):
        return False
    if not _claim(today, "outcomes", 0):
        return False
    try:
        info = push.refresh_outcomes(rounds=3)
        push.set_slot_state(today, "outcomes", "done", late=0)
        STATE["last_result"] = {"slot": "outcomes", "ok": True, "info": info}
        logger.info("15:40 表现回填完成：%s", info)
    except Exception as e:
        logger.exception("15:40 表现回填失败")
        push.set_slot_state(today, "outcomes", "failed", error=str(e), late=0)
    finally:
        try:
            backfill_monitor.record_recent(now=now)
        except Exception:
            logger.exception("回填完成情况记录失败")
    return True


def tick(now=None, force=False):
    """每秒级轮询：到点且未执行的槽位依次运行。"""
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    try:
        from . import channels
        channels.retry_due()
    except Exception:
        logger.exception("渠道重试扫描失败")
    cfg = push.get_config()
    if not cfg.get("enabled"):
        return False
    if not force and not push.is_trading_day(today):
        return False
    try:
        backfill_monitor.check_alerts(now=now)
    except Exception:
        logger.exception("回填告警检查失败")
    fired = False
    now_min = now.hour * 60 + now.minute
    for spec in push.slot_specs(cfg):
        slot = spec["slot"]
        if not spec.get("enabled", True):
            continue
        _recover_stale(today, slot)
        state = push.get_slot_state(today, slot).get("state")
        if state in ("done", "missed", "running"):
            continue
        if now_min < _slot_minute(spec):
            continue
        if _past_deadline(spec, now):
            _mark_missed(spec, today, "停机或数据延迟，已超过补偿窗口")
            fired = True
            continue
        retry = push.retry_at(today, slot)
        if retry:
            try:
                if now < datetime.strptime(retry, "%Y-%m-%d %H:%M:%S"):
                    continue
            except Exception:
                pass
        late = 1 if now_min - _slot_minute(spec) > 10 else 0
        if not _claim(today, slot, late):
            continue
        fired = True
        with _lock:
            STATE["last_run"] = db.now_str()
        try:
            result = _run_slot(spec, today, late)
            push.set_slot_state(today, slot, "done", late=late)
            push.clear_retry(today, slot)
            STATE["last_result"] = {"slot": slot, "ok": True,
                                    "id": (result or {}).get("id") if isinstance(result, dict) else None}
            logger.info("槽位 %s/%s 完成", today, slot)
        except push.DataNotReady as e:
            if slot == "midday_generate":
                minutes = _midday_retry_minutes(now_min)
                if minutes is None:
                    push.set_slot_state(today, slot, "missed", error=e.message, late=late)
                else:
                    at = push.schedule_retry(today, slot, minutes=minutes, now=now)
                    push.set_slot_state(today, slot, "retry", error=e.message, late=late)
                    logger.warning("槽位 %s/%s 数据未就绪，%s 重试：%s",
                                   today, slot, at, e.message)
            else:
                at = push.schedule_retry(today, slot, minutes=5, now=now)
                push.set_slot_state(today, slot, "retry", error=e.message, late=late)
                logger.warning("槽位 %s/%s 数据未就绪，%s 重试：%s", today, slot, at, e.message)
            STATE["last_result"] = {"slot": slot, "ok": False, "error": e.message}
        except push.PushError as e:
            push.set_slot_state(today, slot, "failed", error=e.message, late=late)
            STATE["last_result"] = {"slot": slot, "ok": False, "error": e.message}
            logger.error("槽位 %s/%s 失败：%s", today, slot, e.message)
        except Exception as e:
            logger.exception("槽位 %s/%s 异常", today, slot)
            push.set_slot_state(today, slot, "failed", error=str(e), late=late)
            STATE["last_result"] = {"slot": slot, "ok": False, "error": str(e)}
    fired = _run_outcomes_slot(today, now_min, now) or fired
    if push.is_trading_day(today):
        fired = _midday_notice(today, now_min, now) or fired
    return fired


def _loop():
    while True:
        try:
            tick()
        except Exception:
            logger.exception("内置调度异常")
        time.sleep(30)


def start():
    flag = os.environ.get("ASHARE_ENABLE_SCHEDULER")
    if flag == "0":
        STATE["reason"] = "已通过 ASHARE_ENABLE_SCHEDULER=0 关闭"
        logger.info("内置调度已禁用（ASHARE_ENABLE_SCHEDULER=0）")
        return
    STATE["scan_enabled"] = scan_enabled()
    cfg = push.get_config()
    STATE["enabled"] = bool(cfg.get("enabled"))
    st = push.scheduler_status()
    STATE["next_run"] = (st.get("next_run") or {}).get("at")
    if STATE["scan_enabled"]:
        STATE["reason"] = "推送槽位 + 每日扫描均由本进程执行"
    else:
        STATE["reason"] = "检测到 launchd/外部扫描：扫描让位，推送槽位仍由本进程执行"
    threading.Thread(target=_loop, daemon=True, name="push-scheduler").start()
    logger.info("内置调度已启动：%s；槽位 %s", STATE["reason"],
                ", ".join("%s %s" % (s["slot"], s["at"]) for s in push.slot_specs(cfg)))


def status():
    today = datetime.now().strftime("%Y-%m-%d")
    return dict(STATE,
                last_date=db.get_meta("scheduler_last_date"),
                trading_day=push.is_trading_day(today),
                calendar=trading_calendar.calendar_status(today),
                scan_enabled=scan_enabled(),
                push=push.scheduler_status())
