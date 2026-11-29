#!/usr/bin/env bash
# setup_named_tunnel.sh —— 把固定域名与命名隧道 token 写入本地配置
#
# 作用：一次性完成「固定公网地址」的本地配置，之后 serve_public.sh 会自动走命名隧道模式，
#       隧道重启也不换域名，Registry / 目录站 / 文档里的地址都不再漂移。
#
# 前置（在 Cloudflare 后台完成，见 docs/固定域名迁移.md）：
#   1) 域名已接入 Cloudflare（NS 生效）
#   2) Zero Trust → Networks → Tunnels 已创建隧道，并配置 Public hostname 指向 http://127.0.0.1:8000
#
# 用法：
#   scripts/setup_named_tunnel.sh mcp.example.com --token eyJhIjoi...      # 直接给 token
#   scripts/setup_named_tunnel.sh mcp.example.com --token-file ~/token.txt # 从文件读 token
#
# 产物（均在 data/，已 gitignore）：
#   data/tunnel_token.txt   隧道 token（权限 600）
#   data/public_url.txt     固定公网地址
# 同时把 server.json / 发现卡片 / 文档里的旧地址替换为新域名。

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${ROOT}/.venv/bin/python"
TOKEN_FILE="${ROOT}/data/tunnel_token.txt"
CACHE="${ROOT}/data/public_url.txt"

HOST=""
TOKEN=""
TOKEN_SRC=""

usage() { sed -n '2,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
  case "$1" in
    --token)      TOKEN="${2:-}"; TOKEN_SRC="arg"; shift 2 ;;
    --token-file) TOKEN="$(head -1 "${2:-}" | tr -d '[:space:]')"; TOKEN_SRC="file:${2:-}"; shift 2 ;;
    -h|--help)    usage; exit 0 ;;
    *)            HOST="$1"; shift ;;
  esac
done

[ -n "${HOST}" ] || { usage; exit 2; }
case "${HOST}" in
  *.*) ;;
  *) echo "[错误] 域名格式不对：${HOST}（应形如 mcp.example.com）" >&2; exit 2 ;;
esac
case "${HOST}" in
  http*://*) echo "[错误] 只填主机名，不要带协议：${HOST}" >&2; exit 2 ;;
esac

if [ -z "${TOKEN}" ]; then
  echo "[提示] 未提供 token，仅更新地址。稍后把 token 写入 ${TOKEN_FILE}（chmod 600）即可启用命名隧道。"
else
  mkdir -p "${ROOT}/data"
  umask 077
  printf '%s\n' "${TOKEN}" >"${TOKEN_FILE}"
  chmod 600 "${TOKEN_FILE}"
  echo "[1/3] 隧道 token 已写入 ${TOKEN_FILE}（来源：${TOKEN_SRC}，权限 600）"
fi

URL="https://${HOST}/mcp"

# 先记住旧地址，再写新记录（顺序反了会让同步脚本误判「地址未变化」）
OLD=""
if [ -s "${CACHE}" ]; then OLD="$(head -1 "${CACHE}" | tr -d '[:space:]')"; fi

mkdir -p "${ROOT}/data"
printf '%s\n' "${URL}" >"${CACHE}"
chmod 600 "${CACHE}"
echo "[2/3] 固定地址已记录：${URL}（旧地址：${OLD:-未记录}）"

echo "[3/3] 同步仓库内所有地址引用"
"${PY}" "${ROOT}/scripts/sync_public_url.py" "${URL}" ${OLD:+--old-url "${OLD}"} || {
  echo "[警告] 地址同步未完成（可能旧地址已全部替换过），请人工检查 server.json 的 remotes.url" >&2
}

cat <<EOF

完成。接下来：
  1) 启动/重启服务并用固定域名对外：
       scripts/serve_public.sh --restart
  2) 验证公网：
       curl -s https://${HOST}/health
  3) 若之前已发布到官方 Registry，需把 version 提升一档后重新发布（每次换地址都要一次，之后不再变）
EOF