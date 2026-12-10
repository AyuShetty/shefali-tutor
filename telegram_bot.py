"""Telegram Bot for Shefali's 3rd Year MBBS AI Study Partner.

Shares the exact same SQLite database (`shefali_tutor.db`), `app.tutor`, and `app.scheduler`
as the FastAPI web app so Telegram and Web UI stay seamlessly synchronized.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from typing import Any

import httpx

from app.db import add_feedback, init_db, list_tasks, load_env_file, update_task
from app.notifications import send_feedback_whatsapp_alert
from app.scheduler import auto_reschedule_missed
from app.tutor import chat as tutor_chat
from app.tutor import generate_flashcards

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("shefali_telegram_bot")

TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}/{method}"
MAX_MSG_LEN = 3900
KNOWN_SUBJECTS = ("FMT", "PSM", "ENT", "Ophthalmology", "NEET PG")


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


def _tg_call(client: httpx.Client, token: str, method: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = TELEGRAM_API_BASE.format(token=token, method=method)
    resp = client.post(url, json=payload, timeout=40.0)
    data = resp.json()
    if not data.get("ok"):
        logger.warning("Telegram API %s error: %s", method, data)
    return data


def send_text(client: httpx.Client, token: str, chat_id: int, text: str) -> None:
    """Send text to Telegram, falling back to plain text if Markdown fails."""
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
            _tg_call(
                client,
                token,
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": chunk,
                    "disable_web_page_preview": True,
                },
            )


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


def handle_message(client: httpx.Client, token: str, msg: dict[str, Any]) -> None:
    """Route incoming Telegram commands and study chat messages."""
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    if not text:
        return

    allowed_raw = os.getenv("TELEGRAM_ALLOWED_USER_IDS", "").strip()
    if allowed_raw:
        allowed_ids = {x.strip() for x in allowed_raw.split(",") if x.strip()}
        sender_id = str(msg.get("from", {}).get("id", ""))
        if sender_id not in allowed_ids and str(chat_id) not in allowed_ids:
            send_text(client, token, chat_id, "Sorry! This private MBBS study den belongs to Shefali 🐷💖")
            return

    public_url = os.getenv("APP_PUBLIC_URL", "https://shefali.ayushetty.me")
    lower = text.lower()

    if lower.startswith("/start") or lower.startswith("/help"):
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
            "• `/missed` — 🐷 Auto-reschedule today's/missed tasks evenly\n"
            "• `/tasks` — 📋 View your pending checklist\n"
            "• `/done <id>` — ✅ Mark a task completed\n"
            "• `/feedback <message>` — 🐛 Report an issue or send feedback"
        )
        send_text(client, token, chat_id, welcome)
        return

    if lower.startswith("/missed"):
        _tg_call(client, token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
        res = auto_reschedule_missed(mark_today_missed=True, include_overdue=True)
        if res["rescheduled_count"] == 0:
            send_text(client, token, chat_id, res["message"])
            return
        lines = [f"🐷💖 **Auto-Rescheduled {res['rescheduled_count']} task(s) for you, Shefali!**\n"]
        for item in res["plan"]:
            due_part = f" (due {item['due_date']})" if item.get("due_date") else ""
            lines.append(
                f"• **[{item['subject']}]** {item['title']}\n  `{item['old_date']}` → **{item['new_date']}**{due_part}"
            )
        lines.append("\nNo stress, breathe easy and check your Web Den anytime! 🐱✨")
        send_text(client, token, chat_id, "\n".join(lines))
        return

    if lower.startswith("/tasks"):
        tasks = list_tasks()
        active = [t for t in tasks if t["status"] in ("pending", "missed")]
        if not active:
            send_text(client, token, chat_id, "Zero pending tasks! Go celebrate with some treats 🐷💖🐱")
            return
        lines = ["📋 **Shefali's Active Study Checklist:**\n"]
        for t in active[:15]:
            badge = "⚠️ MISSED" if t["status"] == "missed" else f"📅 {t['scheduled_date']}"
            lines.append(f"• `#{t['id']}` **[{t['subject']}]** {t['title']} ({badge})")
        lines.append("\nReply `/done <id>` to tick one off or `/missed` to rebalance!")
        send_text(client, token, chat_id, "\n".join(lines))
        return

    if lower.startswith("/done"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip().isdigit():
            send_text(client, token, chat_id, "Usage: `/done <task_id>` (check IDs with `/tasks`)")
            return
        task_id = int(parts[1].strip())
        updated = update_task(task_id, {"status": "done"})
        if not updated:
            send_text(client, token, chat_id, f"Couldn't find task `#{task_id}` 🐱")
        else:
            send_text(client, token, chat_id, f"✅ Yayy! Marked **[{updated['subject']}] {updated['title']}** as DONE! 🐷💖")
        return

    if lower.startswith("/feedback"):
        parts = text.split(maxsplit=1)
        fb_msg = parts[1].strip() if len(parts) > 1 else ""
        if not fb_msg:
            send_text(
                client,
                token,
                chat_id,
                "Usage: `/feedback <your message or bug report>` 🐛\nExample: `/feedback Flashcard flip button got stuck on mobile`",
            )
            return
        item = add_feedback(message=fb_msg, source="telegram")
        send_feedback_whatsapp_alert(item)
        send_text(
            client,
            token,
            chat_id,
            f"🐛 Feedback saved (`#{item['id']}`)! Ayush has been pinged on WhatsApp 💖",
        )
        return

    if lower.startswith("/flashcard"):
        arg = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        if not arg:
            send_text(client, token, chat_id, "Usage: `/flashcard ENT | Otosclerosis` or `/flashcard Glaucoma` 🃏")
            return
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
        send_text(client, token, chat_id, "\n".join(lines))
        return

    # Mode-specific commands or normal chat
    forced_mode: str | None = None
    query = text
    for prefix, mname in (("/crisis", "crisis"), ("/simplify", "simplify"), ("/clinical", "clinical")):
        if lower.startswith(prefix):
            forced_mode = mname
            parts = text.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                send_text(
                    client,
                    token,
                    chat_id,
                    f"Tell me the topic for **{mname.title()} Mode**! Example: `{prefix} Hanging vs Strangulation` 🐷💖",
                )
                return
            query = parts[1].strip()
            break

    _tg_call(client, token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
    result = tutor_chat(message=query, mode=forced_mode, source="telegram")
    mode_tag = result["detected_mode"].upper()
    reply = result["reply"]
    if forced_mode or result["detected_mode"] != "normal":
        reply = f"[{mode_tag} MODE]\n\n{reply}"
    send_text(client, token, chat_id, reply)


def run_polling() -> None:
    """Start long-polling loop against Telegram Bot API."""
    load_env_file()
    init_db()

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        logger.error("TELEGRAM_BOT_TOKEN is not set. Add it to .env and retry.")
        sys.exit(1)

    logger.info("Starting Shefali's OinkyMD Telegram Bot polling loop...")
    offset: int | None = None

    with httpx.Client(timeout=45.0) as client:
        # Verify bot identity
        me = _tg_call(client, token, "getMe", {})
        if me.get("ok"):
            bot_user = me["result"].get("username", "unknown")
            logger.info("Connected as @%s", bot_user)

        while True:
            try:
                payload: dict[str, Any] = {"timeout": 30, "allowed_updates": ["message"]}
                if offset is not None:
                    payload["offset"] = offset
                url = TELEGRAM_API_BASE.format(token=token, method="getUpdates")
                resp = client.post(url, json=payload, timeout=40.0)
                data = resp.json()
                if not data.get("ok"):
                    logger.warning("getUpdates returned not ok: %s", data)
                    time.sleep(3)
                    continue

                for update in data.get("result", []):
                    offset = update["update_id"] + 1
                    if "message" in update:
                        try:
                            handle_message(client, token, update["message"])
                        except Exception as exc:
                            logger.exception("Error handling update %s: %s", update["update_id"], exc)
            except (httpx.RequestError, httpx.TimeoutException) as exc:
                logger.warning("Telegram polling network hiccup: %s", exc)
                time.sleep(4)
            except KeyboardInterrupt:
                logger.info("Telegram bot stopped by user.")
                break
            except Exception as exc:
                logger.exception("Unexpected polling error: %s", exc)
                time.sleep(5)


if __name__ == "__main__":
    run_polling()
