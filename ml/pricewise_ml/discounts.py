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
import io
import json
import re
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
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
    if value is None or str(value).strip() in ("", "-", "n/a", "N/A"):
        return None
    # Currency signs and codes around the number ("€1,299.00", "1.299,00 lei", "USD 49.99").
    s = re.sub(r"[^\d.,\-]", "", str(value))
    if "," in s and "." in s:
        # "1.299,00" (European) and "1,299.00" (English): the last mark is the decimal one.
        thousands = "." if s.rfind(",") > s.rfind(".") else ","
        s = s.replace(thousands, "")
    else:
        # One kind of mark: several of them, or one before exactly three digits, separate thousands
        # ("1,299", "1.299.000"); otherwise it is the decimal mark ("12,99").
        for sep in ",.":
            parts = s.split(sep)
            if len(parts) > 2 or (len(parts) == 2 and len(parts[1]) == 3):
                s = s.replace(sep, "")
    s = s.replace(",", ".")
    try:
        x = float(s)
    except ValueError:
        raise ValueError(f"{where}: {what} {value!r} is not a number") from None
    if x <= 0:
        raise ValueError(f"{where}: {what} must be above 0, not {value!r}")
    return x


# Column names as price trackers and spreadsheets write them, lower case.
DATE_COLUMNS = ("date", "day", "time", "timestamp", "datetime", "datum", "data", "fecha", "date/time")
PRICE_COLUMNS = ("price", "current price", "amazon", "new", "value", "cost", "preis", "prix", "precio", "prezzo", "pret", "preț")
WAS_COLUMNS = ("was", "was price", "list price", "reference", "reference price", "rrp", "msrp", "old price", "strikethrough")
DATE_FORMATS = {"iso": None, "dmy": "%d/%m/%Y", "mdy": "%m/%d/%Y"}


def _column(names: list[str], wanted: tuple[str, ...], given: str | None, what: str) -> str | None:
    if given:
        if given.lower() not in names:
            raise ValueError(f"no column {given!r}; the columns are {', '.join(names)}")
        return given.lower()
    return next((n for n in wanted if n in names), None)


def _when(value: str, fmt: str | None, where: str) -> tuple[date, bool]:
    """The day, and whether the value had a time of day too (several prices a day are then fine)."""
    s = str(value).strip()
    try:
        if fmt:
            return datetime.strptime(s.split(" ")[0], fmt).date(), " " in s
        if re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", s.split(" ")[0]):  # 20.11.2026
            return datetime.strptime(s.split(" ")[0], "%d.%m.%Y").date(), " " in s
        if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", s.split(" ")[0]):
            raise ValueError("ambiguous")
        if re.fullmatch(r"\d{10}(\.\d+)?|\d{13}", s):  # unix seconds or milliseconds
            t = float(s) / (1000 if len(s) == 13 else 1)
            return datetime.fromtimestamp(t, timezone.utc).date(), True
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d.date(), len(s) > 10
    except ValueError as e:
        if str(e) == "ambiguous":
            raise ValueError(f"{where}: date {s!r} could be day/month or month/day: give --date-format dmy or mdy") from None
        raise ValueError(f"{where}: date {s!r} is not a date (YYYY-MM-DD, DD.MM.YYYY, a timestamp, or --date-format)") from None


def load(path: Path, price_column: str | None = None, date_format: str | None = None) -> tuple[list[Day], dict]:
    """One product's history, sorted by day, and notes on what was read. Takes a CSV (any of the
    usual column names, comma, semicolon or tab separated) or a JSON list of objects, as price
    trackers and spreadsheets export them:
    - rows with no price (out of stock) are skipped and counted;
    - with times of day, several prices on one day leave the last one;
    - a day given twice without a time is an error, since it is unclear which price held."""
    if path.suffix.lower() == ".json":
        rows = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError(f"{path}: want a JSON list of {{date, price, was}}")
    else:
        text = path.read_text(encoding="utf-8-sig")
        first = text.splitlines()[0] if text else ""
        delim = max(",;\t", key=first.count) if first else ","
        rows = list(csv.DictReader(io.StringIO(text, newline=""), delimiter=delim))
    if not rows:
        return [], {"rows": 0}
    names = list(dict.fromkeys(str(k).strip().lower() for r in rows for k in r.keys() if k is not None))  # JSON rows may differ
    dcol = _column(names, DATE_COLUMNS, None, "date")
    pcol = _column(names, PRICE_COLUMNS, price_column, "price")
    wcol = _column(names, WAS_COLUMNS, None, "was")
    if dcol is None or pcol is None:
        raise ValueError(f"{path.name}: want a date and a price column (found: {', '.join(names)}); "
                         "name the price one with --price-column")
    fmt = DATE_FORMATS[date_format] if date_format else None
    days: dict[date, tuple[Day, bool]] = {}
    skipped = 0
    for n, r in enumerate(rows, 1):
        where = f"{path.name} row {n}"
        r = {str(k).strip().lower(): v for k, v in r.items() if k is not None}
        day, timed = _when(r.get(dcol, ""), fmt, where)
        price = _number(r.get(pcol), "price", where)
        if price is None:
            skipped += 1
            continue
        if day in days and not (timed and days[day][1]):
            raise ValueError(f"{where}: {day} appears twice")
        days[day] = (Day(day, price, _number(r.get(wcol), "was price", where) if wcol else None), timed)
    notes = {"rows": len(rows), "date_column": dcol, "price_column": pcol, "was_column": wcol,
             "skipped_without_price": skipped}
    return [days[d][0] for d in sorted(days)], notes


def claim(series: list[Day], was: float, since: date, price: float | None = None) -> list[Day]:
    """The discount the shop shows now: "was" price `was` on every day from `since`. With `price`
    (today's price) and `since` after the history's last day, that day is added."""
    if series and since > series[-1].day and price is not None:
        series = series + [Day(since, price, None)]
    if not series or since > series[-1].day:
        raise ValueError(f"--since {since} is after the last day of the history (give --price, today's price)")
    return [Day(d.day, d.price, was) if d.day >= since else d for d in series]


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
    ap.add_argument("history", type=Path,
                    help="CSV or JSON: a date and a price column (the usual names, or --price-column), and optionally a was column")
    ap.add_argument("--fill", action="store_true", help="each row holds until the next (a history of price changes)")
    ap.add_argument("--price-column", help="the column with the price (e.g. Amazon, New, or the shop's name)")
    ap.add_argument("--date-format", choices=["iso", "dmy", "mdy"], help="for dates like 03/04/2026: dmy or mdy")
    ap.add_argument("--was", type=float, help="the crossed-out price the shop shows now")
    ap.add_argument("--since", type=date.fromisoformat, help="the day that discount started (YYYY-MM-DD)")
    ap.add_argument("--price", type=float, help="the discounted price now, when the history ends before --since")
    args = ap.parse_args(argv)
    if (args.was is None) != (args.since is None):
        print("error: --was and --since go together", file=sys.stderr)
        return 1
    try:
        series, notes = load(args.history, args.price_column, args.date_format)
        if series and args.fill:
            series = fill(series)
        if series and args.was is not None:
            series = claim(series, args.was, args.since, args.price)
            if args.fill:
                series = fill(series)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if not series:
        print("error: the history is empty", file=sys.stderr)
        return 1
    found = check(series)

    def plain(c: Claim) -> dict:
        d = asdict(c)
        d["start"], d["end"] = c.start.isoformat(), c.end.isoformat()
        for f in d["flags"]:
            f["day"] = f["day"].isoformat()
        d["verdict"] = "suspicious" if c.flags else ("looks genuine" if c.checked else "unchecked: too little history before it")
        return d

    result = {
        "history": {"from": series[0].day.isoformat(), "to": series[-1].day.isoformat(), "days": len(series), "read": notes},
        "claims": [plain(c) for c in found],
        "summary": {"claims": len(found), "suspicious": sum(bool(c.flags) for c in found),
                    "unchecked": sum(not c.checked and not c.flags for c in found)},
    }
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(result, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
