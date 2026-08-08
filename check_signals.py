#!/usr/bin/env python3
"""
Signal Outcome Checker — Score Your Live Alerts
================================================
Reads your Telegram alerts, fetches what happened AFTER each signal,
and tells you the result at your chosen leverage.

Pure Python stdlib — NO pip installs needed.

Usage:
    python check_signals.py                  # reads signals.txt, scores them
    python check_signals.py my_alerts.txt    # reads a specific file
    python check_signals.py --leverage 10    # use 10x instead of default 20x

Create signals.txt by copy-pasting your Telegram alerts into a text file.
"""

import sys
import json
import time
import re
from urllib.request import urlopen, Request
from urllib.parse import urlencode
from datetime import datetime, timezone

# ── Config ────────────────────────────────────────────────────────────────────
LEVERAGE        = 20       # default leverage
FORWARD_CANDLES = 24       # how many candles forward to check
TP_PCT          = 1.0      # take-profit in % (at 20x: 1% move = 20% return)
SL_PCT          = 0.5      # stop-loss in % (at 20x: 0.5% move = 10% loss)
FEE_PCT         = 0.04     # taker fee per side (Binance futures)
BINANCE_BASE    = "https://fapi.binance.com"
REQUEST_DELAY   = 0.15


# ── HTTP ──────────────────────────────────────────────────────────────────────

def http_get(url, params=None):
    if params:
        url = url + "?" + urlencode(params)
    req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


# ── Parse Telegram alerts ────────────────────────────────────────────────────

def parse_alerts(text):
    """Parse the pasted Telegram messages into a list of signal dicts."""
    signals = []
    blocks = re.split(r'\[[\d/]+\s[\d:]+\s[AP]M\]', text)
    
    for block in blocks:
        if not block.strip():
            continue
        
        # direction
        if '▲ UP' in block:
            direction = 'LONG'
        elif '▼ DOWN' in block:
            direction = 'SHORT'
        else:
            continue
        
        # symbol
        sym_match = re.search(r'(UP|DOWN)\s+(\w+USDT)', block)
        if not sym_match:
            continue
        symbol = sym_match.group(2)
        
        # timeframe
        tf_match = re.search(r'\[(15m|1h|4h|1d)\]', block)
        if not tf_match:
            continue
        tf = tf_match.group(1)
        
        # entry price
        price_match = re.search(r'Price:\s*([\d.]+)', block)
        if not price_match:
            continue
        entry = float(price_match.group(1))
        
        # closed time
        closed_match = re.search(r'Closed:\s*([\d-]+\s[\d:]+)', block)
        if not closed_match:
            continue
        closed_str = closed_match.group(1)
        try:
            closed_dt = datetime.strptime(closed_str, "%Y-%m-%d %H:%M")
            closed_dt = closed_dt.replace(tzinfo=timezone.utc)
            closed_ms = int(closed_dt.timestamp() * 1000)
        except Exception:
            continue
        
        # stage
        stage = "PRE-TOUCH" if "PRE-TOUCH" in block else "FRESH CROSS"
        
        # RSI
        rsi_match = re.search(r'RSI:\s*([\d.]+)', block)
        rsi = float(rsi_match.group(1)) if rsi_match else 0
        
        # Vol
        vol_match = re.search(r'Vol:\s*([\d.]+)', block)
        vol = float(vol_match.group(1)) if vol_match else 0
        
        # Slope
        slope_match = re.search(r'Slope:\s*([+-]?[\d.]+)', block)
        slope = float(slope_match.group(1)) if slope_match else 0
        
        signals.append(dict(
            symbol=symbol, tf=tf, direction=direction, stage=stage,
            entry=entry, closed_ms=closed_ms, closed_str=closed_str,
            rsi=rsi, vol=vol, slope=slope,
        ))
    
    return signals


# ── Fetch forward candles ────────────────────────────────────────────────────

TF_MS = {"15m": 15*60*1000, "1h": 60*60*1000, "4h": 4*60*60*1000, "1d": 24*60*60*1000}

def fetch_forward(symbol, tf, closed_ms, n=FORWARD_CANDLES):
    """Fetch n candles AFTER the signal candle."""
    dur = TF_MS.get(tf, 60*60*1000)
    start = closed_ms + dur  # first candle after the signal
    raw = http_get(f"{BINANCE_BASE}/fapi/v1/klines",
                   {"symbol": symbol, "interval": tf,
                    "startTime": start, "limit": n})
    highs, lows, closes = [], [], []
    for k in raw:
        highs.append(float(k[2]))
        lows.append(float(k[3]))
        closes.append(float(k[4]))
    return highs, lows, closes


# ── Score each signal ────────────────────────────────────────────────────────

def score_signal(sig, leverage, tp_pct, sl_pct, fee_pct, forward=FORWARD_CANDLES):
    """Fetch forward data and evaluate the trade at given leverage."""
    try:
        highs, lows, closes = fetch_forward(sig["symbol"], sig["tf"], sig["closed_ms"], n=forward)
    except Exception as e:
        return dict(**sig, result="FETCH_ERROR", detail=str(e)[:60])
    
    if not highs:
        return dict(**sig, result="NO_DATA", detail="no forward candles available")
    
    entry = sig["entry"]
    tp_price = entry * (1 + tp_pct / 100) if sig["direction"] == "LONG" else entry * (1 - tp_pct / 100)
    sl_price = entry * (1 - sl_pct / 100) if sig["direction"] == "LONG" else entry * (1 + sl_pct / 100)
    
    # walk forward candle by candle
    result = "TIMEOUT"
    exit_price = closes[-1]
    exit_bar = len(closes)
    peak_pct = 0.0
    
    for i in range(len(highs)):
        if sig["direction"] == "LONG":
            fav = (highs[i] - entry) / entry * 100
            hit_tp = highs[i] >= tp_price
            hit_sl = lows[i] <= sl_price
        else:
            fav = (entry - lows[i]) / entry * 100
            hit_tp = lows[i] <= tp_price
            hit_sl = highs[i] >= sl_price
        
        if fav > peak_pct:
            peak_pct = fav
        
        if hit_sl:  # pessimistic: SL first if both touched
            result = "STOP"
            exit_price = sl_price
            exit_bar = i + 1
            break
        if hit_tp:
            result = "TARGET"
            exit_price = tp_price
            exit_bar = i + 1
            break
    
    # calculate P&L
    if sig["direction"] == "LONG":
        raw_pct = (exit_price - entry) / entry * 100
    else:
        raw_pct = (entry - exit_price) / entry * 100
    
    fees = 2 * fee_pct  # entry + exit
    net_pct = raw_pct - fees
    lev_return = net_pct * leverage
    
    # where the price actually ended up after the full window
    if sig["direction"] == "LONG":
        end_pct = (closes[-1] - entry) / entry * 100
    else:
        end_pct = (entry - closes[-1]) / entry * 100
    
    return dict(
        **sig,
        result=result,
        exit_bar=exit_bar,
        raw_move_pct=round(raw_pct, 3),
        net_pct=round(net_pct, 3),
        lev_return_pct=round(lev_return, 2),
        peak_pct=round(peak_pct, 3),
        end_pct=round(end_pct, 3),
        detail="",
    )


# ── Report ───────────────────────────────────────────────────────────────────

def print_report(results, leverage, tp_pct, sl_pct, forward=FORWARD_CANDLES):
    scored = [r for r in results if r["result"] not in ("FETCH_ERROR", "NO_DATA")]
    errors = [r for r in results if r["result"] in ("FETCH_ERROR", "NO_DATA")]
    
    if not scored:
        print("No scorable signals found.")
        return
    
    targets = [r for r in scored if r["result"] == "TARGET"]
    stops = [r for r in scored if r["result"] == "STOP"]
    timeouts = [r for r in scored if r["result"] == "TIMEOUT"]
    
    print("\n" + "=" * 80)
    print(f"  SIGNAL SCORECARD  —  {len(scored)} trades  |  {leverage}x leverage")
    print(f"  TP: {tp_pct}% ({tp_pct*leverage}% at {leverage}x)  "
          f"SL: {sl_pct}% ({sl_pct*leverage}% at {leverage}x)  "
          f"Window: {forward} candles")
    print("=" * 80)
    
    # individual results
    print(f"\n  {'Symbol':<16} {'TF':<4} {'Dir':<6} {'Entry':>10} "
          f"{'Result':<8} {'Bar':>4} {'Move%':>7} {'@{lev}x':>8} {'Peak%':>7} {'End%':>7}"
          .format(lev=leverage))
    print("  " + "─" * 76)
    
    for r in scored:
        tag = "✅" if r["result"] == "TARGET" else ("❌" if r["result"] == "STOP" else "⏱️")
        print(f"  {r['symbol']:<16} {r['tf']:<4} {r['direction']:<6} "
              f"{r['entry']:>10.6g} {tag} {r['result']:<6} "
              f"{r.get('exit_bar',''):>4} {r['net_pct']:>+7.2f}% "
              f"{r['lev_return_pct']:>+7.1f}% {r['peak_pct']:>+7.2f}% "
              f"{r['end_pct']:>+7.2f}%")
    
    # summary
    wins = len(targets)
    losses = len(stops)
    total = len(scored)
    win_rate = wins / total * 100
    returns = [r["lev_return_pct"] for r in scored]
    avg_return = sum(returns) / len(returns)
    
    # compound return
    equity = 1.0
    for r in returns:
        equity *= (1 + r / 100)
    compound = (equity - 1) * 100
    
    print("\n  " + "─" * 76)
    print(f"  SUMMARY")
    print(f"  Trades:     {total}  ({wins} targets, {losses} stops, {len(timeouts)} timeouts)")
    print(f"  Win rate:   {win_rate:.1f}%")
    print(f"  Avg return: {avg_return:+.1f}% per trade (at {leverage}x)")
    print(f"  Fixed-cap:  {sum(returns):+.1f}% (same $ per trade, in parallel — sum of returns)")
    print(f"  Compound:   {compound:+.1f}% (full balance each trade, in parallel)")
    
    if wins > 0:
        avg_win = sum(r["lev_return_pct"] for r in targets) / wins
        print(f"  Avg win:    {avg_win:+.1f}%")
    if losses > 0:
        avg_loss = sum(r["lev_return_pct"] for r in stops) / losses
        print(f"  Avg loss:   {avg_loss:+.1f}%")
    
    # sequential: one trade at a time, in time order
    ordered = sorted(scored, key=lambda t: t["closed_ms"])
    taken = []; skipped_seq = 0
    free_at_ms = 0
    for t in ordered:
        if t["closed_ms"] < free_at_ms:
            skipped_seq += 1
            continue
        taken.append(t)
        tf_dur = TF_MS.get(t["tf"], 60*60*1000)
        exit_bar = t.get("exit_bar") or forward
        free_at_ms = t["closed_ms"] + exit_bar * tf_dur
    if taken:
        seq_rets = [t["lev_return_pct"] for t in taken]
        seq_wins = sum(1 for t in taken if t["result"] == "TARGET")
        eq = 1.0
        for r in seq_rets: eq *= (1 + r/100)
        seq_compound = (eq - 1) * 100
        print(f"\n  SEQUENTIAL (one trade at a time, in order):")
        print(f"    Taken:      {len(taken)} of {total}  ({skipped_seq} skipped, already in trade)")
        print(f"    Win rate:   {seq_wins/len(taken)*100:.1f}%")
        print(f"    Fixed-cap:  {sum(seq_rets):+.1f}%")
        print(f"    Compound:   {seq_compound:+.1f}%")
    
    # by timeframe
    print(f"\n  BY TIMEFRAME:")
    for tf in ("15m", "1h", "4h", "1d"):
        tf_results = [r for r in scored if r["tf"] == tf]
        if not tf_results:
            continue
        tf_wins = sum(1 for r in tf_results if r["result"] == "TARGET")
        tf_avg = sum(r["lev_return_pct"] for r in tf_results) / len(tf_results)
        print(f"    {tf:<4}  {len(tf_results):>3} trades  "
              f"win {tf_wins/len(tf_results)*100:>5.1f}%  avg {tf_avg:>+7.1f}%")
    
    # by direction
    print(f"\n  BY DIRECTION:")
    for d in ("LONG", "SHORT"):
        d_results = [r for r in scored if r["direction"] == d]
        if not d_results:
            continue
        d_wins = sum(1 for r in d_results if r["result"] == "TARGET")
        d_avg = sum(r["lev_return_pct"] for r in d_results) / len(d_results)
        print(f"    {d:<6}  {len(d_results):>3} trades  "
              f"win {d_wins/len(d_results)*100:>5.1f}%  avg {d_avg:>+7.1f}%")
    
    # by stage
    print(f"\n  BY STAGE:")
    for s in ("PRE-TOUCH", "FRESH CROSS"):
        s_results = [r for r in scored if r["stage"] == s]
        if not s_results:
            continue
        s_wins = sum(1 for r in s_results if r["result"] == "TARGET")
        s_avg = sum(r["lev_return_pct"] for r in s_results) / len(s_results)
        print(f"    {s:<12}  {len(s_results):>3} trades  "
              f"win {s_wins/len(s_results)*100:>5.1f}%  avg {s_avg:>+7.1f}%")
    
    if errors:
        print(f"\n  {len(errors)} signal(s) couldn't be scored (fetch error / no data)")
    
    print("\n" + "=" * 80)
    print(f"  peak% = best the price reached in your direction (the move's potential)")
    print(f"  end%  = where price sat after {forward} candles (how much it held)")
    print(f"  These are REAL forward outcomes on REAL price data — not a backtest.")
    print("=" * 80)


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    # parse --flag value pairs properly
    argv = sys.argv[1:]
    flags = {}
    positional = []
    i = 0
    while i < len(argv):
        if argv[i] in ("--leverage", "--tp", "--sl", "--forward") and i + 1 < len(argv):
            flags[argv[i]] = argv[i + 1]
            i += 2
        elif argv[i].startswith("--"):
            i += 1
        else:
            positional.append(argv[i])
            i += 1
    
    leverage = int(flags.get("--leverage", LEVERAGE))
    tp = float(flags.get("--tp", TP_PCT))
    sl = float(flags.get("--sl", SL_PCT))
    forward = int(flags.get("--forward", FORWARD_CANDLES))
    
    filename = positional[0] if positional else "signals.txt"
    
    try:
        with open(filename, "r", encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        print(f"File not found: {filename}")
        print(f"Create it by pasting your Telegram alerts into a text file called '{filename}'")
        return
    
    signals = parse_alerts(text)
    if not signals:
        print("No signals found in the file. Make sure you pasted the full Telegram messages.")
        return
    
    print(f"Found {len(signals)} signals in {filename}")
    print(f"Fetching forward price data for each...\n")
    
    results = []
    skipped = 0
    # track when each symbol's current trade exits (by closed_ms)
    # so we don't count a second signal while still in the first trade
    symbol_free_at = {}  # symbol -> ms timestamp when current trade closes
    
    for i, sig in enumerate(signals):
        key = sig["symbol"]
        # skip if we'd still be in a trade on this symbol
        if key in symbol_free_at and sig["closed_ms"] <= symbol_free_at[key]:
            print(f"  [{i+1}/{len(signals)}] {sig['symbol']} [{sig['tf']}] "
                  f"{sig['direction']} @ {sig['entry']:.6g}  ⏭️ SKIPPED (already in trade)")
            skipped += 1
            continue
        
        print(f"  [{i+1}/{len(signals)}] {sig['symbol']} [{sig['tf']}] "
              f"{sig['direction']} @ {sig['entry']:.6g}", end="", flush=True)
        r = score_signal(sig, leverage, tp, sl, FEE_PCT, forward)
        
        # set cooldown: this symbol is occupied until the trade exits
        if r.get("exit_bar") and r["result"] not in ("FETCH_ERROR", "NO_DATA"):
            tf_dur = TF_MS.get(sig["tf"], 60*60*1000)
            symbol_free_at[key] = sig["closed_ms"] + r["exit_bar"] * tf_dur
        
        if r["result"] == "TARGET":
            print(f"  ✅ +{r['lev_return_pct']:.1f}%")
        elif r["result"] == "STOP":
            print(f"  ❌ {r['lev_return_pct']:.1f}%")
        elif r["result"] == "TIMEOUT":
            print(f"  ⏱️  {r['lev_return_pct']:+.1f}%")
        else:
            print(f"  ⚠️  {r['detail']}")
        results.append(r)
        time.sleep(REQUEST_DELAY)
    
    if skipped:
        print(f"\n  ({skipped} duplicate signals skipped — already in trade on that coin)")
    
    print_report(results, leverage, tp, sl, forward)


if __name__ == "__main__":
    main()