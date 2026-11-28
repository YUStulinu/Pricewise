"""The fake-discount detector.

A shop announces a discount by showing a crossed-out "was" price. Since 28 May 2022 the EU Omnibus
Directive (Art. 6a of Directive 98/6/EC, as amended by Directive (EU) 2019/2161) requires that
"was" price to be the lowest price the shop charged in the 30 days before the reduction. The
detector checks each announced discount against the prices Pricewise itself observed:

  above_30_day_low   the "was" price is higher than the lowest price observed in the 30 days
                     before the discount began;
  never_charged      the "was" price is higher than any price observed in the 90 days before;
  inflate_then_drop  the price was pushed up (by 10% or more) in the weeks before the discount,
                     and the "discount" only brings it back to where it was before the rise. This
                     catches the shop that holds the raised price for more than 30 days, so that
                     the "was" price is the 30-day low on paper.

A check is only made when the history covers the period it needs; otherwise the discount is
reported as unchecked rather than trusted or flagged.

It also runs on its own, on one product's price history, with nothing but Python's standard library
(for an AI agent, or anyone checking a discount by hand):

    python -m pricewise_ml.discounts history.csv [--fill]

history.csv has the columns date,price,was (was is the crossed-out price, empty when none was
shown); a .json file holds the same as a list of {"date", "price", "was"}. --fill treats each row
as holding until the next one, which is how price-history sites record a price: by its changes.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from statistics import median

TOLERANCE = 0.01  # prices are rounded to .49/.99, so allow 1%
RISE = 0.10  # a rise of 10% or more counts as inflating the price
MIN_COVERAGE = 0.6  # share of a window's days that must have been observed


@dataclass
class Day:
    day: date
    price: float
    reference: float | None  # the crossed-out "was" price, if the shop showed one


@dataclass
class Flag:
    day: date  # the first day of the discount
    kind: str
    price: float
    reference: float
    lowest_30_days: float | None
    explanation: str


@dataclass
class Claim:
    start: date
    end: date
    price: float
    reference: float
    flags: list[Flag]
    checked: bool


def claims(series: list[Day], gap: int = 2) -> list[tuple[int, int]]:
    """Runs of days showing a "was" price, as (first, last) indices; gaps of up to `gap` missing days
    (pages that could not be read) do not end a run."""
    runs = []
    start = None
    for i, d in enumerate(series):
        if d.reference is None:
            continue
        if start is not None and (d.day - series[last].day).days <= gap + 1:
            last = i
            continue
        if start is not None:
            runs.append((start, last))
        start = last = i
    if start is not None:
        runs.append((start, last))
    return runs


def window(series: list[Day], start: date, days: int) -> list[Day]:
    """The observations in the `days` days before `start`."""
    lo = start - timedelta(days)
    return [d for d in series if lo <= d.day < start]


def covered(obs: list[Day], days: int) -> bool:
    return len(obs) >= MIN_COVERAGE * days


def check(series: list[Day]) -> list[Claim]:
    """Every discount claim in an offer's daily series (sorted by day), with its flags."""
    out = []
    for i, j in claims(series):
        first = series[i]
        start, price, ref = first.day, first.price, first.reference
        flags: list[Flag] = []
        last30 = window(series, start, 30)
        checked = covered(last30, 30)
        low30 = min(d.price for d in last30) if last30 else None
        if checked and ref > low30 * (1 + TOLERANCE):
            last90 = window(series, start, 90)
            high = max(d.price for d in last90)
            if ref > high * (1 + TOLERANCE):
                flags.append(Flag(start, "never_charged", price, ref, low30,
                                  f"The 'was' price {ref:.2f} was never charged: the highest price in the "
                                  f"{len(last90)} days observed before was {high:.2f}."))
            flags.append(Flag(start, "above_30_day_low", price, ref, low30,
                              f"The 'was' price {ref:.2f} is above the lowest price of the 30 days before the "
                              f"discount, {low30:.2f}; EU law requires the 30-day lowest."))
        rise = inflation(series, i)
        if rise:
            checked = True
            raised_on, before = rise
            if price >= before * (1 - 0.03):
                flags.append(Flag(start, "inflate_then_drop", price, ref, low30,
                                  f"The price was raised on {raised_on:%d %b} from about {before:.2f}; the "
                                  f"'discount' to {price:.2f} only brings it back to that."))
        out.append(Claim(start, series[j].day, price, ref, flags, checked))
    return out


def inflation(series: list[Day], i: int, lookback: int = 75) -> tuple[date, float] | None:
    """The last rise of RISE or more in the `lookback` days before series[i] that the price held
    until the discount, and the typical price in the three weeks before that rise."""
    start = series[i].day
    k = i - 1
    # Walk back over the raised plateau: days whose price stays near the price just before the discount.
    if k < 0:
        return None
    plateau = series[k].price
    while k > 0 and series[k - 1].price >= plateau * (1 - TOLERANCE) and (start - series[k - 1].day).days <= lookback:
        k -= 1
    if k == 0 or (start - series[k].day).days > lookback:
        return None
    before = window(series, series[k].day, 21)
    if not covered(before, 21):
        return None
    typical = median(d.price for d in before)
    if plateau < typical * (1 + RISE):
        return None
    return series[k].day, typical


# --- the command line ---------------------------------------------------------------------------------

def _number(value, what: str, where: str) -> float | None:
    if value is None or str(value).strip() == "":
        return None
    s = str(value).strip().replace(" ", "").replace(" ", "")
    if "," in s and "." in s:
        # "1.299,00" (European) and "1,299.00" (English): the last mark is the decimal one.
        thousands = "." if s.rfind(",") > s.rfind(".") else ","
        s = s.replace(thousands, "")
    s = s.replace(",", ".")
    try:
        x = float(s)
    except ValueError:
        raise ValueError(f"{where}: {what} {value!r} is not a number") from None
    if x <= 0:
        raise ValueError(f"{where}: {what} must be above 0, not {value!r}")
    return x


def load(path: Path) -> list[Day]:
    """One product's history from CSV (date,price,was) or JSON, sorted by day. A day given twice is
    an error, since it is unclear which price held."""
    if path.suffix.lower() == ".json":
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            raise ValueError(f"{path}: want a JSON list of {{date, price, was}}")
    else:
        with path.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
    days: dict[date, Day] = {}
    for n, r in enumerate(rows, 1):
        where = f"{path.name} row {n}"
        r = {str(k).strip().lower(): v for k, v in r.items()}
        try:
            day = date.fromisoformat(str(r.get("date", "")).strip())
        except ValueError:
            raise ValueError(f"{where}: date {r.get('date')!r} is not YYYY-MM-DD") from None
        price = _number(r.get("price"), "price", where)
        if price is None:
            raise ValueError(f"{where}: no price")
        if day in days:
            raise ValueError(f"{where}: {day} appears twice")
        days[day] = Day(day, price, _number(r.get("was"), "was price", where))
    return [days[d] for d in sorted(days)]


def fill(series: list[Day]) -> list[Day]:
    """A change-point history as a daily one: each row holds, "was" price included, until the next."""
    out: list[Day] = []
    for a, b in zip(series, series[1:] + [None]):
        out.append(a)
        if b is None:
            break
        d = a.day + timedelta(1)
        while d < b.day:
            out.append(Day(d, a.price, a.reference))
            d += timedelta(1)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m pricewise_ml.discounts",
                                 description="Checks the discounts in one product's price history.")
    ap.add_argument("history", type=Path, help="CSV (date,price,was) or JSON list of {date, price, was}")
    ap.add_argument("--fill", action="store_true", help="each row holds until the next (a history of price changes)")
    args = ap.parse_args(argv)
    try:
        series = load(args.history)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if not series:
        print("error: the history is empty", file=sys.stderr)
        return 1
    if args.fill:
        series = fill(series)
    found = check(series)

    def plain(c: Claim) -> dict:
        d = asdict(c)
        d["start"], d["end"] = c.start.isoformat(), c.end.isoformat()
        for f in d["flags"]:
            f["day"] = f["day"].isoformat()
        d["verdict"] = "suspicious" if c.flags else ("looks genuine" if c.checked else "unchecked: too little history before it")
        return d

    result = {
        "history": {"from": series[0].day.isoformat(), "to": series[-1].day.isoformat(), "days": len(series)},
        "claims": [plain(c) for c in found],
        "summary": {"claims": len(found), "suspicious": sum(bool(c.flags) for c in found),
                    "unchecked": sum(not c.checked and not c.flags for c in found)},
    }
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(result, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
