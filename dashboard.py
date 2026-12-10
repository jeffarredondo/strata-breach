#!/usr/bin/env python3
"""dashboard.py - one-file HTML dashboard from log/trades.csv: progress vs the backtest, and an outlier check on the process stats.

  python3 dashboard.py                       # writes dashboard.html next to the log, from log/trades.csv + ref/backtest_*.csv
  python3 dashboard.py --start 2026-10-19    # date the daily pot started flat (the cone and trades-per-month count from here)
  python3 dashboard.py --mark IBIT=33.86 --mark BNO=58.93 --mark VGT=105.13     # last closes, to show open monthly positions at market
  python3 dashboard.py --marks               # same, fetched from Yahoo (needs internet)
  python3 dashboard.py --asof 2026-11-29     # date the chart runs to (default: today)

The daily-pot (A) comparison: how the live trades compare with what a sample of the SAME number of trades drawn from the backtest looks like
(bootstrap, 20,000 draws), and where the live P&L sits against every backtest window of the same length.  Pot X (pre-system) and trims are left out.
"""
import argparse, json, math, os, sys
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trade as T

HORIZON = 120            # days the progress cone runs to (grows automatically once the live line gets close to the right edge)
RNG = np.random.default_rng(7)


def pct(a, q): return float(np.percentile(a, q))


def ordinal(x):
    n = int(round(x)); suf = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th"); return f"{n}{suf}"


def backtest_cone(eq):
    d = pd.to_datetime(eq["date"]).values.astype("datetime64[D]"); v = eq["equity"].values.astype(float)
    starts = np.where(d + np.timedelta64(HORIZON, "D") <= d[-1])[0]; qs = (10, 25, 50, 75, 90); out = {q: [] for q in qs}; allr = []
    for h in range(HORIZON + 1):
        j = np.searchsorted(d, d[starts] + np.timedelta64(h, "D"), side="right") - 1; r = (v[j] / v[starts] - 1) * 100; allr.append(r)
        for q in qs: out[q].append(round(pct(r, q), 2))
    return {f"p{q}": out[q] for q in qs}, allr


def stats_row(label, key, live, boot, unit, lower_is_worse=None, note=""):
    """live value vs bootstrap draws of n backtest trades -> ranges + two-sided verdict."""
    b = np.asarray(boot, float); le, ge = (b <= live + 1e-9).mean(), (b >= live - 1e-9).mean(); p = min(1.0, 2 * min(le, ge))
    return dict(key=key, label=label, live=round(live, 3), unit=unit, p5=round(pct(b, 5), 3), p25=round(pct(b, 25), 3), p50=round(pct(b, 50), 3), p75=round(pct(b, 75), 3), p95=round(pct(b, 95), 3),
                p=round(p, 3), verdict=("outlier" if p < 0.05 else "watch" if p < 0.20 else "in line"), note=note)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file", default="log/trades.csv"); ap.add_argument("--ref", default="ref"); ap.add_argument("--out", default="dashboard.html")
    ap.add_argument("--start", default="2026-10-19"); ap.add_argument("--asof"); ap.add_argument("--mark", action="append", default=[]); ap.add_argument("--marks", action="store_true"); ap.add_argument("--csv-dir")
    a = ap.parse_args()
    rows = [T.derive(r) for r in T.load(a.file)]
    asof = pd.Timestamp(a.asof) if a.asof else pd.Timestamp.now(tz="America/New_York").tz_localize(None).normalize(); start = pd.Timestamp(a.start)
    bt = pd.read_csv(os.path.join(a.ref, "backtest_trades.csv")); eq = pd.read_csv(os.path.join(a.ref, "backtest_equity.csv"))
    # ---- live trades (pot A, not trims)
    A = [r for r in rows if r["pot"] == "A" and not r["parent"]]; closedA = [r for r in A if r["status"] == "closed"]; openA = [r for r in A if r["status"] == "open"]
    n = len(closedA); ret = np.array([float(r["ret_pct"]) for r in closedA]); pnl = np.array([float(r["pnl_usd"]) for r in closedA])
    hold = np.array([int(np.busday_count(r["entry_date"], r["exit_date"])) for r in closedA]); stops = np.array([r["exit_reason"] in ("stop", "gapped") for r in closedA])
    bret, bhold, bstop = bt["ret_pct"].values, (bt["bars"].values - 1), (bt["exit_reason"] == "stop").values
    # ---- progress cone
    global HORIZON
    days_el = max(0, int((asof - start).days)); HORIZON = max(120, int(math.ceil((days_el + 60) / 30) * 30)); cone, allr = backtest_cone(eq)
    cum = [(0, 0.0)]; run = 0.0
    for r in sorted(closedA, key=lambda r: r["exit_date"]):
        run += float(r["pnl_pct_pot"]); cum.append((max(0, int((pd.Timestamp(r["exit_date"]) - start).days)), round(run, 3)))
    live_now = cum[-1][1]; hh = min(days_el, HORIZON); pr_below = float((allr[hh] <= live_now).mean() * 100)
    # ---- marks for open positions
    marks = {k.upper(): float(v) for k, v in (m.split("=") for m in a.mark)}
    if a.marks or a.csv_dir:
        class O: pass
        o = O(); o.csv_dir = a.csv_dir; o.offline = False
        for r in rows:
            if r["status"] == "open" and r["symbol"] not in marks:
                try: d = T.bars(r["symbol"], o); marks[r["symbol"]] = float(d["Close"].iloc[-1])
                except (Exception, SystemExit): pass
    def unreal(rs):
        got = [(r, marks.get(r["symbol"])) for r in rs if r["status"] == "open"]
        if not got or any(m is None for _, m in got): return None
        return sum(float(r["shares"]) * (m - float(r["entry_px"])) for r, m in got)
    # ---- outlier metrics
    M = []
    if n:
        pick = lambda: RNG.integers(0, len(bret), size=(20000, n))
        idx = pick(); br = bret[idx]; bh = bhold[idx]; bs = bstop[idx]
        M.append(stats_row("Win rate", "win", (ret > 0).mean() * 100, (br > 0).mean(axis=1) * 100, "%", note=f"{int((ret > 0).sum())} of {n}"))
        M.append(stats_row("Average trade", "avg", ret.mean(), br.mean(axis=1), "%", note="dominated by the rare big winners"))
        los = ret[ret <= 0]
        if len(los):
            bl = np.where(br <= 0, br, np.nan); ok = (~np.isnan(bl)).any(axis=1); M.append(stats_row("Average loss", "loss", los.mean(), np.nanmean(bl[ok], axis=1), "%", note=f"{len(los)} losers"))
        M.append(stats_row("Worst trade", "worst", ret.min(), br.min(axis=1), "%"))
        M.append(stats_row("Days held (median)", "hold", float(np.median(hold)), np.median(bh, axis=1), " d", note="trading days"))
        M.append(stats_row("Exits by stop", "stops", stops.mean() * 100, bs.mean(axis=1) * 100, "%", note="stop or gapped through, vs the trailing exit"))
    # trade frequency (Poisson)
    months = max(days_el, 1) / 30.4375; rate = len(bt) / ((pd.Timestamp(eq["date"].iloc[-1]) - pd.Timestamp(eq["date"].iloc[0])).days / 30.4375); lam = rate * months
    k = sum(1 for r in A if pd.Timestamp(r["entry_date"]) >= start); cdf = lambda x: sum(math.exp(-lam) * lam ** i / math.factorial(i) for i in range(0, int(x) + 1))
    p_le, p_ge = cdf(k), 1 - (cdf(k - 1) if k > 0 else 0); p = min(1.0, 2 * min(p_le, p_ge))
    lo_k = next(i for i in range(0, 200) if cdf(i) >= 0.05); hi_k = next(i for i in range(0, 200) if cdf(i) >= 0.95)
    M.append(dict(key="freq", label="Entries since start", live=k, unit="", p5=lo_k, p25=lo_k, p50=round(lam, 2), p75=hi_k, p95=hi_k, p=round(p, 3), verdict=("outlier" if p < 0.05 else "watch" if p < 0.20 else "in line"),
                  note=f"backtest pace {rate:.2f} a month; {lam:.1f} expected in {months:.1f} months"))
    # execution (live only)
    slips = [float(r["entry_slip_bps"]) for r in closedA + openA if r["entry_slip_bps"] != ""]
    ovs = [float(r["exit_vs_stop_pct"]) for r in closedA if r["exit_vs_stop_pct"] != ""]
    ex = [dict(label="Entry slippage vs the open print", value=(f"{np.mean(slips):+.1f} bps avg ({len(slips)} trades)" if slips else "not filled yet (run: python3 trade.py refresh)"), note="the backtest enters at the open and pays about 4 bps per round trip"),
          dict(label="Exit fill vs the stop price", value=(f"{np.mean(ovs):+.2f}% avg" if ovs else "-"), note=(f"{sum(1 for x in ovs if x < -0.2)} of {len(ovs)} stop exits filled below the stop (gaps)" if ovs else ""))]
    # ---- tiles
    verdicts = [m["verdict"] for m in M]; wl = f"{int((ret > 0).sum())}-{int((ret <= 0).sum())}"
    rowsB = [r for r in rows if r["pot"] == "B"]; openB = [r for r in rowsB if r["status"] == "open"]
    realB = sum(float(r["pnl_usd"]) for r in rowsB if r["status"] == "closed" and r["pnl_usd"] != "")
    unB = unreal(rowsB) if openB else 0.0; depB = sum(float(r["dollars"]) for r in openB)
    totB = realB + unB if unB is not None else None
    usd = lambda v: f"{v:+,.0f}".replace("+", "+$").replace("-", "−$")
    tiles = [dict(label="Daily pot, realized", value=f"{sum(pnl):+,.0f}".replace("+", "+$").replace("-", "−$") if n else "$0", sub=f"{live_now:+.1f}% of the ${T.POT['A']:,.0f} pot", tone="neutral"),
             dict(label="Closed trades", value=(wl if n else "0"), sub=f"wins-losses; {len(openA)} open", tone="neutral"),
             dict(label="Against the backtest", value=ordinal(pr_below), sub=f"percentile of backtest windows this long (50th is the middle; higher is better)", tone="neutral"),
             dict(label="Outlier check", value=("none" if not any(v == "outlier" for v in verdicts) else str(sum(v == "outlier" for v in verdicts))), sub=f"{sum(v == 'watch' for v in verdicts)} worth a look, {sum(v == 'in line' for v in verdicts)} in line", tone=("bad" if "outlier" in verdicts else "ok")),
             dict(label="Monthly pot (paper)", value=(usd(totB) if totB is not None else usd(realB) + " realized"),
                  sub=(f"{totB / T.POT['B'] * 100:+.1f}% of the pot: {usd(realB)} realized, {usd(unB)} open" if totB is not None else f"{usd(realB)} realized; ${depB:,.0f} open, pass --mark SYM=PX for its mark"), tone="neutral")]
    trades = [dict(id=r["trade_id"], pot=r["pot"], sym=r["symbol"], entry=r["entry_date"], exit=r["exit_date"], epx=float(r["entry_px"]), xpx=(float(r["exit_px"]) if r["exit_px"] != "" else None), ret=(float(r["ret_pct"]) if r["ret_pct"] != "" else None),
                  pnl=(float(r["pnl_usd"]) if r["pnl_usd"] != "" else None), why=r["exit_reason"], status=r["status"], mark=marks.get(r["symbol"]) if r["status"] == "open" else None, sh=(float(r["shares"]) if r["shares"] != "" else None)) for r in sorted(rows, key=lambda r: (r["pot"] != "A", r["pot"], r["entry_date"]))]
    data = dict(asof=str(asof.date()), start=str(start.date()), n=n, tiles=tiles, cone=cone, horizon=HORIZON, live=cum, elapsed=days_el, pr_below=round(pr_below, 1), metrics=M, execution=ex, trades=trades,
                bt=dict(n=len(bt), first=str(eq["date"].iloc[0]), last=str(eq["date"].iloc[-1])))
    html = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard_template.html")).read().replace("__DATA__", json.dumps(data))
    open(a.out, "w").write(html); print(f"wrote {a.out}  (pot A: {n} closed, {len(openA)} open; outliers {sum(v == 'outlier' for v in verdicts)}, watch {sum(v == 'watch' for v in verdicts)})")


if __name__ == "__main__":
    main()