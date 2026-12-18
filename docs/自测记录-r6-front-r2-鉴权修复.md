# 自测记录：r6-front-r2 鉴权三项修复（D-B1-01/02/03）

| 项 | 内容 |
|---|---|
| 基线 | r6-front `811f9f2e…b6a457` |
| 改动 | `web/app.js`、`web/index.html`、`web/style.css`；`server/` 逐文件一致 |
| 复测 | off 5/5；write 19/19 |

## D-B1-01：AUTH_INVALID 清空本地令牌

实现：`fetchWithAuth()` 读取 401 响应体的 `code`（`res.clone()`，不影响调用方消费）；命中 `AUTH_INVALID` 时执行 `localStorage.removeItem("ashare_token")`，再弹窗收集；重放仍 401 `AUTH_INVALID` 也清空，二次失败不再弹。

| 检查 | 结果 |
|---|---|
| 错误 token 返回 401 `AUTH_INVALID` | 通过 |
| 错误 token 触发弹窗后 localStorage 已清空 | 通过 |
| 取消弹窗后不残留 token | 通过 |
| 下一次请求重新弹窗收集 | 通过 |
| 重新收集时请求不带旧 token | 通过 |
| 输入正确 token 后自动重放 200 | 通过 |
| 正确 token 保存 | 通过 |

## D-B1-02：toast 旧 timer 清理

实现：新增模块级 `toastTimer`，每次 `toast()` 显示前 `clearTimeout(toastTimer)`，再设置新的 3200ms timer。

| 检查 | 结果 |
|---|---|
| 旧 toast 3100ms 后显示新 toast，再等 300ms | 通过：新 toast 仍可见，文本正确 |

## D-B1-03：设置入口「访问令牌」

实现：顶栏新增「设置」按钮，打开访问令牌弹窗；状态显示为「已设置 · •••••••• / 未设置」，不显示明文；支持保存与清除，与 401 弹窗共用 `localStorage.ashare_token`。

| 检查 | 结果 |
|---|---|
| 设置入口存在且可打开 | 通过 |
| 状态为掩码「已设置」 | 通过 |
| 页面 DOM 不回显明文 token | 通过 |
| 清除后 localStorage 为空、状态为未设置 | 通过 |
| 保存后写回同一存储、输入框清空 | 通过 |
| 设置后写请求直接 200，不再弹 401 框 | 通过 |

## 回归

| 模式 | 检查 | 结果 |
|---|---|---|
| off | API 请求不带 Authorization | 通过 |
| off | 无 401 | 通过 |
| off | 设置入口存在、状态未设置 | 通过 |
| off | 写接口 200 | 通过 |

服务端日志：错误 token 两次 `AUTH_INVALID`，清空后 `AUTH_REQUIRED`，正确 token 后 200。

## 截图

`docs/integration-screenshots/r6r2_settings.png`

## 复跑

```bash
ASHARE_AUTH=off .venv/bin/python -m uvicorn server.main:app --host 127.0.0.1 --port 8050
node selftest/r6r2_smoke.mjs off

ASHARE_AUTH=write ASHARE_AUTH_TOKEN=test-token-1234567890 .venv/bin/python -m uvicorn server.main:app --host 127.0.0.1 --port 8051
node selftest/r6r2_smoke.mjs write
```
