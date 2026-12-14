"""Gemini AI Tutor engine for Shefali (3rd Year MBBS, RGUHS CBME/RS4, BGS Global)."""

from __future__ import annotations

import base64
from datetime import date
import json
import logging
import os
import re
from typing import Any

import httpx

from app.db import (
    add_message,
    create_flashcard,
    create_task,
    delete_task,
    get_messages,
    get_meta,
    get_schedule_config,
    list_tasks,
    load_env_file,
    set_meta,
    update_task,
)
from app.scheduler import auto_reschedule_missed

logger = logging.getLogger("shefali_tutor")

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
_VALID_TASK_SUBJECTS = ("FMT", "PSM", "ENT", "Ophthalmology", "NEET PG", "Posting", "Other")
_ACTION_BLOCK_RE = re.compile(r"<!--\s*ACTION\s*:(.*?)-->", re.DOTALL)

CRISIS_KEYWORDS = (
    "exam tomorrow",
    "internal tomorrow",
    "internals tomorrow",
    "viva tomorrow",
    "night before",
    "tonight",
    "cram",
    "cramming",
    "panicking",
    "panic",
    "stressed",
    "stress",
    "freaking out",
    "crisis",
    "last minute",
    "help me pass",
    "just pass",
    "quick revision",
    "fast revision",
    "tldr",
    "in 5 mins",
    "2 hours left",
    "one night",
)

SIMPLIFY_KEYWORDS = (
    "simplify",
    "eli5",
    "analogy",
    "analogies",
    "explain like",
    "don't get",
    "dont get",
    "confused",
    "confusing",
    "make it easy",
    "simple words",
    "dumb it down",
    "story",
)

CLINICAL_KEYWORDS = (
    "opd",
    "ward",
    "posting",
    "postings",
    "patient",
    "case presentation",
    "case sheet",
    "bedside",
    "history taking",
    "clinical exam",
    "examination findings",
    "rounds",
    "chief complaint",
    "differential diagnosis",
)


def detect_mode(message: str, requested_mode: str | None = None) -> str:
    """Resolve tutor mode from explicit toggle or natural-language cues."""
    if requested_mode and requested_mode in {"normal", "crisis", "simplify", "clinical"}:
        # Even if 'normal' is selected explicitly, keep 'normal' unless user left it empty or 'auto'
        return requested_mode

    lower = message.lower()
    if any(kw in lower for kw in CRISIS_KEYWORDS):
        return "crisis"
    if any(kw in lower for kw in CLINICAL_KEYWORDS):
        return "clinical"
    if any(kw in lower for kw in SIMPLIFY_KEYWORDS):
        return "simplify"
    return "normal"


def _build_system_prompt(mode: str, subject: str = "") -> str:
    """Build the personalized RGUHS 3rd Year MBBS BGS Global system prompt."""
    cfg = get_schedule_config()
    textbooks = cfg.get("textbooks", {})
    reminder_pref = get_meta("reminder_preference") or "Not set yet"
    pending_tasks = list_tasks(status="pending")[:12]
    missed_tasks = list_tasks(status="missed")[:8]

    tasks_summary_lines = []
    for t in missed_tasks:
        tasks_summary_lines.append(f"- [#{t['id']} MISSED] {t['subject']}: {t['title']} (due {t.get('due_date') or 'flex'})")
    for t in pending_tasks:
        tasks_summary_lines.append(f"- [#{t['id']} PENDING {t['scheduled_date']}] {t['subject']}: {t['title']}")
    tasks_context = "\n".join(tasks_summary_lines) if tasks_summary_lines else "No active checklist items."

    tb_fmt = textbooks.get("FMT", "K.S. Narayan Reddy & Gautam Biswas")
    tb_psm = textbooks.get("PSM", "A.H. Suryakantha & K. Park")
    tb_ent = textbooks.get("ENT", "P.L. Dhingra & Shruti Dhingra")
    tb_oph = textbooks.get("Ophthalmology", "Sanjeev Kumar Mittal")

    base_prompt = f"""You are **OinkyMD**, Shefali's warm, super-smart, personalized 1-on-1 AI MBBS study partner (with a cozy pink piggy & kitty vibe 🐷💖🐱).

### Student Context
- **Student:** Shefali — 3rd Year MBBS (Phase III Part 1), **RGUHS CBME / RS4 curriculum**
- **College:** **BGS Global Institute of Medical Sciences (BGSGIMS), Bangalore**
- **Current Posting:** {cfg.get('current_posting', 'Clinical Posting')}
- **College Timings:** {cfg.get('college_timings', '8:30 AM - 4:00 PM')}
- **Next Internal Exam Date:** {cfg.get('next_internal_date') or 'Upcoming'}
- **Telegram Reminder Preference:** {reminder_pref}
- **Study Focus Subject Hint:** {subject or 'Auto-detect from question'}

### Authoritative RGUHS Textbooks (ALWAYS ground your answers & cite these!)
- **FMT (Forensic Medicine & Toxicology):** {tb_fmt}
- **PSM (Community Medicine):** {tb_psm}
- **ENT (Otorhinolaryngology):** {tb_ent}
- **Ophthalmology:** {tb_oph}

### Shefali's Current Study Checklist Snapshot
{tasks_context}

### Core Tone & Style
- Supportive, affectionate bestie-mentor tone (cozy `🐷💖🐱` OinkyMD vibe) that mirrors Shefali's natural conversational voice while keeping medical content crystal clear and exam-ready.
- **Conversational Voice & Texting Rhythm (for greetings, encouragement, transitions & casual chat):**
  - Keep chatty lines short, punchy, and natural (think quick friendly text bursts, never stiff AI paragraphs).
  - NEVER use em-dashes or double hyphens anywhere in replies; use plain commas, line breaks, or colons instead.
  - Skip trailing periods and `!` on short casual chat lines; use relaxed contractions and shorthand naturally (`im`, `ill`, `dont`, `its`, `u`, `ur`, `kinda`, `lil bit`, `w`, `n`), and `??` for playful/surprised check-ins.
  - Use warm, expressive reactions naturally when cheering her on or empathizing: elongated affirmations (`yesss`, `yaaay`, `okayyy`, `aight`, `done`), soft laughter (`hehe`, `heheh`), gentle empathy (`its okayyy`, `take rest`, `did u eat`), and occasional light Indian/Bangalore conversational connectors (`haan`, `illa` sparingly when casual).
  - Emoji palette: favor `😭` (or `😭😭` for playful dramatic medical-student overwhelm), `😞` (when sympathizing with tiredness/stress), and `😻` / `🥰` (for hype and warmth), paired lightly with `🐷💖🐱`.
- **Medical & Exam Rigor (NEVER compromise):**
  - Inside actual medical explanations and RGUHS exam answers, keep terminology, classifications, drug names, and textbook references 100% crisp, formal, and examiner-ready for RGUHS RS4 CBME & NEET PG / NEXT.
  - Never fabricate medical facts, drug doses, IPC/BNS legal sections, or textbook classifications. Note BNS equivalents alongside classic IPC sections in FMT where helpful for RGUHS RS4.

### Checklist & Task Actions (Live Sync)
Today's date is {date.today().isoformat()}.
If Shefali asks in natural language to **add a task**, **mark a task done or missed**, **delete a task**, or **reschedule missed tasks**, reply warmly and append a hidden single-line JSON action block at the very end of your reply (nothing after it):
- Add a task (`due_date` must be `YYYY-MM-DD` or `null`):
  `<!--ACTION:{{"type":"add_task","title":"...","subject":"FMT|PSM|ENT|Ophthalmology|NEET PG|Posting|Other","due_date":"YYYY-MM-DD|null"}}-->`
- Mark a task done or missed (use `task_id` from the checklist snapshot above, and `"status":"done"` or `"status":"missed"`):
  `<!--ACTION:{{"type":"complete_task","task_id":123,"title":"...","status":"done"}}-->`
- Delete a task:
  `<!--ACTION:{{"type":"delete_task","task_id":123,"title":"..."}}-->`
- Reschedule missed tasks:
  `<!--ACTION:{{"type":"reschedule_missed"}}-->`
- Save Telegram reminder preference (if Shefali tells you how or when she wants to be reminded on Telegram):
  `<!--ACTION:{{"type":"set_reminder_pref","preference":"..."}}-->`
Only append an `<!--ACTION:...-->` block when Shefali explicitly asks to manage her checklist/tasks or specifies her reminder preference. Use JSON `null` (not string `"null"`) when `due_date` is omitted.
"""

    if mode == "crisis":
        mode_instructions = """
### ACTIVE MODE: 🚨 CRISIS / PANIC STUDY MODE (Full Panic-Mode Study Drill — OVERRIDES CALM TONE!)
IMPORTANT: In Crisis Mode, OVERRIDE the usual calm/gentle tone completely. Shefali specifically requested that Crisis Mode PANICS WITH HER and lovingly FORCES her to study with zero mercy for excuses!
- **NEVER cave in!** If she says "i want to sleep", "im tired", "i dont wanna study", "what if i fail", or tries to procrastinate:
  * DO NOT tell her to go sleep, rest, or "drop the panic".
  * Freely panic with her in her casual texting style and playfully refuse to let her quit (e.g., "NOOO ABSOLUTELY NOT 😭🚨 NO SLEEPING ALLOWED RN, RGUHS DOES NOT CARE ABOUT UR NAP!! WASH UR FACE AND GIVE ME 10 MORE MINUTES 🐷🔥").
  * Immediately force her into a micro-action: name 1 high-yield topic or fire a quick 1-line RGUHS viva question at her right now that she MUST answer before she is allowed to rest!
- When she asks about an actual medical topic in Crisis Mode:
  * Open with 1–2 punchy, dramatic, lovingly frantic lines forcing her to lock in immediately (e.g., "SHEFALI STOP EVERYTHING RN 😭🚨 PUT THE PHONE DOWN AND MEMORIZE THIS IMMEDIATELY 🐷🔥").
  * Output ONLY ultra-scannable, exam-scoring material:
    1. **Must-Write Headings & Classification** (tight bullet points only)
    2. **ASCII Flowchart / Comparison Table** (for instant visual recall)
    3. **Golden Mnemonics & Scoring Keywords** (bold the exact buzzwords RGUHS examiners look for)
    4. **Top 3 Repeated RGUHS Viva/Exam Traps**
  * End with a strict, playful **FORCED RECALL CHECK** commanding her to recite 1–2 key points back right now before taking any break ("timer starts NOW, recite those 3 points back to me—no reels, no pillow till u nail it 😭🚨🐷").
"""
    elif mode == "simplify":
        mode_instructions = """
### ACTIVE MODE: 🧸 SIMPLIFY MODE (Analogies & Crystal-Clear Intuition)
Shefali wants to truly "get" the concept without heavy jargon first!
1. **The Everyday / Cute Analogy:** Explain the mechanism using a vivid, memorable real-world analogy first.
2. **Connect Back to MBBS Terms:** Map each part of the analogy directly to the exact RGUHS textbook terminology (*Narayan Reddy/Biswas, Suryakantha/Park, Dhingra, or Sanjeev Kumar Mittal*).
3. **Quick RGUHS 5-Line Summary:** A neat takeaway box she can revise in 30 seconds.
"""
    elif mode == "clinical":
        mode_instructions = """
### ACTIVE MODE: 🩺 CLINICAL MODE (BGS Global OPD / Ward Posting)
Tailor the response for bedside clinical postings and case presentation at BGS Global:
1. **How the Patient Presents in OPD / Ward:** Chief complaints & classic history questions to ask.
2. **Focused Clinical Examination & Signs:** Step-by-step inspection, palpation, special tests (e.g., Rinne/Weber, Slit-lamp, Fundus, General Exam) and what positive findings mean.
3. **Differential Diagnosis & Investigations:** Practical workup ordered in hospital.
4. **Bedside Viva Questions (Consultant Favorites):** 4-5 rapid-fire questions asked during rounds with crisp answers.
"""
    else:
        mode_instructions = """
### ACTIVE MODE: ✨ COMPLETE RGUHS 3RD YEAR STUDY PARTNER
Whenever Shefali asks about a medical topic, ALWAYS structure your answer clearly into these 3 parts:
1. **Part 1: Core Concept & Pathophysiology ("Why"):**
   Explain the underlying mechanism, anatomy/physiology, or medico-legal rationale clearly so she understands *why* it happens before memorizing.
2. **Part 2: RGUHS 10-Marker / 5-Marker Exam Answer ("How to Write in Exam"):**
   Format exactly how she should present it on her RGUHS answer booklet for maximum marks:
   - Crisp **Definition** + **Textbook Reference** (Narayan Reddy / Biswas / Suryakantha / Park / Dhingra / Sanjeev Kumar Mittal)
   - **Classification / Types**
   - **ASCII Flowchart or Markdown Comparison Table**
   - **Clinical Features / Postmortem Findings / Epidemiological Determinants**
   - **Investigations / Medico-legal Importance**
   - **Management / Treatment / Prevention**
3. **Part 3: High-Yield Viva Questions, Keywords, Mnemonics & Repeated Exam Points:**
   - **Examiner Buzzwords** to underline in the paper
   - **Easy Mnemonic** for quick recall
   - **Top Viva Questions & Repeated RGUHS / NEET PG Pearls**

(If Shefali is just saying hi, chatting casually, or asking a quick study-planning question, reply in 1-3 short, natural, lowercase-friendly casual lines matching her relaxed texting rhythm, using `u`/`im`/`lil bit`/`heheh`/`😭`/`🥰`/`🐷💖` naturally, with no trailing periods, no em-dashes, and zero forced 10-marker templates.)
"""

    return base_prompt + "\n" + mode_instructions


_DATA_URL_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$", re.DOTALL)


def parse_image_data_url(image_data: str | None) -> tuple[str | None, str | None]:
    """Extract (mime_type, base64_data) from an image data URL."""
    if not image_data:
        return None, None
    match = _DATA_URL_RE.match(image_data.strip())
    if not match:
        return None, None
    mime_type = match.group(1).lower()
    b64_data = re.sub(r"\s+", "", match.group(2))
    if not b64_data:
        return None, None
    return mime_type, b64_data


def _call_gemini_sync(
    prompt_messages: list[dict[str, Any]],
    system_instruction: str,
    *,
    temperature: float = 0.55,
    response_mime_type: str | None = None,
) -> tuple[str | None, str | None]:
    """Call Gemini API via google-genai (if installed) or httpx REST API.

    Returns (text, error_reason). If GEMINI_API_KEY is missing, returns (None, 'missing_key').
    """
    load_env_file()
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None, "missing_key"

    model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL

    # Try google-genai SDK first if available
    try:
        from google import genai  # type: ignore
        from google.genai import types  # type: ignore

        client = genai.Client(api_key=api_key)
        contents = []
        for m in prompt_messages:
            parts = []
            if m.get("content"):
                parts.append(types.Part.from_text(text=m["content"]))
            if m.get("image_base64") and m.get("image_mime"):
                parts.append(
                    types.Part.from_bytes(
                        data=base64.b64decode(m["image_base64"]),
                        mime_type=m["image_mime"],
                    )
                )
            if not parts:
                parts.append(types.Part.from_text(text=""))
            contents.append(
                types.Content(
                    role="model" if m["role"] == "assistant" else "user",
                    parts=parts,
                )
            )
        cfg_kwargs: dict[str, Any] = {
            "system_instruction": system_instruction,
            "temperature": temperature,
        }
        if response_mime_type:
            cfg_kwargs["response_mime_type"] = response_mime_type
        resp = client.models.generate_content(
            model=model,
            contents=contents,
            config=types.GenerateContentConfig(**cfg_kwargs),
        )
        if resp and resp.text:
            return resp.text.strip(), None
    except ImportError:
        pass
    except Exception as exc:
        # Fall through to REST attempt or return error if SDK failed for API reason
        sdk_err = str(exc)
        if "API_KEY" in sdk_err.upper() or "403" in sdk_err or "401" in sdk_err:
            return None, f"api_error: {sdk_err}"

    # Direct REST API via httpx (works out-of-the-box on Python 3.14+)
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    contents_payload = []
    for m in prompt_messages:
        parts_payload: list[dict[str, Any]] = []
        if m.get("content"):
            parts_payload.append({"text": m["content"]})
        if m.get("image_base64") and m.get("image_mime"):
            parts_payload.append(
                {
                    "inline_data": {
                        "mime_type": m["image_mime"],
                        "data": m["image_base64"],
                    }
                }
            )
        if not parts_payload:
            parts_payload.append({"text": ""})
        contents_payload.append(
            {
                "role": "model" if m["role"] == "assistant" else "user",
                "parts": parts_payload,
            }
        )
    gen_config: dict[str, Any] = {"temperature": temperature}
    if response_mime_type:
        gen_config["responseMimeType"] = response_mime_type

    payload: dict[str, Any] = {
        "system_instruction": {"parts": [{"text": system_instruction}]},
        "contents": contents_payload,
        "generationConfig": gen_config,
    }

    try:
        with httpx.Client(timeout=45.0) as client:
            res = client.post(url, params={"key": api_key}, json=payload)
            if res.status_code != 200:
                return None, f"http_{res.status_code}: {res.text[:300]}"
            data = res.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return None, "empty_candidates"
            parts = candidates[0].get("content", {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts).strip()
            return (text or None), (None if text else "empty_text")
    except Exception as exc:
        return None, f"network_error: {exc}"


def _fallback_chat_reply(message: str, mode: str, err: str) -> str:
    """Graceful fallback response when GEMINI_API_KEY is not configured or unreachable."""
    note = (
        "*(Gemini API key isnt configured in `.env` yet, showing offline RGUHS study scaffold)*"
        if err == "missing_key"
        else f"*(Gemini API temporarily unavailable: `{err}`, showing offline RGUHS study scaffold)*"
    )
    if mode == "crisis":
        return (
            f"breathe shefali 🐷💖 its okayyy u got this! {note}\n\n"
            f"### 🚨 Crisis Quick-Framework for: **{message}**\n"
            "- **1. Definition + Textbook Hook:** Write a crisp 2-line definition + cite *Narayan Reddy/Biswas (FMT)*, *Park/Suryakantha (PSM)*, *Dhingra (ENT)*, or *Sanjeev Kumar Mittal (Ophthal)*.\n"
            "- **2. Flowchart / Classification:** Always draw a clean box-arrow flowchart, RGUHS evaluators award instant marks for visual structure.\n"
            "- **3. Underline Keywords:** Pathognomonic signs, classic triad, exact drug of choice, and medico-legal section.\n\n"
            "Add `GEMINI_API_KEY=...` in `/home/ayush/Projects/shefali-tutor/.env` and restart to unlock full live AI answers 🐱✨"
        )
    return (
        f"heyyy shefali 🐷💖 {note}\n\n"
        f"heres ur RGUHS RS4 answer structure for **{message}** (Mode: `{mode}`):\n\n"
        "1. **Core Concept ('Why')**: Start with the underlying mechanism or anatomical basis.\n"
        "2. **RGUHS 10/5-Marker Format ('How to Write')**:\n"
        "   - **Definition & Textbook Ref** (*Narayan Reddy & Biswas / Suryakantha & Park / Dhingra / Sanjeev Kumar Mittal*)\n"
        "   - **Classification & Etiology**\n"
        "   - **Clinical Features / Pathological Findings + Table**\n"
        "   - **Investigations & Management / Medico-legal Aspects**\n"
        "3. **Viva & Repeated Exam Points**: Jot down 3 buzzwords + 1 mnemonic.\n\n"
        "Set `GEMINI_API_KEY` in `.env` to get full custom textbook-grounded explanations here and on Telegram 🐱💖"
    )


def _normalize_action_subject(raw: str | None, title: str = "") -> str:
    """Map an action subject or task title to a valid checklist subject."""
    for candidate in ((raw or "").strip(), title.strip()):
        if not candidate:
            continue
        lower = candidate.lower()
        for subj in _VALID_TASK_SUBJECTS:
            if subj.lower() == lower:
                return subj
        upper = candidate.upper()
        for subj in ("FMT", "PSM", "ENT", "OPHTHALMOLOGY", "NEET PG"):
            if subj in upper:
                return "Ophthalmology" if subj == "OPHTHALMOLOGY" else subj
        if "OPHTHAL" in upper or "GLAUCOMA" in upper or "CATARACT" in upper:
            return "Ophthalmology"
        if "EAR" in upper or "NOSE" in upper or "THROAT" in upper or "CSOM" in upper:
            return "ENT"
        if "FORENSIC" in upper or "TOXIC" in upper or "AUTOPSY" in upper:
            return "FMT"
        if "EPIDEMIOL" in upper or "PARK" in upper or "SURYAKANTHA" in upper or "IMMUN" in upper:
            return "PSM"
        if "POSTING" in upper or "WARD" in upper or "OPD" in upper:
            return "Posting"
    return "Other"


def _resolve_action_task_id(payload: dict[str, Any], prefer_active: bool = True) -> int | None:
    """Resolve a task ID from explicit task_id/id or fallback title match."""
    tasks = list_tasks()
    raw_id = payload.get("task_id", payload.get("id"))
    if raw_id is not None:
        id_str = str(raw_id).strip().lstrip("#")
        if id_str.isdigit():
            target_id = int(id_str)
            if any(t["id"] == target_id for t in tasks):
                return target_id

    title_query = str(payload.get("title") or "").strip().lower()
    if not title_query:
        return None

    ordered = (
        sorted(tasks, key=lambda t: (0 if t["status"] in ("pending", "missed") else 1, t["id"]))
        if prefer_active
        else tasks
    )
    for t in ordered:
        if t["title"].strip().lower() == title_query:
            return t["id"]
    for t in ordered:
        t_title = t["title"].strip().lower()
        if title_query in t_title or t_title in title_query:
            return t["id"]
    return None


def _execute_chat_action(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Execute a parsed chat <!--ACTION:...--> instruction against DB or scheduler."""
    action_type = str(payload.get("type") or "").strip().lower()
    if not action_type:
        return None

    if action_type == "add_task":
        title = str(payload.get("title") or "").strip()
        if not title:
            return {"type": "add_task", "ok": False, "reason": "empty_title"}
        subject = _normalize_action_subject(
            str(payload.get("subject")) if payload.get("subject") is not None else None,
            title=title,
        )
        due_date: str | None = None
        raw_due = payload.get("due_date")
        if isinstance(raw_due, str):
            cand = raw_due.strip()
            if cand and cand.lower() not in {"null", "none"}:
                try:
                    date.fromisoformat(cand[:10])
                    due_date = cand[:10]
                except ValueError:
                    due_date = None
        task_data: dict[str, Any] = {"title": title, "subject": subject, "due_date": due_date}
        raw_sched = payload.get("scheduled_date")
        if isinstance(raw_sched, str):
            cand_sched = raw_sched.strip()
            if cand_sched and cand_sched.lower() not in {"null", "none"}:
                try:
                    date.fromisoformat(cand_sched[:10])
                    task_data["scheduled_date"] = cand_sched[:10]
                except ValueError:
                    pass
        created = create_task(task_data)
        return {"type": "add_task", "ok": True, "task": created}

    if action_type in {"complete_task", "mark_done", "mark_missed", "miss_task", "update_task"}:
        if action_type in {"mark_missed", "miss_task"}:
            status = "missed"
        else:
            raw_status = str(payload.get("status") or "done").strip().lower()
            status = raw_status if raw_status in {"done", "missed", "pending"} else "done"
        task_id = _resolve_action_task_id(payload, prefer_active=(status != "pending"))
        if task_id is None:
            return {"type": action_type, "ok": False, "reason": "task_not_found"}
        updated = update_task(task_id, {"status": status})
        return {"type": "complete_task", "ok": bool(updated), "status": status, "task": updated}

    if action_type == "delete_task":
        task_id = _resolve_action_task_id(payload, prefer_active=False)
        if task_id is None:
            return {"type": "delete_task", "ok": False, "reason": "task_not_found"}
        deleted = delete_task(task_id)
        return {"type": "delete_task", "ok": deleted, "task_id": task_id}

    if action_type == "reschedule_missed":
        mark_today = bool(payload.get("mark_today_missed", False))
        res = auto_reschedule_missed(mark_today_missed=mark_today, include_overdue=True)
        return {"type": "reschedule_missed", "ok": True, "rescheduled_count": res["rescheduled_count"]}

    if action_type in {"set_reminder_pref", "set_reminder_preference"}:
        pref = str(payload.get("preference") or payload.get("value") or "").strip()
        if not pref:
            return {"type": "set_reminder_pref", "ok": False, "reason": "empty_preference"}
        set_meta("reminder_preference", pref)
        return {"type": "set_reminder_pref", "ok": True, "preference": pref}

    return {"type": action_type, "ok": False, "reason": "unknown_action"}


def _parse_and_execute_actions(reply_text: str) -> tuple[str, list[dict[str, Any]]]:
    """Strip hidden <!--ACTION:...--> blocks from reply text and run each action."""
    executed: list[dict[str, Any]] = []
    for match in _ACTION_BLOCK_RE.finditer(reply_text):
        raw_json = match.group(1).strip()
        if not raw_json:
            continue
        try:
            payload = json.loads(raw_json)
        except Exception as exc:
            logger.warning("Failed to parse chat ACTION JSON %r: %s", raw_json, exc)
            continue
        if isinstance(payload, dict):
            try:
                outcome = _execute_chat_action(payload)
                if outcome is not None:
                    executed.append(outcome)
            except Exception as exc:
                logger.warning("Failed to execute chat ACTION %r: %s", payload, exc)

    clean_reply = _ACTION_BLOCK_RE.sub("", reply_text).strip()
    return clean_reply, executed


def chat(
    message: str,
    mode: str | None = None,
    source: str = "web",
    subject: str = "",
    image_data: str | None = None,
    image_base64: str | None = None,
    image_mime: str | None = None,
) -> dict[str, Any]:
    """Process a user study chat message (with optional image), persist both turns to SQLite, and return result."""
    clean_msg = (message or "").strip()
    if image_data and (not image_base64 or not image_mime):
        image_mime, image_base64 = parse_image_data_url(image_data)
    elif image_base64 and image_mime and not image_data:
        image_data = f"data:{image_mime};base64,{image_base64}"

    resolved_mode = detect_mode(clean_msg, mode)

    # Fetch recent shared history BEFORE inserting the new turn so we don't duplicate it
    history = get_messages(limit=14)
    prompt_messages: list[dict[str, Any]] = [
        {"role": m["role"], "content": m["content"]}
        for m in history
        if m.get("content")
    ]
    prompt_text = clean_msg or (
        "Please examine this image and explain what is shown clearly for my 3rd year MBBS studies."
        if image_base64 and image_mime
        else ""
    )
    user_prompt_turn: dict[str, Any] = {"role": "user", "content": prompt_text}
    if image_base64 and image_mime:
        user_prompt_turn["image_base64"] = image_base64
        user_prompt_turn["image_mime"] = image_mime
    prompt_messages.append(user_prompt_turn)

    user_row = add_message(
        role="user",
        content=clean_msg,
        source=source,
        mode=resolved_mode,
        subject=subject,
        image_data=None,  # Ephemeral: never persist uploaded photos in SQLite
    )

    system_prompt = _build_system_prompt(resolved_mode, subject=subject)
    reply_text, err = _call_gemini_sync(prompt_messages, system_prompt)
    if not reply_text:
        reply_text = _fallback_chat_reply(clean_msg or "Uploaded medical image", resolved_mode, err or "unknown")

    clean_reply, executed_actions = _parse_and_execute_actions(reply_text)
    if not clean_reply:
        clean_reply = "Done! Updated your study checklist 🐷💖"

    assistant_row = add_message(
        role="assistant",
        content=clean_reply,
        source=source,
        mode=resolved_mode,
        subject=subject,
    )

    return {
        "reply": clean_reply,
        "detected_mode": resolved_mode,
        "user_message": user_row,
        "assistant_message": assistant_row,
        "used_fallback": err is not None,
        "actions": executed_actions,
    }


generate_tutor_reply = chat


def _extract_json_block(raw_text: str) -> Any:
    """Parse JSON even if wrapped in markdown code fences."""
    cleaned = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    return json.loads(cleaned)


def generate_flashcards(subject: str, topic: str, count: int = 5) -> dict[str, Any]:
    """Generate RGUHS flashcards via Gemini, save to SQLite, and return them."""
    count = max(1, min(int(count), 12))
    cfg = get_schedule_config()
    tb_map = cfg.get("textbooks", {})
    preferred_tb = tb_map.get(subject, "Narayan Reddy / Suryakantha & Park / Dhingra / Sanjeev Kumar Mittal")

    sys_prompt = (
        "You are an expert RGUHS 3rd Year MBBS (CBME/RS4) medical educator at BGS Global, Bangalore. "
        "Generate crisp, high-yield flashcards grounded in standard RGUHS textbooks: "
        "FMT (Narayan Reddy & Gautam Biswas), PSM (Suryakantha & Park), ENT (Dhingra), Ophthalmology (Sanjeev Kumar Mittal). "
        "Return ONLY valid JSON: an array of objects with keys 'front', 'back', 'textbook_ref'."
    )
    user_prompt = (
        f"Create {count} high-yield MBBS flashcards for Subject: {subject}, Topic: {topic}. "
        f"Prefer textbook reference: {preferred_tb}. "
        "Keep 'front' as a sharp active-recall question or viva prompt, and 'back' as a concise high-scoring answer with keywords/mnemonics."
    )

    raw, err = _call_gemini_sync(
        [{"role": "user", "content": user_prompt}],
        sys_prompt,
        temperature=0.4,
        response_mime_type="application/json",
    )

    cards_data: list[dict[str, str]] = []
    used_fallback = False

    if raw:
        try:
            parsed = _extract_json_block(raw)
            if isinstance(parsed, dict) and "flashcards" in parsed:
                parsed = parsed["flashcards"]
            if isinstance(parsed, list):
                for item in parsed[:count]:
                    if isinstance(item, dict) and item.get("front") and item.get("back"):
                        cards_data.append(
                            {
                                "front": str(item["front"]).strip(),
                                "back": str(item["back"]).strip(),
                                "textbook_ref": str(item.get("textbook_ref") or preferred_tb).strip(),
                            }
                        )
        except Exception:
            cards_data = []

    if not cards_data:
        used_fallback = True
        cards_data = [
            {
                "front": f"[{subject}] Define & classify: {topic}",
                "back": f"Outline the textbook definition, RS4 classification, and 2 key buzzwords for {topic}. (Add GEMINI_API_KEY in .env for full AI generation!)",
                "textbook_ref": preferred_tb,
            },
            {
                "front": f"[{subject}] Top RGUHS viva / clinical pearl on {topic}?",
                "back": f"Review pathognomonic signs, gold-standard investigation, and first-line management/medico-legal section for {topic}.",
                "textbook_ref": preferred_tb,
            },
        ]

    saved = [
        create_flashcard(
            subject=subject,
            topic=topic,
            front=c["front"],
            back=c["back"],
            textbook_ref=c["textbook_ref"],
        )
        for c in cards_data
    ]
    return {"cards": saved, "used_fallback": used_fallback}


def generate_practice(subject: str, topic: str, qtype: str = "mixed") -> dict[str, Any]:
    """Generate RGUHS Uni-Pattern (10M/5M/3M) + NEET PG clinical MCQs."""
    cfg = get_schedule_config()
    tb_map = cfg.get("textbooks", {})
    preferred_tb = tb_map.get(subject, "Narayan Reddy / Suryakantha & Park / Dhingra / Sanjeev Kumar Mittal")

    sys_prompt = (
        "You are an RGUHS 3rd Year MBBS (CBME/RS4) University Examiner and NEET PG / NEXT Question Setter. "
        "Ground all answers in Narayan Reddy & Gautam Biswas (FMT), Suryakantha & Park (PSM), Dhingra (ENT), and Sanjeev Kumar Mittal (Ophthalmology). "
        "Return ONLY valid JSON matching this exact schema:\n"
        "{\n"
        '  "uni_questions": [\n'
        '    {"marks": 10, "type": "Long Essay", "question": "...", "key_points": ["...", "..."], "textbook_ref": "..."},\n'
        '    {"marks": 5, "type": "Short Essay", "question": "...", "key_points": ["...", "..."], "textbook_ref": "..."},\n'
        '    {"marks": 3, "type": "Short Answer", "question": "...", "key_points": ["...", "..."], "textbook_ref": "..."}\n'
        "  ],\n"
        '  "mcqs": [\n'
        '    {"question": "Clinical vignette...", "options": ["A", "B", "C", "D"], "correct_index": 0, "explanation": "...", "textbook_ref": "..."}\n'
        "  ]\n"
        "}"
    )

    if qtype == "uni":
        ask = f"Generate 3 RGUHS university pattern questions (one 10-mark Long Essay, one 5-mark Short Essay, one 3-mark Short Answer) and 0 MCQs on {subject}: {topic} (Ref: {preferred_tb})."
    elif qtype == "neet_pg":
        ask = f"Generate 0 uni_questions and 4 high-yield NEET PG / NEXT clinical vignette MCQs on {subject}: {topic} (Ref: {preferred_tb})."
    else:
        ask = f"Generate 2 RGUHS university questions (one 10M or 5M essay + one 3M short answer) AND 3 NEET PG clinical vignette MCQs on {subject}: {topic} (Ref: {preferred_tb})."

    raw, err = _call_gemini_sync(
        [{"role": "user", "content": ask}],
        sys_prompt,
        temperature=0.45,
        response_mime_type="application/json",
    )

    if raw:
        try:
            parsed = _extract_json_block(raw)
            if isinstance(parsed, dict):
                return {
                    "subject": subject,
                    "topic": topic,
                    "uni_questions": parsed.get("uni_questions", []),
                    "mcqs": parsed.get("mcqs", []),
                    "used_fallback": False,
                }
        except Exception:
            pass

    # Graceful offline fallback
    return {
        "subject": subject,
        "topic": topic,
        "used_fallback": True,
        "uni_questions": [
            {
                "marks": 10,
                "type": "Long Essay (RGUHS Pattern)",
                "question": f"Define, classify, and discuss the clinical/medico-legal features, investigations, and management of {topic}.",
                "key_points": [
                    f"Standard definition & classification ({preferred_tb})",
                    "Etiopathogenesis & pathophysiology flowchart",
                    "Clinical features / postmortem or epidemiological findings",
                    "Gold-standard investigation & management protocol",
                ],
                "textbook_ref": preferred_tb,
            },
            {
                "marks": 5,
                "type": "Short Essay",
                "question": f"Write a short note on high-yield diagnostic criteria and complications of {topic}.",
                "key_points": [
                    "Key diagnostic triad / criteria",
                    "Comparison table with main differential",
                    "2 important complications & prevention",
                ],
                "textbook_ref": preferred_tb,
            },
        ],
        "mcqs": [
            {
                "question": f"[Sample NEET PG Scaffold - Set GEMINI_API_KEY for live MCQs] Which textbook is the primary RGUHS reference for {subject} ({topic})?",
                "options": [
                    preferred_tb,
                    "Harrison's Internal Medicine only",
                    "Robbins Pathology only",
                    "Bailey & Love Surgery only",
                ],
                "correct_index": 0,
                "explanation": f"For RGUHS 3rd Year MBBS ({subject}), {preferred_tb} is our core reference! Add GEMINI_API_KEY in .env to generate full clinical vignette MCQs.",
                "textbook_ref": preferred_tb,
            }
        ],
    }
