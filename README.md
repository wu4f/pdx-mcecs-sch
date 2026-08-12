# MCECS Student Credit Hours

Turns the Banner **S0041 Course History** export into a queryable SQLite
database and an interactive dashboard, replacing the hand-maintained
sub-sheets and pivot tables in `Course History - S0041.xlsx`.

## Quick start

The Banner export is **not committed** — it is institutional data and this
repository is public. So a fresh clone starts empty:

```bash
python3 app.py          # creates an empty database, serves on 0.0.0.0:8002
```

Then open the dashboard and use **Upload a spreadsheet…** to load an S0041
export (the upload token is `cspdx`). The charts appear as soon as it
finishes. Equivalently, if you have the file on the server:

```bash
python3 load.py "Course History - S0041.xlsx"   # build sch.db directly
python3 verify.py                               # check against that workbook
```

`app.py` never refuses to start: if there is no database it creates an empty
one with the schema, views and department mapping in place, and the dashboard
shows an upload prompt instead of blank charts.

## What replaced what

| Spreadsheet | Now |
| --- | --- |
| `Derived from S0041` (subject → department, academic year) | Derived at load time from `departments.csv` and the term code |
| `Sheet3` (SCH by subject × year) | `v_sch_by_subject_ay` |
| `Sheet4` (SCH by department × year, % share) | `v_sch_by_dept_ay`, `v_dept_share_ay` |
| Manual re-pivoting on each new export | `python3 load.py <new export>` |

## The two rules the spreadsheet encoded by hand

**Subject → department.** A department offers courses under several subject
codes. The mapping lives in `departments.csv`, one row per code:

```
CE, EAS, ENVE  → CE    Civil & Environmental Engineering
CS, AI         → CS    Computer Science
ECE, EE        → ECE   Electrical & Computer Engineering
ETM            → ETM   Engineering & Technology Management
ME, MSE        → MME   Mechanical & Materials Engineering
```

Add a code by adding a line and re-running `load.py` — no need to touch the
spreadsheet or the data. Any subject **not** listed is excluded from every
department rollup and reported on each run, so exclusions are visible rather
than silent. `SYSE` (135 sections, 322 SCH) is excluded by design; the
original spreadsheet dropped it without saying so.

**Academic year.** Banner term codes are `YYYYSS`, with `01`=Winter,
`02`=Spring, `03`=Summer, `04`=Fall. An academic year is named for its fall
term, so Fall 2021 + Winter/Spring/Summer 2022 are all AY `2021-22`.

## Things the charts have to be honest about

- **Partial academic years.** AY 2026-27 currently holds only Fall 2026. It is
  hatched in the charts and flagged by `v_academic_year.is_complete`;
  otherwise an in-progress year reads as an enrollment collapse.
- **410/510 pilot courses.** These numbers are containers: CS 410/510 alone
  covers 111 distinct topics and 17,055 SCH. They are flagged `is_topics` and
  split out by title in the course table and in `v_topic_offering`, so a pilot
  is reported as itself rather than pooled into one implausible mega-course.
  Title prefixes `TOP:`/`SPST:` mark topic sections under other numbers too.
- **Enrollment is not SCH.** Zero-credit sections (labs, `EAS 02` with 9,235
  enrollments and 0 SCH) inflate headcount without contributing credit hours.
  CE's enrollment rises over this period while its SCH falls, entirely because
  of them.
- **Cancelled sections** are loaded but excluded by default. They carry 0 SCH,
  so they only ever affected section counts.

## Layout

```
load.py            ETL: xlsx -> sqlite. Idempotent, keyed on (term, crn).
schema.sql         Tables and reporting views.
departments.csv    Subject -> department mapping (source of truth).
verify.py          Reconciles the database against the spreadsheet pivots.
app.py             Flask JSON API + dashboard + upload endpoint.
templates/         Dashboard page.
static/            Plotly, vendored so the dashboard works offline.
sch.db             Build artifact -- safe to delete and rebuild.
backups/           Automatic snapshots taken before each upload (last 10).
```

## Loading new exports

Sections are keyed on `(term, crn)`, so re-loading a file or loading an
overlapping export updates rows in place instead of duplicating them.

**From the dashboard.** *Upload new spreadsheet…* in the sidebar (or visit
`/#upload`) takes an `.xlsx` and offers two modes:

- **Replace** — discard all current sections and load only this file.
- **Merge** — keep what is there and add or update sections from this file.

The upload runs through the same `load.ingest()` used by the command line, so
it cannot drift onto a different code path. The sequence is deliberate:

1. the workbook is ingested into a **staging database**, not the live one;
2. if anything fails — not an `.xlsx`, missing S0041 columns, an unparseable
   term code, zero usable rows — the upload is rejected and **the live data is
   left exactly as it was**;
3. only on success is the current database copied to `backups/` and the
   staging file swapped in, via an atomic same-filesystem rename.

The result panel reports before → after for sections, SCH and year range,
plus any incomplete years and excluded subjects, so a bad import is visible
immediately rather than silently reshaping the charts.

Uploads tolerate a renamed data sheet: any sheet carrying the S0041 columns is
found, and pivot/scratch sheets are skipped. A wider range of years needs no
configuration — a 41,000-row, 17-year workbook loads in about 18 seconds.

**From the command line.**

```bash
python3 load.py "Course History - S0041 (fall 2027).xlsx"
python3 load.py --reset *.xlsx     # rebuild from scratch
python3 load.py                    # re-sync departments.csv only
```

### Backups and rollback

Every upload writes a timestamped snapshot to `backups/`, keeping the most
recent 10. To roll back, stop the server and copy one over the live database:

```bash
cp backups/sch-20260811-155402.db sch.db
```

`verify.py` reconciles the pipeline against a workbook's own pivot tables. It
needs the spreadsheet, which is not in the repo — point it at whichever export
you have:

```bash
python3 verify.py "Course History - S0041.xlsx"
```

Against the original export it passes on all 150 pivot cells, enrollment by
department and year, the topic split, and the 9,543-row count. It ingests the
workbook into a temporary database rather than reading `sch.db`, so it keeps
working after you upload a newer export. To check what is actually being
served instead:

```bash
python3 verify.py --db          # compare the live sch.db to the workbook
```

That will report differences once a wider export has been loaded, since the
pinned workbook only covers AY 2021-22 through 2026-27.

## Notes

- **Uploads require the token `cspdx`.** It is prompted for in the upload
  dialog. Override it with `SCH_UPLOAD_TOKEN=some-secret python3 app.py`, or
  set that variable empty to drop the check.
- `app.py` listens on `0.0.0.0:8002`, so it is reachable from other machines,
  and **reading requires no authentication at all**. Because the default token
  lives in this repository it only stops accidental or drive-by overwrites —
  it is not a real secret. If the data matters, set `SCH_UPLOAD_TOKEN` to
  something uncommitted or run with `--host 127.0.0.1`.
- Python changes need a restart; template edits are picked up automatically.
- `sch.db` is a build artifact — safe to delete and rebuild from the
  spreadsheet at any time.
