#!/usr/bin/env bash
set -euo pipefail

# One-shot AWS Ubuntu EC2 provisioning script (Docker + Compose + Nginx)
sudo apt-get update
sudo apt-get install -y docker.io docker-compose-v2 nginx git

sudo systemctl enable --now docker
TARGET_USER="${SUDO_USER:-${USER:-ubuntu}}"
sudo usermod -aG docker "$TARGET_USER" || true

APP_DIR="${APP_DIR:-/opt/AutonomousAgent}"
if [ ! -d "$APP_DIR/.git" ]; then
  sudo mkdir -p "$(dirname "$APP_DIR")"
  sudo git clone https://github.com/AnnamalaiEswaran-A/AutonomousAgent.git "$APP_DIR"
  sudo chown -R "$TARGET_USER":"$TARGET_USER" "$APP_DIR" || true
fi

cd "$APP_DIR"
if [ ! -f .env ]; then
  cp .env.example .env
  echo "WARNING: Created .env from .env.example — fill in AI_API_KEY, AI_BASE_URL, AI_MODEL before production traffic."
fi

sudo cp deploy/nginx.conf /etc/nginx/sites-available/autonomous-agent
sudo ln -sf /etc/nginx/sites-available/autonomous-agent /etc/nginx/sites-enabled/autonomous-agent
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl restart nginx

sudo docker compose up -d --build
echo "Deployed! Visit http://$(curl -s http://169.254.169.254/latest/meta-data/public-ipv4 || echo '<EC2_PUBLIC_IP>')/login"
