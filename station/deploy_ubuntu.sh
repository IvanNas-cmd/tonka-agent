#!/usr/bin/env bash
set -euo pipefail

# Deploy and verify the isolated Docker AI Station + updated tonka-agent on Ubuntu.
STATION_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(dirname "$STATION_DIR")"

echo "==> 1. Checking Docker & Docker Compose v2"
if ! command -v docker >/dev/null 2>&1; then
    echo "Installing docker.io and docker-compose-v2..."
    sudo apt-get update -y
    sudo apt-get install -y docker.io docker-compose-v2
    sudo systemctl enable --now docker
    sudo usermod -aG docker "$USER" || true
fi

DOCKER_CMD="docker"
if ! docker info >/dev/null 2>&1; then
    DOCKER_CMD="sudo docker"
fi

echo "==> 2. Building & starting hardened AI Station containers"
cd "$STATION_DIR"
$DOCKER_CMD compose --env-file "$APP_DIR/.env" up -d --build

echo "==> 3. Verifying Docker hardening & network isolation"
$DOCKER_CMD inspect tonka-ai-station --format 'User={{.Config.User}} ReadOnly={{.HostConfig.ReadonlyRootfs}} CapDrop={{.HostConfig.CapDrop}} Mounts={{range .Mounts}}{{.Source}}->{{.Destination}}(RW={{.RW}}) {{end}} Nets={{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}'
$DOCKER_CMD exec tonka-ai-station id
$DOCKER_CMD exec tonka-ai-station sh -c 'touch /app/x 2>&1 || true'
$DOCKER_CMD exec tonka-ai-station sh -c 'touch /data/notes/x 2>&1 || true'

echo "==> 4. Waiting for AI Station /health on 127.0.0.1:8787"
for _ in $(seq 1 20); do
    if curl -fsS http://127.0.0.1:8787/health; then
        echo ""
        break
    fi
    sleep 1
done

echo "==> 5. Restarting tonka-agent systemd service"
sudo systemctl restart tonka-agent
sleep 2
sudo systemctl is-active tonka-agent
sudo systemctl status tonka-agent --no-pager | head -n 12

echo ""
echo "DONE! AI Station is live in Docker and integrated into tonka-agent."
