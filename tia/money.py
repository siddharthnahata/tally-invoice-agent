"""Money helpers. Rule (CLAUDE.md #2): money is never a float.

Amounts travel as strings in invoices.json ("26568.00"), are parsed exactly with
Decimal, and are added up as integer paise. Rounding is always ROUND_HALF_UP.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Iterable, Union

Number = Union[str, int, Decimal]

PAISA = Decimal("0.01")
ROUND_OFF_WARN_PAISE = 50    # above ₹0.50: unusual, warn
ROUND_OFF_BLOCK_PAISE = 100  # above ₹1.00: block and ask the user


class MoneyError(ValueError):
    """A value could not be read as an amount."""


class UnbalancedVoucher(ValueError):
    """Debits and credits of a voucher differ. Never post such a voucher."""


_CURRENCY = re.compile(r"(₹|\bRs\.?|\bINR\b|/-)", re.IGNORECASE)


def dec(value: Number) -> Decimal:
    """Parse an amount exactly. Accepts "1,23,456.78", "₹ 500", "(0.40)", "-0.40", "−0.40".

    Floats are refused: by the time a float exists, the paise may already be wrong.
    """
    if isinstance(value, bool):
        raise MoneyError("a boolean is not an amount")
    if isinstance(value, float):
        raise MoneyError(f"float {value!r} refused: pass amounts as str, int or Decimal")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise MoneyError(f"{value} is not a finite amount")
        return value
    if isinstance(value, int):
        return Decimal(value)
    if not isinstance(value, str):
        raise MoneyError(f"cannot read {type(value).__name__} as an amount")
    s = _CURRENCY.sub("", value).replace("−", "-").replace(",", "").replace(" ", "").strip()
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative, s = True, s[1:-1]
    if s.startswith("-"):
        negative, s = not negative, s[1:]
    elif s.startswith("+"):
        s = s[1:]
    if s.endswith("-"):  # "0.40-" as printed by some billing software
        negative, s = not negative, s[:-1]
    if not re.fullmatch(r"\d+(\.\d*)?|\.\d+", s):
        raise MoneyError(f"{value!r} is not an amount")
    try:
        d = Decimal(s)
    except InvalidOperation as e:  # pragma: no cover - regex above already guards this
        raise MoneyError(f"{value!r} is not an amount") from e
    return -d if negative else d


def to_paise(value: Number) -> int:
    """Amount → integer paise, rounding HALF_UP to the paisa (291.4974 → 29150)."""
    return int(dec(value).quantize(PAISA, rounding=ROUND_HALF_UP) * 100)


def has_sub_paise(value: Number) -> bool:
    """True when the printed amount carries more than 2 decimals (e.g. 291.4974)."""
    d = dec(value)
    return d != d.quantize(PAISA, rounding=ROUND_HALF_UP)


def from_paise(paise: int) -> Decimal:
    return (Decimal(_int(paise)) / 100).quantize(PAISA)


def fmt(paise: int) -> str:
    """Paise → the plain string used in invoices.json and Tally XML: "26568.00", "-0.40"."""
    return str(from_paise(paise))


def _int(paise: int) -> int:
    if isinstance(paise, bool) or not isinstance(paise, int):
        raise MoneyError(f"paise must be an int, got {type(paise).__name__}")
    return paise


def indian_grouping(digits: str) -> str:
    """"1396896" → "13,96,896" (last three digits, then pairs)."""
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    pairs = []
    while len(head) > 2:
        pairs.insert(0, head[-2:])
        head = head[:-2]
    if head:
        pairs.insert(0, head)
    return ",".join(pairs + [tail])


def fmt_inr(paise: int, symbol: bool = True) -> str:
    """Paise → "₹13,96,896.00" (Indian grouping); negatives as "-₹0.40"."""
    p = _int(paise)
    sign = "-" if p < 0 else ""
    rupees, ps = divmod(abs(p), 100)
    return f"{sign}{'₹' if symbol else ''}{indian_grouping(str(rupees))}.{ps:02d}"


def mul(a: Number, b: Number) -> int:
    """a × b in paise, HALF_UP (qty × rate → line value)."""
    return to_paise(dec(a) * dec(b))


def pct(base_paise: int, rate: Number) -> int:
    """rate % of an amount in paise, HALF_UP (CGST 2.5% of ₹26,568.00 → 66420)."""
    return to_paise(Decimal(_int(base_paise)) * dec(rate) / Decimal(10000))


def round_to_rupee(paise: int) -> int:
    """Nearest whole rupee, HALF_UP, still in paise (2789640 → 2789600, 50 → 100)."""
    p = _int(paise)
    return int((Decimal(p) / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)) * 100


def total(values: Iterable[Number]) -> int:
    """Sum amounts (strings/ints/Decimals) as paise; None and "" count as zero."""
    return sum(to_paise(v) for v in values if v not in (None, ""))


@dataclass(frozen=True)
class RoundOff:
    """Round-off that makes the printed components add up to the printed total."""

    total: int      # printed bill total, paise
    computed: int   # taxable + taxes + cess as printed, paise
    paise: int      # total - computed

    @property
    def severity(self) -> str | None:
        """None when fine, "warn" above ₹0.50, "block" above ₹1.00 (ask the user)."""
        a = abs(self.paise)
        if a > ROUND_OFF_BLOCK_PAISE:
            return "block"
        if a > ROUND_OFF_WARN_PAISE:
            return "warn"
        return None

    @property
    def amount(self) -> str:
        return fmt(self.paise)


def round_off(bill_total: Number, *components: Number | None) -> RoundOff:
    """Round-off = printed total − Σ printed components, each rounded HALF_UP to the paisa.

    The bill is the source of truth: components are never recomputed here.
    """
    t = to_paise(bill_total)
    c = total(components)
    return RoundOff(total=t, computed=c, paise=t - c)


def assert_balanced(signed_paise: Iterable[int], what: str = "voucher") -> None:
    """Raise UnbalancedVoucher unless the signed amounts add up to exactly zero.

    An explicit raise, not `assert`, so `python -O` cannot switch the check off.
    """
    amounts = [_int(p) for p in signed_paise]
    diff = sum(amounts)
    if diff != 0:
        raise UnbalancedVoucher(f"{what} does not balance: off by {fmt_inr(diff)} across {len(amounts)} lines")
