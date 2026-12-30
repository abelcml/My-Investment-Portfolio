r"""Append IB connector data (daily NAV + recent trades) to Data\NAV.csv and Data\IB.csv.

Usage: python ingest_ib_connector.py <connector json> [--dry-run]

Input json:
  daily:     {dates, nav, cps} from any one period of get_pa_performance_all_periods (1M is
             enough for weekly runs); must start on or before the last NAV.csv day
  trades:    get_account_trades rows (trade_time, symbol, sec_type, side, size, price, net_amount)
  positions: get_account_positions rows (symbol, position)
  ytd_twr:   optional {date, twr}: IB's own YTD fraction, cross-checked against the chained TWR

The last daily point is always dropped: IB marks it live and revises it later.
The connector has no cash section, so an external flow is inferred from IB's NAV and TWR,
f = NAV_t / (1 + r_t) - NAV_{t-1}, and booked as a row labelled INFERRED.
Stock is rebuilt as shares x Yahoo close. Nothing is written unless every check passes:
  1. NAV matches NAV.csv on overlapping days (< $0.01)
  2. rebuilt Stock matches NAV.csv on overlapping days (< $1)
  3. final share counts equal the positions snapshot
  4. chained year TWR equals ytd_twr, when given (< 0.001 pp)
A later official Flex export replaces the whole year block, overwriting these rows.
"""
import csv
import io
import json
import re
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

DATA = r"C:\Users\Tr7\Trades\Data"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
FX_RE = re.compile(r"^[A-Z]{3}\.[A-Z]{3}$")
TRADE_FIELDS = ["TradeDate", "Symbol", "Buy/Sell", "TradePrice", "Quantity", "TradeMoney", "Account"]


def parse_d(s):
    return date(int(s[:4]), int(s[4:6]), int(s[6:8]))


def quoted(values):
    buf = io.StringIO()
    csv.writer(buf, quoting=csv.QUOTE_ALL, lineterminator="").writerow(values)
    return buf.getvalue()


def cells(line):
    return next(csv.reader([line]))


def yahoo_closes(sym, d0, d1):
    p1 = int(time.mktime((d0 - timedelta(days=10)).timetuple()))
    p2 = int(time.mktime((d1 + timedelta(days=2)).timetuple()))
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?period1={p1}&period2={p2}&interval=1d"
    res = json.load(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30))["chart"]["result"][0]
    tz = ZoneInfo(res["meta"]["exchangeTimezoneName"])
    return {datetime.fromtimestamp(ts, tz).date(): c
            for ts, c in zip(res["timestamp"], res["indicators"]["quote"][0]["close"]) if c is not None}


def close_asof(closes, d):
    for k in range(10):
        if closes.get(d - timedelta(days=k)):
            return closes[d - timedelta(days=k)]
    raise SystemExit(f"no close near {d}")


conn = json.load(open(sys.argv[1], encoding="utf-8"))
dry_run = "--dry-run" in sys.argv
daily = conn["daily"]
pts = [(parse_d(s), n, c) for s, n, c in zip(daily["dates"], daily["nav"], daily["cps"])][:-1]
pts = [p for p in pts if p[0].weekday() < 5]
days = [p[0] for p in pts]
cnav = {p[0]: p[1] for p in pts}
cps = {p[0]: p[2] for p in pts}

lines = open(rf"{DATA}\NAV.csv", encoding="utf-8-sig").read().splitlines()
nav_total, nav_stock = {}, {}
header = None
for l in lines:
    r = cells(l)
    if r[0] == "Total":
        header = r
    elif r[0] in ("TWR", "Type"):
        header = None
    elif header:
        m = dict(zip(header, r))
        nav_total[parse_d(m["ReportDate"])] = float(m["Total"])
        nav_stock[parse_d(m["ReportDate"])] = float(m["Stock"])

last_saved = max(nav_total)
if last_saved not in cnav:
    raise SystemExit(f"gap: input must include {last_saved}, the last saved day")
overlap = [d for d in days if d in nav_total]
for d in overlap:
    if abs(cnav[d] - nav_total[d]) > 0.01:
        raise SystemExit(f"check 1 FAILED on {d}: connector {cnav[d]:.2f} vs NAV.csv {nav_total[d]:.2f}")

# ---- new trades ----
ib_rows = list(csv.DictReader(open(rf"{DATA}\IB.csv", encoding="utf-8-sig")))
have = Counter((r["TradeDate"], r["Symbol"], r["Buy/Sell"], float(r["TradePrice"]), abs(float(r["Quantity"])))
               for r in ib_rows if r["Account"] == "IB")
new_trades = []
for t in conn["trades"]:
    ds = t["trade_time"][:10].replace("-", "")
    key = (ds, t["symbol"], t["side"], float(t["price"]), float(t["size"]))
    if have[key] > 0:
        have[key] -= 1
        continue
    if t.get("sec_type", "STK") not in ("STK", "CASH"):
        raise SystemExit(f"unsupported security type: {t}")
    sign = 1 if t["side"] == "BUY" else -1
    new_trades.append({"TradeDate": ds, "Symbol": t["symbol"], "Buy/Sell": t["side"],
                       "TradePrice": str(t["price"]), "Quantity": str(sign * t["size"]),
                       "TradeMoney": str(sign * t["net_amount"]), "Account": "IB"})

trades = sorted(((parse_d(r["TradeDate"]), r["Symbol"], float(r["Quantity"]))
                 for r in ib_rows + new_trades
                 if r["Account"] == "IB" and not FX_RE.match(r["Symbol"])
                 and not r["Symbol"].endswith(".T") and r["Symbol"] != "1810"), key=lambda x: x[0])
# SHNY split 2026 leaves a negative raw count, so only positive balances count as held
final_pos = defaultdict(float)
for _, s, q in trades:
    final_pos[s] += q
final_pos = {s: q for s, q in final_pos.items() if q > 0.001}
snapshot = {p["symbol"]: float(p["position"]) for p in conn["positions"]}
if final_pos != snapshot:
    raise SystemExit(f"check 3 FAILED: from trades {final_pos} vs IB positions {snapshot}")

shares_by_day, pos, ti = {}, defaultdict(float), 0
for d in days:
    while ti < len(trades) and trades[ti][0] <= d:
        pos[trades[ti][1]] += trades[ti][2]
        ti += 1
    shares_by_day[d] = {s: q for s, q in pos.items() if q > 0.001}
closes = {}
for s in sorted({s for h in shares_by_day.values() for s in h}):
    closes[s] = yahoo_closes(s, days[0], days[-1])
    time.sleep(0.25)
stock_mv = {d: sum(q * close_asof(closes[s], d) for s, q in shares_by_day[d].items()) for d in days}
for d in overlap:
    if abs(stock_mv[d] - nav_stock[d]) > 1:
        raise SystemExit(f"check 2 FAILED on {d}: rebuilt {stock_mv[d]:.2f} vs NAV.csv {nav_stock[d]:.2f}")

# ---- daily return and inferred external flow per new day ----
new_days = [d for d in days if d > last_saved]
ret, flows = {}, {}
for i in range(1, len(days)):
    d, p = days[i], days[i - 1]
    if d <= last_saved:
        continue
    ret[d] = (1 + cps[d]) / (1 + cps[p]) - 1
    f = cnav[d] / (1 + ret[d]) - cnav[p]
    if abs(f) > 1:
        flows[d] = f

nav_header = cells(lines[0])


def nav_line(d, total, stock):
    row = dict.fromkeys(nav_header, "")
    row.update({"Total": repr(total), "Stock": f"{stock:.2f}", "Cash": repr(total - stock),
                "ReportDate": d.strftime("%Y%m%d")})
    return quoted([row[h] for h in nav_header])


# ---- one block per calendar year ----
for year in sorted({d.year for d in new_days}):
    ydays = [d for d in new_days if d.year == year]
    blk = max(i for i, l in enumerate(lines) if cells(l)[0] == "Total")
    twr_i = next(i for i in range(blk, len(lines)) if cells(lines[i])[0] == "TWR")
    twr_header = cells(lines[twr_i])
    if cells(lines[twr_i + 1])[twr_header.index("FromDate")][:4] != str(year):
        prev = max(d for d in list(nav_total) + days if d.year < year)
        total = nav_total.get(prev, cnav.get(prev))
        stock = nav_stock.get(prev, stock_mv.get(prev))
        fresh = dict.fromkeys(twr_header, "0")
        fresh.update({"StartingValue": repr(total), "FromDate": f"{year}0101"})
        type_header = next(l for l in lines if cells(l)[0] == "Type")
        lines += [lines[0], nav_line(prev, total, stock), quoted(twr_header),
                  quoted([fresh[h] for h in twr_header]), type_header]
        twr_i = len(lines) - 3
    row = dict(zip(twr_header, cells(lines[twr_i + 1])))
    growth = 1 + float(row["TWR"]) / 100
    for d in ydays:
        growth *= 1 + ret[d]
    yflows = {d: f for d, f in flows.items() if d.year == year}
    row.update({"TWR": repr((growth - 1) * 100), "EndingValue": repr(cnav[ydays[-1]]),
                "DepositsWithdrawals": repr(float(row["DepositsWithdrawals"]) + sum(yflows.values())),
                "ToDate": ydays[-1].strftime("%Y%m%d")})
    lines[twr_i + 1] = quoted([row[h] for h in twr_header])
    lines[twr_i:twr_i] = [nav_line(d, cnav[d], stock_mv[d]) for d in ydays]
    for d, f in yflows.items():
        ds = d.strftime("%Y%m%d")
        lines.append(quoted(["Deposits/Withdrawals", "INFERRED FROM IB NAV AND TWR (connector has no cash detail)",
                             "", "1", "USD", ds, ds, f"{f:.2f}"]))
    ref = conn.get("ytd_twr")
    if ref and parse_d(ref["date"]) == ydays[-1] and abs(growth - 1 - ref["twr"]) > 1e-5:
        raise SystemExit(f"check 4 FAILED: chained {(growth - 1):.6%} vs IB YTD {ref['twr']:.6%}")
    print(f"{year}: +{len(ydays)} days to {ydays[-1]}, TWR {(growth - 1) * 100:.4f}%")

print(f"checks passed ({len(overlap)} overlap days)")
print("new trades:", [(t["TradeDate"], t["Symbol"], t["Quantity"], t["TradePrice"]) for t in new_trades])
print("inferred flows (USD):", {str(d): round(f, 2) for d, f in flows.items()})
print("cash by day:", {str(d): round(cnav[d] - stock_mv[d]) for d in new_days})
if dry_run:
    raise SystemExit("dry run: nothing written")

allrows = sorted(ib_rows + new_trades, key=lambda r: (r["TradeDate"], r["Account"]))
with open(rf"{DATA}\IB.csv", "w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=TRADE_FIELDS, quoting=csv.QUOTE_ALL)
    w.writeheader()
    w.writerows(allrows)
open(rf"{DATA}\NAV.csv", "w", encoding="utf-8").write("\n".join(lines) + "\n")
print("written")
