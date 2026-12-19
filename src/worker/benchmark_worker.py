"""Фоновый воркер очереди задач RabbitMQ (tasks.benchmark -> gRPC Compute -> PostgreSQL & Events)."""

import asyncio
import json
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# Ensure project root is in sys.path when executed as a script
root_dir = Path(__file__).resolve().parent.parent.parent
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

import aio_pika
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.config import settings
from src.core.broker import RabbitMQBroker, get_broker
from src.core.grpc_client import GrpcComputeClient, get_grpc_client
from src.database import AsyncSessionLocal
from src.repositories.dataset_repo import DatasetRepository
from src.services.experiment_service import BenchmarkExperimentService


async def process_benchmark_task(
    task_data: dict[str, Any],
    grpc_client: Optional[GrpcComputeClient] = None,
    broker: Optional[RabbitMQBroker] = None,
    session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
) -> None:
    """Выполняет одну задачу бенчмарка из очереди RabbitMQ со стримингом прогресса."""
    experiment_id = int(task_data["experiment_id"])
    max_samples = int(task_data.get("max_samples", 20))
    task_id = task_data.get("task_id", "unknown")

    client = grpc_client or get_grpc_client()
    active_broker = broker or get_broker()
    mk_session = session_factory or AsyncSessionLocal

    print(
        f"\n[Benchmark Worker] Processing task {str(task_id)[:8]} "
        f"(experiment_id={experiment_id}, max_samples={max_samples})",
        flush=True,
    )

    async with mk_session() as db:
        service = BenchmarkExperimentService(db)
        dataset_repo = DatasetRepository(db)

        exp = await service.get_experiment(experiment_id)
        dataset = await dataset_repo.get_with_samples(exp.dataset_id)
        if not dataset:
            raise RuntimeError(f"Dataset id={exp.dataset_id} not found")

        await service._reset_runs_and_metrics(exp, target_status="RUNNING", mark_started=True)
        models_payload, samples_payload = service._build_grpc_payloads(exp, dataset)
        sample_id_by_index = {s.sample_index: s.id for s in dataset.samples}
        await db.commit()

        actual_samples = min(max_samples, len(samples_payload)) if max_samples > 0 else len(samples_payload)
        await active_broker.publish_event(
            event_type="experiment.started",
            user_id=exp.user_id,
            source="benchmark-worker",
            payload={
                "task_id": task_id,
                "experiment_id": exp.id,
                "title": exp.title,
                "dataset_name": dataset.name,
                "models_count": len(models_payload),
                "total_samples": actual_samples,
            },
        )

        try:
            async for event in client.execute_benchmark_stream(
                experiment_id=exp.id,
                dataset_id=dataset.id,
                dataset_name=dataset.name,
                dataset_storage_dir=dataset.storage_dir,
                models=models_payload,
                samples=samples_payload,
                max_samples=max_samples,
            ):
                etype = event.event_type

                if etype == "MODEL_STARTED":
                    print(f"[Benchmark Worker]   -> {event.message}", flush=True)
                    await active_broker.publish_event(
                        event_type="experiment.progress",
                        user_id=exp.user_id,
                        source="benchmark-worker",
                        payload={
                            "experiment_id": exp.id,
                            "title": exp.title,
                            "stage": "model_started",
                            "model_id": event.model_id,
                            "model_name": event.model_name,
                            "model_index": event.model_index,
                            "total_models": event.total_models,
                            "completed_samples": 0,
                            "total_samples": event.total_samples,
                            "message": event.message,
                        },
                    )

                elif etype == "SAMPLE_DONE":
                    sm = event.latest_sample
                    print(
                        f"[Benchmark Worker]   -> {event.message} "
                        f"(RMSE={sm.rmse:.4f}, {sm.inference_time_ms:.1f}ms)",
                        flush=True,
                    )
                    await active_broker.publish_event(
                        event_type="experiment.progress",
                        user_id=exp.user_id,
                        source="benchmark-worker",
                        payload={
                            "experiment_id": exp.id,
                            "title": exp.title,
                            "stage": "sample_done",
                            "model_id": event.model_id,
                            "model_name": event.model_name,
                            "model_index": event.model_index,
                            "total_models": event.total_models,
                            "completed_samples": event.completed_samples,
                            "total_samples": event.total_samples,
                            "rmse": round(sm.rmse, 4),
                            "delta_1": round(sm.delta_1, 4),
                            "inference_time_ms": round(sm.inference_time_ms, 1),
                            "message": event.message,
                        },
                    )

                elif etype in ("MODEL_FINISHED", "MODEL_FAILED"):
                    res = event.model_result
                    service.apply_model_result(db, exp, res, sample_id_by_index)
                    await db.commit()
                    print(f"[Benchmark Worker]   -> {event.message}", flush=True)
                    await active_broker.publish_event(
                        event_type="experiment.model_finished",
                        user_id=exp.user_id,
                        source="benchmark-worker",
                        payload={
                            "experiment_id": exp.id,
                            "title": exp.title,
                            "model_id": res.model_id,
                            "model_name": res.model_name,
                            "run_status": res.run_status,
                            "error_message": res.error_message,
                            "mean_rmse": round(res.mean_rmse, 4),
                            "mean_silog": round(res.mean_silog, 2),
                            "mean_absrel": round(res.mean_absrel, 4),
                            "mean_delta_1": round(res.mean_delta_1, 4),
                            "avg_inference_time_ms": round(res.avg_inference_time_ms, 1),
                            "model_index": event.model_index,
                            "total_models": event.total_models,
                        },
                    )

                elif etype == "BENCHMARK_FINISHED":
                    all_failed = (
                        all(r.run_status == "FAILED" for r in exp.model_runs)
                        if exp.model_runs
                        else False
                    )
                    exp.status = "FAILED" if all_failed else "FINISHED"
                    exp.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    await db.commit()

                    finished_exp = await service.get_experiment(experiment_id)
                    summary = service.summarize_experiment_completion(finished_exp)
                    summary["duration_seconds"] = round(event.final_response.total_duration_seconds, 2)

                    final_event = "experiment.failed" if finished_exp.status == "FAILED" else "experiment.completed"
                    await active_broker.publish_event(
                        event_type=final_event,
                        user_id=finished_exp.user_id,
                        source="benchmark-worker",
                        payload=summary,
                    )
                    print(
                        f"[Benchmark Worker] Experiment #{experiment_id} -> {finished_exp.status} "
                        f"in {summary['duration_seconds']}s",
                        flush=True,
                    )

        except Exception as e:
            exp.status = "FAILED"
            exp.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            for r in exp.model_runs:
                if r.run_status in ("RUNNING", "QUEUED"):
                    r.run_status = "FAILED"
            await db.commit()
            await active_broker.publish_event(
                event_type="experiment.failed",
                user_id=exp.user_id,
                source="benchmark-worker",
                payload={
                    "experiment_id": exp.id,
                    "title": exp.title,
                    "error": str(e),
                },
            )
            print(f"[Benchmark Worker] Experiment #{experiment_id} FAILED: {e}", flush=True)
            raise


async def run_worker() -> None:
    """Запускает бесконечный цикл обработки очереди задач RabbitMQ с реконнектом."""
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()

    def _request_shutdown() -> None:
        stop_event.set()
        if main_task is not None:
            main_task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_shutdown)
        except NotImplementedError:
            pass

    print("=" * 65, flush=True)
    print("[Benchmark Worker] Starting RabbitMQ worker", flush=True)
    print(f"[Benchmark Worker] Broker URL: {settings.RABBITMQ_URL}", flush=True)
    print(f"[Benchmark Worker] Queue: {settings.RABBITMQ_BENCHMARK_QUEUE}", flush=True)
    print(
        f"[Benchmark Worker] gRPC Compute: {settings.GRPC_COMPUTE_HOST}:{settings.GRPC_COMPUTE_PORT}",
        flush=True,
    )
    print("=" * 65, flush=True)

    connection = None
    while not stop_event.is_set():
        try:
            connection = await aio_pika.connect_robust(settings.RABBITMQ_URL, timeout=5.0)
            async with connection:
                channel = await connection.channel()
                await channel.set_qos(prefetch_count=1)
                queue = await channel.declare_queue(settings.RABBITMQ_BENCHMARK_QUEUE, durable=True)

                print(
                    f"[Benchmark Worker] Connected & listening on '{settings.RABBITMQ_BENCHMARK_QUEUE}'...",
                    flush=True,
                )

                async with queue.iterator() as queue_iter:
                    async for message in queue_iter:
                        if stop_event.is_set():
                            break
                        async with message.process(requeue=False):
                            try:
                                task_data = json.loads(message.body.decode("utf-8"))
                                await process_benchmark_task(task_data)
                            except Exception as e:
                                print(f"[Benchmark Worker] Error handling task: {e}", flush=True)
                        if stop_event.is_set():
                            break

        except asyncio.CancelledError:
            break
        except Exception as e:
            if stop_event.is_set():
                break
            print(f"[Benchmark Worker] RabbitMQ connection error: {e}. Retrying in 3s...", flush=True)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                pass

    await get_broker().close()
    print("[Benchmark Worker] Stopped.", flush=True)


if __name__ == "__main__":
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        pass
