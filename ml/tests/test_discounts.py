import json
from datetime import date, timedelta

from pricewise_ml.discounts import Day, check, fill, load, main

START = date(2026, 6, 1)


def series(prices, refs=None):
    refs = refs or {}
    return [Day(START + timedelta(i), p, refs.get(i)) for i, p in enumerate(prices) if p is not None]


def kinds(s):
    return [sorted(f.kind for f in c.flags) for c in check(s)]


def test_genuine_discount_passes():
    prices = [100.0] * 50 + [79.0] * 10
    refs = {i: 100.0 for i in range(50, 60)}
    assert kinds(series(prices, refs)) == [[]]


def test_short_inflation_breaks_the_30_day_rule():
    prices = [100.0] * 40 + [129.0] * 14 + [99.0] * 10
    refs = {i: 129.0 for i in range(54, 64)}
    assert kinds(series(prices, refs)) == [["above_30_day_low", "inflate_then_drop"]]


def test_long_inflation_is_legal_on_paper_but_caught():
    prices = [100.0] * 30 + [130.0] * 40 + [100.0] * 10
    refs = {i: 130.0 for i in range(70, 80)}
    assert kinds(series(prices, refs)) == [["inflate_then_drop"]]


def test_never_charged():
    prices = [100.0] * 60
    refs = {i: 149.0 for i in range(45, 55)}
    assert kinds(series(prices, refs)) == [["above_30_day_low", "never_charged"]]


def test_missing_days_do_not_split_a_discount_or_hide_it():
    prices = [100.0] * 40 + [129.0] * 14 + [99.0, None, 99.0, 99.0]
    prices = [None if i % 9 == 4 else p for i, p in enumerate(prices)]  # some days could not be read
    refs = {i: 129.0 for i in range(54, 58)}
    out = check(series(prices, refs))
    assert len(out) == 1 and "above_30_day_low" in [f.kind for f in out[0].flags]


def test_too_little_history_is_unchecked_not_flagged():
    prices = [100.0] * 10 + [80.0] * 5
    refs = {i: 140.0 for i in range(10, 15)}
    [claim] = check(series(prices, refs))
    assert claim.flags == [] and not claim.checked


def test_a_small_price_step_is_not_inflation():
    prices = [100.0] * 30 + [104.0] * 40 + [100.0] * 10
    refs = {i: 104.0 for i in range(70, 80)}
    assert kinds(series(prices, refs)) == [[]]


# --- the command line, on a history of price changes (as price-history sites keep it) ---

CHANGES = """date,price,was
2026-06-01,100.00,
2026-07-01,130.00,
2026-08-10,100.00,130.00
2026-08-20,100.00,
"""


def test_a_change_history_needs_fill_to_be_checked(tmp_path, capsys):
    f = tmp_path / "h.csv"
    f.write_text(CHANGES, encoding="utf-8")
    assert main([str(f)]) == 0
    sparse = json.loads(capsys.readouterr().out)
    assert sparse["summary"] == {"claims": 1, "suspicious": 0, "unchecked": 1}  # 4 rows: too few to judge

    assert main([str(f), "--fill"]) == 0
    filled = json.loads(capsys.readouterr().out)
    [claim] = filled["claims"]
    assert [x["kind"] for x in claim["flags"]] == ["inflate_then_drop"]  # held over 30 days: legal on paper
    assert claim["verdict"] == "suspicious" and claim["start"] == "2026-08-10"
    assert filled["history"]["days"] == 81


def test_fill_carries_the_was_price_until_the_next_change():
    s = fill([Day(START, 90.0, 120.0), Day(START + timedelta(3), 120.0, None)])
    assert [(d.price, d.reference) for d in s] == [(90.0, 120.0)] * 3 + [(120.0, None)]


def test_json_history_and_bad_input(tmp_path, capsys):
    f = tmp_path / "h.json"
    f.write_text(json.dumps([{"date": "2026-06-01", "price": "1.299,00"}, {"date": "2026-06-02", "price": "1,199.50", "was": 1299},
                             {"date": "2026-06-03", "price": "1 099,99"}, {"date": "2026-06-04", "price": "999,5"}]))
    assert [(d.price, d.reference) for d in load(f)[0]] == [(1299.0, None), (1199.5, 1299.0), (1099.99, None), (999.5, None)]

    bad = tmp_path / "bad.csv"
    for text, message in [("date,price\n2026-06-01,\n", "the history is empty"),
                          ("date,price\n2026-13-45,10\n", "is not a date"),
                          ("date,price\n03/04/2026,10\n", "--date-format"),
                          ("when,cost\n2026-06-01,10\n", "--price-column"),
                          ("date,price\n2026-06-01,10\n2026-06-01,11\n", "appears twice"),
                          ("date,price\n2026-06-01,-5\n", "above 0")]:
        bad.write_text(text, encoding="utf-8")
        assert main([str(bad)]) == 1
        assert message in capsys.readouterr().err


def test_a_price_tracker_export_and_the_shops_claim_today(tmp_path, capsys):
    """A tracker's export (semicolons, currency signs, several readings a day, out-of-stock gaps)
    with the discount the shop shows now, given on the command line."""
    rows = ["Date;Amazon;New"]
    d = date(2026, 9, 1)
    while d < date(2026, 11, 20):
        price = "€399,00" if d < date(2026, 11, 1) else "€529,00"  # raised three weeks before the sale
        rows.append(f"{d.isoformat()} 08:00:00;{price};€410,00")
        rows.append(f"{d.isoformat()} 20:00:00;{'' if d.day == 15 else price};")
        d += timedelta(1)
    f = tmp_path / "keepa.csv"
    f.write_text("\n".join(rows) + "\n", encoding="utf-8")
    series, notes = load(f)
    assert notes["price_column"] == "amazon" and notes["date_column"] == "date" and notes["skipped_without_price"] == 3
    assert series[0].price == 399.0 and series[-1].price == 529.0 and len(series) == 80

    assert main([str(f), "--was", "529", "--since", "2026-11-20", "--price", "399"]) == 0
    out = json.loads(capsys.readouterr().out)
    flags = {x["kind"] for x in out["claims"][0]["flags"]}
    assert "above_30_day_low" in flags and out["summary"]["suspicious"] == 1

    # Another shop's column, and day-first dates.
    g = tmp_path / "sheet.csv"
    g.write_text("Datum,Shop A,Shop B\n01/09/2026,10,12\n02/09/2026,10,12\n", encoding="utf-8")
    assert [x.price for x in load(g, "Shop B", "dmy")[0]] == [12.0, 12.0]
    assert load(g, "Shop B", "dmy")[0][0].day == date(2026, 9, 1)
    assert main([str(g), "--was", "20"]) == 1 and "go together" in capsys.readouterr().err


def test_thousands_and_decimal_marks():
    from pricewise_ml.discounts import _number
    for text, value in [("1,299", 1299), ("1.299.000", 1299000), ("12,99", 12.99), ("€1,299.00", 1299), ("1.299,00 lei", 1299),
                        ("USD 49.99", 49.99), ("999,5", 999.5)]:
        assert _number(text, "price", "t") == value, text
