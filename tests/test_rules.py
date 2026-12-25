from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.models import Consciousness, Drug, LabFlag, LabTest, Vitals
from app.services.drug_rules import CROSS_REACTIVE, DUPLICATE_CLASSES, INGREDIENTS, INTERACTIONS
from app.services.early_warning import current_score, news2
from app.services.lab_flags import evaluate
from app.services.safety import check

_ids = iter(range(1, 10_000))


def drug(name, generic=None):
    return Drug(id=next(_ids), name=name, generic_name=generic)


def found(report):
    return {(a.kind, a.severity) for a in report.alerts}


# ---------------------------------------------------------------- prescribing

def test_every_rule_names_a_known_ingredient_or_class():
    known = set(INGREDIENTS) | {c for _, classes in INGREDIENTS.values() for c in classes}
    used = {t for rule in INTERACTIONS for t in rule[:2]} | set(DUPLICATE_CLASSES) | {c for pair in CROSS_REACTIVE for c in pair}
    assert used <= known


@pytest.mark.parametrize("allergies, name, generic, expected", [
    ("Penicillin", "Amoxil", "Amoxicillin", {("allergy", "critical")}),
    ("penicillins (rash)", "Augmentin", None, {("allergy", "critical")}),
    ("Amoxicillin", "Ampiclox", None, {("allergy", "critical")}),
    ("Penicillin", "Rocephin", "Ceftriaxone", {("allergy", "warning")}),
    ("Sulfa drugs", "Septrin", "Co-trimoxazole", {("allergy", "critical")}),
    ("Sulphur drugs", "Septrin", "Sulphamethoxazole/Trimethoprim", {("allergy", "critical")}),
    ("Aspirin", "Brufen", "Ibuprofen", {("allergy", "critical")}),
    ("Latex, Brufen", "Diclofenac", "Diclofenac sodium", {("allergy", "critical")}),
    ("Obscurol", "Obscurol", None, {("allergy", "critical")}),
    ("Penicillin", "Panadol", "Paracetamol", set()),
    ("Sulfa drugs", "Fefol", "Ferrous sulphate", set()),
    ("ferrous sulphate", "Septrin", "Co-trimoxazole", set()),
    ("Nystatin", "Lipitor", "Atorvastatin", set()),
    ("None known", "Amoxil", "Amoxicillin", set()),
    ("NKDA", "Amoxil", "Amoxicillin", set()),
    ("No known drug allergies", "Amoxil", "Amoxicillin", set()),
    (None, "Amoxil", "Amoxicillin", set()),
])
def test_allergies(allergies, name, generic, expected):
    assert found(check([drug(name, generic)], [], allergies)) == expected


@pytest.mark.parametrize("a, b, expected", [
    (("Warfarin",), ("Brufen", "Ibuprofen"), {("interaction", "critical")}),
    (("Coartem", "Artemether/Lumefantrine"), ("Cipro", "Ciprofloxacin"), {("interaction", "warning")}),
    (("Brufen", "Ibuprofen"), ("Diclofenac", "Diclofenac sodium"), {("duplicate", "warning")}),
    (("Panadol", "Paracetamol"), ("Calpol", "Paracetamol"), {("duplicate", "warning")}),
    (("Rocephin", "Ceftriaxone"), ("Calcium gluconate",), {("interaction", "critical")}),
    (("Losartan", "Losartan potassium"), ("Spironolactone",), {("interaction", "warning")}),
    (("Panadol", "Paracetamol"), ("Losec", "Omeprazole"), set()),
    (("Diclofenac", "Diclofenac potassium"), ("Enalapril",), {("interaction", "warning")}),
])
def test_pairs_in_either_order_and_against_current_medicines(a, b, expected):
    x, y = drug(*a), drug(*b)
    reports = [check([x, y], [], None), check([y, x], [], None), check([x], [y], None), check([y], [x], None)]
    assert all(found(r) == expected for r in reports)
    assert len({frozenset(al.key for al in r.alerts) for r in reports}) == 1  # an override carries over


def test_what_cannot_be_checked_is_reported():
    report = check([drug("Mystery Tonic")], [], "Latex")
    assert not report.alerts
    assert any("latex" in u for u in report.unchecked) and any("Mystery Tonic" in u for u in report.unchecked)


# ---------------------------------------------------------------- NEWS2

ADULT, CHILD = date(1980, 1, 1), date(2019, 1, 1)
NORMAL = dict(respiratory_rate=16, spo2=98, on_oxygen=False, systolic=120, pulse=70,
              consciousness=Consciousness.ALERT, temperature=Decimal("37.0"))


def vitals(**changes):
    return Vitals(recorded_at=datetime(2026, 12, 1, tzinfo=timezone.utc), **{**NORMAL, **changes})


@pytest.mark.parametrize("field, points", [
    ("respiratory_rate", {8: 3, 9: 1, 11: 1, 12: 0, 20: 0, 21: 2, 24: 2, 25: 3}),
    ("spo2", {91: 3, 92: 2, 93: 2, 94: 1, 95: 1, 96: 0}),
    ("on_oxygen", {True: 2, False: 0}),
    ("systolic", {90: 3, 91: 2, 100: 2, 101: 1, 110: 1, 111: 0, 219: 0, 220: 3}),
    ("pulse", {40: 3, 41: 1, 50: 1, 51: 0, 90: 0, 91: 1, 110: 1, 111: 2, 130: 2, 131: 3}),
    ("consciousness", {c: (0 if c == Consciousness.ALERT else 3) for c in Consciousness}),
    ("temperature", {"35.0": 3, "35.1": 1, "36.0": 1, "36.1": 0, "38.0": 0, "38.1": 1, "39.0": 1, "39.1": 2}),
])
def test_news2_matches_the_published_chart(field, points):
    for value, expected in points.items():
        value = Decimal(value) if field == "temperature" else value
        assert news2(vitals(**{field: value}), ADULT).total == expected, (field, value)


@pytest.mark.parametrize("changes, level", [
    ({}, "low"), ({"pulse": 95, "spo2": 95}, "low"), ({"systolic": 85}, "low_medium"),
    ({"on_oxygen": True, "pulse": 115, "spo2": 95}, "medium"),
    ({"on_oxygen": True, "pulse": 115, "respiratory_rate": 28}, "high"),
    ({"consciousness": None}, "incomplete"),
])
def test_news2_levels(changes, level):
    assert news2(vitals(**changes), ADULT).level == level


def test_news2_is_not_used_for_children_or_weight_only():
    assert news2(vitals(), CHILD) is None
    assert news2(Vitals(recorded_at=datetime.now(timezone.utc), weight_kg=70), ADULT) is None


def test_a_partial_recheck_does_not_hide_a_worse_full_score():
    bad = vitals(respiratory_rate=28, pulse=135, on_oxygen=True)
    recheck = Vitals(recorded_at=datetime.now(timezone.utc), temperature=Decimal("37"))
    assert current_score([recheck, bad], ADULT).total == 8
    assert current_score([vitals(), bad], ADULT).total == 0


# ---------------------------------------------------------------- lab flags

def lab(reference=None, unit="mmol/L", **limits):
    return LabTest(reference_range=reference, unit=unit, **{k: Decimal(v) for k, v in limits.items()})


GLUCOSE = dict(reference="3.9–7.8", critical_low="2.8", critical_high="25")


@pytest.mark.parametrize("test, result, flag", [
    (lab(**GLUCOSE), "5.2", LabFlag.NORMAL), (lab(**GLUCOSE), "3.9", LabFlag.NORMAL), (lab(**GLUCOSE), "3.8", LabFlag.LOW),
    (lab(**GLUCOSE), "7.9 mmol/L", LabFlag.HIGH), (lab(**GLUCOSE), "2.8", LabFlag.CRITICAL_LOW),
    (lab(**GLUCOSE), "25", LabFlag.CRITICAL_HIGH), (lab(**GLUCOSE), ">30", LabFlag.CRITICAL_HIGH),
    (lab(**GLUCOSE), "<1", LabFlag.CRITICAL_LOW), (lab(**GLUCOSE), "<5", None),
    (lab(**GLUCOSE), "95 mg/dL", None), (lab(**GLUCOSE), "5,2", None), (lab(**GLUCOSE), "5.2 / 6.1", None),
    (lab("< 5.7", "%"), "5.7", LabFlag.HIGH), (lab("< 5.7", "%"), "5.6 %", LabFlag.NORMAL),
    (lab("0–20", ref_low="0", ref_high="10"), "15", LabFlag.HIGH),
    (lab("150-450", None), "1,200", LabFlag.HIGH),
    (lab("TC < 5.2"), "6.0", None), (lab("Hb 12–17 g/dL; WBC 4–11", None), "Hb 9.1, WBC 12", None),
    (lab("Negative", None), "Negative", LabFlag.NORMAL), (lab("Negative", None), "POSITIVE (++)", LabFlag.ABNORMAL),
    (lab("Non-reactive", None), "Non-reactive.", LabFlag.NORMAL), (lab("Non-reactive", None), "Reactive", LabFlag.ABNORMAL),
    (lab("No parasites seen", None), "P. falciparum ++", None), (lab(None, None), "O positive", None),
])
def test_lab_flags(test, result, flag):
    assert evaluate(test, result) is flag
