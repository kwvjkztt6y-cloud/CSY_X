"""站内推送 HTTP 接口（契约 v1.2）。

正式 11 个操作：
  GET    /api/push/messages
  GET    /api/push/latest
  GET    /api/push/unread-count
  GET    /api/push/messages/{id}
  POST   /api/push/messages/{id}/read
  POST   /api/push/read-all
  POST   /api/push/generate
  POST   /api/push/messages/{id}/publish
  POST   /api/push/messages/{id}/retry
  GET    /api/push/config
  PUT    /api/push/config

兼容别名（保留一个版本，v1.3 移除）：
  GET  /api/push/messages/latest   -> /latest
  POST /api/push/messages/{id}/republish -> publish(late=1)
  GET  /api/push/scheduler         -> config 响应中的 scheduler
"""
import logging

from fastapi import APIRouter, Body, Depends, Query
from fastapi.responses import JSONResponse

from . import auth, push

logger = logging.getLogger("ashare.push")
router = APIRouter(prefix="/api/push", tags=["push"],
                   dependencies=[Depends(auth.require_auth)])


def _err(e):
    headers = None
    if isinstance(e, push.RateLimited):
        headers = {"Retry-After": str(e.retry_after)}
    return JSONResponse(status_code=e.status,
                        content={"detail": e.message, "code": e.code},
                        headers=headers)


def _mid(value):
    try:
        mid = int(value)
    except Exception:
        raise push.MessageNotFound("推送 %s 不存在" % value)
    if mid <= 0:
        raise push.MessageNotFound("推送 %s 不存在" % value)
    return mid


def _int_param(value, name, default, lo, hi):
    if value in (None, ""):
        return default
    try:
        n = int(value)
    except Exception:
        raise push.BadRequest("%s 必须是整数" % name, "INVALID_PARAM")
    if n < lo or n > hi:
        raise push.BadRequest("%s 取值范围 %d-%d" % (name, lo, hi), "INVALID_PARAM")
    return n


def _late_param(value):
    if value in (None, "", 0, "0", False):
        return 0
    if value in (1, "1", True):
        return 1
    raise push.BadRequest("late 仅支持 0 或 1", "INVALID_PARAM")


def _bool_param(value, name):
    if value in (None, "", "0", 0, False, "false", "False"):
        return False
    if value in ("1", 1, True, "true", "True"):
        return True
    raise push.BadRequest("%s 仅支持 1/0" % name, "INVALID_PARAM")


@router.get("/messages")
def api_push_messages(kind: str = Query(None), status: str = Query(None),
                      date_from: str = Query(None), date_to: str = Query(None),
                      unread_only: str = Query(None), page: str = Query(None),
                      page_size: str = Query(None), limit: str = Query(None)):
    """① 推送历史列表（含顶层未读数；limit 为 page_size 兼容别名）。"""
    try:
        page_n = _int_param(page, "page", 1, 1, 1000000)
        if page_size not in (None, ""):
            size = _int_param(page_size, "page_size", 20, 1, 100)
        elif limit not in (None, ""):
            size = _int_param(limit, "limit", 20, 1, 100)
        else:
            size = 20
        data = push.list_messages(kind=kind, status=status, date_from=date_from,
                                  date_to=date_to,
                                  unread_only=_bool_param(unread_only, "unread_only"),
                                  page=page_n, page_size=size)
        return dict(ok=True, **data)
    except push.PushError as e:
        return _err(e)


def _latest(kind=None):
    try:
        return dict(ok=True, message=push.latest_message(kind=kind))
    except push.PushError as e:
        return _err(e)


@router.get("/latest")
def api_push_latest(kind: str = Query(None)):
    """② 最新一条（不传 kind 取全类型）。"""
    return _latest(kind)


@router.get("/messages/latest")
def api_push_messages_latest_alias(kind: str = Query(None)):
    """兼容别名：旧 /messages/latest。"""
    return _latest(kind)


@router.get("/unread-count")
def api_push_unread_count():
    """③ 未读数（仅 published 且 read_at IS NULL）。"""
    return dict(ok=True, unread=push.unread_count())


@router.get("/outcomes/summary")
def outcomes_summary(window: int = Query(20), bucket: str = Query("all")):
    return push.outcomes_summary(window=window, bucket=bucket)


@router.get("/outcomes")
def outcomes_list(message_id: int = Query(None), bucket: str = Query(None),
                  status: str = Query(None), page: int = Query(1),
                  page_size: int = Query(50)):
    return push.outcomes_list(message_id=message_id, bucket=bucket, status=status,
                              page=page, page_size=page_size)


@router.get("/messages/{mid}")
def api_push_message(mid: str):
    """④ 推送详情（payload 快照 + 文本 + 读状态）。"""
    try:
        return dict(ok=True, message=push.get_message(_mid(mid)))
    except push.PushError as e:
        return _err(e)


@router.post("/messages/{mid}/read")
def api_push_read(mid: str, body: dict = Body(default={})):
    """⑤ 单条已读（幂等）。"""
    try:
        return dict(ok=True, **push.mark_read(_mid(mid)))
    except push.PushError as e:
        return _err(e)


@router.post("/read-all")
def api_push_read_all(body: dict = Body(default={})):
    """⑥ 全部已读，可按 before 限定日期。"""
    try:
        return dict(ok=True, **push.mark_all_read(body.get("before")))
    except push.PushError as e:
        return _err(e)


@router.post("/generate")
def api_push_generate(body: dict = Body(default={})):
    """⑦ 生成：premarket 默认发布，postmarket 默认 draft；force 覆盖已发布内容。"""
    try:
        data = push.generate(
            kind=body.get("kind") or push.KIND_POSTMARKET,
            trade_date=body.get("trade_date"),
            source="manual",
            late=_late_param(body.get("late")),
            publish=body.get("publish"),
            force=bool(body.get("force") or False),
        )
        return dict(ok=True, message=data)
    except push.PushError as e:
        return _err(e)


@router.post("/messages/{mid}/publish")
def api_push_publish(mid: str, body: dict = Body(default={})):
    """⑧ 发布 draft；published + late=1 为补发（吸收原 /republish）。"""
    try:
        late = _late_param(body.get("late"))
        if body.get("reason"):
            logger.info("发布/补发 %s，原因：%s", mid, body.get("reason"))
        msg = push.publish(_mid(mid), late=late,
                           force=bool(body.get("force") or False))
        return dict(ok=True, message=msg)
    except push.PushError as e:
        return _err(e)


@router.post("/messages/{mid}/republish")
def api_push_republish_alias(mid: str, body: dict = Body(default={})):
    """兼容别名：等价于 publish(late=1)。"""
    try:
        if body.get("reason"):
            logger.info("补发 %s，原因：%s", mid, body.get("reason"))
        return dict(ok=True, message=push.publish(_mid(mid), late=1))
    except push.PushError as e:
        return _err(e)


@router.post("/messages/{mid}/retry")
def api_push_retry(mid: str):
    """⑨ 失败重试：仅 status=failed。"""
    try:
        return dict(ok=True, message=push.retry(_mid(mid)))
    except push.PushError as e:
        return _err(e)


@router.get("/config")
def api_push_config():
    """⑩ 配置 + 槽位状态（吸收原 /scheduler）。"""
    return dict(ok=True, config=push.get_config(), scheduler=push.scheduler_status())


@router.put("/config")
def api_push_config_update(body: dict = Body(default={})):
    """⑪ 部分更新配置，返回 config 与 scheduler。"""
    try:
        cfg = push.update_config(body)
        return dict(ok=True, config=cfg, scheduler=push.scheduler_status())
    except push.PushError as e:
        return _err(e)


@router.get("/scheduler")
def api_push_scheduler_alias():
    """兼容别名：旧 /scheduler。"""
    return dict(ok=True, **push.scheduler_status())
