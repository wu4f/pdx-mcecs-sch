#!/usr/bin/env python3
"""Check the ingestion pipeline against the hand-built pivots in a workbook.

Sheet3 pivots SCH by raw subject and academic year; Sheet4 does the same by
department. Both were maintained by hand, so they are the ground truth this
pipeline has to reproduce before anyone trusts a chart drawn from the database.

By default this ingests the workbook into a throwaway database and checks
that, rather than checking sch.db. That keeps it a regression test of the
pipeline: it stays meaningful after someone uploads a newer or wider export,
which legitimately no longer matches this workbook's pivots.

    python3 verify.py                          # pipeline vs the pinned workbook
    python3 verify.py other-export.xlsx        # ... using a different workbook
    python3 verify.py --db sch.db              # check the live database instead
"""

import argparse
import os
import shutil
import sqlite3
import tempfile

import openpyxl

import load

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_XLSX = os.path.join(HERE, "Course History - S0041.xlsx")
DEFAULT_DB = os.path.join(HERE, "sch.db")


def read_pivot(sheet, first_col=0):
    """Read one 'Row Labels / years / Grand Total' pivot block into a dict."""
    rows = list(sheet.iter_rows(values_only=True))
    head = next(
        i for i, r in enumerate(rows)
        if r[first_col] and str(r[first_col]).strip() == "Row Labels"
    )
    years = {}
    for col in range(first_col + 1, len(rows[head])):
        label = rows[head][col]
        if label and str(label).strip().isdigit():
            years[col] = int(label)

    out = {}
    for row in rows[head + 1:]:
        name = str(row[first_col]).strip() if row[first_col] else ""
        # 'Grand Total' closes the block. Stopping here matters: Sheet4 stacks
        # a second table in the same columns just below this one.
        if name == "Grand Total":
            break
        if not name or name == "(blank)":
            continue
        for col, year in years.items():
            out[(name, year)] = int(row[col] or 0)
    return out


def db_pivot(conn, sql):
    return {(k, int(y)): int(v or 0) for k, y, v in conn.execute(sql)}


def compare(name, expected, actual):
    keys = set(expected) | set(actual)
    bad = [k for k in keys if expected.get(k, 0) != actual.get(k, 0)]
    total_e = sum(expected.values())
    total_a = sum(actual.values())
    if bad:
        print(f"FAIL  {name}: {len(bad)} cell(s) differ")
        for key in sorted(bad)[:20]:
            print(
                f"        {key}: spreadsheet={expected.get(key, 0)} "
                f"db={actual.get(key, 0)}"
            )
        return False
    print(f"ok    {name}: {len(keys)} cells match, total {total_a:,}")
    assert total_e == total_a
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("xlsx", nargs="?", default=DEFAULT_XLSX)
    parser.add_argument(
        "--db", nargs="?", const=DEFAULT_DB, default=None,
        help="check an existing database instead of a freshly ingested one",
    )
    args = parser.parse_args()

    book = openpyxl.load_workbook(args.xlsx, read_only=True, data_only=True)

    tmp_dir = None
    if args.db:
        print(f"Checking existing database {os.path.relpath(args.db, HERE)} "
              f"against {os.path.basename(args.xlsx)}.")
        conn = sqlite3.connect(args.db)
    else:
        # Ingest into a throwaway database so the result reflects the current
        # pipeline and this workbook alone, whatever sch.db happens to hold.
        tmp_dir = tempfile.mkdtemp(prefix="sch-verify-")
        conn = load.open_db(os.path.join(tmp_dir, "verify.db"))
        load.ingest(conn, [args.xlsx], reset=True)
        print(f"Ingested {os.path.basename(args.xlsx)} into a temporary "
              f"database and checking that.")

    ok = True

    # Sheet3: SCH by raw subject. The spreadsheet's pivot omits SYSE, which is
    # excluded by the mapping here too, so restrict to mapped subjects.
    ok &= compare(
        "Sheet3  subject x AY",
        read_pivot(book["Sheet3"]),
        db_pivot(
            conn,
            "SELECT subject, ay, SUM(sch) FROM v_section "
            "WHERE dept_code IS NOT NULL GROUP BY subject, ay",
        ),
    )

    # Sheet4 holds the same department pivot twice, side by side.
    for label, col in (("Sheet4  dept x AY", 0), ("Sheet4  dept x AY (copy)", 11)):
        ok &= compare(
            label,
            read_pivot(book["Sheet4"], first_col=col),
            db_pivot(
                conn,
                "SELECT dept_code, ay, sch FROM v_sch_by_dept_ay",
            ),
        )

    # The percentage block at the bottom right of Sheet4.
    rows = list(book["Sheet4"].iter_rows(values_only=True))
    # The share block reuses the same columns as the pivot above it, but has
    # no 'Row Labels' cell -- that gap is what distinguishes the two headers.
    head = next(
        i for i, r in enumerate(rows)
        if r[12] and str(r[12]).strip() == "2021" and not r[11]
    )
    years = {
        c: int(rows[head][c])
        for c in range(12, len(rows[head]))
        if rows[head][c] and str(rows[head][c]).strip().isdigit()
    }
    shares = {
        (str(r[11]).strip(), y): float(r[c])
        for r in rows[head + 1:]
        if r[11]
        for c, y in years.items()
        if r[c] is not None
    }
    db_shares = {
        (d, int(y)): float(p)
        for d, y, p in conn.execute(
            "SELECT dept_code, ay, pct_of_college FROM v_dept_share_ay"
        )
    }
    bad = [
        k for k in shares
        if abs(shares[k] - db_shares.get(k, -1)) > 0.001
    ]
    if bad:
        ok = False
        print(f"FAIL  Sheet4  dept share: {len(bad)} cell(s) differ")
        for key in sorted(bad)[:10]:
            print(f"        {key}: {shares[key]:.4f} vs {db_shares.get(key)}")
    else:
        print(f"ok    Sheet4  dept share: {len(shares)} cells match")

    # Enrollment is not pivoted in the spreadsheet, so recompute it straight
    # from the source rows and compare -- this is what would catch a column
    # that silently shifted during loading.
    sheet = book["Course History - S0041"]
    rows = list(sheet.iter_rows(values_only=True))
    idx = {str(h).strip(): i for i, h in enumerate(rows[0])}
    mapping = dict(
        conn.execute("SELECT subject, dept_code FROM subject_department")
    )
    expected = {}
    for row in rows[1:]:
        subject = row[idx["Subject"]]
        if subject not in mapping or row[idx["Status"]] != "Active":
            continue
        term = str(row[idx["Term"]])
        year = int(term[:4]) if term[4:] == "04" else int(term[:4]) - 1
        key = (mapping[subject], year)
        expected[key] = expected.get(key, 0) + (row[idx["Actual_Enrl"]] or 0)
    actual = db_pivot(
        conn,
        "SELECT dept_code, ay, SUM(actual_enrl) FROM v_section "
        "WHERE status = 'Active' AND dept_code IS NOT NULL GROUP BY dept_code, ay",
    )
    ok &= compare("enrollment dept x AY", expected, actual)

    # Splitting variable-topic courses out by title must not create or lose
    # credit hours -- the pilots have to reconcile to the same total.
    pooled, split = conn.execute(
        "SELECT (SELECT SUM(sch) FROM v_section "
        "        WHERE is_topics = 1 AND dept_code IS NOT NULL), "
        "       (SELECT SUM(sch) FROM v_topic_offering)"
    ).fetchone()
    if pooled == split:
        n = conn.execute("SELECT COUNT(*) FROM v_topic_offering").fetchone()[0]
        print(f"ok    topic split: {n} offerings reconcile to {split:,} SCH")
    else:
        ok = False
        print(f"FAIL  topic split: pooled {pooled} vs split {split}")

    # Row-level fidelity: every source row should be in the database.
    sheet = book["Course History - S0041"]
    src_rows = sum(
        1 for r in sheet.iter_rows(min_row=2, values_only=True)
        if r and r[2] is not None
    )
    db_rows = conn.execute("SELECT COUNT(*) FROM section").fetchone()[0]
    if src_rows == db_rows:
        print(f"ok    row count: {db_rows:,} sections loaded")
    else:
        ok = False
        print(f"FAIL  row count: spreadsheet {src_rows:,} vs db {db_rows:,}")

    conn.close()
    if tmp_dir:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    print("\nPASS" if ok else "\nFAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
