"""Backend + оркестратор: HTTP-граница чата.

  POST /api/session                      {"user": "anna"} → открыть сессию
  POST /api/chat                         {"session_id", "message"} → SSE-поток хода

События SSE хода: plan / card / reply / error / done.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

from app import orchestrator, sessions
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
        "visible_tools": session.pool.tool_names(),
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
