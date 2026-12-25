"""Prescribing checks: recorded allergies, duplicate therapy and drug interactions.

check() is pure; the two queries it needs are at the bottom. It only knows the drugs in drug_rules.py,
so anything it could not check is reported back rather than passed over in silence.
"""
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from ..models import Drug, Prescription, PrescriptionAlert, PrescriptionItem, PrescriptionStatus, utcnow
from .drug_rules import (
    ALLERGY_CLASS_WORDS, CLASS_LABELS, CROSS_REACTIVE, DUPLICATE_CLASSES, INGREDIENTS, INTERACTIONS,
    STRICT_ALLERGY_CLASSES,
)

CRITICAL, WARNING = "critical", "warning"
MIN_REASON = 5  # characters

_NONE = re.compile(r"^(no|nil|none|nka|nkda|n/a|na|-|no (known )?(drug )?allerg(y|ies)|none known|nil known|unknown|not known)\.?$")
# Too common in drug names, or in how people describe reactions, to identify a drug.
_FILLER = {"allergy", "allergic", "allergies", "drug", "drugs", "medicine", "medicines", "medication", "tablet", "tablets",
           "injection", "syrup", "sodium", "potassium", "calcium", "chloride", "sulfate", "acid", "salts", "normal", "oral",
           "rash", "reaction", "severe", "mild", "with", "from", "known", "after", "when", "swelling", "hives", "itching"}


@dataclass(frozen=True)
class SafetyAlert:
    key: str       # stable identity, so an override applies to exactly what the prescriber saw
    kind: str      # allergy | interaction | duplicate
    severity: str  # critical needs a written reason; warning needs acknowledging
    title: str
    detail: str

    @property
    def is_critical(self) -> bool:
        return self.severity == CRITICAL


@dataclass
class SafetyReport:
    alerts: list[SafetyAlert] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)

    @property
    def critical(self) -> list[SafetyAlert]:
        return [a for a in self.alerts if a.is_critical]

    def as_dict(self) -> dict:
        return {"alerts": [asdict(a) for a in self.alerts], "unchecked": self.unchecked}


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").lower().replace("sulph", "sulf")).strip()


def _has(term: str, text: str) -> bool:
    return re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z])", text) is not None


def _ingredients_in(text: str) -> set[str]:
    return {name for name, (terms, _) in INGREDIENTS.items() if any(_has(t, text) for t in terms)}


def _classes_of(ingredients: set[str]) -> set[str]:
    return {c for i in ingredients for c in INGREDIENTS[i][1]}


def _text(drug: Drug) -> str:
    return _norm(f"{drug.name} {drug.generic_name or ''}")


def ingredients(drug: Drug) -> set[str]:
    return _ingredients_in(_text(drug))


def _classes_named(allergy: str) -> set[str]:
    return {cls for word, cls in ALLERGY_CLASS_WORDS.items() if re.search(rf"(?<![a-z]){word}", allergy)}


def _class_label(cls: str) -> str:
    return CLASS_LABELS.get(cls, cls.replace("_", " "))


def _allergy_terms(allergies: str | None) -> list[str]:
    parts = re.split(r"[,;/\n]|\band\b|&", _norm(allergies))
    return [p for p in (p.strip(" .") for p in parts) if p and not _NONE.match(p)]


def _allergy_alert(drug: Drug, term: str, has: set[str]) -> SafetyAlert | None:
    known = _ingredients_in(term)
    named_classes = _classes_named(term)
    drug_classes = _classes_of(has)

    def alert(severity: str, detail: str) -> SafetyAlert:
        return SafetyAlert(f"allergy:{drug.id}:{term}"[:120], "allergy", severity,
                           f"{drug.name}: patient is allergic to {term}", detail)

    words = {w for w in re.findall(r"[a-z]{4,}", term) if w not in _FILLER}
    if has & known or any(_has(w, _text(drug)) for w in words):
        return alert(CRITICAL, f"{drug.name} contains the drug recorded as an allergy.")
    if shared := drug_classes & named_classes:
        return alert(CRITICAL, f"{drug.name} is a {_class_label(min(shared))}.")
    allergy_classes = named_classes | _classes_of(known)
    if shared := drug_classes & allergy_classes:
        strict = shared & STRICT_ALLERGY_CLASSES
        cls = min(strict or shared)
        return alert(CRITICAL if strict else WARNING, f"Both are in the same class ({_class_label(cls)}).")
    for allergic_to, given in sorted(CROSS_REACTIVE):
        if allergic_to in allergy_classes and given in drug_classes:
            return alert(WARNING, f"Some people allergic to {_class_label(allergic_to)}s also react to {_class_label(given)}s. "
                                  "Avoid if the past reaction was severe.")
    return None


def _pair_alerts(a: Drug, b: Drug, b_active: bool) -> list[SafetyAlert]:
    ia, ib = ingredients(a), ingredients(b)
    pair = "-".join(str(i) for i in sorted((a.id, b.id)))
    other = f"{b.name} (already prescribed)" if b_active else b.name
    out = []
    if a.id == b.id or ia & ib:
        what = ", ".join(sorted(ia & ib)) or a.name
        out.append(SafetyAlert(f"duplicate:{pair}", "duplicate", WARNING, f"Duplicate: {a.name} and {other}",
                               f"Both contain {what}. Check the total daily dose."))
    else:
        for cls in DUPLICATE_CLASSES:
            if cls in _classes_of(ia) and cls in _classes_of(ib):
                out.append(SafetyAlert(f"duplicate:{pair}", "duplicate", WARNING, f"Duplicate therapy: {a.name} and {other}",
                                       f"Both are {_class_label(cls)}s."))
                break
    la, lb = ia | _classes_of(ia), ib | _classes_of(ib)
    for x, y, severity, effect, advice in INTERACTIONS:
        if (x in la and y in lb) or (y in la and x in lb):
            out.append(SafetyAlert(f"interaction:{pair}:{x}+{y}", "interaction", severity, f"{a.name} + {other}",
                                   f"{effect} {advice}"))
    return out


def check(proposed: list[Drug], active: list[Drug], allergies: str | None) -> SafetyReport:
    """Check `proposed` against the allergy record, each other, and the medicines the patient is already on."""
    found: dict[str, SafetyAlert] = {}
    terms = _allergy_terms(allergies)
    for i, drug in enumerate(proposed):
        has = ingredients(drug)
        alerts = [x for x in (_allergy_alert(drug, t, has) for t in terms) if x]
        for other in proposed[i + 1:]:
            alerts += _pair_alerts(drug, other, False)
        for other in active:
            alerts += _pair_alerts(drug, other, True)
        for alert in alerts:
            found.setdefault(alert.key, alert)
    report = SafetyReport(sorted(found.values(), key=lambda a: (not a.is_critical, a.kind, a.title)))
    report.unchecked += [f"Allergy “{t}” isn't a drug the system recognises" for t in terms
                         if not _ingredients_in(t) and not _classes_named(t)
                         and not any(a.key.endswith(f":{t}") for a in report.alerts)]
    names = dict.fromkeys(d.name for d in proposed + active if not ingredients(d))
    report.unchecked += [f"{n} isn't in the interaction list" for n in names]
    return report


# ---------------------------------------------------------------- queries

def _active_items(db: Session, patient_id: int, exclude_rx: int | None, now: datetime) -> list[tuple[Prescription, Drug]]:
    """Medicines whose course is still running: (prescription, drug)."""
    rxs = db.scalars(
        select(Prescription).options(joinedload(Prescription.items).joinedload(PrescriptionItem.drug))
        .where(Prescription.patient_id == patient_id, Prescription.created_at >= now - timedelta(days=400),
               Prescription.status.in_([PrescriptionStatus.PENDING, PrescriptionStatus.DISPENSED]))
        .order_by(Prescription.id)).unique()
    return [(rx, i.drug) for rx in rxs if rx.id != exclude_rx for i in rx.items
            if (rx.dispensed_at or rx.created_at) + timedelta(days=i.duration_days) > now]


def check_for_patient(db: Session, patient, drugs: list[Drug]) -> SafetyReport:
    active = _active_items(db, patient.id, None, utcnow())
    return check(drugs, [d for _, d in active], patient.allergies)


def check_prescription(db: Session, rx: Prescription, drugs: list[Drug] | None = None) -> tuple[SafetyReport, set[str]]:
    """Re-check at the pharmacy: allergies or other prescriptions may have changed since it was written.

    `drugs` narrows the check to some of its items. Also returns the keys of alerts someone has already accepted, on this or another running prescription.
    """
    active = _active_items(db, rx.patient_id, rx.id, utcnow())
    report = check(drugs or [i.drug for i in rx.items], [d for _, d in active], rx.patient.allergies)
    ids = {rx.id} | {other.id for other, _ in active}
    accepted = set(db.scalars(select(PrescriptionAlert.key).where(PrescriptionAlert.prescription_id.in_(ids))))
    return report, accepted


def accepted_alert(alert: SafetyAlert, reason: str | None, user_id: int) -> PrescriptionAlert:
    return PrescriptionAlert(key=alert.key, kind=alert.kind, severity=alert.severity, title=alert.title[:255],
                             detail=alert.detail, override_reason=reason, accepted_by_id=user_id, created_at=utcnow())
