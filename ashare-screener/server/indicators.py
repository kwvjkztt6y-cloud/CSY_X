"""技术指标计算（纯 pandas/numpy，无 TA-Lib 依赖）。

口径说明：
- 均线：简单移动平均（SMA），前 N 根不足时按已有数据计算（min_periods=1）。
- MACD：EMA12-EMA26=DIF，DEA=EMA9(DIF)，MACD 柱=2*(DIF-DEA)。
- KDJ：9 日 RSV，K/D 用 1/3 平滑（国内常用 SMA(X,3,1)），J=3K-2D。
- RSI：Wilder 平滑（alpha=1/N），与通达信 SMA 口径一致。
- 振幅：(最高-最低)/昨收*100。
- 量比：当日成交量 / 前 5 日均量（不含当日）。
"""
import numpy as np
import pandas as pd


def limit_pct(code, name=""):
    """涨停幅度阈值（百分比）。按板块与 ST 状态近似。"""
    name = name or ""
    if "ST" in name.upper():
        return 4.8
    if code.startswith("30") or code.startswith("68"):
        return 19.8
    if code.startswith(("8", "4", "92")):
        return 29.8
    return 9.8


def sma(s, n):
    return s.rolling(n, min_periods=1).mean()


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def wilder(s, n):
    return s.ewm(alpha=1.0 / n, adjust=False).mean()


def macd(close, fast=12, slow=26, signal=9):
    dif = ema(close, fast) - ema(close, slow)
    dea = ema(dif, signal)
    hist = 2 * (dif - dea)
    return dif, dea, hist


def kdj(df, n=9):
    low_n = df["low"].rolling(n, min_periods=1).min()
    high_n = df["high"].rolling(n, min_periods=1).max()
    rng = (high_n - low_n).replace(0, np.nan)
    rsv = (df["close"] - low_n) / rng * 100
    rsv = rsv.fillna(50.0)
    k = rsv.ewm(alpha=1.0 / 3, adjust=False).mean()
    d = k.ewm(alpha=1.0 / 3, adjust=False).mean()
    j = 3 * k - 2 * d
    return k, d, j


def rsi(close, n=14):
    diff = close.diff()
    up = diff.clip(lower=0)
    down = (-diff).clip(lower=0)
    up_s = wilder(up, n)
    down_s = wilder(down, n)
    rs = up_s / down_s.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.fillna(100.0)


def prepare(df, code="", name=""):
    """输入含 date/open/high/low/close/volume 的 DataFrame，返回带指标的新表。"""
    if df is None or len(df) == 0:
        return df
    df = df.sort_values("date").reset_index(drop=True).copy()
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    if "amount" not in df.columns:
        df["amount"] = df["close"] * df["volume"] * 100
    df["amount"] = pd.to_numeric(df["amount"], errors="coerce")

    df["prev_close"] = df["close"].shift(1)
    df["pct"] = (df["close"] / df["prev_close"] - 1) * 100
    df["ampl"] = (df["high"] - df["low"]) / df["prev_close"] * 100
    df["pct"] = df["pct"].fillna(0.0)
    df["ampl"] = df["ampl"].fillna(0.0)

    for n in (3, 5, 10, 20, 21, 30, 60, 120):
        df["ma%d" % n] = sma(df["close"], n)
    df["vol_ma5"] = df["volume"].shift(1).rolling(5, min_periods=2).mean()
    df["vol_ratio"] = df["volume"] / df["vol_ma5"].replace(0, np.nan)

    dif, dea, hist = macd(df["close"])
    df["dif"], df["dea"], df["macd"] = dif, dea, hist
    k, d, j = kdj(df)
    df["k"], df["d"], df["j"] = k, d, j
    for n in (6, 12, 24):
        df["rsi%d" % n] = rsi(df["close"], n)

    limit = limit_pct(code, name)
    df["is_limit"] = df["pct"] >= limit - 0.15
    df["is_down_limit"] = df["pct"] <= -(limit - 0.15)
    return df


def ma_bull(df):
    """均线多头排列：MA5>MA10>MA20>MA60（最后一根）。"""
    if len(df) == 0:
        return False
    r = df.iloc[-1]
    return bool(r["ma5"] > r["ma10"] > r["ma20"] > r["ma60"])


def macd_golden_cross(df, lookback=3):
    """最近 lookback 根内出现 DIF 上穿 DEA。"""
    if len(df) < 3:
        return False
    tail = df.tail(lookback + 1)
    dif = tail["dif"].values
    dea = tail["dea"].values
    for i in range(1, len(dif)):
        if dif[i - 1] <= dea[i - 1] and dif[i] > dea[i]:
            return True
    return False
