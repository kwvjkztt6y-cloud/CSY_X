# 契约增量：持仓 v2（多笔买入 / 加权成本 / 盈亏与仓位 / 止盈止损）

| 项 | 内容 |
| --- | --- |
| 版本 | **v2.1（定稿，可进入开发）**；v2.0 为评审稿，已归档 |
| 日期 | 2026-12-18 |
| 作者 | 架构师 |
| 基线 | CSY_X `r11-final`（交付包 `ashare-screener-push-r11-final-20261218.tar.gz`，sha256 `c4fa09d5…65a7`）：`server/db.py`、`server/market.py`、`server/main.py`、`web/app.js`、`web/index.html` |
| 对应 PRD | `PRD增量-持仓录入-20261218.md` v1.0；**v1.2 同步中**（追认本文档 §2 的 6 处范围扩展） |
| 决策依据 | 用户 2026-12-18 拍板：§2 六条冲突以用户决定为准；§12 D1–D7 全部按架构建议收口（见 §12 与 §14） |
| 改动性质 | 增量：新增 `portfolio_lots` 子表 + `portfolio` 两列；接口新增 PATCH 与 lots 三接口；**不改动现有其它表** |
| 本轮范围 | 数据模型、迁移方案、接口契约、计算口径、空值覆盖治理、验收与回归清单、改动落点、**前后端联调口径**；**不含业务代码实现** |
| 交付物 | 本文档（工作区路径 + 共享区路径 + sha256 见 §13） |

---

## 0. 结论先行

1. **数据模型选 `portfolio_lots` 子表**（每笔一行：`code / buy_date / price / shares`），`portfolio` 表保留为「标的行」（`code UNIQUE`，一条股票一行），继续承载 `note`、`止盈价`、`止损价`，并保留 `cost / shares` 两列作为**只写不读的汇总镜像列**（用于回滚兼容）。理由与三套方案对比见 §3。**列表口径仍是“一行一只股票”**，与 PRD「一次一只、code 唯一」不冲突。
2. **空值覆盖的根因是 `ON CONFLICT(code) DO UPDATE SET cost=excluded.cost, shares=excluded.shares, note=excluded.note`**（`server/market.py:686-689`）。v2 所有写接口改为**只拼装提交字段的动态 SET**，并把「字段缺省」与「显式 null（清空）」严格区分；新增遇重复 `code` 直接 `409`，不再静默 upsert。
3. **接口用 `PATCH` 做编辑**（部分更新），`POST` 只做新增；单笔标的允许在行内直接改成本/股数，多笔标的的成本/股数只读、必须逐笔改（`409 PORTFOLIO_MULTI_LOT`，防止把“加权成本”写回覆盖明细）。
4. **口径全部沿用 PRD**：`kind` 派生（成本价或股数任一有值 = 持仓）、清空成本价保留股数、价格源 `snapshot > daily`、`pnl_pct = price/avg_cost − 1`、错误码 `400/404/409`、不新增 `type` 字段。本次新增的计算项补三条明确基准：**加权成本用“配对 lot 的股数加权”**、**盈亏比例以加权成本为基**、**仓位占比分母用组合总市值（`weight_basis=market_value`）**，详见 §7。
5. **与 PRD v1.0 的 6 处范围冲突已由用户拍板确认**（v2.1 定稿）：按本文档范围实现，PRD v1.2 正在同步追认。冲突条目在 §2 逐条标为「已决」；若后续 PRD v1.2 与本文档仍有出入，**以本文档 §3–§7 为准并回写 PRD**（口径变更须走契约版本号，禁止口头变更）。

---

## 1. 现状事实（已核对基线代码）

| # | 事实 | 证据位置 |
| --- | --- | --- |
| F1 | `portfolio` 表结构：`id, code UNIQUE, name, cost REAL, shares INTEGER, note, created_at, updated_at`，无 `type`、无日期、无止盈止损 | `server/db.py:62-64` |
| F2 | 接口只有 3 个：`GET /api/portfolio`、`POST /api/portfolio`、`DELETE /api/portfolio/{pid}`，**无 PATCH/PUT** | `server/main.py:215-238` |
| F3 | `POST` 校验只有“6 位代码 + 代码在股票池”，`cost` 直接 `float()`、`shares` 直接 `int()`（`100.5` 会被静默截断成 100） | `server/main.py:220-233` |
| F4 | 落库是**整行覆盖**：`ON CONFLICT(code) DO UPDATE SET cost=excluded.cost, shares=excluded.shares, note=excluded.note` → 未提交字段被写成 `NULL` | `server/market.py:676-691` |
| F5 | `_position_metrics` 在**无日线时直接 `return None`**，`portfolio_list` 于是丢掉 `cost/shares`，手工数据随行情缺失而消失 | `server/market.py:596-597`、`646-659` |
| F6 | 价格取值 `price = snap.price or last.close`，只回一个 `live` 布尔，**不返回价格来源与时间** | `server/market.py:601-605` |
| F7 | 后端已算 `position_value`、`pnl_amount`，但**前端未使用**；表格 12 列里没有股数/市值/浮盈额 | `server/market.py:660-663`、`web/app.js:2770-2789` |
| F8 | 汇总 `holds` 只看 `cost`（`sum(1 for x in items if x.get("cost"))`），只填股数会被算成自选 | `server/market.py:668-669` |
| F9 | 前端只有新增表单 + 行尾「移除」，无编辑入口；每日信号「＋」用两次 `prompt()` 提交空值 | `web/app.js:2793-2807`、`2810-2825`、`1605` |
| F10 | `portfolio` 只被 3 处引用：`server/market.py`、`server/main.py`、`web/app.js`（另有 `dev/mock_server.py:335` 的 mock）。**推送（`push.py`/`push_api.py`/`midday.py`）、扫描（`scan.py`/`screener.py`）、状态页都不读持仓** | 全仓 grep `portfolio` 结果 |
| F11 | 已有成熟「启动时轻量迁移」范式：`init_db()` 里 `PRAGMA table_info` 判列 + `ALTER TABLE ADD COLUMN` + `executescript(SCHEMA)`，全程持 `_write_lock` | `server/db.py:281-332` |
| F12 | `snapshot.updated` 是 `"YYYY-MM-DD HH:MM:SS"` 文本；`daily.date` 是 `"YYYY-MM-DD"`；全局 `_clean()` 会把 float 统一 `round(…, 4)`，因此金额/百分比必须在领域层自己取 2 位 | `server/sources.py:134`、`server/main.py:44-60` |

---

## 2. 与产品经理 PRD v1.0 的冲突清单（6 条已决）

> 处理原则（v2.1 定稿）：**PRD 已定口径（D1/D2、校验规则、价格源、公式、错误码、不新增 type、code 唯一、一行一只）全部照用**；下列 6 条曾与 PRD v1.0 的「不做」条款冲突，现**已由用户拍板按本契约执行**，PRD v1.2 同步追认。开发不再等待追认，**本条表即开发依据**。

| # | PRD v1.0 原文 | 用户决定（2026-12-18） | 冲突性质 | 本契约执行 | 状态 |
| --- | --- | --- | --- | --- | --- |
| C1 | §2.4「**买入日期**：本轮不做」 | 要做 | 范围扩展 | `portfolio_lots.buy_date`（每笔一个日期），派生 `first_buy_date / hold_days`；老数据迁移后为 `NULL` | **已决** |
| C2 | §2.4「**多笔分批**：本轮不做，且不建议近期做」 | 要做，同一只可记多笔、自动加权 | **直接冲突** | 新增 `portfolio_lots`，列表仍一行汇总；**不做**卖出配对/FIFO/已实现盈亏 | **已决** |
| C3 | §2.5「**仓位占比**：属组合管理，不做」 | 要做，分母=组合总市值 | **直接冲突** | 仅算“单只市值 / 组合总市值”，**不落库、不做组合看板**；`portfolio_total` 实时派生 | **已决** |
| C4 | §2.5「价格提醒、条件单、**止损委托**不做」 | 要止盈价/止损价，到价在列表标出 | 部分冲突（只要“标出”，不要委托/推送） | 标的级两个价格 + 命中标记；**不发委托、不进推送、不进 `triggers`** | **已决** |
| C5 | §0/§4.1「复用 `portfolio` 表，**不新增表、不做迁移**」；H-22「表清单与 r11-final 一致」 | 要做多笔 → 接受新表与迁移 | **直接冲突** | 新增 1 张 `portfolio_lots` + `portfolio` 加 2 列；**H-22 断言改写**为“无新增 type 字段、`portfolio` 仍 code 唯一、其它表零改动” | **已决**（验收条款同步改写） |
| C6 | §3.2「行内改 **3 个字段**（成本价、股数、备注）」 | 接受多笔时行内成本/股数只读 | 交互假设冲突 | 单笔标的行为与 PRD 一致；**多笔标的成本/股数只读**，编辑走“展开明细”（§5.4） | **已决** |

**结论**：以上 6 条不再作为评审阻塞项。**PRD v1.2 若与本文档不一致，以本文档 §3–§7 为准**，并由产品在 v1.2 定稿时回写；任何口径调整必须升契约版本号（v2.1 → v2.2）并通知前后端，禁止口头变更。附录 C 的「PRD v1.0 裁剪方案」仅作备查，**本轮不采用**。

---

## 3. 数据模型

### 3.1 目标形态

```
portfolio（标的行，code UNIQUE，一行一只）
├─ id, code, name, note
├─ take_profit_price, stop_loss_price        ← v2 新增（标的级）
├─ cost, shares                              ← 兼容镜像列：恒等于 lots 汇总，只写不读
└─ created_at, updated_at
        │ 1:N
        ▼
portfolio_lots（每笔买入，真源）
└─ id, portfolio_id, code, buy_date, price, shares, created_at, updated_at
```

- **`kind` 不落库**：`hold` = 存在 `price>0` 或 `shares>0` 的 lot；`watch` = 无有效 lot。遵循 PRD §4.1「不新增 type 字段」。
- **列表仍一行一只**：`GET` 返回的 `items` 以 `portfolio` 行为单位，`lots` 内联在 item 里供展开，不额外请求。
- **自选 = 零 lot 的标的行**：不是第二张表，也不是另一条记录。

### 3.2 选型对比

| 方案 | 做法 | 优点 | 致命问题 | 结论 |
| --- | --- | --- | --- | --- |
| A. 单行 + JSON | `portfolio.lots_json TEXT` 存数组 | 零 DDL | 每次读改写整列、无法 SQL 聚合/索引、并发写易互相覆盖、与仓库「表即结构」风格不符；逐笔编辑要重写全数组，正是本轮要消灭的“整块覆盖” | 否 |
| B. 单行多列 | 只加 `buy_date`，仍一条 | 改动最小 | **无法表达多笔**，加权成本无从计算，用户第 3 条需求直接落空 | 否 |
| C. 子表 `portfolio_lots` | 每笔一行，外键关联标的行 | 逐笔可增删改；加权成本一条 SQL 聚合；索引可查；迁移可幂等回填；回滚只需 `DROP TABLE` | 需要一次迁移 + 双表事务一致性 | **采用** |

### 3.3 字段定义（含可空语义）

**`portfolio`（增量列）**

| 字段 | 类型 | 可空 | 语义 | 校验 |
| --- | --- | --- | --- | --- |
| `take_profit_price` | REAL | 是 | 止盈价，`NULL` = 未设置 | 有值须 `>0`、≤2 位小数、≤100,000；与 `stop_loss_price` 同时有值时须 `tp > sl` |
| `stop_loss_price` | REAL | 是 | 止损价，`NULL` = 未设置 | 同上 |
| `cost` | REAL | 是 | **兼容镜像**：`avg_cost` 的 4 位小数快照，仅供回滚到 r11-final 读取 | 业务不可直接写，由事务重算 |
| `shares` | INTEGER | 是 | **兼容镜像**：`shares_total` | 同上 |

**`portfolio_lots`（新表）**

| 字段 | 类型 | 可空 | 语义 | 校验 |
| --- | --- | --- | --- | --- |
| `id` | INTEGER PK AUTOINCREMENT | 否 | 笔次 id，前端定位用 | — |
| `portfolio_id` | INTEGER | 否 | 所属标的行；`portfolio.id` | 必须存在，否则 404 |
| `code` | TEXT | 否 | 冗余存代码（便于跨标的查询/对账） | 6 位数字，与所属标的一致 |
| `buy_date` | TEXT | **是** | 买入日期 `YYYY-MM-DD`；`NULL` = 未记录（老数据迁移后全为 `NULL`） | 合法日期且 `<= 今天`；不接受未来日期 |
| `price` | REAL | **是** | 每股价成本；`NULL` = 未填（只记股数） | 有值须 `>0`、≤2 位小数（不接受 3 位以上）、≤100,000 |
| `shares` | INTEGER | **是** | 股数；`NULL` = 未填（只记成本） | 有值须为正整数、≤10 亿；`100.5` 必须拒绝，**不得 `int()` 截断** |
| `created_at` / `updated_at` | TEXT | 否 | `YYYY-MM-DD HH:MM:SS` | 服务端写 |

**每笔约束（服务端强制）**：`price` 与 `shares` **至少一个非空**，否则 `400 LOT_EMPTY`（一笔什么都没有的 lot 无意义）。整行口径（成本价或股数任一有值 = 持仓）由“至少一条有效 lot”表达。

### 3.4 不变式（后端必须始终成立，验收可 SQL 断言）

1. `portfolio.code` 全局唯一；`portfolio_lots.portfolio_id` 必须能在 `portfolio` 中找到。
2. `portfolio_lots` 中不存在「同一 `portfolio_id` 下 `buy_date/price/shares` 全空」的行。
3. `portfolio.cost/shares`（镜像）在**每次 lots 变更的同一事务内**重算；不参与任何读取路径（仅回滚到旧代码时被读）。
4. 同一 `code` 的 `portfolio_lots.code` 全部相等（冗余列一致性）。
5. `kind` 由 lots 实时派生，不落库；不得出现 `kind=watch` 但存在有效 lot 的行。

---

## 4. 迁移方案（SQLite）

### 4.1 迁移原则

- **沿用仓库既有范式**：全部写进 `server/db.py::init_db()`（`server/db.py:281-332`），`PRAGMA table_info` 判列、`CREATE TABLE IF NOT EXISTS`、单事务、持 `db._write_lock`；不引入 Alembic/独立迁移文件。
- **幂等**：DDL 幂等；回填仅执行一次，用 `meta['portfolio_lots_v2']='1'` 作为闸门（**不能只靠 `NOT EXISTS` 判重**——用户若主动删光某标的的 lot 后重启，仅靠判重会从旧镜像列“复活”一笔幽灵 lot）。
- **可回滚**：只新增表与列，不改既有列；回滚 `DROP TABLE portfolio_lots`，`portfolio` 新增的 2 列保留不用（SQLite 老版本无 `DROP COLUMN`，保留列最稳）。
- **先备份**：首次迁移前把 `data/ashare.db` 复制为 `data/ashare.db.bak-v2-YYYYmmddHHMMSS`；备份失败只记 `warning`，不阻断启动（只读挂载场景）。

### 4.2 DDL

```sql
CREATE TABLE IF NOT EXISTS portfolio_lots(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  portfolio_id INTEGER NOT NULL,
  code TEXT NOT NULL,
  buy_date TEXT,
  price REAL,
  shares INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_portfolio_lots_pid ON portfolio_lots(portfolio_id, id);
CREATE INDEX IF NOT EXISTS idx_portfolio_lots_code ON portfolio_lots(code);
```

- **不建 FOREIGN KEY**：连接未开 `PRAGMA foreign_keys=ON`（`server/db.py:269-278`），加 FK 不会生效反而误导；级联删除在应用层事务里显式做（§5.4 E4）。
- **不加 `CHECK` 约束**：现有库可能有 `cost=0`、`shares<=0` 的历史脏数据，`CHECK` 会让建表/回填整批失败；校验放应用层（与 PRD §4.1 一致）。

### 4.3 存量单行 → 一笔 lot 的回填

```sql
INSERT INTO portfolio_lots(portfolio_id, code, buy_date, price, shares, created_at, updated_at)
SELECT p.id, p.code, NULL, p.cost, p.shares,
       COALESCE(NULLIF(p.created_at,''), datetime('now','localtime')),
       COALESCE(NULLIF(p.updated_at,''), NULLIF(p.created_at,''), datetime('now','localtime'))
FROM portfolio p
WHERE (p.cost IS NOT NULL OR p.shares IS NOT NULL)
  AND NOT EXISTS (SELECT 1 FROM portfolio_lots l WHERE l.portfolio_id = p.id);
```

| 存量形态 | 迁移结果 | 列表表现 |
| --- | --- | --- |
| `cost=1500, shares=100` | 1 笔 `price=1500, shares=100, buy_date=NULL` | 持仓；加权成本 1500.00；市值/浮盈/盈亏比例照算；`hold_days=null`（日期未知） |
| `cost=1500, shares=NULL` | 1 笔 `price=1500, shares=NULL` | 持仓；盈亏比例可算；股数/市值/浮盈额 `--`（PRD H-09） |
| `cost=NULL, shares=100` | 1 笔 `price=NULL, shares=100` | 持仓；市值可算；浮盈额/比例 `--`（PRD H-10） |
| `cost=NULL, shares=NULL` | 不建 lot | 自选；`kind=watch`；`lots=[]` |
| `cost=0` / `shares=0`（历史脏数据） | 原样保留进 lot | 聚合时 `price>0`、`shares>0` 才参与计算 → 展示为 `--`，并记 `warning`；**不自动修正**（不猜用户意图） |

> 迁移**不改写任何数值、不新增 `buy_date` 猜测值**。`buy_date=NULL` 是显式语义“未知”，不得用 `created_at` 冒充买入日期（否则持有天数整片失真）。

### 4.4 迁移步骤（单事务）

```python
# server/db.py::init_db() 内，executescript(SCHEMA) 之后
conn.executescript(LOTS_DDL)                                  # 1. 建表建索引（幂等）
for col, typ in [("take_profit_price","REAL"), ("stop_loss_price","REAL")]:
    if col not in pcols:                                       # 2. 判列加列
        conn.execute("ALTER TABLE portfolio ADD COLUMN %s %s" % (col, typ))
if db.get_meta("portfolio_lots_v2") != "1":                    # 3. 一次性回填
    _backup_db_file()                                          #    先备份，失败仅告警
    conn.execute(BACKFILL_SQL)                                 #    存量单行 → 一笔 lot
    conn.execute("INSERT INTO meta(key,value) VALUES('portfolio_lots_v2','1') "
                 "ON CONFLICT(key) DO UPDATE SET value='1'")
conn.commit()                                                  # 4. 提交（异常则整体回滚）
```

### 4.5 回滚路径

| 层级 | 动作 | 结果 |
| --- | --- | --- |
| 代码回滚 | 还原 `server/db.py`/`market.py`/`main.py`/`web/*` 到 r11-final | 旧代码读 `portfolio.cost/shares` → 显示**加权后的单值**（多笔明细不可见，但不报错） |
| 数据回滚 | `DROP TABLE portfolio_lots;` + `DROP INDEX idx_portfolio_lots_*;` | 回到单行模型；`portfolio` 多出的 2 列闲置 |
| 完全回滚 | 用 `data/ashare.db.bak-v2-*` 覆盖 | 与迁移前逐字节一致 |

---

## 5. 接口契约

### 5.1 端点总表

| # | 方法 | 路径 | 语义 | 成功 | 失败 |
| --- | --- | --- | --- | --- | --- |
| E1 | GET | `/api/portfolio` | 列表：每只一行汇总 + 内联 `lots` | 200 | — |
| E2 | POST | `/api/portfolio` | **仅新增**标的（可带首笔） | 201 | 400 / **409 `PORTFOLIO_EXISTS`** |
| E3 | PATCH | `/api/portfolio/{id}` | 编辑标的层；**单笔时**可直接改成本/股数/日期 | 200 | 400 / 404 / **409 `PORTFOLIO_MULTI_LOT`** |
| E4 | DELETE | `/api/portfolio/{id}` | 删标的 + 级联删其所有 lot | 200 | 404 |
| E5 | POST | `/api/portfolio/{id}/lots` | 追加一笔买入 | 201 | 400 / 404 |
| E6 | PATCH | `/api/portfolio/{id}/lots/{lot_id}` | 改某一笔 | 200 | 400 / 404 |
| E7 | DELETE | `/api/portfolio/{id}/lots/{lot_id}` | 删某一笔（删完即转自选） | 200 | 404 |

- **方法选择依据**：编辑用 `PATCH` 是为了让「字段缺省 ≠ 清空」在协议层成立（`PUT` 语义是整体替换，会重演空值覆盖）。PRD §4.2 允许「带 id 的 POST」替代，但必须区分新增/更新且只写提交字段；本契约采用 `PATCH`，验收只看行为。
- **路由顺序**：`/api/portfolio/{id}` 的 `id` 声明为 `int`，`/api/portfolio/{id}/lots/...` 为独立更长路径，需在 `{id}` 路由**之前**注册以避免歧义。
- **鉴权**：现状 `/api/portfolio` 无鉴权（`server/main.py:215-238`），v2 维持不变（本地单用户）；不引入 `push_api` 的 token 机制，避免回归影响面扩大。
- **联调入口**：前端写请求的字段白名单、逐条请求样例、错误码→前端动作、上线与迁移顺序，统一见 **§14 前后端联调口径**（联调以此为准）。

### 5.2 E1 `GET /api/portfolio` 响应

```json
{
  "items": [{
    "id": 3, "code": "600519", "name": "贵州茅台", "kind": "hold",
    "note": "底仓",
    "cost": 1508.0, "avg_cost": 1508.0, "shares": 100, "cost_basis": 150800.0,
    "position_value": 151200.0, "pnl_amount": 400.0, "pnl_pct": 0.27,
    "pnl_partial": false,
    "weight_pct": 15.12,
    "lot_count": 2, "first_buy_date": "2026-11-02", "hold_days": 46,
    "hold_days_partial": false,
    "take_profit_price": 1650.0, "stop_loss_price": 1420.0,
    "hit_take_profit": false, "hit_stop_loss": false, "target_state": null,
    "price": 1512.0, "price_source": "snapshot", "price_time": "2026-12-18 14:52:00",
    "data_date": "2026-12-17", "pct_chg": 0.8, "amplitude": 3.1, "live": true,
    "ma3": 1494.2, "ma21": 1470.5, "limit_day": "2026-12-05", "limit_low": 1450.0,
    "triggers": [{"type": "跌破 3 日线", "level": "warn", "action": "止盈/减仓",
                  "detail": "现价 1512.00 < MA3 1494.20"}],
    "lots": [
      {"id": 11, "buy_date": "2026-11-02", "price": 1500.0, "shares": 60,
       "created_at": "2026-11-02 10:30:00", "updated_at": "2026-11-02 10:30:00"},
      {"id": 12, "buy_date": "2026-12-01", "price": 1520.0, "shares": 40,
       "created_at": "2026-12-01 14:05:00", "updated_at": "2026-12-01 14:05:00"}
    ],
    "error": null
  }],
  "alerts": 1, "holds": 2, "watches": 3,
  "portfolio_total": {
    "market_value": 1000000.0, "cost_basis": 980000.0,
    "pnl_amount": 20000.0, "pnl_pct": 2.04,
    "weight_basis": "market_value", "covered_items": 5
  },
  "price_times": {"snapshot": "2026-12-18 14:52:00", "daily": "2026-12-17"},
  "rules": [ ... 4 条规则，原样 ... ],
  "as_of": "2026-12-17",
  "caliber": "…（沿用原口径文案，追加“多笔买入按股数加权计算成本价”）"
}
```

**字段语义与可空规则**

| 字段 | 类型 | 可空 | 含义 / 为 null 的条件 |
| --- | --- | --- | --- |
| `kind` | string | 否 | `hold`｜`watch`；由 lots 派生（§3.4） |
| `cost` / `avg_cost` | number | 是 | 每股加权成本；无有效成本时为 `null`。两字段同值，`cost` 仅为兼容旧前端/旧 mock |
| `shares` | number | 是 | 总股数；所有 lot 都无股数时 `null`（**不得回 0**） |
| `cost_basis` | number | 是 | 已投入成本 `Σ(price×shares)`（仅配对 lot）；无配对时 `null` |
| `position_value` | number | 是 | `price × shares`；价格或股数缺失时 `null` |
| `pnl_amount` | number | 是 | 浮盈额（仅配对股数）；价格/成本缺失时 `null` |
| `pnl_pct` | number | 是 | 盈亏比例（%），保留 2 位；`avg_cost` 或 `price` 为 null 时 `null` |
| `pnl_partial` | bool | 否 | `true` = 部分股数无成本，`pnl_amount/pnl_pct` 只覆盖有成本部分 |
| `weight_pct` | number | 是 | 仓位占比（%）；`position_value` 为 null 或组合总市值为 0 时 `null` |
| `lot_count` | int | 否 | 明细笔数；`0` = 自选 |
| `first_buy_date` | string | 是 | 有日期的最早一笔；全无日期时 `null` |
| `hold_days` | int | 是 | 自然日持有天数；`first_buy_date` 为 null 时 `null` |
| `hold_days_partial` | bool | 否 | `true` = 存在无日期 lot，`hold_days` 为“≥ 实际天数”的下界 |
| `take_profit_price` / `stop_loss_price` | number | 是 | 标的级止盈/止损；`null` = 未设置 |
| `hit_take_profit` / `hit_stop_loss` | bool | 否 | 到价标记；价格缺失或自选行恒 `false` |
| `target_state` | string | 是 | `stop_loss`（优先）｜`take_profit`｜`null` |
| `price_source` | string | 是 | `snapshot`｜`daily`；`price` 为 null 时 `null` |
| `price_time` | string | 是 | 快照 `snapshot.updated` 或日线 `daily.date` |
| `lots` | array | 否 | 明细；自选为 `[]`；按 `id ASC` |

- **排序不变**：`items` 仍按「触发提醒条数降序、再 `code` 升序」（`server/market.py:665`），避免编辑后行位置跳动（PRD §3.3）。
- **`holds/watches` 口径变更**：由 `kind` 统计（PRD D1 已确认），不再只看 `cost`（F8 的 bug 一并修掉）。
- **`_clean()` 提醒**：全局 `_clean` 只 round 到 4 位（`server/main.py:53`），故金额/百分比必须在 `portfolio` 领域层显式 `round(x, 2)`，不能依赖 `_clean`。

### 5.3 E2 `POST /api/portfolio`（仅新增）

请求体（`application/json`）：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `code` | string | 是 | 6 位数字；须存在于 `stock` 表，否则 400 `STOCK_NOT_FOUND` |
| `cost` | number\|null\|"" | 否 | 首笔成本价；`""` 按 `null` 处理 |
| `shares` | number\|null\|"" | 否 | 首笔股数 |
| `buy_date` | string\|null | 否 | 首笔买入日期 |
| `note` | string\|null | 否 | ≤50 字 |
| `take_profit_price` / `stop_loss_price` | number\|null | 否 | 标的级 |

- `cost` 或 `shares` 任一非空 → 同事务内建 1 笔 lot；两者都空 → 建自选行（`lots=[]`）。
- **重复 `code` → 409**`{"detail":"该股票已在列表中，请点该行「编辑」修改","code":"PORTFOLIO_EXISTS"}`，**不得 upsert**（PRD F1/H-11）。
- 成功 `201`，返回 `{"ok":true,"item":<5.2 的 item>,"totals":<5.2 的 portfolio_total>}`，前端可直接插入行。

### 5.4 E3 `PATCH /api/portfolio/{id}`（编辑）

允许字段：`note`、`take_profit_price`、`stop_loss_price`、`cost`、`shares`、`buy_date`、`id`（若传须等于路径 id）。其余字段 → 400 `UNKNOWN_FIELD`；空 body（无任何允许字段）→ 400 `EMPTY_PATCH`。

**缺省 vs 清空**：`key` 不出现 = 保持原值；`key` 出现且值为 `null`（或 `""`）= 清空。

| 情形 | `cost/shares/buy_date` 的处理 |
| --- | --- |
| `lot_count == 0`（自选） | 若 `cost`/`shares` 至少一个非空 → **新建 1 笔 lot**（自选转持仓）；两者都 `null` → 不建 lot，维持自选（no-op） |
| `lot_count == 1` | 部分更新该笔；**若更新后 `price` 与 `shares` 同时为 `null` → 删除该笔**（整行转自选，PRD H-08） |
| `lot_count >= 2` | 若 body 含 `cost`/`shares`/`buy_date` → **409**`{"detail":"该股票有多笔买入，请展开明细逐笔修改","code":"PORTFOLIO_MULTI_LOT"}`；只含 `note`/止盈止损时正常执行 |

- 成功 `200`，返回 `{"ok":true,"item":…,"totals":…}`；前端就地替换该行，不整表重渲染、不改变滚动位置（PRD §3.3）。
- 校验失败 `400`，`item` 不返回；前端保持编辑态与原值（PRD §3.2-3）。
- 编辑**不影响触发提醒**：`triggers` 的 4 条规则只依赖价格/均线，`alerts` 计数不变（PRD H-21）。

### 5.5 E5–E7 明细三接口

| 接口 | 请求体 | 语义 | 响应 |
| --- | --- | --- | --- |
| E5 `POST /api/portfolio/{id}/lots` | `buy_date?`, `price?`, `shares?`（至少一个非空，否则 400 `LOT_EMPTY`） | 追加一笔；标的行须存在（404） | 201 `{ok, item, totals}` |
| E6 `PATCH /api/portfolio/{id}/lots/{lot_id}` | `buy_date?`, `price?`, `shares?`，缺省=不改 | 部分更新；更新后两者皆空 → 400 `LOT_EMPTY`（如需转自选请用 `DELETE`） | 200 `{ok, item, totals}` |
| E7 `DELETE /api/portfolio/{id}/lots/{lot_id}` | — | 删除一笔；**删到 `lot_count=0` 即转自选**，`note`/止盈止损保留不删（避免误删丢数据） | 200 `{ok, item, totals, deleted:1}` |

- 三接口都用 `item` 回传重算后的汇总，前端无需二次拉取。
- `totals` 为全局口径（含所有标的），前端用它重算其它行的 `weight_pct`：`weight = position_value / totals.market_value × 100`（公式见 §7.5）。

### 5.6 错误码与错误体

```json
{"detail": "股数需为正整数", "code": "INVALID_SHARES", "field": "shares"}
```

| HTTP | `code` | 触发场景 | `detail`（可直接做断言） |
| --- | --- | --- | --- |
| 400 | `INVALID_CODE` | 非 6 位数字 | 请输入 6 位股票代码 |
| 400 | `STOCK_NOT_FOUND` | `stock` 表无此代码 | 股票池中没有该代码，请先刷新行情 |
| 400 | `INVALID_COST` | `cost<=0`/非数字/超 2 位小数/超上限 | 成本价需大于 0，最多 2 位小数 |
| 400 | `INVALID_SHARES` | 非正整数/超上限 | 股数需为正整数 |
| 400 | `INVALID_NOTE` | 超 50 字 | 备注最多 50 字 |
| 400 | `INVALID_DATE` | 非 `YYYY-MM-DD` 或未来日期 | 买入日期不合法，且不能晚于今天 |
| 400 | `INVALID_TARGET` | 止盈/止损 ≤0 或 `tp <= sl` | 止盈价需大于止损价 |
| 400 | `LOT_EMPTY` | 一笔 lot 的 price/shares 都为空 | 每笔至少填写成本价或股数 |
| 400 | `EMPTY_PATCH` / `UNKNOWN_FIELD` | 空 body / 含未知字段 | 没有需要保存的字段 / 不支持的字段：xxx |
| 404 | `PORTFOLIO_NOT_FOUND` | 标的 id 不存在 | 条目不存在，可能已被移除 |
| 404 | `LOT_NOT_FOUND` | lot id 不存在或不属于该标的 | 该笔买入记录不存在 |
| 409 | `PORTFOLIO_EXISTS` | 新增重复 code | 该股票已在列表中，请点该行「编辑」修改 |
| 409 | `PORTFOLIO_MULTI_LOT` | 多笔标的走行内改成本/股数 | 该股票有多笔买入，请展开明细逐笔修改 |

- 保留 FastAPI 默认 `422` 之外的一切非法输入为 `400`：路径参数 `id` 非整数时可交给框架 422，但**不得 500**（PRD H-14 明确禁止 500）。
- `detail` 一律中文（前端直接 toast）；`code` 供前端分支与自动化断言。

---

## 6. 空值覆盖治理（本轮硬要求）

### 6.1 根因

```python
# 现状 server/market.py:686-689 —— 未提交字段被写成 NULL
"INSERT INTO portfolio(code,name,cost,shares,note,created_at,updated_at) VALUES(?,?,?,?,?,?,?) "
"ON CONFLICT(code) DO UPDATE SET cost=excluded.cost, shares=excluded.shares, "
"note=excluded.note, updated_at=excluded.updated_at"
```

前端两条入口都会踩：顶部表单只填代码（`web/app.js:2793-2807`）与每日信号「＋」传空值（`web/app.js:2820`）。

### 6.2 规则（对 portfolio 与 portfolio_lots 一体适用）

1. **动态 SET**：只把 `body` 中出现的字段拼进 `SET`；没有字段就不执行 UPDATE。
2. **显式清空**：`null` / `""` → 写 `NULL`；这是唯一能清空的路径。
3. **新增不覆盖**：`POST` 冲突即 409，永不 `DO UPDATE`。
4. **单事务**：标的行 + lot + 镜像列三者在同一 `db._write_lock` 事务内完成，任一校验失败整体回滚（不留半截数据）。
5. **禁止**在业务层出现任何“先读整行 → 用省略值覆盖 → 写回”的整行回写。

```python
# 统一写法（portfolio 标的层）
sets, vals = [], []
for col in ("name", "note", "take_profit_price", "stop_loss_price"):
    if col in body:
        sets.append("%s=?" % col); vals.append(body[col])
if not sets:
    raise ApiError(400, "EMPTY_PATCH", "没有需要保存的字段")
vals += [now, pid]
conn.execute("UPDATE portfolio SET %s, updated_at=? WHERE id=?" % ", ".join(sets), vals)
```

```python
# 统一写法（lot 层），stock 校验同样只针对出现的字段
for col in ("buy_date", "price", "shares"):
    if col in body:
        sets.append("%s=?" % col); vals.append(_norm(body[col]))
```

### 6.3 空白字符串归一

`cost: ""`、`shares: ""`、`note: "  "` 一律在接口层先归一为 `None`，再进领域层。禁止把 `""` 直接 `float()`（现状 `float("")` 会抛异常变 500）。

---

## 7. 计算口径（定稿：PRD 已定项沿用，扩展项按本契约）

### 7.1 价格源

```
price = snapshot.price  若存在且 > 0        → price_source="snapshot", price_time=snapshot.updated
      = 最近一根 daily.close 若存在          → price_source="daily",    price_time=daily.date
      = null                                 → 两者皆无
```

- 停牌/快照价 `0` 视为无有效快照，回落日线并标“收盘价”（PRD §4.3）。
- `snapshot.updated` 格式 `YYYY-MM-DD HH:MM:SS`（`server/sources.py:134` 实测）。**不得**把 12-18 的快照价配上 12-17 的日线日期（PRD H-16）。
- 页脚分列两个时间：`price_times.snapshot` 与 `price_times.daily`，不合并成单一“最新”。

### 7.2 汇总与加权成本（多笔核心）

设某标的 lots 为 `L`：

```
valid(l)       = (l.price > 0) or (l.shares > 0)
paired         = [l for l in L if l.price > 0 and l.shares > 0]
shares_total   = Σ l.shares           for l in L if l.shares > 0      # 全无 → null
shares_paired  = Σ l.shares           for l in paired                 # 无配对 → null
cost_basis     = Σ l.price × l.shares for l in paired                 # 无配对 → null
avg_cost       = cost_basis / shares_paired                           若 paired 非空
               = 唯一一笔的 price                                    若 paired 为空且仅 1 笔有 price、且全表无股数
               = null                                                其余
```

- `avg_cost` 保留 **4 位**存镜像列、对外 `round(…,2)` 展示；`cost_basis`/`position_value`/`pnl_amount` 保留 2 位。
- **为什么加权分母用“配对股数”而不是“总股数”**：若某笔只填股数没填成本，把它塞进加权分母会把成本摊薄成假值。未配对股数不计成本、只在 `pnl_partial=true` 时提示（§7.4）。
- `paired` 为空且只有一笔“只填成本”的 lot 时，`avg_cost = 该 price`，保证 PRD H-09（只填成本 → 盈亏比例可算）成立。多笔全无股数时无法加权 → `null`（不猜）。

### 7.3 市值与浮盈

```
position_value = round(price × shares_total, 2)                 # 价格或股数缺 → null
pnl_amount     = round(price × shares_paired − cost_basis, 2)   # 价格或配对缺 → null
pnl_pct        = round((price / avg_cost − 1) × 100, 2)         # 价格或 avg_cost 缺 → null
```

- 这与 PRD §4.3 的 `(price−cost)×shares`、`price/cost−1` 在“全配对”时数学等价（差异仅四舍五入，容差 ±0.01）。
- **盈亏比例基准 = 加权成本 `avg_cost`**，不按总成本、不按首笔成本。
- 缺失一律 `null` → 前端渲染 `--`；禁止输出 `0`、`NaN`、`Infinity`（`_clean` 已把 NaN/Inf 转 null，仍需领域层兜底）。

### 7.4 部分覆盖标记

`pnl_partial = (shares_paired is not None and shares_total is not None and shares_paired < shares_total)`

- 为 `true` 时前端在浮盈额后加「部分」角标，hover 提示“有 N 股未录成本，未计入浮盈”。
- 该字段不参与任何“是否持仓”判定。

### 7.5 仓位占比（分母选择）

**结论：分母用组合总市值（`weight_basis = "market_value"`），不用总成本。**

```
total_mv   = Σ position_value   over items where position_value > 0   # 自选、无价行不参与
weight_pct = round(position_value / total_mv × 100, 2)                # total_mv<=0 或本行无市值 → null
```

| 备选 | 公式 | 取舍 |
| --- | --- | --- |
| **总市值（采用）** | `mv_i / Σmv` | 语义是“当前资金分布”；占比和恒为 100%，前端可自检；浮盈亏损自然体现在权重里 |
| 总成本 | `cost_basis_i / Σcost_basis` | 分母稳定、不随行情跳动，但某只翻倍后仍显示高“成本占比”，与用户“仓位”直觉相反 |

- 契约保留 `weight_basis` 字段（固定 `"market_value"`），未来若切成本法只改取值、不改结构，前端无需改。
- `portfolio_total` 为**实时派生、不落库**，只作为占比分母与页脚汇总；**不新增组合看板/合计行以外的功能**（与 PRD §2.5 的边界保持一致，冲突已在 C3 标注）。

### 7.6 持有天数

```
first_buy_date = min(l.buy_date) over lots where buy_date 有效
hold_days      = (今天 − first_buy_date).days        # 自然日；first_buy_date 为 null → null
hold_days_partial = 存在 buy_date is null 的 lot
```

- 采用**自然日**（与主流券商“持有天数”一致）；不引入交易日历，避免依赖 `trading_calendar` 造成口径漂移。
- 迁移来的老数据 `buy_date=null` → `hold_days=null`（页面显示 `--`），**不得**用 `created_at` 兜底。

### 7.7 止盈止损到价

```
hit_stop_loss   = price is not null and stop_loss_price is not null and price <= stop_loss_price
hit_take_profit = price is not null and take_profit_price is not null and price >= take_profit_price
target_state    = "stop_loss" if hit_stop_loss else ("take_profit" if hit_take_profit else null)
```

- 仅对 `kind=hold` 生效；`watch` 行恒 `false`/`null`（止盈止损值仍原样返回）。
- **止盈止损不进 `triggers`**：`triggers` 仍只有原 4 条规则（`server/market.py:585-590`），`alerts` 计数与 PRD H-21 不受影响；到价只在表格用独立 badge 标出（红=止损、黄=止盈）。

---

## 8. 改动落点与模块边界

| 层 | 文件 | 改动 | 风险 |
| --- | --- | --- | --- |
| 数据层 | `server/db.py` | `SCHEMA` 追加 `portfolio_lots` 与索引；`init_db()` 追加 §4.4 迁移块与备份函数；新增 `portfolio_lots` 相关常量 | 低（幂等 + 事务） |
| 领域层（新增） | `server/portfolio.py`（约 300 行） | 聚合计算（§7）、校验（§5.6）、7 个写/读用例、镜像列重算、事务封装 | 中：新文件，需明确不 import `main` |
| 领域层 | `server/market.py` | ① 删除 `portfolio_list/save_position/delete_position`（3 个函数，仅 `main.py` 调用）；② `_position_metrics` 补 `price_source/price_time`，并把“无日线返回 None”保留为内部行为（由 `portfolio.py` 合并手工字段，修 F5） | 中：函数搬迁，注意 `logger` 与异常语义 |
| 接口层 | `server/main.py` | 7 条路由（`{id}` 前注册 `/lots` 路径）；校验与错误码；写接口统一返回 `{ok,item,totals}` | 中：错误码新语义需前端同步 |
| 结构 | `web/index.html` | 表头 14→16 列、行内编辑模板、明细子表模板、固定声明；静态资源加 `?v=20261218`（`index.html:7`、`607`） | 低 |
| 交互 | `web/app.js` | `loadHoldings` 拆为 `renderHoldings` + `renderHoldingRow`；行内编辑态；明细展开/增删改；到价 badge；备注转义（`innerHTML` 直拼有 XSS，PRD §4.4）；「＋」改为一键加自选并处理 409 | 中高：现集中在 `2753-2835`，需拆分 |
| 样式 | `web/style.css` | 编辑态输入（min-width 110px）、类型标签、到价 badge、展开明细、2 秒高亮 | 低 |
| 自测/联调 | `dev/mock_server.py`、`selftest/` | mock 的 `/api/portfolio` 需补 `lots/totals/portfolio_total`，并补 PATCH/lots 路由；新增 API 级用例 | 低（但不改会挂前端 CDP 测试） |

**依赖方向**：`main.py → portfolio.py → market.py → db.py`。`portfolio.py` 不反向被 `market.py` 引用，避免循环依赖；`push*`/`scan`/`midday` 不在依赖链上（F10），本轮零改动。

---

## 9. 验收要点

> 固定 fixture（沿用 PRD §5）：`600519 贵州茅台` 快照价 **1512.00**（12-18 14:52）、日线收盘 **1500.00**（12-17）；`000063 中兴通讯` 现价 **27.51**。金额容差 ±0.01，百分比容差 ±0.01pp。每条均需“页面显示值 + SQL 查询值”双向核对。

### 9.1 核心用例（v2 新增）

| 编号 | 场景 | 操作 | 通过标准（可直接断言） |
| --- | --- | --- | --- |
| V-01 | 单笔新增 | 新增 600519，成本 1500、股数 100、日期 2026-11-02、备注底仓 | `lots` 1 条；`avg_cost=1500`、`shares=100`、`position_value=151200.00`、`pnl_amount=1200.00`、`pnl_pct=0.80`、`hold_days=46`、`kind=hold` |
| V-02 | 多笔加权 | 再加一笔 1520×40 | `lot_count=2`；`shares=140`、`cost_basis=210800.00`、`avg_cost=1505.71`、`position_value=211680.00`、`pnl_amount=880.00`、`pnl_pct=0.42` |
| V-03 | 展开改单笔 | 把第一笔 1500×100 改为 1500×60 | `shares=100`、`cost_basis=150800.00`、`avg_cost=1508.00`、`position_value=151200.00`、`pnl_amount=400.00`、`pnl_pct=0.27`；另一笔 1520×40 逐字段未被改动 |
| V-04 | 删一笔 | 删除 1520×40 | `lot_count=1`、`avg_cost=1500.00`、`shares=60`、`position_value=90720.00`、`pnl_amount=720.00`；行仍在、`kind=hold` |
| V-05 | 删最后一笔 | 在 V-04 基础上继续删除剩余那一笔 | `lot_count=0`、`kind=watch`；`note`/止盈止损保留；汇总 持仓−1、自选+1；`lots=[]` |
| V-06 | 行内改备注不丢字段 | 对任一单笔已录入行 PATCH 仅 `{"note":"打板"}` | `cost/shares/buy_date/tp/sl` 全部不变（逐字段核对）；**这是空值覆盖回归的核心断言** |
| V-07 | 行内清空成本价 | 对单笔行 PATCH `{"cost":null}` | `kind=hold` 不变；`shares=100`、市值 151200.00；`pnl_amount=null`、`pnl_pct=null`（页面 `--`）；`avg_cost=null` |
| V-08 | 同时清空成本与股数 | PATCH `{"cost":null,"shares":null}`（单笔） | 该笔 lot 被删除、`lot_count=0`、`kind=watch`；硬刷新后仍为自选 |
| V-09 | 多笔下行内改成本被拒 | 对含 2 笔的行 PATCH `{"cost":1500}` | `409 PORTFOLIO_MULTI_LOT`；数据零变化 |
| V-10 | 新增重复不覆盖 | 对已有 600519 再 POST | `409 PORTFOLIO_EXISTS`；原值逐字段不变；无第二行 |
| V-11 | 快捷加入不覆盖 | 每日信号对已在列表的 600519 点「＋」 | 不弹 `prompt()`、不覆盖；toast 提示已存在；原值不变 |
| V-12 | 止盈到价 | 设止盈 1512.00、止损 1400.00，价格 1512.00 | `hit_take_profit=true`、`target_state="take_profit"`；`triggers` 与 `alerts` 不变 |
| V-13 | 止损到价 | 设止损 1512.00（价 1512.00） | `hit_stop_loss=true`、`target_state="stop_loss"`；行内红色 badge |
| V-14 | 止盈止损非法 | 设 止盈 1400、止损 1500 | `400 INVALID_TARGET`；不落库 |
| V-15 | 仓位占比 | 600519 市值 211680、另一只市值 288320 | 合计总市值 500000；两只 `weight_pct=42.34`、`57.66`；合计 100.00（±0.02） |
| V-16 | 占比排除无价行 | 新增一只无快照无日线的持仓 | 该行 `position_value=null`、`weight_pct=null`；其它行占比分母不含该行 |
| V-17 | 买入日期校验 | 提交 `2026-13-01`、`2027-01-01` | `400 INVALID_DATE`；不落库 |
| V-18 | 持有天数与缺日期 | 两笔（一笔有日期一笔无） | `hold_days` 取有日期最早一笔；`hold_days_partial=true`；全部无日期 → `hold_days=null` |
| V-19 | 行情缺失不吞手工数据 | 持仓代码无 snapshot 无 daily，已录成本/股数 | `cost/shares/note/lots` 照常返回；`price/position_value/pnl_*` 全 `null`；页面 `--` 且提示“无本地行情”（修 F5，PRD H-17） |
| V-20 | 校验不 500 | `cost:"abc"`、`shares:100.5`、`note` 51 字、`code:"60051"` | 分别 400 `INVALID_COST`/`INVALID_SHARES`/`INVALID_NOTE`/`INVALID_CODE`；无 500；`100.5` 未被截断 |

### 9.2 沿用 PRD 用例（必须回归通过）

`H-01`～`H-23` 全部保留，其中：`H-22`（无新增表）按 §2-C5 改为「`portfolio` 仍 `code` 唯一、无 `type` 字段、除 `portfolio_lots` 外表清单不变」；`H-07/H-08/H-09/H-10` 的判定口径与 §7 完全一致；`H-21`（触发提醒不受影响）逐条保留。

### 9.3 数据层断言（SQL）

```sql
-- 无幽灵 lot：每行 kind=watch 的标的 lot 数为 0
SELECT p.id FROM portfolio p LEFT JOIN portfolio_lots l ON l.portfolio_id=p.id
GROUP BY p.id HAVING COUNT(l.id)=0 AND p.cost IS NOT NULL;   -- 应为 0 行
-- 镜像列对账（差异应为 0 行）
SELECT p.id, p.cost, p.shares FROM portfolio p WHERE EXISTS(SELECT 1 FROM portfolio_lots l WHERE l.portfolio_id=p.id)
  AND (p.cost IS NULL OR p.shares IS NULL);                  -- 若有 lot 全无股数，shares 为 NULL 属正常，需人工确认
-- 重复代码
SELECT code, COUNT(*) c FROM portfolio GROUP BY code HAVING c>1;  -- 应为 0 行
```

---

## 10. 回归影响面

| 面 | 影响 | 依据 | 必须验证 |
| --- | --- | --- | --- |
| **自选** | `holds/watches` 由 `cost` 改为 `kind` 派生，计数会变（只填股数的条目从“自选”变“持仓”） | `server/market.py:668-669` | PRD D1 已确认；页面汇总 + SQL 双核对 |
| **每日信号「＋」** | 由两次 `prompt()` + 覆盖写 → 一键加自选，遇重复只提示 | `web/app.js:1605`、`2810-2825` | 按钮仍渲染、信号页不报错、已存在股票不被改 |
| **站内推送** | 零影响：`push.py`/`push_api.py`/`midday.py` 不引用 portfolio | F10 grep | 推送列表/详情/已读/重发冒烟各 1 条（应无变化） |
| **扫描/选股** | 零影响：`scan.py`/`screener.py` 不读持仓 | F10 | 跑一轮扫描，结果条数与 r11-final 一致 |
| **触发提醒** | 规则、条数、底色都不变；`triggers` 结构不变；止盈止损另设字段 | `server/market.py:585-590`、`628-642` | PRD H-21 |
| **`/api/status`** | 无变化（不含 portfolio 计数） | `server/main.py:68-80` | 计数项与 r11-final 一致 |
| **GET 响应结构** | 只增字段、不删字段（`cost/shares/note/id/triggers` 全保留） | §5.2 | 旧 mock/旧调用不炸；`dev/mock_server.py:335` 需补新字段 |
| **删除语义** | 删标的级联删 lot；确认框带代码+名称+“不可恢复” | PRD §3.5 | 删除后 `portfolio_lots` 无孤儿行 |
| **静态资源缓存** | `app.js`/`style.css` 无版本号，旧缓存看不到新功能 | `web/index.html:7`、`607` | 加 `?v=` 后强刷验证 |
| **备注 XSS** | 现在 `innerHTML` 直拼 `note` | `web/app.js:2786` | 备注输入 `<img src=x onerror=alert(1)>` 必须原样显示 |

---

## 11. 风险与回滚

| # | 风险 | 触发条件 | 缓解 | 回滚 |
| --- | --- | --- | --- | --- |
| R1 | 镜像列与 lots 漂移 | 有人绕过领域层直写 SQL | 所有写路径统一走 `portfolio.py`，同一事务重算；§9.3 对账 SQL 纳入自测 | 以 lots 为准，重跑重算脚本即可修复 |
| R2 | 迁移幂等性 | 重启多次、或用户删光某标的 lot | `meta['portfolio_lots_v2']` 闸门 + `NOT EXISTS` 双保险 | 恢复 `data/ashare.db.bak-v2-*` |
| R3 | 加权口径误差 | 多笔四舍五入累计 | 内部 4 位、对外 2 位；容差 ±0.01 | 口径文档 §7.2 唯一解释源 |
| R4 | 部分股数无成本 | 用户只补股数不补成本 | `pnl_partial=true` + 前端“部分”角标，不静默算错 | — |
| R5 | 前端回归 | 一次改 4 个文件、事件处理器集中 | 拆 `renderHoldingRow`；保留旧字段名 | 还原 `web/*` 到 r11-final（API 兼容） |
| R6 | 多笔下行内编辑冲突 | 用户习惯行内改成本 | 409 明确文案 + 明细入口显性化 | — |
| R7 | 老库无 `portfolio` 表 | 全新安装 | `CREATE TABLE IF NOT EXISTS` 由 `SCHEMA` 兜底，回填查询空集 | — |

**回滚总策略**：代码回滚到 r11-final 可**直接运行**（只读镜像列，多笔明细不可见但无报错）；数据回滚 `DROP TABLE portfolio_lots`；完全回滚用备份文件。三层互不阻塞。

---

## 12. 决策记录（D1–D7 全部已决，无待定项）

| # | 事项 | 用户决定（2026-12-18） | 契约落点 |
| --- | --- | --- | --- |
| D1 | PRD v1.0 的 6 处范围冲突 | **全部按本文档执行**，PRD v1.2 同步追认（§2） | §2 C1–C6「已决」 |
| D2 | 仓位占比分母 | **组合总市值**；自选与无价行不入分子也不入分母 | §7.5，`weight_basis="market_value"` 固定 |
| D3 | 止盈止损层级 | **标的级**，一只一组，不按笔 | §3.1、§3.3（`portfolio` 两列）、§7.7 |
| D4 | 持有天数口径 | **自然日，按首笔买入日算**；首笔无日期则 `null` | §7.6（`first_buy_date / hold_days`） |
| D5 | 多笔下行内改成本/股数 | **只读**，走明细逐笔改；`409 PORTFOLIO_MULTI_LOT` | §5.4、§5.6 |
| D6 | 单笔清空价格+股数 | **删除该笔**；删到 0 笔回自选 | §5.4、§5.5（E7） |
| D7 | 迁移前自动备份 | **要**，保留 `meta` 开关（`portfolio_lots_v2`） | §4.1、§4.4、附录 A |

**另已确认的默认值**（无需再确认，开发直接照做）：PATCH 部分更新（缺省≠清空）、POST 仅新增（重复 409）、单笔行内编辑三字段、价格源 `snapshot>daily`、`kind` 派生不落库、错误码 400/404/409 + 中文 `detail`、镜像列只写不读且对账 SQL 纳入自测（§9.3）。

---

## 13. 交付与校验

| 项 | 值 |
| --- | --- |
| 本版（定稿） | `/workspace/CSY_X-aupj6wlo/契约增量-持仓v2-数据模型与API-v2.1.md` |
| 共享区路径（跨角色交付） | `/trae/shared/agv2_6b0072e7435da87e9d7639b5d0eb70db3a5d4cb4/contracts/契约增量-持仓v2-数据模型与API-v2.1.md` |
| 上一版（归档，勿再引用） | `契约增量-持仓v2-数据模型与API-v2.0.md`（评审稿） |
| sha256 | 见文末「交付回执」（不写入正文，避免自引用哈希循环） |
| 基线复核 | 本文档所有“现状”结论均基于 `ashare-screener-push-r11-final-20261218.tar.gz` 实读代码，未修改任何业务代码 |

---

## 14. 前后端联调口径（v2.1 新增，联调唯一依据）

> 本节把 §5 的接口契约收敛为“可直接照着写代码”的清单。**联调期间任何与本节不符的实现都算缺陷**，不得用“口头约定”替代。

### 14.1 上线与迁移顺序（强顺序，不可调换）

| 步骤 | 执行方 | 动作 | 通过闸门（不通过不得进下一步） |
| --- | --- | --- | --- |
| 1 | 后端 | 选收盘后停服；备份 `data/ashare.db` → `data/ashare.db.bak-v2-<YYYYmmddHHMMSS>` | 备份文件存在且大小一致 |
| 2 | 后端 | 部署含 §4.4 迁移块的后端，启动一次（迁移在 `init_db()` 内自动完成：建表 → 判列加列 → 回填 → 写 `meta`） | 启动日志无异常；`meta['portfolio_lots_v2']='1'` |
| 3 | 后端 | 跑 §9.3 三条对账 SQL + 计数对照（`portfolio_lots` 行数 == `portfolio` 中 `cost` 或 `shares` 非空的行数） | 全部符合预期 |
| 4 | 后端 | `GET /api/portfolio` 冒烟：旧字段（`id/code/name/cost/shares/note/triggers`）仍在，新字段有值 | 旧前端不报错 |
| 5 | 后端 | 更新 `dev/mock_server.py` 的 `/api/portfolio` fixture（补 `lots/totals/portfolio_total/price_times`）并补 PATCH/lots 路由 | 前端 CDP 自测可跑 |
| 6 | 前端 | 上线新 `index.html`/`app.js`/`style.css`，静态资源带 `?v=20261218` | 强刷后表格为 16 列 |
| 7 | 前后端 | 按 §14.6 逐条联调 | 10 条全过 |
| 8 | 后端 | 观察 24h 写接口日志（`UNKNOWN_FIELD`/`EMPTY_PATCH`/5xx 应为 0） | 无异常后再删 `.bak` 备份 |

**顺序红线**：迁移必须在后端首次启动时完成；**前端不得先上线**（旧后端无 PATCH，会 404）；前端上线前必须确认步骤 4 通过（保证 GET 向后兼容）。

**回滚顺序（与上线严格倒序）**：前端回滚 → 后端回滚到 r11-final（旧代码读镜像列 `portfolio.cost/shares`，显示加权单值、不报错）→ 需要时 `DROP TABLE portfolio_lots` → 最后才用 `.bak-v2-*` 覆盖。

### 14.2 字段口径（前端发送 / 后端返回）

**前端写请求字段白名单**（仅这 6 个，其它字段一律不发）：

| 字段 | 类型 | 发送规则 | 语义 |
| --- | --- | --- | --- |
| `note` | string\|null | 改备注才发；清空发 `null` | ≤50 字，纯文本 |
| `cost` | number\|null | **仅单笔行或自选行**发；多笔行禁发（会 409） | 每股价成本，`>0`、≤2 位小数 |
| `shares` | number\|null | 同上 | 正整数（**整数类型，不要发 `100.0` 以外的字符串**） |
| `buy_date` | string\|null | `YYYY-MM-DD`，不得晚于今天 | 单笔行的买入日期 |
| `take_profit_price` | number\|null | 改止盈才发 | 标的级，`>0` |
| `stop_loss_price` | number\|null | 改止损才发 | 标的级，`>0`，且须 `< take_profit_price` |

**三条铁律**（空值覆盖治理在前端的落地）：

1. **不改的字段不要出现**在 body 里（缺省 = 保持原值）；只有用户主动清空才发 `null`。
2. **禁止把 GET 返回的 item 整行回传**（`avg_cost/kind/lots` 等只读字段会触发 `400 UNKNOWN_FIELD`，`null` 值会变成显式清空）。
3. 表单空值在发送前归一：`""` → 不发该字段（清空场景才显式发 `null`）。

**后端返回字段**：严格按 §5.2 表，**只增不删**；`cost` 与 `avg_cost` 同值（`cost` 仅为兼容旧前端）；金额/百分比 2 位小数；缺失一律 `null`（前端渲染 `--`，不得渲染 `0`）。

### 14.3 请求 → 响应映射（联调逐条对）

| 场景 | 请求 | 期望 |
| --- | --- | --- |
| A 新增持仓（首笔） | `POST /api/portfolio` `{"code":"600519","cost":1500,"shares":100,"buy_date":"2026-11-02","note":"底仓","take_profit_price":1650,"stop_loss_price":1420}` | `201` `{ok:true,item:{...},totals:{...}}`；`lot_count=1`、`avg_cost=1500`、`weight_pct` 有值 |
| B 行内改备注+止盈 | `PATCH /api/portfolio/3` `{"note":"打板","take_profit_price":1700}` | `200`；`cost/shares/buy_date/stop_loss_price` **逐字段不变** |
| C 清空成本价（单笔） | `PATCH /api/portfolio/3` `{"cost":null}` | `200`；`kind="hold"` 不变、`shares` 保留、`avg_cost=null`、`pnl_pct=null`、`position_value` 照算 |
| D 同时清空成本+股数 | `PATCH /api/portfolio/3` `{"cost":null,"shares":null}` | `200`；`lot_count=0`、`kind="watch"`、`lots=[]`、`note`/止盈止损保留 |
| E 多笔行内改成本 | `PATCH /api/portfolio/3` `{"cost":1500}`（该行 2 笔） | `409` `code=PORTFOLIO_MULTI_LOT`；数据零变化；前端自动展开明细 |
| F 追加一笔 | `POST /api/portfolio/3/lots` `{"buy_date":"2026-12-01","price":1520,"shares":40}` | `201`；`lot_count=2`、`avg_cost` 按 §7.2 重算 |
| G 改某一笔 | `PATCH /api/portfolio/3/lots/12` `{"shares":60}` | `200`；`price/buy_date` 不变、汇总重算 |
| H 删某一笔 | `DELETE /api/portfolio/3/lots/12` | `200` `{ok:true,item,totals,deleted:1}` |
| I 每日信号「＋」加自选 | `POST /api/portfolio` `{"code":"600519"}` | 若已存在 → `409 PORTFOLIO_EXISTS` → 前端只 toast “已在列表中”，**不覆盖** |
| J 删除标的 | `DELETE /api/portfolio/3` | `200` `{ok:true,deleted_lots:N}`；`portfolio_lots` 无孤儿行 |

### 14.4 错误码 → 前端动作（逐条对表实现）

| HTTP / `code` | 前端动作 | 禁止 |
| --- | --- | --- |
| 400 `INVALID_CODE` / `STOCK_NOT_FOUND` | 表单红字 + 聚焦对应输入 | 用 `alert()` |
| 400 `INVALID_COST` / `INVALID_SHARES` / `INVALID_NOTE` / `INVALID_DATE` / `INVALID_TARGET` | 行内红字，**保持编辑态、保留已填内容** | 关闭编辑态、清空输入 |
| 400 `LOT_EMPTY` | 明细行提示“每笔至少填成本价或股数” | 丢弃用户输入 |
| 400 `EMPTY_PATCH` / `UNKNOWN_FIELD` | 视为前端 bug，toast “保存失败，请刷新重试” | 静默吞掉 |
| 404 `PORTFOLIO_NOT_FOUND` / `LOT_NOT_FOUND` | toast + `loadHoldings()` 重新拉取 | 继续停在编辑态 |
| 409 `PORTFOLIO_EXISTS` | toast “该股票已在列表中，请点该行「编辑」修改” + 高亮该行 2s | 覆盖原值、新增第二行 |
| 409 `PORTFOLIO_MULTI_LOT` | toast + 自动展开该行明细、成本/股数改为只读 | 把加权成本写回单笔 |
| 5xx | toast “保存失败，请重试”，保持编辑态与原值 | 显示“已保存” |

### 14.5 契约冻结项（改一项即升 v2.2）

路径与方法（§5.1 七条）、请求字段白名单（§14.2）、响应字段名与可空语义（§5.2）、错误码与 `code` 取值（§5.6）、计算公式（§7.2–§7.7）、`weight_basis` 取值、迁移闸门 `meta['portfolio_lots_v2']`、表名与列名（§4.2、§3.3）。

### 14.6 联调冒烟清单（10 条，接口级即可先跑）

1. 迁移后 `GET`：存量 `600519 成本1500/股数100` → `lot_count=1`、`avg_cost=1500`、`buy_date=null`、`hold_days=null`（对应 V-01 的迁移形态）。
2. `PATCH {"note":"x"}` 后 `cost/shares/buy_date/tp/sl` 逐字段不变（V-06）。
3. `PATCH {"cost":null}` → 仍 `hold`、`shares` 在、`pnl_*` 为 `null`（V-07）。
4. `PATCH {"cost":null,"shares":null}` → `lot_count=0`、`watch`（V-08）。
5. 两笔 → `PATCH {"cost":…}` → `409 PORTFOLIO_MULTI_LOT`（V-09）。
6. 两笔加权：`(1500,60)+(1520,40)`、价 1512 → `avg_cost=1508.00`、`pnl_amount=400.00`、`pnl_pct=0.27`（附录 B 样例 2）。
7. 重复新增 → `409`，原值不变（V-10）。
8. 止盈 1512 / 止损 1400，价 1512 → `hit_take_profit=true`、`target_state="take_profit"`，`alerts` 不变（V-12）。
9. 无快照无日线的持仓 → `cost/shares/lots` 正常、`price/pnl_*` 为 `null`（V-19）。
10. 仓位占比：两只市值 211680 + 288320 → `42.34 / 57.66`，合计 100.00（V-15）。

---

## 附录 A：迁移脚本要点（可直接落 `server/db.py`）

```python
LOTS_DDL = """
CREATE TABLE IF NOT EXISTS portfolio_lots(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  portfolio_id INTEGER NOT NULL,
  code TEXT NOT NULL, buy_date TEXT, price REAL, shares INTEGER,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_portfolio_lots_pid ON portfolio_lots(portfolio_id, id);
CREATE INDEX IF NOT EXISTS idx_portfolio_lots_code ON portfolio_lots(code);
"""

BACKFILL_SQL = """
INSERT INTO portfolio_lots(portfolio_id, code, buy_date, price, shares, created_at, updated_at)
SELECT p.id, p.code, NULL, p.cost, p.shares,
       COALESCE(NULLIF(p.created_at,''), datetime('now','localtime')),
       COALESCE(NULLIF(p.updated_at,''), NULLIF(p.created_at,''), datetime('now','localtime'))
FROM portfolio p
WHERE (p.cost IS NOT NULL OR p.shares IS NOT NULL)
  AND NOT EXISTS (SELECT 1 FROM portfolio_lots l WHERE l.portfolio_id = p.id);
"""

def _migrate_portfolio_v2(conn):
    conn.executescript(LOTS_DDL)
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(portfolio)").fetchall()]
    for col in ("take_profit_price", "stop_loss_price"):
        if cols and col not in cols:
            conn.execute("ALTER TABLE portfolio ADD COLUMN %s REAL" % col)
    if get_meta("portfolio_lots_v2") != "1":
        _backup_db_file()                      # data/ashare.db.bak-v2-<ts>，失败只 warning
        conn.execute(BACKFILL_SQL)
        conn.execute("INSERT INTO meta(key,value) VALUES('portfolio_lots_v2','1') "
                     "ON CONFLICT(key) DO UPDATE SET value='1'")
```

**关键点**：`PRAGMA table_info` 判列（SQLite 无 `ADD COLUMN IF NOT EXISTS`）；DDL 与回填同事务；`meta` 闸门保证回填只跑一次；不建 FK、不加 CHECK；不动任何既有列。

---

## 附录 B：计算样例（QA 复算用）

```
样例1 单笔：lots=[(1500, 100)]，price=1512
  shares_total=100, shares_paired=100, cost_basis=150000.00
  avg_cost=1500.00  position_value=151200.00
  pnl_amount=151200−150000=1200.00   pnl_pct=1512/1500−1=0.80%

样例2 两笔：lots=[(1500,60),(1520,40)]，price=1512
  shares_total=100, cost_basis=150800.00, avg_cost=1508.00
  position_value=151200.00
  pnl_amount=1512×100−150800=400.00  pnl_pct=1512/1508−1=0.2652%→0.27%
  （等价算法：60×(1512−1500)+40×(1512−1520)=720−320=400.00）

样例3 只填成本：lots=[(1500,None)]，price=1512
  shares_total=null  avg_cost=1500.00  position_value=null
  pnl_amount=null（shares_paired 为空）  pnl_pct=0.80%

样例4 只填股数：lots=[(None,100)]，price=1512
  shares_total=100  avg_cost=null  position_value=151200.00
  pnl_amount=null  pnl_pct=null  kind=hold

样例5 混合缺成本：lots=[(1500,60),(None,40)]，price=1512
  shares_total=100  paired_shares=60  cost_basis=90000.00  avg_cost=1500.00
  position_value=151200.00  pnl_amount=1512×60−90000=720.00
  pnl_pct=0.80%  pnl_partial=true（40 股未录成本，未计入浮盈）
```

---

## 附录 C：若维持 PRD v1.0 范围（备查，**本轮不采用**）

| 保留 | 放弃 |
| --- | --- |
| `PATCH /api/portfolio/{id}` 部分更新（§5.4 中 `note/cost/shares` 部分） | `portfolio_lots` 全表与 E5–E7 |
| 修 F5（行情缺失不吞手工字段）、F6（价格来源时间）、F8（kind 派生） | 买入日期、持有天数 |
| 表格展示股数/市值/浮盈额 + 14 列（PRD §3.4） | 仓位占比、组合合计 |
| 新增遇重复 409、「＋」不覆盖、校验不 500 | 止盈止损价与到价 badge |
| 价格源/公式/错误码/验收框架（本文 §5.6、§7.1–7.3、§9.2） | 多笔加权（退回单笔，`cost` 直接来自 `portfolio.cost`） |

该裁剪方案无迁移、无新表，1 轮内可交付；本文档的 PATCH 与空值治理部分可直接复用。**用户已于 2026-12-18 拍板走完整 v2 范围（§2 C1–C6 已决），本附录仅作范围反复时的备查，不得据此排期。**

---

## 版本记录

| 版本 | 日期 | 变更 | 作者 |
| --- | --- | --- | --- |
| v2.0 | 2026-12-18 | 评审稿：数据模型三方案对比、迁移、接口契约、口径、验收与回归、6 处 PRD 冲突待追认 | 架构师 |
| v2.1 | 2026-12-18 | **定稿**：§2 六条冲突标为已决（用户拍板，PRD v1.2 同步）；§12 D1–D7 全部收口；新增 §14「前后端联调口径」（字段白名单、请求/响应映射、错误码→前端动作、上线与迁移顺序、契约冻结项、10 条冒烟）；附录 C 标为不采用 | 架构师 |

---

## 交付回执

- 文档：`契约增量-持仓v2-数据模型与API-v2.1.md`（UTF-8，**定稿**；v2.0 归档不再引用）
- sha256：见随附 `SHA256SUMS-持仓v2.1`，与交付消息中的哈希一致（正文不写自引用哈希）
- 决策状态：§2 C1–C6 **已决**；§12 D1–D7 **已决**；本文档无待定项，可进入开发。
