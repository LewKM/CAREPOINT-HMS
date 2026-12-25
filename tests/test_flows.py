"""The safety features through the real app: every step is the request a member of staff would send."""
import html
import re
from datetime import date
from decimal import Decimal

import pytest

from tests.conftest import TEST_DATABASE_URL

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL is not set")

PASSWORD = "Test#Password1"


@pytest.fixture(scope="module")
def world():
    from app.db import Base, SessionLocal, engine
    from app.models import Department, Drug, LabTest, Role, User
    from app.security import hash_password

    if not engine.url.database.endswith("_test"):
        pytest.exit("TEST_DATABASE_URL must name a database ending in _test: its tables are dropped.")
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        dept = Department(name="OPD", code="OPD", consultation_fee=0)
        db.add(dept)
        db.flush()
        hashed = hash_password(PASSWORD)
        for key, role in [("doctor", Role.DOCTOR), ("doctor2", Role.DOCTOR), ("nurse", Role.NURSE), ("lab", Role.LAB_TECH),
                          ("pharmacy", Role.PHARMACIST), ("reception", Role.RECEPTIONIST)]:
            db.add(User(full_name=key.title(), email=f"{key}@test.local", role=role, department_id=dept.id,
                        password_hash=hashed, must_change_password=False))
        for name, generic in [("Amoxil", "Amoxicillin"), ("Panadol", "Paracetamol"), ("Brufen", "Ibuprofen"), ("Warfarin", "Warfarin")]:
            db.add(Drug(name=name, generic_name=generic, form="Tablet", unit_price=5, stock_quantity=500))
        db.add(LabTest(code="RBS", name="Random Blood Sugar", category="Bio", specimen="Blood", unit="mmol/L",
                       reference_range="3.9–7.8", price=100, critical_low=Decimal("2.8"), critical_high=25))
        db.commit()
    yield
    engine.dispose()


class Staff:
    def __init__(self, who):
        from fastapi.testclient import TestClient

        from app.main import app
        self.http = TestClient(app)
        self.csrf = self._token(self.http.get("/login").text)
        page = self.post("/login", email=f"{who}@test.local", password=PASSWORD)
        assert page.status_code == 200 and "/logout" in page.text
        self.csrf = self._token(page.text)

    @staticmethod
    def _token(page):
        return re.search(r'name="csrf_token" value="([^"]+)"', page)[1]

    def get(self, url):
        r = self.http.get(url)
        assert r.status_code == 200, (url, r.status_code)
        return html.unescape(r.text)

    def post(self, url, **data):
        return self.http.post(url, data={"csrf_token": self.csrf, **data})


@pytest.fixture(scope="module")
def staff(world):
    people = {}
    return lambda who: people.setdefault(who, Staff(who))


@pytest.fixture
def db(world):
    from app.db import SessionLocal
    with SessionLocal() as session:
        yield session


@pytest.fixture
def visit(db):
    from app.models import Department, Encounter, Gender, Patient

    def make(allergies=None, born=date(1980, 1, 1)):
        p = Patient(first_name="Test", last_name="Patient", gender=Gender.FEMALE, date_of_birth=born, allergies=allergies)
        db.add(p)
        db.flush()
        p.mrn = f"T{p.id:06d}"
        enc = Encounter(patient_id=p.id, department_id=db.query(Department).first().id, diagnosis="Test")
        db.add(enc)
        db.commit()
        return enc.id, p.id
    return make


def drug_id(db, name):
    from app.models import Drug
    return db.query(Drug.id).filter_by(name=name).scalar()


def rx_form(db, *names):
    n = len(names)
    return dict(drug_id=[drug_id(db, x) for x in names], dose=["1 tab"] * n, frequency=["BD"] * n,
                duration_days=["5"] * n, quantity=["10"] * n, instructions=[""] * n)


def prescriptions(db, patient_id):
    from app.models import Prescription
    db.rollback()
    db.expire_all()
    return db.query(Prescription).filter_by(patient_id=patient_id).order_by(Prescription.id).all()


def seen(page):
    return [html.unescape(k) for k in re.findall(r'name="seen" value="([^"]+)"', page)]


def test_a_safe_prescription_goes_straight_through(staff, db, visit):
    enc, patient = visit("Penicillin")
    r = staff("doctor").post(f"/visits/{enc}/prescriptions", **rx_form(db, "Panadol"))
    assert "sent to pharmacy" in r.text and len(prescriptions(db, patient)) == 1


def test_allergy_stops_the_prescription_until_a_reason_is_given(staff, db, visit):
    enc, patient = visit("Penicillin")
    doctor, form = staff("doctor"), rx_form(db, "Amoxil", "Panadol")
    live = doctor.http.get(f"/visits/{enc}/prescriptions/check", params={"drug_id": form["drug_id"]}).json()
    assert [a["severity"] for a in live["alerts"]] == ["critical"]

    r = doctor.post(f"/visits/{enc}/prescriptions", **form)
    assert r.status_code == 422 and "allergic to penicillin" in r.text and not prescriptions(db, patient)
    r = doctor.post(f"/visits/{enc}/prescriptions", **form, seen=seen(r.text), override_reason=" ")
    assert r.status_code == 422 and not prescriptions(db, patient)
    # A reason typed without having been shown the alert does not count.
    r = doctor.post(f"/visits/{enc}/prescriptions", **form, override_reason="Tolerated before")
    assert r.status_code == 422 and not prescriptions(db, patient)

    r = doctor.post(f"/visits/{enc}/prescriptions", **form, seen=seen(r.text), override_reason="Tolerated before")
    [rx] = prescriptions(db, patient)
    assert r.status_code == 200 and [a.override_reason for a in rx.alerts] == ["Tolerated before"]
    assert "Tolerated before" in staff("pharmacy").get(f"/pharmacy/prescriptions/{rx.id}")
    r = staff("pharmacy").post(f"/pharmacy/prescriptions/{rx.id}/dispense")  # already accepted: no second hurdle
    assert "Dispensed to" in r.text


def test_removing_the_risky_drug_from_the_review(staff, db, visit):
    enc, patient = visit("Penicillin")
    r = staff("doctor").post(f"/visits/{enc}/prescriptions?drop=0", **rx_form(db, "Amoxil", "Panadol"))
    assert "No alerts left" in r.text and "Amoxil" not in r.text and not prescriptions(db, patient)


def test_interaction_with_a_medicine_from_an_earlier_prescription(staff, db, visit):
    enc, patient = visit()
    doctor = staff("doctor")
    doctor.post(f"/visits/{enc}/prescriptions", **rx_form(db, "Warfarin"))
    r = doctor.post(f"/visits/{enc}/prescriptions", **rx_form(db, "Brufen"))
    assert r.status_code == 422 and "already prescribed" in r.text and len(prescriptions(db, patient)) == 1


def test_pharmacy_catches_an_allergy_recorded_after_prescribing(staff, db, visit):
    from app.models import Patient, PrescriptionStatus
    enc, patient = visit()
    staff("doctor").post(f"/visits/{enc}/prescriptions", **rx_form(db, "Amoxil"))
    [rx] = prescriptions(db, patient)
    db.get(Patient, patient).allergies = "Penicillin"
    db.commit()
    pharmacist, url = staff("pharmacy"), f"/pharmacy/prescriptions/{rx.id}"
    assert "Not dispensed" in pharmacist.post(f"{url}/dispense").text
    keys = seen(pharmacist.get(url))
    assert "Not dispensed" in pharmacist.post(f"{url}/dispense", seen=keys).text
    assert "Dispensed to" in pharmacist.post(f"{url}/dispense", seen=keys, override_reason="Dr Doctor confirmed by phone").text
    [rx] = prescriptions(db, patient)
    assert rx.status == PrescriptionStatus.DISPENSED and rx.alerts[0].override_reason.startswith("Dr Doctor")


SICK = dict(temperature="38.5", systolic="95", diastolic="60", pulse="120", respiratory_rate="26", spo2="92", on_oxygen="yes",
            consciousness="alert")


def alerts(db, enc):
    from app.models import ClinicalAlert
    db.rollback()
    db.expire_all()
    return db.query(ClinicalAlert).filter_by(encounter_id=enc).all()


def test_deterioration_alerts_a_doctor_and_holds_the_visit_open(staff, db, visit):
    enc, _ = visit()
    nurse, doctor = staff("nurse"), staff("doctor")
    r = nurse.post(f"/visits/{enc}/vitals", **SICK)
    assert "doctors have been alerted" in r.text and "NEWS2 12" in r.text
    nurse.post(f"/visits/{enc}/vitals", **{**SICK, "pulse": "135"})
    [alert] = alerts(db, enc)  # updated, not stacked
    assert alert.title.endswith("13") and alert.recipient_id is None
    assert doctor.http.get("/alerts/count").json()["open"] >= 1
    from app.models import Encounter, Priority
    urgent, _ = visit()
    db.get(Encounter, urgent).priority = Priority.URGENT
    db.commit()
    queue = doctor.get("/visits")  # still "Routine", but the score puts this patient ahead
    assert queue.index(f'data-href="/visits/{enc}"') < queue.index(f'data-href="/visits/{urgent}"')
    assert "NEWS2 13" in nurse.get("/visits") and "NEWS2" not in staff("reception").get("/visits")

    assert nurse.post(f"/alerts/{alert.id}/acknowledge", action_taken="x").status_code == 403
    doctor.post(f"/visits/{enc}/start")
    assert "before closing" in doctor.post(f"/visits/{enc}/complete").text
    assert "Write what you are doing" in doctor.post(f"/alerts/{alert.id}/acknowledge").text
    assert "Alert acknowledged" in doctor.post(f"/alerts/{alert.id}/acknowledge", action_taken="Sepsis bundle started").text
    assert "already acknowledged" in staff("doctor2").post(f"/alerts/{alert.id}/acknowledge", action_taken="Me too").text
    assert "Sepsis bundle started" in doctor.get("/alerts?view=done")
    assert "closed" in doctor.post(f"/visits/{enc}/complete").text


def test_children_and_well_adults_raise_nothing(staff, db, visit):
    child, _ = visit(born=date(2020, 1, 1))
    well, _ = visit()
    staff("nurse").post(f"/visits/{child}/vitals", **SICK)
    staff("nurse").post(f"/visits/{well}/vitals", temperature="37", systolic="120", pulse="70", respiratory_rate="14", spo2="98",
                        on_oxygen="no", consciousness="alert")
    assert not alerts(db, child) and not alerts(db, well)


def order_glucose(staff, db, enc):
    from app.models import LabOrder, LabTest
    staff("doctor").post(f"/visits/{enc}/lab-orders", test_id=[db.query(LabTest.id).scalar()], priority="stat")
    db.rollback()
    db.expire_all()
    order = db.query(LabOrder).filter_by(encounter_id=enc).one()
    staff("lab").post(f"/lab/orders/{order.id}/collect")
    return order.id


def test_critical_result_is_confirmed_then_alerts_the_requesting_doctor(staff, db, visit):
    from app.models import LabOrder, LabStatus
    enc, _ = visit()
    oid, tech = order_glucose(staff, db, enc), staff("lab")
    r = tech.post(f"/lab/orders/{oid}/result", result_value="1.9")
    db.rollback()
    db.expire_all()
    assert r.status_code == 422 and "Not released yet" in r.text and db.get(LabOrder, oid).status == LabStatus.COLLECTED
    r = tech.post(f"/lab/orders/{oid}/result", result_value="1.8", confirmed_value="1.9")  # changed: ask again
    assert r.status_code == 422
    r = tech.post(f"/lab/orders/{oid}/result", result_value="1.9", confirmed_value="1.9")
    assert "Not acknowledged yet" in r.text
    [alert] = alerts(db, enc)
    assert alert.recipient.email == "doctor@test.local" and "1.9 mmol/L" in alert.detail
    assert "Critical result" in staff("doctor").get("/alerts") and "Critical result" in staff("doctor").get("/")
    staff("doctor").post(f"/alerts/{alert.id}/acknowledge", action_taken="IV dextrose")
    assert "Acknowledged by" in tech.get(f"/lab/orders/{oid}")


@pytest.mark.parametrize("value, ticked, flag, abnormal", [
    ("5.0", {}, "normal", False), ("9.0", {}, "high", True), ("see comment", {}, None, False),
    ("see comment", {"is_abnormal": "on"}, "abnormal", True), ("9.0", {"is_critical": "on"}, "critical", True),
])
def test_result_flags(staff, db, visit, value, ticked, flag, abnormal):
    from app.models import LabOrder
    enc, _ = visit()
    oid = order_glucose(staff, db, enc)
    staff("lab").post(f"/lab/orders/{oid}/result", result_value=value, **ticked)
    db.rollback()
    db.expire_all()
    o = db.get(LabOrder, oid)
    db.refresh(o)
    assert (o.result_flag, o.is_abnormal, len(alerts(db, enc))) == (flag, abnormal, int(flag == "critical"))


def test_pages_and_documents_render_with_the_new_data(staff, db, visit):
    from app.models import Admission, Bed, BedStatus, Ward, WardType
    enc, patient = visit("Penicillin")
    ward = Ward(name="Ward", code="W", ward_type=WardType.GENERAL, daily_rate=0, beds=[Bed(label="W-1", status=BedStatus.AVAILABLE)])
    db.add(ward)
    db.commit()
    staff("nurse").post(f"/visits/{enc}/vitals", **SICK)
    doctor = staff("doctor")
    doctor.post(f"/visits/{enc}/admit", bed_id=ward.beds[0].id, reason="Sepsis")
    adm = db.query(Admission).filter_by(encounter_id=enc).one()
    page = doctor.get(f"/admissions/{adm.id}")
    assert "NEWS2 12" in page and "Needs acknowledging" in page
    r = doctor.post(f"/admissions/{adm.id}/discharge", condition="Improved", summary="Better")
    assert "before discharging" in r.text
    assert "NEWS2 12" in staff("nurse").get("/")
    assert "Early warning score" in doctor.get(f"/visits/{enc}/summary")
    assert doctor.http.get(f"/visits/{enc}/summary?format=pdf").content.startswith(b"%PDF")
    for url in (f"/visits/{enc}", f"/patients/{patient}", "/visits?mine=1", "/alerts?view=all"):
        doctor.get(url)
    for url in ("/lab", "/lab/tests", "/lab/tests/1", "/"):
        staff("lab").get(url)


def test_test_limits_must_be_in_order(staff, db):
    from app.models import LabTest
    form = dict(code="K", name="Potassium", category="Bio", specimen="Serum", price="100", ref_low="3.5", ref_high="5.1", critical_high="6.5")
    assert "must rise in order" in staff("lab").post("/lab/tests", **form, critical_low="4").text
    staff("lab").post("/lab/tests", **form, critical_low="2.5")
    db.rollback()
    db.expire_all()
    assert db.query(LabTest).filter_by(code="K").one().critical_low == Decimal("2.5")
    assert "≤ 2.5" in staff("lab").get("/lab/tests")
