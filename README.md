# CarePoint HMS

A hospital management system built with FastAPI, SQLAlchemy 2, Alembic and PostgreSQL (Neon). Pages are server-rendered Jinja templates on a custom design system with light and dark themes, so there is no frontend build step.

## Quick start

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env              # set DATABASE_URL and SECRET_KEY
.venv/bin/alembic upgrade head    # create the schema
.venv/bin/python -m scripts.seed --demo   # reference data + one account per role (dev only)
./scripts/dev.sh                  # http://127.0.0.1:8010
```

Or in Docker:

```bash
./bin/dev-up                     # dev stack on http://localhost:8010 (reloads on code changes)
RUN_SEEDS=true ./bin/dev-up      # also seed reference data + demo accounts
docker compose up -d --build     # production, behind caddy-proxy on the shared 'web' network
```

Without `--demo`, the seed creates only the reference data and one administrator with a random temporary password, which must be changed at first sign-in. Use that mode for production.

Demo accounts all use the password `CarePoint#2026`:

| Role | Email |
|---|---|
| Hospital Administrator | admin@carepoint.local |
| Doctor | d.otieno@carepoint.local · a.hassan@… · p.kiprono@… |
| Nurse | m.achieng@carepoint.local · j.mutua@… |
| Receptionist | reception@carepoint.local |
| Pharmacist | pharmacy@carepoint.local |
| Lab Technician | lab@carepoint.local |
| Cashier | cashier@carepoint.local |

## Roles

Access is defined once in `app/permissions.py`. Route guards (`require("perm")`), template controls (`can(user, "perm")`) and the sidebar (`NAV` in `app/templating.py`) all read the same keys.

| Role | Does | Cannot |
|---|---|---|
| **Administrator** | Staff accounts, departments and fees, wards and beds, lab and drug price lists, billing oversight, voiding bills, audit log | Read or write clinical notes, vitals, results or prescriptions |
| **Doctor** | Acknowledging clinical alerts, consultations, diagnosis, prescriptions, lab orders, admission, progress notes, discharge | Billing, stock, registration |
| **Nurse** | Triage and vitals, viewing clinical alerts, triage priority, nursing notes, bed transfers, bed turnover | Prescribe, order labs, discharge |
| **Receptionist** | Register and edit patients, book, cancel and mark no-shows, check in, walk-in and emergency visits, bed board | Any clinical record |
| **Pharmacist** | Dispensing queue, dispense or cancel, formulary, restock and write-off | Clinical notes |
| **Lab Technician** | Worklist (STAT → urgent → routine), sample collection, result release, abnormal flags, test catalogue | Clinical notes |
| **Cashier** | Bills, payments (cash, M-Pesa, card, insurance, bank), receipts, daily collections | Void bills, clinical records |

## Patient flow

```
Register → Book → Check in ─┐
               Walk-in ─────┴→ Triage (nurse) → Consultation (doctor) ─┬→ Close visit
                                                                      ├→ Prescription → Pharmacy dispenses
                                                                      ├→ Lab order → Collect → Result
                                                                      └→ Admit → Ward notes / transfer → Discharge
```

**One bill per visit.** Each chargeable event posts to the visit's invoice automatically:

- Check-in adds the department's consultation fee.
- Each lab order adds the test price; cancelling the order posts a credit line.
- Dispensing adds each drug at quantity × unit price.
- A ward transfer bills the bed-days at the old ward's rate. Discharge bills the rest at the current ward's rate.

The cashier only collects payments. Manual charges and credits are available for anything else, such as procedures and waivers.

## Clinical safety

These checks support clinical judgement; they don't replace it. **Before relying on them, have the pharmacist review `services/drug_rules.py` and the lab confirm the critical limits.**

**Prescribing** (`services/safety.py`)
- Each drug is checked against the patient's allergies, the other drugs on the prescription, and every medicine whose course is still running. Alerts appear as drugs are picked and the server checks again on sending.
- **Critical** alerts (recorded allergy, dangerous combination) need a written reason. **Warnings** need to be seen and accepted. Both are stored with the prescription and shown to the pharmacist.
- The pharmacy checks again before dispensing, so an allergy or prescription added in between is caught.
- Matching uses the drug's name and **generic name**, so fill in the generic name for every drug. The list covers common, serious combinations, not every interaction. Anything it doesn't recognise is listed under "Check these yourself".
- It does not check doses, pregnancy, kidney function, age or existing conditions.

**Early warning score** (`services/early_warning.py`)
- Vitals produce a NEWS2 score for patients aged 16 and over. It appears on the visit, the queues, the ward round list and the admission. In the queue, a score of 7 or more ranks with emergencies and 5–6 with urgent, even if triage priority was left lower.
- A score of 5 or more, or any single reading scoring 3, alerts the doctors.
- Readings that weren't taken are named and the score shows as "4+". NEWS2 is not valid in pregnancy, and SpO₂ scale 2 (for some COPD patients) isn't supported.

**Lab flags** (`services/lab_flags.py`)
- A single number, or a plain positive/negative, is flagged against the test's limits (Lab tests → Edit), or against a simple reference range such as `3.9–7.8`. Limits are the same for every age and sex.
- Panels typed as text (FBC, UEC, LFT) can't be judged automatically. The technician ticks **Abnormal** or **Critical**.
- Critical limits are blank until the lab sets them; new installs get glucose only (≤ 2.8 or ≥ 25 mmol/L). A critical value must be confirmed before release.

**Medication chart** (`/medication`, `services/medication.py`), on when `MEDICATION_CHART=true`
- Prescriptions written during an admission become timed doses on the admission page. Earlier ones are added with one click. **The nursing lead should agree the standard times** at the top of `services/medication.py` (BD is 08:00 and 20:00).
- Only frequencies understood in full are scheduled. Anything else ("twice weekly") waits, in red, until a doctor or nurse sets the times. The first dose is at the next standard time; prescribe STAT for one now.
- To give a dose, the nurse scans or types the wristband number and scans the medicine label, or confirms having read it. A wrong wristband or label is refused and kept in the audit log.
- Doses that are early, too close together, the same medicine from two prescriptions, or against a new allergy need a written reason.
- Refused, held and missed doses need a reason. A mistaken entry can be taken back by whoever made it, or a doctor.
- Antibiotics, insulin, anticoagulants, epilepsy drugs and antimalarials are time-critical: an hour overdue raises a clinical alert. This check runs while a doctor or nurse has the app open.
- Print wristbands from the admission page and medicine labels from the pharmacy. USB scanners work anywhere. The camera button needs HTTPS and a browser that can read QR codes, such as Chrome on Android.

**Clinical alerts** (`/alerts`)
- Critical results and early warning scores stay open until a doctor writes what they are doing about them. After 30 minutes an alert shows to every doctor.
- A visit can't be closed, or a patient discharged, with an open alert.

## Safeguards

- Sessions are signed cookies with a rolling 8-hour expiry. Every form carries a CSRF token. Changing a user's role or password, or deactivating them, signs out their other sessions straight away.
- After 5 failed sign-ins the account locks for 15 minutes. New accounts and admin password resets issue a temporary password that must be changed at first sign-in.
- An audit log records sign-ins, every view of a patient, visit or admission, and every change, with the user and IP address.
- Patient pages are sent with `Cache-Control: no-store`.
- Overlapping appointments for the same doctor are refused. A patient can't have two open visits. Beds and drug stock are row-locked when assigned or dispensed.
- Vitals outside adult reference ranges are flagged red. Allergies appear on every clinical screen and on the prescribing and dispensing forms.

## Working day

- **Sidebar:** sections work as an accordion: opening one (Front desk, Finance…) closes the others, and the section holding the current page is the one open when a page loads. Use the panel button next to the logo, or **Ctrl+B**, to shrink the whole sidebar to an icon rail, where hovering an icon shows its name. The rail setting is remembered in this browser.
- **Ctrl+K** (⌘K) opens the command palette: every page and action the role may use, plus patient search by name, MRN, phone or ID. `/` jumps to the patient search box.
- Queues update themselves every 20–30 s: the visit queue, every dashboard, the pharmacy queue, the lab worklist and appointments. New arrivals are highlighted, and a background tab gets a ● in its title. A region the user is typing in is left alone.
- Waiting times turn amber after 30 minutes and red after an hour.
- Documents: **visit summary**, **lab report**, **discharge summary** and **invoice / receipt**. Each opens as an A4 preview with **Print** and **Download PDF**, and every print or download is recorded in the audit log.

## Documents & PDF

Each document is one template in `templates/print/`, styled by `static/css/print.css`. Add `?format=pdf` to any document URL and `services/documents.py` renders the same HTML to PDF with WeasyPrint.

- **Page:** A4 (210 × 297 mm), margins 16 / 15 / 20 mm. Every page carries a footer with the hospital, document type, patient and MRN, plus "Page n of N".
- **Long documents:** table headers repeat on each page, and rows, vitals and signature blocks never split across a page break.
- **Paid / void:** a paid receipt carries a PAID watermark. A void invoice is marked VOID, with "VOID — NOT VALID FOR PAYMENT" in the top margin of every page.
- **Same output both ways:** the stylesheet uses only tables and blocks, so the browser's Print → Save as PDF matches the server PDF.
- **No network:** fonts (Inter for documents, JetBrains Mono for the app) are self-hosted in `static/fonts/`, and the renderer refuses any URL outside `/static/`, so a PDF never waits on the internet.
- **System libraries:** WeasyPrint needs Pango. The Docker images install it; for the local `.venv`, install `libpango-1.0-0 libpangoft2-1.0-0` with apt.

## Tests

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest                       # rules only
TEST_DATABASE_URL=postgresql://user@localhost/carepoint_test .venv/bin/python -m pytest   # everything
```

Tests never use the database in `.env`. The flow tests drop and recreate every table in `TEST_DATABASE_URL`, whose name must end in `_test`.

## Performance

The database is remote (Neon), so each round trip costs far more than the query itself. The app is built around that:

- Page loads (GET) run in autocommit, which skips the `BEGIN`/`ROLLBACK` round trips. Every change is a POST and keeps a real transaction.
- No connection pre-ping. TCP keepalives keep pooled connections alive instead.
- Dashboard figures are batched into one query each (`_figures` in `routers/dashboard.py`).
- Static files are linked through `asset()` with a content hash, cached for a year and gzipped. Icons are a 20 KB self-hosted sprite (`static/icons.svg`). After using a new Lucide icon name, rebuild it with `python -m scripts.build_icons icon-nodes.json` (see the script for where to get the file).

## Layout

```
app/
  main.py           app, middleware, error pages
  models.py         schema (24 tables) + enums
  permissions.py    role → capability matrix
  security.py       passwords, sessions, CSRF, require()
  templating.py     Jinja setup, filters, sidebar nav
  services/         billing (invoice_for/charge), audit, documents (A4 preview / PDF),
                    safety + drug_rules, early_warning, lab_flags, alerts, medication
  routers/          auth, dashboard, patients, appointments, visits, alerts, medication, wards, pharmacy, lab, billing, admin
  templates/        one folder per module; _macros.html holds shared components, print/ the A4 documents
  static/           app.css (design tokens + components), print.css (A4 documents), app.js, icons.svg (sprite), fonts/
alembic/            migrations — `alembic revision --autogenerate -m "…"` after model changes
scripts/            seed.py, dev.sh, build_icons.py
tests/              rules (no database) and end-to-end flows
```
