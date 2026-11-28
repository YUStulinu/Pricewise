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
    assert [(d.price, d.reference) for d in load(f)] == [(1299.0, None), (1199.5, 1299.0), (1099.99, None), (999.5, None)]

    bad = tmp_path / "bad.csv"
    for text, message in [("date,price\n2026-06-01,\n", "no price"),
                          ("date,price\n01.06.2026,10\n", "not YYYY-MM-DD"),
                          ("date,price\n2026-06-01,10\n2026-06-01,11\n", "appears twice"),
                          ("date,price\n2026-06-01,-5\n", "above 0")]:
        bad.write_text(text, encoding="utf-8")
        assert main([str(bad)]) == 1
        assert message in capsys.readouterr().err
