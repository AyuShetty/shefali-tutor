"""FastAPI application for Shefali's 3rd Year MBBS AI Study Partner."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import Body, FastAPI, HTTPException, Query
import httpx
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.db import (
    add_feedback,
    add_mailbox_message,
    clear_messages,
    count_unread_mailbox,
    create_flashcard,
    create_task,
    delete_flashcard,
    delete_task,
    get_conn,
    get_messages,
    get_schedule_config,
    init_db,
    list_feedback,
    list_flashcards,
    list_mailbox,
    list_tasks,
    load_env_file,
    mark_mailbox_read,
    save_schedule_config,
    update_flashcard_mastery,
    update_task,
)
from app.notifications import send_feedback_whatsapp_alert
from app.scheduler import auto_reschedule_missed
from app.telegram_handler import (
    DEFAULT_PUBLIC_URL,
    _tg_call,
    handle_message as handle_telegram_message,
)
from app.tutor import chat as tutor_chat
from app.tutor import generate_flashcards as tutor_generate_flashcards
from app.tutor import generate_practice as tutor_generate_practice
from app.tutor import parse_image_data_url

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    load_env_file()
    init_db()
    yield


app = FastAPI(
    title="Shefali's 3rd Year MBBS Study Partner",
    description="Personalized RGUHS CBME/RS4 (BGS Global) AI Tutor, Auto-Rescheduler, Flashcards & Telegram Sync",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# --- Pydantic Schemas ---


class ChatRequest(BaseModel):
    message: str = Field(default="", max_length=6000)
    mode: Literal["auto", "normal", "crisis", "simplify", "clinical"] | None = None
    source: Literal["web", "telegram"] = "web"
    subject: str = ""
    image_data: str | None = None


class TaskCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    subject: Literal["FMT", "PSM", "ENT", "Ophthalmology", "NEET PG", "Posting", "Other"] = "Other"
    due_date: str | None = None
    scheduled_date: str | None = None
    task_type: Literal["portion", "internal", "posting", "neet_pg"] = "portion"
    status: Literal["pending", "done", "missed"] = "pending"
    priority: Literal["low", "medium", "high"] = "medium"
    notes: str = ""


class TaskUpdate(BaseModel):
    title: str | None = None
    subject: Literal["FMT", "PSM", "ENT", "Ophthalmology", "NEET PG", "Posting", "Other"] | None = None
    due_date: str | None = None
    scheduled_date: str | None = None
    task_type: Literal["portion", "internal", "posting", "neet_pg"] | None = None
    status: Literal["pending", "done", "missed"] | None = None
    priority: Literal["low", "medium", "high"] | None = None
    notes: str | None = None


class RescheduleRequest(BaseModel):
    mark_today_missed: bool = False
    include_overdue: bool = True
    default_spread_days: int = Field(default=5, ge=3, le=7)


class FlashcardCreate(BaseModel):
    subject: str = Field(..., min_length=1, max_length=60)
    topic: str = Field(..., min_length=1, max_length=160)
    front: str = Field(..., min_length=1, max_length=1000)
    back: str = Field(..., min_length=1, max_length=3000)
    textbook_ref: str = ""


class FlashcardMasteryUpdate(BaseModel):
    mastery: int = Field(..., ge=0, le=2)


class FlashcardGenerateRequest(BaseModel):
    subject: str = Field(..., min_length=1, max_length=60)
    topic: str = Field(..., min_length=1, max_length=200)
    count: int = Field(default=4, ge=1, le=12)


class PracticeRequest(BaseModel):
    subject: str = Field(..., min_length=1, max_length=60)
    topic: str = Field(..., min_length=1, max_length=200)
    qtype: Literal["mixed", "uni", "neet_pg"] = "mixed"


class SettingsUpdate(BaseModel):
    student_name: str | None = None
    college: str | None = None
    university: str | None = None
    year: str | None = None
    college_timings: str | None = None
    current_posting: str | None = None
    postings_schedule: list[dict[str, Any]] | None = None
    textbooks: dict[str, str] | None = None
    daily_study_goal_hours: float | None = None
    next_internal_date: str | None = None
    notes: str | None = None


class FeedbackCreate(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    source: str = Field(default="web", max_length=40)


class MailboxCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    body: str = Field(..., min_length=1, max_length=6000)
    sender: str = Field(default="dev", max_length=60)


class SetWebhookRequest(BaseModel):
    webhook_url: str | None = None


# --- Routes ---


@app.middleware("http")
async def add_no_store_headers(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/", include_in_schema=False)
async def serve_home() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="static/index.html not found")
    return FileResponse(str(index_path), headers={"Cache-Control": "no-store"})


@app.get("/health")
def health_check() -> dict[str, Any]:
    load_env_file()
    init_db()
    db_ok = False
    try:
        with get_conn() as conn:
            conn.execute("SELECT 1").fetchone()
            db_ok = True
    except Exception:
        db_ok = False

    return {
        "status": "ok" if db_ok else "degraded",
        "db": "connected" if db_ok else "error",
        "gemini_configured": bool(os.getenv("GEMINI_API_KEY", "").strip()),
        "telegram_configured": bool(os.getenv("TELEGRAM_BOT_TOKEN", "").strip()),
        "model": os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
    }


# --- Chat Endpoints ---


@app.get("/api/chat/history")
def api_chat_history(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
    init_db()
    return {"messages": get_messages(limit=limit)}


@app.post("/api/chat")
def api_chat(req: ChatRequest) -> dict[str, Any]:
    init_db()
    clean_msg = req.message.strip()
    raw_image = (req.image_data or "").strip() or None
    if not clean_msg and not raw_image:
        raise HTTPException(status_code=422, detail="Message or image_data is required")

    image_mime: str | None = None
    image_base64: str | None = None
    if raw_image is not None:
        image_mime, image_base64 = parse_image_data_url(raw_image)
        if not image_mime or not image_base64:
            raise HTTPException(
                status_code=422,
                detail="Invalid image_data format; expected data:image/...;base64,...",
            )

    mode_arg = None if req.mode in (None, "auto") else req.mode
    return tutor_chat(
        message=clean_msg,
        mode=mode_arg,
        source=req.source,
        subject=req.subject,
        image_data=raw_image,
        image_base64=image_base64,
        image_mime=image_mime,
    )


@app.delete("/api/chat/history")
def api_clear_chat() -> dict[str, str]:
    init_db()
    clear_messages()
    return {"status": "cleared"}


# --- Task & Auto-Rescheduler Endpoints ---


@app.get("/api/tasks")
def api_list_tasks(
    status: str | None = None,
    subject: str | None = None,
    task_type: str | None = None,
) -> dict[str, Any]:
    init_db()
    return {"tasks": list_tasks(status=status, subject=subject, task_type=task_type)}


@app.post("/api/tasks", status_code=201)
def api_create_task(req: TaskCreate) -> dict[str, Any]:
    init_db()
    try:
        task = create_task(req.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"task": task, "tasks": list_tasks()}


@app.patch("/api/tasks/{task_id}")
def api_update_task(task_id: int, req: TaskUpdate) -> dict[str, Any]:
    init_db()
    try:
        updated = update_task(task_id, req.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"task": updated, "tasks": list_tasks()}


@app.delete("/api/tasks/{task_id}")
def api_delete_task(task_id: int) -> dict[str, Any]:
    init_db()
    ok = delete_task(task_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"deleted": True, "id": task_id, "tasks": list_tasks()}


@app.post("/api/tasks/reschedule")
def api_reschedule_tasks(req: RescheduleRequest | None = None) -> dict[str, Any]:
    init_db()
    body = req or RescheduleRequest()
    result = auto_reschedule_missed(
        mark_today_missed=body.mark_today_missed,
        include_overdue=body.include_overdue,
        default_spread_days=body.default_spread_days,
    )
    result["tasks"] = list_tasks()
    return result


# --- Flashcards & Practice Endpoints ---


@app.get("/api/flashcards")
def api_list_flashcards(subject: str | None = None) -> dict[str, Any]:
    init_db()
    return {"flashcards": list_flashcards(subject=subject)}


@app.post("/api/flashcards", status_code=201)
def api_create_flashcard(req: FlashcardCreate) -> dict[str, Any]:
    init_db()
    card = create_flashcard(
        subject=req.subject,
        topic=req.topic,
        front=req.front,
        back=req.back,
        textbook_ref=req.textbook_ref,
    )
    return {"flashcard": card}


@app.patch("/api/flashcards/{card_id}")
def api_update_flashcard(card_id: int, req: FlashcardMasteryUpdate) -> dict[str, Any]:
    init_db()
    card = update_flashcard_mastery(card_id, req.mastery)
    if not card:
        raise HTTPException(status_code=404, detail="Flashcard not found")
    return {"flashcard": card}


@app.delete("/api/flashcards/{card_id}")
def api_delete_flashcard(card_id: int) -> dict[str, Any]:
    init_db()
    if not delete_flashcard(card_id):
        raise HTTPException(status_code=404, detail="Flashcard not found")
    return {"deleted": True, "id": card_id}


@app.post("/api/flashcards/generate")
def api_generate_flashcards(req: FlashcardGenerateRequest) -> dict[str, Any]:
    init_db()
    return tutor_generate_flashcards(
        subject=req.subject,
        topic=req.topic,
        count=req.count,
    )


@app.post("/api/practice")
def api_generate_practice(req: PracticeRequest) -> dict[str, Any]:
    init_db()
    return tutor_generate_practice(
        subject=req.subject,
        topic=req.topic,
        qtype=req.qtype,
    )


# --- Settings Endpoints ---


@app.get("/api/settings")
def api_get_settings() -> dict[str, Any]:
    init_db()
    return {"settings": get_schedule_config()}


@app.post("/api/settings")
def api_save_settings(req: SettingsUpdate) -> dict[str, Any]:
    init_db()
    updated = save_schedule_config(req.model_dump(exclude_unset=True))
    return {"settings": updated}


# --- Feedback Endpoints ---


@app.get("/api/feedback")
def api_list_feedback(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    init_db()
    return {"feedback": list_feedback(limit=limit)}


@app.post("/api/feedback")
def api_create_feedback(req: FeedbackCreate) -> dict[str, Any]:
    init_db()
    try:
        item = add_feedback(message=req.message, source=req.source)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    notified = send_feedback_whatsapp_alert(item)
    return {"feedback": item, "notified": notified}


# --- Developer Mailbox Endpoints ---


@app.get("/api/mailbox")
def api_list_mailbox(limit: int = Query(default=30, ge=1, le=200)) -> dict[str, Any]:
    init_db()
    return {
        "messages": list_mailbox(limit=limit),
        "unread_count": count_unread_mailbox(),
    }


@app.post("/api/mailbox")
def api_create_mailbox_message(req: MailboxCreate) -> dict[str, Any]:
    init_db()
    try:
        item = add_mailbox_message(title=req.title, body=req.body, sender=req.sender)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"message": item, "unread_count": count_unread_mailbox()}


@app.post("/api/mailbox/read")
def api_mark_mailbox_read() -> dict[str, Any]:
    init_db()
    marked = mark_mailbox_read()
    return {"ok": True, "marked_read": marked, "unread_count": 0}


# --- Telegram Webhook Endpoints ---


@app.get("/api/telegram/webhook")
def api_telegram_webhook_status() -> dict[str, Any]:
    load_env_file()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    public_url = (os.getenv("APP_PUBLIC_URL", DEFAULT_PUBLIC_URL).strip() or DEFAULT_PUBLIC_URL).rstrip("/")
    return {
        "status": "ok",
        "webhook_active": True,
        "telegram_configured": bool(token),
        "webhook_url": f"{public_url}/api/telegram/webhook",
    }


@app.post("/api/telegram/webhook")
def api_telegram_webhook(update: dict[str, Any] = Body(...)) -> dict[str, Any]:
    load_env_file()
    init_db()
    msg = update.get("message")
    if not isinstance(msg, dict):
        return {"ok": True, "handled": False, "reason": "no_message"}

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    with httpx.Client(timeout=45.0) as client:
        outcome = handle_telegram_message(client, token, msg)
    return {"ok": True, **outcome}


@app.post("/api/telegram/set-webhook")
def api_telegram_set_webhook(req: SetWebhookRequest | None = Body(default=None)) -> dict[str, Any]:
    load_env_file()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="TELEGRAM_BOT_TOKEN is not set")

    public_url = (os.getenv("APP_PUBLIC_URL", DEFAULT_PUBLIC_URL).strip() or DEFAULT_PUBLIC_URL).rstrip("/")
    default_url = f"{public_url}/api/telegram/webhook"
    target_url = (req.webhook_url.strip() if req and req.webhook_url else "") or default_url

    with httpx.Client(timeout=20.0) as client:
        result = _tg_call(
            client,
            token,
            "setWebhook",
            {"url": target_url, "allowed_updates": ["message"]},
        )
    if not result.get("ok"):
        raise HTTPException(status_code=502, detail=f"Telegram setWebhook failed: {result}")
    return {"ok": True, "webhook_url": target_url, "telegram": result}
