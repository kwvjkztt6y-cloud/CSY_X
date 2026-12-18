"""写路由最小鉴权（契约 v1.4.0 §2）。

- 单 token + 请求头，不引入会话/JWT/多用户；
- ASHARE_AUTH=off/write/all；token 为空或 <8 字符时等价 off；
- Bearer 或自定义头；hmac.compare_digest 常量时间；
- 仅保护 /api/push 路由（router 依赖），调度器函数直调不经 HTTP。
"""
import hashlib
import hmac
import logging

from fastapi import Request

from . import config

logger = logging.getLogger("ashare.auth")


class AuthError(Exception):
    status = 401
    headers = {"WWW-Authenticate": "Bearer"}

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def enabled():
    mode = (config.AUTH_MODE or "off").lower()
    return mode in ("write", "all") and len(config.AUTH_TOKEN or "") >= 8


def _reject(code, message, request):
    logger.warning("%s from %s", code, request.client.host if request.client else "-")
    raise AuthError(code, message)


def require_auth(request: Request):
    """router 依赖：off 放行；write 放行 GET；all 保护全部。"""
    if not enabled():
        return
    mode = (config.AUTH_MODE or "off").lower()
    if mode == "write" and request.method in ("GET", "HEAD", "OPTIONS"):
        return

    header_name = (config.AUTH_HEADER or "Authorization").strip()
    raw = request.headers.get(header_name)
    if raw is None:
        _reject("AUTH_REQUIRED", "需要访问令牌", request)

    if header_name.lower() == "authorization":
        if not raw.lower().startswith("bearer "):
            _reject("AUTH_INVALID", "访问令牌无效", request)
        supplied = raw[7:].strip()
    else:
        supplied = raw.strip()

    try:
        ok = hmac.compare_digest(supplied.encode("utf-8"),
                                 (config.AUTH_TOKEN or "").encode("utf-8"))
    except Exception:
        ok = False
    if not ok:
        _reject("AUTH_INVALID", "访问令牌无效", request)


def log_state():
    """启动日志：不回显 token 原文。"""
    if not enabled():
        logger.info("auth disabled")
        return
    fp = hashlib.sha256(config.AUTH_TOKEN.encode("utf-8")).hexdigest()[:8]
    logger.info("auth enabled mode=%s header=%s token_sha256_8=%s",
                config.AUTH_MODE, config.AUTH_HEADER, fp)
