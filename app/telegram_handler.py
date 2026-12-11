"""Shared Telegram command, photo, and study-chat handler for polling & webhook modes."""

from __future__ import annotations

import base64
from datetime import date
import logging
import os
from typing import Any

import httpx

from app.db import (
    add_feedback,
    add_message,
    create_task,
    delete_task,
    get_meta,
    get_schedule_config,
    list_tasks,
    save_schedule_config,
    set_meta,
    update_task,
)
from app.notifications import send_feedback_whatsapp_alert
from app.scheduler import auto_reschedule_missed
from app.tutor import chat as tutor_chat
from app.tutor import generate_flashcards, generate_practice

logger = logging.getLogger("shefali_telegram_bot")

TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}/{method}"
TELEGRAM_FILE_BASE = "https://api.telegram.org/file/bot{token}/{file_path}"
DEFAULT_PUBLIC_URL = "https://oinkymd.ayushetty.me"
MAX_MSG_LEN = 3900
KNOWN_SUBJECTS = ("FMT", "PSM", "ENT", "Ophthalmology", "NEET PG")
VALID_TASK_SUBJECTS = ("FMT", "PSM", "ENT", "Ophthalmology", "NEET PG", "Posting", "Other")

_EXT_MIME_MAP = {
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


def _split_chunks(text: str, limit: int = MAX_MSG_LEN) -> list[str]:
    """Split long replies cleanly on paragraph/line boundaries."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind("\n\n", 0, limit)
        if split_at == -1:
            split_at = remaining.rfind("\n", 0, limit)
        if split_at == -1:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _tg_call(
    client: httpx.Client,
    token: str,
    method: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Invoke a Telegram Bot API method safely, returning parsed JSON or error dict."""
    if not token:
        return {"ok": False, "error": "missing_token"}
    url = TELEGRAM_API_BASE.format(token=token, method=method)
    try:
        resp = client.post(url, json=payload, timeout=40.0)
        data = resp.json()
    except Exception as exc:
        logger.warning("Telegram API %s request error: %s", method, exc)
        return {"ok": False, "error": str(exc)}
    if not data.get("ok"):
        logger.warning("Telegram API %s error: %s", method, data)
    return data


def send_text(client: httpx.Client, token: str, chat_id: int | str, text: str) -> bool:
    """Send text to Telegram, falling back to plain text if Markdown fails."""
    if not token:
        logger.info("Skipping Telegram sendMessage (TELEGRAM_BOT_TOKEN not set)")
        return False

    all_ok = True
    for chunk in _split_chunks(text):
        res = _tg_call(
            client,
            token,
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": "Markdown",
                "disable_web_page_preview": True,
            },
        )
        if not res.get("ok"):
            res = _tg_call(
                client,
                token,
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": chunk,
                    "disable_web_page_preview": True,
                },
            )
            if not res.get("ok"):
                all_ok = False
    return all_ok


def _infer_subject(text: str) -> str:
    upper = text.upper()
    for subj in KNOWN_SUBJECTS:
        if subj.upper() in upper:
            return subj
    if "OPHTHAL" in upper or "GLAUCOMA" in upper or "CATARACT" in upper:
        return "Ophthalmology"
    if "EAR" in upper or "NOSE" in upper or "THROAT" in upper or "CSOM" in upper:
        return "ENT"
    if "FORENSIC" in upper or "TOXIC" in upper or "AUTOPSY" in upper:
        return "FMT"
    if "EPIDEMIOL" in upper or "PARK" in upper or "SURYAKANTHA" in upper or "IMMUN" in upper:
        return "PSM"
    return "Other"


def _normalize_task_subject(raw: str, fallback_text: str = "") -> str:
    cleaned = raw.strip()
    if cleaned:
        lower = cleaned.lower()
        for subj in VALID_TASK_SUBJECTS:
            if subj.lower() == lower:
                return subj
        inferred = _infer_subject(cleaned)
        if inferred != "Other":
            return inferred
        if "POSTING" in cleaned.upper() or "WARD" in cleaned.upper() or "OPD" in cleaned.upper():
            return "Posting"
    return _infer_subject(fallback_text) if fallback_text else "Other"


def _normalize_practice_subject(raw: str, fallback_text: str = "") -> str:
    cleaned = raw.strip()
    if cleaned:
        lower = cleaned.lower()
        for subj in KNOWN_SUBJECTS:
            if subj.lower() == lower:
                return subj
        inferred = _infer_subject(cleaned)
        if inferred != "Other":
            return inferred
        return cleaned
    return _infer_subject(fallback_text) if fallback_text else "Other"


def _format_practice_output(subject: str, topic: str, data: dict[str, Any]) -> tuple[str, str]:
    """Format RGUHS uni-pattern + NEET PG MCQs for Telegram and build a concise web-chat summary."""
    uni_questions = data.get("uni_questions") or []
    mcqs = data.get("mcqs") or []

    tg_lines = [f"📝 **Practice Set: {subject} — {topic}**\n"]
    summary_lines = [f"📝 **Practiced via Telegram: {subject} — {topic}**"]

    if uni_questions:
        tg_lines.append("🎓 **RGUHS University Pattern:**")
        summary_lines.append(f"• **RGUHS Uni Questions ({len(uni_questions)}):**")
        for idx, q in enumerate(uni_questions, start=1):
            marks = q.get("marks")
            qtype = q.get("type") or "Question"
            label = f"{marks}M — {qtype}" if marks else qtype
            question_text = q.get("question", "")
            tg_lines.append(f"\n**Q{idx} ({label}):** {question_text}")
            key_points = q.get("key_points") or []
            if key_points:
                tg_lines.append("*Rubric / Key Points:*")
                for pt in key_points:
                    tg_lines.append(f"  • {pt}")
            if q.get("textbook_ref"):
                tg_lines.append(f"📚 *Ref:* {q['textbook_ref']}")

            marks_prefix = f"{marks}M: " if marks else ""
            summary_lines.append(f"  {idx}. {marks_prefix}{question_text}")

    if mcqs:
        tg_lines.append("\n🧠 **NEET PG / NEXT Clinical MCQs:**")
        summary_lines.append(f"• **NEET PG MCQs ({len(mcqs)}):**")
        for idx, m in enumerate(mcqs, start=1):
            tg_lines.append(f"\n**MCQ {idx}:** {m.get('question', '')}")
            options = m.get("options") or []
            for opt_idx, opt in enumerate(options):
                tg_lines.append(f"  {chr(65 + opt_idx)}) {opt}")

            c_idx = m.get("correct_index")
            ans_tag = (
                f" [Ans: {chr(65 + c_idx)}]"
                if isinstance(c_idx, int) and 0 <= c_idx < len(options)
                else ""
            )
            summary_lines.append(f"  {idx}. {m.get('question', '')}{ans_tag}")

        tg_lines.append("\n🔑 **Answer Key & Explanations:**")
        for idx, m in enumerate(mcqs, start=1):
            options = m.get("options") or []
            c_idx = m.get("correct_index")
            if isinstance(c_idx, int) and 0 <= c_idx < len(options):
                ans_text = f"{chr(65 + c_idx)}) {options[c_idx]}"
            else:
                ans_text = "See explanation"
            tg_lines.append(f"**MCQ {idx}:** {ans_text}")
            if m.get("explanation"):
                tg_lines.append(f"💡 {m['explanation']}")
            if m.get("textbook_ref"):
                tg_lines.append(f"📚 *Ref:* {m['textbook_ref']}")

    tg_lines.append("\nSynced summary to your Web Den chat! 💖")
    return "\n".join(tg_lines), "\n".join(summary_lines)


def _format_schedule_output(cfg: dict[str, Any]) -> str:
    """Format current schedule, internal date, postings, and textbooks for Telegram."""
    lines = [
        "📅 **Shefali's Study Schedule & Books**\n",
        f"🏥 **College:** {cfg.get('college', '')} ({cfg.get('year', '')})",
        f"⏰ **Timings:** {cfg.get('college_timings', '')}",
        f"🩺 **Current Posting:** {cfg.get('current_posting', '')}",
        f"📝 **Next Internal Exam:** {cfg.get('next_internal_date') or 'Not set yet'}",
        f"🎯 **Daily Study Goal:** {cfg.get('daily_study_goal_hours', 3.5)} hrs",
    ]
    postings = cfg.get("postings_schedule") or []
    if postings:
        lines.append("\n**Postings Rotation:**")
        for p in postings:
            dept = p.get("department", "")
            timings = p.get("timings", "")
            notes = p.get("notes", "")
            note_part = f" — {notes}" if notes else ""
            lines.append(f"• **{dept}** ({timings}){note_part}")

    textbooks = cfg.get("textbooks") or {}
    if textbooks:
        lines.append("\n**Core Textbooks:**")
        for subj, book in textbooks.items():
            lines.append(f"• **{subj}:** {book}")

    if cfg.get("notes"):
        lines.append(f"\n📌 *Notes:* {cfg['notes']}")

    lines.append(
        "\nUpdate anytime:\n"
        "• `/schedule internal YYYY-MM-DD`\n"
        "• `/schedule posting <current posting>`\n"
        "• `/schedule timings <college timings>`"
    )
    return "\n".join(lines)


def _download_telegram_photo(
    client: httpx.Client,
    token: str,
    photos: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    """Download highest-resolution Telegram PhotoSize and return (mime_type, base64_data)."""
    if not token or not photos:
        return None, None
    file_id = photos[-1].get("file_id")
    if not file_id:
        return None, None

    meta = _tg_call(client, token, "getFile", {"file_id": file_id})
    file_path = (meta.get("result") or {}).get("file_path")
    if not meta.get("ok") or not file_path:
        return None, None

    file_url = TELEGRAM_FILE_BASE.format(token=token, file_path=file_path)
    try:
        resp = client.get(file_url, timeout=30.0)
        if resp.status_code != 200 or not resp.content:
            logger.warning("Failed to download Telegram photo %s: HTTP %s", file_path, resp.status_code)
            return None, None
    except Exception as exc:
        logger.warning("Error downloading Telegram photo %s: %s", file_path, exc)
        return None, None

    lower_path = file_path.lower()
    mime_type = "image/jpeg"
    for ext, mime in _EXT_MIME_MAP.items():
        if lower_path.endswith(ext):
            mime_type = mime
            break
    content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type.startswith("image/"):
        mime_type = content_type

    return mime_type, base64.b64encode(resp.content).decode("ascii")


def handle_message(client: httpx.Client, token: str, msg: dict[str, Any]) -> dict[str, Any]:
    """Route incoming Telegram commands, photos, and study chat messages."""
    chat_obj = msg.get("chat") or {}
    chat_id = chat_obj.get("id")
    if chat_id is None:
        return {"handled": False, "reason": "missing_chat_id"}

    text = (msg.get("text") or msg.get("caption") or "").strip()
    photos = msg.get("photo") if isinstance(msg.get("photo"), list) else []
    if not text and not photos:
        return {"handled": False, "reason": "empty_message"}

    allowed_raw = os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").strip()
    if allowed_raw:
        allowed_ids = {x.strip() for x in allowed_raw.split(",") if x.strip()}
        sender_id = str((msg.get("from") or {}).get("id", ""))
        if sender_id not in allowed_ids and str(chat_id) not in allowed_ids:
            sent = send_text(client, token, chat_id, "Sorry! This private MBBS study den belongs to Shefali 🐷💖")
            return {"handled": True, "action": "unauthorized", "sent": sent}

    public_url = os.getenv("APP_PUBLIC_URL", DEFAULT_PUBLIC_URL).strip() or DEFAULT_PUBLIC_URL
    lower = text.lower()
    cmd = lower.split(maxsplit=1)[0].split("@")[0]

    if cmd in ("/start", "/help"):
        welcome = (
            "Hii Shefali! 🐷💖🐱 I'm **OinkyMD**, your 3rd Year MBBS RGUHS (BGS Global) study partner!\n\n"
            "Everything you chat here is synced live with your Web Study Den:\n"
            f"🌸 {public_url}\n\n"
            "**Quick Commands:**\n"
            "• Just send any topic (e.g. *Hanging vs Strangulation*, *CSOM*, *Glaucoma*) for full RGUHS 10/5-marker + Viva notes!\n"
            "• `/crisis <topic>` — 🚨 Night-before-exam headings, mnemonics & flowcharts only\n"
            "• `/simplify <topic>` — 🧸 Analogy-first intuitive explanation\n"
            "• `/clinical <topic>` — 🩺 BGS Global OPD / ward posting case guide\n"
            "• `/flashcard <subject> | <topic>` — 🃏 Generate & save flashcards\n"
            "• `/practice <topic>` or `/practice <subject> | <topic>` — 📝 RGUHS 10/5M + NEET PG MCQs with key\n"
            "• `/schedule` or `/schedule internal <YYYY-MM-DD>` / `/schedule posting <text>` — 📅 View or update schedule & books\n"
            "• `/tasks` — 📋 View your pending checklist\n"
            "• `/add <title>` or `/add <subject> | <title> | <YYYY-MM-DD>` — ➕ Add a checklist task\n"
            "• `/edit <id> <new title>` — ✏️ Edit a task title\n"
            "• `/delete <id>` — 🗑️ Delete a task\n"
            "• `/done <id>` — ✅ Mark a task completed\n"
            "• `/missed` — 🐷 Auto-reschedule today's/missed tasks evenly\n"
            "• `/remind <preference>` — ⏰ Save how/when you want Telegram reminders\n"
            "• `/feedback <message>` — 🐛 Report an issue or send feedback"
        )
        sent = send_text(client, token, chat_id, welcome)
        return {"handled": True, "action": "start", "sent": sent}

    if cmd == "/missed":
        _tg_call(client, token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
        res = auto_reschedule_missed(mark_today_missed=True, include_overdue=True)
        if res["rescheduled_count"] == 0:
            sent = send_text(client, token, chat_id, res["message"])
            return {"handled": True, "action": "missed", "rescheduled_count": 0, "sent": sent}
        lines = [f"🐷💖 **Auto-Rescheduled {res['rescheduled_count']} task(s) for you, Shefali!**\n"]
        for item in res["plan"]:
            due_part = f" (due {item['due_date']})" if item.get("due_date") else ""
            lines.append(
                f"• **[{item['subject']}]** {item['title']}\n  `{item['old_date']}` → **{item['new_date']}**{due_part}"
            )
        lines.append("\nNo stress, breathe easy and check your Web Den anytime! 🐱✨")
        sent = send_text(client, token, chat_id, "\n".join(lines))
        return {"handled": True, "action": "missed", "rescheduled_count": res["rescheduled_count"], "sent": sent}

    if cmd == "/tasks":
        tasks = list_tasks()
        active = [t for t in tasks if t["status"] in ("pending", "missed")]
        if not active:
            sent = send_text(client, token, chat_id, "Zero pending tasks! Go celebrate with some treats 🐷💖🐱")
            return {"handled": True, "action": "tasks", "count": 0, "sent": sent}
        lines = ["📋 **Shefali's Active Study Checklist:**\n"]
        for t in active[:15]:
            badge = "⚠️ MISSED" if t["status"] == "missed" else f"📅 {t['scheduled_date']}"
            lines.append(f"• `#{t['id']}` **[{t['subject']}]** {t['title']} ({badge})")
        lines.append("\nReply `/add <title>`, `/done <id>`, `/edit <id> <new title>`, `/delete <id>`, or `/missed`!")
        sent = send_text(client, token, chat_id, "\n".join(lines))
        return {"handled": True, "action": "tasks", "count": len(active), "sent": sent}

    if cmd == "/add":
        arg = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        if not arg:
            sent = send_text(
                client,
                token,
                chat_id,
                "Usage: `/add <title>` or `/add <subject> | <title> | <YYYY-MM-DD>` ➕\n"
                "Example: `/add ENT | Revise CSOM | 2026-12-15`",
            )
            return {"handled": True, "action": "add", "created": False, "sent": sent}

        due_date: str | None = None
        if "|" in arg:
            segments = [p.strip() for p in arg.split("|")]
            subj_part = segments[0]
            title_part = segments[1] if len(segments) > 1 else ""
            due_part = segments[2] if len(segments) > 2 else ""
            if not title_part:
                sent = send_text(
                    client,
                    token,
                    chat_id,
                    "Please provide a task title after `|`! Example: `/add ENT | Revise CSOM | 2026-12-15`",
                )
                return {"handled": True, "action": "add", "created": False, "sent": sent}
            if due_part:
                try:
                    date.fromisoformat(due_part)
                    due_date = due_part
                except ValueError:
                    sent = send_text(
                        client,
                        token,
                        chat_id,
                        "Invalid date format! Use `YYYY-MM-DD`, e.g. `/add ENT | Revise CSOM | 2026-12-15`",
                    )
                    return {"handled": True, "action": "add", "created": False, "sent": sent}
            subject = _normalize_task_subject(subj_part, title_part)
        else:
            title_part = arg
            subject = _normalize_task_subject("", title_part)

        task = create_task({"title": title_part, "subject": subject, "due_date": due_date})
        due_str = f", due {task['due_date']}" if task.get("due_date") else ""
        sent = send_text(
            client,
            token,
            chat_id,
            f"➕ Added task `#{task['id']}`: **[{task['subject']}] {task['title']}** (📅 {task['scheduled_date']}{due_str}) 🐷💖",
        )
        return {"handled": True, "action": "add", "created": True, "task_id": task["id"], "task": task, "sent": sent}

    if cmd == "/edit":
        parts = text.split(maxsplit=2)
        raw_id = parts[1].strip().lstrip("#") if len(parts) > 1 else ""
        new_title = parts[2].strip() if len(parts) > 2 else ""
        if not raw_id.isdigit() or not new_title:
            sent = send_text(client, token, chat_id, "Usage: `/edit <task_id> <new title>` (check IDs with `/tasks`) ✏️")
            return {"handled": True, "action": "edit", "updated": False, "sent": sent}
        task_id = int(raw_id)
        updated = update_task(task_id, {"title": new_title})
        if not updated:
            sent = send_text(client, token, chat_id, f"Couldn't find task `#{task_id}` 🐱")
            return {"handled": True, "action": "edit", "task_id": task_id, "updated": False, "sent": sent}
        sent = send_text(client, token, chat_id, f"✏️ Updated task `#{updated['id']}`: **[{updated['subject']}] {updated['title']}** 🐷💖")
        return {"handled": True, "action": "edit", "task_id": task_id, "updated": True, "task": updated, "sent": sent}

    if cmd == "/delete":
        parts = text.split(maxsplit=1)
        raw_id = parts[1].strip().lstrip("#") if len(parts) > 1 else ""
        if not raw_id.isdigit():
            sent = send_text(client, token, chat_id, "Usage: `/delete <task_id>` (check IDs with `/tasks`) 🗑️")
            return {"handled": True, "action": "delete", "deleted": False, "sent": sent}
        task_id = int(raw_id)
        deleted = delete_task(task_id)
        if not deleted:
            sent = send_text(client, token, chat_id, f"Couldn't find task `#{task_id}` 🐱")
            return {"handled": True, "action": "delete", "task_id": task_id, "deleted": False, "sent": sent}
        sent = send_text(client, token, chat_id, f"🗑️ Deleted task `#{task_id}` from your checklist! 🐷💖")
        return {"handled": True, "action": "delete", "task_id": task_id, "deleted": True, "sent": sent}

    if cmd == "/done":
        parts = text.split(maxsplit=1)
        raw_id = parts[1].strip().lstrip("#") if len(parts) > 1 else ""
        if not raw_id.isdigit():
            sent = send_text(client, token, chat_id, "Usage: `/done <task_id>` (check IDs with `/tasks`)")
            return {"handled": True, "action": "done", "updated": False, "sent": sent}
        task_id = int(raw_id)
        updated = update_task(task_id, {"status": "done"})
        if not updated:
            sent = send_text(client, token, chat_id, f"Couldn't find task `#{task_id}` 🐱")
            return {"handled": True, "action": "done", "task_id": task_id, "updated": False, "sent": sent}
        sent = send_text(client, token, chat_id, f"✅ Yayy! Marked **[{updated['subject']}] {updated['title']}** as DONE! 🐷💖")
        return {"handled": True, "action": "done", "task_id": task_id, "updated": True, "sent": sent}

    if lower.startswith("/feedback"):
        parts = text.split(maxsplit=1)
        fb_msg = parts[1].strip() if len(parts) > 1 else ""
        if not fb_msg:
            sent = send_text(
                client,
                token,
                chat_id,
                "Usage: `/feedback <your message or bug report>` 🐛\nExample: `/feedback Flashcard flip button got stuck on mobile`",
            )
            return {"handled": True, "action": "feedback", "saved": False, "sent": sent}
        item = add_feedback(message=fb_msg, source="telegram")
        send_feedback_whatsapp_alert(item)
        sent = send_text(
            client,
            token,
            chat_id,
            f"🐛 Feedback saved (`#{item['id']}`)! Ayush has been pinged on WhatsApp 💖",
        )
        return {"handled": True, "action": "feedback", "saved": True, "feedback_id": item["id"], "sent": sent}

    if cmd == "/remind":
        parts = text.split(maxsplit=1)
        pref = parts[1].strip() if len(parts) > 1 else ""
        if not pref:
            current_pref = get_meta("reminder_preference")
            current_line = f"\n\nCurrent saved preference: `{current_pref}`" if current_pref else ""
            sent = send_text(
                client,
                token,
                chat_id,
                "Usage: `/remind <how and when you want reminders>` ⏰\n"
                "Examples:\n"
                "• `/remind 8am morning checklist and 30 mins before postings`\n"
                "• `/remind 8pm nightly review + alerts before internals`"
                f"{current_line}",
            )
            return {"handled": True, "action": "remind", "saved": False, "preference": current_pref, "sent": sent}
        set_meta("reminder_preference", pref)
        sent = send_text(
            client,
            token,
            chat_id,
            f"⏰ Got it, saved your reminder preference: **{pref}**\n"
            "Synced with your study den so Ayush can tune your @oinkymd_shefali_bot reminders 💖",
        )
        return {"handled": True, "action": "remind", "saved": True, "preference": pref, "sent": sent}

    if lower.startswith("/flashcard"):
        arg = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        if not arg:
            sent = send_text(client, token, chat_id, "Usage: `/flashcard ENT | Otosclerosis` or `/flashcard Glaucoma` 🃏")
            return {"handled": True, "action": "flashcard", "count": 0, "sent": sent}
        if "|" in arg:
            subj_part, topic_part = [p.strip() for p in arg.split("|", 1)]
            subject = subj_part or _infer_subject(topic_part)
            topic = topic_part or arg
        else:
            subject = _infer_subject(arg)
            topic = arg

        _tg_call(client, token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
        res = generate_flashcards(subject=subject, topic=topic, count=3)
        cards = res.get("cards", [])
        lines = [f"🃏 **Saved {len(cards)} Flashcard(s) for {subject} — {topic}**\n"]
        for idx, card in enumerate(cards, start=1):
            lines.append(
                f"**Card {idx}:** {card['front']}\n"
                f"💡 *Answer:* {card['back']}\n"
                f"📚 *Ref:* {card.get('textbook_ref', '')}\n"
            )
        lines.append("Synced to your Web Den Flashcards tab! 💖")
        sent = send_text(client, token, chat_id, "\n".join(lines))
        return {"handled": True, "action": "flashcard", "count": len(cards), "sent": sent}

    if cmd == "/practice":
        arg = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        if not arg:
            sent = send_text(
                client,
                token,
                chat_id,
                "Usage: `/practice <topic>` or `/practice <subject> | <topic>` 📝\n"
                "Example: `/practice FMT | Hanging` or `/practice Glaucoma`",
            )
            return {"handled": True, "action": "practice", "generated": False, "sent": sent}

        if "|" in arg:
            subj_part, topic_part = [p.strip() for p in arg.split("|", 1)]
            if not topic_part:
                sent = send_text(
                    client,
                    token,
                    chat_id,
                    "Please include a topic after `|`! Example: `/practice FMT | Hanging` 📝",
                )
                return {"handled": True, "action": "practice", "generated": False, "sent": sent}
            subject = _normalize_practice_subject(subj_part, topic_part)
            topic = topic_part
        else:
            subject = _infer_subject(arg)
            topic = arg

        _tg_call(client, token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
        res = generate_practice(subject=subject, topic=topic)
        reply_text, summary_text = _format_practice_output(subject, topic, res)
        subj_val = "" if subject == "Other" else subject
        user_msg = add_message(
            role="user",
            content=text,
            source="telegram",
            mode="normal",
            subject=subj_val,
        )
        assistant_msg = add_message(
            role="assistant",
            content=summary_text,
            source="telegram",
            mode="normal",
            subject=subj_val,
        )
        sent = send_text(client, token, chat_id, reply_text)
        return {
            "handled": True,
            "action": "practice",
            "generated": True,
            "subject": subject,
            "topic": topic,
            "uni_count": len(res.get("uni_questions") or []),
            "mcq_count": len(res.get("mcqs") or []),
            "user_message_id": user_msg["id"],
            "assistant_message_id": assistant_msg["id"],
            "sent": sent,
        }

    if cmd == "/schedule":
        arg = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        if not arg:
            cfg = get_schedule_config()
            sent = send_text(client, token, chat_id, _format_schedule_output(cfg))
            return {"handled": True, "action": "schedule", "updated": False, "settings": cfg, "sent": sent}

        sub_parts = arg.split(maxsplit=1)
        sub_cmd = sub_parts[0].lower()
        sub_val = sub_parts[1].strip() if len(sub_parts) > 1 else ""

        if sub_cmd == "internal":
            if not sub_val:
                sent = send_text(
                    client,
                    token,
                    chat_id,
                    "Usage: `/schedule internal <YYYY-MM-DD>` 📅\nExample: `/schedule internal 2026-12-20`",
                )
                return {"handled": True, "action": "schedule", "updated": False, "sent": sent}
            try:
                date.fromisoformat(sub_val)
            except ValueError:
                sent = send_text(
                    client,
                    token,
                    chat_id,
                    "Invalid date format! Use `YYYY-MM-DD`, e.g. `/schedule internal 2026-12-20`",
                )
                return {"handled": True, "action": "schedule", "updated": False, "sent": sent}
            updated = save_schedule_config({"next_internal_date": sub_val})
            sent = send_text(
                client,
                token,
                chat_id,
                f"📅 Updated **Next Internal Exam** date to `{updated['next_internal_date']}`!\n"
                "Synced with your Web Den **My Schedule & Books** tab 💖",
            )
            return {
                "handled": True,
                "action": "schedule",
                "updated": True,
                "field": "next_internal_date",
                "settings": updated,
                "sent": sent,
            }

        if sub_cmd == "posting":
            if not sub_val:
                sent = send_text(
                    client,
                    token,
                    chat_id,
                    "Usage: `/schedule posting <current posting>` 🩺\nExample: `/schedule posting Ophthalmology OPD & Ward`",
                )
                return {"handled": True, "action": "schedule", "updated": False, "sent": sent}
            updated = save_schedule_config({"current_posting": sub_val})
            sent = send_text(
                client,
                token,
                chat_id,
                f"🩺 Updated **Current Posting** to **{updated['current_posting']}**!\n"
                "Synced with your Web Den **My Schedule & Books** tab 💖",
            )
            return {
                "handled": True,
                "action": "schedule",
                "updated": True,
                "field": "current_posting",
                "settings": updated,
                "sent": sent,
            }

        if sub_cmd == "timings":
            if not sub_val:
                sent = send_text(
                    client,
                    token,
                    chat_id,
                    "Usage: `/schedule timings <college timings>` ⏰",
                )
                return {"handled": True, "action": "schedule", "updated": False, "sent": sent}
            updated = save_schedule_config({"college_timings": sub_val})
            sent = send_text(
                client,
                token,
                chat_id,
                f"⏰ Updated **College Timings** to **{updated['college_timings']}**!\n"
                "Synced with your Web Den **My Schedule & Books** tab 💖",
            )
            return {
                "handled": True,
                "action": "schedule",
                "updated": True,
                "field": "college_timings",
                "settings": updated,
                "sent": sent,
            }

        sent = send_text(
            client,
            token,
            chat_id,
            "Usage:\n"
            "• `/schedule` — View current timings, internal date, postings & books\n"
            "• `/schedule internal <YYYY-MM-DD>` — Set next internal exam date\n"
            "• `/schedule posting <text>` — Update current clinical posting\n"
            "• `/schedule timings <text>` — Update college timings",
        )
        return {"handled": True, "action": "schedule", "updated": False, "sent": sent}

    # Mode-specific commands or normal study chat (with optional photo)
    forced_mode: str | None = None
    query = text
    for prefix, mname in (("/crisis", "crisis"), ("/simplify", "simplify"), ("/clinical", "clinical")):
        if lower.startswith(prefix):
            forced_mode = mname
            parts = text.split(maxsplit=1)
            if (len(parts) < 2 or not parts[1].strip()) and not photos:
                sent = send_text(
                    client,
                    token,
                    chat_id,
                    f"Tell me the topic for **{mname.title()} Mode**! Example: `{prefix} Hanging vs Strangulation` 🐷💖",
                )
                return {"handled": True, "action": "chat_prompt_needed", "mode": mname, "sent": sent}
            query = parts[1].strip() if len(parts) > 1 else ""
            break

    image_mime: str | None = None
    image_base64: str | None = None
    if photos:
        image_mime, image_base64 = _download_telegram_photo(client, token, photos)
        if not query:
            query = "[Photo uploaded via Telegram]"

    _tg_call(client, token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
    result = tutor_chat(
        message=query,
        mode=forced_mode,
        source="telegram",
        image_base64=image_base64,
        image_mime=image_mime,
    )
    mode_tag = result["detected_mode"].upper()
    reply = result["reply"]
    if forced_mode or result["detected_mode"] != "normal":
        reply = f"[{mode_tag} MODE]\n\n{reply}"
    sent = send_text(client, token, chat_id, reply)
    return {
        "handled": True,
        "action": "chat",
        "mode": result["detected_mode"],
        "has_photo": bool(photos),
        "photo_attached": bool(image_base64),
        "user_message_id": result["user_message"]["id"],
        "assistant_message_id": result["assistant_message"]["id"],
        "sent": sent,
    }
