#!/usr/bin/env bash
set -euo pipefail

# Демонстрация Лабораторной работы №5:
# Полная контейнеризация всей распределённой системы через docker compose.
# Проверяет взаимодействие всех 7 контейнеров через единую точку входа Nginx (http://localhost, ws://localhost/ws/notifications).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

BASE_URL="${1:-http://localhost}"
WS_URL="${WS_URL:-ws://localhost/ws/notifications}"
API_URL="$BASE_URL/api/v1"
MAX_SAMPLES="${MAX_SAMPLES:-2}"

export NO_PROXY="${NO_PROXY:-127.0.0.1,localhost}"
export no_proxy="${no_proxy:-127.0.0.1,localhost}"

WS_PID=""
cleanup() {
    if [ -n "$WS_PID" ] && kill -0 "$WS_PID" 2>/dev/null; then
        kill -TERM "$WS_PID" 2>/dev/null || true
        wait "$WS_PID" 2>/dev/null || true
    fi
}
trap cleanup EXIT INT TERM

echo "======================================================================"
echo "ЛАБОРАТОРНАЯ РАБОТА №5: КОНТЕЙНЕРИЗАЦИЯ И DOCKER COMPOSE"
echo "======================================================================"

echo -e "\n[1/6] Статус контейнеров (docker compose ps):"
docker compose ps

echo -e "\n[2/6] Проверка доступности API, gRPC Compute и Notification Service через Nginx:"
curl -sf "$BASE_URL/health" | .venv/bin/python -m json.tool
curl -sf "$API_URL/experiments/compute/status" | .venv/bin/python -m json.tool
curl -sf "http://localhost:8001/health" | .venv/bin/python -m json.tool

echo -e "\n[3/6] Подключение WebSocket-клиента через Nginx ($WS_URL)..."
.venv/bin/python scripts/ws_client.py --url "$WS_URL" &
WS_PID=$!
sleep 1

echo -e "\n[4/6] Авторизация и создание эксперимента (REST API -> PostgreSQL + RabbitMQ):"
TOKEN=$(curl -sf -X POST "$API_URL/auth/login" \
    -H "Content-Type: application/json" \
    -d '{"email":"researcher@mdebench.com","password":"researcherpass"}' \
    | .venv/bin/python -c "import sys, json; print(json.load(sys.stdin)['access_token'])")

NYU_ID=$(curl -sf "$API_URL/datasets" \
    | .venv/bin/python -c "import sys, json; print(next(d['id'] for d in json.load(sys.stdin) if d['name'] == 'NYU-Depth-V2'))")

MODELS_JSON=$(curl -sf "$API_URL/models")
M1_ID=$(echo "$MODELS_JSON" | .venv/bin/python -c "import sys, json; print(next(m['id'] for m in json.load(sys.stdin) if 'Tiny-NYU' in m['name']))")
M2_ID=$(echo "$MODELS_JSON" | .venv/bin/python -c "import sys, json; print(next(m['id'] for m in json.load(sys.stdin) if 'Large-NYU' in m['name']))")

EXP_RES=$(curl -sf -X POST "$API_URL/experiments" \
    -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/json" \
    -d "{\"title\":\"Lab 5 Docker Compose E2E\",\"dataset_id\":$NYU_ID,\"model_ids\":[$M1_ID,$M2_ID]}")
EXP_ID=$(echo "$EXP_RES" | .venv/bin/python -c "import sys, json; print(json.load(sys.stdin)['id'])")
echo "Создан эксперимент #$EXP_ID"

echo -e "\n[5/6] Асинхронный запуск бенчмарка (API -> RabbitMQ -> Worker -> gRPC -> Notification WS):"
curl -sf -X POST "$API_URL/experiments/$EXP_ID/run?max_samples=$MAX_SAMPLES" \
    -H "Authorization: Bearer $TOKEN" | .venv/bin/python -m json.tool

for _ in $(seq 1 120); do
    STATUS=$(curl -sf "$API_URL/experiments/$EXP_ID" \
        | .venv/bin/python -c "import sys, json; print(json.load(sys.stdin)['status'])")
    if [ "$STATUS" = "FINISHED" ] || [ "$STATUS" = "FAILED" ]; then
        break
    fi
    sleep 1
done

sleep 1
echo -e "\n[6/6] Итоговый Leaderboard эксперимента #$EXP_ID:"
curl -sf "$API_URL/experiments/$EXP_ID/leaderboard?sort_by=rmse&order=asc" | .venv/bin/python -m json.tool

echo -e "\n-> Одиночный инференс (событие model.predicted через Nginx -> API -> gRPC -> RabbitMQ -> WS):"
curl -sf -X POST "$API_URL/models/$M1_ID/predict?as_image=false" \
    -H "Authorization: Bearer $TOKEN" \
    -F "file=@data/nyu_depth_v2/extracted/rgb/sample_0000.png;type=image/png" \
    | .venv/bin/python -c "import sys, json; d=json.load(sys.stdin); print('Predicted:', d['model_name'], d['width'], 'x', d['height'], 'time_ms=', round(d['inference_time_ms'], 1))"

sleep 2
echo -e "\n======================================================================"
echo "Демонстрация Лабораторной работы №5 успешно завершена!"
echo "======================================================================"
