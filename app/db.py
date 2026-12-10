"""SQLite persistence layer for Shefali's 3rd Year MBBS Study Partner."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Generator

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "shefali_tutor.db"


def get_db_path() -> Path:
    """Return configured SQLite database path."""
    env_path = os.getenv("SHEFALI_DB_PATH")
    if env_path:
        return Path(env_path)
    if os.getenv("VERCEL"):
        return Path("/tmp/shefali_tutor.db")
    return DEFAULT_DB_PATH


def load_env_file() -> None:
    """Load key=value pairs from .env in project root if not already set in env."""
    env_file = BASE_DIR / ".env"
    if not env_file.exists():
        return
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@contextmanager
def get_conn() -> Generator[sqlite3.Connection, None, None]:
    """Yield a SQLite connection with row_factory=sqlite3.Row and WAL mode."""
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


DEFAULT_SCHEDULE_CONFIG: dict[str, Any] = {
    "student_name": "Shefali",
    "college": "BGS Global Institute of Medical Sciences (BGSGIMS), Bangalore",
    "university": "RGUHS (CBME / RS4 Curriculum)",
    "year": "3rd Year MBBS (Phase III Part 1)",
    "college_timings": "8:30 AM - 4:00 PM (Mon-Sat); Clinical Postings 9:00 AM - 12:00 PM",
    "current_posting": "ENT OPD & Ward Posting (Morning Clinicals)",
    "postings_schedule": [
        {"department": "ENT", "timings": "9:00 AM - 12:00 PM", "notes": "Otology & Rhinoscopy cases, Tuning fork tests"},
        {"department": "Ophthalmology", "timings": "9:00 AM - 12:00 PM", "notes": "Slit lamp, Cataract & Glaucoma workup"},
        {"department": "PSM (Community Medicine)", "timings": "2:00 PM - 4:00 PM", "notes": "RHTC/UHTC visits, Epidemiology & Family Adoption"},
        {"department": "FMT (Forensic Medicine)", "timings": "1:00 PM - 3:00 PM", "notes": "Autopsy observations, Medico-legal certificates & Toxicology"},
    ],
    "textbooks": {
        "FMT": "K.S. Narayan Reddy & Gautam Biswas",
        "PSM": "A.H. Suryakantha & K. Park",
        "ENT": "P.L. Dhingra & Shruti Dhingra",
        "Ophthalmology": "Sanjeev Kumar Mittal",
    },
    "daily_study_goal_hours": 3.5,
    "next_internal_date": "",
    "notes": "Focus on RGUHS RS4 10-marker & 5-marker structured answers + daily 20 NEET PG MCQs.",
}


def init_db() -> None:
    """Create tables if missing and seed initial config & helpful starter items."""
    load_env_file()
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'web' CHECK(source IN ('web', 'telegram')),
                mode TEXT NOT NULL DEFAULT 'normal' CHECK(mode IN ('normal', 'crisis', 'simplify', 'clinical')),
                subject TEXT DEFAULT '',
                image_data TEXT DEFAULT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                subject TEXT NOT NULL DEFAULT 'Other' CHECK(subject IN ('FMT', 'PSM', 'ENT', 'Ophthalmology', 'NEET PG', 'Posting', 'Other')),
                due_date TEXT,
                scheduled_date TEXT NOT NULL,
                task_type TEXT NOT NULL DEFAULT 'portion' CHECK(task_type IN ('portion', 'internal', 'posting', 'neet_pg')),
                status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'done', 'missed')),
                priority TEXT NOT NULL DEFAULT 'medium' CHECK(priority IN ('low', 'medium', 'high')),
                notes TEXT DEFAULT '',
                rescheduled_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS flashcards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject TEXT NOT NULL,
                topic TEXT NOT NULL,
                front TEXT NOT NULL,
                back TEXT NOT NULL,
                textbook_ref TEXT NOT NULL DEFAULT '',
                mastery INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS schedule_config (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                college_timings TEXT NOT NULL,
                current_posting TEXT NOT NULL,
                postings_json TEXT NOT NULL,
                textbooks_json TEXT NOT NULL,
                extra_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message TEXT NOT NULL,
                source TEXT DEFAULT 'web',
                status TEXT DEFAULT 'open',
                created_at TEXT NOT NULL
            );
            """
        )

        # Ensure image_data column exists on older databases
        msg_cols = {r["name"] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
        if "image_data" not in msg_cols:
            conn.execute("ALTER TABLE messages ADD COLUMN image_data TEXT")

        # Check existing state BEFORE seeding so older DBs don't get re-seeded if emptied
        existing_config = conn.execute("SELECT id FROM schedule_config WHERE id = 1").fetchone()
        meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()
        meta = {r["key"]: r["value"] for r in meta_rows}

        # Seed schedule_config if empty
        now_iso = datetime.now().isoformat(timespec="seconds")
        if existing_config is None:
            extra = {
                "student_name": DEFAULT_SCHEDULE_CONFIG["student_name"],
                "college": DEFAULT_SCHEDULE_CONFIG["college"],
                "university": DEFAULT_SCHEDULE_CONFIG["university"],
                "year": DEFAULT_SCHEDULE_CONFIG["year"],
                "daily_study_goal_hours": DEFAULT_SCHEDULE_CONFIG["daily_study_goal_hours"],
                "next_internal_date": (date.today() + timedelta(days=14)).isoformat(),
                "notes": DEFAULT_SCHEDULE_CONFIG["notes"],
            }
            conn.execute(
                """
                INSERT INTO schedule_config (id, college_timings, current_posting, postings_json, textbooks_json, extra_json, updated_at)
                VALUES (1, ?, ?, ?, ?, ?, ?)
                """,
                (
                    DEFAULT_SCHEDULE_CONFIG["college_timings"],
                    DEFAULT_SCHEDULE_CONFIG["current_posting"],
                    json.dumps(DEFAULT_SCHEDULE_CONFIG["postings_schedule"]),
                    json.dumps(DEFAULT_SCHEDULE_CONFIG["textbooks"]),
                    json.dumps(extra),
                    now_iso,
                ),
            )

        # Seed starter tasks ONCE on initial fresh DB creation (never re-seed if user deleted all tasks)
        task_count = conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]
        if "seeded_tasks" not in meta:
            if existing_config is None and task_count == 0:
                today = date.today()
                starter_tasks = [
                    (
                        "Asphyxial Deaths: Hanging vs Strangulation (10M Essay)",
                        "FMT",
                        (today + timedelta(days=3)).isoformat(),
                        today.isoformat(),
                        "portion",
                        "pending",
                        "high",
                        "Narayan Reddy Ch. 14 + Biswas table comparison",
                    ),
                    (
                        "CSOM: Tubotympanic vs Atticoantral (10M + Viva)",
                        "ENT",
                        (today + timedelta(days=4)).isoformat(),
                        today.isoformat(),
                        "portion",
                        "pending",
                        "high",
                        "Dhingra Ch. 11 + Tuning fork tests",
                    ),
                    (
                        "Primary Open Angle Glaucoma vs Angle Closure",
                        "Ophthalmology",
                        (today + timedelta(days=5)).isoformat(),
                        (today + timedelta(days=1)).isoformat(),
                        "portion",
                        "pending",
                        "medium",
                        "Sanjeev Kumar Mittal - Visual field defects & drugs",
                    ),
                    (
                        "Epidemiological Study Designs & Screening Tests",
                        "PSM",
                        (today + timedelta(days=6)).isoformat(),
                        (today + timedelta(days=1)).isoformat(),
                        "portion",
                        "pending",
                        "medium",
                        "Suryakantha & Park - 2x2 table Sensitivity/Specificity",
                    ),
                    (
                        "ENT Morning Posting Case Sheet: Deviated Nasal Septum",
                        "Posting",
                        (today + timedelta(days=2)).isoformat(),
                        today.isoformat(),
                        "posting",
                        "pending",
                        "medium",
                        "BGS Global OPD logbook sign-off",
                    ),
                    (
                        "20 NEET PG PYQs: Toxicology & Ophthalmology",
                        "NEET PG",
                        (today + timedelta(days=7)).isoformat(),
                        (today + timedelta(days=2)).isoformat(),
                        "neet_pg",
                        "pending",
                        "low",
                        "Timed review + bookmark wrong answers",
                    ),
                ]
                for title, subj, due, sched, ttype, status, prio, notes in starter_tasks:
                    conn.execute(
                        """
                        INSERT INTO tasks (title, subject, due_date, scheduled_date, task_type, status, priority, notes, rescheduled_count, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                        """,
                        (title, subj, due, sched, ttype, status, prio, notes, now_iso, now_iso),
                    )
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('seeded_tasks', '1')")

        # Seed starter flashcards ONCE on fresh DB creation
        card_count = conn.execute("SELECT COUNT(*) AS c FROM flashcards").fetchone()["c"]
        if "seeded_flashcards" not in meta:
            if existing_config is None and card_count == 0:
                starter_cards = [
                    (
                        "FMT",
                        "Asphyxial Deaths",
                        "What is the classic difference in ligature mark between Hanging and Ligature Strangulation?",
                        "Hanging: Oblique, non-continuous (absent over knot/hair), high up above thyroid cartilage, parchmentized base.\nStrangulation: Horizontal, completely encircling neck, low down at/below thyroid cartilage, ecchymosed base.",
                        "Narayan Reddy & Gautam Biswas (Mechanical Asphyxia)",
                    ),
                    (
                        "ENT",
                        "Tuning Fork Tests",
                        "What does Rinne Negative + Weber lateralized to the diseased ear indicate?",
                        "Conductive Hearing Loss (BC > AC in the affected ear). Seen in CSOM, Otosclerosis, Wax, Serous Otitis Media.",
                        "Dhingra - Assessment of Hearing",
                    ),
                    (
                        "Ophthalmology",
                        "Glaucoma",
                        "Name the classic triad of Congenital Glaucoma (Buphthalmos) and Haab's striae.",
                        "Triad: Photophobia, Blepharospasm, Lacrimation (epiphora).\nHaab's striae = horizontal curvilinear breaks in Descemet's membrane due to corneal stretching.",
                        "Sanjeev Kumar Mittal - Glaucoma",
                    ),
                    (
                        "PSM",
                        "Biostatistics & Screening",
                        "How does Prevalence affect Positive Predictive Value (PPV)?",
                        "PPV is directly proportional to Prevalence! Higher disease prevalence -> Higher PPV (even if sensitivity & specificity stay constant). Sensitivity & specificity do NOT depend on prevalence.",
                        "Park & Suryakantha - Screening for Disease",
                    ),
                ]
                for subj, topic, front, back, ref in starter_cards:
                    conn.execute(
                        """
                        INSERT INTO flashcards (subject, topic, front, back, textbook_ref, mastery, created_at)
                        VALUES (?, ?, ?, ?, ?, 0, ?)
                        """,
                        (subj, topic, front, back, ref, now_iso),
                    )
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('seeded_flashcards', '1')")

        # Seed a warm welcome message ONCE on fresh DB creation
        msg_count = conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"]
        if "seeded_welcome" not in meta:
            if existing_config is None and msg_count == 0:
                welcome = (
                    "Hii Shefali! 🐷💖🐱 Welcome to your cozy RGUHS 3rd Year MBBS study den at BGS Global!\n\n"
                    "I'm synced across your **Web Den** and **Telegram** so you can study on the couch, in OPD postings, or before internals.\n\n"
                    "Ask me any **FMT, PSM, ENT, or Ophthalmology** topic and I'll give you:\n"
                    "1. **Core Concept ('Why')**\n"
                    "2. **RGUHS 10/5-Marker Answer ('How to Write')** grounded in *Narayan Reddy, Biswas, Suryakantha, Park, Dhingra & Sanjeev Kumar Mittal*\n"
                    "3. **Viva Questions, Mnemonics & NEET PG Pearls**\n\n"
                    "Need a cram session? Tap **🚨 Crisis Mode**. Confused? Tap **🧸 Simplify**. In the wards? Tap **🩺 Clinical**!"
                )
                conn.execute(
                    """
                    INSERT INTO messages (role, content, source, mode, subject, created_at)
                    VALUES ('assistant', ?, 'web', 'normal', '', ?)
                    """,
                    (welcome, now_iso),
                )
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('seeded_welcome', '1')")

        conn.commit()


# --- Messages helpers ---

def add_message(
    role: str,
    content: str,
    source: str = "web",
    mode: str = "normal",
    subject: str = "",
    image_data: str | None = None,
) -> dict[str, Any]:
    """Insert a chat message and return its row dict."""
    now_iso = datetime.now().isoformat(timespec="seconds")
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO messages (role, content, source, mode, subject, image_data, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (role, content, source, mode, subject or "", image_data, now_iso),
        )
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def get_messages(limit: int = 100) -> list[dict[str, Any]]:
    """Return recent chat messages in chronological order."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM (SELECT * FROM messages ORDER BY id DESC LIMIT ?) sub ORDER BY id ASC",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def clear_messages() -> None:
    """Delete all chat messages."""
    with get_conn() as conn:
        conn.execute("DELETE FROM messages")


# --- Tasks helpers ---

def list_tasks(
    status: str | None = None,
    subject: str | None = None,
    task_type: str | None = None,
) -> list[dict[str, Any]]:
    """Return tasks filtered optionally by status, subject, or task_type."""
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if subject:
        clauses.append("subject = ?")
        params.append(subject)
    if task_type:
        clauses.append("task_type = ?")
        params.append(task_type)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    query = f"""
        SELECT * FROM tasks
        {where}
        ORDER BY
            CASE status WHEN 'missed' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END,
            scheduled_date ASC,
            CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
            id ASC
    """
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(query, params).fetchall()]


def create_task(data: dict[str, Any]) -> dict[str, Any]:
    """Create a task and return it."""
    title = (data.get("title") or "").strip()
    if not title:
        raise ValueError("Task title cannot be empty")
    now_iso = datetime.now().isoformat(timespec="seconds")
    today_iso = date.today().isoformat()
    due_date = (data.get("due_date") or "").strip() or None
    scheduled_date = (data.get("scheduled_date") or "").strip() or today_iso
    notes = (data.get("notes") or "").strip()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO tasks (title, subject, due_date, scheduled_date, task_type, status, priority, notes, rescheduled_count, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                title,
                data.get("subject", "Other"),
                due_date,
                scheduled_date,
                data.get("task_type", "portion"),
                data.get("status", "pending"),
                data.get("priority", "medium"),
                notes,
                now_iso,
                now_iso,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def update_task(task_id: int, updates: dict[str, Any]) -> dict[str, Any] | None:
    """Update allowed fields on a task and return the updated row."""
    allowed = {"title", "subject", "due_date", "scheduled_date", "task_type", "status", "priority", "notes", "rescheduled_count"}
    fields: dict[str, Any] = {}
    for k, v in updates.items():
        if k not in allowed:
            continue
        if k == "due_date":
            fields[k] = (v.strip() if isinstance(v, str) else v) or None
        elif v is not None:
            if k == "title":
                cleaned = v.strip()
                if not cleaned:
                    raise ValueError("Task title cannot be empty")
                fields[k] = cleaned
            elif k in ("notes", "scheduled_date") and isinstance(v, str):
                fields[k] = v.strip()
            else:
                fields[k] = v

    if not fields:
        with get_conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return dict(row) if row else None

    fields["updated_at"] = datetime.now().isoformat(timespec="seconds")
    set_clause = ", ".join(f"{k} = ?" for k in fields)
    values = list(fields.values()) + [task_id]
    with get_conn() as conn:
        conn.execute(f"UPDATE tasks SET {set_clause} WHERE id = ?", values)
        conn.commit()
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None


def delete_task(task_id: int) -> bool:
    """Delete a task by id."""
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        conn.commit()
        return cur.rowcount > 0


# --- Flashcards helpers ---

def list_flashcards(subject: str | None = None) -> list[dict[str, Any]]:
    """List flashcards, optionally filtered by subject."""
    with get_conn() as conn:
        if subject and subject.lower() != "all":
            rows = conn.execute(
                "SELECT * FROM flashcards WHERE subject = ? ORDER BY id DESC",
                (subject,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM flashcards ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


def create_flashcard(
    subject: str,
    topic: str,
    front: str,
    back: str,
    textbook_ref: str = "",
) -> dict[str, Any]:
    """Create a flashcard and return it."""
    now_iso = datetime.now().isoformat(timespec="seconds")
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO flashcards (subject, topic, front, back, textbook_ref, mastery, created_at)
            VALUES (?, ?, ?, ?, ?, 0, ?)
            """,
            (subject, topic, front, back, textbook_ref, now_iso),
        )
        row = conn.execute("SELECT * FROM flashcards WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def update_flashcard_mastery(card_id: int, mastery: int) -> dict[str, Any] | None:
    """Update flashcard mastery level (0=new, 1=review, 2=mastered)."""
    with get_conn() as conn:
        conn.execute("UPDATE flashcards SET mastery = ? WHERE id = ?", (mastery, card_id))
        row = conn.execute("SELECT * FROM flashcards WHERE id = ?", (card_id,)).fetchone()
        return dict(row) if row else None


def delete_flashcard(card_id: int) -> bool:
    """Delete flashcard by id."""
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM flashcards WHERE id = ?", (card_id,))
        return cur.rowcount > 0


# --- Schedule & Settings helpers ---

def get_schedule_config() -> dict[str, Any]:
    """Return full schedule configuration merged with defaults."""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM schedule_config WHERE id = 1").fetchone()
    if row is None:
        return dict(DEFAULT_SCHEDULE_CONFIG)

    postings = json.loads(row["postings_json"])
    textbooks = json.loads(row["textbooks_json"])
    extra = json.loads(row["extra_json"])
    return {
        "student_name": extra.get("student_name", "Shefali"),
        "college": extra.get("college", DEFAULT_SCHEDULE_CONFIG["college"]),
        "university": extra.get("university", DEFAULT_SCHEDULE_CONFIG["university"]),
        "year": extra.get("year", DEFAULT_SCHEDULE_CONFIG["year"]),
        "college_timings": row["college_timings"],
        "current_posting": row["current_posting"],
        "postings_schedule": postings,
        "textbooks": textbooks,
        "daily_study_goal_hours": extra.get("daily_study_goal_hours", 3.5),
        "next_internal_date": extra.get("next_internal_date", ""),
        "notes": extra.get("notes", ""),
        "updated_at": row["updated_at"],
    }


def save_schedule_config(payload: dict[str, Any]) -> dict[str, Any]:
    """Persist schedule configuration and return updated config."""
    current = get_schedule_config()
    merged = {**current, **{k: v for k, v in payload.items() if v is not None}}
    now_iso = datetime.now().isoformat(timespec="seconds")
    extra = {
        "student_name": merged.get("student_name", "Shefali"),
        "college": merged.get("college", DEFAULT_SCHEDULE_CONFIG["college"]),
        "university": merged.get("university", DEFAULT_SCHEDULE_CONFIG["university"]),
        "year": merged.get("year", DEFAULT_SCHEDULE_CONFIG["year"]),
        "daily_study_goal_hours": merged.get("daily_study_goal_hours", 3.5),
        "next_internal_date": merged.get("next_internal_date", ""),
        "notes": merged.get("notes", ""),
    }
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE schedule_config
            SET college_timings = ?,
                current_posting = ?,
                postings_json = ?,
                textbooks_json = ?,
                extra_json = ?,
                updated_at = ?
            WHERE id = 1
            """,
            (
                merged["college_timings"],
                merged["current_posting"],
                json.dumps(merged["postings_schedule"]),
                json.dumps(merged["textbooks"]),
                json.dumps(extra),
                now_iso,
            ),
        )
    return get_schedule_config()


# --- Feedback helpers ---

def add_feedback(message: str, source: str = "web") -> dict[str, Any]:
    """Insert a feedback/bug report and return its row dict."""
    cleaned = (message or "").strip()
    if not cleaned:
        raise ValueError("Feedback message cannot be empty")
    clean_source = (source or "web").strip() or "web"
    now_iso = datetime.now().isoformat(timespec="seconds")
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO feedback (message, source, status, created_at)
            VALUES (?, ?, 'open', ?)
            """,
            (cleaned, clean_source, now_iso),
        )
        row = conn.execute("SELECT * FROM feedback WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def list_feedback(limit: int = 50) -> list[dict[str, Any]]:
    """Return recent feedback entries ordered newest first."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM feedback ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
