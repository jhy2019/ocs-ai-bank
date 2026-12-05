#!/usr/bin/env bash
#
# OCS AI 题库 · Linux 一键部署（systemd）
#
# 用法：
#   sudo bash deploy/linux/install.sh
#   sudo bash deploy/linux/install.sh --public-url https://bank.example.com
#
# 适用：Ubuntu 20.04+ / Debian 11+ / CentOS Stream 8+ 等带 systemd 的发行版
#
set -euo pipefail

APP_DIR="/opt/ocs-ai-bank"
SERVICE_NAME="ocs-ai-bank"
SERVICE_USER="ocsbank"
BIND_HOST="0.0.0.0"
PORT="8000"
PUBLIC_URL=""

usage() {
  cat <<'USAGE'
用法: sudo bash deploy/linux/install.sh [选项]

  --dir DIR            安装目录（默认 /opt/ocs-ai-bank）
  --user USER          运行用户（默认 ocsbank）
  --host HOST          监听地址（默认 0.0.0.0；配 Nginx 时可改 127.0.0.1）
  --port PORT          监听端口（默认 8000）
  --public-url URL     对外地址，例如 https://bank.example.com（写进 .env，用于生成 OCS 配置）
  -h, --help           显示帮助
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dir) APP_DIR="$2"; shift 2 ;;
    --user) SERVICE_USER="$2"; shift 2 ;;
    --host) BIND_HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --public-url) PUBLIC_URL="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数: $1"; usage; exit 1 ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo "[x] 请用 root 运行：sudo bash $0"
  exit 1
fi

if ! command -v systemctl >/dev/null 2>&1; then
  echo "[x] 没有 systemd，请改用 Docker 部署（见 deploy/README.md）"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"

PYTHON_BIN="$(command -v python3 || true)"
if [ -z "$PYTHON_BIN" ]; then
  echo "[x] 没有找到 python3，请先安装 Python 3.10+"
  exit 1
fi
if ! "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "[x] Python 版本过低（$(python3 -V 2>&1)），需要 3.10+"
  exit 1
fi
if ! "$PYTHON_BIN" -c 'import venv, ensurepip' >/dev/null 2>&1; then
  echo "[!] 缺少 venv/ensurepip 模块，请先安装：apt install -y python3-venv"
  exit 1
fi

if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  echo "[*] 创建系统用户 $SERVICE_USER"
  useradd --system --user-group --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
fi

echo "[*] 安装到 $APP_DIR"
install -d -m 0755 "$APP_DIR"

if [ "$SOURCE_DIR" != "$APP_DIR" ]; then
  if [ ! -f "$SOURCE_DIR/ocs_ai_bank.py" ]; then
    echo "[x] $SOURCE_DIR 下没有 ocs_ai_bank.py，请在完整项目目录里运行本脚本"
    exit 1
  fi
  install -m 0755 "$SOURCE_DIR/ocs_ai_bank.py" "$APP_DIR/ocs_ai_bank.py"
  if [ -d "$SOURCE_DIR/web" ]; then
    install -d -m 0755 "$APP_DIR/web"
    cp -f "$SOURCE_DIR/web/admin.html" "$APP_DIR/web/admin.html"
  fi
fi

if [ ! -f "$APP_DIR/ocs_ai_bank.py" ]; then
  echo "[x] 找不到 ocs_ai_bank.py，请在项目目录里运行本脚本"
  exit 1
fi

if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
  echo "[*] 创建虚拟环境"
  "$PYTHON_BIN" -m venv "$APP_DIR/.venv"
fi

echo "[*] 安装依赖（需要联网）"
"$APP_DIR/.venv/bin/python" -m pip install --quiet --upgrade pip
"$APP_DIR/.venv/bin/python" -m pip install --quiet fastapi 'uvicorn[standard]' httpx

generate_token() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 16
  else
    head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'
  fi
}

if [ ! -f "$APP_DIR/.env" ]; then
  echo "[*] 生成 $APP_DIR/.env（含随机 TOKEN）"
  TOKEN="$(generate_token)"
  cat > "$APP_DIR/.env" <<EOF
# 由 deploy/linux/install.sh 生成
HOST=$BIND_HOST
PORT=$PORT
PUBLIC_URL=$PUBLIC_URL
TOKEN=$TOKEN
DB_PATH=data/bank.db
AI_BASE_URL=https://api.deepseek.com
AI_API_KEY=
AI_MODEL=deepseek-chat
AI_THINKING=off
AI_MAX_TOKENS=256
AI_VISION=false
EOF
else
  echo "[!] 已存在 $APP_DIR/.env，保留原配置（不会覆盖 TOKEN）"
fi

chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR"
chmod 600 "$APP_DIR/.env" 2>/dev/null || true

echo "[*] 写入 systemd 服务 /etc/systemd/system/$SERVICE_NAME.service"
sed -e "s|__APP_DIR__|$APP_DIR|g" \
    -e "s|__USER__|$SERVICE_USER|g" \
    -e "s|__HOST__|$BIND_HOST|g" \
    -e "s|__PORT__|$PORT|g" \
    "$SCRIPT_DIR/ocs-ai-bank.service" > "/etc/systemd/system/$SERVICE_NAME.service"

systemctl daemon-reload
systemctl enable "$SERVICE_NAME" >/dev/null 2>&1 || true
systemctl restart "$SERVICE_NAME"

sleep 1
if systemctl is-active --quiet "$SERVICE_NAME"; then
  echo "[OK] 服务已启动"
else
  echo "[x] 启动失败，查看日志：journalctl -u $SERVICE_NAME -n 100 --no-pager"
  exit 1
fi

TOKEN_VALUE="$(grep -E '^TOKEN=' "$APP_DIR/.env" | head -n1 | cut -d= -f2- || true)"
SERVER_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
if [ -z "$SERVER_IP" ]; then
  SERVER_IP="<服务器IP>"
fi

if [ -n "$PUBLIC_URL" ]; then
  ADMIN_URL="${PUBLIC_URL%/}/admin"
elif [ "$BIND_HOST" = "127.0.0.1" ] || [ "$BIND_HOST" = "localhost" ] || [ "$BIND_HOST" = "::1" ]; then
  ADMIN_URL="http://127.0.0.1:$PORT/admin"
else
  ADMIN_URL="http://$SERVER_IP:$PORT/admin"
fi

cat <<EOF

部署完成
  管理页: $ADMIN_URL
  令牌:   $TOKEN_VALUE

下一步
  1. 打开管理页 ->「AI 设置」-> 填接口地址 / API Key / 模型 -> 保存并生效
  2. 管理页 ->「接入 OCS」-> 复制配置 -> 粘贴到 OCS 题库配置
  3. OCS 脚本头部加 @connect 你的域名或 IP，或安装「全域名通用版本」

常用命令
  systemctl status $SERVICE_NAME
  journalctl -u $SERVICE_NAME -f
  systemctl restart $SERVICE_NAME

直接用 IP:端口 访问时记得放行防火墙，例如：ufw allow $PORT/tcp
配 HTTPS 反向代理见 deploy/linux/nginx.conf 与 deploy/README.md
EOF
