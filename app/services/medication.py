"""The inpatient medication chart: turning prescriptions into timed doses, and checking each dose at the bedside.

A frequency is only scheduled when it is understood in full. "Once weekly" read as "once daily" kills, so
anything unfamiliar waits on the chart until a doctor or nurse sets the times.
"""
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from ..config import settings
from ..db import SessionLocal
from ..models import (
    Admission, AdmissionStatus, AlertKind, AlertSeverity, ClinicalAlert, DoseStatus, Drug, MedicationDose, MedicationOrder,
    Prescription, PrescriptionItem, PrescriptionStatus, User, utcnow,
)
from ..utils import TZ, local_to_utc
from . import safety
from .drug_rules import INGREDIENTS

# Standard ward times. The nursing lead should agree these.
ONCE, NIGHT = ("08:00",), ("21:00",)
TWICE = ("08:00", "20:00")
THRICE = ("06:00", "14:00", "22:00")
FOUR = ("00:00", "06:00", "12:00", "18:00")
SIX = ("02:00", "06:00", "10:00", "14:00", "18:00", "22:00")

WINDOW = timedelta(minutes=60)         # a dose may be given this long either side of its time
ALERT_AFTER = timedelta(minutes=60)    # a time-critical dose this late alerts the doctor
PRN_MIN_HOURS = 4                      # when the prescription doesn't imply a gap
SAME_DRUG_HOURS = 4                    # the same ingredient from two orders closer than this needs a reason
MAX_DOSES = 1000

# Late doses of these do harm: infection, clotting, seizures, insulin.
TIME_CRITICAL_CLASSES = {"penicillin", "cephalosporin", "carbapenem", "fluoroquinolone", "aminoglycoside", "macrolide",
                         "nitroimidazole", "heparin"}
TIME_CRITICAL_WORDS = re.compile(r"\b(insulin|warfarin|phenytoin|carbamazepine|valproate|valproic|phenobarb\w*|levetiracetam|"
                                 r"levodopa|artesunate|artemether|quinine|vancomycin|clindamycin)\b", re.I)

_FREQUENCIES = {
    "od": (ONCE, 1), "o.d": (ONCE, 1), "qd": (ONCE, 1), "daily": (ONCE, 1), "once daily": (ONCE, 1), "once a day": (ONCE, 1),
    "mane": (ONCE, 1), "in the morning": (ONCE, 1), "every morning": (ONCE, 1), "24 hourly": (ONCE, 1),
    "nocte": (NIGHT, 1), "at night": (NIGHT, 1), "at bedtime": (NIGHT, 1), "od nocte": (NIGHT, 1),
    "bd": (TWICE, 1), "b.d": (TWICE, 1), "bid": (TWICE, 1), "twice daily": (TWICE, 1), "twice a day": (TWICE, 1), "12 hourly": (TWICE, 1),
    "tds": (THRICE, 1), "t.d.s": (THRICE, 1), "tid": (THRICE, 1), "three times daily": (THRICE, 1), "three times a day": (THRICE, 1),
    "8 hourly": (THRICE, 1),
    "qid": (FOUR, 1), "qds": (FOUR, 1), "four times daily": (FOUR, 1), "four times a day": (FOUR, 1), "6 hourly": (FOUR, 1),
    "4 hourly": (SIX, 1),
    "alternate days": (ONCE, 2), "every other day": (ONCE, 2), "eod": (ONCE, 2),
    "weekly": (ONCE, 7), "once weekly": (ONCE, 7), "once a week": (ONCE, 7),
}


@dataclass(frozen=True)
class Plan:
    times: tuple[str, ...] = ()
    every_days: int = 1
    prn: bool = False
    stat: bool = False
    min_hours: int | None = None

    @property
    def understood(self) -> bool:
        return bool(self.times) or self.prn or self.stat


def plan_for(frequency: str) -> Plan:
    text = re.sub(r"\s+", " ", frequency.lower().strip(" ."))
    text = re.sub(r"^(?:every |q ?)(\d+) ?(?:h|hrs?|hours?|hourly)$", r"\1 hourly", text)
    text = re.sub(r"^(\d+) ?(?:-|/)? ?(?:hrly|hourly)$", r"\1 hourly", text)
    if text in ("stat", "once only", "immediately", "single dose"):
        return Plan(stat=True)
    as_needed = re.sub(r"\s*\(?(prn|p\.r\.n|as needed|as required|when needed|when required)\)?\s*", " ", text).strip()
    if as_needed != text:
        if not as_needed:
            return Plan(prn=True, min_hours=PRN_MIN_HOURS)
        found = _FREQUENCIES.get(as_needed)
        if found and found[1] == 1:
            return Plan(prn=True, min_hours=max(PRN_MIN_HOURS, 24 // len(found[0])))
        return Plan()
    times, every = _FREQUENCIES.get(text, ((), 1))
    return Plan(times=times, every_days=every)


def due_times(times: tuple[str, ...] | list[str], every_days: int, start: datetime, end: datetime) -> list[datetime]:
    """Every dose time after `start` up to and including `end`, on every `every_days`-th day from the first."""
    slots = sorted(time.fromisoformat(t) for t in times)
    if not slots:
        return []
    day, last = start.astimezone(TZ).date(), end.astimezone(TZ).date()
    first: date | None = None
    out: list[datetime] = []
    while day <= last and len(out) < MAX_DOSES:
        if first is None or (day - first).days % every_days == 0:
            today = [at for t in slots if start < (at := local_to_utc(day, t)) <= end]
            if today and first is None:
                first = day
            out += today
        day += timedelta(days=1)
    return out[:MAX_DOSES]


def is_time_critical(drug: Drug) -> bool:
    classes = {c for i in safety.ingredients(drug) for c in INGREDIENTS[i][1]}
    return bool(classes & TIME_CRITICAL_CLASSES or TIME_CRITICAL_WORDS.search(f"{drug.name} {drug.generic_name or ''}"))


# ---------------------------------------------------------------- orders

def _dose(due: datetime) -> MedicationDose:
    return MedicationDose(due_at=due, status=DoseStatus.DUE)


def add_order(db: Session, adm: Admission, rx: Prescription, item: PrescriptionItem, drug: Drug, user: User) -> MedicationOrder:
    """Put one prescribed drug on the chart for what is left of its course."""
    now, plan = utcnow(), plan_for(item.frequency)
    ends = max(rx.created_at + timedelta(days=item.duration_days), now)
    order = MedicationOrder(
        admission_id=adm.id, prescription_item_id=item.id, drug_id=drug.id, times=",".join(plan.times), every_days=plan.every_days,
        is_prn=plan.prn, min_hours=plan.min_hours, is_critical=plan.stat or is_time_critical(drug), starts_at=now, ends_at=ends,
        created_by_id=user.id, created_at=now)
    order.item, order.drug = item, drug
    order.doses = [_dose(now)] if plan.stat else [_dose(t) for t in due_times(plan.times, plan.every_days, now, ends)]
    db.add(order)
    return order


def reschedule(order: MedicationOrder, times: list[str], every_days: int, critical: bool) -> None:
    """New times for the doses still to come; anything already due stays as it was."""
    now = utcnow()
    coming = [d for d in order.doses if d.status == DoseStatus.DUE and d.due_at > now]
    order.times, order.every_days, order.is_critical = ",".join(times), every_days, critical
    start = now
    if every_days > 1:  # keep the rhythm: the next dose falls a full interval after the last one
        past = [d.due_at for d in order.doses if d.due_at and d.due_at <= now]
        if past:
            start = max(now, max(past) + timedelta(days=every_days, hours=-23))
    wanted = set(due_times(times, every_days, start, order.ends_at))
    for dose in coming:
        if dose.due_at in wanted:
            wanted.discard(dose.due_at)
        else:
            order.doses.remove(dose)
    taken = {d.due_at for d in order.doses}  # a dose given early keeps its slot
    order.doses += [_dose(t) for t in sorted(wanted - taken)]


def stop(order: MedicationOrder, user: User, reason: str) -> None:
    now = utcnow()
    order.stopped_at, order.stopped_by_id, order.stop_reason = now, user.id, reason[:255]
    for d in order.doses:
        if d.status != DoseStatus.DUE:
            continue
        if d.due_at > now:
            d.status = DoseStatus.CANCELLED
        else:
            d.status, d.reason = DoseStatus.MISSED, "Not recorded before the medicine was stopped"
        d.recorded_at, d.recorded_by_id = now, user.id


def running_orders(db: Session, *where) -> list[MedicationOrder]:
    return list(db.scalars(select(MedicationOrder).where(MedicationOrder.stopped_at.is_(None), *where).with_for_update()))


def stop_prescription(db: Session, rx: Prescription, user: User, reason: str) -> None:
    if settings.medication_chart:
        for order in running_orders(db, MedicationOrder.prescription_item_id.in_([i.id for i in rx.items])):
            stop(order, user, reason)


def stop_admission(db: Session, adm: Admission, user: User) -> None:
    if settings.medication_chart:
        for order in running_orders(db, MedicationOrder.admission_id == adm.id):
            stop(order, user, "Discharged")


def uncharted_items(db: Session, adm: Admission) -> list[PrescriptionItem]:
    """Drugs prescribed on this visit that aren't on the chart and whose course is still running."""
    charted = select(MedicationOrder.prescription_item_id).where(MedicationOrder.admission_id == adm.id)
    items = db.scalars(select(PrescriptionItem).join(Prescription)
                       .options(joinedload(PrescriptionItem.drug), joinedload(PrescriptionItem.prescription))
                       .where(Prescription.encounter_id == adm.encounter_id, Prescription.status != PrescriptionStatus.CANCELLED,
                              PrescriptionItem.id.not_in(charted)).order_by(PrescriptionItem.id))
    return [i for i in items if i.prescription.created_at + timedelta(days=i.duration_days) > utcnow()]


# ---------------------------------------------------------------- bedside checks

def label_code(item_id: int) -> str:
    return f"RXI-{item_id}"


def same_code(entered: str, expected: str) -> bool:
    return re.sub(r"\s", "", entered).upper() == expected.upper()


def _span(delta: timedelta) -> str:
    mins = int(abs(delta).total_seconds() // 60)
    return f"{mins} min" if mins < 60 else f"{mins // 60} h {mins % 60:02d} min"


def dose_warnings(db: Session, order: MedicationOrder, dose: MedicationDose | None, at: datetime) -> list[safety.SafetyAlert]:
    """What the nurse must see before giving this dose. Each one needs a written reason to go past."""
    def warn(key: str, title: str, detail: str) -> safety.SafetyAlert:
        return safety.SafetyAlert(key, "dose", safety.CRITICAL, title, detail)

    out = []
    if dose and dose.due_at - at > WINDOW:
        out.append(warn("early", f"Too early by {_span(dose.due_at - at)}", "This dose isn't due yet."))
    recent = db.execute(
        select(MedicationDose, MedicationOrder).join(MedicationOrder, MedicationDose.order_id == MedicationOrder.id)
        .join(Admission, Admission.id == MedicationOrder.admission_id).options(joinedload(MedicationOrder.drug))
        .where(Admission.patient_id == order.admission.patient_id, MedicationDose.status == DoseStatus.GIVEN,
               MedicationDose.given_at > at - timedelta(days=2)).order_by(MedicationDose.given_at.desc())).all()
    mine = next((d for d, o in recent if o.id == order.id), None)
    if mine:
        gap = at - mine.given_at
        times = [t for t in order.times.split(",") if t]
        needed = timedelta(hours=order.min_hours) if order.is_prn else timedelta(hours=12 / max(1, len(times)))
        if gap < needed:
            out.append(warn(f"recent:{mine.id}", f"Already given {_span(gap)} ago",
                            f"Leave at least {needed.total_seconds() / 3600:g} hours between doses."))
    has = safety.ingredients(order.drug)
    for d, o in recent:
        if o.id != order.id and at - d.given_at < timedelta(hours=SAME_DRUG_HOURS) and (
                o.drug_id == order.drug_id or has & safety.ingredients(o.drug)):
            out.append(warn(f"same:{d.id}", f"{o.drug.name} was given {_span(at - d.given_at)} ago",
                            f"It contains the same medicine as {order.drug.name}. Check the total dose."))
            break
    rx = order.item.prescription
    report, accepted = safety.check_prescription(db, rx, [order.drug])
    return out + [a for a in report.critical if a.key not in accepted]


# ---------------------------------------------------------------- overdue alerts

def close_alert(db: Session, dose: MedicationDose, user: User) -> None:
    """Recording the last outstanding dose behind an alert answers it."""
    alert = db.get(ClinicalAlert, dose.alert_id) if dose.alert_id else None
    if alert is None or alert.acknowledged_at:
        return
    if db.scalar(select(MedicationDose.id).where(MedicationDose.alert_id == alert.id, MedicationDose.id != dose.id,
                                                 MedicationDose.status == DoseStatus.DUE).limit(1)):
        return
    alert.acknowledged_at, alert.acknowledged_by_id = utcnow(), user.id
    alert.action_taken = f"Dose recorded as {dose.status.label.lower()}" + (f": {dose.reason}" if dose.reason else "")


def raise_overdue_alerts() -> None:
    """Alert for late time-critical doses. Called whenever a signed-in clinician's page polls for alerts.

    Runs in its own transaction; the advisory lock lets one caller do the work and the rest skip it.
    """
    with SessionLocal() as db:
        if not db.scalar(select(func.pg_try_advisory_xact_lock(7_240_001))):
            return
        late = db.scalars(
            select(MedicationDose).join(MedicationOrder).join(Admission)
            .options(joinedload(MedicationDose.order).joinedload(MedicationOrder.drug),
                     joinedload(MedicationDose.order).joinedload(MedicationOrder.item),
                     joinedload(MedicationDose.order).joinedload(MedicationOrder.admission))
            .where(MedicationDose.status == DoseStatus.DUE, MedicationDose.alert_id.is_(None),
                   MedicationDose.due_at < utcnow() - ALERT_AFTER, MedicationOrder.is_critical,
                   MedicationOrder.stopped_at.is_(None), Admission.status == AdmissionStatus.ADMITTED)
            .order_by(MedicationDose.due_at)).all()
        for dose in late:
            order, adm = dose.order, dose.order.admission
            alert = db.scalar(select(ClinicalAlert).join(MedicationDose, MedicationDose.alert_id == ClinicalAlert.id)
                              .where(MedicationDose.order_id == order.id, ClinicalAlert.acknowledged_at.is_(None)).limit(1))
            if alert is None:
                alert = ClinicalAlert(
                    kind=AlertKind.MEDICATION_OVERDUE, severity=AlertSeverity.CRITICAL, patient_id=adm.patient_id,
                    encounter_id=adm.encounter_id, recipient_id=adm.admitting_doctor_id, created_at=utcnow(),
                    title=f"Overdue dose: {order.drug.name}",
                    detail=f"{order.item.dose} was due {dose.due_at.astimezone(TZ):%d %b, %H:%M} and hasn't been recorded.")
                db.add(alert)
                db.flush()
            dose.alert_id = alert.id
            db.flush()
        db.commit()
