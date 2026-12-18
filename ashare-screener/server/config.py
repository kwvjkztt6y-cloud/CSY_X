"""全局配置。"""
import os
from pathlib import Path
from datetime import datetime, timedelta

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"
WEB_DIR = BASE_DIR / "web"
DB_PATH = DATA_DIR / "ashare.db"

for _d in (DATA_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

HOST = os.environ.get("ASHARE_HOST", "127.0.0.1")
PORT = int(os.environ.get("ASHARE_PORT", "8010"))

# 快照按日留存（B0）：默认开启；回滚置 0
SNAPSHOT_HISTORY = os.environ.get("ASHARE_SNAPSHOT_HISTORY", "1") not in ("0", "false", "False")
SNAPSHOT_MIN_ROWS = 4500
SNAPSHOT_RETENTION_DAYS = int(os.environ.get("ASHARE_SNAPSHOT_RETENTION_DAYS", "400"))

# 写路由最小鉴权（v1.4.0）：token 为空或 <8 字符时视为 off
AUTH_MODE = (os.environ.get("ASHARE_AUTH", "off") or "off").strip().lower()
AUTH_TOKEN = os.environ.get("ASHARE_AUTH_TOKEN", "") or ""
AUTH_HEADER = (os.environ.get("ASHARE_AUTH_HEADER", "Authorization")
               or "Authorization").strip()

# v1.5 表现口径
FEE_BPS = int(os.environ.get("ASHARE_FEE_BPS", "10"))
WINRATE_MIN_SAMPLES = int(os.environ.get("ASHARE_WINRATE_MIN_SAMPLES", "5"))
UNLOCK_ALERT_PCT = float(os.environ.get("ASHARE_UNLOCK_ALERT_PCT", "10"))
UNLOCK_ALERT_DAYS = 30
OUTCOMES_MAX_ROUNDS = 3

# 单只股票拉取的日线根数（约 3 年，够算 MA120 / 突破 / 回测）
HISTORY_BARS = 760
# 选股特征计算使用的最近根数（够算 MA120）
FEATURE_BARS = 170
# A 股主池前缀（沪深主板 / 创业板 / 科创板），北交所默认不纳入
A_SHARE_PREFIX = ("60", "00", "30", "68")
# 次新股判定：缓存日线不足该根数
NEW_STOCK_BARS = 250

DISCLAIMER = "仅供研究参考，不构成投资建议"

# 财务报告期（按季度末），用于拼接最近 8 个季度
def recent_periods(today=None, count=8):
    today = today or datetime.now()
    periods = []
    y, m = today.year, today.month
    # 从当前可见的最近报告期往前推
    q_ends = [(3, 31), (6, 30), (9, 30), (12, 31)]
    candidates = []
    for yy in range(y, y - 3, -1):
        for mm, dd in reversed(q_ends):
            dt = datetime(yy, mm, dd)
            if dt <= today:
                candidates.append("%04d%02d%02d" % (yy, mm, dd))
    candidates.sort(reverse=True)
    return candidates[:count]


def recent_quarter_periods(count=8):
    """严格按季度回推 count 个季度末（含尚未披露的，由调用方容错）。"""
    now = datetime.now()
    out = []
    y, q = now.year, (now.month - 1) // 3 + 1
    for _ in range(count + 2):
        q -= 1
        if q == 0:
            q = 4
            y -= 1
        mm, dd = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}[q]
        out.append("%04d%02d%02d" % (y, mm, dd))
    return out[:count]
