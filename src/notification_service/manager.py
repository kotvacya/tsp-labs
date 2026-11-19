"""Менеджер активных WebSocket-подключений и буфер истории уведомлений."""

from collections import deque
from dataclasses import dataclass
from typing import Any, Optional

from fastapi import WebSocket


@dataclass(eq=False)
class ClientConnection:
    websocket: WebSocket
    user_id: Optional[int] = None


class ConnectionManager:
    """Управляет WebSocket-сессиями клиентов и рассылкой уведомлений."""

    def __init__(self, history_limit: int = 100):
        self._connections: list[ClientConnection] = []
        self._history: deque[dict[str, Any]] = deque(maxlen=history_limit)

    @property
    def active_count(self) -> int:
        return len(self._connections)

    def get_history(self, user_id: Optional[int] = None, limit: int = 50) -> list[dict[str, Any]]:
        items = list(self._history)
        if user_id is not None:
            items = [n for n in items if n.get("user_id") in (None, user_id)]
        return items[-limit:]

    async def connect(
        self,
        websocket: WebSocket,
        user_id: Optional[int] = None,
        send_history: bool = False,
    ) -> ClientConnection:
        await websocket.accept()
        conn = ClientConnection(websocket=websocket, user_id=user_id)
        self._connections.append(conn)
        print(
            f"[Notification WS] Client connected (user_id={user_id}, total={self.active_count})",
            flush=True,
        )
        if send_history:
            for item in self.get_history(user_id=user_id, limit=20):
                await websocket.send_json(item)
        return conn

    def disconnect(self, conn: ClientConnection) -> None:
        if conn in self._connections:
            self._connections.remove(conn)
            print(
                f"[Notification WS] Client disconnected (user_id={conn.user_id}, total={self.active_count})",
                flush=True,
            )

    async def broadcast(self, notification: dict[str, Any]) -> int:
        """Сохраняет уведомление в историю и рассылает подходящим WebSocket-клиентам."""
        self._history.append(notification)
        target_uid = notification.get("user_id")
        sent = 0
        stale: list[ClientConnection] = []

        for conn in list(self._connections):
            if conn.user_id is not None and target_uid is not None and conn.user_id != target_uid:
                continue
            try:
                await conn.websocket.send_json(notification)
                sent += 1
            except Exception:
                stale.append(conn)

        for conn in stale:
            self.disconnect(conn)

        print(
            f"[Notification WS] Dispatched '{notification['event_type']}' -> {sent} client(s): "
            f"{notification['title']}",
            flush=True,
        )
        return sent
