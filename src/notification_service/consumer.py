"""Подписчик RabbitMQ для получения событий и передачи их в WebSocket-менеджер."""

import asyncio
import json
from typing import Optional

import aio_pika
from aio_pika import ExchangeType

from src.config import settings
from src.notification_service.formatter import format_notification
from src.notification_service.manager import ConnectionManager


class RabbitMQNotificationConsumer:
    """Асинхронный потребитель очереди уведомлений в RabbitMQ."""

    def __init__(
        self,
        manager: ConnectionManager,
        rabbitmq_url: Optional[str] = None,
        exchange_name: Optional[str] = None,
        queue_name: Optional[str] = None,
    ):
        self.manager = manager
        self.rabbitmq_url = rabbitmq_url or settings.RABBITMQ_URL
        self.exchange_name = exchange_name or settings.RABBITMQ_EVENTS_EXCHANGE
        self.queue_name = queue_name or settings.RABBITMQ_NOTIFICATIONS_QUEUE
        self.connected: bool = False
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        self._stop_event.set()

    async def handle_raw_message(self, body: bytes) -> dict:
        event = json.loads(body.decode("utf-8"))
        notification = format_notification(event)
        print(
            f"[Notification Consumer] Received event '{notification['event_type']}' "
            f"from {notification['source']}",
            flush=True,
        )
        await self.manager.broadcast(notification)
        return notification

    async def run(self) -> None:
        """Бесконечный цикл подписки на RabbitMQ с автоматическим переподключением."""
        while not self._stop_event.is_set():
            try:
                connection = await aio_pika.connect_robust(self.rabbitmq_url, timeout=5.0)
                async with connection:
                    channel = await connection.channel()
                    await channel.set_qos(prefetch_count=20)
                    exchange = await channel.declare_exchange(
                        self.exchange_name,
                        ExchangeType.TOPIC,
                        durable=True,
                    )
                    queue = await channel.declare_queue(self.queue_name, durable=True)
                    await queue.bind(exchange, routing_key="#")

                    self.connected = True
                    print(
                        f"[Notification Consumer] Subscribed to '{self.exchange_name}' "
                        f"via queue '{self.queue_name}' (binding='#')",
                        flush=True,
                    )

                    async with queue.iterator() as queue_iter:
                        async for message in queue_iter:
                            if self._stop_event.is_set():
                                break
                            async with message.process(requeue=False):
                                try:
                                    await self.handle_raw_message(message.body)
                                except Exception as e:
                                    print(
                                        f"[Notification Consumer] Error handling message: {e}",
                                        flush=True,
                                    )
                            if self._stop_event.is_set():
                                break

            except asyncio.CancelledError:
                break
            except Exception as e:
                self.connected = False
                if self._stop_event.is_set():
                    break
                print(
                    f"[Notification Consumer] RabbitMQ unavailable ({e}), retrying in 3s...",
                    flush=True,
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    pass

        self.connected = False
        print("[Notification Consumer] Stopped.", flush=True)
