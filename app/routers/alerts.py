from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from ..config import settings
from ..db import get_db
from ..models import ClinicalAlert, Role, User, utcnow
from ..security import require
from ..services.alerts import ESCALATE_AFTER, count_open, needs
from ..services.audit import audit
from ..services.medication import raise_overdue_alerts
from ..templating import back, flash, render
from ..utils import paginate

router = APIRouter(prefix="/alerts")


@router.get("")
def index(request: Request, view: str = "", page: int = 1, user: User = Depends(require("alerts.view")),
          db: Session = Depends(get_db)):
    stmt = select(ClinicalAlert).options(joinedload(ClinicalAlert.patient), joinedload(ClinicalAlert.recipient),
                                         joinedload(ClinicalAlert.acknowledged_by))
    if view == "done":
        stmt = stmt.where(ClinicalAlert.acknowledged_at.is_not(None)).order_by(ClinicalAlert.acknowledged_at.desc())
    else:
        if view != "all" and user.role == Role.DOCTOR:
            view = "mine"
            stmt = stmt.where(needs(user))
        else:
            view = "all"
            stmt = stmt.where(ClinicalAlert.acknowledged_at.is_(None))
        stmt = stmt.order_by(ClinicalAlert.severity, ClinicalAlert.created_at)  # "critical" sorts before "warning"
    return render(request, "alerts/index.html", page=paginate(db, stmt, page), view=view,
                  escalated_before=utcnow() - ESCALATE_AFTER)


@router.get("/count")
def count(user: User = Depends(require("alerts.view")), db: Session = Depends(get_db)):
    """Polled by the bell in the top bar, which also keeps the overdue-dose alerts current."""
    if settings.medication_chart:
        raise_overdue_alerts()
    return {"open": count_open(db, *([needs(user)] if user.role == Role.DOCTOR else []))}


@router.post("/{alert_id}/acknowledge")
def acknowledge(request: Request, alert_id: int, action_taken: Annotated[str, Form()] = "",
                user: User = Depends(require("alerts.acknowledge")), db: Session = Depends(get_db)):
    alert = db.scalar(select(ClinicalAlert).where(ClinicalAlert.id == alert_id).with_for_update())
    if not alert:
        raise HTTPException(404)
    if alert.acknowledged_at:
        flash(request, f"{alert.acknowledged_by.display_name} has already acknowledged this alert.", "error")
        return back(request, "/alerts")
    if not action_taken.strip():
        flash(request, "Write what you are doing about it before acknowledging.", "error")
        return back(request, "/alerts")
    alert.acknowledged_at, alert.acknowledged_by_id, alert.action_taken = utcnow(), user.id, action_taken.strip()
    audit(db, request, user, "alert.acknowledged", "clinical_alert", alert.id, alert.title)
    db.commit()
    flash(request, "Alert acknowledged.")
    return back(request, "/alerts")
