#!/usr/bin/env python3
"""Interactive SCH dashboard.

    python3 app.py            # listens on 0.0.0.0:8002

Serves JSON aggregates out of sch.db; the browser draws them with a locally
vendored Plotly, so the dashboard works with no network access.
"""

import argparse
import csv
import datetime as dt
import glob
import io
import os
import shutil
import sqlite3
import tempfile
import threading

from flask import Flask, g, jsonify, render_template, request, Response

import load

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("SCH_DB", os.path.join(HERE, "sch.db"))
BACKUP_DIR = os.path.join(HERE, "backups")
KEEP_BACKUPS = 10

# Shared secret required to upload. Override with SCH_UPLOAD_TOKEN; set it to
# an empty string to disable the check entirely. Since the default lives in
# source control it is a speed bump against accidental or drive-by overwrites,
# not a real secret -- set the environment variable if that matters.
UPLOAD_TOKEN = os.environ.get("SCH_UPLOAD_TOKEN", "cspdx")

# Only one upload may rebuild the database at a time.
upload_lock = threading.Lock()

app = Flask(__name__)
# Pick up edits to index.html without needing a server restart.
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024

# Whitelists. Request values are matched against these before ever reaching
# SQL, so no user input is interpolated into a query string.
METRICS = {
    "sch": ("SUM(sch)", "Student Credit Hours"),
    "enrollment": ("SUM(actual_enrl)", "Enrollment"),
    "sections": ("COUNT(*)", "Sections"),
    "avg_section": (
        "ROUND(1.0 * SUM(actual_enrl) / NULLIF(COUNT(*), 0), 1)",
        "Average Section Size",
    ),
}

DIMENSIONS = {
    "dept": ("dept_code", "Department"),
    "subject": ("subject", "Subject Code"),
    "level": ("level", "Course Level"),
    "course": ("subject || ' ' || course", "Course"),
    # Keeps each 410/510 pilot separate instead of pooling them under one
    # course number.
    "course_topic": (
        "subject || ' ' || course "
        "|| CASE WHEN is_topics THEN ': ' || COALESCE(topic, title) ELSE '' END",
        "Course / Topic",
    ),
    "instructor": (
        "TRIM(COALESCE(instructor_last, '') || ', ' "
        "|| COALESCE(instructor_first, ''), ', ')",
        "Instructor",
    ),
    "schedule_type": ("sched_type_desc", "Schedule Type"),
    "method": ("instruct_method_desc", "Instruction Method"),
    "none": ("'College Total'", "College Total"),
}

AXES = {
    "ay": ("ay", "ay_label", "Academic Year"),
    "term": ("term", "term_label", "Term"),
}


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def build_filters():
    """Translate the query string into a SQL WHERE clause plus parameters."""
    where = ["dept_code IS NOT NULL"]  # unmapped subjects never roll up
    params = []

    depts = request.args.getlist("dept")
    if depts:
        where.append(f"dept_code IN ({','.join('?' * len(depts))})")
        params += depts

    levels = request.args.getlist("level")
    if levels:
        where.append(f"level IN ({','.join('?' * len(levels))})")
        params += levels

    ay_from = request.args.get("ay_from", type=int)
    if ay_from is not None:
        where.append("ay >= ?")
        params.append(ay_from)

    ay_to = request.args.get("ay_to", type=int)
    if ay_to is not None:
        where.append("ay <= ?")
        params.append(ay_to)

    # Cancelled sections carry zero SCH but would still inflate section counts.
    if request.args.get("include_cancelled") != "1":
        where.append("status = 'Active'")

    if request.args.get("topics_only") == "1":
        where.append("is_topics = 1")

    if request.args.get("complete_only") == "1":
        where.append(
            "ay IN (SELECT ay FROM v_academic_year WHERE is_complete = 1)"
        )

    search = (request.args.get("q") or "").strip()
    if search:
        where.append(
            "(title LIKE ? OR subject || ' ' || course LIKE ? "
            "OR instructor_last LIKE ?)"
        )
        params += [f"%{search}%"] * 3

    return " AND ".join(where), params


def choice(name, table, default):
    value = request.args.get(name, default)
    return value if value in table else default


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/meta")
def meta():
    conn = db()
    return jsonify(
        departments=[
            dict(r) for r in conn.execute(
                "SELECT code, name FROM department ORDER BY sort_order, code"
            )
        ],
        years=[
            dict(r) for r in conn.execute(
                "SELECT ay, ay_label AS label, terms_present, is_complete "
                "FROM v_academic_year ORDER BY ay"
            )
        ],
        # Ordered by course number so the levels read low-to-high, not
        # alphabetically.
        levels=[
            r[0] for r in conn.execute(
                "SELECT level FROM section WHERE level IS NOT NULL "
                "GROUP BY level ORDER BY MIN(course_number)"
            )
        ],
        unmapped=[dict(r) for r in conn.execute("SELECT * FROM v_unmapped_subject")],
        metrics={k: v[1] for k, v in METRICS.items()},
        dimensions={k: v[1] for k, v in DIMENSIONS.items()},
        subject_map=[
            dict(r) for r in conn.execute(
                "SELECT subject, dept_code FROM subject_department "
                "ORDER BY dept_code, subject"
            )
        ],
        backups=list_backups(),
        upload_protected=bool(UPLOAD_TOKEN),
    )


@app.route("/api/series")
def series():
    """Metric over time, split into one series per value of `dim`."""
    metric = choice("metric", METRICS, "sch")
    dim = choice("dim", DIMENSIONS, "dept")
    axis = choice("axis", AXES, "ay")

    agg, metric_label = METRICS[metric]
    dim_sql, dim_label = DIMENSIONS[dim]
    key_col, label_col, axis_label = AXES[axis]
    where, params = build_filters()

    # dept carries an explicit display order; everything else sorts by size.
    order = "dept_sort" if dim == "dept" else "NULL"

    rows = db().execute(
        f"""
        SELECT {key_col}   AS x_key,
               {label_col} AS x_label,
               {dim_sql}   AS name,
               {agg}       AS value,
               MIN({order}) AS sort_key
        FROM v_section
        WHERE {where}
        GROUP BY x_key, name
        ORDER BY x_key
        """,
        params,
    ).fetchall()

    x_keys, x_labels = [], {}
    for row in rows:
        if row["x_key"] not in x_labels:
            x_keys.append(row["x_key"])
        x_labels[row["x_key"]] = row["x_label"]
    x_keys.sort()

    grouped, sort_keys = {}, {}
    for row in rows:
        name = row["name"] or "(none)"
        grouped.setdefault(name, {})[row["x_key"]] = row["value"] or 0
        if row["sort_key"] is not None:
            sort_keys[name] = row["sort_key"]

    def rank(name):
        if name in sort_keys:
            return (0, sort_keys[name], name)
        return (1, -sum(grouped[name].values()), name)

    names = sorted(grouped, key=rank)
    # A long tail of instructors or courses makes the chart unreadable; keep
    # the biggest and roll the rest into one bucket.
    limit = request.args.get("limit", type=int) or 0
    if limit and len(names) > limit:
        keep, rest = names[:limit], names[limit:]
        merged = {}
        for name in rest:
            for key, value in grouped[name].items():
                merged[key] = merged.get(key, 0) + value
        grouped = {n: grouped[n] for n in keep}
        grouped[f"Other ({len(rest)})"] = merged
        names = keep + [f"Other ({len(rest)})"]

    partial = {
        r["ay"]: not r["is_complete"]
        for r in db().execute("SELECT ay, is_complete FROM v_academic_year")
    }
    if axis == "ay":
        is_partial = [bool(partial.get(k)) for k in x_keys]
    else:
        is_partial = [False] * len(x_keys)

    totals = [sum(g.get(k, 0) or 0 for g in grouped.values()) for k in x_keys]

    return jsonify(
        x=[x_labels[k] for k in x_keys],
        x_keys=x_keys,
        partial=is_partial,
        series=[
            {"name": n, "values": [grouped[n].get(k, 0) or 0 for k in x_keys]}
            for n in names
        ],
        totals=totals,
        # A share chart only reads correctly for additive metrics.
        stackable=metric != "avg_section",
        metric_label=metric_label,
        dim_label=dim_label,
        axis_label=axis_label,
    )


def detail_rows(limit=200):
    metric = choice("metric", METRICS, "sch")
    agg, _ = METRICS[metric]
    where, params = build_filters()
    return db().execute(
        f"""
        WITH f AS (
            SELECT *,
                   -- Split variable-topic courses by title: a 410/510 number
                   -- is a container for unrelated pilots, so pooling them
                   -- would report one 8,000-SCH "course" nobody teaches.
                   -- Ordinary courses collapse to a single NULL-keyed group.
                   CASE WHEN is_topics THEN COALESCE(topic, title) END AS tkey
            FROM v_section
            WHERE {where}
        )
        SELECT dept_code                AS dept,
               subject || ' ' || course AS course,
               COALESCE(
                   tkey,
                   -- An ordinary course number can still carry several titles
                   -- (its lab, a renamed offering). Label it with the title
                   -- that accounts for the most credit, not the alphabetically
                   -- first one -- otherwise CS 302 reads as "LAB FOR CS 302".
                   (SELECT g.title FROM f g
                     WHERE g.subject = f.subject AND g.course = f.course
                       AND g.dept_code IS f.dept_code
                     GROUP BY g.title
                     ORDER BY SUM(g.sch) DESC, COUNT(*) DESC, g.title
                     LIMIT 1)
               )                        AS title,
               COUNT(DISTINCT title)    AS title_count,
               MAX(is_topics)           AS is_topics,
               MIN(level)               AS level,
               COUNT(*)                 AS sections,
               SUM(actual_enrl)         AS enrollment,
               SUM(sch)                 AS sch,
               {agg}                    AS value
        FROM f
        GROUP BY dept_code, subject, course, tkey
        ORDER BY value DESC
        LIMIT ?
        """,
        params + [limit],
    ).fetchall()


@app.route("/api/detail")
def detail():
    rows = detail_rows(request.args.get("limit", type=int) or 200)
    return jsonify(rows=[dict(r) for r in rows])


@app.route("/api/summary")
def summary():
    where, params = build_filters()
    row = db().execute(
        f"""
        SELECT SUM(sch)                AS sch,
               SUM(actual_enrl)        AS enrollment,
               COUNT(*)                AS sections,
               -- Counted the same way the course table groups, so the two
               -- agree: a 410/510 number contributes one entry per topic.
               COUNT(DISTINCT subject || ' ' || course ||
                     CASE WHEN is_topics
                          THEN ': ' || COALESCE(topic, title) ELSE '' END)
                                       AS courses,
               ROUND(1.0 * SUM(actual_enrl) / NULLIF(COUNT(*), 0), 1)
                                       AS avg_section
        FROM v_section WHERE {where}
        """,
        params,
    ).fetchone()
    return jsonify(dict(row))


@app.route("/api/export.csv")
def export_csv():
    rows = detail_rows(100000)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["Department", "Course", "Title", "Variable topic", "Level",
         "Sections", "Enrollment", "SCH"]
    )
    for r in rows:
        writer.writerow(
            [r["dept"], r["course"], r["title"],
             "yes" if r["is_topics"] else "", r["level"],
             r["sections"], r["enrollment"], r["sch"]]
        )
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=sch-export.csv"},
    )


def list_backups():
    out = []
    for path in sorted(glob.glob(os.path.join(BACKUP_DIR, "sch-*.db")), reverse=True):
        stat = os.stat(path)
        out.append({
            "name": os.path.basename(path),
            "bytes": stat.st_size,
            "when": dt.datetime.fromtimestamp(stat.st_mtime).isoformat(
                timespec="seconds"
            ),
        })
    return out


def make_backup():
    """Copy the live database aside, and prune old copies."""
    if not os.path.exists(DB_PATH):
        return None
    # Nothing to preserve on a first load, and a snapshot of an empty
    # database in backups/ is just noise.
    conn = sqlite3.connect(DB_PATH)
    try:
        if conn.execute("SELECT COUNT(*) FROM section").fetchone()[0] == 0:
            return None
    except sqlite3.Error:
        return None                       # unreadable/partial: nothing to save
    finally:
        conn.close()

    os.makedirs(BACKUP_DIR, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = os.path.join(BACKUP_DIR, f"sch-{stamp}.db")
    # sqlite's own backup API copies a consistent snapshot even if another
    # request is mid-read, which a plain file copy cannot promise.
    src = sqlite3.connect(DB_PATH)
    try:
        out = sqlite3.connect(dest)
        with out:
            src.backup(out)
        out.close()
    finally:
        src.close()

    for old in sorted(
        glob.glob(os.path.join(BACKUP_DIR, "sch-*.db")), reverse=True
    )[KEEP_BACKUPS:]:
        os.remove(old)
    return os.path.basename(dest)


def ensure_db():
    """Create or refresh the database so the app can always start.

    A fresh checkout has no sch.db and no spreadsheet -- the export is not
    committed. Rather than refuse to boot, create an empty but complete
    database (schema, views, department mapping) so the site comes up and
    someone can load the first export through the upload dialog.

    Also runs on every start, which keeps the views and the departments.csv
    mapping current without a separate migration step.
    """
    fresh = not os.path.exists(DB_PATH)
    conn = load.open_db(DB_PATH)
    try:
        with conn:
            load.migrate(conn)
            load.sync_mapping(conn)
        sections = conn.execute("SELECT COUNT(*) FROM section").fetchone()[0]
    finally:
        conn.close()
    return fresh, sections


def year_span(summary):
    years = summary["years"]
    return f"{years[0]['label']} to {years[-1]['label']}" if years else "none"


@app.route("/api/upload", methods=["POST"])
def upload():
    """Replace (or extend) the database from an uploaded S0041 export.

    The uploaded file is ingested into a staging database first, through the
    exact same load.ingest() path the CLI uses. The live database is only
    swapped out once that has fully succeeded, so a malformed or truncated
    upload leaves the existing data untouched.
    """
    if UPLOAD_TOKEN and request.form.get("token") != UPLOAD_TOKEN:
        return jsonify(error="Upload token missing or incorrect."), 403

    upload_file = request.files.get("file")
    if upload_file is None or not upload_file.filename:
        return jsonify(error="No file was included in the upload."), 400
    if not upload_file.filename.lower().endswith(".xlsx"):
        return jsonify(
            error=f"{upload_file.filename!r} is not an .xlsx file. Export the "
                  f"S0041 report as Excel and upload that."
        ), 400

    mode = request.form.get("mode", "replace")
    if mode not in ("replace", "merge"):
        return jsonify(error=f"Unknown mode {mode!r}."), 400

    if not upload_lock.acquire(blocking=False):
        return jsonify(error="Another upload is already in progress."), 409

    # Stage beside the live database so the final swap is a same-filesystem
    # rename, which is atomic -- readers see either the old or new file,
    # never a half-written one.
    staging = f"{DB_PATH}.incoming-{os.getpid()}"
    tmp_dir = tempfile.mkdtemp(prefix="sch-upload-")
    tmp_xlsx = os.path.join(tmp_dir, os.path.basename(upload_file.filename))
    try:
        upload_file.save(tmp_xlsx)
        if os.path.getsize(tmp_xlsx) == 0:
            return jsonify(error="The uploaded file is empty."), 400

        before = None
        if os.path.exists(DB_PATH):
            conn = sqlite3.connect(DB_PATH)
            try:
                before = load.summarize(conn)
            finally:
                conn.close()

        if os.path.exists(staging):
            os.remove(staging)
        # 'merge' keeps existing sections and upserts on (term, crn); 'replace'
        # starts from an empty database.
        if mode == "merge" and os.path.exists(DB_PATH):
            shutil.copyfile(DB_PATH, staging)

        conn = load.open_db(staging)
        try:
            result = load.ingest(conn, [tmp_xlsx], reset=(mode == "replace"))
            after = load.summarize(conn)
        finally:
            conn.close()

        if after["sections"] == 0:
            return jsonify(
                error="That workbook produced no course sections. It parsed, "
                      "but every row was empty or missing a term/CRN."
            ), 400

        # Everything succeeded; only now disturb the live database.
        old = g.pop("db", None)
        if old is not None:
            old.close()
        backup = make_backup()
        os.replace(staging, DB_PATH)

        loaded = result["files"][0]
        return jsonify(
            ok=True,
            mode=mode,
            filename=os.path.basename(upload_file.filename),
            loaded=loaded,
            backup=backup,
            backups=list_backups(),
            before=before and {
                "sections": before["sections"], "sch": before["sch"],
                "years": year_span(before), "unmapped": before["unmapped"],
            },
            after={
                "sections": after["sections"], "sch": after["sch"],
                "years": year_span(after), "unmapped": after["unmapped"],
                "partial": [y["label"] for y in after["years"]
                            if not y["complete"]],
            },
        )
    except load.IngestError as exc:
        return jsonify(error=f"Could not ingest this workbook: {exc}"), 400
    except Exception as exc:  # noqa: BLE001 - surface the reason to the user
        app.logger.exception("upload failed")
        return jsonify(error=f"Upload failed: {exc}"), 500
    finally:
        if os.path.exists(staging):
            os.remove(staging)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        upload_lock.release()


@app.errorhandler(413)
def too_large(_exc):
    limit = app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024)
    return jsonify(error=f"That file exceeds the {limit} MB upload limit."), 413


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    # Bound to all interfaces so the dashboard is reachable from other
    # machines. There is no authentication in front of it.
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8002)
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    fresh, sections = ensure_db()
    if fresh:
        print(f"Created an empty database at {os.path.basename(DB_PATH)}.")
    if sections == 0:
        print(
            "No course data loaded yet. Open the dashboard and use\n"
            "         'Upload new spreadsheet…' to load an S0041 export,\n"
            '         or run: python3 load.py "Course History - S0041.xlsx"'
        )
    else:
        print(f"Loaded: {sections:,} sections.")

    exposed = args.host not in ("127.0.0.1", "localhost")
    if not UPLOAD_TOKEN:
        print("Uploads: NO TOKEN REQUIRED (SCH_UPLOAD_TOKEN is empty).")
    elif UPLOAD_TOKEN == "cspdx":
        print("Uploads: token required (the default in app.py).")
    else:
        print("Uploads: token required (from SCH_UPLOAD_TOKEN).")
    if exposed:
        print(
            f"WARNING: listening on {args.host}, reachable from other hosts.\n"
            f"         Anyone who reaches it and knows the token can replace "
            f"the database.\n"
            f"         Use --host 127.0.0.1 to keep it local, or set "
            f"SCH_UPLOAD_TOKEN=<secret>\n"
            f"         to something not stored in source control.\n"
            f"         Uploads back up the previous database to "
            f"{os.path.relpath(BACKUP_DIR, HERE)}/ first."
        )
    app.run(host=args.host, port=args.port, debug=args.debug, threaded=True)


if __name__ == "__main__":
    main()
