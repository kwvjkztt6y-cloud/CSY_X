"""SQLite 本地缓存：表结构、连接、常用读写。"""
import logging
import sqlite3
import threading
import json
from datetime import datetime

from . import config

_local = threading.local()
_write_lock = threading.Lock()
logger = logging.getLogger("ashare.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS stock(
  code TEXT PRIMARY KEY, name TEXT, industry TEXT, market TEXT, updated TEXT,
  list_date TEXT);

CREATE TABLE IF NOT EXISTS snapshot(
  code TEXT PRIMARY KEY, name TEXT, price REAL, pct_chg REAL, change REAL,
  volume REAL, amount REAL, amplitude REAL, high REAL, low REAL, open REAL,
  prev_close REAL, volume_ratio REAL, turnover REAL, pe REAL, pb REAL,
  total_mv REAL, circ_mv REAL, limit_up REAL, limit_down REAL, updated TEXT);

-- 快照按日留存（B0）：snapshot 仍为最新日投影，本表只做历史切面
CREATE TABLE IF NOT EXISTS snapshot_daily(
  code TEXT NOT NULL,
  date TEXT NOT NULL,
  name TEXT,
  price REAL, pct_chg REAL, change REAL, volume REAL, amount REAL,
  amplitude REAL, high REAL, low REAL, open REAL, prev_close REAL,
  volume_ratio REAL, turnover REAL, pe REAL, pb REAL,
  total_mv REAL, circ_mv REAL, limit_up REAL, limit_down REAL,
  updated TEXT,
  src TEXT NOT NULL DEFAULT 'live',
  PRIMARY KEY (code, date)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_snapshot_daily_date ON snapshot_daily(date);

CREATE TABLE IF NOT EXISTS financial(
  code TEXT, period TEXT, eps REAL, revenue REAL, revenue_yoy REAL,
  net_profit REAL, profit_yoy REAL, bps REAL, roe REAL, gross_margin REAL,
  ocf_ps REAL, debt_ratio REAL, ocf REAL, announce_date TEXT, updated TEXT,
  PRIMARY KEY(code, period));

CREATE TABLE IF NOT EXISTS fundflow(
  code TEXT PRIMARY KEY, net_inflow REAL, amount REAL, turnover REAL, updated TEXT);

CREATE TABLE IF NOT EXISTS daily(
  code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL,
  volume REAL, amount REAL, PRIMARY KEY(code, date));

CREATE TABLE IF NOT EXISTS valuation(
  code TEXT, date TEXT, pe_ttm REAL, pb REAL, PRIMARY KEY(code, date));

CREATE TABLE IF NOT EXISTS signals(
  date TEXT, strategy TEXT, code TEXT, name TEXT, status TEXT, reasons TEXT,
  buy_ref REAL, take_profit REAL, stop_loss REAL, score REAL, extra TEXT,
  source TEXT, created_at TEXT, PRIMARY KEY(date, strategy, code));

-- 持仓标的行（code 唯一，一行一只）；cost/shares 为 lots 汇总的兼容镜像列
CREATE TABLE IF NOT EXISTS portfolio(
  id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE, name TEXT, cost REAL,
  shares INTEGER, note TEXT, created_at TEXT, updated_at TEXT,
  take_profit_price REAL, stop_loss_price REAL);

-- 持仓 v2：每笔买入（真源）。回滚直接 DROP TABLE portfolio_lots
CREATE TABLE IF NOT EXISTS portfolio_lots(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  portfolio_id INTEGER NOT NULL,
  code TEXT NOT NULL,
  buy_date TEXT,
  price REAL,
  shares INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_portfolio_lots_pid ON portfolio_lots(portfolio_id, id);
CREATE INDEX IF NOT EXISTS idx_portfolio_lots_code ON portfolio_lots(code);

CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, started_at TEXT,
  finished_at TEXT, status TEXT, message TEXT);

-- 站内推送：消息快照（新增表，不改动现有表；回滚直接 DROP TABLE push_message）
CREATE TABLE IF NOT EXISTS push_message(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trade_date TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft',
  schema_version INTEGER NOT NULL DEFAULT 11,
  content_hash TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  payload_text TEXT,
  data_date TEXT,
  scan_at TEXT,
  notice_code TEXT,
  degraded TEXT,
  late INTEGER NOT NULL DEFAULT 0,
  version INTEGER NOT NULL DEFAULT 1,
  source TEXT,
  error TEXT,
  generated_at TEXT NOT NULL,
  published_at TEXT,
  republished_at TEXT,
  read_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(trade_date, kind)
);

-- 站内推送：标的表现留痕（新增表，回滚直接 DROP TABLE signal_outcome）
CREATE TABLE IF NOT EXISTS signal_outcome(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id INTEGER NOT NULL,
  trade_date TEXT NOT NULL,
  kind TEXT NOT NULL,
  code TEXT NOT NULL,
  name TEXT,
  bucket TEXT NOT NULL,
  industry TEXT,
  rank INTEGER,
  base_close REAL,
  stop_price REAL,
  target_price REAL,
  next_trade_date TEXT,
  next_close REAL,
  next_pct REAL,
  hit_stop INTEGER,
  hit_target INTEGER,
  computed_at TEXT,
  entry_date TEXT,
  entry_open REAL,
  entry_filled INTEGER,
  unfillable_reason TEXT,
  max_hold_days INTEGER,
  hold_source TEXT,
  exit_date TEXT,
  exit_close REAL,
  holding_days INTEGER,
  gross_pct REAL,
  net_pct REAL,
  fee_bps INTEGER,
  win INTEGER,
  outcome_status TEXT,
  updated_at TEXT,
  UNIQUE(message_id, code, bucket)
);

CREATE TABLE IF NOT EXISTS stock_unlock(
  code TEXT NOT NULL, date TEXT NOT NULL, shares_yi REAL, value_yi REAL,
  ratio_pct REAL, type TEXT, source TEXT, updated_at TEXT,
  PRIMARY KEY(code, date, type)
);

CREATE INDEX IF NOT EXISTS idx_stock_unlock_date ON stock_unlock(date);

CREATE INDEX IF NOT EXISTS idx_daily_code_date ON daily(code, date);
CREATE INDEX IF NOT EXISTS idx_daily_date ON daily(date);
CREATE INDEX IF NOT EXISTS idx_signals_date ON signals(date);
CREATE INDEX IF NOT EXISTS idx_push_message_date ON push_message(trade_date);
CREATE INDEX IF NOT EXISTS idx_push_message_status ON push_message(status, trade_date);
CREATE INDEX IF NOT EXISTS idx_signal_outcome_date ON signal_outcome(trade_date);

CREATE TABLE IF NOT EXISTS push_delivery(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id INTEGER NOT NULL,
  channel TEXT NOT NULL,
  target TEXT NOT NULL,
  dedupe_key TEXT NOT NULL,
  template_version TEXT,
  status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  status_code INTEGER,
  last_error TEXT,
  request_id TEXT,
  next_retry_at TEXT,
  sent_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_delivery_dedupe ON push_delivery(dedupe_key);
CREATE INDEX IF NOT EXISTS idx_delivery_retry ON push_delivery(status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_delivery_message ON push_delivery(message_id);

-- M5 回填监控：每日 15:40 完成情况（可按 trade_date 重建，回滚直接 DROP TABLE）
CREATE TABLE IF NOT EXISTS backfill_daily(
  trade_date TEXT PRIMARY KEY,
  expected INTEGER NOT NULL DEFAULT 0,
  completed INTEGER NOT NULL DEFAULT 0,
  unclosed INTEGER NOT NULL DEFAULT 0,
  unfillable INTEGER NOT NULL DEFAULT 0,
  failed INTEGER NOT NULL DEFAULT 0,
  completion_rate REAL,
  data_date TEXT,
  required_date TEXT,
  daily_updated INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL,
  reason TEXT,
  checked_at TEXT NOT NULL,
  alert_sent INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_backfill_status ON backfill_daily(status, trade_date);

-- v1.6.0 盘中档：11:32 快照切面（不进基线，回滚直接 DROP）
CREATE TABLE IF NOT EXISTS snapshot_midday(
  code TEXT NOT NULL,
  date TEXT NOT NULL,
  name TEXT,
  price REAL, pct_chg REAL, change REAL, volume REAL, amount REAL,
  amplitude REAL, high REAL, low REAL, open REAL, prev_close REAL,
  volume_ratio REAL, turnover REAL, pe REAL, pb REAL,
  total_mv REAL, circ_mv REAL, limit_up REAL, limit_down REAL,
  updated TEXT,
  source TEXT NOT NULL DEFAULT 'eastmoney',
  PRIMARY KEY (code, date)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_snapshot_midday_date ON snapshot_midday(date);

-- v1.6.0 盘中档：涨停/炸板/跌停池（同日同池同股唯一）
CREATE TABLE IF NOT EXISTS midday_pool(
  date TEXT NOT NULL,
  pool TEXT NOT NULL,
  code TEXT NOT NULL,
  name TEXT,
  pct_chg REAL, price REAL, amount REAL, turnover REAL,
  industry TEXT, boards INTEGER,
  seal_amount REAL, first_seal TEXT, last_seal TEXT,
  break_times INTEGER, stat TEXT, amplitude REAL,
  source TEXT NOT NULL DEFAULT 'eastmoney',
  updated TEXT,
  PRIMARY KEY (date, pool, code)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_midday_pool_date ON midday_pool(date);

-- v1.6.0 盘中档：盘中临时信号（不得进入 /api/signals）
CREATE TABLE IF NOT EXISTS signal_intraday(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trade_date TEXT NOT NULL,
  code TEXT NOT NULL,
  name TEXT,
  industry TEXT,
  strategy TEXT NOT NULL,
  strategy_name TEXT,
  price REAL,
  pct_chg REAL,
  key_level REAL,
  key_level_type TEXT,
  score REAL,
  matched_at TEXT,
  volume_basis TEXT,
  note TEXT,
  created_at TEXT,
  UNIQUE(trade_date, code, strategy)
);

CREATE INDEX IF NOT EXISTS idx_signal_intraday_date ON signal_intraday(trade_date);

-- v1.6.0 盘中档：盘后复核（continued / invalidated / new）
CREATE TABLE IF NOT EXISTS intraday_recon(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  intraday_date TEXT NOT NULL,
  trade_date TEXT NOT NULL,
  code TEXT NOT NULL,
  name TEXT,
  industry TEXT,
  strategy TEXT NOT NULL,
  intraday_price REAL,
  close_price REAL,
  status TEXT,
  reason TEXT,
  abs_diff REAL,
  computed_at TEXT,
  UNIQUE(intraday_date, code, strategy)
);

CREATE INDEX IF NOT EXISTS idx_intraday_recon_date ON intraday_recon(intraday_date);
"""


# ---------------------------------------------------------------- 持仓 v2 迁移
BACKFILL_SQL = """
INSERT INTO portfolio_lots(portfolio_id, code, buy_date, price, shares, created_at, updated_at)
SELECT p.id, p.code, NULL, p.cost, p.shares,
       COALESCE(NULLIF(p.created_at,''), datetime('now','localtime')),
       COALESCE(NULLIF(p.updated_at,''), NULLIF(p.created_at,''), datetime('now','localtime'))
FROM portfolio p
WHERE (p.cost IS NOT NULL OR p.shares IS NOT NULL)
  AND NOT EXISTS (SELECT 1 FROM portfolio_lots l WHERE l.portfolio_id = p.id);
"""


def _backup_db_file():
    """迁移前整库备份：data/ashare.db.bak-v2-<ts>；失败只告警，不阻断启动。"""
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    bak = config.DB_PATH.with_name(config.DB_PATH.name + ".bak-v2-" + ts)
    try:
        src = sqlite3.connect(str(config.DB_PATH))
        try:
            dst = sqlite3.connect(str(bak))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        logger.info("持仓 v2 迁移前已备份：%s", bak)
        return bak
    except Exception as e:
        logger.warning("持仓 v2 迁移前备份失败（不阻断启动）：%s", e)
        return None


def _migrate_portfolio_v2(conn):
    """portfolio 加两列 + 存量单行回填一笔 lot；meta 闸门保证只回填一次。"""
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(portfolio)").fetchall()]
    for col in ("take_profit_price", "stop_loss_price"):
        if cols and col not in cols:
            conn.execute("ALTER TABLE portfolio ADD COLUMN %s REAL" % col)
    gate = conn.execute("SELECT value FROM meta WHERE key='portfolio_lots_v2'").fetchone()
    if gate and gate["value"] == "1":
        return
    _backup_db_file()
    conn.execute(BACKFILL_SQL)
    conn.execute("INSERT INTO meta(key,value) VALUES('portfolio_lots_v2','1') "
                 "ON CONFLICT(key) DO UPDATE SET value='1'")


def get_conn():
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(str(config.DB_PATH), timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        _local.conn = conn
    return conn


def init_db():
    conn = get_conn()
    with _write_lock:
        conn.executescript(SCHEMA)
        # 轻量迁移：老库补 source 列
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(signals)").fetchall()]
        if "source" not in cols:
            conn.execute("ALTER TABLE signals ADD COLUMN source TEXT")
        # v1.2：push_message 补 read_at（幂等；新库建表时已含该列）
        pcols = [r["name"] for r in conn.execute("PRAGMA table_info(push_message)").fetchall()]
        if pcols and "read_at" not in pcols:
            conn.execute("ALTER TABLE push_message ADD COLUMN read_at TEXT")
        # v1.5：stock.list_date + signal_outcome v2 增量列
        scols = [r["name"] for r in conn.execute("PRAGMA table_info(stock)").fetchall()]
        if scols and "list_date" not in scols:
            conn.execute("ALTER TABLE stock ADD COLUMN list_date TEXT")
        ocols = [r["name"] for r in conn.execute("PRAGMA table_info(signal_outcome)").fetchall()]
        for col, typ in [
            ("entry_date", "TEXT"), ("entry_open", "REAL"), ("entry_filled", "INTEGER"),
            ("unfillable_reason", "TEXT"), ("max_hold_days", "INTEGER"),
            ("hold_source", "TEXT"), ("exit_date", "TEXT"), ("exit_close", "REAL"),
            ("holding_days", "INTEGER"), ("gross_pct", "REAL"), ("net_pct", "REAL"),
            ("fee_bps", "INTEGER"), ("win", "INTEGER"), ("outcome_status", "TEXT"),
            ("updated_at", "TEXT"),
        ]:
            if ocols and col not in ocols:
                conn.execute("ALTER TABLE signal_outcome ADD COLUMN %s %s" % (col, typ))
        if ocols:
            conn.execute("UPDATE signal_outcome SET outcome_status='pending' "
                         "WHERE outcome_status IS NULL OR outcome_status=''")
        try:
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_signal_outcome_unique "
                         "ON signal_outcome(message_id, code, bucket)")
        except Exception:
            pass
        conn.execute("CREATE INDEX IF NOT EXISTS idx_signal_outcome_status "
                     "ON signal_outcome(outcome_status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_push_read ON push_message(status, read_at)")
        # B0 首启 seed：历史表为空时，用当前 snapshot + snapshot_on 灌当日
        empty = conn.execute("SELECT COUNT(*) AS c FROM snapshot_daily").fetchone()["c"]
        if empty == 0:
            meta = conn.execute("SELECT value FROM meta WHERE key='snapshot_on'").fetchone()
            if meta and meta["value"]:
                conn.execute(
                    "INSERT OR IGNORE INTO snapshot_daily(code,date,name,price,pct_chg,change,"
                    "volume,amount,amplitude,high,low,open,prev_close,volume_ratio,turnover,"
                    "pe,pb,total_mv,circ_mv,limit_up,limit_down,updated,src)"
                    " SELECT code,?,name,price,pct_chg,change,volume,amount,amplitude,high,low,"
                    "open,prev_close,volume_ratio,turnover,pe,pb,total_mv,circ_mv,limit_up,"
                    "limit_down,updated,'live' FROM snapshot",
                    (meta["value"],))
        # 持仓 v2：portfolio 两列 + portfolio_lots 存量回填（meta 闸门，只跑一次）
        _migrate_portfolio_v2(conn)
        conn.commit()


def set_meta(key, value):
    conn = get_conn()
    with _write_lock:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        conn.commit()


def get_meta(key, default=None):
    row = get_conn().execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def get_meta_all():
    rows = get_conn().execute("SELECT key, value FROM meta").fetchall()
    return {r["key"]: r["value"] for r in rows}


def upsert_many(table, columns, rows, on_conflict=None):
    """通用批量 upsert。rows 为元组列表。"""
    if not rows:
        return 0
    placeholders = ",".join(["?"] * len(columns))
    sql = "INSERT INTO %s(%s) VALUES(%s)" % (table, ",".join(columns), placeholders)
    if on_conflict:
        sql = sql.replace("INSERT INTO", "INSERT OR REPLACE INTO")
    conn = get_conn()
    with _write_lock:
        conn.executemany(sql, rows)
        conn.commit()
    return len(rows)


def query(sql, params=()):
    return get_conn().execute(sql, params).fetchall()


def row_to_dict(row):
    return {k: row[k] for k in row.keys()} if row is not None else None


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def json_dumps(obj):
    return json.dumps(obj, ensure_ascii=False, default=str)
