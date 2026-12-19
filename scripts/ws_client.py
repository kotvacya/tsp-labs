#!/usr/bin/env python3
"""Консольное клиентское приложение для получения уведомлений по WebSocket (Lab 4)."""

import argparse
import asyncio
import json
import sys
from urllib.parse import urlencode

import websockets


LEVEL_ICONS = {
    "info": "[INFO]",
    "success": "[SUCCESS]",
    "error": "[ERROR]",
}


def format_console_line(notification: dict) -> str:
    if notification.get("type") == "pong":
        return "[WS Client] pong"

    level = str(notification.get("level", "info")).lower()
    tag = LEVEL_ICONS.get(level, f"[{level.upper()}]")
    ts = str(notification.get("timestamp", ""))[:19].replace("T", " ")
    event_type = notification.get("event_type", "event")
    source = notification.get("source", "-")
    title = notification.get("title", "")
    message = notification.get("message", "")
    progress = notification.get("progress_percent")

    progress_str = f" [{progress:.1f}%]" if isinstance(progress, (int, float)) else ""
    return (
        f"\n{tag}{progress_str} {ts} | {event_type} (from {source})\n"
        f"  {title}\n"
        f"  -> {message}"
    )


async def listen_notifications(
    base_url: str,
    user_id: int | None = None,
    send_history: bool = False,
    max_events: int = 0,
) -> None:
    params = {}
    if user_id is not None:
        params["user_id"] = str(user_id)
    if send_history:
        params["send_history"] = "true"

    ws_url = f"{base_url}?{urlencode(params)}" if params else base_url
    received = 0

    print("=" * 70, flush=True)
    print(f"[WS Client] Connecting to {ws_url} ...", flush=True)

    while True:
        try:
            async with websockets.connect(ws_url) as ws:
                print("[WS Client] Connected! Waiting for real-time notifications...\n", flush=True)
                async for raw in ws:
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        print(f"[WS Client] Raw message: {raw}", flush=True)
                        continue

                    print(format_console_line(data), flush=True)
                    received += 1
                    if max_events > 0 and received >= max_events:
                        print(f"\n[WS Client] Received {received} event(s), exiting.", flush=True)
                        return
        except (OSError, websockets.WebSocketException) as e:
            print(f"[WS Client] Connection error ({e}), reconnecting in 2s...", flush=True)
            await asyncio.sleep(2.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="MDE-Bench WebSocket Notification Client")
    parser.add_argument(
        "--url",
        default="ws://localhost:8001/ws/notifications",
        help="WebSocket endpoint URL",
    )
    parser.add_argument("--user-id", type=int, default=None, help="Filter notifications by user_id")
    parser.add_argument("--history", action="store_true", help="Request recent notification history on connect")
    parser.add_argument("--max-events", type=int, default=0, help="Exit after N events (0 = infinite)")
    args = parser.parse_args()

    try:
        asyncio.run(
            listen_notifications(
                base_url=args.url,
                user_id=args.user_id,
                send_history=args.history,
                max_events=args.max_events,
            )
        )
    except KeyboardInterrupt:
        print("\n[WS Client] Disconnected by user.", flush=True)
        sys.exit(0)


if __name__ == "__main__":
    main()
