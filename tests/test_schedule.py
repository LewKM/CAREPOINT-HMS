from datetime import datetime, timedelta

import pytest

from app.models import Drug
from app.services.medication import due_times, is_time_critical, plan_for
from app.utils import TZ


@pytest.mark.parametrize("text, times", [
    ("OD", 1), ("bd", 2), ("B.D.", 2), ("TDS", 3), ("QID", 4), ("Nocte", 1), ("6 hourly", 4), ("6-hourly", 4), ("every 8 hours", 3),
    ("q12h", 2), ("Q4H", 6), ("three  times daily", 3),
])
def test_daily_frequencies(text, times):
    plan = plan_for(text)
    assert (len(plan.times), plan.every_days, plan.prn, plan.stat) == (times, 1, False, False)


def test_weekly_is_never_daily():
    assert plan_for("once weekly").every_days == 7 and plan_for("Weekly").every_days == 7
    assert plan_for("alternate days").every_days == 2


@pytest.mark.parametrize("text", ["OD weekly", "BD on Mondays", "twice weekly", "5 hourly", "once daily for 3 days then BD", "", "2x", "monthly",
                                  "BD PRN weekly", "weekly PRN"])
def test_anything_not_fully_understood_is_left_for_a_person(text):
    assert not plan_for(text).understood


def test_as_needed_and_stat():
    assert plan_for("STAT").stat
    assert (plan_for("PRN").prn, plan_for("PRN").min_hours) == (True, 4)
    assert (plan_for("TDS PRN").min_hours, plan_for("6 hourly as needed").min_hours, plan_for("4 hourly prn").min_hours) == (8, 6, 4)


def at(day, clock):
    return datetime.fromisoformat(f"2026-12-{day:02d}T{clock}").replace(tzinfo=TZ)


def local(slots):
    return [s.astimezone(TZ).strftime("%d %H:%M") for s in slots]


@pytest.mark.parametrize("freq, days, count", [("OD", 5, 5), ("BD", 5, 10), ("TDS", 7, 21), ("6 hourly", 2, 8), ("weekly", 28, 4), ("alternate days", 10, 5)])
@pytest.mark.parametrize("clock", ["00:00", "07:59", "08:00", "13:15", "23:30"])
def test_a_course_has_the_right_number_of_doses(freq, days, count, clock):
    plan, start = plan_for(freq), at(1, clock)
    slots = due_times(plan.times, plan.every_days, start, start + timedelta(days=days))
    assert len(slots) == count and all(s > start for s in slots) and slots == sorted(set(slots))


def test_dose_times_are_hospital_time():
    assert local(due_times(("08:00", "20:00"), 1, at(1, "09:00"), at(2, "09:00"))) == ["01 20:00", "02 08:00"]
    assert local(due_times(("08:00",), 7, at(1, "09:00"), at(20, "09:00"))) == ["02 08:00", "09 08:00", "16 08:00"]


def test_time_critical_medicines():
    assert is_time_critical(Drug(name="Rocephin", generic_name="Ceftriaxone")) and is_time_critical(Drug(name="Actrapid", generic_name="Insulin"))
    assert not is_time_critical(Drug(name="Panadol", generic_name="Paracetamol"))
