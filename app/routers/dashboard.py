from datetime import timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from ..config import settings
from ..db import get_db
from ..models import (
    LAB_PRIORITY_RANK, Admission, AdmissionStatus, Appointment, AppointmentStatus, AuditLog, Bed,
    BedStatus, ClinicalAlert, Department, Drug, Encounter, EncounterStatus, Invoice, InvoiceItem, InvoiceStatus, LabOrder, LabStatus,
    DoseStatus, MedicationDose, MedicationOrder,
    Patient, Payment, Prescription, PrescriptionStatus, Role, User, Ward, utcnow,
)
from ..security import current_user
from ..services.alerts import needs
from ..services.early_warning import scores_for, urgency
from ..templating import render
from ..services.medication import WINDOW
from ..utils import day_bounds, today_local

router = APIRouter()

ACTIVE = (EncounterStatus.WAITING, EncounterStatus.TRIAGED, EncounterStatus.IN_PROGRESS)


def _queue_sorted(encounters, scores=None):
    return sorted(encounters, key=lambda e: urgency(e, scores or {}))


def _alerts(db, where):
    return db.scalars(select(ClinicalAlert).options(joinedload(ClinicalAlert.patient), joinedload(ClinicalAlert.recipient))
                      .where(where).order_by(ClinicalAlert.severity, ClinicalAlert.created_at).limit(8)).all()


def _todays_appointments(db, start, end, doctor_id=None):
    stmt = (select(Appointment).options(joinedload(Appointment.patient), joinedload(Appointment.doctor))
            .where(Appointment.scheduled_at >= start, Appointment.scheduled_at < end)
            .order_by(Appointment.scheduled_at))
    if doctor_id:
        stmt = stmt.where(Appointment.doctor_id == doctor_id)
    return db.scalars(stmt).all()


def _ward_census(db):
    rows = db.execute(
        select(Ward, func.count(Bed.id), func.count(Bed.id).filter(Bed.status == BedStatus.OCCUPIED))
        .join(Bed, Bed.ward_id == Ward.id, isouter=True).group_by(Ward.id).order_by(Ward.name)
    ).all()
    return [{"ward": w, "beds": total, "occupied": occ} for w, total, occ in rows]


def _figures(db, **subqueries) -> dict:
    """Run several scalar subqueries in ONE round trip — the database is remote, so each trip costs more than the query."""
    row = db.execute(select(*(q.label(k) for k, q in subqueries.items()))).one()
    return row._asdict()


def _count(entity, *where):
    return select(func.count(entity)).where(*where).scalar_subquery()


def _sum(column, *where):
    return select(func.coalesce(func.sum(column), 0)).where(*where).scalar_subquery()


_UNPAID = Invoice.status.in_([InvoiceStatus.OPEN, InvoiceStatus.PARTIALLY_PAID])


def _outstanding():
    billed = (select(func.coalesce(func.sum(InvoiceItem.unit_price * InvoiceItem.quantity), 0))
              .join(Invoice).where(_UNPAID).scalar_subquery())
    paid = select(func.coalesce(func.sum(Payment.amount), 0)).join(Invoice).where(_UNPAID).scalar_subquery()
    return billed - paid


def admin_ctx(db, start, end, user):
    month_start, _ = day_bounds(today_local().replace(day=1))
    census = _ward_census(db)
    staff = dict(db.execute(select(User.role, func.count()).where(User.is_active).group_by(User.role)).all())
    dept_load = db.execute(
        select(Department.name, func.count(Appointment.id))
        .join(Appointment, (Appointment.department_id == Department.id) & (Appointment.scheduled_at >= start)
              & (Appointment.scheduled_at < end), isouter=True)
        .where(Department.is_clinical).group_by(Department.id).order_by(func.count(Appointment.id).desc(), Department.name)
    ).all()
    revenue_by_cat = db.execute(
        select(InvoiceItem.category, func.sum(InvoiceItem.unit_price * InvoiceItem.quantity))
        .join(Invoice).where(Invoice.status != InvoiceStatus.VOID, InvoiceItem.created_at >= month_start)
        .group_by(InvoiceItem.category).order_by(func.sum(InvoiceItem.unit_price * InvoiceItem.quantity).desc())
    ).all()
    return dict(
        **_figures(
            db,
            patients_total=_count(Patient.id),
            patients_today=_count(Patient.id, Patient.created_at >= start, Patient.created_at < end),
            appointments_today=_count(Appointment.id, Appointment.scheduled_at >= start, Appointment.scheduled_at < end),
            visits_active=_count(Encounter.id, Encounter.status.in_(ACTIVE)),
            collected_today=_sum(Payment.amount, Payment.received_at >= start, Payment.received_at < end),
            collected_month=_sum(Payment.amount, Payment.received_at >= month_start),
            outstanding=_outstanding(),
            low_stock=_count(Drug.id, Drug.is_active, Drug.stock_quantity <= Drug.reorder_level),
        ),
        beds_total=sum(c["beds"] for c in census),
        beds_occupied=sum(c["occupied"] for c in census),
        census=census,
        staff=staff,
        dept_load=dept_load,
        revenue_by_cat=revenue_by_cat,
        recent_audit=db.scalars(select(AuditLog).options(joinedload(AuditLog.user)).order_by(AuditLog.id.desc()).limit(8)).all(),
    )


def doctor_ctx(db, start, end, user):
    queue = db.scalars(select(Encounter).options(joinedload(Encounter.patient))
                       .where(Encounter.status.in_(ACTIVE),
                              (Encounter.doctor_id == user.id) | Encounter.doctor_id.is_(None))).all()
    since = start - timedelta(days=2)
    inpatients = db.scalars(select(Admission).options(joinedload(Admission.patient), joinedload(Admission.bed).joinedload(Bed.ward))
                            .where(Admission.status == AdmissionStatus.ADMITTED, Admission.admitting_doctor_id == user.id)
                            .order_by(Admission.admitted_at)).all()
    scores = scores_for(db, {e.id: e.patient for e in queue} | {a.encounter_id: a.patient for a in inpatients})
    return dict(
        queue=_queue_sorted(queue, scores),
        scores=scores,
        alerts=_alerts(db, needs(user)),
        appointments=_todays_appointments(db, start, end, user.id),
        inpatients=inpatients,
        results=db.scalars(select(LabOrder).options(joinedload(LabOrder.patient), joinedload(LabOrder.test))
                           .where(LabOrder.ordered_by_id == user.id, LabOrder.status == LabStatus.COMPLETED,
                                  LabOrder.completed_at >= since)
                           .order_by(LabOrder.is_abnormal.desc(), LabOrder.completed_at.desc()).limit(10)).all(),
        seen_today=db.scalar(select(func.count(Encounter.id)).where(Encounter.doctor_id == user.id,
                                                                     Encounter.completed_at >= start, Encounter.completed_at < end)),
    )


def nurse_ctx(db, start, end, user):
    active = db.scalars(select(Encounter).options(joinedload(Encounter.patient), joinedload(Encounter.doctor))
                        .where(Encounter.status.in_(ACTIVE))).all()
    inpatients = db.scalars(select(Admission).options(joinedload(Admission.patient), joinedload(Admission.bed).joinedload(Bed.ward),
                                                      joinedload(Admission.admitting_doctor))
                            .where(Admission.status == AdmissionStatus.ADMITTED).order_by(Admission.admitted_at)).all()
    scores = scores_for(db, {a.encounter_id: a.patient for a in inpatients})
    return dict(
        alerts=_alerts(db, ClinicalAlert.acknowledged_at.is_(None)),
        doses_waiting=db.scalar(select(func.count(MedicationDose.id)).join(MedicationOrder).where(
            MedicationDose.status == DoseStatus.DUE, MedicationDose.due_at <= utcnow() + WINDOW,
            MedicationOrder.stopped_at.is_(None))) if settings.medication_chart else None,
        scores=scores,
        triage=_queue_sorted([e for e in active if e.status == EncounterStatus.WAITING]),
        awaiting_doctor=len([e for e in active if e.status == EncounterStatus.TRIAGED]),
        census=_ward_census(db),
        inpatients=sorted(inpatients, key=lambda a: -(scores[a.encounter_id].total if a.encounter_id in scores else 0)),
        cleaning=db.scalars(select(Bed).options(joinedload(Bed.ward)).where(Bed.status == BedStatus.CLEANING)).all(),
    )


def receptionist_ctx(db, start, end, user):
    appts = _todays_appointments(db, start, end)
    return dict(
        appointments=appts,
        counts={s: len([a for a in appts if a.status == s]) for s in AppointmentStatus},
        in_queue=db.scalar(select(func.count(Encounter.id)).where(Encounter.status.in_(ACTIVE))),
        recent_patients=db.scalars(select(Patient).order_by(Patient.id.desc()).limit(6)).all(),
    )


def pharmacist_ctx(db, start, end, user):
    soon = today_local() + timedelta(days=60)
    return dict(
        pending=db.scalars(select(Prescription).options(joinedload(Prescription.patient), joinedload(Prescription.doctor),
                                                        joinedload(Prescription.items))
                           .where(Prescription.status == PrescriptionStatus.PENDING).order_by(Prescription.created_at)).unique().all(),
        dispensed_today=db.scalar(select(func.count(Prescription.id)).where(Prescription.dispensed_at >= start, Prescription.dispensed_at < end)),
        low_stock=db.scalars(select(Drug).where(Drug.is_active, Drug.stock_quantity <= Drug.reorder_level).order_by(Drug.stock_quantity)).all(),
        expiring=db.scalars(select(Drug).where(Drug.is_active, Drug.expiry_date.is_not(None), Drug.expiry_date <= soon).order_by(Drug.expiry_date)).all(),
    )


def lab_ctx(db, start, end, user):
    open_orders = db.scalars(select(LabOrder).options(joinedload(LabOrder.patient), joinedload(LabOrder.test))
                             .where(LabOrder.status.in_([LabStatus.ORDERED, LabStatus.COLLECTED]))).all()
    return dict(
        worklist=sorted(open_orders, key=lambda o: (LAB_PRIORITY_RANK[o.priority], o.created_at))[:12],
        to_collect=len([o for o in open_orders if o.status == LabStatus.ORDERED]),
        in_process=len([o for o in open_orders if o.status == LabStatus.COLLECTED]),
        **_figures(
            db,
            done_today=_count(LabOrder.id, LabOrder.completed_at >= start, LabOrder.completed_at < end),
            abnormal_today=_count(LabOrder.id, LabOrder.completed_at >= start, LabOrder.completed_at < end, LabOrder.is_abnormal),
        ),
    )


def cashier_ctx(db, start, end, user):
    by_method = db.execute(select(Payment.method, func.sum(Payment.amount), func.count())
                           .where(Payment.received_at >= start, Payment.received_at < end).group_by(Payment.method)).all()
    open_invoices = db.scalars(select(Invoice).options(joinedload(Invoice.patient))
                               .where(Invoice.status.in_([InvoiceStatus.OPEN, InvoiceStatus.PARTIALLY_PAID]))
                               .order_by(Invoice.created_at.desc()).limit(12)).all()
    return dict(
        by_method=by_method,
        collected_today=sum((r[1] for r in by_method), Decimal(0)),
        **_figures(
            db,
            my_today=_sum(Payment.amount, Payment.received_by_id == user.id, Payment.received_at >= start, Payment.received_at < end),
            outstanding=_outstanding(),
        ),
        open_invoices=[i for i in open_invoices if i.balance > 0],
    )


CONTEXTS = {
    Role.ADMIN: admin_ctx, Role.DOCTOR: doctor_ctx, Role.NURSE: nurse_ctx, Role.RECEPTIONIST: receptionist_ctx,
    Role.PHARMACIST: pharmacist_ctx, Role.LAB_TECH: lab_ctx, Role.CASHIER: cashier_ctx,
}


@router.get("/")
def dashboard(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    start, end = day_bounds()
    ctx = CONTEXTS[user.role](db, start, end, user)
    return render(request, "dashboard/index.html", partial=f"dashboard/_{user.role.value}.html", **ctx)
