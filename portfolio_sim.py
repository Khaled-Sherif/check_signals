#!/usr/bin/env python3
"""
Portfolio Simulator — Multi-Position Sizing
============================================
Simulates real trading: each trade takes a fixed % of your CURRENT capital.
Multiple positions can be open at once (up to a max cap).
Tracks starting balance -> ending balance through the whole signal list.

Pure Python stdlib -- NO pip installs.

Usage:
    python portfolio_sim.py --size 25 --max-positions 4 --starting 1000 --leverage 4 --tp 2.5 --sl 4
    python portfolio_sim.py --size 25   # 25% per trade, defaults for the rest
    python portfolio_sim.py --size 10 --max-positions 10   # smaller sizing, more parallel
"""

import sys, json, time, re
from urllib.request import urlopen, Request
from urllib.parse import urlencode
from datetime import datetime, timezone

BINANCE_BASE    = "https://fapi.binance.com"
DEF_STARTING    = 1000
DEF_SIZE_PCT    = 25
DEF_MAX_POS     = 4
DEF_LEVERAGE    = 4
DEF_TP          = 2.5
DEF_SL          = 4.0
DEF_FORWARD     = 24
FEE_PCT         = 0.04
REQUEST_DELAY   = 0.15
TF_MS = {"15m": 15*60*1000, "1h": 60*60*1000, "4h": 4*60*60*1000, "1d": 24*60*60*1000}


def http_get(url, params=None):
    if params: url = url + "?" + urlencode(params)
    req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def parse_alerts(text):
    signals = []
    blocks = re.split(r'\[[\d/]+\s[\d:]+\s[AP]M\]', text)
    for block in blocks:
        if not block.strip(): continue
        if 'UP' in block and 'DOWN' not in block: direction = 'LONG'
        elif 'DOWN' in block: direction = 'SHORT'
        else: continue
        sym_match = re.search(r'(UP|DOWN)\s+(\w+USDT)', block)
        if not sym_match: continue
        symbol = sym_match.group(2)
        tf_match = re.search(r'\[(15m|1h|4h|1d)\]', block)
        if not tf_match: continue
        tf = tf_match.group(1)
        price_match = re.search(r'Price:\s*([\d.]+)', block)
        if not price_match: continue
        entry = float(price_match.group(1))
        closed_match = re.search(r'Closed:\s*([\d-]+\s[\d:]+)', block)
        if not closed_match: continue
        try:
            closed_dt = datetime.strptime(closed_match.group(1), "%Y-%m-%d %H:%M")
            closed_dt = closed_dt.replace(tzinfo=timezone.utc)
            closed_ms = int(closed_dt.timestamp() * 1000)
        except Exception:
            continue
        stage = "PRE-TOUCH" if "PRE-TOUCH" in block else "FRESH CROSS"
        signals.append(dict(symbol=symbol, tf=tf, direction=direction,
                             stage=stage, entry=entry, closed_ms=closed_ms))
    # dedupe duplicate pastes
    seen = set(); out = []
    for s in signals:
        key = (s["symbol"], s["tf"], s["entry"], s["closed_ms"])
        if key in seen: continue
        seen.add(key); out.append(s)
    return out


def score(sig, leverage, tp_pct, sl_pct, forward):
    dur = TF_MS.get(sig["tf"], 60*60*1000)
    start = sig["closed_ms"] + dur
    try:
        raw = http_get(f"{BINANCE_BASE}/fapi/v1/klines",
                       {"symbol": sig["symbol"], "interval": sig["tf"],
                        "startTime": start, "limit": forward})
    except Exception:
        return None
    if not raw: return None
    highs = [float(k[2]) for k in raw]
    lows  = [float(k[3]) for k in raw]
    closes = [float(k[4]) for k in raw]

    entry = sig["entry"]
    is_long = sig["direction"] == "LONG"
    tp = entry * (1 + tp_pct/100) if is_long else entry * (1 - tp_pct/100)
    sl = entry * (1 - sl_pct/100) if is_long else entry * (1 + sl_pct/100)

    result = None; exit_p = closes[-1]; exit_bar = len(closes)
    for i in range(len(highs)):
        hit_sl = (lows[i] <= sl) if is_long else (highs[i] >= sl)
        hit_tp = (highs[i] >= tp) if is_long else (lows[i] <= tp)
        if hit_sl:
            exit_p = sl; result = "STOP"; exit_bar = i + 1; break
        if hit_tp:
            exit_p = tp; result = "TARGET"; exit_bar = i + 1; break
    if result is None: result = "TIMEOUT"

    raw_move = (exit_p - entry) / entry * 100 if is_long else (entry - exit_p) / entry * 100
    net_move = raw_move - 2 * FEE_PCT
    exit_ms = sig["closed_ms"] + exit_bar * dur
    return dict(sig=sig, result=result, exit_bar=exit_bar,
                exit_ms=exit_ms, price_move_pct=net_move,
                lev_return_pct=net_move * leverage)


def simulate(signals, starting, size_pct, max_positions, leverage, tp_pct, sl_pct, forward):
    print("Fetching forward price data for each signal...\n")
    trades = []
    for i, s in enumerate(signals):
        print(f"  [{i+1}/{len(signals)}] {s['symbol']:<14} {s['tf']:<4} {s['direction']:<6} "
              f"@ {s['entry']:.6g}", end="", flush=True)
        t = score(s, leverage, tp_pct, sl_pct, forward)
        if t is None:
            print("  fetch failed"); time.sleep(REQUEST_DELAY); continue
        icon = "TARGET " if t["result"] == "TARGET" else ("STOP   " if t["result"] == "STOP" else "TIMEOUT")
        print(f"  {icon} {t['lev_return_pct']:+.1f}% (bar {t['exit_bar']})")
        trades.append(t)
        time.sleep(REQUEST_DELAY)

    trades.sort(key=lambda t: t["sig"]["closed_ms"])

    capital = starting
    open_positions = []
    events = []
    stats = dict(taken=0, skipped_maxpos=0, skipped_samecoin=0)

    for t in trades:
        entry_ms = t["sig"]["closed_ms"]
        # close positions that exited before this entry
        while open_positions:
            earliest = min(open_positions, key=lambda x: x["exit_ms"])
            if earliest["exit_ms"] > entry_ms: break
            open_positions.remove(earliest)
            pnl = earliest["alloc"] * earliest["trade"]["lev_return_pct"] / 100
            capital += earliest["alloc"] + pnl
            events.append((earliest["exit_ms"], "close", earliest["trade"],
                            earliest["alloc"], pnl, capital))

        key = (t["sig"]["symbol"], t["sig"]["tf"])
        if any(p["key"] == key for p in open_positions):
            stats["skipped_samecoin"] += 1; continue
        if len(open_positions) >= max_positions:
            stats["skipped_maxpos"] += 1; continue

        alloc = capital * size_pct / 100
        capital -= alloc
        open_positions.append(dict(trade=t, alloc=alloc,
                                    exit_ms=t["exit_ms"], key=key))
        events.append((entry_ms, "open", t, alloc, 0, capital))
        stats["taken"] += 1

    for p in sorted(open_positions, key=lambda x: x["exit_ms"]):
        pnl = p["alloc"] * p["trade"]["lev_return_pct"] / 100
        capital += p["alloc"] + pnl
        events.append((p["exit_ms"], "close", p["trade"], p["alloc"], pnl, capital))

    return capital, events, stats, trades


def print_report(final, starting, events, stats, trades, leverage, tp, sl,
                 size_pct, max_pos, forward):
    print("\n" + "="*84)
    print(f"  PORTFOLIO SIMULATION")
    print(f"  ${starting:,.0f} starting -> {size_pct}% per trade, up to {max_pos} positions")
    print(f"  {leverage}x leverage, TP {tp}%, SL {sl}%, window {forward} candles")
    print("="*84)

    closes = [e for e in events if e[1] == "close"]
    print(f"\n  Signals seen:        {len(trades)}")
    print(f"  Trades taken:        {stats['taken']}")
    print(f"  Skipped (max pos):   {stats['skipped_maxpos']}")
    print(f"  Skipped (same coin): {stats['skipped_samecoin']}")

    if closes:
        wins = sum(1 for e in closes if e[4] > 0)
        wr = wins / len(closes) * 100
        total_pnl = sum(e[4] for e in closes)
        print(f"\n  Trades closed:       {len(closes)}")
        print(f"  Win rate:            {wr:.1f}%")
        print(f"  Total P&L:           ${total_pnl:+,.2f}")

    print(f"\n  Starting capital:    ${starting:,.2f}")
    print(f"  Ending capital:      ${final:,.2f}")
    print(f"  Total return:        {(final/starting - 1)*100:+.1f}%")

    if closes:
        cap_series = [starting] + [e[5] for e in events]
        peak = max(cap_series); trough = min(cap_series)
        max_dd = 0; running_peak = starting
        for c in cap_series:
            if c > running_peak: running_peak = c
            dd = (running_peak - c) / running_peak * 100
            if dd > max_dd: max_dd = dd
        print(f"  Peak capital:        ${peak:,.2f}")
        print(f"  Lowest capital:      ${trough:,.2f}")
        print(f"  Max drawdown:        {max_dd:.1f}%")

    print(f"\n  BY TIMEFRAME (closed trades):")
    print(f"    {'TF':<6} {'Trades':>7} {'Win%':>7} {'Total P&L':>12}")
    print("    " + "-"*38)
    for tf in ("15m","1h","4h","1d"):
        sub = [e for e in events if e[1]=="close" and e[2]["sig"]["tf"]==tf]
        if not sub: continue
        w = sum(1 for e in sub if e[4] > 0)
        pnl = sum(e[4] for e in sub)
        print(f"    {tf:<6} {len(sub):>7} {w/len(sub)*100:>6.1f}% ${pnl:>+10.2f}")

    print(f"\n  BY DIRECTION (closed trades):")
    print(f"    {'Dir':<8} {'Trades':>7} {'Win%':>7} {'Total P&L':>12}")
    print("    " + "-"*38)
    for d in ("LONG","SHORT"):
        sub = [e for e in events if e[1]=="close" and e[2]["sig"]["direction"]==d]
        if not sub: continue
        w = sum(1 for e in sub if e[4] > 0)
        pnl = sum(e[4] for e in sub)
        print(f"    {d:<8} {len(sub):>7} {w/len(sub)*100:>6.1f}% ${pnl:>+10.2f}")

    print("\n" + "="*84)


def main():
    argv = sys.argv[1:]; flags = {}; positional = []; i = 0
    while i < len(argv):
        if argv[i] in ("--size","--max-positions","--starting","--leverage",
                        "--tp","--sl","--forward") and i+1 < len(argv):
            flags[argv[i]] = argv[i+1]; i += 2
        elif argv[i].startswith("--"):
            i += 1
        else:
            positional.append(argv[i]); i += 1

    size_pct    = float(flags.get("--size", DEF_SIZE_PCT))
    max_pos     = int(flags.get("--max-positions", DEF_MAX_POS))
    starting    = float(flags.get("--starting", DEF_STARTING))
    leverage    = int(flags.get("--leverage", DEF_LEVERAGE))
    tp          = float(flags.get("--tp", DEF_TP))
    sl          = float(flags.get("--sl", DEF_SL))
    forward     = int(flags.get("--forward", DEF_FORWARD))
    filename    = positional[0] if positional else "signals.txt"

    try:
        with open(filename, "r", encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        print(f"File not found: {filename}"); return

    signals = parse_alerts(text)
    print(f"Loaded {len(signals)} unique signals from {filename}")
    print(f"Simulating: ${starting:,.0f} start, {size_pct}% per trade, "
          f"max {max_pos} positions, {leverage}x, TP {tp}%, SL {sl}%\n")

    final, events, stats, trades = simulate(signals, starting, size_pct, max_pos,
                                             leverage, tp, sl, forward)
    print_report(final, starting, events, stats, trades, leverage, tp, sl,
                 size_pct, max_pos, forward)


if __name__ == "__main__":
    main()
