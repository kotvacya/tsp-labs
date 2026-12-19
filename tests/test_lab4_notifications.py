import json
from concurrent import futures
from pathlib import Path
from typing import Any

import grpc
import pytest
from fastapi.testclient import TestClient
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.config import settings
from src.core.broker import build_event_envelope
from src.core.exceptions import AppException
from src.core.grpc_client import GrpcComputeClient
from src.core.seed import seed_initial_data
from src.grpc_gen import benchmark_pb2_grpc
from src.grpc_service.service import BenchmarkComputeServicer
from src.models import MetricRecord
from src.notification_service.consumer import RabbitMQNotificationConsumer
from src.notification_service.formatter import format_notification
from src.notification_service.manager import ConnectionManager
from src.notification_service.server import app as notif_app, consumer as server_consumer, manager as server_manager
from src.worker.benchmark_worker import process_benchmark_task


class CapturingBroker:
    """In-memory заглушка брокера RabbitMQ для проверки публикуемых задач и событий."""

    def __init__(self, fail_task: bool = False):
        self.fail_task = fail_task
        self.tasks: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []

    async def publish_benchmark_task(self, experiment_id: int, user_id: int, max_samples: int = 20) -> str:
        if self.fail_task:
            raise AppException(status_code=503, message="RabbitMQ unreachable")
        task_id = f"task-{len(self.tasks) + 1}"
        self.tasks.append(
            {
                "task_id": task_id,
                "experiment_id": experiment_id,
                "user_id": user_id,
                "max_samples": max_samples,
            }
        )
        return task_id

    async def publish_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        user_id: int | None = None,
        source: str = "api-service",
        strict: bool = False,
    ) -> bool:
        self.events.append(
            build_event_envelope(
                event_type=event_type,
                payload=payload,
                user_id=user_id,
                source=source,
            )
        )
        return True


def test_format_notification_variants():
    ev_queued = build_event_envelope(
        "experiment.queued",
        {"experiment_id": 5, "title": "NYU Run", "models_count": 2, "max_samples": 10},
        user_id=1,
    )
    n_queued = format_notification(ev_queued)
    assert n_queued["level"] == "info"
    assert "#5" in n_queued["title"]
    assert "RabbitMQ" in n_queued["message"]

    ev_prog = build_event_envelope(
        "experiment.progress",
        {
            "experiment_id": 5,
            "stage": "sample_done",
            "model_name": "IEBins-Tiny",
            "model_index": 1,
            "total_models": 2,
            "completed_samples": 2,
            "total_samples": 4,
            "rmse": 0.412,
            "delta_1": 0.91,
            "inference_time_ms": 120.5,
        },
        user_id=1,
        source="benchmark-worker",
    )
    n_prog = format_notification(ev_prog)
    assert n_prog["progress_percent"] == 25.0
    assert "2/4" in n_prog["message"]
    assert "0.412" in n_prog["message"]

    ev_done = build_event_envelope(
        "experiment.completed",
        {
            "experiment_id": 5,
            "title": "NYU Run",
            "models_completed": 2,
            "models_total": 2,
            "best_model_name": "IEBins-Large",
            "best_rmse": 0.355,
            "best_delta_1": 0.94,
            "duration_seconds": 3.4,
        },
        user_id=1,
        source="benchmark-worker",
    )
    n_done = format_notification(ev_done)
    assert n_done["level"] == "success"
    assert n_done["progress_percent"] == 100.0
    assert "IEBins-Large" in n_done["message"]


@pytest.mark.asyncio
async def test_notification_consumer_and_websocket_delivery(monkeypatch):
    async def noop_run():
        return None

    monkeypatch.setattr(server_consumer, "run", noop_run)
    server_manager._connections.clear()
    server_manager._history.clear()

    with TestClient(notif_app) as tc:
        health = tc.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        with tc.websocket_connect("/ws/notifications?user_id=42") as ws_42, tc.websocket_connect(
            "/ws/notifications"
        ) as ws_all:
            ws_all.send_text("ping")
            assert ws_all.receive_json() == {"type": "pong"}

            # Отправляем событие только для user_id=42 через consumer
            local_consumer = RabbitMQNotificationConsumer(manager=server_manager)
            raw_for_42 = json.dumps(
                build_event_envelope(
                    "model.predicted",
                    {
                        "model_id": 1,
                        "model_name": "IEBins-Tiny",
                        "filename": "frame.png",
                        "width": 640,
                        "height": 480,
                        "min_depth_meters": 0.8,
                        "max_depth_meters": 5.4,
                        "inference_time_ms": 85.2,
                    },
                    user_id=42,
                )
            ).encode("utf-8")
            await local_consumer.handle_raw_message(raw_for_42)

            msg_42 = ws_42.receive_json()
            msg_all = ws_all.receive_json()
            assert msg_42["event_type"] == "model.predicted"
            assert "IEBins-Tiny" in msg_42["title"]
            assert msg_all["id"] == msg_42["id"]

            # Событие для user_id=99 не должно прийти клиенту ws_42, но придёт ws_all
            raw_for_99 = json.dumps(
                build_event_envelope(
                    "experiment.created",
                    {
                        "experiment_id": 7,
                        "title": "Other user exp",
                        "dataset_name": "KITTI",
                        "model_names": ["UniDepth"],
                    },
                    user_id=99,
                )
            ).encode("utf-8")
            await local_consumer.handle_raw_message(raw_for_99)

            msg_all_2 = ws_all.receive_json()
            assert msg_all_2["event_type"] == "experiment.created"
            assert msg_all_2["user_id"] == 99

        hist_res = tc.get("/notifications/history?user_id=42")
        assert hist_res.status_code == 200
        assert len(hist_res.json()) == 1


@pytest.mark.asyncio
async def test_async_experiment_run_queues_and_rolls_back_on_broker_failure(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    await seed_initial_data(db_session)

    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": "researcher@mdebench.com", "password": "researcherpass"},
    )
    headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}

    datasets = (await client.get("/api/v1/datasets")).json()
    models = (await client.get("/api/v1/models")).json()

    broker_ok = CapturingBroker()
    monkeypatch.setattr("src.services.experiment_service.get_broker", lambda: broker_ok)

    create_res = await client.post(
        "/api/v1/experiments",
        json={
            "title": "Async Queued Benchmark",
            "dataset_id": datasets[0]["id"],
            "model_ids": [models[0]["id"]],
        },
        headers=headers,
    )
    assert create_res.status_code == 201
    exp_id = create_res.json()["id"]
    assert any(e["event_type"] == "experiment.created" for e in broker_ok.events)

    # Запуск с async_mode=true (по умолчанию)
    queue_res = await client.post(f"/api/v1/experiments/{exp_id}/run?max_samples=2", headers=headers)
    assert queue_res.status_code == 202
    queued_data = queue_res.json()
    assert queued_data["status"] == "QUEUED"
    assert queued_data["model_runs"][0]["run_status"] == "QUEUED"
    assert len(broker_ok.tasks) == 1
    assert broker_ok.tasks[0]["experiment_id"] == exp_id
    assert any(e["event_type"] == "experiment.queued" for e in broker_ok.events)

    # Проверка отката статуса в PENDING, если RabbitMQ недоступен
    exp2_res = await client.post(
        "/api/v1/experiments",
        json={
            "title": "Broker Failure Rollback",
            "dataset_id": datasets[0]["id"],
            "model_ids": [models[0]["id"]],
        },
        headers=headers,
    )
    exp2_id = exp2_res.json()["id"]

    broker_down = CapturingBroker(fail_task=True)
    monkeypatch.setattr("src.services.experiment_service.get_broker", lambda: broker_down)

    fail_res = await client.post(f"/api/v1/experiments/{exp2_id}/run?max_samples=2", headers=headers)
    assert fail_res.status_code == 503

    after_fail = await client.get(f"/api/v1/experiments/{exp2_id}")
    assert after_fail.status_code == 200
    assert after_fail.json()["status"] == "PENDING"


@pytest.mark.asyncio
async def test_worker_streams_grpc_and_publishes_progress_events(client: AsyncClient, db_session: AsyncSession):
    # Поднимаем тестовый gRPC сервер на отдельном порту 50056
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    benchmark_pb2_grpc.add_BenchmarkComputeServiceServicer_to_server(
        BenchmarkComputeServicer(root_dir=Path.cwd()), server
    )
    port = server.add_insecure_port("127.0.0.1:50056")
    server.start()

    try:
        await seed_initial_data(db_session)

        login_res = await client.post(
            "/api/v1/auth/login",
            json={"email": "researcher@mdebench.com", "password": "researcherpass"},
        )
        headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}

        datasets = (await client.get("/api/v1/datasets")).json()
        nyu = next(d for d in datasets if "NYU" in d["name"])
        models = (await client.get("/api/v1/models")).json()

        exp_res = await client.post(
            "/api/v1/experiments",
            json={
                "title": "Worker Streaming E2E",
                "dataset_id": nyu["id"],
                "model_ids": [models[0]["id"]],
            },
            headers=headers,
        )
        exp_id = exp_res.json()["id"]
        user_id = exp_res.json()["user_id"]

        # Убеждаемся, что изменения видны новой сессии воркера
        await db_session.commit()

        test_engine = create_async_engine(settings.TEST_DATABASE_URL, echo=False)
        worker_session_factory = async_sessionmaker(
            bind=test_engine, class_=AsyncSession, expire_on_commit=False
        )
        broker = CapturingBroker()
        grpc_client = GrpcComputeClient(host="127.0.0.1", port=port)

        try:
            await process_benchmark_task(
                task_data={"task_id": "test-task-1", "experiment_id": exp_id, "user_id": user_id, "max_samples": 2},
                grpc_client=grpc_client,
                broker=broker,
                session_factory=worker_session_factory,
            )
        finally:
            await test_engine.dispose()

        event_types = [ev["event_type"] for ev in broker.events]
        assert event_types[0] == "experiment.started"
        assert event_types.count("experiment.progress") == 3  # 1 MODEL_STARTED + 2 SAMPLE_DONE
        assert "experiment.model_finished" in event_types
        assert event_types[-1] == "experiment.completed"

        # Форматируем все события через Notification Formatter
        notifications = [format_notification(ev) for ev in broker.events]
        assert notifications[-1]["level"] == "success"
        assert notifications[-1]["progress_percent"] == 100.0

        # Проверяем сохранение результатов в БД
        exp_after = await client.get(f"/api/v1/experiments/{exp_id}")
        assert exp_after.status_code == 200
        exp_json = exp_after.json()
        assert exp_json["status"] == "FINISHED"
        assert exp_json["model_runs"][0]["run_status"] == "COMPLETED"
        assert exp_json["model_runs"][0]["mean_rmse"] > 0

        metric_count = await db_session.scalar(select(func.count()).select_from(MetricRecord))
        assert metric_count == 2
    finally:
        server.stop(grace=0)
