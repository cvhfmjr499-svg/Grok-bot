#!/usr/bin/env python3
"""Labor-Regel vor dem Livegang durchrechnen: Wie haette die Regel auf den beobachteten frischen Coins (lab.json) abgeschnitten?

Beispiele:
  python scripts/backtest.py                              # aktuelle Regel aus config.json
  python scripts/backtest.py --set min_vol5=800           # Variante: mehr Volumen verlangen
  python scripts/backtest.py --set min_mcap=10000 --stop 20 --compare

Rechnung je Coin (Daten: Kurs nach 5 min, Hoch/Tief/Ende in den 30 min danach):
  - Tief unter dem Stop -> Verlust = Stop + Aufschlag (live fiel der Kurs oft durch den Stop, siehe --gap)
  - sonst Kurs am Ende der 30 min
  - minus Kosten (Gebuehren + Slippage beim Kauf und Verkauf)
"optimistisch" nimmt an, dass ein Hoch ueber --tp vor dem Tief kam (dann Gewinnmitnahme), "vorsichtig" das Gegenteil.
"""
import argparse
import json
import os
import statistics as st
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FEATURES = {"mcap": 0, "vol5": 1, "buys5": 2, "sells5": 3, "bs5": 4, "ch5": 5, "vol1h": 6, "trades1h": 7, "bs1h": 8,
            "avg_trade": 9, "bonding_curve": 10}


def rule_ok(f, rl, allow_curve):
    if f[10] and not allow_curve:
        return False
    return (f[1] >= rl.get("min_vol5", 500) and f[8] >= rl.get("min_buyers_per_seller", 1.5) and f[5] >= rl.get("min_ch5", -25)
            and rl.get("min_mcap", 0) <= f[0] <= rl.get("max_mcap", 1e12)
            and f[7] <= rl.get("max_trades1h", 1e12) and f[9] >= rl.get("min_avg_trade", 0))


def trade_ret(x, stop, gap, cost, tp, optimistic):
    hit_tp = tp and x["hi"] >= tp
    hit_stop = x["lo"] <= -stop
    if hit_tp and (optimistic or not hit_stop):
        r = tp
    elif hit_stop:
        r = -stop - gap
    else:
        r = x["final"]
    return r - cost


def summary(rets):
    if not rets:
        return "keine Trades"
    wins = sum(r > 0 for r in rets)
    top = sorted(rets)[-3:]
    rest = sorted(rets)[:-3]
    return (f"{len(rets)} Trades · Ø {st.mean(rets):+.1f}% je Trade · Median {st.median(rets):+.1f}% · "
            f"{wins / len(rets):.0%} Gewinner · ohne die 3 besten Ø {st.mean(rest) if rest else 0:+.1f}%")


def run(samples, rl, args, label):
    picked = [x for x in samples if rule_ok(x["f"], rl, args.allow_curve)]
    hours = (samples[-1]["ts"] - samples[0]["ts"]) / 3600 if len(samples) > 1 else 0
    print(f"\n== {label} ==")
    print("  Regel:", ", ".join(f"{k}={v}" for k, v in rl.items() if k not in ("enabled", "note")),
          f"| Stop {args.stop}% (+{args.gap}% Aufschlag) | Kosten {args.cost}%" + (f" | Gewinnmitnahme {args.tp}%" if args.tp else ""))
    for name, opt in (("optimistisch", True), ("vorsichtig", False)):
        rets = [trade_ret(x, args.stop, args.gap, args.cost, args.tp, opt) for x in picked]
        print(f"  {name:13s}: {summary(rets)}")
    rets = [trade_ret(x, args.stop, args.gap, args.cost, args.tp, False) for x in picked]
    n = len(samples)
    thirds = []
    for k in range(3):
        part = samples[k * n // 3:(k + 1) * n // 3]
        rr = [trade_ret(x, args.stop, args.gap, args.cost, args.tp, False) for x in part if rule_ok(x["f"], rl, args.allow_curve)]
        thirds.append(f"{st.mean(rr):+.1f}% ({len(rr)})" if rr else "–")
    print("  je Zeitdrittel (vorsichtig):", " | ".join(thirds))
    if hours:
        print(f"  Kaeufe pro Stunde: {len(picked) / hours:.1f} (Daten ueber {hours:.1f} h)")
    if rets:
        total = sum(rets) / 100 * args.stake
        print(f"  bei {args.stake:.0f} $ je Trade: {total:+,.0f} $ (vorsichtig)")
    return rets


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lab", default=os.path.join(ROOT, "lab.json"))
    ap.add_argument("--config", default=os.path.join(ROOT, "config.json"))
    ap.add_argument("--set", action="append", default=[], metavar="NAME=WERT",
                    help="Regel-Wert aendern: min_vol5, min_buyers_per_seller, min_ch5, min_mcap, max_mcap, max_trades1h, min_avg_trade")
    ap.add_argument("--stop", type=float, help="Stop-Loss in %% (Standard: fresh_lab.stop_pct)")
    ap.add_argument("--gap", type=float, default=8, help="Aufschlag auf den Stop in %%-Punkten (live fiel der Kurs oft durch den Stop)")
    ap.add_argument("--cost", type=float, help="Kosten je Trade in %% (Standard aus config.json)")
    ap.add_argument("--tp", type=float, default=0, help="Gewinnmitnahme in %% (0 = aus)")
    ap.add_argument("--stake", type=float, default=500, help="Einsatz je Trade in $ fuer die Summe")
    ap.add_argument("--allow-curve", action="store_true", help="auch Coins auf der Pump.fun-Kurve (live: sehr schlecht)")
    ap.add_argument("--compare", action="store_true", help="aktuelle Regel und Variante nebeneinander")
    args = ap.parse_args()

    cfg = json.load(open(args.config, encoding="utf-8"))
    lab = cfg.get("fresh_lab", {})
    s = cfg.get("sniper", {})
    args.stop = args.stop if args.stop is not None else lab.get("stop_pct", 25)
    args.cost = args.cost if args.cost is not None else 2 * (s.get("base_slippage_pct", 0.5) + s.get("fee_pct_per_side", 1)) + 2
    args.allow_curve = args.allow_curve or lab.get("allow_bonding_curve", True)

    data = json.load(open(args.lab, encoding="utf-8"))
    samples = sorted((x for x in data.get("samples", []) if "ret" in x and not x.get("no_trades")), key=lambda x: x["ts"])
    if not samples:
        print("Keine ausgewerteten Labor-Coins in", args.lab)
        return
    print(f"Labor-Daten: {len(samples)} gehandelte frische Coins, "
          f"{time.strftime('%d.%m. %H:%M', time.localtime(samples[0]['ts']))} bis {time.strftime('%d.%m. %H:%M', time.localtime(samples[-1]['ts']))}")

    base = dict(lab.get("rule") or {})
    variant = dict(base)
    for kv in args.set:
        k, v = kv.split("=", 1)
        variant[k.strip()] = float(v)
    if args.compare or not args.set:
        run(samples, base, args, "aktuelle Regel (config.json)")
    if args.set:
        run(samples, variant, args, "Variante")


if __name__ == "__main__":
    main()
