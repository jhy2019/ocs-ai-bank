#!/usr/bin/env bash
#
# OCS AI 题库 · 一条命令安装（从 GitHub 拉取后调用 deploy/linux/install.sh）
#
# 用法：
#   curl -fsSL https://raw.githubusercontent.com/jhy2019/ocs-ai-bank/main/install.sh | sudo bash -s -- \
#     --public-url https://bank.example.com
#
# 安装参数会原样传给 deploy/linux/install.sh：
#   --dir /opt/ocs-ai-bank  --user ocsbank  --host 0.0.0.0  --port 8000  --public-url URL
#
# 可选环境变量：
#   OCS_BANK_REPO=owner/repo        覆盖仓库（默认 jhy2019/ocs-ai-bank）
#   OCS_BANK_BRANCH=main            覆盖分支
#   OCS_BANK_TARBALL=https://...    直接指定 tar.gz（镜像 / 私有仓 / 离线包）
#
# 也可以直接用参数：--repo owner/repo --branch main --tarball https://...
#
set -euo pipefail

DEFAULT_REPO="jhy2019/ocs-ai-bank"
REPO="${OCS_BANK_REPO:-$DEFAULT_REPO}"
BRANCH="${OCS_BANK_BRANCH:-main}"

usage() {
  cat <<'USAGE'
用法:
  curl -fsSL https://raw.githubusercontent.com/jhy2019/ocs-ai-bank/main/install.sh | sudo bash -s -- [安装参数]

本脚本负责下载仓库并调用 deploy/linux/install.sh，常用参数：
  --public-url URL   对外地址，例如 https://bank.example.com
  --port PORT        端口（默认 8000）
  --host HOST        监听地址（默认 0.0.0.0）
  --dir DIR          安装目录（默认 /opt/ocs-ai-bank）

也可以先下载再运行（便于看代码）：
  curl -fsSL https://raw.githubusercontent.com/jhy2019/ocs-ai-bank/main/install.sh -o install.sh
  sudo bash install.sh --public-url https://bank.example.com

环境变量:
  OCS_BANK_REPO=owner/repo       覆盖仓库
  OCS_BANK_BRANCH=main           覆盖分支
  OCS_BANK_TARBALL=https://...   直接指定 tar.gz 地址

也可用参数：--repo owner/repo --branch main --tarball https://...
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --branch) BRANCH="$2"; shift 2 ;;
    --tarball) OCS_BANK_TARBALL="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) break ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo "[x] 需要 root 权限，请用：curl ... | sudo bash -s -- ..."
  exit 1
fi

if ! command -v tar >/dev/null 2>&1; then
  echo "[x] 缺少 tar，请先安装"
  exit 1
fi

TMP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

download() {
  url="$1"
  target="$2"
  if command -v curl >/dev/null 2>&1; then
    curl -fL --retry 3 --connect-timeout 15 -o "$target" "$url"
  elif command -v wget >/dev/null 2>&1; then
    wget -q -O "$target" "$url"
  else
    echo "[x] 需要 curl 或 wget 下载安装包"
    return 1
  fi
}

fetch_archive() {
  if [ -n "${OCS_BANK_TARBALL:-}" ]; then
    archive="$OCS_BANK_TARBALL"
  else
    archive="https://codeload.github.com/$REPO/tar.gz/refs/heads/$BRANCH"
  fi
  download "$archive" "$TMP_DIR/src.tar.gz" || return 1
  mkdir -p "$TMP_DIR/src"
  tar -xzf "$TMP_DIR/src.tar.gz" -C "$TMP_DIR/src" --strip-components=1
}

fetch_jsdelivr() {
  base="https://cdn.jsdelivr.net/gh/$REPO@$BRANCH"
  mkdir -p "$TMP_DIR/src/deploy/linux"
  download "$base/ocs_ai_bank.py" "$TMP_DIR/src/ocs_ai_bank.py" || return 1
  download "$base/deploy/linux/install.sh" "$TMP_DIR/src/deploy/linux/install.sh" || return 1
  download "$base/deploy/linux/ocs-ai-bank.service" "$TMP_DIR/src/deploy/linux/ocs-ai-bank.service" || return 1
  download "$base/web/admin.html" "$TMP_DIR/src/web/admin.html" 2>/dev/null || true
}

echo "[*] 下载 $REPO（分支 $BRANCH）"
if ! fetch_archive; then
  echo "[!] GitHub 压缩包下载失败，尝试 jsDelivr 镜像"
  rm -rf "$TMP_DIR/src" "$TMP_DIR/src.tar.gz"
  if ! fetch_jsdelivr; then
    echo "[!] 镜像也失败，尝试 git clone"
    rm -rf "$TMP_DIR/src"
    if ! command -v git >/dev/null 2>&1; then
      echo "[x] 没有 git，无法回退；请检查网络或改用 OCS_BANK_TARBALL"
      exit 1
    fi
    git clone --depth 1 --branch "$BRANCH" "https://github.com/$REPO.git" "$TMP_DIR/src"
  fi
fi

if [ ! -f "$TMP_DIR/src/deploy/linux/install.sh" ]; then
  echo "[x] 安装包里没有 deploy/linux/install.sh，请确认仓库地址和分支"
  exit 1
fi

echo "[*] 开始安装"
bash "$TMP_DIR/src/deploy/linux/install.sh" "$@"
