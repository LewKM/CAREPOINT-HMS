"""The inpatient medication chart, end to end."""
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from tests.conftest import TEST_DATABASE_URL
from tests.test_flows import Staff, alerts, db, rx_form, seen, staff, visit, world  # noqa: F401

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not set")


@pytest.fixture
def ward(db, staff, visit):  # noqa: F811
    """An admitted patient: (encounter id, admission, mrn)."""
    from app.models import Admission, Bed, BedStatus, Patient, Ward, WardType

    def admit(allergies=None):
        enc, pid = visit(allergies)
        w = db.query(Ward).first()
        if not w:
            w = Ward(name="Ward", code="W", ward_type=WardType.GENERAL, daily_rate=0)
            db.add(w)
            db.flush()
        bed = Bed(ward_id=w.id, label=f"W-{enc}", status=BedStatus.AVAILABLE)
        db.add(bed)
        db.commit()
        staff("doctor").post(f"/visits/{enc}/admit", bed_id=bed.id, reason="Test")
        return enc, db.query(Admission).filter_by(encounter_id=enc).one(), db.get(Patient, pid).mrn
    return admit


def prescribe(staff, db, enc, name, freq, **extra):  # noqa: F811
    r = staff("doctor").post(f"/visits/{enc}/prescriptions", **{**rx_form(db, name), "frequency": [freq], **extra})
    assert r.status_code == 200, r.text[:300]
    return r


def orders(db, adm):  # noqa: F811
    from app.models import MedicationOrder
    db.rollback()
    db.expire_all()
    return db.query(MedicationOrder).filter_by(admission_id=adm.id).order_by(MedicationOrder.id).all()


def make_due(db, order, minutes=0):  # noqa: F811
    """Move the first dose so it was due `minutes` ago."""
    from app.models import utcnow
    dose = min((d for d in order.doses if d.status == "due"), key=lambda d: d.due_at)
    dose.due_at = utcnow() - timedelta(minutes=minutes)
    db.commit()
    return dose


def test_a_dose_from_prescription_to_given(staff, db, ward):  # noqa: F811
    enc, adm, mrn = ward()
    assert "Next dose" in prescribe(staff, db, enc, "Panadol", "TDS").text
    [order] = orders(db, adm)
    assert len(order.doses) == 15
    dose, nurse = make_due(db, order), staff("nurse")
    assert f"/medication/doses/{dose.id}" in nurse.get("/medication") and "due or overdue" in nurse.get("/")
    url = f"/medication/doses/{dose.id}"
    page = nurse.get(url)
    assert mrn not in page  # must come from the wrist
    code = f"RXI-{order.prescription_item_id}"

    assert "Scan the wristband" in nurse.post(url, label=code).text
    assert "different patient" in nurse.post(url, wristband="CP999999", label=code).text
    assert "different medicine" in nurse.post(url, wristband=mrn, label="RXI-0").text
    assert "Scan the medicine label" in nurse.post(url, wristband=mrn).text
    assert orders(db, adm)[0].doses and not [d for d in orders(db, adm)[0].doses if d.status == "given"]
    r = nurse.post(url, wristband=f" {mrn.lower()} ", label=code)
    assert "recorded as given" in r.text
    [given] = [d for d in orders(db, adm)[0].doses if d.status == "given"]
    assert given.label_scanned and given.recorded_by.email == "nurse@test.local"
    assert nurse.post(url, wristband=mrn, label=code).status_code == 409

    from app.models import AuditLog
    assert {"dose.wrong_patient", "dose.wrong_medicine", "dose.given"} <= {a for a, in db.query(AuditLog.action)}


def test_early_and_repeat_doses_need_a_reason(staff, db, ward):  # noqa: F811
    enc, adm, mrn = ward()
    prescribe(staff, db, enc, "Panadol", "BD")
    [order] = orders(db, adm)
    first = make_due(db, order)
    nurse = staff("nurse")
    ok = dict(wristband=mrn, label_checked="on")
    nurse.post(f"/medication/doses/{first.id}", **ok)
    later = sorted((d for d in orders(db, adm)[0].doses if d.status == "due"), key=lambda d: d.due_at)[2]
    url = f"/medication/doses/{later.id}"
    r = nurse.post(url, **ok)
    assert r.status_code == 422 and "Too early" in r.text and "Already given" in r.text
    assert nurse.post(url, **ok, reason="Doctor asked").status_code == 422  # not without having seen the warnings
    assert nurse.post(url, **ok, seen=seen(r.text), reason="").status_code == 422
    assert "recorded as given" in nurse.post(url, **ok, seen=seen(r.text), reason="Doctor asked for it now").text


def test_as_needed_medicine_and_the_same_drug_twice(staff, db, ward):  # noqa: F811
    from app.models import Drug
    enc, adm, mrn = ward()
    if not db.query(Drug).filter_by(name="Calpol").first():
        db.add(Drug(name="Calpol", generic_name="Paracetamol", form="Syrup", unit_price=5, stock_quantity=50))
        db.commit()
    prescribe(staff, db, enc, "Panadol", "PRN")
    r = staff("doctor").post(f"/visits/{enc}/prescriptions", **{**rx_form(db, "Calpol"), "frequency": ["PRN"]})
    prescribe(staff, db, enc, "Calpol", "PRN", seen=seen(r.text))
    a, b = orders(db, adm)
    nurse, ok = staff("nurse"), dict(wristband=mrn, label_checked="on")
    assert "recorded as given" in nurse.post(f"/medication/orders/{a.id}/give", **ok).text
    assert "Already given" in nurse.post(f"/medication/orders/{a.id}/give", **ok).text
    assert "same medicine" in nurse.post(f"/medication/orders/{b.id}/give", **ok).text


def test_two_nurses_cannot_record_the_same_dose(staff, db, ward):  # noqa: F811
    enc, adm, mrn = ward()
    prescribe(staff, db, enc, "Panadol", "PRN")
    prescribe(staff, db, enc, "Brufen", "BD")
    prn, regular = orders(db, adm)
    dose = make_due(db, regular)
    people, ok = [Staff("nurse"), Staff("doctor")], dict(wristband=mrn, label_checked="on")
    for url in (f"/medication/doses/{dose.id}", f"/medication/orders/{prn.id}/give"):
        with ThreadPoolExecutor(2) as pool:
            codes = sorted(pool.map(lambda p: p.post(url, **ok).status_code, people))
        assert codes[0] == 200 and codes[1] in (409, 422), (url, codes)
    assert [len([d for d in o.doses if d.status == "given"]) for o in orders(db, adm)] == [1, 1]


def test_allergy_added_during_the_stay_is_caught_at_the_bedside(staff, db, ward):  # noqa: F811
    enc, adm, mrn = ward()
    prescribe(staff, db, enc, "Amoxil", "TDS")
    [order] = orders(db, adm)
    assert order.is_critical
    dose = make_due(db, order)
    adm.patient.allergies = "Penicillin"
    db.commit()
    r = staff("nurse").post(f"/medication/doses/{dose.id}", wristband=mrn, label_checked="on")
    assert r.status_code == 422 and "allergic to penicillin" in r.text


def test_unknown_frequency_waits_for_times(staff, db, ward):  # noqa: F811
    enc, adm, _ = ward()
    assert "recognised" in prescribe(staff, db, enc, "Panadol", "twice weekly").text
    [order] = orders(db, adm)
    assert order.needs_times and not order.doses
    nurse, url = staff("nurse"), f"/medication/orders/{order.id}/times"
    assert "Enter the dose times" in nurse.post(url, times="8am").text
    nurse.post(url, times="20:00, 8:00".replace("8:00", "08:00"), every_days="3")
    first = orders(db, adm)[0].doses
    assert orders(db, adm)[0].times == "08:00,20:00" and len(first) in (3, 4)  # depends on whether 08:00 has passed today
    before = {d.id for d in first}
    nurse.post(url, times="08:00,20:00", every_days="3")  # same again: nothing is lost or doubled
    assert {d.id for d in orders(db, adm)[0].doses} == before
    nurse.post(url, times="08:00", every_days="1")
    assert len(orders(db, adm)[0].doses) == 5


def test_overdue_critical_dose_alerts_once_and_recording_it_answers(staff, db, ward):  # noqa: F811
    enc, adm, mrn = ward()
    prescribe(staff, db, enc, "Amoxil", "TDS")
    prescribe(staff, db, enc, "Panadol", "TDS")
    antibiotic, painkiller = orders(db, adm)
    dose = make_due(db, antibiotic, 90)
    make_due(db, painkiller, 90)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda w: w.get("/alerts/count"), [staff("doctor"), staff("nurse")]))
    staff("nurse").get("/alerts/count")
    [alert] = alerts(db, enc)
    assert alert.title == "Overdue dose: Amoxil" and alert.recipient.email == "doctor@test.local"
    r = staff("nurse").post(f"/medication/doses/{dose.id}", status="held", reason="Going to theatre")
    assert "recorded as held" in r.text
    [alert] = alerts(db, enc)
    assert alert.acknowledged_at and "Going to theatre" in alert.action_taken


def test_correcting_a_mistake(staff, db, ward):  # noqa: F811
    enc, adm, _ = ward()
    prescribe(staff, db, enc, "Panadol", "TDS")
    [order] = orders(db, adm)
    dose = make_due(db, order)
    nurse = staff("nurse")
    assert "Write why" in nurse.post(f"/medication/doses/{dose.id}", status="refused").text
    nurse.post(f"/medication/doses/{dose.id}", status="refused", reason="Vomiting")
    assert "Vomiting" in nurse.get(f"/admissions/{adm.id}")
    assert "Entry corrected" in nurse.post(f"/medication/doses/{dose.id}/correct", reason="Wrong patient's chart").text
    db.refresh(dose)
    from app.models import AuditLog
    assert dose.status == "due" and "Vomiting" in db.query(AuditLog.detail).filter_by(action="dose.corrected").first()[0]


def test_stopping_and_discharge_close_every_dose(staff, db, ward):  # noqa: F811
    enc, adm, _ = ward()
    prescribe(staff, db, enc, "Panadol", "TDS")
    prescribe(staff, db, enc, "Brufen", "BD")
    one, two = orders(db, adm)
    make_due(db, two, 20)
    assert staff("nurse").post(f"/medication/orders/{one.id}/stop", reason="No").status_code == 403
    staff("doctor").post(f"/medication/orders/{one.id}/stop", reason="No longer needed")
    assert {d.status for d in orders(db, adm)[0].doses} == {"cancelled"}
    r = staff("doctor").post(f"/admissions/{adm.id}/discharge", condition="Improved", summary="Better")
    assert "discharged" in r.text
    two = orders(db, adm)[1]
    assert sorted(d.status for d in two.doses).count("missed") == 1 and not [d for d in two.doses if d.status == "due"]
    pdf = staff("doctor").http.get(f"/admissions/{adm.id}/discharge-summary?format=pdf")
    assert "Medicines given on the ward" in staff("doctor").get(f"/admissions/{adm.id}/discharge-summary") and pdf.content.startswith(b"%PDF")


def test_prescription_from_before_admission_is_added_by_hand_and_cancelling_stops_it(staff, db, visit):  # noqa: F811
    from app.models import Admission, Bed, BedStatus, Ward, WardType
    enc, _ = visit()
    prescribe(staff, db, enc, "Panadol", "BD")
    w = db.query(Ward).first() or Ward(name="Ward", code="W", ward_type=WardType.GENERAL, daily_rate=0)
    bed = Bed(ward=w, label=f"W-{enc}", status=BedStatus.AVAILABLE)
    db.add(bed)
    db.commit()
    staff("doctor").post(f"/visits/{enc}/admit", bed_id=bed.id, reason="Test")
    adm = db.query(Admission).filter_by(encounter_id=enc).one()
    assert not orders(db, adm)
    path = re.search(r"/medication/admissions/\d+/items/\d+", staff("nurse").get(f"/admissions/{adm.id}"))[0]
    staff("nurse").post(path)
    assert staff("nurse").post(path).status_code == 409
    [order] = orders(db, adm)
    staff("pharmacy").post(f"/pharmacy/prescriptions/{order.item.prescription_id}/cancel", reason="Out of stock")
    assert orders(db, adm)[0].stopped_at


def test_wristband_labels_and_access(staff, db, ward):  # noqa: F811
    enc, adm, mrn = ward("Latex")
    prescribe(staff, db, enc, "Panadol", "BD")
    [order] = orders(db, adm)
    band = f"/medication/admissions/{adm.id}/wristband"
    assert "<svg" in staff("nurse").get(band) and "Latex" in staff("nurse").get(band)
    assert "Latex" not in staff("reception").get(band)
    assert f"RXI-{order.prescription_item_id}" in staff("pharmacy").get(f"/medication/prescriptions/{order.item.prescription_id}/labels")
    for who in ("reception", "lab", "pharmacy"):
        assert staff(who).http.get("/medication").status_code == 403
    assert "chart" not in staff("reception").get(f"/admissions/{adm.id}").lower().replace("chart-no", "")
