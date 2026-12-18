# 自测记录：r6-front 前端鉴权（契约 v1.4.0 §2.7）

| 项 | 内容 |
|---|---|
| 基线 | `ashare-screener-push-v1.4.0-auth-r6-20261217.tar.gz`，sha256 `94f14d4f…af22a4` |
| 改动文件 | `web/app.js`、`web/style.css`；`server/` 逐文件一致 |
| localStorage key | `ashare_token` |
| 结果 | off 模式 4/4；write 模式 11/11 |

## 实现

- 新增 `fetchWithAuth()`：统一读取 `localStorage.ashare_token`，注入 `Authorization: Bearer <token>`；无 token 时不加头；调用方显式传入 `Authorization` 时不覆盖。
- `api()`、`download()`、`pushCall()` 全部改走该包装（覆盖页面 API、导出、推送读/写）。
- 401：弹一次密码输入框（遮罩层，不写入消息流），保存 token 后自动重放原请求一次；重放仍 401 则交给原调用方提示，不再弹第二次。
- 并发 401 共用同一个输入 Promise，只弹一次。
- 未配置 token 时不带头，`ASHARE_AUTH=off` 行为不变。

## 冒烟：off 模式（ASHARE_AUTH=off）

| 检查 | 结果 |
|---|---|
| 页面 API 请求不带 Authorization | 通过（0 条） |
| 无 401 响应 | 通过 |
| 无令牌弹窗 | 通过 |
| 写接口 `POST /api/push/read-all` 照常 200 | 通过 |

## 冒烟：write 模式（ASHARE_AUTH=write + token）

| 检查 | 结果 |
|---|---|
| 首次写请求无 Authorization → 401 | 通过 |
| 弹窗出现 | 通过 |
| 输入 token 后自动重放 | 通过 |
| 重放请求带 `Bearer test-token-…` | 通过 |
| 重放响应 200 / `{ok:true}` | 通过 |
| token 已存 `localStorage.ashare_token` | 通过 |
| 未二次弹窗 | 通过 |
| 后续写请求直接成功 | 通过 |
| `download()` 请求带 Bearer | 通过 |

服务端日志：`POST /api/push/read-all` 先 401，随后 200，仅一次 401。

## 截图

- `docs/integration-screenshots/r6_auth_modal.png`：令牌输入弹窗
- `docs/integration-screenshots/r6_auth_replay.png`：重放成功后的推送页

## 复跑

```bash
# off
ASHARE_AUTH=off .venv/bin/python -m uvicorn server.main:app --host 127.0.0.1 --port 8040
node selftest/r6_auth_smoke.mjs off
# write
ASHARE_AUTH=write ASHARE_AUTH_TOKEN=test-token-1234567890 .venv/bin/python -m uvicorn server.main:app --host 127.0.0.1 --port 8041
node selftest/r6_auth_smoke.mjs write
```
