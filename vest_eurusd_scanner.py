#!/usr/bin/env python3
"""
Vest Markets EUR/USD Session Trend-Pullback Live Scanner
--------------------------------------------------------
100% free standalone alternative to TradingView paid alerts.
- Fetches live EUR/USD candles via Yahoo Finance (yfinance, no API key needed).
- Runs the exact 1H 50 EMA + 15m 20 EMA + 5m rejection candle strategy.
- Computes exact Vest Markets USD notional size ($6 Eval / $5 Funded, capped at 5x).
- Sends instant Windows desktop alerts (sound + popup) AND optional Telegram phone alerts.

Install requirements once:
    pip install yfinance pandas

Usage:
    python vest_eurusd_scanner.py              # Run live scanner (checks every 60s)
    python vest_eurusd_scanner.py --once       # Run one diagnostic check right now
    python vest_eurusd_scanner.py --test-alert # Test desktop & Telegram alerts
    python vest_eurusd_scanner.py --log-loss   # Record a losing trade (locks at 2/day)
    python vest_eurusd_scanner.py --reset-day  # Reset today's loss counter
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

import pandas as pd

try:
    import yfinance as yf
except ImportError:
    print("Missing dependency: yfinance. Install it with:\n  pip install yfinance pandas")
    sys.exit(1)

# ============================================================================
# 1. USER CONFIGURATION (EDIT THESE BEFORE RUNNING)
# ============================================================================
ACCOUNT_MODE = "EVAL"        # "EVAL" ($6 risk) or "FUNDED" ($5 risk)
ACCOUNT_SIZE_USD = 1000.0    # Vest account size
RISK_EVAL_USD = 6.0          # 0.6% of $1,000 (10% of $60 drawdown)
RISK_FUNDED_USD = 5.0        # 0.5% of $1,000
RR_TARGET = 2.0              # 1:2 Risk-to-Reward
MAX_LEVERAGE_CAP = 5.0       # Vest FX Temporary Leverage Limit cap (5x)
MAX_DAILY_LOSSES = 2         # Self-imposed daily loss cap

# Strategy parameters
TICKER = "EURUSD=X"          # Yahoo Finance EUR/USD spot feed
EMA_1H_LEN = 50
EMA_15M_LEN = 20
SWING_LOOKBACK = 6
PIP_SIZE = 0.0001
SL_BUFFER_PIPS = 2.0
MIN_SL_PIPS = 3.0

# Session window: 13:00 - 20:30 IST = 07:30 - 15:00 UTC (India has no DST)
SESSION_START_UTC = (7, 30)
SESSION_END_UTC = (15, 0)
CHECK_INTERVAL_SEC = 60

# Optional Telegram alerts (leave blank to use Windows desktop alerts only)
TELEGRAM_BOT_TOKEN = os.environ.get("VEST_TG_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("VEST_TG_CHAT_ID", "")

STATE_FILE = "vest_daily_state.json"

# ============================================================================
# 2. STATE & DAILY LOSS LOCKOUT
# ============================================================================
IST = timezone(timedelta(hours=5, minutes=30))


def ist_today_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def load_state() -> dict:
    today = ist_today_str()
    default = {"date": today, "losses": 0, "last_signal_bar": ""}
    if not os.path.exists(STATE_FILE):
        return default
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("date") != today:
            return default
        return data
    except Exception:
        return default


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


# ============================================================================
# 3. ALERTS (WINDOWS DESKTOP + TELEGRAM)
# ============================================================================
def send_desktop_alert(title: str, message: str) -> None:
    if platform.system() == "Windows":
        try:
            import winsound
            winsound.Beep(1000, 300)
            winsound.Beep(1400, 300)
        except Exception:
            pass
        # Native PowerShell balloon notification (no extra libraries needed)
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
    else:
        print("\a", end="", flush=True)


def send_telegram_alert(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": text}).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=payload, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as exc:
        print(f"[Telegram Warning] Could not send message: {exc}")
        return False


def dispatch_alert(title: str, body: str) -> None:
    print("\n" + "=" * 62)
    print(f"ALERT: {title}")
    print(body)
    print("=" * 62 + "\n")
    send_desktop_alert(title, body)
    send_telegram_alert(f"{title}\n\n{body}")


# ============================================================================
# 4. MARKET DATA & STRATEGY ENGINE
# ============================================================================
def fetch_ohlc(ticker: str, interval: str, period: str) -> pd.DataFrame:
    df = yf.download(
        tickers=ticker,
        interval=interval,
        period=period,
        progress=False,
        auto_adjust=False,
    )
    if df is None or df.empty:
        raise RuntimeError(f"Empty data returned for {ticker} ({interval})")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [c[0] for c in df.columns]
    df = df[["Open", "High", "Low", "Close"]].dropna()
    return df


def is_in_session(now_utc: datetime) -> bool:
    if now_utc.weekday() >= 5:  # Saturday / Sunday
        return False
    cur = (now_utc.hour, now_utc.minute)
    return SESSION_START_UTC <= cur <= SESSION_END_UTC


def evaluate_market(state: dict, verbose: bool = False) -> None:
    now_utc = datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST)
    in_sess = is_in_session(now_utc)

    df_1h = fetch_ohlc(TICKER, "60m", "30d")
    df_15m = fetch_ohlc(TICKER, "15m", "7d")
    df_5m = fetch_ohlc(TICKER, "5m", "2d")

    if len(df_1h) < EMA_1H_LEN + 3 or len(df_15m) < EMA_15M_LEN + 3 or len(df_5m) < SWING_LOOKBACK + 3:
        print("Waiting for sufficient candle history...")
        return

    # Use closed candles (index -2 is the most recently closed candle; -1 is still forming)
    df_1h["ema50"] = df_1h["Close"].ewm(span=EMA_1H_LEN, adjust=False).mean()
    c1h, prev1h = df_1h.iloc[-2], df_1h.iloc[-3]

    bullish_bias = (c1h["Close"] > c1h["ema50"]) and (c1h["Low"] >= prev1h["Low"])
    bearish_bias = (c1h["Close"] < c1h["ema50"]) and (c1h["High"] <= prev1h["High"])
    bias_label = "BULLISH (Longs Only)" if bullish_bias else "BEARISH (Shorts Only)" if bearish_bias else "CHOP / NO TRADE"

    df_15m["ema20"] = df_15m["Close"].ewm(span=EMA_15M_LEN, adjust=False).mean()
    c15 = df_15m.iloc[-2]
    in_bull_pb = (c15["Low"] <= c15["ema20"] * 1.0005) and (c15["Close"] >= c15["ema20"] * 0.9985)
    in_bear_pb = (c15["High"] >= c15["ema20"] * 0.9995) and (c15["Close"] <= c15["ema20"] * 1.0015)

    # 5m closed candle rejection trigger
    c5 = df_5m.iloc[-2]
    p5 = df_5m.iloc[-3]
    bar_id = str(df_5m.index[-2])

    body = abs(c5["Close"] - c5["Open"])
    prev_body = abs(p5["Close"] - p5["Open"])
    rng = c5["High"] - c5["Low"]
    lower_wick = min(c5["Open"], c5["Close"]) - c5["Low"]
    upper_wick = c5["High"] - max(c5["Open"], c5["Close"])

    bull_engulf = (c5["Close"] > c5["Open"]) and (p5["Close"] < p5["Open"]) and (c5["Close"] > p5["Open"]) and (body > prev_body)
    bull_pin = (c5["Close"] > c5["Open"]) and (rng > 0) and (lower_wick >= body * 1.5) and ((c5["Close"] - c5["Low"]) / rng >= 0.60)
    bull_trigger = bull_engulf or bull_pin

    bear_engulf = (c5["Close"] < c5["Open"]) and (p5["Close"] > p5["Open"]) and (c5["Close"] < p5["Open"]) and (body > prev_body)
    bear_pin = (c5["Close"] < c5["Open"]) and (rng > 0) and (upper_wick >= body * 1.5) and ((c5["High"] - c5["Close"]) / rng >= 0.60)
    bear_trigger = bear_engulf or bear_pin

    losses = state.get("losses", 0)
    locked = losses >= MAX_DAILY_LOSSES
    risk_usd = RISK_EVAL_USD if ACCOUNT_MODE.upper() == "EVAL" else RISK_FUNDED_USD

    status_line = (
        f"[{now_ist.strftime('%H:%M:%S IST')}] EUR/USD={c5['Close']:.5f} | "
        f"Session={'OPEN' if in_sess else 'CLOSED'} | 1H={bias_label} | "
        f"15m PB={'YES' if (in_bull_pb or in_bear_pb) else 'NO'} | "
        f"Losses={losses}/{MAX_DAILY_LOSSES}"
    )
    print(status_line)

    if verbose:
        print(f"  1H Close={c1h['Close']:.5f}, 1H 50EMA={c1h['ema50']:.5f}")
        print(f"  15m Close={c15['Close']:.5f}, 15m 20EMA={c15['ema20']:.5f}")
        print(f"  5m Closed Bar={bar_id} | BullTrig={bull_trigger} | BearTrig={bear_trigger}")

    if not in_sess or locked or state.get("last_signal_bar") == bar_id:
        return

    signal_side = None
    if bullish_bias and in_bull_pb and bull_trigger:
        signal_side = "LONG"
    elif bearish_bias and in_bear_pb and bear_trigger:
        signal_side = "SHORT"

    if not signal_side:
        return

    entry = float(c5["Close"])
    recent_5m = df_5m.iloc[-(SWING_LOOKBACK + 1):-1]
    sl_buf = SL_BUFFER_PIPS * PIP_SIZE

    if signal_side == "LONG":
        sl = float(recent_5m["Low"].min()) - sl_buf
        sl_dist = entry - sl
        be_1r = entry + sl_dist
        tp_2r = entry + sl_dist * RR_TARGET
    else:
        sl = float(recent_5m["High"].max()) + sl_buf
        sl_dist = sl - entry
        be_1r = entry - sl_dist
        tp_2r = entry - sl_dist * RR_TARGET

    if sl_dist <= MIN_SL_PIPS * PIP_SIZE:
        return

    sl_pct = sl_dist / entry
    raw_notional = risk_usd / sl_pct
    max_notional = ACCOUNT_SIZE_USD * MAX_LEVERAGE_CAP
    vest_size_usd = min(raw_notional, max_notional)
    eff_lev = vest_size_usd / ACCOUNT_SIZE_USD

    state["last_signal_bar"] = bar_id
    save_state(state)

    title = f"VEST {signal_side} EUR-USD-PERP ({ACCOUNT_MODE})"
    body = (
        f"Time: {now_ist.strftime('%Y-%m-%d %H:%M IST')}\n"
        f"Entry (Limit): {entry:.5f}\n"
        f"Stop-Loss:     {sl:.5f} ({sl_dist / PIP_SIZE:.1f} pips)\n"
        f"1R Breakeven:  {be_1r:.5f}\n"
        f"2R TakeProfit: {tp_2r:.5f}\n"
        f"Vest Size:     ${round(vest_size_usd):,} ({eff_lev:.1f}x)\n"
        f"Risk / Reward: ${risk_usd:.0f} / ${risk_usd * RR_TARGET:.0f}\n"
        f"Reminder: Skip if within 15m of red-folder US news (CPI/NFP/FOMC)."
    )
    dispatch_alert(title, body)


# ============================================================================
# 5. CLI ENTRY POINT
# ============================================================================
def main() -> None:
    parser = argparse.ArgumentParser(description="Vest Markets EUR/USD Free Live Scanner")
    parser.add_argument("--once", action="store_true", help="Run a single check and exit")
    parser.add_argument("--test-alert", action="store_true", help="Send a test desktop + Telegram alert")
    parser.add_argument("--log-loss", action="store_true", help="Log 1 losing trade for today")
    parser.add_argument("--reset-day", action="store_true", help="Reset today's loss counter to 0")
    args = parser.parse_args()

    state = load_state()

    if args.reset_day:
        state["losses"] = 0
        save_state(state)
        print(f"Reset daily losses for {state['date']} to 0/{MAX_DAILY_LOSSES}.")
        return

    if args.log_loss:
        state["losses"] = state.get("losses", 0) + 1
        save_state(state)
        print(f"Logged loss. Today ({state['date']}): {state['losses']}/{MAX_DAILY_LOSSES}.")
        if state["losses"] >= MAX_DAILY_LOSSES:
            print("Daily loss limit reached. Scanner will pause new alerts until tomorrow.")
        return

    if args.test_alert:
        dispatch_alert(
            "VEST TEST ALERT (EUR-USD)",
            "Your desktop & Telegram notifications are working.\n"
            f"Mode: {ACCOUNT_MODE} | Risk: ${RISK_EVAL_USD if ACCOUNT_MODE == 'EVAL' else RISK_FUNDED_USD:.0f}",
        )
        return

    if args.once:
        evaluate_market(state, verbose=True)
        return

    print(f"Starting Vest EUR/USD Scanner ({ACCOUNT_MODE} mode) | Window: 13:00-20:30 IST")
    print("Press Ctrl+C to stop.\n")
    while True:
        try:
            state = load_state()
            evaluate_market(state, verbose=False)
        except KeyboardInterrupt:
            print("\nScanner stopped.")
            break
        except Exception as exc:
            print(f"[Error] {exc}")
        time.sleep(CHECK_INTERVAL_SEC)


if __name__ == "__main__":
    main()