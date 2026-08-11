#!/usr/bin/env python3
"""Load Banner S0041 "Course History" exports into the SCH database.

    python3 load.py                         # sync mapping only
    python3 load.py "Course History - S0041.xlsx"
    python3 load.py --reset *.xlsx          # rebuild from scratch

Loading is idempotent: sections are keyed on (term, crn), so re-running a file
or loading an overlapping export updates rows in place rather than duplicating
them. The subject -> department mapping is re-synced from departments.csv on
every run, so remapping a subject never requires touching the spreadsheet.
"""

import argparse
import csv
import datetime as dt
import os
import re
import sqlite3
import sys

import openpyxl

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.join(HERE, "sch.db")
SCHEMA = os.path.join(HERE, "schema.sql")
MAPPING = os.path.join(HERE, "departments.csv")

SHEET = "Course History - S0041"


class IngestError(Exception):
    """A spreadsheet could not be ingested. Carries a user-facing message.

    Deliberately not SystemExit: the web uploader calls this module inside a
    request handler, where exiting the process is not an acceptable way to
    report a bad file.
    """

SEASONS = {1: "Winter", 2: "Spring", 3: "Summer", 4: "Fall"}
# Ordering of terms within an academic year, which starts in fall.
AY_POSITION = {4: 1, 1: 2, 2: 3, 3: 4}

# Column header in the spreadsheet -> column name in `section`.
COLUMNS = {
    "Subject": "subject",
    "Course": "course",
    "Term": "term",
    "Sec": "sec",
    "CRN": "crn",
    "Status": "status",
    "Title": "title",
    "Instructor_Last_Name": "instructor_last",
    "Instructor_First_Name": "instructor_first",
    "Crosslist_ID": "crosslist_id",
    "Approv": "approv",
    "Instruct_Method": "instruct_method",
    "Instruct_Method_Desc": "instruct_method_desc",
    "Schedule_Type": "schedule_type",
    "Sched_Type_Desc": "sched_type_desc",
    "Grade_Mode": "grade_mode",
    "Grade_Mode_Desc": "grade_mode_desc",
    "Min_Credits": "min_credits",
    "Max_Credits": "max_credits",
    "Total_Credits_SCH": "sch",
    "Actual_Enrl": "actual_enrl",
    "Auth_Size": "auth_size",
    "Seats_Avail": "seats_avail",
    "%_Capacity": "pct_capacity",
    "Waitlist_Actual": "waitlist_actual",
    "Waitlist_Max": "waitlist_max",
    "Waitlist_Avail": "waitlist_avail",
    "Cross List Enrl": "xl_enrl",
    "Cross List Auth Size": "xl_auth_size",
    "Cross List Seats Avail": "xl_seats_avail",
    "Cross List % Capacity": "xl_pct_capacity",
}

TEXT_COLS = {
    "subject", "course", "term", "sec", "crn", "status", "title",
    "instructor_last", "instructor_first", "crosslist_id", "approv",
    "instruct_method", "instruct_method_desc", "schedule_type",
    "sched_type_desc", "grade_mode", "grade_mode_desc",
}
REAL_COLS = {"min_credits", "max_credits", "pct_capacity", "xl_pct_capacity"}


# Course numbers reserved for variable-topic offerings, and the title prefixes
# the registrar uses for them.
TOPIC_NUMBERS = {410, 510}
TOPIC_PREFIXES = ("TOP:", "SPST:")


def topic_of(course_number, title):
    """Classify a section as variable-topic and pull out its offering name.

    410/510 are the college's pilot-course numbers: dozens of unrelated
    offerings share the number, so the title is the real course identity.
    Other numbers (x99, 610, ...) carry topics too, flagged by title prefix.
    """
    title = (title or "").strip()
    prefix = next((p for p in TOPIC_PREFIXES if title.upper().startswith(p)), None)
    is_topics = course_number in TOPIC_NUMBERS or prefix is not None
    if not is_topics:
        return 0, None
    return 1, (title[len(prefix):].strip() if prefix else title) or None


def course_level(number):
    """PSU course level bucket, or None for a course with no numeric part."""
    if number is None:
        return None
    if number < 100:
        return "Non-Credit / Prep"
    if number < 300:
        return "Lower Division"
    if number < 500:
        return "Upper Division"
    return "Graduate"


def term_facts(term):
    """Derive calendar/academic-year attributes from a Banner term code."""
    if not re.fullmatch(r"\d{6}", term or ""):
        raise IngestError(
            f"term code {term!r} is not in Banner's YYYYSS form"
        )
    year, season_num = int(term[:4]), int(term[4:])
    season = SEASONS.get(season_num)
    if season is None:
        raise IngestError(
            f"term code {term!r} has an unrecognized season '{term[4:]}' "
            f"(expected 01 Winter, 02 Spring, 03 Summer, or 04 Fall)"
        )
    # Fall opens the academic year; the other three terms close out the
    # academic year that began the previous fall.
    ay = year if season_num == 4 else year - 1
    return {
        "term": term,
        "calendar_year": year,
        "season_num": season_num,
        "season": season,
        "term_label": f"{season} {year}",
        "ay": ay,
        "ay_label": f"{ay}-{str(ay + 1)[2:]}",
        "ay_position": AY_POSITION[season_num],
    }


def clean(value, column):
    """Normalize one spreadsheet cell for its destination column."""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    if column in TEXT_COLS:
        # Course/term/CRN arrive as ints; keep them text so leading zeros in
        # course numbers like '046' survive a round trip.
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return str(value)
    if column in REAL_COLS:
        return float(value)
    return int(value)


def as_date(value):
    if value is None:
        return None
    if isinstance(value, (dt.datetime, dt.date)):
        return value.strftime("%Y-%m-%d")
    return str(value).strip() or None


def migrate(conn):
    """Add columns introduced after a database was first created.

    CREATE TABLE IF NOT EXISTS silently leaves an existing table alone, so a
    schema change would otherwise fail at insert time on an older sch.db.
    """
    existing = {r[1] for r in conn.execute("PRAGMA table_info(section)")}
    added = []
    for column, ddl in (
        ("is_topics", "INTEGER NOT NULL DEFAULT 0"),
        ("topic", "TEXT"),
    ):
        if column not in existing:
            conn.execute(f"ALTER TABLE section ADD COLUMN {column} {ddl}")
            added.append(column)
    return added


def open_db(path):
    """Connect to a database, creating/upgrading its schema as needed."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    with open(SCHEMA, encoding="utf-8") as fh:
        conn.executescript(fh.read())
    return conn


def clear_data(conn):
    conn.execute("DELETE FROM section_meeting")
    conn.execute("DELETE FROM section")
    conn.execute("DELETE FROM term")


def ingest(conn, paths, reset=False):
    """Run the full ingestion for one or more exports.

    The single entry point shared by the CLI and the web uploader, so an
    uploaded file cannot drift onto a different code path than `load.py`.
    """
    result = {"migrated": [], "files": []}
    with conn:
        result["migrated"] = migrate(conn)
        if reset:
            clear_data(conn)
        ndept, nsubj = sync_mapping(conn)
        result["departments"] = ndept
        result["subjects"] = nsubj
        for path in paths:
            sections, meetings, terms = load_workbook(conn, path)
            result["files"].append({
                "name": os.path.basename(path),
                "sections": sections,
                "meetings": meetings,
                "terms": terms,
            })
    return result


def summarize(conn):
    """Headline facts about a database, for the CLI report and the uploader."""
    years = [
        {"ay": ay, "label": label, "terms": n, "complete": bool(ok)}
        for ay, label, n, ok in conn.execute(
            "SELECT ay, ay_label, terms_present, is_complete "
            "FROM v_academic_year ORDER BY ay"
        )
    ]
    return {
        "sections": conn.execute("SELECT COUNT(*) FROM section").fetchone()[0],
        "sch": conn.execute("SELECT COALESCE(SUM(sch),0) FROM v_section "
                            "WHERE dept_code IS NOT NULL").fetchone()[0],
        "terms": conn.execute("SELECT COUNT(*) FROM term").fetchone()[0],
        "years": years,
        "unmapped": [
            {"subject": s, "sections": n, "sch": sch}
            for s, n, sch, _, _ in conn.execute(
                "SELECT subject, sections, sch, first_term, last_term "
                "FROM v_unmapped_subject ORDER BY sch DESC"
            )
        ],
        "departments": [
            {"dept": d, "ay": ay, "sch": sch}
            for d, ay, sch in conn.execute(
                "SELECT dept_code, ay_label, sch FROM v_sch_by_dept_ay "
                "ORDER BY dept_sort, ay"
            )
        ],
    }


def sync_mapping(conn):
    """Rewrite department/subject_department from departments.csv."""
    with open(MAPPING, newline="", encoding="utf-8") as fh:
        lines = [ln for ln in fh if not ln.lstrip().startswith("#")]
    rows = list(csv.DictReader(lines))
    if not rows:
        raise IngestError(f"{MAPPING} contains no mapping rows")

    depts, subjects = {}, []
    for row in rows:
        code = row["dept_code"].strip()
        depts[code] = (code, row["dept_name"].strip(), int(row["sort_order"]))
        subjects.append((row["subject"].strip().upper(), code))

    # Replace wholesale so deletions in the CSV actually take effect.
    conn.execute("DELETE FROM subject_department")
    conn.execute("DELETE FROM department")
    conn.executemany("INSERT INTO department VALUES (?,?,?)", depts.values())
    conn.executemany("INSERT INTO subject_department VALUES (?,?)", subjects)
    return len(depts), len(subjects)


def header_of(sheet):
    """First row of a sheet as trimmed strings, or None if it is empty."""
    for row in sheet.iter_rows(min_row=1, max_row=1, values_only=True):
        return [str(c).strip() if c is not None else "" for c in row]
    return None


def find_sheet(book):
    """Locate the data sheet in an export.

    Prefers the familiar name, but an export saved under a different name
    still works as long as one sheet carries the S0041 columns -- otherwise
    an upload would fail on a cosmetic difference. Pivot and scratch sheets
    are skipped because they lack the required headers.
    """
    names = [SHEET] if SHEET in book.sheetnames else []
    names += [n for n in book.sheetnames if n != SHEET]
    for name in names:
        header = header_of(book[name])
        if header and not [h for h in COLUMNS if h not in header]:
            return book[name]
    raise IngestError(
        "no sheet in this workbook has the expected S0041 columns "
        f"(looked at: {', '.join(book.sheetnames)}). Required columns "
        f"include: {', '.join(list(COLUMNS)[:6])}, ..."
    )


def load_workbook(conn, path):
    try:
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except IngestError:
        raise
    except Exception as exc:
        raise IngestError(f"could not read as an .xlsx workbook: {exc}") from exc

    sheet = find_sheet(book)
    rows = sheet.iter_rows(values_only=True)
    header = [str(c).strip() if c is not None else "" for c in next(rows)]
    index = {name: i for i, name in enumerate(header)}

    # Meeting slots are numbered START_DATE1..N; take however many exist.
    slots = sorted(
        int(m.group(1))
        for h in header
        if (m := re.fullmatch(r"START_DATE(\d+)", h))
    )

    fields = list(COLUMNS.values()) + [
        "course_number", "level", "is_topics", "topic",
        "source_file", "loaded_at",
    ]
    insert = (
        f"INSERT OR REPLACE INTO section ({','.join(fields)}) "
        f"VALUES ({','.join('?' * len(fields))})"
    )
    stamp = dt.datetime.now().isoformat(timespec="seconds")
    basename = os.path.basename(path)

    sections, meetings, terms = [], [], {}
    for raw in rows:
        if raw is None or raw[index["Term"]] is None:
            continue
        record = {
            col: clean(raw[index[head]], col) for head, col in COLUMNS.items()
        }
        if not record["term"] or not record["crn"]:
            continue

        terms.setdefault(record["term"], term_facts(record["term"]))

        digits = re.match(r"\d+", record["course"] or "")
        record["course_number"] = int(digits.group()) if digits else None
        record["level"] = course_level(record["course_number"])
        record["is_topics"], record["topic"] = topic_of(
            record["course_number"], record["title"]
        )
        record["source_file"] = basename
        record["loaded_at"] = stamp
        record["sch"] = record["sch"] or 0
        sections.append([record[f] for f in fields])

        for slot in slots:
            start = as_date(raw[index[f"START_DATE{slot}"]])
            end = as_date(raw[index[f"END_DATE{slot}"]])
            time = clean(raw[index[f"MEETING_TIME{slot}_PSU"]], "title")
            loc = clean(raw[index[f"MEETING_LOCATION{slot}_PSU"]], "title")
            if any((start, end, time, loc)):
                meetings.append(
                    (record["term"], record["crn"], slot, start, end, time, loc)
                )

    conn.executemany(
        "INSERT OR REPLACE INTO term VALUES "
        "(:term,:calendar_year,:season_num,:season,:term_label,:ay,:ay_label,"
        ":ay_position)",
        terms.values(),
    )
    conn.executemany(insert, sections)
    # Meeting rows have no stable identity of their own, so clear this
    # section's slots before reinserting to avoid orphaned stale rows.
    conn.executemany(
        "DELETE FROM section_meeting WHERE term=? AND crn=?",
        {(s[0], s[1]) for s in meetings},
    )
    conn.executemany(
        "INSERT OR REPLACE INTO section_meeting VALUES (?,?,?,?,?,?,?)", meetings
    )
    return len(sections), len(meetings), len(terms)


def report(conn):
    unmapped = conn.execute(
        "SELECT subject, sections, sch, first_term, last_term "
        "FROM v_unmapped_subject ORDER BY sch DESC"
    ).fetchall()
    if unmapped:
        print("\nUnmapped subjects (EXCLUDED from all department rollups):")
        for subject, n, sch, first, last in unmapped:
            print(
                f"  {subject:<6} {n:>5} sections  {sch:>7} SCH  "
                f"{first}-{last}"
            )
        print("  Add a row to departments.csv to include one of these.")

    years = conn.execute(
        "SELECT ay_label, terms_present, is_complete FROM v_academic_year "
        "ORDER BY ay"
    ).fetchall()
    partial = [f"{y} ({n}/4 terms)" for y, n, ok in years if not ok]
    if partial:
        print("\nPartial academic years: " + ", ".join(partial))

    print("\nSCH by department and academic year:")
    labels = [y for y, _, _ in years]
    print("  " + "dept".ljust(6) + "".join(f"{y:>10}" for y in labels))
    rows = conn.execute(
        "SELECT dept_code, ay_label, sch FROM v_sch_by_dept_ay"
    ).fetchall()
    table = {(d, y): s for d, y, s in rows}
    depts = sorted({d for d, _, _ in rows})
    for dept in depts:
        cells = "".join(f"{table.get((dept, y), 0):>10,}" for y in labels)
        print(f"  {dept:<6}{cells}")
    totals = "".join(
        f"{sum(table.get((d, y), 0) for d in depts):>10,}" for y in labels
    )
    print(f"  {'TOTAL':<6}{totals}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", help="S0041 .xlsx export(s)")
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument(
        "--reset", action="store_true", help="drop existing section data first"
    )
    args = parser.parse_args()

    conn = open_db(args.db)
    try:
        result = ingest(conn, args.files, reset=args.reset)
    except IngestError as exc:
        raise SystemExit(f"error: {exc}")

    if result["migrated"]:
        print(f"Migrated section table: added {', '.join(result['migrated'])}.")
    if args.reset:
        print("Cleared existing section data.")
    print(
        f"Mapping: {result['subjects']} subject codes -> "
        f"{result['departments']} departments."
    )
    for f in result["files"]:
        print(
            f"Loaded {f['name']}: {f['sections']:,} sections, "
            f"{f['meetings']:,} meetings, {f['terms']} terms."
        )

    total = conn.execute("SELECT COUNT(*) FROM section").fetchone()[0]
    if total:
        print(f"\nDatabase now holds {total:,} sections ({args.db}).")
        report(conn)
    conn.close()


if __name__ == "__main__":
    sys.exit(main())
