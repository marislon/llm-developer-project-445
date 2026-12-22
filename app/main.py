"""Backend + оркестратор: HTTP-граница чата.

  POST /api/session                      {"user": "anna"} → открыть сессию
  POST /api/chat                         {"session_id", "message"} → SSE-поток хода
  POST /api/cards/{pending_id}/decision  {"session_id", "decision": confirmed|rejected}

События SSE хода: plan / card / reply / error / done.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

from app import audit, cards, orchestrator, permissions, sessions
from core import config


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.setup_model()
    yield


app = FastAPI(title="AI-оператор", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
async def health():
    return {"status": "ok", "service": "backend"}


@app.post("/api/session")
async def open_session(body: dict):
    login = (body.get("user") or "").strip()
    try:
        session = await sessions.open_session(login)
    except KeyError:
        return JSONResponse({"error": f"unknown user: {login}"}, status_code=400)
    return {
        "session_id": session.session_id,
        "name": session.user.name,
        "role": session.user.role,
        # видимые инструменты — из allowlist сессии (барьер 1), не весь пул
        "visible_tools": permissions.visible_tools(
            sessions.allowlist_of(session), session.pool.tool_names()
        ),
    }


@app.post("/api/chat")
async def chat(body: dict):
    session = sessions.get(body.get("session_id", ""))
    message = body.get("message", "")
    queue: asyncio.Queue = asyncio.Queue()

    async def emit(event: dict) -> None:
        await queue.put(event)

    async def drive() -> None:
        try:
            if session is None:
                await emit({"type": "error", "detail": "сессия не найдена"})
            else:
                await orchestrator.run_turn(session, message, emit)
        except Exception as e:  # noqa: BLE001 — сбой хода — событие error, не падение потока
            await emit({"type": "error", "detail": str(e)[:300]})
        finally:
            await queue.put(None)

    runner = asyncio.create_task(drive())

    async def stream():
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        finally:
            runner.cancel()

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/api/cards/{pending_id}/decision")
async def card_decision(pending_id: str, body: dict):
    """Кнопка карточки: answer = yes | no."""
    session = sessions.get(body.get("session_id", ""))
    if session is None:
        return JSONResponse({"error": "сессия не найдена"}, status_code=400)
    card = cards.active(session)
    if card is None or card.pending_id != pending_id:
        return JSONResponse({"error": "карточка не найдена"}, status_code=404)
    answer = body.get("answer")
    if answer == "yes":
        text = await orchestrator.execute_pending(session, card)
    elif answer == "no":
        cards.settle(session, card, "rejected")
        audit.append(
            session.user.sub, card.action, "rejected_by_user",
            trace_id=session.trace_id, session_id=session.session_id,
            args=card.details, detail=f"карточка {card.pending_id} отклонена кнопкой «нет»",
        )
        text = "Отменено."
    else:
        return JSONResponse({"error": "answer должен быть yes или no"}, status_code=400)
    return {"ok": True, "text": text}
