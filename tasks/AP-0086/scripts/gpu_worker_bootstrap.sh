#!/usr/bin/env bash
set -euo pipefail

# AP-0086 Mode B Remote CUDA GPU Worker Bootstrap (Provider-Agnostic)
# Connects to the Mode A control plane over an SSH or WireGuard tunnel.
# Strictly enforces Rule 4: ZERO PostgreSQL credentials and ZERO S3 keys on GPU host.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Required/configurable parameters
TUNNEL_MODE="${TUNNEL_MODE:-ssh}"                  # ssh | wireguard | none
CONTROL_PLANE_SSH="${CONTROL_PLANE_SSH:-}"         # e.g. user@control-plane.example.com
CONTROL_PLANE_HOST="${CONTROL_PLANE_HOST:-127.0.0.1}"
SSH_KEY_PATH="${SSH_KEY_PATH:-}"
SSH_PORT="${SSH_PORT:-22}"

REDIS_PORT="${REDIS_PORT:-6379}"
NGINX_PORT="${NGINX_PORT:-8080}"
MINIO_PORT="${MINIO_PORT:-9000}"

GPU_REDIS_USER="${GPU_REDIS_USER:-gpu_worker}"
GPU_REDIS_PASS="${GPU_REDIS_PASS:-gpu_redis_pass}"
GPU_SIGNER_TOKENS="${GPU_SIGNER_TOKENS:-dev-gpu-signer-token}"

USE_DOCKER="${USE_DOCKER:-false}"                  # true -> build/run Dockerfile.gpu; false -> local python
GPU_IMAGE_NAME="${GPU_IMAGE_NAME:-ap0086-gpu-worker:latest}"
GPU_IDLE_SHUTDOWN_SECONDS="${GPU_IDLE_SHUTDOWN_SECONDS:-900}"
TELEMETRY_INTERVAL_SECONDS="${TELEMETRY_INTERVAL_SECONDS:-30}"

# Rule 4: Explicitly scrub any DB or S3 credentials from environment
unset DATABASE_URL DATABASE_SYNC_URL DATABASE_DIRECT_URL
unset POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB
unset S3_ACCESS_KEY S3_SECRET_KEY AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY

export CELERY_WORKER_ROLE="gpu"
export OCR_PROVIDER="${OCR_PROVIDER:-paddle}"
export OCR_USE_GPU="${OCR_USE_GPU:-true}"
export OCR_LANG="${OCR_LANG:-en}"
export PREPROCESS_ENABLED="${PREPROCESS_ENABLED:-true}"
export GPU_SIGNER_TOKENS

if [ "${TUNNEL_MODE}" = "ssh" ]; then
    TARGET_HOST="127.0.0.1"
else
    TARGET_HOST="${CONTROL_PLANE_HOST}"
fi

export INTERNAL_API_BASE_URL="${INTERNAL_API_BASE_URL:-http://${TARGET_HOST}:${NGINX_PORT}}"
export REDIS_URL="redis://${GPU_REDIS_USER}:${GPU_REDIS_PASS}@${TARGET_HOST}:${REDIS_PORT}/0"
export CELERY_BROKER_URL="redis://${GPU_REDIS_USER}:${GPU_REDIS_PASS}@${TARGET_HOST}:${REDIS_PORT}/0"
export CELERY_RESULT_BACKEND="redis://${GPU_REDIS_USER}:${GPU_REDIS_PASS}@${TARGET_HOST}:${REDIS_PORT}/1"

# Control-plane reminder: set S3_PUBLIC_ENDPOINT_URL=http://${TARGET_HOST}:${MINIO_PORT}
# on the API replicas so presigned URLs carry a host header matching this tunnel.

SSH_PID=""
CELERY_PID=""

cleanup() {
    set +e
    if [ -n "${CELERY_PID}" ] && kill -0 "${CELERY_PID}" 2>/dev/null; then
        echo "[gpu-bootstrap] Stopping Celery GPU worker (PID ${CELERY_PID})..."
        kill -TERM "${CELERY_PID}" 2>/dev/null
        wait "${CELERY_PID}" 2>/dev/null || true
    fi
    if [ -n "${SSH_PID}" ] && kill -0 "${SSH_PID}" 2>/dev/null; then
        echo "[gpu-bootstrap] Closing SSH tunnel (PID ${SSH_PID})..."
        kill -TERM "${SSH_PID}" 2>/dev/null
        wait "${SSH_PID}" 2>/dev/null || true
    fi
}
trap cleanup EXIT INT TERM

if [ "${TUNNEL_MODE}" = "ssh" ]; then
    if [ -z "${CONTROL_PLANE_SSH}" ]; then
        echo "[gpu-bootstrap] ERROR: TUNNEL_MODE=ssh requires CONTROL_PLANE_SSH (e.g. ubuntu@host)" >&2
        exit 1
    fi
    SSH_OPTS=(
        -N
        -p "${SSH_PORT}"
        -o ExitOnForwardFailure=yes
        -o ServerAliveInterval=30
        -o ServerAliveCountMax=3
        -L "${REDIS_PORT}:127.0.0.1:${REDIS_PORT}"
        -L "${NGINX_PORT}:127.0.0.1:${NGINX_PORT}"
        -L "${MINIO_PORT}:127.0.0.1:${MINIO_PORT}"
    )
    if [ -n "${SSH_KEY_PATH}" ]; then
        SSH_OPTS+=(-i "${SSH_KEY_PATH}")
    fi
    echo "[gpu-bootstrap] Opening SSH tunnel to ${CONTROL_PLANE_SSH} (ports ${REDIS_PORT}, ${NGINX_PORT}, ${MINIO_PORT})..."
    ssh "${SSH_OPTS[@]}" "${CONTROL_PLANE_SSH}" &
    SSH_PID=$!
    sleep 2
    if ! kill -0 "${SSH_PID}" 2>/dev/null; then
        echo "[gpu-bootstrap] ERROR: SSH tunnel failed to start" >&2
        exit 1
    fi
elif [ "${TUNNEL_MODE}" = "wireguard" ]; then
    echo "[gpu-bootstrap] Using WireGuard peer host ${TARGET_HOST} (ports ${REDIS_PORT}, ${NGINX_PORT}, ${MINIO_PORT})"
else
    echo "[gpu-bootstrap] Tunnel disabled (TUNNEL_MODE=${TUNNEL_MODE}); targeting ${TARGET_HOST}"
fi

log_gpu_telemetry() {
    if command -v nvidia-smi >/dev/null 2>&1; then
        nvidia-smi --query-gpu=timestamp,index,name,utilization.gpu,memory.used,memory.total,temperature.gpu --format=csv,noheader \
            | sed 's/^/[gpu-telemetry] /' || true
    else
        python3 - <<'PY' || true
try:
    import pynvml
    pynvml.nvmlInit()
    count = pynvml.nvmlDeviceGetCount()
    for idx in range(count):
        h = pynvml.nvmlDeviceGetHandleByIndex(idx)
        name = pynvml.nvmlDeviceGetName(h)
        mem = pynvml.nvmlDeviceGetMemoryInfo(h)
        util = pynvml.nvmlDeviceGetUtilizationRates(h)
        print(f"[gpu-telemetry] gpu={idx} name={name} util={util.gpu}% mem={mem.used // (1024*1024)}/{mem.total // (1024*1024)}MiB")
    pynvml.nvmlShutdown()
except Exception:
    print("[gpu-telemetry] nvidia-smi/pynvml unavailable")
PY
    fi
}

query_gpu_queue_depth() {
    python3 - <<'PY' 2>/dev/null || echo "-1"
import os
import redis
r = redis.from_url(os.environ["REDIS_URL"], socket_connect_timeout=2, socket_timeout=2)
print(int(r.llen("q.gpu_ocr") or 0))
PY
}

cd "${PROJECT_ROOT}"
export PYTHONPATH="${PROJECT_ROOT}"

echo "[gpu-bootstrap] Starting Celery GPU worker (queue=q.gpu_ocr, role=${CELERY_WORKER_ROLE}, provider=${OCR_PROVIDER}, use_gpu=${OCR_USE_GPU})..."
log_gpu_telemetry

if [ "${USE_DOCKER}" = "true" ]; then
    docker build -f Dockerfile.gpu -t "${GPU_IMAGE_NAME}" "${PROJECT_ROOT}"
    docker run --rm --gpus all --network host \
        -e CELERY_WORKER_ROLE="${CELERY_WORKER_ROLE}" \
        -e OCR_PROVIDER="${OCR_PROVIDER}" \
        -e OCR_USE_GPU="${OCR_USE_GPU}" \
        -e OCR_LANG="${OCR_LANG}" \
        -e PREPROCESS_ENABLED="${PREPROCESS_ENABLED}" \
        -e INTERNAL_API_BASE_URL="${INTERNAL_API_BASE_URL}" \
        -e GPU_SIGNER_TOKENS="${GPU_SIGNER_TOKENS}" \
        -e REDIS_URL="${REDIS_URL}" \
        -e CELERY_BROKER_URL="${CELERY_BROKER_URL}" \
        -e CELERY_RESULT_BACKEND="${CELERY_RESULT_BACKEND}" \
        "${GPU_IMAGE_NAME}" &
    CELERY_PID=$!
else
    celery -A app.workers.celery_app worker -Q q.gpu_ocr -c 1 --loglevel=INFO &
    CELERY_PID=$!
fi

IDLE_ELAPSED=0
LAST_TELEMETRY=0

while kill -0 "${CELERY_PID}" 2>/dev/null; do
    sleep 5
    LAST_TELEMETRY=$((LAST_TELEMETRY + 5))
    if [ "${LAST_TELEMETRY}" -ge "${TELEMETRY_INTERVAL_SECONDS}" ]; then
        log_gpu_telemetry
        LAST_TELEMETRY=0
    fi

    if [ "${GPU_IDLE_SHUTDOWN_SECONDS}" -gt 0 ]; then
        DEPTH="$(query_gpu_queue_depth)"
        if [ "${DEPTH}" = "0" ]; then
            IDLE_ELAPSED=$((IDLE_ELAPSED + 5))
            if [ "${IDLE_ELAPSED}" -ge "${GPU_IDLE_SHUTDOWN_SECONDS}" ]; then
                echo "[gpu-bootstrap] Idle threshold ${GPU_IDLE_SHUTDOWN_SECONDS}s reached with empty q.gpu_ocr; shutting down cleanly."
                break
            fi
        else
            IDLE_ELAPSED=0
        fi
    fi
done

exit 0
