"""Преобразование сырых доменных событий RabbitMQ в уведомления для пользователей."""

import uuid
from datetime import datetime, timezone
from typing import Any


def format_notification(event: dict[str, Any]) -> dict[str, Any]:
    """Преобразует конверт события из RabbitMQ в структурированное пользовательское уведомление."""
    event_type = event.get("event_type", "unknown")
    payload = event.get("payload") or {}
    user_id = event.get("user_id")
    timestamp = event.get("timestamp") or datetime.now(timezone.utc).isoformat()
    notification_id = event.get("event_id") or str(uuid.uuid4())
    source = event.get("source", "system")

    level = "info"
    title = f"Событие: {event_type}"
    message = str(payload)
    progress_percent: float | None = None

    if event_type == "experiment.created":
        models = ", ".join(payload.get("model_names") or [])
        title = f"Создан эксперимент #{payload.get('experiment_id')}"
        message = (
            f"Эксперимент «{payload.get('title')}» на датасете {payload.get('dataset_name')} "
            f"(модели: {models})"
        )

    elif event_type == "experiment.queued":
        title = f"Эксперимент #{payload.get('experiment_id')} поставлен в очередь"
        message = (
            f"Задача «{payload.get('title')}» принята в работу (RabbitMQ). "
            f"Моделей: {payload.get('models_count')}, кадров: {payload.get('max_samples')}."
        )

    elif event_type == "experiment.started":
        title = f"Запущен расчёт эксперимента #{payload.get('experiment_id')}"
        message = (
            f"Воркер начал вычисление «{payload.get('title')}» на {payload.get('dataset_name')} "
            f"({payload.get('models_count')} моделей × {payload.get('total_samples')} кадров)."
        )

    elif event_type == "experiment.progress":
        stage = payload.get("stage")
        m_idx = payload.get("model_index", 1)
        m_total = max(payload.get("total_models", 1), 1)
        s_done = payload.get("completed_samples", 0)
        s_total = max(payload.get("total_samples", 1), 1)
        total_steps = m_total * s_total
        done_steps = (m_idx - 1) * s_total + s_done
        progress_percent = round((done_steps / total_steps) * 100.0, 1)

        title = f"Прогресс эксперимента #{payload.get('experiment_id')} ({progress_percent}%)"
        if stage == "sample_done":
            message = (
                f"[{m_idx}/{m_total}] {payload.get('model_name')}: "
                f"кадр {s_done}/{s_total} "
                f"(RMSE={payload.get('rmse')}, Delta1={payload.get('delta_1')}, "
                f"{payload.get('inference_time_ms')} ms)"
            )
        else:
            message = payload.get("message") or f"[{m_idx}/{m_total}] Подготовка модели {payload.get('model_name')}"

    elif event_type == "experiment.model_finished":
        run_status = payload.get("run_status", "COMPLETED")
        if run_status == "FAILED":
            level = "error"
            title = f"Ошибка модели {payload.get('model_name')}"
            message = f"Эксперимент #{payload.get('experiment_id')}: {payload.get('error_message')}"
        else:
            level = "success"
            title = f"Модель {payload.get('model_name')} завершена"
            message = (
                f"Эксперимент #{payload.get('experiment_id')}: "
                f"mean RMSE={payload.get('mean_rmse')}, "
                f"Delta1={payload.get('mean_delta_1')}, "
                f"avg={payload.get('avg_inference_time_ms')} ms"
            )

    elif event_type == "experiment.completed":
        level = "success"
        progress_percent = 100.0
        title = f"Эксперимент #{payload.get('experiment_id')} завершён"
        best_model = payload.get("best_model_name")
        best_info = (
            f" Лидер: {best_model} (RMSE={payload.get('best_rmse')}, Delta1={payload.get('best_delta_1')})."
            if best_model
            else ""
        )
        duration = payload.get("duration_seconds")
        dur_info = f" Время: {duration}с." if duration is not None else ""
        message = (
            f"Бенчмарк «{payload.get('title')}» выполнен "
            f"({payload.get('models_completed')}/{payload.get('models_total')} моделей).{best_info}{dur_info}"
        )

    elif event_type == "experiment.failed":
        level = "error"
        title = f"Сбой эксперимента #{payload.get('experiment_id')}"
        message = f"Эксперимент «{payload.get('title')}» завершился с ошибкой: {payload.get('error', 'см. логи')}"

    elif event_type == "model.predicted":
        level = "success"
        title = f"Инференс модели {payload.get('model_name')}"
        message = (
            f"Карта глубины для «{payload.get('filename')}» ({payload.get('width')}x{payload.get('height')}) "
            f"построена за {payload.get('inference_time_ms')} ms "
            f"[глубина: {payload.get('min_depth_meters')}м – {payload.get('max_depth_meters')}м]"
        )

    elif event_type == "model.created":
        title = f"Зарегистрирована модель {payload.get('model_name')}"
        message = f"Архитектура {payload.get('architecture')} ({payload.get('backbone')}), id={payload.get('model_id')}"

    elif event_type == "dataset.created":
        title = f"Добавлен датасет {payload.get('dataset_name')}"
        message = f"Зарегистрирован датасет id={payload.get('dataset_id')} ({payload.get('total_samples')} кадров)"

    return {
        "id": notification_id,
        "event_type": event_type,
        "level": level,
        "title": title,
        "message": message,
        "user_id": user_id,
        "source": source,
        "timestamp": timestamp,
        "progress_percent": progress_percent,
        "data": payload,
    }
