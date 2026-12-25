"""NEWS2 — the Royal College of Physicians' National Early Warning Score (2017), SpO₂ scale 1.

Valid from age 16 and outside pregnancy. SpO₂ scale 2 (hypercapnic respiratory failure, e.g. some COPD) is not supported.
"""
from dataclasses import dataclass
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import PRIORITY_RANK, Consciousness, Encounter, Priority, Vitals

MIN_AGE = 16
_WINDOW = 10  # recent readings per visit to look back through


@dataclass(frozen=True)
class Score:
    total: int
    red: tuple[str, ...]      # parameters scoring 3 on their own
    missing: tuple[str, ...]  # not recorded, so the true score may be higher
    vitals: Vitals

    @property
    def level(self) -> str:
        if self.total >= 7:
            return "high"
        if self.total >= 5:
            return "medium"
        if self.red:
            return "low_medium"
        return "incomplete" if self.missing else "low"

    @property
    def needs_doctor(self) -> bool:
        return self.level in ("high", "medium", "low_medium")

    @property
    def text(self) -> str:
        return f"{self.total}+" if self.missing else str(self.total)

    @property
    def tone(self) -> str:
        return {"high": "danger", "medium": "warn", "low_medium": "warn", "low": "success"}.get(self.level, "muted")

    @property
    def response(self) -> str:
        return {
            "high": "High risk: emergency assessment now, continuous monitoring.",
            "medium": "Medium risk: urgent doctor review, observations at least hourly.",
            "low_medium": f"One reading is severely abnormal ({', '.join(self.red)}): urgent doctor review, observations at least hourly.",
            "low": "Low risk: repeat observations every 4–6 hours." if self.total else "Low risk: repeat observations at least every 12 hours.",
            "incomplete": "Not enough readings for a full score.",
        }[self.level]


def _band(value, steps: list[tuple], otherwise: int) -> int:
    """Points for the first (upper limit, points) step the value does not exceed."""
    return next((points for limit, points in steps if value <= limit), otherwise)


def _age_on(born: date, day: date) -> int:
    return day.year - born.year - ((day.month, day.day) < (born.month, born.day))


def news2(v: Vitals, date_of_birth: date) -> Score | None:
    """None for children and for readings with nothing to score (e.g. weight only)."""
    if _age_on(date_of_birth, v.recorded_at.date()) < MIN_AGE:
        return None
    points = {
        "respiratory rate": None if v.respiratory_rate is None else _band(v.respiratory_rate, [(8, 3), (11, 1), (20, 0), (24, 2)], 3),
        "SpO₂": None if v.spo2 is None else _band(v.spo2, [(91, 3), (93, 2), (95, 1)], 0),
        "oxygen": None if v.on_oxygen is None else (2 if v.on_oxygen else 0),
        "systolic BP": None if v.systolic is None else _band(v.systolic, [(90, 3), (100, 2), (110, 1), (219, 0)], 3),
        "pulse": None if v.pulse is None else _band(v.pulse, [(40, 3), (50, 1), (90, 0), (110, 1), (130, 2)], 3),
        "consciousness": None if v.consciousness is None else (0 if v.consciousness == Consciousness.ALERT else 3),
        "temperature": None if v.temperature is None else _band(float(v.temperature), [(35.0, 3), (36.0, 1), (38.0, 0), (39.0, 1)], 2),
    }
    if all(p is None for name, p in points.items() if name not in ("oxygen", "consciousness")) and not v.consciousness:
        return None
    return Score(total=sum(p for p in points.values() if p), red=tuple(k for k, p in points.items() if p == 3),
                 missing=tuple(k for k, p in points.items() if p is None), vitals=v)


def current_score(readings: list[Vitals], date_of_birth: date) -> Score | None:
    """The score to act on, given readings newest first.

    A quick recheck of one reading must not hide a worse full set, so an incomplete newest score
    gives way to the last complete one when that is higher.
    """
    scores = [s for s in (news2(v, date_of_birth) for v in readings) if s]
    if not scores:
        return None
    newest = scores[0]
    if newest.missing:
        complete = next((s for s in scores if not s.missing), None)
        if complete and complete.total > newest.total:
            return complete
    return newest


def urgency(enc: Encounter, scores: dict[int, Score]) -> tuple:
    """Queue order: the triage priority or the score, whichever is more urgent; then higher score, then longest wait."""
    score = scores.get(enc.id)
    if score is None:
        return PRIORITY_RANK[enc.priority], 0, enc.checked_in_at
    by_score = {"high": Priority.EMERGENCY, "medium": Priority.URGENT, "low_medium": Priority.URGENT}.get(score.level, Priority.ROUTINE)
    return min(PRIORITY_RANK[enc.priority], PRIORITY_RANK[by_score]), -score.total, enc.checked_in_at


def scores_for(db: Session, patients_by_encounter: dict) -> dict[int, Score]:
    """Current score per visit, for the queues: {encounter_id: patient} → {encounter_id: Score}. One query."""
    if not patients_by_encounter:
        return {}
    rank = func.row_number().over(partition_by=Vitals.encounter_id, order_by=(Vitals.recorded_at.desc(), Vitals.id.desc()))
    recent = select(Vitals.id, rank.label("n")).where(Vitals.encounter_id.in_(list(patients_by_encounter))).subquery()
    rows = db.scalars(select(Vitals).join(recent, recent.c.id == Vitals.id).where(recent.c.n <= _WINDOW)
                      .order_by(Vitals.recorded_at.desc(), Vitals.id.desc())).all()
    grouped: dict[int, list[Vitals]] = {}
    for v in rows:
        grouped.setdefault(v.encounter_id, []).append(v)
    scored = {eid: current_score(vs, patients_by_encounter[eid].date_of_birth) for eid, vs in grouped.items()}
    return {eid: s for eid, s in scored.items() if s}
