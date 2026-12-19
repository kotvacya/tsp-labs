#!/usr/bin/env bash
set -euo pipefail

# Демонстрация Лабораторной работы №4:
# Отдельные процессы:
#   1. gRPC Compute Service (src/grpc_service/server.py)
#   2. Benchmark Worker     (src/worker/benchmark_worker.py)
#   3. Notification Service (src/notification_service/server.py)
#   4. API Service          (uvicorn src.main:app)
#   5. WebSocket Client     (scripts/ws_client.py)
# Инфраструктура: PostgreSQL + RabbitMQ (docker compose up -d db rabbitmq)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

API_PORT="${API_PORT:-8000}"
NOTIF_PORT="${NOTIF_PORT:-8001}"
GRPC_PORT="${GRPC_PORT:-50051}"
MAX_SAMPLES="${MAX_SAMPLES:-3}"

export DATABASE_URL="${DATABASE_URL:-postgresql+asyncpg://postgres:postgres@localhost:5432/tspy_db}"
export GRPC_COMPUTE_HOST="${GRPC_COMPUTE_HOST:-127.0.0.1}"
export GRPC_COMPUTE_PORT="$GRPC_PORT"
export RABBITMQ_URL="${RABBITMQ_URL:-amqp://guest:guest@localhost:5672/}"
export NOTIFICATION_PORT="$NOTIF_PORT"
export NO_PROXY="${NO_PROXY:-127.0.0.1,localhost}"
export no_proxy="${no_proxy:-127.0.0.1,localhost}"

PIDS=()
cleanup() {
    echo -e "\n[DEMO] Остановка фоновых процессов..."
    for pid in "${PIDS[@]}"; do
        if kill -0 "$pid" 2>/dev/null; then
            kill -TERM "$pid" 2>/dev/null || true
        fi
    done
    sleep 1
    for pid in "${PIDS[@]}"; do
        if kill -0 "$pid" 2>/dev/null; then
            kill -KILL "$pid" 2>/dev/null || true
        fi
    done
    wait "${PIDS[@]}" 2>/dev/null || true
    echo "[DEMO] Все процессы остановлены."
}
trap cleanup EXIT INT TERM

echo "======================================================================"
echo "ЛАБОРАТОРНАЯ РАБОТА №4: RABBITMQ + NOTIFICATION SERVICE + WEBSOCKET"
echo "======================================================================"

echo -e "\n[1/6] Запуск PostgreSQL и RabbitMQ через docker compose..."
docker compose up -d db rabbitmq

echo -n "Ожидание готовности RabbitMQ (localhost:5672)..."
until .venv/bin/python -c "import socket; s=socket.create_connection(('127.0.0.1', 5672), 1); s.close()" 2>/dev/null; do
    echo -n "."
    sleep 1
done
echo " OK"

echo -e "\n[2/6] Применение миграций Alembic..."
.venv/bin/alembic upgrade head

echo -e "\n[3/6] Запуск отдельных процессов сервисов..."
.venv/bin/python src/grpc_service/server.py > >(sed 's/^/[gRPC]   /') 2>&1 &
PIDS+=($!)

.venv/bin/python src/worker/benchmark_worker.py > >(sed 's/^/[Worker] /') 2>&1 &
PIDS+=($!)

.venv/bin/python src/notification_service/server.py > >(sed 's/^/[Notif]  /') 2>&1 &
PIDS+=($!)

.venv/bin/uvicorn src.main:app --host 127.0.0.1 --port "$API_PORT" > >(sed 's/^/[API]    /') 2>&1 &
PIDS+=($!)

echo -n "Ожидание готовности API (:$API_PORT) и Notification Service (:$NOTIF_PORT)..."
until curl -sf "http://127.0.0.1:$API_PORT/health" >/dev/null && curl -sf "http://127.0.0.1:$NOTIF_PORT/health" >/dev/null; do
    echo -n "."
    sleep 1
done
echo " OK"

# Даём Notification Consumer секунду на подписку в RabbitMQ
sleep 1

echo -e "\n[4/6] Запуск клиентского WebSocket-приложения (отдельный процесс)..."
.venv/bin/python scripts/ws_client.py --url "ws://127.0.0.1:$NOTIF_PORT/ws/notifications" &
PIDS+=($!)
sleep 1

echo -e "\n[5/6] Выполнение пользовательских HTTP-запросов к API Service..."
API_URL="http://127.0.0.1:$API_PORT/api/v1"

TOKEN=$(curl -sf -X POST "$API_URL/auth/login" \
    -H "Content-Type: application/json" \
    -d '{"email":"researcher@mdebench.com","password":"researcherpass"}' \
    | .venv/bin/python -c "import sys, json; print(json.load(sys.stdin)['access_token'])")

NYU_ID=$(curl -sf "$API_URL/datasets" \
    | .venv/bin/python -c "import sys, json; print(next(d['id'] for d in json.load(sys.stdin) if d['name'] == 'NYU-Depth-V2'))")

MODELS_JSON=$(curl -sf "$API_URL/models")
M1_ID=$(echo "$MODELS_JSON" | .venv/bin/python -c "import sys, json; print(next(m['id'] for m in json.load(sys.stdin) if 'Tiny-NYU' in m['name']))")
M2_ID=$(echo "$MODELS_JSON" | .venv/bin/python -c "import sys, json; print(next(m['id'] for m in json.load(sys.stdin) if 'Large-NYU' in m['name']))")

echo "-> POST /api/v1/experiments (создание эксперимента)"
EXP_RES=$(curl -sf -X POST "$API_URL/experiments" \
    -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/json" \
    -d "{\"title\":\"Lab 4 Async Stream Demo\",\"dataset_id\":$NYU_ID,\"model_ids\":[$M1_ID,$M2_ID]}")
EXP_ID=$(echo "$EXP_RES" | .venv/bin/python -c "import sys, json; print(json.load(sys.stdin)['id'])")

echo "-> POST /api/v1/experiments/$EXP_ID/run?max_samples=$MAX_SAMPLES (асинхронная постановка в RabbitMQ)"
QUEUE_RESP=$(curl -sf -X POST "$API_URL/experiments/$EXP_ID/run?max_samples=$MAX_SAMPLES" \
    -H "Authorization: Bearer $TOKEN")
echo "Мгновенный ответ API Service:"
echo "$QUEUE_RESP" | .venv/bin/python -m json.tool

echo -e "\n[6/6] Ожидание завершения фонового расчёта (уведомления идут в реальном времени по WebSocket)..."
for _ in $(seq 1 120); do
    STATUS=$(curl -sf "$API_URL/experiments/$EXP_ID" \
        | .venv/bin/python -c "import sys, json; print(json.load(sys.stdin)['status'])")
    if [ "$STATUS" = "FINISHED" ] || [ "$STATUS" = "FAILED" ]; then
        break
    fi
    sleep 1
done

sleep 1
echo -e "\n-> Итоговый Leaderboard эксперимента #$EXP_ID:"
curl -sf "$API_URL/experiments/$EXP_ID/leaderboard?sort_by=rmse&order=asc" | .venv/bin/python -m json.tool

echo -e "\n-> Демонстрация одиночного инференса (событие model.predicted):"
curl -sf -X POST "$API_URL/models/$M1_ID/predict?as_image=false" \
    -H "Authorization: Bearer $TOKEN" \
    -F "file=@data/nyu_depth_v2/extracted/rgb/sample_0000.png;type=image/png" \
    | .venv/bin/python -c "import sys, json; d=json.load(sys.stdin); print('Predicted:', d['model_name'], d['width'], 'x', d['height'], 'time_ms=', round(d['inference_time_ms'], 1))"

sleep 2
echo -e "\n======================================================================"
echo "Демонстрация Лабораторной работы №4 успешно завершена!"
echo "======================================================================"
