"""Clinical alerts a doctor has to acknowledge: critical lab results and early-warning scores."""
from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..models import AlertKind, AlertSeverity, ClinicalAlert, Encounter, LabOrder, User, Vitals, utcnow
from .early_warning import Score

ESCALATE_AFTER = timedelta(minutes=30)  # then it is every doctor's, not only the one it was raised for


def raise_lab_alert(db: Session, order: LabOrder) -> ClinicalAlert:
    alert = ClinicalAlert(
        kind=AlertKind.LAB_CRITICAL, severity=AlertSeverity.CRITICAL, patient_id=order.patient_id,
        encounter_id=order.encounter_id, lab_order_id=order.id, recipient_id=order.ordered_by_id, created_at=utcnow(),
        title=f"Critical result: {order.test.name}",
        detail=" · ".join(p for p in (f"{order.result_value} {order.test.unit or ''}".strip(),
                                      f"reference {order.test.reference_range}" if order.test.reference_range else None,
                                      order.result_notes) if p))
    db.add(alert)
    return alert


def raise_early_warning(db: Session, enc: Encounter, vitals: Vitals, score: Score) -> ClinicalAlert:
    """One open early-warning alert per visit: a new reading updates it instead of stacking up another."""
    alert = db.scalar(select(ClinicalAlert).where(
        ClinicalAlert.encounter_id == enc.id, ClinicalAlert.kind == AlertKind.EARLY_WARNING,
        ClinicalAlert.acknowledged_at.is_(None)).limit(1).with_for_update())
    if alert is None:
        alert = ClinicalAlert(kind=AlertKind.EARLY_WARNING, patient_id=enc.patient_id, encounter_id=enc.id, created_at=utcnow(),
                              recipient_id=enc.admission.admitting_doctor_id if enc.admission else enc.doctor_id)
        db.add(alert)
    alert.vitals_id = vitals.id
    alert.severity = AlertSeverity.CRITICAL if score.level == "high" else AlertSeverity.WARNING
    alert.title = f"Early warning score {score.text}"
    alert.detail = score.response
    return alert


def open_alerts(db: Session, encounter_id: int) -> list[ClinicalAlert]:
    return list(db.scalars(select(ClinicalAlert).where(
        ClinicalAlert.encounter_id == encounter_id, ClinicalAlert.acknowledged_at.is_(None)).order_by(ClinicalAlert.created_at)))


def needs(user: User):
    """Filter: open alerts this user should act on."""
    return ClinicalAlert.acknowledged_at.is_(None) & or_(
        ClinicalAlert.recipient_id == user.id, ClinicalAlert.recipient_id.is_(None),
        ClinicalAlert.created_at < utcnow() - ESCALATE_AFTER)


def count_open(db: Session, *where) -> int:
    return db.scalar(select(func.count(ClinicalAlert.id)).where(ClinicalAlert.acknowledged_at.is_(None), *where)) or 0
