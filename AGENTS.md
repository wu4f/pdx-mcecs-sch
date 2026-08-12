# AGENTS.md

Guidance for coding agents working in this repository. `README.md` explains
the project to a *user*; this file explains it to someone *changing the code*.

## What this is

A reporting pipeline for student credit hours (SCH) in PSU's Maseeh College of
Engineering & Computer Science. It replaces a hand-maintained Excel workbook
(`Course History - S0041.xlsx`) whose sub-sheets assigned course subjects to
departments and pivoted SCH by year.

About 2,000 lines total. No framework beyond Flask, no build step, no package
manager, no tests directory — correctness is enforced by `verify.py`.

## Commands

```bash
python3 app.py                                          # 0.0.0.0:8002
python3 app.py --host 127.0.0.1 --port 5000             # local only
python3 load.py --reset <export.xlsx>                   # rebuild sch.db
python3 verify.py <export.xlsx>                         # MUST print PASS
```

**The S0041 export is not in this repository.** It is institutional data and
the repo is public, so `Course History - S0041.xlsx` is gitignored. A clone
therefore has no data and no way to run `verify.py` until someone supplies an
export. Do not assume the file is present; do not commit one if you obtain it.

`app.py` is built to start without it: `ensure_db()` creates an empty database
with the schema, views and department mapping, and the dashboard renders an
upload prompt (`#emptyState`) instead of blank charts. Preserve that — the
cold-start-then-upload path is how the site is expected to be bootstrapped.

Dependencies are `openpyxl` and `flask`, both already importable on this
machine (Python 3.10, no virtualenv, no install step). Plotly is vendored at
`static/plotly.min.js`; do not swap it for a CDN link, the dashboard is
expected to work offline.

Restarting the server: Python changes need a restart, template changes do not
(`TEMPLATES_AUTO_RELOAD` is on).

```bash
fuser -k 8002/tcp                                        # stop the listener
setsid nohup python3 app.py > /tmp/sch-app.log 2>&1 &    # start detached
```

Three ways to get this wrong on this machine, all of which have bitten:

- **`pkill -f app.py` kills the invoking shell.** The pattern matches the
  shell's own command line, since that line contains the pattern. Same for
  `pgrep -f <anything you just typed>`. Avoid `-f` matching entirely.
- **`lsof -ti :8002` returns an unrelated process.** A separate app of the
  user's, from `~/git/pdx-cs-course-history`, holds a connection whose
  *remote* port is 8002; `lsof` matches local and remote ports alike, so
  killing everything it lists takes that app down too. `fuser 8002/tcp`
  matches only the listener.
- **`ss` is aliased to a screenshot tool** in this user's zsh config. Use
  `command ss` or `/bin/ss` if you need it.

## The one rule

**`python3 verify.py` must print `PASS` after any change to ingestion,
schema, or the aggregation views.**

It reconciles the database against the original workbook across 180 aggregate
cells — 150 read straight out of the hand-built pivots (subject×year,
department×year twice, and the share percentages) plus 30 enrollment cells
recomputed from the source rows — and also checks the topic split reconciles
and the row count matches. Those pivots were maintained by hand and
are the ground truth this pipeline exists to reproduce. If you change a number
and `verify.py` still passes, the change was safe. If it fails, you have
either found a real bug or changed a definition — decide which, deliberately.

It ingests the workbook into a **throwaway database** rather than reading
`sch.db`, so it tests the pipeline and stays valid no matter what has been
uploaded. `python3 verify.py <export.xlsx> --db` checks the live database
instead, which is useful for confirming what is being served — but expect it
to differ whenever the loaded export is newer or wider than the workbook you
compare against.

Because the export is not committed, this check cannot run in a bare clone.
If you are changing ingestion and have no spreadsheet, say so rather than
claiming the change is verified.

## Architecture

```
Course History - S0041.xlsx          Banner S0041 export, one row per section
            |
            v
        load.py            ingest(): parse, derive, upsert  <-- single entry
        departments.csv    subject -> department mapping        point, shared
            |                                                   by CLI and web
            v
         sch.db            SQLite: section, term, department,
        schema.sql         subject_department, section_meeting
            |                     + v_* reporting views
            v
         app.py            Flask: JSON API over the views
            |
            v
   templates/index.html    Plotly dashboard, vanilla JS, no build step
```

The CLI and the web uploader **must** share `load.ingest()`. That was the
point of the refactor that introduced it; do not add a second ingestion path.

### Files

| File | Role |
| --- | --- |
| `load.py` | Parsing, derivation, upsert. `ingest()` / `open_db()` / `summarize()` are the reusable API. |
| `schema.sql` | Tables + all reporting views. Re-run on every `open_db()`, so views are always current; **tables are `IF NOT EXISTS`** and are not. |
| `departments.csv` | Subject → department mapping, source of truth, human-edited. |
| `app.py` | JSON API, CSV export, upload endpoint. |
| `templates/index.html` | Entire frontend: markup, CSS, JS in one file. |
| `verify.py` | Reconciliation against the spreadsheet. |
| `sch.db` | Build artifact. Safe to delete; rebuild with `load.py --reset`. |
| `backups/` | Auto-snapshots before each upload, last 10. |

## Domain rules

These are not arbitrary; they came from reverse-engineering the workbook.

**Term codes** are Banner `YYYYSS`: `01`=Winter, `02`=Spring, `03`=Summer,
`04`=Fall.

**Academic year** is named for its fall term. Fall 2021 (`202104`) plus
Winter/Spring/Summer 2022 (`202201`–`202203`) are all AY `2021-22`. So
`ay = year if season == 04 else year - 1`.

**Subject → department** is many-to-one and lives in `departments.csv`:

```
CE, EAS, ENVE -> CE     CS, AI -> CS      ECE, EE -> ECE
ETM -> ETM              ME, MSE -> MME
```

A subject not listed there is **excluded from every department rollup** and
reported as unmapped. `SYSE` is deliberately excluded (the original
spreadsheet dropped it silently; here the exclusion is visible). Adding a
subject is a one-line CSV edit plus a `load.py` run — never hardcode a mapping
in Python or SQL.

**410/510 are variable-topic "pilot" courses.** One course number carries many
unrelated offerings — CS 410/510 alone spans 111 topics and 17,055 SCH — so
the *title*, not the number, identifies the course. Sections are flagged
`is_topics` with the prefix (`TOP:`/`SPST:`) stripped into `topic`. Anything
that lists or groups courses must split these by title, or it reports a single
implausible mega-course. See `v_topic_offering` and `detail_rows()`.

## Invariants to preserve

- **Grain**: one row per `(term, crn)`. This is the natural key and is unique
  in the source. Ingestion is idempotent because of it.
- **Additivity**: `sch`, `enrollment` and `sections` sum; `avg_section` does
  not. The `stackable` flag in `/api/series` exists for this, and the frontend
  refuses to stack a non-additive metric.
- **Cancelled sections** are loaded but excluded by default. They carry 0 SCH,
  so they only ever affected section counts.
- **Partial academic years** must stay visually distinct. AY 2026-27 currently
  holds one term of four; unlabeled, it reads as an enrollment collapse.
  `v_academic_year.is_complete` drives the hatching and the footnote.
- **Enrollment is not SCH.** Zero-credit sections (`EAS 02`: 9,235 enrollments,
  0 SCH) inflate headcount. Never present enrollment as a proxy for SCH.

## Conventions

**SQL identifiers come from whitelists, values are parameterized.** The API
builds queries from `METRICS`, `DIMENSIONS`, `AXES` dicts; a request value is
matched against those keys before it can reach a query. Filter values always
go through `?` placeholders (see `build_filters()`). Keep it that way — do not
interpolate a request value into SQL, even a "safe-looking" integer.

**Comments explain why, not what.** Existing comments document non-obvious
decisions and the traps below. Match that density; do not narrate mechanics.

**Errors that users see should say what to do.** `IngestError` messages name
the actual problem ("term code 'FALL21' is not in Banner's YYYYSS form"), not
a stack trace. Never raise `SystemExit` in code reachable from a request
handler — that is exactly why `IngestError` exists.

## Traps

Real bugs hit while building this. Do not reintroduce them.

1. **`jsonify` sorts keys alphabetically.** Any `<select>` populated from a
   JSON object gets alphabetical order, not meaningful order. Set defaults
   explicitly (`$('metric').value = 'sch'`), never rely on insertion order.
2. **Plotly `marker.pattern.fillmode` defaults to `'replace'`**, which paints
   the whole bar in `fgcolor`. The partial-year hatch needs `'overlay'` or the
   bar renders invisible.
3. **`boot()` re-runs after an upload.** Every control must be rebuilt from
   scratch, not appended to, or the year list doubles each time. Filter
   listeners are bound *once* by `wire()` via delegation on `<aside>`, because
   the widgets inside it are replaced on each boot.
4. **`MIN(title)` picks alphabetically**, which labeled CS 302 as "LAB FOR CS
   302". Label a course with the title carrying the most SCH.
5. **`SELECT DISTINCT x ... ORDER BY MIN(y)`** is a SQLite "misuse of
   aggregate" error. Use `GROUP BY x ORDER BY MIN(y)`.
6. **`CREATE TABLE IF NOT EXISTS` does not migrate.** New columns on `section`
   need an entry in `load.migrate()`, which `ALTER`s them in. Views are
   dropped and recreated every run, so they need nothing.
7. **Uploads must never touch the live database until validation succeeds.**
   The flow stages into a separate DB, then backs up, then `os.replace()`s
   (atomic, same filesystem). Preserve that ordering — the regression test is
   uploading a corrupt file and confirming the live data is unchanged.

## Testing UI changes

There is no test runner for the frontend, but Chrome is installed and can be
driven over the DevTools Protocol with `websocket-client` (both available).
This catches things a screenshot cannot — duplicated options, stacked event
listeners, upload flows.

```python
chrome = subprocess.Popen(["google-chrome", "--headless", "--disable-gpu",
    "--no-sandbox", "--remote-debugging-port=9401",
    "--remote-allow-origins=*",          # required, else the WS handshake 403s
    "--user-data-dir=/tmp/prof-9401", "about:blank"])
# then: Page.enable -> Page.navigate -> poll until `META` is set -> Runtime.evaluate
```

Navigate explicitly and wait for readiness; the `/json` tab listing reports
the target URL before the renderer has committed it, so evaluating too early
runs against `about:blank`. `DOM.setFileInputFiles` drives a real upload, and
overriding `window.confirm = () => true` gets past the replace confirmation.
Screenshots via `--screenshot` are still the fastest check for layout.

## Security posture

Deliberate, and worth preserving as-is unless asked:

- Binds `0.0.0.0:8002` at the user's explicit request. **Reads are entirely
  unauthenticated.**
- Uploads require a token, default `cspdx`, overridable via
  `SCH_UPLOAD_TOKEN`. Because the default is committed here it stops accidental
  and drive-by overwrites but is not a real secret. Do not present it as one.
- Every upload backs up the previous database first.

Do not add further destructive endpoints (a restore-from-backup route was
considered and rejected for this reason). Rollback is a documented `cp`.

## Deliberately not done

- No ORM, no migrations framework, no test runner — the scale does not justify
  them, and `verify.py` covers what matters.
- No `requirements.txt` / virtualenv; dependencies are system-wide here.
- No pandas, despite it being installed. `openpyxl` + `sqlite3` is sufficient.
- Upload ingestion is synchronous. ~18s for a 41k-row, 17-year workbook. If
  exports get much larger, that is the thing to revisit — a background job with
  progress polling — not the ingestion logic.
