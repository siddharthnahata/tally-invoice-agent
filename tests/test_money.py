from decimal import Decimal

import pytest

from tia import money as M


@pytest.mark.parametrize("raw,expected", [
    ("26568.00", Decimal("26568.00")),
    ("1,23,456.78", Decimal("123456.78")),
    ("₹ 13,96,896.00", Decimal("1396896.00")),
    ("Rs. 500", Decimal("500")),
    ("Rs500/-", Decimal("500")),
    ("INR 1,000.5", Decimal("1000.5")),
    ("-0.40", Decimal("-0.40")),
    ("−0.40", Decimal("-0.40")),
    ("(0.40)", Decimal("-0.40")),
    ("0.40-", Decimal("-0.40")),
    ("+0.10", Decimal("0.10")),
    (".5", Decimal("0.5")),
    ("291.4974", Decimal("291.4974")),
    (42, Decimal(42)),
    (Decimal("1.234"), Decimal("1.234")),
])
def test_dec_parses(raw, expected):
    assert M.dec(raw) == expected


@pytest.mark.parametrize("bad", ["", "abc", "1.2.3", "12a", "--5", None, [1], Decimal("NaN"), Decimal("Infinity"), True])
def test_dec_rejects(bad):
    with pytest.raises(M.MoneyError):
        M.dec(bad)


def test_float_is_refused_everywhere():
    for fn in (M.dec, M.to_paise, M.has_sub_paise):
        with pytest.raises(M.MoneyError, match="float"):
            fn(0.1)
    with pytest.raises(M.MoneyError):
        M.fmt(1.5)
    with pytest.raises(M.MoneyError):
        M.fmt_inr(True)


@pytest.mark.parametrize("raw,paise", [
    ("26568.00", 2656800),
    ("291.4974", 29150),    # 4-decimal tax: HALF_UP to the paisa
    ("291.495", 29150),     # tie rounds up
    ("291.4949", 29149),
    ("-0.005", -1),         # HALF_UP is away from zero on ties
    ("0", 0),
    (7, 700),
])
def test_to_paise(raw, paise):
    assert M.to_paise(raw) == paise


def test_has_sub_paise():
    assert M.has_sub_paise("291.4974")
    assert not M.has_sub_paise("291.50")
    assert not M.has_sub_paise("291.5000")
    assert not M.has_sub_paise(10)


def test_fmt_and_from_paise():
    assert M.fmt(2656800) == "26568.00"
    assert M.fmt(-40) == "-0.40"
    assert M.fmt(0) == "0.00"
    assert M.from_paise(5) == Decimal("0.05")


@pytest.mark.parametrize("paise,text", [
    (139689600, "₹13,96,896.00"),
    (2656800, "₹26,568.00"),
    (99900, "₹999.00"),
    (100000, "₹1,000.00"),
    (40, "₹0.40"),
    (-40, "-₹0.40"),
    (123456789000, "₹1,23,45,67,890.00"),
    (0, "₹0.00"),
])
def test_fmt_inr(paise, text):
    assert M.fmt_inr(paise) == text


def test_fmt_inr_without_symbol():
    assert M.fmt_inr(131927461, symbol=False) == "13,19,274.61"


def test_mul_qty_rate():
    assert M.mul("29.520", "900.00") == 2656800
    assert M.mul("26.800", "815.00") == 2184200
    assert M.mul("1.333", "3.335") == 445  # 4.445555 -> 4.45


def test_pct():
    assert M.pct(2656800, "2.5") == 66420     # CGST 2.5% of 26,568.00
    assert M.pct(2184200, "2.5") == 54605     # 546.05
    assert M.pct(425800, "18") == 76644       # 18% of 4,258.00 = 766.44 (bill printed 766)
    assert M.pct(161943, "18") == 29150       # 291.4974 -> 291.50
    assert M.pct(100, 0) == 0


def test_round_to_rupee():
    assert M.round_to_rupee(2789640) == 2789600
    assert M.round_to_rupee(2789650) == 2789700
    assert M.round_to_rupee(50) == 100
    assert M.round_to_rupee(49) == 0
    assert M.round_to_rupee(-50) == -100


def test_total_skips_blanks():
    assert M.total(["664.20", None, "", "664.20", 0]) == 132840


# ---- round-off: the cases the spec requires ----

def test_round_off_minus_40_paise():
    # Kestrel: 26,568.00 + CGST 664.20 + SGST 664.20 = 27,896.40, printed 27,896.00
    r = M.round_off("27896.00", "26568.00", "664.20", "664.20", "0.00", "0.00")
    assert (r.total, r.computed, r.paise) == (2789600, 2789640, -40)
    assert r.amount == "-0.40" and r.severity is None


def test_round_off_plus_50_paise_is_not_a_warning():
    r = M.round_off("105.00", "100.00", "2.25", "2.25")
    assert r.paise == 50 and r.severity is None


def test_round_off_51_paise_warns():
    r = M.round_off("105.00", "100.00", "2.25", "2.24")
    assert r.paise == 51 and r.severity == "warn"


def test_round_off_zero():
    r = M.round_off("1180.00", "1000.00", "90.00", "90.00", None, "")
    assert r.paise == 0 and r.amount == "0.00" and r.severity is None


def test_round_off_four_decimal_tax():
    # IGST printed as 291.4974: rounded HALF_UP to 291.50 first, then round-off recomputed.
    assert M.has_sub_paise("291.4974")
    r = M.round_off("1911.00", "1619.43", "291.4974")
    assert r.computed == 191093 and r.paise == 7


def test_round_off_bill_off_by_one_rupee_is_allowed_with_warning():
    # Shri Kaveri #279: taxable 4,258 + CGST 383 + SGST 383 = 5,024, printed total 5,023
    r = M.round_off("5023.00", "4258.00", "383.00", "383.00")
    assert r.paise == -100 and r.severity == "warn"


def test_round_off_above_one_rupee_blocks():
    r = M.round_off("5021.00", "4258.00", "383.00", "383.00")
    assert r.paise == -300 and r.severity == "block"
    assert M.round_off("101.01", "100.00").severity == "block"


def test_round_off_igst_bill():
    r = M.round_off("27896.00", "26568.00", "0.00", "0.00", "1328.40")
    assert r.paise == -40 and r.severity is None


# ---- voucher balance guard ----

def test_assert_balanced_ok():
    # Tally convention: debits negative, credits positive; sum must be exactly zero.
    M.assert_balanced([-2656800, -66420, -66420, 40, 2789600])
    M.assert_balanced([])


def test_assert_balanced_raises_on_one_paisa():
    with pytest.raises(M.UnbalancedVoucher, match="₹0.01"):
        M.assert_balanced([-2656800, -66420, -66420, 2789600 + 41])


def test_assert_balanced_refuses_non_int():
    with pytest.raises(M.MoneyError):
        M.assert_balanced([Decimal("1.00"), -100])


def test_indian_grouping():
    assert M.indian_grouping("1") == "1"
    assert M.indian_grouping("1234") == "1,234"
    assert M.indian_grouping("12345678") == "1,23,45,678"
