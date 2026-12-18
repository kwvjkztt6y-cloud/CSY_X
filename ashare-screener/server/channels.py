"""外部渠道适配（v1.7.0）：邮件 + 企业微信群机器人 + 投递账本。

渠道是发布后的旁路：不改 push_message，不改状态；失败只记 push_delivery。
"""
import hashlib
import json
import logging
import os
import random
import re
import smtplib
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Optional

from . import config, db

logger = logging.getLogger("ashare.channel")

CHANNEL_EMAIL = "email"
CHANNEL_WECOM = "wecom"
KNOWN_CHANNELS = {CHANNEL_EMAIL, CHANNEL_WECOM}
ACTIVE = {}
TEMPLATE_VERSION = "v1"
MAX_BODY = 4000
WECOM_MAX_BYTES = 4096
WECOM_TARGET = "wecom"
# 企业微信业务错误码：配置/密钥类问题重试也不会成功，直接失败
WECOM_NO_RETRY_ERRCODES = {40001, 40003, 40014, 40058, 93000}


@dataclass
class Rendered:
    subject: str
    body: str
    format: str
    dedupe_key: str


@dataclass
class DeliveryResult:
    ok: bool
    retryable: bool
    status_code: Optional[int] = None
    error: Optional[str] = None
    request_id: Optional[str] = None


def _env(name, default=""):
    return (os.environ.get(name) if os.environ.get(name) is not None else default) or default


def _mask_webhook(url):
    """webhook 只保留域名与路径，key 一律打码。"""
    s = str(url or "")
    s = re.sub(r"([?&]key=)[^&\s]+", r"\1***", s)
    return s


def _sanitize(text):
    s = str(text or "")
    for key in ("SMTP_PASS",):
        val = os.environ.get(key)
        if val:
            s = s.replace(val, "***")
    hook = (os.environ.get("WECOM_WEBHOOK") or "").strip()
    if hook:
        s = s.replace(hook, _mask_webhook(hook))
        m = re.search(r"[?&]key=([^&\s]+)", hook)
        if m and m.group(1):
            s = s.replace(m.group(1), "***")
    s = re.sub(r"([?&]key=)[^&\s]+", r"\1***", s)
    return s[:200]


class EmailAdapter:
    name = CHANNEL_EMAIL

    def configured(self):
        host = _env("SMTP_HOST", "smtp.qq.com")
        frm = _env("SMTP_FROM") or _env("SMTP_USER")
        user = _env("SMTP_USER")
        pwd = _env("SMTP_PASS")
        return bool(host and frm and (not user or pwd))

    def render(self, message, payload):
        from .push import KIND_LABEL, render_text
        kind = payload.get("kind")
        label = KIND_LABEL.get(kind, "推送")
        subject = ("【%s】%s" % (label, payload.get("trade_date", "")))[:60]
        body = message.get("payload_text") or render_text(payload)
        return Rendered(subject=subject, body=body[:MAX_BODY], format="text",
                        dedupe_key=message.get("dedupe_key") or "")

    def send(self, rendered, target):
        host = _env("SMTP_HOST", "smtp.qq.com")
        port = int(_env("SMTP_PORT", "465"))
        user = _env("SMTP_USER")
        pwd = _env("SMTP_PASS")
        frm = _env("SMTP_FROM") or user
        timeout = float(_env("ASHARE_CHANNEL_TIMEOUT", "5"))
        use_ssl = _env("SMTP_SSL", "auto")
        if use_ssl == "auto":
            use_ssl = port == 465
        else:
            use_ssl = use_ssl not in ("0", "false", "False")
        msg = EmailMessage()
        msg["Subject"] = rendered.subject[:60]
        msg["From"] = frm
        msg["To"] = target
        msg.set_content(rendered.body, subtype="plain", charset="utf-8")
        try:
            if use_ssl:
                server = smtplib.SMTP_SSL(host, port, timeout=timeout)
            else:
                server = smtplib.SMTP(host, port, timeout=timeout)
                if port == 587 and _env("SMTP_STARTTLS", "1") != "0":
                    server.starttls()
            with server:
                if user and pwd:
                    server.login(user, pwd)
                refused = server.send_message(msg)
            if refused:
                code = next(iter(refused.values()))[0]
                return DeliveryResult(False, False, code, _sanitize("recipient refused"), None)
            return DeliveryResult(True, False, 250, None,
                                  msg.get("Message-ID"))
        except smtplib.SMTPAuthenticationError as e:
            return DeliveryResult(False, False, getattr(e, "smtp_code", 535),
                                  _sanitize(e), None)
        except smtplib.SMTPRecipientsRefused as e:
            code = 550
            try:
                code = next(iter(e.recipients.values()))[0]
            except Exception:
                pass
            return DeliveryResult(False, False, code, _sanitize(e), None)
        except smtplib.SMTPResponseException as e:
            code = int(getattr(e, "smtp_code", 0) or 0)
            retry = code == 429 or 500 <= code <= 599
            return DeliveryResult(False, retry, code, _sanitize(e), None)
        except (socket.timeout, TimeoutError) as e:
            return DeliveryResult(False, True, None, _sanitize("timeout"), None)
        except OSError as e:
            return DeliveryResult(False, True, None, _sanitize(e), None)
        except Exception as e:
            return DeliveryResult(False, True, None, _sanitize(e), None)


REGISTRY = {CHANNEL_EMAIL: EmailAdapter()}


def _clip_bytes(text, limit):
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit].decode("utf-8", "ignore")


def _wecom_stock_blocks(kind, sections):
    """可截断的股票清单：盘后 A/B 档全部；盘中信号最多 5 只。"""
    blocks = []
    for sec in sections:
        stype = sec.get("type")
        if kind == "postmarket" and stype == "tier":
            items = sec.get("items") or []
            if items:
                title = "%s（%d 只）" % (sec.get("title") or "清单", len(items))
                blocks.append((title, ["%s %s" % (i.get("code"), i.get("name"))
                                       for i in items]))
        elif kind == "midday" and stype == "intraday_signals":
            items = (sec.get("items") or [])[:5]
            if items:
                blocks.append(("盘中信号（%d 只）" % len(items),
                               ["%s %s｜%s" % (i.get("code"), i.get("name"),
                                               i.get("industry") or "-") for i in items]))
    return blocks


def _wecom_fit(head, blocks, tail, keyword):
    """按 UTF-8 字节数压到 4096 以内；超长从尾部删股票并标注「等 N 只」。"""
    total = sum(len(b[1]) for b in blocks)
    kw_line = ("关键词：%s" % keyword) if keyword else ""

    def compose(keep):
        lines = list(head)
        left = keep
        for title, entries in blocks:
            part = entries[:left]
            left -= len(part)
            if part:
                lines.append("**%s**" % title)
                lines.extend("- " + x for x in part)
        omitted = total - keep
        if omitted:
            lines.append("…等 %d 只" % omitted)
        lines.extend(tail)
        if kw_line:
            lines.append(kw_line)
        return "\n".join(lines)

    content = compose(total)
    if len(content.encode("utf-8")) <= WECOM_MAX_BYTES:
        return content
    for keep in range(total - 1, -1, -1):
        content = compose(keep)
        if len(content.encode("utf-8")) <= WECOM_MAX_BYTES:
            return content
    return _clip_bytes(compose(0), WECOM_MAX_BYTES)


def _wecom_content(payload, keyword=""):
    from .push import DEFAULT_DISCLAIMER, DIRECTION_TITLE, KIND_LABEL
    kind = payload.get("kind")
    label = KIND_LABEL.get(kind, "推送")
    sections = payload.get("sections") or []
    head = ["## 【%s】%s" % (label, payload.get("trade_date", ""))]

    for sec in sections:
        if sec.get("type") == "headline" and sec.get("text"):
            head.append(str(sec["text"]))
            break

    if kind == "midday":
        market = next((s for s in sections if s.get("type") == "market"), None)
        if market:
            parts = []
            for it in market.get("indexes") or []:
                if it.get("pct_chg") is not None:
                    parts.append("%s %+.2f%%" % (it.get("name"), it["pct_chg"]))
            breadth = market.get("breadth") or {}
            if breadth.get("total") is not None:
                parts.append("涨 %s / 跌 %s" % (breadth.get("up"), breadth.get("down")))
            limits = market.get("limits") or {}
            if limits.get("zt") is not None:
                parts.append("涨停 %s / 炸板 %s / 跌停 %s" % (
                    limits.get("zt"), limits.get("zb"), limits.get("dt")))
            if parts:
                head.append("市场：" + "｜".join(parts))

    directions = next((s for s in sections if s.get("type") == "directions"), None)
    if directions is not None:
        items = directions.get("items") or []
        if kind == "midday":
            head.append("**盘中方向（行业聚合）**")
            for it in items:
                head.append("%d. %s（%d 只·均涨 %.2f%%）" % (
                    it.get("rank"), it.get("industry"), it.get("count") or 0,
                    it.get("pct_chg_avg") or 0))
        else:
            head.append("**%s**" % DIRECTION_TITLE.get(kind, "方向"))
            for it in items:
                head.append("%d. %s（涨停 %d 家·最高 %d 板）" % (
                    it.get("rank"), it.get("industry"),
                    it.get("limit_up_count") or 0, it.get("max_boards") or 0))
        if not items:
            head.append("未形成方向")

    tail = []
    for sec in sections:
        if sec.get("type") == "notice" and sec.get("text"):
            tail.append(str(sec["text"]).replace("\n", " ").strip())
            if len(tail) >= 2:
                break
    tail.append("> " + DEFAULT_DISCLAIMER)
    return _wecom_fit(head, _wecom_stock_blocks(kind, sections), tail, keyword)


class WecomAdapter:
    """企业微信群机器人：msgtype=markdown，HTTP POST JSON。"""
    name = CHANNEL_WECOM

    def configured(self):
        return bool(_env("WECOM_WEBHOOK").strip())

    def render(self, message, payload):
        from .push import KIND_LABEL
        label = KIND_LABEL.get(payload.get("kind"), "推送")
        subject = ("【%s】%s" % (label, payload.get("trade_date", "")))[:60]
        content = _wecom_content(payload, _env("WECOM_KEYWORD").strip())
        return Rendered(subject=subject, body=content, format="markdown",
                        dedupe_key=message.get("dedupe_key") or "")

    def send(self, rendered, target):
        hook = _env("WECOM_WEBHOOK").strip()
        if not hook:
            return DeliveryResult(False, False, None, "WECOM_WEBHOOK 未配置")
        timeout = float(_env("ASHARE_CHANNEL_TIMEOUT", "5"))
        body = json.dumps({"msgtype": "markdown",
                           "markdown": {"content": rendered.body}},
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(hook, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = resp.getcode()
                raw = resp.read(8192)
        except urllib.error.HTTPError as e:
            # 4xx 不重试；5xx 走退避重试
            return DeliveryResult(False, e.code >= 500, e.code,
                                  _sanitize("HTTP %s" % e.code), None)
        except (socket.timeout, TimeoutError):
            return DeliveryResult(False, True, None, _sanitize("timeout"), None)
        except urllib.error.URLError as e:
            if isinstance(e.reason, (socket.timeout, TimeoutError)):
                return DeliveryResult(False, True, None, _sanitize("timeout"), None)
            return DeliveryResult(False, True, None, _sanitize(e), None)
        except OSError as e:
            return DeliveryResult(False, True, None, _sanitize(e), None)
        except Exception as e:
            return DeliveryResult(False, True, None, _sanitize(e), None)
        try:
            data = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return DeliveryResult(False, True, status, _sanitize("响应不是 JSON"), None)
        try:
            errcode = int(data.get("errcode") or 0)
        except Exception:
            errcode = -1
        if errcode == 0:
            return DeliveryResult(True, False, status, None, None)
        return DeliveryResult(False, errcode not in WECOM_NO_RETRY_ERRCODES, status,
                              _sanitize("errcode %s: %s" % (
                                  errcode, data.get("errmsg", ""))), None)


REGISTRY = {CHANNEL_EMAIL: EmailAdapter(), CHANNEL_WECOM: WecomAdapter()}


def register(adapter):
    REGISTRY[adapter.name] = adapter


def load_from_env():
    """解析 ASHARE_CHANNEL；未知渠道名直接抛错（fail-fast）。"""
    raw = _env("ASHARE_CHANNEL", "off").strip()
    names = []
    for part in raw.split(","):
        part = part.strip().lower()
        if part and part != "off" and part not in names:
            names.append(part)
    for name in names:
        if name not in REGISTRY:
            raise RuntimeError("未知渠道：%s（支持：%s）" % (name, ",".join(sorted(REGISTRY))))
    ACTIVE.clear()
    for name in names:
        adapter = REGISTRY[name]
        if not adapter.configured():
            logger.warning("渠道 %s 配置不完整，已跳过", name)
            continue
        ACTIVE[name] = adapter
    logger.info("渠道启用：%s", ",".join(ACTIVE) or "off")
    return list(ACTIVE)


def targets_for(channel):
    raw = _env("ASHARE_CHANNEL_TARGETS", "")
    out = []
    if raw:
        for part in raw.split(";"):
            if ":" not in part:
                continue
            name, vals = part.split(":", 1)
            if name.strip().lower() != channel:
                continue
            out.extend([x.strip() for x in vals.split(",") if x.strip()])
        return out
    if channel == CHANNEL_WECOM:
        return [WECOM_TARGET]
    if channel == CHANNEL_EMAIL:
        from .push import get_config
        val = (get_config().get("email_to") or "").strip()
        return [x.strip() for x in val.split(",") if x.strip()]
    return []


def _dedupe(message_id, channel, target, content_hash):
    return hashlib.sha256(("%s|%s|%s|%s" % (message_id, channel, target,
                                            content_hash)).encode("utf-8")).hexdigest()[:16]


def _now():
    return db.now_str()


def _circuit_key(channel):
    return "channel_circuit_until:%s" % channel


def _streak_key(channel):
    return "channel_fail_streak:%s" % channel


def _circuit_open(channel):
    until = db.get_meta(_circuit_key(channel))
    if not until:
        return False
    try:
        if datetime.strptime(until, "%Y-%m-%d %H:%M:%S") > datetime.now():
            return True
    except Exception:
        pass
    db.set_meta(_circuit_key(channel), "")
    return False


def _record_success(channel):
    db.set_meta(_streak_key(channel), "0")


def _record_failure(channel):
    try:
        streak = int(db.get_meta(_streak_key(channel)) or 0) + 1
    except Exception:
        streak = 1
    db.set_meta(_streak_key(channel), str(streak))
    if streak >= 5:
        until = (datetime.now() + timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        db.set_meta(_circuit_key(channel), until)
        db.set_meta(_streak_key(channel), "0")
        logger.error("渠道 %s 连续 5 次失败，熔断 30 分钟至 %s", channel, until)


def backoff_seconds(attempts):
    vals = [5, 30, 120]
    base = vals[min(max(int(attempts), 1), len(vals)) - 1]
    return max(1.0, base + random.uniform(-0.2 * base, 0.2 * base))


def _next_retry(attempts):
    return (datetime.now() + timedelta(seconds=backoff_seconds(attempts))
            ).strftime("%Y-%m-%d %H:%M:%S")


def _row(delivery_id):
    r = db.query("SELECT * FROM push_delivery WHERE id=?", (delivery_id,))
    return dict(r[0]) if r else None


def _message(message_id):
    r = db.query("SELECT id,trade_date,kind,status,payload_json,payload_text,content_hash"
                 " FROM push_message WHERE id=?", (message_id,))
    return dict(r[0]) if r else None


def _attempt(row, adapter):
    delivery = _row(row["id"])
    if not delivery:
        return None
    msg = _message(delivery["message_id"])
    if not msg:
        return _finish(delivery, DeliveryResult(False, False, None, "message missing"))
    payload = json.loads(msg["payload_json"])
    msg["dedupe_key"] = delivery["dedupe_key"]
    try:
        rendered = adapter.render(msg, payload)
        result = adapter.send(rendered, delivery["target"])
    except Exception as e:
        result = DeliveryResult(False, True, None, _sanitize(e))
    return _finish(delivery, result)


def _finish(delivery, result):
    attempts = int(delivery["attempts"] or 0) + 1
    now = _now()
    max_attempts = max(1, int(_env("ASHARE_CHANNEL_RETRY", "3"))) + 1
    if result.ok:
        _record_success(delivery["channel"])
        conn = db.get_conn()
        with db._write_lock:
            conn.execute("UPDATE push_delivery SET status='sent', attempts=?, status_code=?,"
                         " last_error=NULL, request_id=?, sent_at=?, next_retry_at=NULL,"
                         " updated_at=? WHERE id=?",
                         (attempts, result.status_code, result.request_id, now, now,
                          delivery["id"]))
            conn.commit()
    else:
        _record_failure(delivery["channel"])
        if result.retryable and attempts < max_attempts:
            conn = db.get_conn()
            with db._write_lock:
                conn.execute("UPDATE push_delivery SET status='retry', attempts=?,"
                             " status_code=?, last_error=?, next_retry_at=?, updated_at=?"
                             " WHERE id=?",
                             (attempts, result.status_code, _sanitize(result.error),
                              _next_retry(attempts), now, delivery["id"]))
                conn.commit()
        else:
            conn = db.get_conn()
            with db._write_lock:
                conn.execute("UPDATE push_delivery SET status='failed', attempts=?,"
                             " status_code=?, last_error=?, updated_at=? WHERE id=?",
                             (attempts, result.status_code, _sanitize(result.error), now,
                              delivery["id"]))
                conn.commit()
    return _row(delivery["id"])


def _insert(message_id, channel, target, key, status="pending", error=None):
    now = _now()
    conn = db.get_conn()
    with db._write_lock:
        cur = conn.execute(
            "INSERT OR IGNORE INTO push_delivery(message_id,channel,target,dedupe_key,"
            "template_version,status,attempts,last_error,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,0,?,?,?)",
            (message_id, channel, target, key, TEMPLATE_VERSION, status, error, now, now))
        conn.commit()
    if cur.rowcount:
        return _row(int(cur.lastrowid))
    r = db.query("SELECT * FROM push_delivery WHERE dedupe_key=?", (key,))
    return dict(r[0]) if r else None


def dispatch(message_id, payload=None, trigger="publish"):
    """发布后触发；重复 dedupe 直接返回既有记录。"""
    if not ACTIVE:
        load_from_env()
    if not ACTIVE:
        return []
    msg = _message(message_id)
    if not msg or msg["status"] != "published":
        return []
    payload = payload or json.loads(msg["payload_json"])
    out = []
    for channel, adapter in list(ACTIVE.items()):
        for target in targets_for(channel):
            key = _dedupe(message_id, channel, target, msg["content_hash"])
            existing = db.query("SELECT * FROM push_delivery WHERE dedupe_key=?", (key,))
            if existing:
                out.append(dict(existing[0]))
                continue
            if _circuit_open(channel):
                rec = _insert(message_id, channel, target, key, "skipped", "circuit_open")
                out.append(rec)
                continue
            rec = _insert(message_id, channel, target, key)
            if not rec:
                continue
            rec = _attempt(rec, adapter)
            out.append(rec)
    return out


def retry_due(limit=50):
    """调度器 1 分钟粒度调用：扫描到期的 retry 记录。"""
    if not ACTIVE:
        load_from_env()
    if not ACTIVE:
        return 0
    rows = db.query("SELECT * FROM push_delivery WHERE status='retry'"
                    " AND next_retry_at IS NOT NULL AND next_retry_at<=?"
                    " ORDER BY next_retry_at LIMIT ?", (_now(), limit))
    n = 0
    for r in rows:
        adapter = ACTIVE.get(r["channel"])
        if not adapter:
            continue
        if _circuit_open(r["channel"]):
            conn = db.get_conn()
            with db._write_lock:
                conn.execute("UPDATE push_delivery SET status='skipped',"
                             " last_error='circuit_open', updated_at=? WHERE id=?",
                             (_now(), r["id"]))
                conn.commit()
            continue
        _attempt(dict(r), adapter)
        n += 1
    return n
