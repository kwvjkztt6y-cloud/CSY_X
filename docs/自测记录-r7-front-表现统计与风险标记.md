# 自测记录：r7-front 表现统计与 tier 风险标记（契约 v1.5.0）

| 项 | 内容 |
|---|---|
| 基线 | `ashare-screener-push-v1.5.0-b2-r7-20261217.tar.gz`，SHA256 `934db99b…4e6dee85` |
| 改动 | 仅 `web/app.js`、`web/index.html`、`web/style.css` |
| 服务端 | `server/` 与基线逐文件一致（`diff -rq` 无差异），未改契约、未改后端 |
| 冒烟 | r7-front 24/24；r6 鉴权回归 off 5/5 |
| 产物 | `ashare-screener-push-v1.5.0-r7-front-20261217.tar.gz` |

## 改动摘要

1. 推送页顶部新增「表现统计」面板：`GET /api/push/outcomes/summary`，近 20 日 / 全部切换（`window=20|0`），按 `direction`、`A`、`B` 三档出卡；底部注明「T+1 开盘买、扣费 10bp、持有至战法上限、不可成交剔除」。
2. 详情底部新增「表现明细」折叠区：`GET /api/push/outcomes?message_id=&page=1&page_size=200`，按方向/A/B 排序，`closed` 显示 `net_pct` 与胜/负/平，`pending` 显示「待回填」，`unfillable` 显示「不可成交」，均不伪造百分比。
3. `tier` 卡片按 `risk_flags` 渲染 `new_stock` → 「次新」、`unlock_soon` → 「解禁临近」；非数组、缺失、未知值一律忽略且不占位。

## 展示规则落实

| 契约要求 | 实现 | 结果 |
|---|---|---|
| `win_rate=null` 只显示 `display` | 卡片直接输出 `display`，`null` 时不输出样本/胜数、不参与百分比计算 | 通过 |
| 绝不出现伪 `0%` | `null` 分支无任何数字拼接；仅 `win_rate` 非 null 时显示后端 `display` | 通过 |
| 样本 1–4 笔显示「样本不足（N/5）」 | 后端 `display` 直出，前端不重算 | 通过（2/5、1/5） |
| 0 样本「暂无样本」且不带数字 | `null` 分支不渲染 `.po-sub` | 通过 |
| 合法 `0%`（样本 ≥5、0 胜）仍需显示 | 非 null 分支照常显示 `0%` + `8 笔 / 0 胜` | 通过 |
| `risk_flags` 可选、缺失不占位 | `Array.isArray` + `includes` 判定，空数组/缺失不产生标签 | 通过 |

## 冒烟用例（24/24 通过）

数据（`selftest/r7_front_seed.py`）：direction 5 笔已平仓 3 胜；A 2 笔已平仓 1 胜；B 无样本；另挂 pending 与 unfillable 各 1 笔；tier 600110 带 `["new_stock","unlock_soon","mystery_flag"]`，600111 无该字段，600112 为空数组。

| 检查 | 证据 |
|---|---|
| 三档齐全 direction/A/B | `["direction","a","b"]` |
| direction `60%` + `5 笔 / 3 胜` | 卡片文本一致 |
| A 仅「样本不足（2/5）」，无 `%`、无「笔」 | `data-rate="null"`，`.po-sub` 为空 |
| B 仅「暂无样本」，无数字 | 卡片文本无 `\d` |
| 统计区不出现伪 `0%` | 正则 `(^|[^0-9])0%` 不命中 |
| meta「近 20 个交易日」 | 通过 |
| 600110 同时出现「次新」「解禁临近」 | 标签数组含两者 |
| 600111 无字段、600112 空数组：不占位 | 两者均无这两个标签 |
| 未知 flag `mystery_flag` 忽略 | DOM 无残留 |
| 明细 9 笔、方向置前 | `rows=9 first=direction` |
| `closed` 显示净收益如 `+2.50%` 并标胜/负 | 通过 |
| `pending` 显示「待回填」且无 `%` | 通过 |
| `unfillable` 显示「不可成交」且无 `%` | 通过 |
| 明细计数「（9 笔）」 | 通过 |
| 窗口切「全部」发起 `window=0` 请求、meta 变「全部样本」 | 网络事件与 DOM 双证 |
| 切回「近 20 日」 | 通过 |
| 合法 `0%`（样本 8、0 胜）显示 `0%` + `8 笔 / 0 胜` | 通过 |
| 强制 `null`（样本 1）只显示 `样本不足（1/5）` | 通过 |
| 窄屏 420px：统计卡单列、无横向溢出 | `cols=1 overflow=false` |

## 回归

| 项 | 结果 |
|---|---|
| r6 鉴权 off 冒烟 5/5（无 Authorization、无 401、设置入口与弹窗、写接口 200） | 通过 |
| `node --check web/app.js` | 通过 |
| `server/` 与基线一致 | 通过 |

## 截图

- `docs/integration-screenshots/r7_front_outcomes.png`：表现统计三档（60% / 样本不足 / 暂无样本）
- `docs/integration-screenshots/r7_front_detail.png`：tier 风险标签与「表现明细」折叠
- `docs/integration-screenshots/r7_front_narrow.png`：窄屏单列

## 复跑

```bash
cd ashare-screener
.venv/bin/python -c "from server import db; db.init_db()"
.venv/bin/python selftest/seed_demo.py
.venv/bin/python selftest/r7_front_seed.py
.venv/bin/python -m uvicorn server.main:app --host 127.0.0.1 --port 8060
node selftest/r7_front_smoke.mjs          # 24/24
node selftest/r6r2_smoke.mjs off          # 鉴权回归，服务需在 8050
```
