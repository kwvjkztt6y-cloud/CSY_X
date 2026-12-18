# 自测记录：站内推送 r6（写路由鉴权 A1–A8）

| 项 | 内容 |
| --- | --- |
| 日期 | 2026-12-17 |
| 基线 | r5，SHA256 `2eac6d73…affba018` |
| 被测包 | `ashare-screener-push-v1.4.0-auth-r6-20261217.tar.gz` |
| 结果 | **50/50 通过** |
| 环境 | Debian 13，Python 3.13.5，pandas 3.0.5，无 akshare |

## 1. 鉴权用例

| # | 用例 | 断言 | 结果 |
| --- | --- | --- | --- |
| A1 | `off` | 7 条 GET 200；7 条写路由无 401 | PASS |
| A2 | `write` + 正确 token | 7 条写路由均 200；GET 无 token 200 | PASS |
| A3 | `write` + 无 token | 7 条写路由 401 `AUTH_REQUIRED` + `WWW-Authenticate: Bearer`；GET 200 | PASS |
| A4 | 错 token | 401 `AUTH_INVALID`；响应不含 token、8 位片段；短 token 同样 INVALID | PASS |
| A5 | 自定义头 | `X-Ashare-Token` 生效；`Authorization` 不再生效（401） | PASS |
| A6 | `all` | GET 无 token 401；带 token 200 | PASS |
| A7 | 调度器 | 无 token 下 `push.generate(source=scheduler)` 与 16:10 槽位照常发布 | PASS |
| A8 | 回滚 | `ASHARE_AUTH=off` 后同一写路由恢复 200 | PASS |

A2 的 7 条写路由：read、read-all、generate、publish、retry、republish、config PUT，均使用有效 token 返回 200；其中 publish/retry 使用专门准备的 draft/failed 消息。

## 2. 关键输出

```text
PASS A1 off 不鉴权 - 7 GET 200，7 写路由无 401
PASS A2 write+正确 token - 7 写路由均 200，GET 免鉴权
PASS A3 write+无 token - 7 写路由 401 AUTH_REQUIRED + WWW-Authenticate；GET 200
PASS A4 错 token - 401 AUTH_INVALID，无 token 片段
PASS A5 自定义头 - 自定义头生效，Authorization 失效
PASS A6 all 模式 - all 模式 GET 401 -> 200
PASS A7 调度器不受影响 - 无 token 下函数直调/槽位仍发布
PASS A8 回滚 - AUTH=off 后恢复 200
SUMMARY 50/50
```

## 3. 回归

原 42 项全部通过：C1–C18、R1–R12、S1–S9、三槽位、四道锁、失败矩阵、akshare 兼容、D-01/D-03/D-04、A 档 75、scan_at。

## 4. 未验证

- 前端未注入 `Authorization`，启用鉴权后浏览器写操作会被 401；本次未改前端；
- 未在真实反向代理/HTTPS 环境验证头透传；
- 渠道适配与 `push_delivery` 未实现（按本轮范围）；
- 启动日志指纹未做采集端到端校验。
