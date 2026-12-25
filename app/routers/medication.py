from datetime import datetime, time, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session, contains_eager, joinedload

from ..config import settings
from ..db import get_db
from ..models import (
    Admission, AdmissionStatus, Bed, DoseStatus, MedicationDose, MedicationOrder, Prescription, PrescriptionItem,
    PrescriptionStatus, Role, User, Ward, utcnow,
)
from ..permissions import can
from ..security import require
from ..services import medication as med
from ..services import safety
from ..services.audit import audit
from ..templating import flash, redirect, render
from ..utils import TZ, get_or_404, parse_int


def enabled() -> None:
    if not settings.medication_chart:
        raise HTTPException(404)


router = APIRouter(prefix="/medication", dependencies=[Depends(enabled)])

AHEAD = timedelta(hours=4)


@router.get("")
def ward_round(request: Request, ward: int | None = None, user: User = Depends(require("meds.view")), db: Session = Depends(get_db)):
    now = utcnow()
    doses = db.scalars(
        select(MedicationDose).join(MedicationDose.order).join(MedicationOrder.admission).join(Admission.bed).join(Bed.ward)
        .join(Admission.patient)
        .options(contains_eager(MedicationDose.order).options(
            joinedload(MedicationOrder.drug), joinedload(MedicationOrder.item),
            contains_eager(MedicationOrder.admission).options(
                contains_eager(Admission.patient), contains_eager(Admission.bed).contains_eager(Bed.ward))))
        .where(MedicationDose.status == DoseStatus.DUE, MedicationDose.due_at < now + AHEAD, MedicationOrder.stopped_at.is_(None),
               Admission.status == AdmissionStatus.ADMITTED, *([Ward.id == ward] if ward else []))
        .order_by(Ward.name, Bed.label, MedicationDose.due_at)).all()
    patients: dict[int, dict] = {}
    for d in doses:
        patients.setdefault(d.order.admission_id, {"adm": d.order.admission, "doses": []})["doses"].append(d)
    return render(request, "medication/round.html", patients=list(patients.values()), ward=ward,
                  wards=db.scalars(select(Ward).order_by(Ward.name)).all(),
                  late=sum(d.due_at < now - med.WINDOW for d in doses),
                  due=sum(now - med.WINDOW <= d.due_at <= now + med.WINDOW for d in doses))


# ---------------------------------------------------------------- giving a dose

def _order(db: Session, order_id: int, lock: bool = False) -> MedicationOrder:
    if lock:  # everything recorded against one order is serialised here
        db.execute(select(MedicationOrder.id).where(MedicationOrder.id == order_id).with_for_update())
    order = db.scalar(select(MedicationOrder).options(
        joinedload(MedicationOrder.drug), joinedload(MedicationOrder.item).joinedload(PrescriptionItem.prescription),
        joinedload(MedicationOrder.admission).options(joinedload(Admission.patient), joinedload(Admission.bed).joinedload(Bed.ward)),
    ).where(MedicationOrder.id == order_id).execution_options(populate_existing=True))
    if not order:
        raise HTTPException(404)
    return order


def _open_order(db: Session, order_id: int, lock: bool = False) -> MedicationOrder:
    order = _order(db, order_id, lock)
    if order.stopped_at or order.admission.status != AdmissionStatus.ADMITTED:
        raise HTTPException(409, "This medicine has been stopped, or the patient has been discharged.")
    return order


def _give_page(request, db, order, dose, status_code=200, **form):
    at = form.pop("at", None) or utcnow()
    return render(request, "medication/give.html", status_code=status_code, order=order, dose=dose, patient=order.admission.patient,
                  warnings=med.dose_warnings(db, order, dose, at), form=form,
                  last=db.scalar(select(MedicationDose).options(joinedload(MedicationDose.recorded_by)).where(
                      MedicationDose.order_id == order.id, MedicationDose.status == DoseStatus.GIVEN)
                      .order_by(MedicationDose.given_at.desc()).limit(1)))


@router.get("/doses/{dose_id}")
def dose_page(request: Request, dose_id: int, user: User = Depends(require("meds.give")), db: Session = Depends(get_db)):
    dose = get_or_404(db, MedicationDose, dose_id)
    order = _open_order(db, dose.order_id)
    if dose.status != DoseStatus.DUE:
        raise HTTPException(409, f"This dose is already recorded as {dose.status.label.lower()}.")
    return _give_page(request, db, order, dose)


@router.get("/orders/{order_id}/give")
def prn_page(request: Request, order_id: int, user: User = Depends(require("meds.give")), db: Session = Depends(get_db)):
    order = _open_order(db, order_id)
    if not order.is_prn:
        raise HTTPException(404)
    return _give_page(request, db, order, None)


def _given_at(text: str) -> datetime:
    """A time in the last 24 hours, for a dose written up after it was given. Blank means now."""
    now = utcnow()
    if not text.strip():
        return now
    local = now.astimezone(TZ)
    at = datetime.combine(local.date(), time.fromisoformat(text.strip()), tzinfo=TZ)
    return (at if at <= local else at - timedelta(days=1)).astimezone(now.tzinfo)


def _record(request, db, user, order, dose, status, wristband, label, label_checked, given_time, reason, seen):
    adm, patient = order.admission, order.admission.patient
    reason = reason.strip()
    form = dict(label_checked=label_checked, given_time=given_time, reason=reason)

    def again(message: str, **extra):
        return _give_page(request, db, order, dose, 422, error=message, **form, **extra)

    if status not in ("given", "refused", "held", "missed") or (dose is None and status != "given"):
        raise HTTPException(400)
    at, now = None, utcnow()
    if status == "given":
        try:
            at = _given_at(given_time)
        except ValueError:
            return again("Enter the time as HH:MM.")
        if not wristband.strip():
            return again("Scan the wristband, or type its number.")
        if not med.same_code(wristband, patient.mrn):
            # A near miss worth keeping, so it is saved even though nothing was given.
            audit(db, request, user, "dose.wrong_patient", "medication_order", order.id, f"scanned {wristband.strip()[:40]}")
            db.commit()
            return again("STOP: this wristband belongs to a different patient. Nothing was recorded as given.")
        if label.strip() and not med.same_code(label, med.label_code(order.prescription_item_id)):
            audit(db, request, user, "dose.wrong_medicine", "medication_order", order.id, f"scanned {label.strip()[:40]}")
            db.commit()
            return again("STOP: this label is for a different medicine. Nothing was recorded as given.")
        if not label.strip() and label_checked != "on":
            return again("Scan the medicine label, or tick that you have read it.")
        form["wristband"], form["label"] = wristband, label
        warnings = med.dose_warnings(db, order, dose, at)
        if any(w.key not in seen for w in warnings):
            return again("Read the warnings before giving this dose.", at=at)
        if warnings and len(reason) < safety.MIN_REASON:
            return again("Write why this dose should still be given.", at=at)
        rx = order.item.prescription
        rx.alerts += [safety.accepted_alert(w, reason, user.id) for w in warnings if w.kind != "dose"]
    elif len(reason) < 3:
        return again(f"Write why the dose was {status}.")
    if dose is None:
        dose = MedicationDose(order_id=order.id)
        db.add(dose)
    dose.status, dose.given_at, dose.reason = DoseStatus(status), at, reason or None
    dose.recorded_at, dose.recorded_by_id = now, user.id
    dose.label_scanned = status == "given" and bool(label.strip())
    db.flush()
    med.close_alert(db, dose, user)
    audit(db, request, user, f"dose.{status}", "medication_dose", dose.id, f"{patient.mrn} {order.drug.label}" + (f": {reason}" if reason else ""))
    db.commit()
    flash(request, f"{order.drug.name} recorded as {dose.status.label.lower()} for {patient.full_name}.")
    return redirect(f"/medication?ward={adm.bed.ward_id}")


@router.post("/doses/{dose_id}")
def record_dose(request: Request, dose_id: int, status: Annotated[str, Form()] = "given", wristband: Annotated[str, Form()] = "",
                label: Annotated[str, Form()] = "", label_checked: Annotated[str, Form()] = "", given_time: Annotated[str, Form()] = "",
                reason: Annotated[str, Form()] = "", seen: Annotated[list[str], Form()] = [],
                user: User = Depends(require("meds.give")), db: Session = Depends(get_db)):
    order_id = get_or_404(db, MedicationDose, dose_id).order_id
    order = _open_order(db, order_id, lock=True)
    dose = db.get(MedicationDose, dose_id, populate_existing=True)
    if dose is None or dose.status != DoseStatus.DUE:
        raise HTTPException(409, "Someone has just recorded this dose. Check the chart before giving anything.")
    return _record(request, db, user, order, dose, status, wristband, label, label_checked, given_time, reason, seen)


@router.post("/orders/{order_id}/give")
def record_prn(request: Request, order_id: int, wristband: Annotated[str, Form()] = "", label: Annotated[str, Form()] = "",
               label_checked: Annotated[str, Form()] = "", given_time: Annotated[str, Form()] = "", reason: Annotated[str, Form()] = "",
               seen: Annotated[list[str], Form()] = [], user: User = Depends(require("meds.give")), db: Session = Depends(get_db)):
    order = _open_order(db, order_id, lock=True)
    if not order.is_prn:
        raise HTTPException(404)
    return _record(request, db, user, order, None, "given", wristband, label, label_checked, given_time, reason, seen)


@router.post("/doses/{dose_id}/correct")
def correct(request: Request, dose_id: int, reason: Annotated[str, Form()] = "", user: User = Depends(require("meds.give")),
            db: Session = Depends(get_db)):
    """Take back a dose recorded by mistake. The original entry stays in the audit log."""
    order = _order(db, get_or_404(db, MedicationDose, dose_id).order_id, lock=True)
    dose = db.get(MedicationDose, dose_id, populate_existing=True)
    chart = f"/admissions/{order.admission_id}#chart"
    if dose is None or dose.status in (DoseStatus.DUE, DoseStatus.CANCELLED) or order.stopped_at:
        raise HTTPException(409, "This dose can't be corrected any more.")
    if dose.recorded_by_id != user.id and user.role != Role.DOCTOR:
        flash(request, "Only the person who recorded a dose, or a doctor, can correct it.", "error")
        return redirect(chart)
    if len(reason.strip()) < safety.MIN_REASON:
        flash(request, "Write what was wrong with the entry.", "error")
        return redirect(chart)
    audit(db, request, user, "dose.corrected", "medication_dose", dose.id,
          f"was {dose.status.value} at {dose.given_at or dose.recorded_at:%Y-%m-%d %H:%M} UTC by user {dose.recorded_by_id}"
          f"{' (' + dose.reason + ')' if dose.reason else ''}; {reason.strip()}")
    if dose.due_at:
        dose.status = DoseStatus.DUE
        dose.given_at = dose.recorded_at = dose.recorded_by_id = dose.reason = None
        dose.label_scanned, dose.alert_id = False, None
    else:
        dose.status, dose.given_at, dose.reason = DoseStatus.CANCELLED, None, f"Entered in error: {reason.strip()}"
    db.commit()
    flash(request, "Entry corrected. If the dose is still due, it is back on the round.")
    return redirect(chart)


# ---------------------------------------------------------------- managing the chart

@router.post("/admissions/{admission_id}/items/{item_id}")
def add_item(request: Request, admission_id: int, item_id: int, user: User = Depends(require("meds.schedule")),
             db: Session = Depends(get_db)):
    db.execute(select(Admission.id).where(Admission.id == admission_id).with_for_update())
    adm = get_or_404(db, Admission, admission_id)
    item = next((i for i in med.uncharted_items(db, adm) if i.id == item_id), None)
    if adm.status != AdmissionStatus.ADMITTED or item is None:
        raise HTTPException(409, "This medicine is already on the chart, or its course has ended.")
    order = med.add_order(db, adm, item.prescription, item, item.drug, user)
    db.flush()
    audit(db, request, user, "chart.added", "medication_order", order.id, item.drug.label)
    db.commit()
    flash(request, f"{item.drug.name} added. {order.next_text}")
    return redirect(f"/admissions/{adm.id}#chart")


@router.post("/orders/{order_id}/times")
def set_times(request: Request, order_id: int, times: Annotated[str, Form()] = "", every_days: Annotated[str, Form()] = "1",
              is_critical: Annotated[str, Form()] = "", user: User = Depends(require("meds.schedule")), db: Session = Depends(get_db)):
    order = _open_order(db, order_id, lock=True)
    chart = f"/admissions/{order.admission_id}#chart"
    try:
        slots = sorted({time.fromisoformat(t.strip()).strftime("%H:%M") for t in times.replace(";", ",").split(",") if t.strip()})
        every = parse_int(every_days, minimum=1, maximum=31) or 1
    except ValueError:
        slots, every = [], 1
    if order.is_prn or not slots or len(slots) > 12:
        flash(request, "Enter the dose times like 08:00, 20:00.", "error")
        return redirect(chart)
    med.reschedule(order, slots, every, is_critical == "on")
    audit(db, request, user, "chart.times", "medication_order", order.id, f"{', '.join(slots)} every {every} day(s)")
    db.commit()
    flash(request, f"{order.drug.name} rescheduled. {order.next_text}")
    return redirect(chart)


@router.post("/orders/{order_id}/stop")
def stop_order(request: Request, order_id: int, reason: Annotated[str, Form()] = "", user: User = Depends(require("meds.stop")),
               db: Session = Depends(get_db)):
    order = _open_order(db, order_id, lock=True)
    if len(reason.strip()) < 3:
        flash(request, "Write why the medicine is being stopped.", "error")
        return redirect(f"/admissions/{order.admission_id}#chart")
    med.stop(order, user, reason.strip())
    audit(db, request, user, "chart.stopped", "medication_order", order.id, f"{order.drug.label}: {reason.strip()}")
    db.commit()
    flash(request, f"{order.drug.name} stopped.")
    return redirect(f"/admissions/{order.admission_id}#chart")


# ---------------------------------------------------------------- wristbands and labels

def _qr(text: str) -> str:
    import segno  # only needed here
    return segno.make(text, error="m", micro=False).svg_inline(border=4, omitsize=True)


@router.get("/admissions/{admission_id}/wristband")
def wristband(request: Request, admission_id: int, user: User = Depends(require("wards.view")), db: Session = Depends(get_db)):
    adm = get_or_404(db, Admission, admission_id)
    audit(db, request, user, "wristband.printed", "admission", adm.id)
    db.commit()
    return render(request, "print/wristband.html", patient=adm.patient, qr=_qr(adm.patient.mrn), back=f"/admissions/{adm.id}")


@router.get("/prescriptions/{rx_id}/labels")
def labels(request: Request, rx_id: int, user: User = Depends(require("pharmacy.dispense")), db: Session = Depends(get_db)):
    rx = db.scalar(select(Prescription).options(joinedload(Prescription.patient), joinedload(Prescription.items).joinedload(PrescriptionItem.drug))
                   .where(Prescription.id == rx_id))
    if not rx or rx.status == PrescriptionStatus.CANCELLED:
        raise HTTPException(404)
    return render(request, "print/labels.html", rx=rx, patient=rx.patient, back=f"/pharmacy/prescriptions/{rx.id}",
                  labels=[(i, med.label_code(i.id), _qr(med.label_code(i.id))) for i in rx.items])


# ---------------------------------------------------------------- the chart, for the admission page and documents

CHART_DAYS = 3


def chart_context(db: Session, adm: Admission, day: str, user: User) -> dict:
    orders = db.scalars(select(MedicationOrder).options(
        joinedload(MedicationOrder.drug), joinedload(MedicationOrder.item).joinedload(PrescriptionItem.prescription),
        joinedload(MedicationOrder.stopped_by), joinedload(MedicationOrder.doses).joinedload(MedicationDose.recorded_by),
    ).where(MedicationOrder.admission_id == adm.id).order_by(MedicationOrder.stopped_at.is_not(None), MedicationOrder.id)).unique().all()
    today = utcnow().astimezone(TZ).date()
    try:
        first = datetime.strptime(day, "%Y-%m-%d").date() if day else today - timedelta(days=1)
    except ValueError:
        first = today - timedelta(days=1)
    days = [first + timedelta(days=i) for i in range(CHART_DAYS)]
    grid = {o.id: {d: [] for d in days} for o in orders}
    for o in orders:
        for dose in sorted(o.doses, key=lambda d: d.at):
            when = dose.at.astimezone(TZ).date()
            if when in grid[o.id] and dose.status != DoseStatus.CANCELLED:
                grid[o.id][when].append(dose)
    return dict(orders=orders, chart_days=days, grid=grid, chart_prev=first - timedelta(days=CHART_DAYS),
                chart_next=first + timedelta(days=CHART_DAYS),
                uncharted=med.uncharted_items(db, adm) if adm.status == AdmissionStatus.ADMITTED and can(user, "meds.schedule") else [])
