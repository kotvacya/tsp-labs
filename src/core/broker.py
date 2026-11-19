"""Клиент RabbitMQ для публикации задач бенчмарка и доменных событий (Lab 4)."""

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

import aio_pika
from aio_pika import DeliveryMode, ExchangeType, Message

from src.config import settings
from src.core.exceptions import AppException

logger = logging.getLogger(__name__)


def build_event_envelope(
    event_type: str,
    payload: dict[str, Any],
    user_id: int | None = None,
    source: str = "api-service",
) -> dict[str, Any]:
    """Формирует унифицированный конверт события для публикации в RabbitMQ."""
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": event_type,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "user_id": user_id,
        "payload": payload,
    }


class RabbitMQBroker:
    """Асинхронный клиент-продюсер RabbitMQ (очередь задач и topic exchange событий)."""

    def __init__(
        self,
        url: Optional[str] = None,
        events_exchange: Optional[str] = None,
        benchmark_queue: Optional[str] = None,
    ):
        self.url = url or settings.RABBITMQ_URL
        self.events_exchange_name = events_exchange or settings.RABBITMQ_EVENTS_EXCHANGE
        self.benchmark_queue_name = benchmark_queue or settings.RABBITMQ_BENCHMARK_QUEUE
        self._connection: Optional[aio_pika.abc.AbstractRobustConnection] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    async def _get_connection(self) -> aio_pika.abc.AbstractRobustConnection:
        current_loop = asyncio.get_running_loop()
        if (
            self._connection is not None
            and not self._connection.is_closed
            and self._loop is current_loop
        ):
            return self._connection

        self._connection = await aio_pika.connect_robust(self.url, timeout=3.0)
        self._loop = current_loop
        return self._connection

    async def close(self) -> None:
        if self._connection is not None and not self._connection.is_closed:
            await self._connection.close()
        self._connection = None
        self._loop = None

    async def publish_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        user_id: int | None = None,
        source: str = "api-service",
        strict: bool = False,
    ) -> bool:
        """Публикует событие в topic exchange RabbitMQ для Notification Service."""
        envelope = build_event_envelope(
            event_type=event_type,
            payload=payload,
            user_id=user_id,
            source=source,
        )
        body = json.dumps(envelope, ensure_ascii=False).encode("utf-8")

        try:
            conn = await self._get_connection()
            async with conn.channel() as channel:
                exchange = await channel.declare_exchange(
                    self.events_exchange_name,
                    ExchangeType.TOPIC,
                    durable=True,
                )
                msg = Message(
                    body=body,
                    content_type="application/json",
                    delivery_mode=DeliveryMode.PERSISTENT,
                    message_id=envelope["event_id"],
                    type=event_type,
                )
                await exchange.publish(msg, routing_key=event_type)
            print(f"[RabbitMQ Producer] Event '{event_type}' published (source={source})", flush=True)
            return True
        except Exception as e:
            logger.warning("Failed to publish event '%s' to RabbitMQ: %s", event_type, e)
            print(f"[RabbitMQ Producer] Warning: failed to publish '{event_type}': {e}", flush=True)
            if strict:
                raise AppException(
                    status_code=503,
                    message=f"RabbitMQ broker unavailable: {e}",
                )
            return False

    async def publish_benchmark_task(
        self,
        experiment_id: int,
        user_id: int,
        max_samples: int = 20,
    ) -> str:
        """Ставит задачу выполнения бенчмарка в рабочую очередь RabbitMQ (tasks.benchmark)."""
        task_id = str(uuid.uuid4())
        task_payload = {
            "task_id": task_id,
            "experiment_id": experiment_id,
            "user_id": user_id,
            "max_samples": max_samples,
            "queued_at": datetime.now(timezone.utc).isoformat(),
        }
        body = json.dumps(task_payload, ensure_ascii=False).encode("utf-8")

        try:
            conn = await self._get_connection()
            async with conn.channel() as channel:
                await channel.declare_queue(self.benchmark_queue_name, durable=True)
                msg = Message(
                    body=body,
                    content_type="application/json",
                    delivery_mode=DeliveryMode.PERSISTENT,
                    message_id=task_id,
                )
                await channel.default_exchange.publish(
                    msg,
                    routing_key=self.benchmark_queue_name,
                )
            print(
                f"[RabbitMQ Producer] Task {task_id[:8]} queued -> '{self.benchmark_queue_name}' "
                f"(experiment_id={experiment_id}, max_samples={max_samples})",
                flush=True,
            )
            return task_id
        except Exception as e:
            raise AppException(
                status_code=503,
                message=f"Не удалось поставить задачу в очередь RabbitMQ: {e}",
            )


_broker = RabbitMQBroker()


def get_broker() -> RabbitMQBroker:
    return _broker
