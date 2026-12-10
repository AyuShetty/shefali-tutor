"""Auto-rescheduling engine for missed and overdue MBBS study tasks."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any

from app.db import get_conn


PRIORITY_WEIGHT = {"high": 0, "medium": 1, "low": 2}


def _parse_iso_date(val: str | None) -> date | None:
    if not val:
        return None
    try:
        return date.fromisoformat(val[:10])
    except ValueError:
        return None


def auto_reschedule_missed(
    *,
    mark_today_missed: bool = False,
    include_overdue: bool = True,
    default_spread_days: int = 5,
    today_override: date | None = None,
) -> dict[str, Any]:
    """Spread all missed (and optionally today's/overdue) tasks across upcoming days before due_date.

    Returns a summary dict containing:
      - rescheduled_count: int
      - plan: list of dicts describing each rescheduled task
      - daily_load: dict[date_str, task_count] after rescheduling
      - message: friendly reassurance message for Shefali
    """
    today = today_override or date.today()
    today_str = today.isoformat()
    tomorrow = today + timedelta(days=1)
    now_iso = datetime.now().isoformat(timespec="seconds")

    with get_conn() as conn:
        if mark_today_missed:
            conn.execute(
                """
                UPDATE tasks
                SET status = 'missed', updated_at = ?
                WHERE status = 'pending' AND scheduled_date <= ?
                """,
                (now_iso, today_str),
            )
        elif include_overdue:
            conn.execute(
                """
                UPDATE tasks
                SET status = 'missed', updated_at = ?
                WHERE status = 'pending' AND scheduled_date < ?
                """,
                (now_iso, today_str),
            )

        missed_rows = conn.execute(
            "SELECT * FROM tasks WHERE status = 'missed' ORDER BY scheduled_date ASC, id ASC"
        ).fetchall()

        if not missed_rows:
            return {
                "rescheduled_count": 0,
                "plan": [],
                "daily_load": {},
                "message": (
                    "All caught up, Shefali! 🐷💖 No missed or overdue tasks found. "
                    "OinkyMD is proud of you — take a cozy break or sip some chai! 🐱✨"
                ),
            }

        # Existing pending load per date so we balance new assignments evenly
        pending_rows = conn.execute(
            "SELECT scheduled_date FROM tasks WHERE status = 'pending'"
        ).fetchall()
        daily_load: Counter[str] = Counter(r["scheduled_date"] for r in pending_rows)

        # Sort missed tasks: earliest due_date first, then highest priority
        missed_tasks = [dict(r) for r in missed_rows]
        missed_tasks.sort(
            key=lambda t: (
                t.get("due_date") or "9999-12-31",
                PRIORITY_WEIGHT.get(t.get("priority", "medium"), 1),
                t["id"],
            )
        )

        plan: list[dict[str, Any]] = []
        spread = max(3, min(default_spread_days, 7))

        for idx, task in enumerate(missed_tasks):
            old_sched = task["scheduled_date"]
            old_sched_date = _parse_iso_date(old_sched)
            due = _parse_iso_date(task.get("due_date"))

            # If task was scheduled for today and explicitly marked missed today, start from tomorrow
            if mark_today_missed and old_sched_date is not None and old_sched_date >= today:
                start_date = tomorrow
            else:
                start_date = today if not mark_today_missed else tomorrow

            # Respect due_date if set
            if due is not None:
                if due < today:
                    # Due date already passed; spread over next 3 days to catch up ASAP
                    end_date = today + timedelta(days=2)
                    start_date = today
                elif due == today:
                    start_date = today
                    end_date = today
                else:
                    # Prefer finishing on or before due_date (ideally day before if room)
                    if start_date > due:
                        start_date = due
                    max_window_end = start_date + timedelta(days=spread - 1)
                    end_date = min(due, max_window_end)
            else:
                end_date = start_date + timedelta(days=spread - 1)

            if end_date < start_date:
                end_date = start_date

            num_days = (end_date - start_date).days + 1
            candidate_dates = [
                (start_date + timedelta(days=offset)).isoformat()
                for offset in range(num_days)
            ]

            # Pick the date with lowest current task load; rotate slightly on ties to spread evenly
            chosen_date = min(
                candidate_dates,
                key=lambda d: (daily_load[d], candidate_dates.index(d)),
            )

            # On tie with 0 load across multiple days, ensure consecutive missed tasks spread out
            min_load = daily_load[chosen_date]
            tied = [d for d in candidate_dates if daily_load[d] == min_load]
            if len(tied) > 1:
                chosen_date = tied[idx % len(tied)]

            daily_load[chosen_date] += 1
            new_count = int(task.get("rescheduled_count", 0)) + 1

            conn.execute(
                """
                UPDATE tasks
                SET scheduled_date = ?,
                    status = 'pending',
                    rescheduled_count = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (chosen_date, new_count, now_iso, task["id"]),
            )

            plan.append(
                {
                    "task_id": task["id"],
                    "title": task["title"],
                    "subject": task["subject"],
                    "priority": task["priority"],
                    "old_date": old_sched,
                    "new_date": chosen_date,
                    "due_date": task.get("due_date"),
                    "rescheduled_count": new_count,
                }
            )
        conn.commit()

    summary_lines = [
        f"Rescheduled **{len(plan)}** task(s) gently across your upcoming days without overloading any single day! 🐷💖"
    ]
    return {
        "rescheduled_count": len(plan),
        "plan": plan,
        "daily_load": dict(sorted(daily_load.items())),
        "message": summary_lines[0],
    }
