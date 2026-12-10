#!/usr/bin/env python3
"""trade.py - trade log. log/trades.csv is the source of truth; everything else is derived from it and from price data.

  python3 trade.py 2026-11-30 IAU 77.34                      open (daily pot A by default): prints the trade id and the stop to set
  python3 trade.py 2026-12-01 IBIT 41.10 --pot B             open in the monthly pot (no stop)
  python3 trade.py A-0009 2026-12-04 74.80                   close: P&L, days held, exit reason inferred (override with --reason)
  python3 trade.py trim B-0003 2026-12-01 44.10 --frac 0.42  sell part of an open position (or --shares N)
  python3 trade.py list                                      open positions, closed trades, realized P&L per pot
  python3 trade.py refresh                                   fill ATR / model open from Yahoo for rows that lack them (needs internet)
  python3 trade.py import SHEET.csv                          one-time migration of the old Google Sheet export

Dates: 2026-11-30, 11/30/2026, 11/30/26 or 'today'.  Options: --dollars N / --shares N (position size), --atr X (use your scan's ATR instead of fetching it),
--note TEXT, --file PATH (default log/trades.csv), --csv-dir DIR (read SYMBOL.csv Date,Open,High,Low,Close instead of Yahoo), --offline (never fetch prices).
Pots: A = daily line breakout (stop-market 1.5 ATR below the fill), B = monthly 10-month rule (no stop), X = pre-system / discretionary (kept in the log, left out of the backtest comparison).
"""
import argparse, csv, os, re, sys
import numpy as np, pandas as pd

POT = {"A": 5000.0, "B": 5000.0, "X": 5000.0}      # paper pot size per pot (P&L % of pot is measured against this)
STAKE = {"A": 1650.0, "B": 1000.0, "X": 1000.0}    # default dollars per entry (A: 33% of $5k as you have been entering, B: 20%)
STOP_ATR, MAX_OPEN_A = 1.5, 3
YAHOO = {"BTC": "BTC-USD"}
COLS = ["trade_id", "parent", "pot", "symbol", "status", "entry_date", "entry_px", "exit_date", "exit_px", "dollars", "shares", "exit_reason",
        "atr_entry", "atr_model", "stop_px", "risk_pct", "model_entry_open", "entry_slip_bps", "exit_vs_stop_pct",
        "ret_pct", "pnl_usd", "pnl_pct_pot", "days_held", "signal", "touches", "pokes", "label", "timeframe", "notes"]
DATE_RE, ID_RE = re.compile(r"^(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}/\d{2,4}|today)$", re.I), re.compile(r"^[ABX]-\d+$", re.I)


def fnum(x):
    if x is None: return None
    s = str(x).strip().replace("$", "").replace(",", "").replace("%", "")
    if s in ("", "NA", "nan", "None", "-"): return None
    try: return float(s)
    except ValueError: return None


def rnd(x, k):
    return "" if x is None or (isinstance(x, float) and np.isnan(x)) else round(float(x), k)


def pdate(x):
    s = str(x).strip()
    if s.lower() == "today": return pd.Timestamp.now(tz="America/New_York").date().isoformat()
    return pd.to_datetime(s).date().isoformat()


def load(path):
    if not os.path.exists(path): return []
    with open(path, newline="") as f: return list(csv.DictReader(f))


def save(path, rows):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS); w.writeheader()
        for r in rows: w.writerow({c: ("" if r.get(c) is None else r.get(c, "")) for c in COLS})


def derive(r):
    """Recompute every derived column of one row from its primary fields."""
    e, x, d, sh = (fnum(r.get(k)) for k in ("entry_px", "exit_px", "dollars", "shares")); atr, st, mo = fnum(r.get("atr_entry")), fnum(r.get("stop_px")), fnum(r.get("model_entry_open"))
    if e:
        if sh is None and d is not None: sh = d / e
        if d is None and sh is not None: d = sh * e
    if st is None and atr and e and r["pot"] in ("A", "X"): st = e - STOP_ATR * atr
    o = dict(r); o["shares"], o["dollars"], o["stop_px"] = rnd(sh, 8), rnd(d, 2), rnd(st, 4)
    o["risk_pct"] = rnd((e - st) / e * 100, 2) if e and st else ""
    o["entry_slip_bps"] = rnd((e / mo - 1) * 1e4, 1) if e and mo else ""
    if x and e and sh and r.get("exit_date"):
        o["ret_pct"], o["pnl_usd"] = rnd((x / e - 1) * 100, 3), rnd(sh * (x - e), 2); o["pnl_pct_pot"] = rnd(sh * (x - e) / POT[r["pot"]] * 100, 3)
        o["days_held"] = (pd.Timestamp(r["exit_date"]) - pd.Timestamp(r["entry_date"])).days
        o["exit_vs_stop_pct"] = rnd((x / st - 1) * 100, 2) if st and r["pot"] in ("A", "X") else ""; o["status"] = "closed"
    else:
        for k in ("ret_pct", "pnl_usd", "pnl_pct_pot", "days_held", "exit_vs_stop_pct"): o[k] = ""
        o["status"] = "open"
    return o


def infer_reason(r, x):
    st = fnum(r.get("stop_px"))
    if r["pot"] == "B": return "flip"
    if st is None: return "manual"
    if x < st * 0.998: return "gapped"      # filled below the stop: gapped through it
    if abs(x / st - 1) <= 0.002: return "stop"
    return "swing"                          # above the stop: the swing-low trail exit at the next open


def next_id(rows, pot):
    n = [int(m.group(1)) for r in rows if (m := re.match(rf"^{pot}-(\d+)$", r["trade_id"]))]
    return f"{pot}-{(max(n) + 1) if n else 1:04d}"


# ---------------------------------------------------------------- price data (optional)
def rma_atr(h, l, c):
    pc = np.r_[c[0], c[:-1]]; tr = np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc))); out = np.empty(len(tr)); out[0] = tr[0]
    for i in range(1, len(tr)): out[i] = out[i - 1] + (tr[i] - out[i - 1]) / 14
    return out


_cache = {}
def bars(sym, a):
    if sym in _cache: return _cache[sym]
    if a.csv_dir:
        d = pd.read_csv(os.path.join(a.csv_dir, sym.lower() + ".csv"), parse_dates=["Date"]).set_index("Date").sort_index()
    else:
        import yfinance as yf
        d = yf.Ticker(YAHOO.get(sym, sym)).history(period="5y", interval="1d", auto_adjust=False)[["Open", "High", "Low", "Close"]].dropna()
        d.index = d.index.tz_localize(None) if d.index.tz is None else d.index.tz_convert("UTC" if sym in YAHOO else "America/New_York").tz_localize(None)
    d = d[["Open", "High", "Low", "Close"]].dropna(); d.index = d.index.normalize()
    _cache[sym] = d; return d


def model_for(sym, entry_date, a):
    """(ATR(14) at the last closed bar before entry_date, open print of the entry-date bar, note)."""
    if a.offline: return None, None, "offline"
    try: d = bars(sym, a)
    except (Exception, SystemExit) as ex: return None, None, f"no price data ({type(ex).__name__})"
    ed = pd.Timestamp(entry_date); prior = d.index < ed
    if not prior.any(): return None, None, "no bars before the entry date"
    atr = rma_atr(d["High"].values, d["Low"].values, d["Close"].values)[np.where(prior)[0][-1]]
    mo = float(d.loc[ed, "Open"]) if ed in d.index else None
    return float(atr), mo, f"ATR from the {d.index[prior][-1].date()} close"


# ---------------------------------------------------------------- commands
def cmd_open(a, rows):
    date, sym, px = pdate(a.args[0]), a.args[1].upper(), float(a.args[2]); pot = a.pot.upper()
    if any(r["pot"] == pot and r["symbol"] == sym and r["status"] == "open" for r in rows) and not a.force: sys.exit(f"{sym} already open in pot {pot} (one per symbol). Use --force to override.")
    n_open = sum(1 for r in rows if r["pot"] == pot and r["status"] == "open")
    atr, mo, note = (a.atr, None, "your --atr") if a.atr else (None, None, "")
    m_atr, m_open, m_note = model_for(sym, date, a)
    if atr is None: atr, note = (m_atr if pot != "B" else None), m_note
    dollars = a.dollars or (a.shares * px if a.shares else STAKE[pot])
    r = dict(trade_id=next_id(rows, pot), pot=pot, symbol=sym, entry_date=date, entry_px=px, dollars=dollars, atr_entry=rnd(atr, 4), atr_model=rnd(m_atr, 4), model_entry_open=rnd(m_open, 4), notes=a.note or "")
    r = derive(r); rows.append(r)
    print(f"Opened {r['trade_id']}  {sym}  {date}  fill {px:g}  ${float(r['dollars']):,.0f}  ({float(r['shares']):.3f} sh)  pot {pot}")
    if pot == "B": print("  monthly pot: no stop. Exit when the month-end rule flips OFF; trim any position above 30% of the pot back to 20% at the next open.")
    elif r["stop_px"] != "":
        print(f"  ATR(14) {atr:.2f} ({note})\n  SET STOP-MARKET GTC at {float(r['stop_px']):.2f}  (fill - {STOP_ATR} ATR, {r['risk_pct']}% below; risk ${float(r['shares']) * (px - float(r['stop_px'])):,.0f} = {float(r['shares']) * (px - float(r['stop_px'])) / POT[pot] * 100:.2f}% of the ${POT[pot]:,.0f} pot)")
    else: print(f"  no ATR available ({note}). Re-run with --atr X (the scan's ATR) or run 'refresh' online; the stop is fill - {STOP_ATR} x ATR.")
    if r["entry_slip_bps"] != "": print(f"  model open {float(r['model_entry_open']):.2f} (Yahoo open print) -> entry slippage {r['entry_slip_bps']} bps")
    if pot == "A" and n_open + 1 > MAX_OPEN_A: print(f"  WARNING: that is {n_open + 1} open in pot A (the rule is max {MAX_OPEN_A}).")
    return rows


def cmd_close(a, rows):
    tid, date, px = a.args[0].upper(), pdate(a.args[1]), float(a.args[2])
    r = next((q for q in rows if q["trade_id"] == tid), None)
    if r is None: sys.exit(f"no trade {tid}")
    if r["status"] == "closed": sys.exit(f"{tid} is already closed ({r['exit_date']} @ {r['exit_px']}).")
    r.update(exit_date=date, exit_px=px); reason = a.reason or infer_reason(r, px); r["exit_reason"] = reason
    if a.note: r["notes"] = (r["notes"] + " | " if r["notes"] else "") + a.note
    r.update(derive(r))
    print(f"Closed {tid}  {r['symbol']}  {r['entry_date']} -> {date}  {float(r['entry_px']):g} -> {px:g}   {float(r['ret_pct']):+.2f}%  ${float(r['pnl_usd']):+,.2f}  ({float(r['pnl_pct_pot']):+.2f}% of the pot)  {r['days_held']} days")
    print(f"  exit reason: {reason}" + ("" if a.reason else "  (inferred; override with --reason stop|gapped|swing|flip|manual)"))
    if r["exit_vs_stop_pct"] != "": print(f"  filled {float(r['exit_vs_stop_pct']):+.2f}% vs the stop {float(r['stop_px']):.2f}")
    return rows


def cmd_trim(a, rows):
    tid, date, px = a.args[0].upper(), pdate(a.args[1]), float(a.args[2]); p = next((q for q in rows if q["trade_id"] == tid), None)
    if p is None or p["status"] != "open": sys.exit(f"{tid} is not an open trade")
    sh = fnum(p["shares"]); k = a.shares if a.shares else (sh * a.frac if a.frac else None)
    if not k or k >= sh: sys.exit("give --frac (0-1) or --shares smaller than the position")
    n = 1 + sum(1 for q in rows if q["parent"] == tid)
    c = dict(p); c.update(trade_id=f"{tid}-T{n}", parent=tid, shares=round(k, 8), dollars="", exit_date=date, exit_px=px, exit_reason="trim", status="closed")
    p["shares"] = round(sh - k, 8); p["dollars"] = round((sh - k) * fnum(p["entry_px"]), 2)
    c = derive(c); rows.append(c); rows[rows.index(p)] = p = derive(p)
    print(f"Trimmed {tid}: sold {k:.3f} of {sh:.3f} sh at {px:g} ({float(c['ret_pct']):+.2f}%, ${float(c['pnl_usd']):+,.2f}); {p['shares']} sh left. Logged as {c['trade_id']}.")
    return rows


def money(x): return "" if x in ("", None) else f"{float(x):+,.2f}"


def cmd_list(a, rows):
    for pot, name in (("A", "daily"), ("B", "monthly"), ("X", "pre-system")):
        rs = [r for r in rows if r["pot"] == pot]
        if not rs: continue
        op, cl = [r for r in rs if r["status"] == "open"], [r for r in rs if r["status"] == "closed"]
        print(f"\n== pot {pot} ({name}) ==")
        for r in op: print(f"  OPEN   {r['trade_id']:9s} {r['symbol']:5s} {r['entry_date']}  {float(r['entry_px']):>9g}  ${float(r['dollars']):>8,.0f}  stop {r['stop_px'] or '-':>8}  {r['notes'][:40]}")
        for r in cl: print(f"  closed {r['trade_id']:9s} {r['symbol']:5s} {r['entry_date']} -> {r['exit_date']}  {float(r['ret_pct']):+6.2f}%  ${float(r['pnl_usd']):+9,.2f}  {r['exit_reason']}")
        if cl:
            pn = sum(float(r["pnl_usd"]) for r in cl); w = sum(1 for r in cl if float(r["pnl_usd"]) > 0)
            print(f"  realized: {len(cl)} closed, {w} wins, ${pn:+,.2f} ({pn / POT[pot] * 100:+.2f}% of the ${POT[pot]:,.0f} pot)")


def cmd_refresh(a, rows):
    todo = [r for r in rows if (fnum(r["model_entry_open"]) is None or fnum(r["atr_model"]) is None) and r["pot"] in ("A", "B", "X")]; ch = 0
    for r in todo:
        atr, mo, note = model_for(r["symbol"], r["entry_date"], a)
        if atr is None and mo is None: print(f"  {r['trade_id']} {r['symbol']}: {note}"); continue
        if atr is not None: r["atr_model"] = rnd(atr, 4)
        if mo is not None: r["model_entry_open"] = rnd(mo, 4)
        if fnum(r["atr_entry"]) is None and r["pot"] != "B" and atr is not None: r["atr_entry"] = rnd(atr, 4)
        la, ma = fnum(r["atr_entry"]), atr
        flag = f"   <-- logged ATR {la:.2f} differs {abs(la / ma - 1) * 100:.1f}% from the data's {ma:.2f}" if la and ma and abs(la / ma - 1) > 0.03 else ""
        r.update(derive(r)); ch += 1; print(f"  {r['trade_id']} {r['symbol']}: model open {r['model_entry_open'] or '-'}  slippage {r['entry_slip_bps'] or '-'} bps{flag}")
    print(f"refreshed {ch} row(s)" if todo else "nothing to refresh")
    return rows


def cmd_import(a, rows):
    src = pd.read_csv(a.args[0], dtype=str, keep_default_na=False); src.columns = [c.strip() for c in src.columns]; seen = {(r["pot"], r["symbol"], r["entry_date"], round(float(r["entry_px"]), 4)) for r in rows}
    items, flags = [], []
    for _, s in src.iterrows():
        sym = s.get("Symbol", "").strip().upper()
        if not sym or not s.get("EntryDate", "").strip(): continue
        sig, tf = s.get("Signal", "").strip(), s.get("Time Frame", "").strip().upper()
        pot = "B" if (sig.lower().startswith("monthly") or tf == "M") else ("A" if sig.lower() == "scan" and tf == "D" else "X")
        e, x, d = fnum(s["EntryPx"]), fnum(s.get("ExitPx")), fnum(s.get("Staked"))
        if e is None or d is None: flags.append(f"{sym} {s['EntryDate']}: missing entry price or stake, skipped"); continue
        closed = bool(s.get("ExitDate", "").strip()) and x is not None
        atr = fnum(s.get("ATR(14) RMA")); stop = fnum(s.get("Entry - Risk")) if pot != "B" else None
        r = dict(pot=pot, symbol=sym, entry_date=pdate(s["EntryDate"]), entry_px=e, dollars=d, atr_entry=rnd(atr, 4), stop_px=rnd(stop, 4), signal=sig, touches=(int(fnum(s.get("Touches"))) if fnum(s.get("Touches")) is not None else ""),
                 pokes=(int(fnum(s.get("Pokes"))) if fnum(s.get("Pokes")) is not None else ""), label=s.get("Label (Up, Down, Chop)", "").strip(), timeframe=tf, notes=s.get("Notes", "").strip(), parent="")
        if closed:
            r.update(exit_date=pdate(s["ExitDate"]), exit_px=x); raw = s.get("ExitReason", "").strip().lower()
            r["exit_reason"] = infer_reason(r, x) if raw.startswith("stop") else ("manual" if raw else infer_reason(r, x))
            if raw and not raw.startswith("stop") and raw != "manual": r["notes"] = (r["notes"] + " | " if r["notes"] else "") + f"exit: {s['ExitReason'].strip()}"
        r = derive(r)
        key = (r["pot"], r["symbol"], r["entry_date"], round(e, 4))
        if key in seen: continue
        seen.add(key); items.append(r)
        # cross-checks against the sheet's own numbers
        if closed:
            sr, sv = fnum(s.get("RetPct")), fnum(s.get("Return"))
            if sr is not None and abs(float(r["ret_pct"]) - sr) > 0.05: flags.append(f"{sym} {r['entry_date']}: sheet RetPct {sr:+.2f}% vs recomputed {float(r['ret_pct']):+.2f}%")
            if sv in (None, 0.0) or abs((sv - d) - float(r["pnl_usd"])) > 0.5: flags.append(f"{sym} {r['entry_date']}: sheet 'Return' {s.get('Return') or 'blank'} vs recomputed ending value ${d + float(r['pnl_usd']):,.2f} (using the recomputed P&L)")
            if r["exit_reason"] == "gapped": flags.append(f"{sym} {r['entry_date']}: sheet says 'Stop Loss' but the fill {x:g} is below the stop {float(r['stop_px']):.2f}; logged as gapped ({r['exit_vs_stop_pct']}% vs stop)")
        if s.get("Pokes", "").strip().startswith("$"): flags.append(f"{sym} {r['entry_date']}: 'Pokes' was formatted as currency ('{s['Pokes']}'); read as {r['pokes']}")
    items.sort(key=lambda r: (r["entry_date"], r["symbol"]))
    for r in items: r["trade_id"] = next_id(rows, r["pot"]); rows.append(r)
    print(f"imported {len(items)} trade(s)"); [print("  note: " + f) for f in flags]
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("args", nargs="*"); ap.add_argument("--pot", default="A"); ap.add_argument("--dollars", type=float); ap.add_argument("--shares", type=float); ap.add_argument("--frac", type=float)
    ap.add_argument("--atr", type=float); ap.add_argument("--note"); ap.add_argument("--reason"); ap.add_argument("--file", default="log/trades.csv"); ap.add_argument("--csv-dir"); ap.add_argument("--offline", action="store_true"); ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    if not a.args: ap.print_help(); return
    c = a.args[0].lower(); rows = [derive(r) for r in load(a.file)]
    if c in ("list", "refresh", "import", "trim"):
        a.args = a.args[1:]; rows = {"list": cmd_list, "refresh": cmd_refresh, "import": cmd_import, "trim": cmd_trim}[c](a, rows)
        if c != "list": save(a.file, rows)
    elif DATE_RE.match(c) and len(a.args) == 3: rows = cmd_open(a, rows); save(a.file, rows)
    elif ID_RE.match(c) and len(a.args) == 3: rows = cmd_close(a, rows); save(a.file, rows)
    else: ap.print_help(); sys.exit("\ncould not tell whether that is an open (DATE SYMBOL FILL) or a close (TRADE_ID DATE FILL)")


if __name__ == "__main__":
    main()
