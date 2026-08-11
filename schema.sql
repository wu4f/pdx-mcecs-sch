-- MCECS student credit hour (SCH) warehouse.
--
-- Grain: one row per scheduled section, keyed by (term, crn).
-- Source: Banner S0041 "Course History" export.

PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------- dimensions

CREATE TABLE IF NOT EXISTS department (
    code       TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0
);

-- Many subject codes map to one department; see departments.csv.
CREATE TABLE IF NOT EXISTS subject_department (
    subject   TEXT PRIMARY KEY,
    dept_code TEXT NOT NULL REFERENCES department(code) ON UPDATE CASCADE
);

-- Banner term code YYYYSS, where SS is 01=Winter 02=Spring 03=Summer 04=Fall.
-- The academic year is named for its fall term: Fall 2021 + Winter/Spring/
-- Summer 2022 all belong to AY 2021 ("2021-22").
CREATE TABLE IF NOT EXISTS term (
    term          TEXT PRIMARY KEY,
    calendar_year INTEGER NOT NULL,
    season_num    INTEGER NOT NULL,
    season        TEXT    NOT NULL,
    term_label    TEXT    NOT NULL,
    ay            INTEGER NOT NULL,
    ay_label      TEXT    NOT NULL,
    -- Position of this term within its academic year, 1=Fall .. 4=Summer.
    ay_position   INTEGER NOT NULL
);

-- ------------------------------------------------------------------- facts

CREATE TABLE IF NOT EXISTS section (
    term                 TEXT NOT NULL REFERENCES term(term),
    crn                  TEXT NOT NULL,
    subject              TEXT NOT NULL,
    course               TEXT NOT NULL,
    -- Numeric part of the course number ('373L' -> 373), for level bucketing.
    course_number        INTEGER,
    level                TEXT,
    -- Variable-topic ("pilot") sections: the 410/510 numbers plus anything
    -- titled 'TOP:'/'SPST:'. One course number carries many unrelated
    -- offerings, so the title -- not the number -- identifies the course.
    is_topics            INTEGER NOT NULL DEFAULT 0,
    topic                TEXT,
    sec                  TEXT,
    status               TEXT,
    title                TEXT,
    instructor_last      TEXT,
    instructor_first     TEXT,
    crosslist_id         TEXT,
    approv               TEXT,
    instruct_method      TEXT,
    instruct_method_desc TEXT,
    schedule_type        TEXT,
    sched_type_desc      TEXT,
    grade_mode           TEXT,
    grade_mode_desc      TEXT,
    min_credits          REAL,
    max_credits          REAL,
    sch                  INTEGER NOT NULL DEFAULT 0,
    actual_enrl          INTEGER,
    auth_size            INTEGER,
    seats_avail          INTEGER,
    pct_capacity         REAL,
    waitlist_actual      INTEGER,
    waitlist_max         INTEGER,
    waitlist_avail       INTEGER,
    xl_enrl              INTEGER,
    xl_auth_size         INTEGER,
    xl_seats_avail       INTEGER,
    xl_pct_capacity      REAL,
    source_file          TEXT,
    loaded_at            TEXT,
    PRIMARY KEY (term, crn)
);

CREATE INDEX IF NOT EXISTS ix_section_subject ON section(subject);
CREATE INDEX IF NOT EXISTS ix_section_term    ON section(term);

CREATE TABLE IF NOT EXISTS section_meeting (
    term       TEXT    NOT NULL,
    crn        TEXT    NOT NULL,
    slot       INTEGER NOT NULL,
    start_date TEXT,
    end_date   TEXT,
    days_time  TEXT,
    location   TEXT,
    PRIMARY KEY (term, crn, slot),
    FOREIGN KEY (term, crn) REFERENCES section(term, crn) ON DELETE CASCADE
);

-- -------------------------------------------------------------------- views

DROP VIEW IF EXISTS v_section;
CREATE VIEW v_section AS
SELECT s.*,
       t.ay, t.ay_label, t.term_label, t.season, t.season_num, t.ay_position,
       sd.dept_code,
       d.name       AS dept_name,
       d.sort_order AS dept_sort
FROM       section s
JOIN       term               t  ON t.term      = s.term
LEFT JOIN  subject_department sd ON sd.subject  = s.subject
LEFT JOIN  department         d  ON d.code      = sd.dept_code;

-- An academic year is complete once all four of its terms are present. The
-- most recent AY is typically partial, and must be labeled as such or the
-- charts read as a cliff-edge enrollment collapse.
DROP VIEW IF EXISTS v_academic_year;
CREATE VIEW v_academic_year AS
SELECT ay,
       ay_label,
       COUNT(DISTINCT term) AS terms_present,
       COUNT(DISTINCT term) = 4 AS is_complete,
       GROUP_CONCAT(DISTINCT season) AS seasons
FROM (SELECT DISTINCT t.ay, t.ay_label, t.term, t.season
      FROM term t JOIN section s ON s.term = t.term)
GROUP BY ay, ay_label;

DROP VIEW IF EXISTS v_sch_by_dept_ay;
CREATE VIEW v_sch_by_dept_ay AS
SELECT dept_code, dept_name, dept_sort, ay, ay_label,
       SUM(sch)         AS sch,
       SUM(actual_enrl) AS enrollment,
       COUNT(*)         AS sections
FROM v_section
WHERE dept_code IS NOT NULL
GROUP BY dept_code, ay;

DROP VIEW IF EXISTS v_sch_by_subject_ay;
CREATE VIEW v_sch_by_subject_ay AS
SELECT subject, dept_code, ay, ay_label,
       SUM(sch)         AS sch,
       SUM(actual_enrl) AS enrollment,
       COUNT(*)         AS sections
FROM v_section
GROUP BY subject, ay;

-- Each department's share of college-wide SCH, per academic year.
DROP VIEW IF EXISTS v_dept_share_ay;
CREATE VIEW v_dept_share_ay AS
SELECT b.dept_code, b.dept_name, b.dept_sort, b.ay, b.ay_label, b.sch,
       ROUND(100.0 * b.sch / NULLIF(tot.sch, 0), 3) AS pct_of_college
FROM       v_sch_by_dept_ay b
JOIN       (SELECT ay, SUM(sch) AS sch FROM v_sch_by_dept_ay GROUP BY ay) tot
           ON tot.ay = b.ay;

-- One row per distinct variable-topic offering. A pilot that recurs under the
-- same title across terms aggregates into a single row here, which is what
-- makes "how did this pilot do?" answerable at all.
DROP VIEW IF EXISTS v_topic_offering;
CREATE VIEW v_topic_offering AS
SELECT dept_code,
       subject,
       course,
       subject || ' ' || course AS course_code,
       COALESCE(topic, title)   AS topic,
       COUNT(*)                 AS sections,
       SUM(sch)                 AS sch,
       SUM(actual_enrl)         AS enrollment,
       COUNT(DISTINCT term)     AS terms_offered,
       MIN(ay)                  AS first_ay,
       MAX(ay)                  AS last_ay
FROM v_section
WHERE is_topics = 1 AND dept_code IS NOT NULL
GROUP BY dept_code, subject, course, COALESCE(topic, title);

-- Subject codes present in the data with no department assignment. These are
-- excluded from every rollup above; the loader reports them on each run.
DROP VIEW IF EXISTS v_unmapped_subject;
CREATE VIEW v_unmapped_subject AS
SELECT subject,
       COUNT(*)  AS sections,
       SUM(sch)  AS sch,
       MIN(term) AS first_term,
       MAX(term) AS last_term
FROM v_section
WHERE dept_code IS NULL
GROUP BY subject;
