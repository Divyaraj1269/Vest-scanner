#!/usr/bin/env python3
"""
Vest Markets Multi-Asset Pro Scanner (Fast-Pass + Drawdown Shield + Hourly Pulse)
---------------------------------------------------------------------------------
Scans 4 liquid Vest Markets perpetuals, each ONLY during its peak IST session:
  1. GOLD-PERP    (GC=F)     | 08:00 - 21:30 IST | Max Lev Cap: 3.0x
  2. EUR-USD-PERP (EURUSD=X) | 12:30 - 21:00 IST | Max Lev Cap: 5.0x
  3. GBP-USD-PERP (GBPUSD=X) | 12:30 - 21:00 IST | Max Lev Cap: 5.0x
  4. NAS100-PERP  (NQ=F)     | 18:30 - 22:30 IST | Max Lev Cap: 5.0x

Telegram Updates:
  - Instant A+ Trade Alerts (with exact Vest Size + +/- point offsets for SL/1R/2R)
  - Clean Market Pulse summary every 60 minutes (configurable via STATUS_INTERVAL_MIN)

Usage:
    python vest_eurusd_scanner.py              # Run continuously (checks every 60s)
    python vest_eurusd_scanner.py --once       # Run one scan (used by GitHub Actions)
    python vest_eurusd_scanner.py --status     # Send a live Market Pulse to Telegram right now
    python vest_eurusd_scanner.py --test-alert # Send test Windows + Telegram notification
    python vest_eurusd_scanner.py --log-loss   # Record a losing trade locally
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
CURRENT_EQUITY = 1000.0        # Update if equity drops below $980 to auto-enable Drawdown Shield
ACCOUNT_SIZE_USD = 1000.0
RR_TARGET = 2.0                # 1:2 Risk-to-Reward
MAX_DAILY_LOSSES = 2           # Hard stop for the day after 2 losses

# Periodic Telegram Market Pulse interval (in minutes)
# Set to 60 for hourly updates, 30 for every 30 min, 120 for every 2 hours, or 0 to disable.
STATUS_INTERVAL_MIN = 60

# Dynamic risk ladder (protects the $940 static floor)
RISK_EVAL_NORMAL = 10.0        # Equity >= $980 (5 net wins to pass $100)
RISK_EVAL_SHIELD = 6.0         # Equity $960 - $979
RISK_EVAL_SURVIVAL = 4.0       # Equity < $960
RISK_FUNDED = 5.0              # Funded phase risk

# Assets & their optimal IST trading windows (hour, minute)
ASSETS = [
    {
        "name": "GOLD-PERP",
        "ticker": "GC=F",
        "start_ist": (8, 0),
        "end_ist": (21, 30),
        "max_lev": 3.0,        # Vest Gold TLL cap = 3x
        "decimals": 2,
        "min_sl_pct": 0.0012,
        "max_sl_pct": 0.0080,
    },
    {
        "name": "EUR-USD-PERP",
        "ticker": "EURUSD=X",
        "start_ist": (12, 30),
        "end_ist": (21, 0),
        "max_lev": 5.0,        # Vest FX TLL cap = 5x
        "decimals": 5,
        "min_sl_pct": 0.0005,
        "max_sl_pct": 0.0040,
    },
    {
        "name": "GBP-USD-PERP",
        "ticker": "GBPUSD=X",
        "start_ist": (12, 30),
        "end_ist": (21, 0),
        "max_lev": 5.0,        # Vest FX TLL cap = 5x
        "decimals": 5,
        "min_sl_pct": 0.0006,
        "max_sl_pct": 0.0045,
    },
    {
        "name": "NAS100-PERP",
        "ticker": "NQ=F",
        "start_ist": (18, 30),
        "end_ist": (22, 30),
        "max_lev": 5.0,        # Vest Indices TLL cap = 5x
        "decimals": 2,
        "min_sl_pct": 0.0010,
        "max_sl_pct": 0.0070,
    },
]

# Indicator parameters
EMA_1H_FAST = 20
EMA_1H_SLOW = 50
EMA_15M_LEN = 20
RSI_LEN = 14
ATR_LEN = 14
SWING_LOOKBACK = 6
CHECK_INTERVAL_SEC = 60

# Telegram settings (read from GitHub Secrets or local env vars; supports comma-separated Chat IDs)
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
            winsound.Beep(1000, 250)
            winsound.Beep(1400, 250)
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
    print("\n" + "=" * 64)
    print(f"ALERT: {title}")
    print(body)
    print("=" * 64 + "\n")
    if desktop:
        send_desktop_alert(title, body)
    send_telegram_alert(f"{title}\n\n{body}")


# ============================================================================
# 4. TECHNICAL INDICATORS & DATA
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
        raise RuntimeError(f"No data for {ticker} ({interval})")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [c[0] for c in df.columns]
    return df[["Open", "High", "Low", "Close"]].dropna()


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


def is_asset_session_open(asset: dict, now_ist: datetime) -> bool:
    if now_ist.weekday() >= 5:  # Saturday / Sunday
        return False
    cur = (now_ist.hour, now_ist.minute)
    return asset["start_ist"] <= cur <= asset["end_ist"]


# ============================================================================
# 5. 4-POINT CONFLUENCE STRATEGY ENGINE
# ============================================================================
def scan_asset(asset: dict, state: dict, now_ist: datetime, verbose: bool = False) -> dict | None:
    name = asset["name"]
    ticker = asset["ticker"]
    dec = asset["decimals"]

    if not is_asset_session_open(asset, now_ist):
        if verbose:
            s_h, s_m = asset["start_ist"]
            e_h, e_m = asset["end_ist"]
            print(f"[{now_ist.strftime('%H:%M IST')}] {name:12s} | Session CLOSED ({s_h:02d}:{s_m:02d}-{e_h:02d}:{e_m:02d} IST)")
        return None

    df_1h = fetch_ohlc(ticker, "60m", "30d")
    df_15m = fetch_ohlc(ticker, "15m", "7d")
    df_5m = fetch_ohlc(ticker, "5m", "2d")

    if len(df_1h) < EMA_1H_SLOW + 5 or len(df_15m) < EMA_15M_LEN + 5 or len(df_5m) < ATR_LEN + 5:
        print(f"[{now_ist.strftime('%H:%M IST')}] {name:12s} | Insufficient bars")
        return None

    # 1. 1H Strong Trend & Slope Filter (closed candles)
    df_1h["ema20"] = df_1h["Close"].ewm(span=EMA_1H_FAST, adjust=False).mean()
    df_1h["ema50"] = df_1h["Close"].ewm(span=EMA_1H_SLOW, adjust=False).mean()
    c1h, p1h = df_1h.iloc[-2], df_1h.iloc[-3]

    bull_1h = (c1h["Close"] > c1h["ema50"]) and (c1h["ema20"] > c1h["ema50"]) and (c1h["ema50"] > p1h["ema50"])
    bear_1h = (c1h["Close"] < c1h["ema50"]) and (c1h["ema20"] < c1h["ema50"]) and (c1h["ema50"] < p1h["ema50"])
    bias_txt = "BULL" if bull_1h else "BEAR" if bear_1h else "CHOP"

    # 2. 15m Value Pullback + RSI Reset Filter
    df_15m["ema20"] = df_15m["Close"].ewm(span=EMA_15M_LEN, adjust=False).mean()
    df_15m["rsi"] = compute_rsi(df_15m["Close"], RSI_LEN)
    c15 = df_15m.iloc[-2]

    bull_pb = (c15["Low"] <= c15["ema20"] * 1.0012) and (c15["Close"] >= c15["ema20"] * 0.9975) and (35.0 <= c15["rsi"] <= 58.0)
    bear_pb = (c15["High"] >= c15["ema20"] * 0.9988) and (c15["Close"] <= c15["ema20"] * 1.0025) and (42.0 <= c15["rsi"] <= 65.0)

    # 3. 5m Rejection Trigger + Momentum Confirmation
    df_5m["atr"] = compute_atr(df_5m, ATR_LEN)
    c5 = df_5m.iloc[-2]
    p5 = df_5m.iloc[-3]
    bar_id = str(df_5m.index[-2])

    atr = float(c5["atr"])
    body = abs(float(c5["Close"] - c5["Open"]))
    prev_body = abs(float(p5["Close"] - p5["Open"]))
    rng = float(c5["High"] - c5["Low"])
    lower_wick = min(float(c5["Open"]), float(c5["Close"])) - float(c5["Low"])
    upper_wick = float(c5["High"]) - max(float(c5["Open"]), float(c5["Close"]))

    min_momentum = body >= (atr * 0.25)
    bull_engulf = (c5["Close"] > c5["Open"]) and (p5["Close"] < p5["Open"]) and (c5["Close"] > p5["Open"]) and (body > prev_body) and min_momentum
    bull_pin = (c5["Close"] > c5["Open"]) and (rng > 0) and (lower_wick >= body * 1.4) and ((c5["Close"] - c5["Low"]) / rng >= 0.62) and (rng >= atr * 0.5)
    bull_trig = bull_engulf or bull_pin

    bear_engulf = (c5["Close"] < c5["Open"]) and (p5["Close"] > p5["Open"]) and (c5["Close"] < p5["Open"]) and (body > prev_body) and min_momentum
    bear_pin = (c5["Close"] < c5["Open"]) and (rng > 0) and (upper_wick >= body * 1.4) and ((c5["High"] - c5["Close"]) / rng >= 0.62) and (rng >= atr * 0.5)
    bear_trig = bear_engulf or bear_pin

    pb_active = bull_pb or bear_pb
    summary = {
        "name": name,
        "price": f"{c5['Close']:.{dec}f}",
        "bias": bias_txt,
        "rsi": f"{c15['rsi']:.1f}",
        "pb": "WATCHING (In Zone)" if pb_active else "Waiting",
    }

    print(
        f"[{now_ist.strftime('%H:%M IST')}] {name:12s} | Price={summary['price']} | "
        f"1H={bias_txt:4s} | 15mRSI={c15['rsi']:4.1f} | PB={'YES' if pb_active else 'NO ':3s} | "
        f"5mTrig={'YES' if (bull_trig or bear_trig) else 'NO'}"
    )

    if state.get("losses", 0) >= MAX_DAILY_LOSSES:
        return summary
    if state["last_bars"].get(name) == bar_id:
        return summary

    side = None
    if bull_1h and bull_pb and bull_trig:
        side = "LONG"
    elif bear_1h and bear_pb and bear_trig:
        side = "SHORT"

    if not side:
        return summary

    # 4. ATR-Protected Stop & Position Sizing
    entry = float(c5["Close"])
    recent_5m = df_5m.iloc[-(SWING_LOOKBACK + 1):-1]
    sl_buffer = atr * 0.35

    if side == "LONG":
        sl = float(recent_5m["Low"].min()) - sl_buffer
        sl_dist = entry - sl
        be_1r = entry + sl_dist
        tp_2r = entry + (sl_dist * RR_TARGET)
        sl_dir, tp_dir = "-", "+"
    else:
        sl = float(recent_5m["High"].max()) + sl_buffer
        sl_dist = sl - entry
        be_1r = entry - sl_dist
        tp_2r = entry - (sl_dist * RR_TARGET)
        sl_dir, tp_dir = "+", "-"

    sl_pct = sl_dist / entry
    if sl_pct < asset["min_sl_pct"] or sl_pct > asset["max_sl_pct"]:
        print(f"  -> Skipped {name} {side}: stop distance {sl_pct*100:.3f}% outside safe ATR bounds.")
        return summary

    risk_usd, mode_label = get_active_risk()
    raw_notional = risk_usd / sl_pct
    max_notional = ACCOUNT_SIZE_USD * asset["max_lev"]
    vest_size_usd = min(raw_notional, max_notional)
    eff_lev = vest_size_usd / ACCOUNT_SIZE_USD
    actual_risk = vest_size_usd * sl_pct

    state["last_bars"][name] = bar_id
    save_state(state)

    title = f"A+ VEST {side}: {name} ({mode_label})"
    body = (
        f"Time: {now_ist.strftime('%Y-%m-%d %H:%M IST')}\n"
        f"Ref Entry:     {entry:.{dec}f} (use live Vest Limit)\n"
        f"Stop-Loss:     {sl:.{dec}f} ({sl_dir}{sl_dist:.{dec}f} / {sl_pct*100:.2f}%)\n"
        f"1R Breakeven:  {be_1r:.{dec}f} ({tp_dir}{sl_dist:.{dec}f})\n"
        f"2R TakeProfit: {tp_2r:.{dec}f} ({tp_dir}{sl_dist * RR_TARGET:.{dec}f})\n"
        f"Vest Size:     ${round(vest_size_usd):,} ({eff_lev:.1f}x / cap {asset['max_lev']:.0f}x)\n"
        f"Risk / Reward: ${actual_risk:.2f} / ${actual_risk * RR_TARGET:.2f}\n"
        f"Rules: Max 1 open trade at a time | Skip within 15m of red US news."
    )
    dispatch_alert(title, body, desktop=True)
    return summary


def maybe_send_status_pulse(summaries: list[dict], state: dict, now_ist: datetime, force: bool = False) -> None:
    if not summaries:
        return
    if not force:
        if STATUS_INTERVAL_MIN <= 0:
            return
        total_min = now_ist.hour * 60 + now_ist.minute
        # Fire once inside the first 5-minute window of each interval (matches 5-min cron runs)
        if (total_min % STATUS_INTERVAL_MIN) >= 5:
            return
        slot_key = f"{now_ist.strftime('%Y-%m-%d')}-{total_min // STATUS_INTERVAL_MIN}"
        if state.get("last_status_slot") == slot_key:
            return
        state["last_status_slot"] = slot_key
        save_state(state)

    risk_usd, mode_label = get_active_risk()
    lines = [
        f"Time: {now_ist.strftime('%I:%M %p IST')} | Mode: {mode_label} (${risk_usd:.0f} risk)",
        "",
    ]
    for s in summaries:
        lines.append(f"• {s['name']}: {s['price']} | 1H {s['bias']} | RSI {s['rsi']} | {s['pb']}")
    lines.append("\nScanner is active. Next A+ trade alert will post automatically.")

    dispatch_alert("VEST MARKET PULSE", "\n".join(lines), desktop=False)


def run_full_scan(state: dict, verbose: bool = False, force_status: bool = False) -> None:
    now_ist = datetime.now(IST)
    summaries = []
    for asset in ASSETS:
        try:
            res = scan_asset(asset, state, now_ist, verbose=verbose)
            if res:
                summaries.append(res)
        except Exception as exc:
            print(f"[Warning] {asset['name']}: {exc}")
    maybe_send_status_pulse(summaries, state, now_ist, force=force_status)


# ============================================================================
# 6. CLI ENTRY POINT
# ============================================================================
def main() -> None:
    parser = argparse.ArgumentParser(description="Vest Markets Multi-Asset A+ Pro Scanner")
    parser.add_argument("--once", action="store_true", help="Run one multi-asset scan and exit")
    parser.add_argument("--status", action="store_true", help="Send a live Market Pulse to Telegram now")
    parser.add_argument("--test-alert", action="store_true", help="Send a test alert")
    parser.add_argument("--log-loss", action="store_true", help="Log 1 losing trade for today")
    parser.add_argument("--reset-day", action="store_true", help="Reset today's local loss counter")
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
        print(f"Logged loss: {state['losses']}/{MAX_DAILY_LOSSES}.")
        return

    if args.test_alert:
        risk_usd, mode_label = get_active_risk()
        dispatch_alert(
            f"VEST PRO SCANNER READY ({mode_label})",
            f"Monitoring: GOLD, EUR/USD, GBP/USD, NAS100\n"
            f"Active Risk: ${risk_usd:.0f} | 2R Target: ${risk_usd * RR_TARGET:.0f}\n"
            f"Hourly Market Pulse: Every {STATUS_INTERVAL_MIN} min (08:00-22:30 IST)",
        )
        return

    if args.status:
        run_full_scan(state, verbose=True, force_status=True)
        return

    if args.once:
        run_full_scan(state, verbose=True, force_status=False)
        return

    risk_usd, mode_label = get_active_risk()
    print(f"Starting Vest Pro Multi-Asset Scanner | {mode_label} | Risk=${risk_usd:.0f}")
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
