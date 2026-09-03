#!/usr/bin/env python3
"""
Portfolio Simulator — Multi-Position Sizing
============================================
Simulates real trading: each trade takes a fixed % of your CURRENT capital.
Multiple positions can be open at once (up to a max cap).
Tracks starting balance -> ending balance through the whole signal list.

Trade logic:
- Entry uses the alert candle only when EMA7/EMA25 are aligned in the signal
  direction and price is slightly beyond EMA50.
- Optional take-profit exits first when configured.
- Reverse EMA exit is the fallback/secondary exit:
    LONG  -> EMA25 crosses below EMA50
    SHORT -> EMA25 crosses above EMA50
- If neither exit happens, the trade is marked to market at the end of the
  available Binance history fetched for that signal.

Pure Python stdlib -- NO pip installs.

Usage:
    python portfolio_sim.py --size 25 --max-positions 4 --starting 1000 --leverage 4 --tp 2.5
    python portfolio_sim.py --size 25              # omit --tp to disable take-profit exits
    python portfolio_sim.py --size 10 --max-positions 10 --tp 1.5
"""

import json
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BINANCE_BASE = "https://fapi.binance.com"
DEF_STARTING = 1000
DEF_SIZE_PCT = 25
DEF_MAX_POS = 4
DEF_LEVERAGE = 4
DEF_ENTRY_BUFFER_PCT = 0.10
FETCH_LIMIT = 1000
FEE_PCT = 0.04
REQUEST_DELAY = 0.15
NUMBER_RE = r"[+-]?\d+(?:\.\d+)?"
TF_MS = {"15m": 15 * 60 * 1000, "1h": 60 * 60 * 1000, "4h": 4 * 60 * 60 * 1000, "1d": 24 * 60 * 60 * 1000}


def http_get(url, params=None):
    if params:
        url = url + "?" + urlencode(params)
    req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def parse_alerts(text):
    signals = []
    blocks = re.split(r"\[[\d/]+\s[\d:]+\s[AP]M\]", text)
    for block in blocks:
        if not block.strip():
            continue

        if "UP" in block and "DOWN" not in block:
            direction = "LONG"
        elif "DOWN" in block:
            direction = "SHORT"
        else:
            continue

        sym_match = re.search(r"(UP|DOWN)\s+(\w+USDT)", block)
        tf_match = re.search(r"\[(15m|1h|4h|1d)\]", block)
        price_match = re.search(rf"Price:\s*({NUMBER_RE})", block)
        ema_match = re.search(rf"EMA7=({NUMBER_RE})\s+EMA25=({NUMBER_RE})\s+EMA50=({NUMBER_RE})", block)
        closed_match = re.search(r"Closed:\s*([\d-]+\s[\d:]+)", block)
        if not (sym_match and tf_match and price_match and closed_match):
            continue

        try:
            closed_dt = datetime.strptime(closed_match.group(1), "%Y-%m-%d %H:%M")
            closed_dt = closed_dt.replace(tzinfo=timezone.utc)
            closed_ms = int(closed_dt.timestamp() * 1000)
        except Exception:
            continue

        ema7 = float(ema_match.group(1)) if ema_match else None
        ema25 = float(ema_match.group(2)) if ema_match else None
        ema50 = float(ema_match.group(3)) if ema_match else None
        stage = "PRE-TOUCH" if "PRE-TOUCH" in block else "FRESH CROSS"
        signals.append(
            dict(
                symbol=sym_match.group(2),
                tf=tf_match.group(1),
                direction=direction,
                stage=stage,
                entry=float(price_match.group(1)),
                ema7=ema7,
                ema25=ema25,
                ema50=ema50,
                closed_ms=closed_ms,
            )
        )

    seen = set()
    out = []
    for s in signals:
        key = (s["symbol"], s["tf"], s["entry"], s["closed_ms"])
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


def ema_step(prev_ema, value, period):
    k = 2 / (period + 1)
    return value * k + prev_ema * (1 - k)


def entry_filter(sig, buffer_pct=DEF_ENTRY_BUFFER_PCT):
    price_buffer = buffer_pct / 100.0
    if sig["ema7"] is None or sig["ema25"] is None or sig["ema50"] is None:
        return False, "missing EMA values in signal"
    if sig["direction"] == "LONG":
        if sig["ema7"] <= sig["ema25"]:
            return False, "EMA7 not above EMA25"
        if sig["entry"] <= sig["ema50"] * (1 + price_buffer):
            return False, "price not above EMA50 buffer"
    else:
        if sig["ema7"] >= sig["ema25"]:
            return False, "EMA7 not below EMA25"
        if sig["entry"] >= sig["ema50"] * (1 - price_buffer):
            return False, "price not below EMA50 buffer"
    return True, ""


def fetch_forward_klines(sig):
    dur = TF_MS.get(sig["tf"], 60 * 60 * 1000)
    start = sig["closed_ms"] + dur
    candles = []

    while True:
        batch = http_get(
            f"{BINANCE_BASE}/fapi/v1/klines",
            {"symbol": sig["symbol"], "interval": sig["tf"], "startTime": start, "limit": FETCH_LIMIT},
        )
        if not batch:
            break

        candles.extend(batch)
        if len(batch) < FETCH_LIMIT:
            break

        next_start = int(batch[-1][6]) + 1 if len(batch[-1]) > 6 else int(batch[-1][0]) + dur
        if next_start <= start:
            break
        start = next_start
        time.sleep(REQUEST_DELAY)

    return candles


def evaluate_trade(sig, leverage, tp_pct, candles):
    dur = TF_MS.get(sig["tf"], 60 * 60 * 1000)
    is_long = sig["direction"] == "LONG"
    entry = sig["entry"]
    prev_ema25 = sig["ema25"]
    prev_ema50 = sig["ema50"]
    tp_price = None
    if tp_pct is not None and tp_pct > 0:
        tp_price = entry * (1 + tp_pct / 100.0) if is_long else entry * (1 - tp_pct / 100.0)

    exit_price = entry
    exit_bar = 0
    result = "OPEN_END"

    for exit_bar, candle in enumerate(candles, start=1):
        high = float(candle[2])
        low = float(candle[3])
        close = float(candle[4])
        ema25_now = ema_step(prev_ema25, close, 25)
        ema50_now = ema_step(prev_ema50, close, 50)

        if tp_price is not None:
            hit_tp = high >= tp_price if is_long else low <= tp_price
            if hit_tp:
                exit_price = tp_price
                result = "TP"
                break

        reverse_cross = prev_ema25 > prev_ema50 and ema25_now <= ema50_now
        if not is_long:
            reverse_cross = prev_ema25 < prev_ema50 and ema25_now >= ema50_now
        if reverse_cross:
            exit_price = close
            result = "EMA_REVERSAL"
            break

        prev_ema25 = ema25_now
        prev_ema50 = ema50_now
        exit_price = close

    raw_move = (exit_price - entry) / entry * 100 if is_long else (entry - exit_price) / entry * 100
    net_move = raw_move - 2 * FEE_PCT
    exit_ms = sig["closed_ms"] + exit_bar * dur

    return dict(
        sig=sig,
        result=result,
        exit_bar=exit_bar,
        exit_ms=exit_ms,
        exit_price=exit_price,
        price_move_pct=net_move,
        lev_return_pct=net_move * leverage,
    )


def score(sig, leverage, tp_pct):
    ok, reason = entry_filter(sig)
    if not ok:
        return dict(sig=sig, result="ENTRY_FILTER", detail=reason)

    try:
        candles = fetch_forward_klines(sig)
    except Exception as exc:
        return dict(sig=sig, result="FETCH_ERROR", detail=str(exc)[:80])
    if not candles:
        return dict(sig=sig, result="NO_DATA", detail="no forward candles available")

    return evaluate_trade(sig, leverage, tp_pct, candles)


def simulate(signals, starting, size_pct, max_positions, leverage, tp_pct):
    print("Fetching forward price data for each signal...\n")
    trades = []
    stats = dict(taken=0, skipped_maxpos=0, skipped_samecoin=0, skipped_entry=0, fetch_failed=0, no_data=0)

    for i, sig in enumerate(signals):
        print(
            f"  [{i + 1}/{len(signals)}] {sig['symbol']:<14} {sig['tf']:<4} {sig['direction']:<6} "
            f"@ {sig['entry']:.6g}",
            end="",
            flush=True,
        )
        trade = score(sig, leverage, tp_pct)
        if trade["result"] == "ENTRY_FILTER":
            print(f"  SKIP    {trade['detail']}")
            stats["skipped_entry"] += 1
            continue
        if trade["result"] == "FETCH_ERROR":
            print(f"  ERROR   {trade['detail']}")
            stats["fetch_failed"] += 1
            time.sleep(REQUEST_DELAY)
            continue
        if trade["result"] == "NO_DATA":
            print(f"  NO_DATA {trade['detail']}")
            stats["no_data"] += 1
            time.sleep(REQUEST_DELAY)
            continue

        label = {"TP": "TP      ", "EMA_REVERSAL": "EMA_EXIT", "OPEN_END": "OPEN_END"}[trade["result"]]
        bar_info = trade["exit_bar"] if trade["exit_bar"] else "end"
        print(f"  {label} {trade['lev_return_pct']:+.1f}% (bar {bar_info})")
        trades.append(trade)
        time.sleep(REQUEST_DELAY)

    trades.sort(key=lambda t: t["sig"]["closed_ms"])

    capital = starting
    open_positions = []
    events = []

    for trade in trades:
        entry_ms = trade["sig"]["closed_ms"]

        while open_positions:
            earliest = min(open_positions, key=lambda x: x["exit_ms"])
            if earliest["exit_ms"] > entry_ms:
                break
            open_positions.remove(earliest)
            pnl = earliest["alloc"] * earliest["trade"]["lev_return_pct"] / 100
            capital += earliest["alloc"] + pnl
            events.append((earliest["exit_ms"], "close", earliest["trade"], earliest["alloc"], pnl, capital))

        key = (trade["sig"]["symbol"], trade["sig"]["tf"])
        if any(position["key"] == key for position in open_positions):
            stats["skipped_samecoin"] += 1
            continue
        if len(open_positions) >= max_positions:
            stats["skipped_maxpos"] += 1
            continue

        alloc = capital * size_pct / 100
        capital -= alloc
        open_positions.append(dict(trade=trade, alloc=alloc, exit_ms=trade["exit_ms"], key=key))
        events.append((entry_ms, "open", trade, alloc, 0, capital))
        stats["taken"] += 1

    for position in sorted(open_positions, key=lambda x: x["exit_ms"]):
        pnl = position["alloc"] * position["trade"]["lev_return_pct"] / 100
        capital += position["alloc"] + pnl
        events.append((position["exit_ms"], "close", position["trade"], position["alloc"], pnl, capital))

    return capital, events, stats, trades


def print_report(final, starting, events, stats, trades, leverage, size_pct, max_pos, tp_pct, signal_count):
    print("\n" + "=" * 84)
    print("  PORTFOLIO SIMULATION")
    print(f"  ${starting:,.0f} starting -> {size_pct}% per trade, up to {max_pos} positions")
    tp_label = f"TP {tp_pct}%" if tp_pct is not None and tp_pct > 0 else "TP disabled"
    print(
        f"  {leverage}x leverage, EMA7/EMA25 entry with {DEF_ENTRY_BUFFER_PCT:.2f}% EMA50 buffer, "
        f"{tp_label}, reverse EMA25/EMA50 exit"
    )
    print("=" * 84)

    closes = [event for event in events if event[1] == "close"]
    print(f"\n  Signals parsed:      {signal_count}")
    print(f"  Entry-filtered:      {stats['skipped_entry']}")
    print(f"  Fetch failed:        {stats['fetch_failed']}")
    print(f"  No forward data:     {stats['no_data']}")
    print(f"  Trades scored:       {len(trades)}")
    print(f"  Trades taken:        {stats['taken']}")
    print(f"  Skipped (max pos):   {stats['skipped_maxpos']}")
    print(f"  Skipped (same coin): {stats['skipped_samecoin']}")

    if closes:
        wins = sum(1 for event in closes if event[4] > 0)
        win_rate = wins / len(closes) * 100
        total_pnl = sum(event[4] for event in closes)
        tp_hits = sum(1 for event in closes if event[2]["result"] == "TP")
        ema_exits = sum(1 for event in closes if event[2]["result"] == "EMA_REVERSAL")
        open_ends = sum(1 for event in closes if event[2]["result"] == "OPEN_END")
        print(f"\n  Trades closed:       {len(closes)}")
        print(f"  Win rate:            {win_rate:.1f}%")
        print(f"  Total P&L:           ${total_pnl:+,.2f}")
        print(f"  Exit mix:            {tp_hits} TP / {ema_exits} EMA reversal / {open_ends} end-of-data")

    print(f"\n  Starting capital:    ${starting:,.2f}")
    print(f"  Ending capital:      ${final:,.2f}")
    print(f"  Total return:        {(final / starting - 1) * 100:+.1f}%")

    if closes:
        cap_series = [starting] + [event[5] for event in events]
        peak = max(cap_series)
        trough = min(cap_series)
        max_dd = 0
        running_peak = starting
        for capital_point in cap_series:
            if capital_point > running_peak:
                running_peak = capital_point
            drawdown = (running_peak - capital_point) / running_peak * 100
            if drawdown > max_dd:
                max_dd = drawdown
        print(f"  Peak capital:        ${peak:,.2f}")
        print(f"  Lowest capital:      ${trough:,.2f}")
        print(f"  Max drawdown:        {max_dd:.1f}%")

    print("\n  BY TIMEFRAME (closed trades):")
    print(f"    {'TF':<6} {'Trades':>7} {'Win%':>7} {'Total P&L':>12}")
    print("    " + "-" * 38)
    for tf in ("15m", "1h", "4h", "1d"):
        sub = [event for event in events if event[1] == "close" and event[2]["sig"]["tf"] == tf]
        if not sub:
            continue
        wins = sum(1 for event in sub if event[4] > 0)
        pnl = sum(event[4] for event in sub)
        print(f"    {tf:<6} {len(sub):>7} {wins / len(sub) * 100:>6.1f}% ${pnl:>+10.2f}")

    print("\n  BY DIRECTION (closed trades):")
    print(f"    {'Dir':<8} {'Trades':>7} {'Win%':>7} {'Total P&L':>12}")
    print("    " + "-" * 38)
    for direction in ("LONG", "SHORT"):
        sub = [event for event in events if event[1] == "close" and event[2]["sig"]["direction"] == direction]
        if not sub:
            continue
        wins = sum(1 for event in sub if event[4] > 0)
        pnl = sum(event[4] for event in sub)
        print(f"    {direction:<8} {len(sub):>7} {wins / len(sub) * 100:>6.1f}% ${pnl:>+10.2f}")

    print("\n" + "=" * 84)


def main():
    argv = sys.argv[1:]
    flags = {}
    positional = []
    i = 0

    while i < len(argv):
        if argv[i] in ("--size", "--max-positions", "--starting", "--leverage", "--tp") and i + 1 < len(argv):
            flags[argv[i]] = argv[i + 1]
            i += 2
        elif argv[i].startswith("--"):
            i += 1
        else:
            positional.append(argv[i])
            i += 1

    size_pct = float(flags.get("--size", DEF_SIZE_PCT))
    max_pos = int(flags.get("--max-positions", DEF_MAX_POS))
    starting = float(flags.get("--starting", DEF_STARTING))
    leverage = int(flags.get("--leverage", DEF_LEVERAGE))
    tp_pct = float(flags["--tp"]) if "--tp" in flags else None
    filename = positional[0] if positional else "signals.txt"

    try:
        with open(filename, "r", encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        print(f"File not found: {filename}")
        return

    signals = parse_alerts(text)
    print(f"Loaded {len(signals)} unique signals from {filename}")
    tp_label = f"TP {tp_pct}%" if tp_pct is not None and tp_pct > 0 else "TP disabled"
    print(
        f"Simulating: ${starting:,.0f} start, {size_pct}% per trade, "
        f"max {max_pos} positions, {leverage}x, {tp_label}, unlimited forward scan\n"
    )

    final, events, stats, trades = simulate(signals, starting, size_pct, max_pos, leverage, tp_pct)
    print_report(final, starting, events, stats, trades, leverage, size_pct, max_pos, tp_pct, len(signals))


if __name__ == "__main__":
    main()
