#!/usr/bin/env python3
"""
Vest Markets Quantitative Multi-Strategy Regime Engine
------------------------------------------------------
Live 5-market, 2-model quantitative regime engine with direct Vest Markets
real-time candle feed (zero 15m futures delay) and automatic Yahoo Finance
fallback + 30-day historical backtester:

  1. REGIME B (Mean-Reverting / Range: ADX < 24)
     -> Z-Score Mean Reversion (|Z-Score| >= 2.0 sigma snap-back)
  2. REGIME C (Volatility Compression -> Expansion)
     -> Bollinger/Keltner Squeeze Breakout (>1.35x ATR expansion bar)
  (Trend Pullback is disabled by default after Quant Audit.)

Every candidate is graded by a 0-100 Quantitative Confidence Score; only setups
scoring >= 75/100 fire an alert, with Drawdown-Shield risk sizing ($10/$6/$4 Eval, $5 Funded).

Usage:
    python vest_eurusd_scanner.py              # Live 60s continuous scanner
    python vest_eurusd_scanner.py --once       # Single scan (used by GitHub Actions)
    python vest_eurusd_scanner.py --test-vest  # Verify live Vest API prices & latency
    python vest_eurusd_scanner.py --status     # Send live Quant Market Pulse to Telegram
    python vest_eurusd_scanner.py --backtest   # Backtest over 30 days of 5m data (Yahoo)
    python vest_eurusd_scanner.py --test-alert # Send test Windows + Telegram alert
    python vest_eurusd_scanner.py --log-loss   # Log 1 losing trade locally
    python vest_eurusd_scanner.py --reset-day  # Reset today's local loss counter
"""

import argparse
import json
import os
import platform
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

try:
    import yfinance as yf
except ImportError:
    print("Missing dependency: yfinance. Install it with:\n  pip install yfinance pandas")
    sys.exit(1)

# ============================================================================
# 1. USER CONFIGURATION
# ============================================================================
ACCOUNT_MODE = "EVAL"          # "EVAL" (fast-pass $10 base) or "FUNDED" ($5 base)
CURRENT_EQUITY = 1000.0        # Update if equity drops below $980 to trigger Drawdown Shield
ACCOUNT_SIZE_USD = 1000.0
RR_TARGET = 2.0                # 1:2 Risk-to-Reward
MAX_DAILY_LOSSES = 2           # Hard stop for the day after 2 losses
MIN_QUANT_SCORE = 75           # Minimum 0-100 confidence score required to alert
ENABLE_TREND_PULLBACK = False  # Disabled after Quant Audit (PF 1.07, -12.9R DD)

# Direct Vest Markets public market-data API (real-time, no API key needed)
USE_VEST_LIVE_FEED = True
VEST_API_BASES = [
    "https://api-gateway.hz.vestmarkets.com/v2",
    "https://api-gateway.hz.vestmarkets.com/v3",
]
VEST_SERVER_HEADER = "restserver0"
TWELVEDATA_API_KEY = os.environ.get("TWELVEDATA_API_KEY", "").strip()
TWELVEDATA_API_BASE = "https://api.twelvedata.com/time_series"

# Periodic Telegram Market Pulse interval (minutes; 60 = hourly, 0 = off)
STATUS_INTERVAL_MIN = 60

# Dynamic Drawdown-Shield Risk Ladder (protects the $940 static floor)
RISK_EVAL_NORMAL = 10.0        # Equity >= $980 (5 net wins pass $100)
RISK_EVAL_SHIELD = 6.0         # Equity $960 - $979
RISK_EVAL_SURVIVAL = 4.0       # Equity < $960
RISK_FUNDED = 5.0              # Funded phase

ASSETS = [
    {
        "name": "GOLD-PERP",
        "ticker": "GC=F",
        "dxy_inverse": True,   # Gold typically moves inverse to US Dollar (DXY)
        "start_ist": (8, 0),
        "end_ist": (22, 30),
        "max_lev": 3.0,        # Vest Gold TLL cap = 3x
        "decimals": 2,
        "min_sl_pct": 0.0012,
        "max_sl_pct": 0.0080,
    },
    {
        "name": "EUR-USD-PERP",
        "ticker": "EURUSD=X",
        "dxy_inverse": True,   # EUR/USD moves strongly inverse to DXY
        "start_ist": (12, 30),
        "end_ist": (22, 30),   # Extended so EUR/USD shows in 9 PM & 10 PM hourly pulse
        "max_lev": 5.0,        # Vest FX TLL cap = 5x
        "decimals": 5,
        "min_sl_pct": 0.0005,
        "max_sl_pct": 0.0040,
    },
    {
        "name": "GBP-USD-PERP",
        "ticker": "GBPUSD=X",
        "dxy_inverse": True,   # GBP/USD moves inverse to DXY
        "start_ist": (12, 30),
        "end_ist": (22, 30),   # Extended so GBP/USD shows in 9 PM & 10 PM hourly pulse
        "max_lev": 5.0,
        "decimals": 5,
        "min_sl_pct": 0.0006,
        "max_sl_pct": 0.0045,
    },
    {
        "name": "NAS100-PERP",
        "ticker": "NQ=F",
        "dxy_inverse": False,  # Equity index; DXY filter treated as neutral
        "start_ist": (18, 30),
        "end_ist": (22, 30),
        "max_lev": 5.0,
        "decimals": 2,
        "min_sl_pct": 0.0010,
        "max_sl_pct": 0.0070,
    },
    {
        "name": "SP500-PERP",
        "ticker": "ES=F",
        "dxy_inverse": False,
        "start_ist": (18, 30),
        "end_ist": (22, 30),
        "max_lev": 5.0,        # Vest Indices TLL cap = 5x
        "decimals": 2,
        "min_sl_pct": 0.0008,
        "max_sl_pct": 0.0060,
    },
]

CHECK_INTERVAL_SEC = 60
TELEGRAM_BOT_TOKEN = os.environ.get("VEST_TG_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("VEST_TG_CHAT_ID", "")
STATE_FILE = "vest_daily_state.json"
IST = timezone(timedelta(hours=5, minutes=30))


# ============================================================================
# 2. RISK & STATE HELPERS
# ============================================================================
def get_active_risk() -> tuple[float, str]:
    if ACCOUNT_MODE.upper() == "FUNDED":
        return RISK_FUNDED, "FUNDED"
    if CURRENT_EQUITY >= 980.0:
        return RISK_EVAL_NORMAL, "EVAL FAST ($10)"
    if CURRENT_EQUITY >= 960.0:
        return RISK_EVAL_SHIELD, "EVAL SHIELD ($6)"
    return RISK_EVAL_SURVIVAL, "EVAL SURVIVAL ($4)"


def ist_today_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def load_state() -> dict:
    today = ist_today_str()
    default = {"date": today, "losses": 0, "last_bars": {}, "last_status_slot": ""}
    if not os.path.exists(STATE_FILE):
        return default
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("date") != today:
            return default
        data.setdefault("last_bars", {})
        data.setdefault("last_status_slot", "")
        return data
    except Exception:
        return default


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


# ============================================================================
# 3. NOTIFICATIONS (WINDOWS DESKTOP + TELEGRAM)
# ============================================================================
def send_desktop_alert(title: str, message: str) -> None:
    if platform.system() == "Windows":
        try:
            import winsound
            winsound.Beep(1000, 220)
            winsound.Beep(1500, 220)
        except Exception:
            pass
        safe_title = title.replace("'", "''")
        safe_msg = message.replace("'", "''").replace("\n", " | ")
        ps_cmd = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$n = New-Object System.Windows.Forms.NotifyIcon; "
            "$n.Icon = [System.Drawing.SystemIcons]::Information; "
            "$n.Visible = $true; "
            f"$n.ShowBalloonTip(10000, '{safe_title}', '{safe_msg}', "
            "[System.Windows.Forms.ToolTipIcon]::Info); "
            "Start-Sleep -Seconds 3; $n.Dispose()"
        )
        try:
            subprocess.Popen(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass


def send_telegram_alert(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    chat_ids = [cid.strip() for cid in TELEGRAM_CHAT_ID.split(",") if cid.strip()]
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    any_ok = False
    for cid in chat_ids:
        payload = urllib.parse.urlencode({"chat_id": cid, "text": text}).encode("utf-8")
        try:
            req = urllib.request.Request(url, data=payload, method="POST")
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 200:
                    any_ok = True
        except Exception as exc:
            print(f"[Telegram Warning] Could not send to {cid}: {exc}")
    return any_ok


def dispatch_alert(title: str, body: str, desktop: bool = True) -> None:
    print("\n" + "=" * 66)
    print(f"ALERT: {title}")
    print(body)
    print("=" * 66 + "\n")
    if desktop:
        send_desktop_alert(title, body)
    send_telegram_alert(f"{title}\n\n{body}")


# ============================================================================
# 4. MARKET DATA (VEST LIVE PUBLIC API + YAHOO FINANCE FALLBACK) & FEATURES
# ============================================================================
def fetch_ohlc(ticker: str, interval: str, period: str) -> pd.DataFrame:
    """Fetches historical OHLC from Yahoo Finance (used for 30d backtests & fallback)."""
    df = yf.download(
        tickers=ticker,
        interval=interval,
        period=period,
        progress=False,
        auto_adjust=False,
    )
    if df is None or df.empty:
        raise RuntimeError(f"No data for {ticker} ({interval})")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [c[0] for c in df.columns]
    return df[["Open", "High", "Low", "Close"]].dropna()


def _parse_kline_rows(raw: list) -> pd.DataFrame:
    rows = []
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) >= 5:
            ts_val = float(item[0])
            o, h, l, c = float(item[1]), float(item[2]), float(item[3]), float(item[4])
        elif isinstance(item, dict):
            ts_val = float(item.get("openTime") or item.get("t") or item.get("time") or 0)
            o = float(item.get("open") or item.get("o"))
            h = float(item.get("high") or item.get("h"))
            l = float(item.get("low") or item.get("l"))
            c = float(item.get("close") or item.get("c"))
        else:
            continue
        if ts_val <= 0:
            continue
        ts_sec = ts_val / 1000.0 if ts_val > 1e12 else ts_val
        rows.append((datetime.fromtimestamp(ts_sec, tz=timezone.utc), o, h, l, c))
    if not rows:
        raise RuntimeError("Could not parse kline candles")
    df = pd.DataFrame(rows, columns=["Time", "Open", "High", "Low", "Close"]).set_index("Time")
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df[["Open", "High", "Low", "Close"]].dropna()


def fetch_vest_klines(symbol: str, interval: str, limit: int = 200) -> pd.DataFrame:
    """
    Fetches real-time OHLC candles directly from Vest Markets' public REST API
    (api-gateway.hz.vestmarkets.com, zero API key required).
    """
    vest_interval = {"60m": "1h", "1h": "1h", "15m": "15m", "5m": "5m"}.get(interval, interval)
    qs = urllib.parse.urlencode({"symbol": symbol, "interval": vest_interval, "limit": limit})

    header_sets = [
        {"xrestservermm": VEST_SERVER_HEADER, "User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        {"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    ]

    raw = None
    last_err: Exception | None = None
    for base in VEST_API_BASES:
        url = f"{base}/klines?{qs}"
        for headers in header_sets:
            try:
                req = urllib.request.Request(url, headers=headers, method="GET")
                with urllib.request.urlopen(req, timeout=8) as resp:
                    if resp.status == 200:
                        raw = json.loads(resp.read().decode("utf-8"))
                        break
            except Exception as exc:
                last_err = exc
        if raw is not None:
            break

    if raw is None:
        raise RuntimeError(f"Vest API unreachable for {symbol} ({vest_interval}): {last_err}")

    if isinstance(raw, dict):
        raw = raw.get("klines") or raw.get("data") or raw.get("candles") or []

    if not isinstance(raw, list) or len(raw) < 10:
        raise RuntimeError(f"Vest API returned insufficient candles for {symbol} ({vest_interval})")
    return _parse_kline_rows(raw)


def fetch_twelvedata_gold(interval: str, outputsize: int = 200) -> pd.DataFrame:
    """
    Fetches real-time spot Gold (XAU/USD) from Twelve Data when TWELVEDATA_API_KEY
    is set (no crypto depegs, no 10m futures delay).
    """
    td_interval = {"60m": "1h", "1h": "1h", "15m": "15min", "5m": "5min"}.get(interval, interval)
    qs = urllib.parse.urlencode({
        "symbol": "XAU/USD",
        "interval": td_interval,
        "outputsize": outputsize,
        "timezone": "UTC",
        "apikey": TWELVEDATA_API_KEY,
    })
    url = f"{TWELVEDATA_API_BASE}?{qs}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}, method="GET")
    with urllib.request.urlopen(req, timeout=8) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    values = payload.get("values")
    if not isinstance(values, list) or len(values) < 10:
        raise RuntimeError(f"Twelve Data error: {payload.get('message', 'no values')}")
    rows = []
    for item in values:
        ts = datetime.strptime(item["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        rows.append((ts, float(item["open"]), float(item["high"]), float(item["low"]), float(item["close"])))
    df = pd.DataFrame(rows, columns=["Time", "Open", "High", "Low", "Close"]).set_index("Time")
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df[["Open", "High", "Low", "Close"]].dropna()


def fetch_live_ohlc(asset: dict, interval: str, yf_period: str, min_bars: int) -> tuple[pd.DataFrame, str]:
    """
    Feed priority:
      1. Vest Markets public API (real-time for EUR-USD-PERP & GBP-USD-PERP)
      2. Twelve Data spot XAU/USD for GOLD-PERP (only if TWELVEDATA_API_KEY is set)
      3. Yahoo Finance fallback (GC=F, NQ=F, ES=F) - no crypto depegs
    """
    limit = max(120, min_bars + 40)
    if USE_VEST_LIVE_FEED:
        try:
            df = fetch_vest_klines(asset["name"], interval, limit=limit)
            if len(df) >= min_bars:
                return df, "VEST"
        except Exception:
            pass
    if asset["name"] == "GOLD-PERP" and TWELVEDATA_API_KEY:
        try:
            df = fetch_twelvedata_gold(interval, outputsize=limit)
            if len(df) >= min_bars:
                return df, "TD"
        except Exception:
            pass
    return fetch_ohlc(asset["ticker"], interval, yf_period), "YF"


def compute_rsi(series: pd.Series, length: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / length, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / length, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, 1e-10)
    return 100.0 - (100.0 / (1.0 + rs))


def compute_atr(df: pd.DataFrame, length: int = 14) -> pd.Series:
    prev_close = df["Close"].shift(1)
    tr = pd.concat(
        [
            df["High"] - df["Low"],
            (df["High"] - prev_close).abs(),
            (df["Low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / length, adjust=False).mean()


def compute_adx(df: pd.DataFrame, length: int = 14) -> pd.Series:
    high, low = df["High"], df["Low"]
    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    atr = compute_atr(df, length).replace(0.0, 1e-10)
    plus_di = 100.0 * pd.Series(plus_dm, index=df.index).ewm(alpha=1.0 / length, adjust=False).mean() / atr
    minus_di = 100.0 * pd.Series(minus_dm, index=df.index).ewm(alpha=1.0 / length, adjust=False).mean() / atr
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, 1e-10)
    return dx.ewm(alpha=1.0 / length, adjust=False).mean()


def compute_efficiency_ratio(series: pd.Series, length: int = 10) -> pd.Series:
    """Kaufman Efficiency Ratio (0 = pure noise/range, 1 = pure directional trend)."""
    direction = (series - series.shift(length)).abs()
    volatility = series.diff().abs().rolling(length).sum().replace(0.0, 1e-10)
    return direction / volatility


def add_5m_quant_features(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["ema20"] = out["Close"].ewm(span=20, adjust=False).mean()
    out["std20"] = out["Close"].rolling(20).std().replace(0.0, 1e-10)
    out["zscore"] = (out["Close"] - out["ema20"]) / out["std20"]
    out["atr"] = compute_atr(out, 14)
    out["adx"] = compute_adx(out, 14)
    out["er"] = compute_efficiency_ratio(out["Close"], 10)
    # Bollinger (20, 2.0) vs Keltner (20, 1.5 ATR) Squeeze detection
    out["bb_upper"] = out["ema20"] + 2.0 * out["std20"]
    out["bb_lower"] = out["ema20"] - 2.0 * out["std20"]
    out["kc_upper"] = out["ema20"] + 1.5 * out["atr"]
    out["kc_lower"] = out["ema20"] - 1.5 * out["atr"]
    out["in_squeeze"] = (out["bb_upper"] < out["kc_upper"]) & (out["bb_lower"] > out["kc_lower"])
    out["recent_squeeze"] = out["in_squeeze"].rolling(6).max().shift(1).fillna(0) > 0
    return out


def fetch_dxy_bias() -> str:
    """Returns 'BULL', 'BEAR', or 'NEUTRAL' for US Dollar Index (DXY) on 15m."""
    try:
        dxy = fetch_ohlc("DX-Y.NYB", "15m", "5d")
        if len(dxy) < 25:
            return "NEUTRAL"
        ema20 = dxy["Close"].ewm(span=20, adjust=False).mean()
        c, p = dxy["Close"].iloc[-2], dxy["Close"].iloc[-3]
        if c > ema20.iloc[-2] and c > p:
            return "BULL"
        if c < ema20.iloc[-2] and c < p:
            return "BEAR"
        return "NEUTRAL"
    except Exception:
        return "NEUTRAL"


def is_asset_session_open(asset: dict, now_ist: datetime) -> bool:
    if now_ist.weekday() >= 5:
        return False
    cur = (now_ist.hour, now_ist.minute)
    return asset["start_ist"] <= cur <= asset["end_ist"]


# ============================================================================
# 5. MULTI-STRATEGY SIGNAL & SCORING ENGINE
# ============================================================================
def evaluate_bar_signals(
    asset: dict,
    c1h: pd.Series,
    p1h: pd.Series,
    c15: pd.Series,
    df5_slice: pd.DataFrame,
    dxy_bias: str,
) -> dict | None:
    """
    Evaluates active quantitative strategies on the latest closed 5m bar in df5_slice.
    Returns the highest-scoring valid setup dict (or None).
    """
    c5 = df5_slice.iloc[-1]
    p5 = df5_slice.iloc[-2]

    bull_1h = (c1h["Close"] > c1h["ema50"]) and (c1h["ema20"] > c1h["ema50"]) and (c1h["ema50"] > p1h["ema50"])
    bear_1h = (c1h["Close"] < c1h["ema50"]) and (c1h["ema20"] < c1h["ema50"]) and (c1h["ema50"] < p1h["ema50"])

    adx = float(c5["adx"])
    er = float(c5["er"])
    z = float(c5["zscore"])
    prev_z = float(p5["zscore"])
    atr = float(c5["atr"])
    body = abs(float(c5["Close"] - c5["Open"]))
    rng = float(c5["High"] - c5["Low"])
    if atr <= 0 or rng <= 0:
        return None

    # DXY cross-asset alignment bonus/penalty
    def dxy_score(side: str) -> tuple[int, str]:
        if not asset["dxy_inverse"] or dxy_bias == "NEUTRAL":
            return 8, "DXY Neutral"
        aligned = (side == "LONG" and dxy_bias == "BEAR") or (side == "SHORT" and dxy_bias == "BULL")
        return (15, f"DXY {dxy_bias} (Aligned)") if aligned else (-10, f"DXY {dxy_bias} (Opposing)")

    candidates = []

    # ------------------------------------------------------------------------
    # STRATEGY 1: REGIME-A TREND PULLBACK (Disabled by default)
    # ------------------------------------------------------------------------
    if ENABLE_TREND_PULLBACK and adx >= 20.0 and er >= 0.25:
        bull_pb = (c15["Low"] <= c15["ema20"] * 1.0015) and (34.0 <= c15["rsi"] <= 60.0)
        bear_pb = (c15["High"] >= c15["ema20"] * 0.9985) and (40.0 <= c15["rsi"] <= 66.0)
        bull_break = (c5["Close"] > c5["Open"]) and (c5["Close"] > p5["High"]) and (body >= atr * 0.30)
        bear_break = (c5["Close"] < c5["Open"]) and (c5["Close"] < p5["Low"]) and (body >= atr * 0.30)

        if bull_1h and bull_pb and bull_break:
            ds, dtxt = dxy_score("LONG")
            score = 65 + min(15, int((adx - 20) * 0.8)) + min(10, int(er * 15)) + ds
            candidates.append(("TREND PULLBACK", "LONG", min(98, score), dtxt))
        elif bear_1h and bear_pb and bear_break:
            ds, dtxt = dxy_score("SHORT")
            score = 65 + min(15, int((adx - 20) * 0.8)) + min(10, int(er * 15)) + ds
            candidates.append(("TREND PULLBACK", "SHORT", min(98, score), dtxt))

    # ------------------------------------------------------------------------
    # STRATEGY 2: STATISTICAL Z-SCORE MEAN REVERSION (Range: ADX < 24)
    # ------------------------------------------------------------------------
    if adx < 24.0:
        if prev_z <= -2.0 and z > prev_z and c5["Close"] > c5["Open"] and body >= atr * 0.25:
            ds, dtxt = dxy_score("LONG")
            htf_adj = -10 if bear_1h else 10
            score = 62 + min(18, int(abs(prev_z) * 7)) + htf_adj + ds
            candidates.append(("Z-SCORE MEAN REV", "LONG", min(98, score), dtxt))
        elif prev_z >= 2.0 and z < prev_z and c5["Close"] < c5["Open"] and body >= atr * 0.25:
            ds, dtxt = dxy_score("SHORT")
            htf_adj = -10 if bull_1h else 10
            score = 62 + min(18, int(abs(prev_z) * 7)) + htf_adj + ds
            candidates.append(("Z-SCORE MEAN REV", "SHORT", min(98, score), dtxt))

    # ------------------------------------------------------------------------
    # STRATEGY 3: VOLATILITY SQUEEZE BREAKOUT (BB inside KC -> Expansion)
    # ------------------------------------------------------------------------
    if bool(c5["recent_squeeze"]) and rng >= atr * 1.35:
        if c5["Close"] > c5["bb_upper"] and c5["Close"] > c5["Open"] and not bear_1h:
            ds, dtxt = dxy_score("LONG")
            htf_adj = 12 if bull_1h else 4
            score = 64 + htf_adj + min(12, int((rng / atr) * 6)) + ds
            candidates.append(("SQUEEZE BREAKOUT", "LONG", min(98, score), dtxt))
        elif c5["Close"] < c5["bb_lower"] and c5["Close"] < c5["Open"] and not bull_1h:
            ds, dtxt = dxy_score("SHORT")
            htf_adj = 12 if bear_1h else 4
            score = 64 + htf_adj + min(12, int((rng / atr) * 6)) + ds
            candidates.append(("SQUEEZE BREAKOUT", "SHORT", min(98, score), dtxt))

    if not candidates:
        return None

    candidates.sort(key=lambda x: x[2], reverse=True)
    strat_name, side, score, dxy_txt = candidates[0]
    if score < MIN_QUANT_SCORE:
        return None

    entry = float(c5["Close"])
    lookback = df5_slice.iloc[-6:]
    sl_buf = atr * 0.35

    if side == "LONG":
        sl = float(lookback["Low"].min()) - sl_buf
        sl_dist = entry - sl
        be_1r = entry + sl_dist
        tp_2r = entry + sl_dist * RR_TARGET
        sl_dir, tp_dir = "-", "+"
    else:
        sl = float(lookback["High"].max()) + sl_buf
        sl_dist = sl - entry
        be_1r = entry - sl_dist
        tp_2r = entry - sl_dist * RR_TARGET
        sl_dir, tp_dir = "+", "-"

    sl_pct = sl_dist / entry
    if sl_pct < asset["min_sl_pct"] or sl_pct > asset["max_sl_pct"]:
        return None

    return {
        "strategy": strat_name,
        "side": side,
        "score": score,
        "dxy_txt": dxy_txt,
        "entry": entry,
        "sl": sl,
        "sl_dist": sl_dist,
        "sl_pct": sl_pct,
        "be_1r": be_1r,
        "tp_2r": tp_2r,
        "sl_dir": sl_dir,
        "tp_dir": tp_dir,
        "adx": adx,
        "zscore": z,
        "er": er,
    }


def scan_asset(asset: dict, state: dict, now_ist: datetime, dxy_bias: str, verbose: bool = False) -> dict | None:
    name = asset["name"]
    dec = asset["decimals"]

    if not is_asset_session_open(asset, now_ist):
        if verbose:
            s_h, s_m = asset["start_ist"]
            e_h, e_m = asset["end_ist"]
            print(f"[{now_ist.strftime('%H:%M IST')}] {name:12s} | CLOSED ({s_h:02d}:{s_m:02d}-{e_h:02d}:{e_m:02d} IST)")
        return None

    df_1h, _ = fetch_live_ohlc(asset, "60m", "30d", min_bars=55)
    df_5m, src_5m = fetch_live_ohlc(asset, "5m", "5d", min_bars=35)
    if src_5m == "TD":
        df_15m = df_5m.resample("15min").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
    else:
        df_15m, _ = fetch_live_ohlc(asset, "15m", "7d", min_bars=25)

    if len(df_1h) < 55 or len(df_15m) < 25 or len(df_5m) < 35:
        return None

    df_1h["ema20"] = df_1h["Close"].ewm(span=20, adjust=False).mean()
    df_1h["ema50"] = df_1h["Close"].ewm(span=50, adjust=False).mean()
    df_15m["ema20"] = df_15m["Close"].ewm(span=20, adjust=False).mean()
    df_15m["rsi"] = compute_rsi(df_15m["Close"], 14)
    df_5m = add_5m_quant_features(df_5m)

    c1h, p1h = df_1h.iloc[-2], df_1h.iloc[-3]
    c15 = df_15m.iloc[-2]
    df5_closed = df_5m.iloc[:-1]  # Exclude currently forming candle
    c5 = df5_closed.iloc[-1]
    bar_id = str(df5_closed.index[-1])

    regime = "TREND" if (c5["adx"] >= 22 and c5["er"] >= 0.25) else "SQUEEZE" if c5["in_squeeze"] else "RANGE"
    trend_1h = "BULL" if c1h["Close"] > c1h["ema50"] else "BEAR"

    summary = {
        "name": name,
        "price": f"{c5['Close']:.{dec}f}",
        "src": src_5m,
        "regime": regime,
        "trend": trend_1h,
        "adx": f"{c5['adx']:.0f}",
        "z": f"{c5['zscore']:+.2f}s",
    }

    print(
        f"[{now_ist.strftime('%H:%M IST')}] {name:12s} | {summary['price']} [{src_5m:4s}] | "
        f"Regime={regime:7s} | 1H={trend_1h} | ADX={c5['adx']:4.1f} | Z={c5['zscore']:+5.2f} | DXY={dxy_bias}"
    )

    if state.get("losses", 0) >= MAX_DAILY_LOSSES or state["last_bars"].get(name) == bar_id:
        return summary

    sig = evaluate_bar_signals(asset, c1h, p1h, c15, df5_closed, dxy_bias)
    if not sig:
        return summary

    risk_usd, mode_label = get_active_risk()
    raw_notional = risk_usd / sig["sl_pct"]
    max_notional = ACCOUNT_SIZE_USD * asset["max_lev"]
    vest_size_usd = min(raw_notional, max_notional)
    eff_lev = vest_size_usd / ACCOUNT_SIZE_USD
    actual_risk = vest_size_usd * sig["sl_pct"]

    state["last_bars"][name] = bar_id
    save_state(state)

    now_utc = now_ist.astimezone(timezone.utc)
    feed_label = "Vest Live" if src_5m == "VEST" else "TwelveData XAU" if src_5m == "TD" else "Yahoo (use Vest In $)"
    entry_label = "Vest Entry:   " if src_5m == "VEST" else "Ref Entry:    "
    title = f"QUANT {sig['side']}: {name} | {sig['strategy']} ({sig['score']}/100)"
    body = (
        f"Time: {now_ist.strftime('%Y-%m-%d %H:%M IST')} ({now_utc.strftime('%H:%M UTC')}) | {mode_label} | Feed: {feed_label}\n"
        f"Regime Data: ADX {sig['adx']:.1f} | Z-Score {sig['zscore']:+.2f} | ER {sig['er']:.2f} | {sig['dxy_txt']}\n"
        f"{entry_label} {sig['entry']:.{dec}f}\n"
        f"Stop-Loss:     {sig['sl']:.{dec}f} ({sig['sl_dir']}{sig['sl_dist']:.{dec}f} / {sig['sl_pct']*100:.2f}%)\n"
        f"1R Breakeven:  {sig['be_1r']:.{dec}f} ({sig['tp_dir']}{sig['sl_dist']:.{dec}f})\n"
        f"2R TakeProfit: {sig['tp_2r']:.{dec}f} ({sig['tp_dir']}{sig['sl_dist'] * RR_TARGET:.{dec}f})\n"
        f"Vest Size:     ${round(vest_size_usd):,} ({eff_lev:.1f}x / cap {asset['max_lev']:.0f}x)\n"
        f"Risk / Reward: ${actual_risk:.2f} / ${actual_risk * RR_TARGET:.2f}\n"
        f"Rules: Max 1 open trade | Skip within 15m of red US news."
    )
    dispatch_alert(title, body, desktop=True)
    return summary


# ============================================================================
# 6. HOURLY QUANT PULSE, VEST FEED TEST & HISTORICAL BACKTESTER
# ============================================================================
def test_vest_feed() -> None:
    """Tests live 5m feed resolution (Vest API -> PAXG Gold -> Yahoo) & latency."""
    now_utc = datetime.now(timezone.utc)
    print("Testing Live 5m Feeds (Vest Gateway -> TwelveData XAU -> Yahoo)...\n")
    for asset in ASSETS:
        name = asset["name"]
        dec = asset["decimals"]
        try:
            df, feed = fetch_live_ohlc(asset, "5m", "5d", min_bars=10)
            last_ts = df.index[-1]
            if last_ts.tzinfo is None:
                last_ts = last_ts.replace(tzinfo=timezone.utc)
            age_min = (now_utc - last_ts).total_seconds() / 60.0
            last_ist = last_ts.astimezone(IST).strftime("%H:%M IST")
            print(f"  OK [{feed:4s}] | {name:12s} | Price: {df['Close'].iloc[-1]:.{dec}f} | Latest 5m Bar: {last_ist} ({age_min:.1f}m ago)")
        except Exception as exc:
            print(f" FAIL       | {name:12s} | {exc}")


def maybe_send_status_pulse(summaries: list[dict], dxy_bias: str, state: dict, now_ist: datetime, force: bool = False) -> None:
    if not summaries:
        return
    if not force:
        if STATUS_INTERVAL_MIN <= 0:
            return
        total_min = now_ist.hour * 60 + now_ist.minute
        if (total_min % STATUS_INTERVAL_MIN) >= 5:
            return
        slot_key = f"{now_ist.strftime('%Y-%m-%d')}-{total_min // STATUS_INTERVAL_MIN}"
        if state.get("last_status_slot") == slot_key:
            return
        state["last_status_slot"] = slot_key
        save_state(state)

    risk_usd, mode_label = get_active_risk()
    lines = [
        f"Time: {now_ist.strftime('%I:%M %p IST')} | {mode_label} (${risk_usd:.0f} risk) | DXY: {dxy_bias}",
        "",
    ]
    for s in summaries:
        lines.append(f"• {s['name']}: {s['price']} [{s['src']}] | {s['regime']} ({s['trend']}) | ADX {s['adx']} | Z {s['z']}")
    lines.append("\nActive Quant Models: Z-Score Mean Reversion + Squeeze Breakout (Trend Pullback OFF).")
    dispatch_alert("VEST QUANT PULSE", "\n".join(lines), desktop=False)


def _summarize_trades(trades: list[dict]) -> dict:
    wins = sum(1 for t in trades if t["gross_r"] > 0)
    losses = sum(1 for t in trades if t["gross_r"] < 0)
    bes = sum(1 for t in trades if t["gross_r"] == 0)
    gross_r = sum(t["gross_r"] for t in trades)
    net_r = sum(t["net_r"] for t in trades)

    pos_r = sum(t["net_r"] for t in trades if t["net_r"] > 0)
    neg_r = abs(sum(t["net_r"] for t in trades if t["net_r"] < 0))
    pf = (pos_r / neg_r) if neg_r > 0 else float("inf")

    ordered = sorted(trades, key=lambda x: x["ts"])
    cum = peak = max_dd = 0.0
    cur_streak = max_streak = 0
    for t in ordered:
        cum += t["net_r"]
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd
        if t["gross_r"] < 0:
            cur_streak += 1
            if cur_streak > max_streak:
                max_streak = cur_streak
        elif t["gross_r"] > 0:
            cur_streak = 0

    wr = (wins / (wins + losses) * 100.0) if (wins + losses) > 0 else 0.0
    return {
        "n": len(trades),
        "w": wins,
        "l": losses,
        "be": bes,
        "wr": wr,
        "pf": pf,
        "gross_r": gross_r,
        "net_r": net_r,
        "max_dd": max_dd,
        "max_streak": max_streak,
    }


def run_backtest() -> None:
    """Institutional-style 30-day audit: Per-Market, Per-Strategy, Slippage, Max DD & Vest Eval Sim."""
    SLIP_WIN_BE_R = 0.05
    SLIP_LOSS_R = 0.08

    print("Running 30-day Quant Audit (1R BE, 2R TP, Realistic Slippage & Max DD)...\n")
    all_trades: list[dict] = []

    print("=== 1. PER-MARKET PERFORMANCE (After Realistic Slippage/Fees) ===")
    print(f"{'Market':12s} | {'N':>3s} {'W/L/BE':>10s} | {'Win%':>6s} | {'PF':>5s} | {'GrossR':>7s} | {'NetR':>7s} | {'MaxDD':>6s} | {'MaxLossStrk':>11s}")
    print("-" * 88)

    for asset in ASSETS:
        name = asset["name"]
        try:
            df_1h = fetch_ohlc(asset["ticker"], "60m", "60d")
            df_15m = fetch_ohlc(asset["ticker"], "15m", "60d")
            df_5m = fetch_ohlc(asset["ticker"], "5m", "30d")
        except Exception as exc:
            print(f"Skipping {name}: {exc}")
            continue

        df_1h["ema20"] = df_1h["Close"].ewm(span=20, adjust=False).mean()
        df_1h["ema50"] = df_1h["Close"].ewm(span=50, adjust=False).mean()
        df_15m["ema20"] = df_15m["Close"].ewm(span=20, adjust=False).mean()
        df_15m["rsi"] = compute_rsi(df_15m["Close"], 14)
        df_5m = add_5m_quant_features(df_5m)

        market_trades: list[dict] = []
        i = 40
        while i < len(df_5m) - 25:
            ts = df_5m.index[i]
            ts_ist = ts.tz_convert(IST) if ts.tzinfo else ts.replace(tzinfo=timezone.utc).astimezone(IST)
            if not is_asset_session_open(asset, ts_ist):
                i += 1
                continue

            h1_prev = df_1h[df_1h.index < ts]
            m15_prev = df_15m[df_15m.index < ts]
            if len(h1_prev) < 3 or len(m15_prev) < 2:
                i += 1
                continue

            sig = evaluate_bar_signals(asset, h1_prev.iloc[-1], h1_prev.iloc[-2], m15_prev.iloc[-1], df_5m.iloc[i - 25 : i + 1], "NEUTRAL")
            if not sig:
                i += 1
                continue

            be_hit = False
            gross_r = 0.0
            for j in range(i + 1, min(i + 48, len(df_5m))):
                bar = df_5m.iloc[j]
                if sig["side"] == "LONG":
                    if bar["Low"] <= (sig["entry"] if be_hit else sig["sl"]):
                        gross_r = 0.0 if be_hit else -1.0
                        i = j
                        break
                    if bar["High"] >= sig["tp_2r"]:
                        gross_r = RR_TARGET
                        i = j
                        break
                    if bar["High"] >= sig["be_1r"]:
                        be_hit = True
                else:
                    if bar["High"] >= (sig["entry"] if be_hit else sig["sl"]):
                        gross_r = 0.0 if be_hit else -1.0
                        i = j
                        break
                    if bar["Low"] <= sig["tp_2r"]:
                        gross_r = RR_TARGET
                        i = j
                        break
                    if bar["Low"] <= sig["be_1r"]:
                        be_hit = True
            else:
                i += 12

            slip = SLIP_LOSS_R if gross_r < 0 else SLIP_WIN_BE_R
            rec = {
                "ts": ts_ist,
                "market": name,
                "strategy": sig["strategy"],
                "gross_r": gross_r,
                "net_r": gross_r - slip,
            }
            market_trades.append(rec)
            all_trades.append(rec)
            i += 1

        st = _summarize_trades(market_trades)
        wlb = f"{st['w']}/{st['l']}/{st['be']}"
        print(f"{name:12s} | {st['n']:3d} {wlb:>10s} | {st['wr']:5.1f}% | {st['pf']:5.2f} | {st['gross_r']:+6.1f}R | {st['net_r']:+6.1f}R | -{st['max_dd']:4.1f}R | {st['max_streak']:>5d} in a row")

    pst = _summarize_trades(all_trades)
    print("-" * 88)
    pwlb = f"{pst['w']}/{pst['l']}/{pst['be']}"
    print(f"{'PORTFOLIO':12s} | {pst['n']:3d} {pwlb:>10s} | {pst['wr']:5.1f}% | {pst['pf']:5.2f} | {pst['gross_r']:+6.1f}R | {pst['net_r']:+6.1f}R | -{pst['max_dd']:4.1f}R | {pst['max_streak']:>5d} in a row")

    print("\n=== 2. PER-STRATEGY AUDIT (Which Model Actually Makes Money?) ===")
    print(f"{'Strategy':18s} | {'N':>3s} {'W/L/BE':>10s} | {'Win%':>6s} | {'PF':>5s} | {'GrossR':>7s} | {'NetR':>7s} | {'MaxDD':>6s}")
    print("-" * 80)
    for strat_name in ["TREND PULLBACK", "Z-SCORE MEAN REV", "SQUEEZE BREAKOUT"]:
        sub = [t for t in all_trades if t["strategy"] == strat_name]
        st = _summarize_trades(sub)
        wlb = f"{st['w']}/{st['l']}/{st['be']}"
        print(f"{strat_name:18s} | {st['n']:3d} {wlb:>10s} | {st['wr']:5.1f}% | {st['pf']:5.2f} | {st['gross_r']:+6.1f}R | {st['net_r']:+6.1f}R | -{st['max_dd']:4.1f}R")

    print("\n=== 3. VEST $1,000 EVAL -> FUNDED SIM ($10/$6/$4 Eval, then $5 Funded, Floor $940) ===")
    ordered = sorted(all_trades, key=lambda x: x["ts"])
    if ordered:
        start_date = ordered[0]["ts"].strftime("%Y-%m-%d")
        end_date = ordered[-1]["ts"].strftime("%Y-%m-%d")
        seen_days: set[str] = set()
        eq = 1000.0
        min_eq = 1000.0
        funded_pnl = 0.0
        passed_info = None
        breached_info = None

        for idx, t in enumerate(ordered, start=1):
            dstr = t["ts"].strftime("%Y-%m-%d")
            seen_days.add(dstr)
            if passed_info is None:
                risk = RISK_EVAL_NORMAL if eq >= 980.0 else RISK_EVAL_SHIELD if eq >= 960.0 else RISK_EVAL_SURVIVAL
                eq += t["net_r"] * risk
                if eq < min_eq:
                    min_eq = eq
                if eq <= 940.0:
                    breached_info = (idx, dstr, len(seen_days))
                    break
                if eq >= 1100.0:
                    passed_info = (idx, dstr, len(seen_days))
            else:
                funded_pnl += t["net_r"] * RISK_FUNDED

        print(f"Test Window:           {start_date} -> {end_date} ({len(seen_days)} active trading days)")
        print(f"Eval Lowest Equity:    ${min_eq:.2f} (Static Floor: $940.00)")
        if breached_info:
            print(f"VERDICT: BREACHED on trade #{breached_info[0]} ({breached_info[1]}, Day {breached_info[2]})")
        elif passed_info:
            payout_80 = max(0.0, funded_pnl * 0.80)
            print(f"VERDICT: PASSED $1,100 on trade #{passed_info[0]} ({passed_info[1]}) in {passed_info[2]} trading days!")
            print(f"Post-Pass Funded PnL:  ${funded_pnl:+.2f} (at $5 risk) -> ~${payout_80:.2f} trader payout (80% split)")
        else:
            print(f"VERDICT: SURVIVED at ${eq:.2f} (did not breach $940, still working toward $1,100)")


def run_full_scan(state: dict, verbose: bool = False, force_status: bool = False) -> None:
    now_ist = datetime.now(IST)
    dxy_bias = fetch_dxy_bias()
    summaries = []
    for asset in ASSETS:
        try:
            res = scan_asset(asset, state, now_ist, dxy_bias, verbose=verbose)
            if res:
                summaries.append(res)
        except Exception as exc:
            print(f"[Warning] {asset['name']}: {exc}")
    maybe_send_status_pulse(summaries, dxy_bias, state, now_ist, force=force_status)


def main() -> None:
    parser = argparse.ArgumentParser(description="Vest Markets Quantitative Multi-Strategy Scanner")
    parser.add_argument("--once", action="store_true", help="Run one multi-asset quant scan and exit")
    parser.add_argument("--test-vest", action="store_true", help="Test live Vest Markets API prices & latency")
    parser.add_argument("--status", action="store_true", help="Send live Quant Pulse to Telegram now")
    parser.add_argument("--backtest", action="store_true", help="Backtest active strategies over 30 days")
    parser.add_argument("--test-alert", action="store_true", help="Send test notification")
    parser.add_argument("--log-loss", action="store_true", help="Log 1 losing trade locally")
    parser.add_argument("--reset-day", action="store_true", help="Reset today's local loss counter")
    args = parser.parse_args()

    state = load_state()

    if args.test_vest:
        test_vest_feed()
        return

    if args.backtest:
        run_backtest()
        return

    if args.reset_day:
        state["losses"] = 0
        save_state(state)
        print(f"Reset daily losses for {state['date']} to 0/{MAX_DAILY_LOSSES}.")
        return

    if args.log_loss:
        state["losses"] = state.get("losses", 0) + 1
        save_state(state)
        print(f"Logged loss: {state['losses']}/{MAX_DAILY_LOSSES}.")
        return

    if args.test_alert:
        risk_usd, mode_label = get_active_risk()
        dispatch_alert(
            f"VEST QUANT ENGINE READY ({mode_label})",
            f"2 Proven Models: Z-Score Mean Rev + Squeeze Breakout\n"
            f"Markets: GOLD, EUR/USD, GBP/USD, NAS100, SP500 + DXY\n"
            f"Live Feed: Vest Markets Public API (Yahoo fallback)\n"
            f"Risk: ${risk_usd:.0f} | Min Quant Score: {MIN_QUANT_SCORE}/100",
        )
        return

    if args.status:
        run_full_scan(state, verbose=True, force_status=True)
        return

    if args.once:
        run_full_scan(state, verbose=True, force_status=False)
        return

    risk_usd, mode_label = get_active_risk()
    print(f"Starting Vest Quant Multi-Strategy Engine | {mode_label} | Risk=${risk_usd:.0f}")
    print("Press Ctrl+C to stop.\n")
    while True:
        try:
            state = load_state()
            run_full_scan(state, verbose=False, force_status=False)
        except KeyboardInterrupt:
            print("\nScanner stopped.")
            break
        except Exception as exc:
            print(f"[Error] {exc}")
        time.sleep(CHECK_INTERVAL_SEC)


if __name__ == "__main__":
    main()
