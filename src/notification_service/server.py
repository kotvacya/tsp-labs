"""Точка входа Notification Service (отдельный процесс с RabbitMQ consumer + WebSocket)."""

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

root_dir = Path(__file__).resolve().parent.parent.parent
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

import uvicorn
from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from src.config import settings
from src.notification_service.consumer import RabbitMQNotificationConsumer
from src.notification_service.manager import ConnectionManager

manager = ConnectionManager()
consumer = RabbitMQNotificationConsumer(manager=manager)


@asynccontextmanager
async def lifespan(app: FastAPI):
    consumer_task = asyncio.create_task(consumer.run())
    try:
        yield
    finally:
        consumer.stop()
        consumer_task.cancel()
        try:
            await consumer_task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title="MDE-Bench Notification Service",
    version="0.4.0",
    description="Real-time WebSocket notification microservice backed by RabbitMQ (Lab 4)",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health", tags=["Health"])
async def health_check() -> dict:
    return {
        "status": "ok",
        "rabbitmq_connected": consumer.connected,
        "active_ws_clients": manager.active_count,
    }


@app.get("/notifications/history", tags=["Notifications"])
async def get_notification_history(
    user_id: Optional[int] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
) -> list[dict]:
    return manager.get_history(user_id=user_id, limit=limit)


@app.websocket("/ws/notifications")
async def websocket_notifications(
    websocket: WebSocket,
    user_id: Optional[int] = Query(default=None),
    send_history: bool = Query(default=False),
) -> None:
    """WebSocket-канал для получения уведомлений о событиях и прогрессе в реальном времени."""
    conn = await manager.connect(websocket, user_id=user_id, send_history=send_history)
    try:
        while True:
            # Поддерживаем соединение открытым и отвечаем на текстовые ping-команды
            msg = await websocket.receive_text()
            if msg.strip().lower() == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        manager.disconnect(conn)
    except Exception:
        manager.disconnect(conn)


if __name__ == "__main__":
    host = os.environ.get("NOTIFICATION_HOST", settings.NOTIFICATION_HOST)
    port = int(os.environ.get("NOTIFICATION_PORT", str(settings.NOTIFICATION_PORT)))
    print("=" * 65, flush=True)
    print(f"[Notification Service] Starting WebSocket server on ws://{host}:{port}/ws/notifications", flush=True)
    print(f"[Notification Service] RabbitMQ URL: {settings.RABBITMQ_URL}", flush=True)
    print("=" * 65, flush=True)
    uvicorn.run(app, host=host, port=port, log_level="info")
