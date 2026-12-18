#!/usr/bin/env bash
# Forcecon STEP-to-2D (V3 AAG) Linux Production Docker Deployment Helper
# - Auto-initializes .env with secure random secrets on first run
# - Auto-detects NVIDIA GPU + Docker NVIDIA runtime and applies docker-compose.gpu.yml
# - Builds, launches, and verifies /api/health

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

echo "============================================================"
echo " FORCECON STEP-to-2D (V3 AAG) Linux Docker Deployment"
echo "============================================================"

if ! command -v docker >/dev/null 2>&1; then
  echo "[ERROR] docker is not installed. Please install Docker Engine first." >&2
  exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "[ERROR] 'docker compose' plugin is required (Docker Compose v2)." >&2
  exit 1
fi

# 1. Ensure mounted host data directories exist
mkdir -p models auto_2d_drawing/output auto_2d_drawing/tolerance/data v3_historical company_data

# 2. Auto-bootstrap .env on first install
if [ ! -f .env ]; then
  echo "[INFO] Creating .env from .env.example with generated secrets..."
  cp .env.example .env
  RAND_DB_PW="$(openssl rand -hex 20 2>/dev/null || python3 -c 'import secrets; print(secrets.token_hex(20))')"
  RAND_ADMIN_PW="Forcecon!$(openssl rand -hex 6 2>/dev/null || python3 -c 'import secrets; print(secrets.token_hex(6))')"
  FERNET_KEY="$(python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
  sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=${RAND_DB_PW}|" .env
  sed -i "s|^CAD_ADMIN_PASSWORD=.*|CAD_ADMIN_PASSWORD=${RAND_ADMIN_PW}|" .env
  sed -i "s|^CAD_CREDENTIAL_ENCRYPTION_KEY=.*|CAD_CREDENTIAL_ENCRYPTION_KEY=${FERNET_KEY}|" .env
  echo "[IMPORTANT] Generated initial admin password in .env: ${RAND_ADMIN_PW}"
  echo "[IMPORTANT] Please back up .env (especially CAD_CREDENTIAL_ENCRYPTION_KEY) safely!"
fi

if [ ! -f v3_historical/v3_historical_tolerances.db ]; then
  echo "[WARN] v3_historical/v3_historical_tolerances.db not found yet."
  echo "       Copy the company historical tolerance DB into ./v3_historical/ to enable the 3,090-drawing reference library."
fi

# 3. Auto-detect NVIDIA GPU passthrough support
COMPOSE_ARGS=(-f docker-compose.yml)
if command -v nvidia-smi >/dev/null 2>&1 && docker info 2>/dev/null | grep -qi "nvidia"; then
  echo "[INFO] NVIDIA GPU + Docker NVIDIA runtime detected -> enabling docker-compose.gpu.yml"
  COMPOSE_ARGS+=(-f docker-compose.gpu.yml)
else
  echo "[INFO] Running in standard Linux CPU mode (docker-compose.yml)."
fi

# 4. Build & start stack
docker compose "${COMPOSE_ARGS[@]}" up -d --build

# 5. Wait for /api/health
echo "[INFO] Waiting for backend health check (http://127.0.0.1:8000/api/health)..."
for i in $(seq 1 40); do
  if curl -fsS http://127.0.0.1:8000/api/health >/dev/null 2>&1; then
    echo "[OK] Service is healthy!"
    echo "     Web UI     : http://<server-ip>:8000"
    echo "     Admin Panel: http://<server-ip>:8000/admin/system"
    echo "     Stress Test: http://<server-ip>:8000/admin/stress-test"
    exit 0
  fi
  sleep 2
done

echo "[ERROR] Health check timed out. Showing last 60 lines of backend logs:" >&2
docker compose "${COMPOSE_ARGS[@]}" logs --tail=60 backend >&2
exit 1
