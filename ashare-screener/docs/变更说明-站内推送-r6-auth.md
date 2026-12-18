# 变更说明：站内推送 r6（写路由鉴权）

| 项 | 内容 |
| --- | --- |
| 基线 | `ashare-screener-push-v1.3.0-b0-r5-20261217.tar.gz`，SHA256 `2eac6d733a3003a8aff153c0611a40a2639db319798ec54510ea7242affba018`（已校验） |
| 契约 | `契约-站内推送-鉴权与外部渠道-v1.4.0-draft.md`，SHA256 `f04d432fce46c3b82a1ae00ec2d724be781ed638c2095926056682863dc2c3c5` |
| 日期 | 2026-12-17 |
| 范围 | 仅后端鉴权；**渠道适配不做**；不改 11 条路由路径/参数/响应体 |
| payload | `schema_version` 仍为 `"1.1"` |

## 1. 三个环境变量

| 变量 | 取值 | 默认 | 行为 |
| --- | --- | --- | --- |
| `ASHARE_AUTH` | `off` / `write` / `all` | `off` | `write` 仅保护 `/api/push` 非 GET；`all` 连 GET 一起保护 |
| `ASHARE_AUTH_TOKEN` | 任意字符串，建议 ≥16 | 空 | 空或长度 <8 → 视为 disabled |
| `ASHARE_AUTH_HEADER` | 请求头名 | `Authorization` | 可改为 `X-Ashare-Token` |

启用判定：`mode ∈ {write, all} 且 len(token) >= 8`。不满足时等价 `off`，启动日志打印 `auth disabled`；启用时只打印 `sha256(token)[:8]` 指纹。

## 2. 保护范围

在 `push_api.router` 挂统一依赖 `auth.require_auth`：

- `off`：全部放行。
- `write`：`GET/HEAD/OPTIONS` 放行；7 条写路由校验：
  - `POST /messages/{id}/read`
  - `POST /read-all`
  - `POST /generate`
  - `POST /messages/{id}/publish`
  - `POST /messages/{id}/retry`
  - `POST /messages/{id}/republish`（别名）
  - `PUT /config`
- `all`：上述写路由 + 全部 GET（含 `/latest`、`/messages/latest`、`/scheduler`）都校验。

调度器 07:50 / 15:30 / 16:10 走 `push.*` 函数直调，不经 HTTP，不读取 token，不受鉴权影响。

## 3. 令牌传递与错误

- `Authorization: Bearer <token>`：`bearer ` 前缀大小写不敏感；只认该格式。
- `ASHARE_AUTH_HEADER` 为其他头名时，头值即 token。
- 不支持 query 参数。
- 使用 `hmac.compare_digest` 常量时间比较。
- 头缺失 → `401 AUTH_REQUIRED`，`detail="需要访问令牌"`。
- 头存在但错误 / 非 Bearer / 长度不足 → `401 AUTH_INVALID`，`detail="访问令牌无效"`。
- 均带 `WWW-Authenticate: Bearer`；错误体不含 token、长度、前缀或指纹。
- 日志只记录 `AUTH_REQUIRED/AUTH_INVALID` 与来源 IP，不记录头内容。

## 4. 未做（按本轮范围）

- 渠道适配器、`push_delivery`、邮件/飞书实现位均未实现；`ASHARE_CHANNEL` 等变量未接入。
- 前端未改：启用鉴权后，浏览器需按契约 §2.7 注入 token；当前 UI 不注入时会收到 401。
- 未做多用户、角色、会话、JWT、限流变更。

## 5. 自测

**50/50 通过**：原 42 项回归 + A1–A8 共 8 项。

| 用例 | 结果 |
| --- | --- |
| A1 `off` | 7 GET 200；7 写路由无 401 |
| A2 `write` + 正确 token | 7 写路由均 200；GET 无 token 200 |
| A3 `write` + 无 token | 7 写路由 401 `AUTH_REQUIRED` + `WWW-Authenticate`；GET 200 |
| A4 错 token | 401 `AUTH_INVALID`，响应无 token 片段 |
| A5 自定义头 | `X-Ashare-Token` 生效；`Authorization` 失效 |
| A6 `all` | GET 无 token 401，带 token 200 |
| A7 调度器 | 无 token 下函数直调生成/发布正常 |
| A8 回滚 | `ASHARE_AUTH=off` 后恢复 200 |

## 6. 风险与未验证

| 项 | 说明 |
| --- | --- |
| 前端 token 注入 | 未改前端；启用鉴权后现有页面写操作需补 `Authorization` 头 |
| 实网/反代 | 未在真实反向代理、HTTPS、局域网环境验证头透传 |
| 渠道 | 按范围未实现，`push_delivery` 不存在 |
| 启动日志 | 已实现指纹日志，未做日志采集端到端校验 |
