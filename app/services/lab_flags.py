"""Work out whether a released result is low, high or critical from the test's limits.

Only a single number, or a plain positive/negative, is judged. Panels typed as text ("Hb 9.1, WBC 12…")
come back as None and stay the technician's call.
"""
import re
from dataclasses import dataclass
from decimal import Decimal

from ..models import LabFlag, LabTest

_NUM = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+"
_RESULT = re.compile(rf"^([<>≤≥]?)\s*({_NUM})\s*(.*)$")
_BETWEEN = re.compile(rf"^({_NUM})\s*(?:–|-|—|to)\s*({_NUM})$")
_BELOW = re.compile(rf"^(<|≤|<=|up to)\s*({_NUM})$")
_ABOVE = re.compile(rf"^(>|≥|>=)\s*({_NUM})$")

_NEGATIVE = {"negative", "neg", "non-reactive", "non reactive", "nonreactive", "not detected", "none seen", "nil", "nil abnormal",
             "no parasites seen", "no mps seen", "no malaria parasites seen", "no ova or cysts seen", "no ova/cysts seen", "normal"}
_POSITIVE = re.compile(r"^(weak(ly)? )?(positive|pos|reactive|detected|seen)\b|^\+")


@dataclass(frozen=True)
class Range:
    low: Decimal | None = None
    high: Decimal | None = None
    strict: bool = False  # "< 5.7" means 5.7 itself is already out of range


def _d(text: str) -> Decimal:
    return Decimal(text.replace(",", ""))


def parse_range(text: str | None) -> Range | None:
    """Limits from a reference range written as "3.9–7.8", "< 5.7" or "> 40"."""
    t = (text or "").strip().lower()
    if m := _BETWEEN.match(t):
        low, high = _d(m[1]), _d(m[2])
        return Range(low, high) if low <= high else None
    if m := _BELOW.match(t):
        return Range(high=_d(m[2]), strict=m[1] == "<")
    if m := _ABOVE.match(t):
        return Range(low=_d(m[2]), strict=m[1] == ">")
    return None


def limits(test: LabTest) -> Range | None:
    """The numeric limits set on the test, else whatever its written reference range says."""
    if test.ref_low is not None or test.ref_high is not None:
        return Range(test.ref_low, test.ref_high)
    return parse_range(test.reference_range)


def evaluate(test: LabTest, result: str) -> LabFlag | None:
    """The flag for a result, or None when it can't be judged automatically."""
    text = re.sub(r"\s+", " ", result.strip())
    if m := _RESULT.match(text):
        return _evaluate_number(test, m[1], _d(m[2]), m[3])
    if (test.reference_range or "").strip().lower() in _NEGATIVE:
        t = text.lower().rstrip(".")
        if t in _NEGATIVE:
            return LabFlag.NORMAL
        if _POSITIVE.match(t):
            return LabFlag.ABNORMAL
    return None


def _evaluate_number(test: LabTest, sign: str, value: Decimal, trailing: str) -> LabFlag | None:
    if trailing.strip().lower() not in ("", (test.unit or "").lower()):
        return None  # another unit, or more than one value
    below, above = sign in ("<", "≤"), sign in (">", "≥")
    if test.critical_low is not None and not above and value <= test.critical_low:
        return LabFlag.CRITICAL_LOW
    if test.critical_high is not None and not below and value >= test.critical_high:
        return LabFlag.CRITICAL_HIGH
    r = limits(test)
    if r is None:
        return None
    if below or above:
        # "<5" or ">30" is only a bound: judge it when the whole side it covers falls in one band.
        if below and r.low is not None:
            return LabFlag.LOW if value <= r.low else None
        if above and r.high is not None:
            return LabFlag.HIGH if value >= r.high else None
        inside = (r.high is None or value <= r.high) if below else (r.low is None or value >= r.low)
        return LabFlag.NORMAL if inside else None
    if r.low is not None and (value < r.low or (r.strict and value == r.low)):
        return LabFlag.LOW
    if r.high is not None and (value > r.high or (r.strict and value == r.high)):
        return LabFlag.HIGH
    return LabFlag.NORMAL
