#!/usr/bin/env bash
set -euo pipefail

# Прогон HTTP-сценария Лабораторной работы №4 для уже запущенных сервисов
# (когда gRPC, Benchmark Worker, Notification Service, API и ws_client.py запущены в отдельных терминалах).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

API_PORT="${API_PORT:-8000}"
NOTIF_PORT="${NOTIF_PORT:-8001}"
MAX_SAMPLES="${MAX_SAMPLES:-3}"
API_URL="http://127.0.0.1:$API_PORT/api/v1"

export NO_PROXY="${NO_PROXY:-127.0.0.1,localhost}"
export no_proxy="${no_proxy:-127.0.0.1,localhost}"

echo "======================================================================"
echo "ДЕМО-ЗАПРОСЫ ЛАБ. №4 (К УЖЕ ЗАПУЩЕННЫМ СЕРВИСАМ)"
echo "======================================================================"

echo -e "\n[1/5] Проверка доступности API (:$API_PORT) и Notification Service (:$NOTIF_PORT)..."
curl -sf "http://127.0.0.1:$API_PORT/health" >/dev/null || { echo "Ошибка: API не отвечает на :$API_PORT" >&2; exit 1; }
curl -sf "http://127.0.0.1:$NOTIF_PORT/health" >/dev/null || { echo "Ошибка: Notification Service не отвечает на :$NOTIF_PORT" >&2; exit 1; }
echo "OK — сервисы доступны."

echo -e "\n[2/5] Авторизация и получение ID датасета и моделей..."
TOKEN=$(curl -sf -X POST "$API_URL/auth/login" \
    -H "Content-Type: application/json" \
    -d '{"email":"researcher@mdebench.com","password":"researcherpass"}' \
    | .venv/bin/python -c "import sys, json; print(json.load(sys.stdin)['access_token'])")

NYU_ID=$(curl -sf "$API_URL/datasets" \
    | .venv/bin/python -c "import sys, json; print(next(d['id'] for d in json.load(sys.stdin) if d['name'] == 'NYU-Depth-V2'))")

MODELS_JSON=$(curl -sf "$API_URL/models")
M1_ID=$(echo "$MODELS_JSON" | .venv/bin/python -c "import sys, json; print(next(m['id'] for m in json.load(sys.stdin) if 'Tiny-NYU' in m['name']))")
M2_ID=$(echo "$MODELS_JSON" | .venv/bin/python -c "import sys, json; print(next(m['id'] for m in json.load(sys.stdin) if 'Large-NYU' in m['name']))")

echo -e "\n[3/5] Создание эксперимента (POST /api/v1/experiments)..."
EXP_RES=$(curl -sf -X POST "$API_URL/experiments" \
    -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/json" \
    -d "{\"title\":\"Lab 4 Async Stream Demo\",\"dataset_id\":$NYU_ID,\"model_ids\":[$M1_ID,$M2_ID]}")
EXP_ID=$(echo "$EXP_RES" | .venv/bin/python -c "import sys, json; print(json.load(sys.stdin)['id'])")
echo "Создан эксперимент #$EXP_ID"

echo -e "\n[4/5] Асинхронный запуск бенчмарка (POST /api/v1/experiments/$EXP_ID/run?max_samples=$MAX_SAMPLES)..."
QUEUE_RESP=$(curl -sf -X POST "$API_URL/experiments/$EXP_ID/run?max_samples=$MAX_SAMPLES" \
    -H "Authorization: Bearer $TOKEN")
echo "Мгновенный ответ API Service:"
echo "$QUEUE_RESP" | .venv/bin/python -m json.tool

echo -e "\n[5/5] Ожидание завершения фонового расчёта (прогресс смотри в терминале ws_client.py)..."
for _ in $(seq 1 120); do
    STATUS=$(curl -sf "$API_URL/experiments/$EXP_ID" \
        | .venv/bin/python -c "import sys, json; print(json.load(sys.stdin)['status'])")
    if [ "$STATUS" = "FINISHED" ] || [ "$STATUS" = "FAILED" ]; then
        break
    fi
    sleep 1
done

echo -e "\n-> Итоговый Leaderboard эксперимента #$EXP_ID:"
curl -sf "$API_URL/experiments/$EXP_ID/leaderboard?sort_by=rmse&order=asc" | .venv/bin/python -m json.tool

echo -e "\n-> Одиночный инференс (событие model.predicted):"
curl -sf -X POST "$API_URL/models/$M1_ID/predict?as_image=false" \
    -H "Authorization: Bearer $TOKEN" \
    -F "file=@data/nyu_depth_v2/extracted/rgb/sample_0000.png;type=image/png" \
    | .venv/bin/python -c "import sys, json; d=json.load(sys.stdin); print('Predicted:', d['model_name'], d['width'], 'x', d['height'], 'time_ms=', round(d['inference_time_ms'], 1))"

echo -e "\n======================================================================"
echo "Готово!"
echo "======================================================================"
