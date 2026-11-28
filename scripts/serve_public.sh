#!/usr/bin/env bash
# serve_public.sh —— 一键「起服务 + 公网隧道 + 地址同步」
#
# 解决的问题：cloudflared 免费隧道每次重启都会换域名。域名一变，官方 Registry 条目、
# 发现卡片、上架材料里的地址就全部失效。本脚本在拿到新地址后自动：
#   1) 用新的 CROWDWORK_PUBLIC_URL / CROWDWORK_ALLOWED_HOSTS 重启服务；
#   2) 把新地址同步进 server.json / agent-card / README / docs（scripts/sync_public_url.py）；
#   3) 记录到 data/public_url.txt，下次可直接复用仍存活的地址。
#
# 用法：
#   scripts/serve_public.sh                  # 日常启动（地址没变就复用，变了才重启并同步）
#   scripts/serve_public.sh --url https://x.example.com   # 用自有域名/命名隧道，跳过开隧道
#   scripts/serve_public.sh --no-sync        # 只起服务，不改仓库文件
#   scripts/serve_public.sh --restart        # 地址不变也重启服务（改了 server.py 后用）
#   scripts/serve_public.sh --force-new-tunnel  # 强制丢弃旧隧道、换新域名（地址会变，需重发 Registry）
#   scripts/serve_public.sh --dry-run        # 只打印将要做什么，不启动、不落盘
#
# 环境变量：PORT（默认 8000）、CLOUDFLARED（二进制路径）

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${PORT:-8000}"
PY="${ROOT}/.venv/bin/python"
if [ -z "${CLOUDFLARED:-}" ]; then
  for cand in "${ROOT}/.temp/tools/cloudflared" "${ROOT}/../.temp/tools/cloudflared" "$(command -v cloudflared 2>/dev/null || true)"; do
    if [ -n "${cand}" ] && [ -x "${cand}" ]; then CLOUDFLARED="${cand}"; break; fi
  done
  CLOUDFLARED="${CLOUDFLARED:-${ROOT}/.temp/tools/cloudflared}"
fi
CACHE="${ROOT}/data/public_url.txt"
SERVER_LOG="${ROOT}/.temp/server.log"

WANT_URL=""
DO_SYNC=1
DRY_RUN=0
FORCE_NEW=0
FORCE_RESTART=0

usage() {
  sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --url)      WANT_URL="${2:-}"; shift 2 ;;
    --no-sync)  DO_SYNC=0; shift ;;
    --restart)  FORCE_RESTART=1; shift ;;
    --force-new-tunnel) FORCE_NEW=1; shift ;;
    --dry-run)  DRY_RUN=1; shift ;;
    -h|--help)  usage; exit 0 ;;
    *) echo "[错误] 未知参数：$1" >&2; exit 2 ;;
  esac
done

say() { printf '%s\n' "$*"; }
die() { printf '[错误] %s\n' "$*" >&2; exit 1; }

base_of() {  # 去掉尾部 /mcp 与斜杠，得到协议+主机
  local u="${1%/}"
  u="${u%/mcp}"
  printf '%s' "${u%/}"
}

health_local() {  # 只认本服务的 /health，避免把占用同端口的其他程序当成自己
  curl -sf -m 3 "http://127.0.0.1:${PORT}/health" 2>/dev/null | grep -q '"crowdwork-hub"'
}

server_pid_on_port() {  # 监听该端口的进程 PID（server.py 常以相对路径启动，按进程名匹配会漏）
  if command -v ss >/dev/null 2>&1; then
    ss -ltnpH "sport = :${PORT}" 2>/dev/null | grep -oE 'pid=[0-9]+' | head -1 | cut -d= -f2
  elif command -v lsof >/dev/null 2>&1; then
    lsof -tiTCP:"${PORT}" -sTCP:LISTEN 2>/dev/null | head -1
  else
    pgrep -f "server.py --http --port ${PORT}" 2>/dev/null | head -1
  fi
}

# 健康检查必须认「我们服务的响应体」：任何 Cloudflare 主机对陌生路径都会应答（重定向/405/522），
# 只看 HTTP 状态码会把 api.trycloudflare.com 之类的地址误判成可用隧道
# （本机 IPv6 到边缘不可达，故先强制 IPv4，再回退默认）
health_public() {
  curl -s -4 -m 10 --connect-timeout 6 "${1}/health" 2>/dev/null | grep -q '"crowdwork-hub"' && return 0
  curl -s -m 10 --connect-timeout 6 "${1}/health" 2>/dev/null | grep -q '"crowdwork-hub"'
}

tunnel_alive() {  # 本机是否还有指向该端口的 cloudflared 进程
  pgrep -f "cloudflared tunnel --url http://127.0.0.1:${PORT}" >/dev/null 2>&1
}

current_public_url() {  # 从发现卡片读服务当前认的公网地址
  curl -sf -m 3 "http://127.0.0.1:${PORT}/.well-known/agent-card.json" 2>/dev/null \
    | "${PY}" -c 'import json,sys
try:
    print(json.load(sys.stdin).get("url",""))
except Exception:
    print("")' 2>/dev/null || true
}

# ---------- 1. 决定公网地址 ----------
ENDPOINT=""
if [ -n "${WANT_URL}" ]; then
  ENDPOINT="$(base_of "${WANT_URL}")/mcp"
  say "[1/4] 使用指定地址：${ENDPOINT}"
elif [ "${FORCE_NEW}" -eq 0 ] && [ -f "${CACHE}" ] && [ -s "${CACHE}" ]; then
  CACHED="$(head -1 "${CACHE}" | tr -d '[:space:]')"
  if tunnel_alive; then
    ENDPOINT="${CACHED}"
    say "[1/4] 复用隧道（cloudflared 进程仍在运行）：${ENDPOINT}"
  elif health_public "$(base_of "${CACHED}")"; then
    ENDPOINT="${CACHED}"
    say "[1/4] 复用隧道（公网可达）：${ENDPOINT}"
  else
    say "[1/4] 上次的隧道已失效（$(base_of "${CACHED}")），将新建隧道"
  fi
else
  say "[1/4] 没有历史地址记录，将新建隧道"
fi

NEED_TUNNEL=0
if [ -z "${ENDPOINT}" ]; then
  NEED_TUNNEL=1
  [ "${DRY_RUN}" -eq 1 ] && { say "      [预览] 会启动 cloudflared 新建隧道并解析新域名"; ENDPOINT="https://<新隧道域名>/mcp"; }
fi

# ---------- 2. 必要时开隧道 ----------
if [ "${NEED_TUNNEL}" -eq 1 ]; then
  if [ ! -x "${CLOUDFLARED}" ]; then
    [ "${DRY_RUN}" -eq 1 ] || die "找不到 cloudflared：${CLOUDFLARED}（可用 CLOUDFLARED=/path/to/cloudflared 指定）"
    say "      [预览] 未找到 cloudflared，正式运行时需先下载到 ${ROOT}/.temp/tools/"
  fi
  if [ "${DRY_RUN}" -eq 1 ]; then
    say "[2/4] [预览] 启动 cloudflared（最多重试 3 次）"
  else
    # 新版 cloudflared (2025.11+) 把域名打印在「created」提示后的下一行框里，旧版在同行；
    # 两种都兼容：先确认出现 created 标记，再取日志中非 api/www 的 trycloudflare 域名
    NEWHOST=""
    for attempt in 1 2 3 4; do
      TLOG="${ROOT}/.temp/tunnel-$(date +%Y%m%d-%H%M%S)-try${attempt}.log"
      # 前两次走默认 QUIC（本机上午成功过）；后两次换 http2（TCP 抗丢包更强）
      if [ "${attempt}" -le 2 ]; then
        EXTRA=(--edge-ip-version 4)
      else
        EXTRA=(--edge-ip-version 4 --protocol http2)
      fi
      say "[2/4] 隧道启动中（第 ${attempt}/4 次，${EXTRA[*]}，日志 ${TLOG}）"
      "${CLOUDFLARED}" tunnel --url "http://127.0.0.1:${PORT}" --no-autoupdate "${EXTRA[@]}" \
        >"${TLOG}" 2>&1 &
      TUNNEL_PID=$!
      for _ in $(seq 1 60); do
        if grep -q "Your quick Tunnel has been created" "${TLOG}" 2>/dev/null; then
          NEWHOST="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "${TLOG}" 2>/dev/null \
            | grep -vE 'https://(api|www)\.trycloudflare\.com' | tail -1 || true)"
          [ -n "${NEWHOST}" ] && break
        fi
        kill -0 "${TUNNEL_PID}" 2>/dev/null || break
        sleep 1
      done
      if [ -n "${NEWHOST}" ]; then
        sleep 4  # 拿到域名后先观察几秒，quic datagram 抖动会让刚建好的隧道几秒内退出
        kill -0 "${TUNNEL_PID}" 2>/dev/null || { say "      隧道创建后很快退出，查看 ${TLOG}"; NEWHOST=""; }
      fi
      [ -n "${NEWHOST}" ] && break
      say "      第 ${attempt} 次未建立可用隧道，参见 ${TLOG}"
      pkill -TERM -P "${TUNNEL_PID}" 2>/dev/null || true
      kill -TERM "${TUNNEL_PID}" 2>/dev/null || true
      sleep 2
    done
    [ -n "${NEWHOST}" ] || die "4 次尝试均未建立可用隧道（本机到 Cloudflare 边缘链路抖动），稍后重跑本脚本即可。"
    ENDPOINT="${NEWHOST}/mcp"
    say "      新地址：${ENDPOINT}"
  fi
else
  say "[2/4] 隧道无需新建"
fi

BASE="$(base_of "${ENDPOINT}")"
HOSTNAME_ONLY="${BASE#*://}"
HOSTNAME_ONLY="${HOSTNAME_ONLY%%/*}"
[ -n "${HOSTNAME_ONLY}" ] || die "无法从地址解析主机名：${ENDPOINT}"

# ---------- 3. 让服务以新地址运行 ----------
if [ "${DRY_RUN}" -eq 1 ]; then
  if health_local && [ "${FORCE_RESTART}" -eq 0 ] && [ "$(base_of "$(current_public_url)")" = "${BASE}" ]; then
    say "[3/4] 服务在运行且对外地址一致，无需重启"
  elif health_local; then
    say "[3/4] [预览] 服务地址不一致，会以 CROWDWORK_PUBLIC_URL=${ENDPOINT}、CROWDWORK_ALLOWED_HOSTS=${HOSTNAME_ONLY} 重启"
  else
    say "[3/4] [预览] 服务未运行，会以 CROWDWORK_PUBLIC_URL=${ENDPOINT}、CROWDWORK_ALLOWED_HOSTS=${HOSTNAME_ONLY} 启动"
  fi
else
  CUR_CARD_URL="$(current_public_url)"
  if health_local && [ "${FORCE_RESTART}" -eq 0 ] && [ "$(base_of "${CUR_CARD_URL:-}")" = "${BASE}" ]; then
    say "[3/4] 服务已在运行且地址一致，无需重启"
  else
    if health_local; then
      OLD_PID="$(server_pid_on_port)"
      say "[3/4] 重启服务（PID ${OLD_PID:-未知}）…"
      [ -n "${OLD_PID}" ] && kill -TERM "${OLD_PID}" 2>/dev/null || true
      for _ in $(seq 1 20); do health_local || break; sleep 0.5; done
      if health_local && [ -n "${OLD_PID}" ]; then
        kill -KILL "${OLD_PID}" 2>/dev/null || true
        sleep 1
      fi
      health_local && die "旧服务未停止（PID ${OLD_PID}），请手动处理后重试"
    elif (exec 3<>"/dev/tcp/127.0.0.1/${PORT}") 2>/dev/null; then
      die "端口 ${PORT} 被其他进程占用（/health 不属于本服务）"
    else
      say "[3/4] 启动服务…"
    fi
    mkdir -p "${ROOT}/.temp"
    CROWDWORK_PUBLIC_URL="${ENDPOINT}" CROWDWORK_ALLOWED_HOSTS="${HOSTNAME_ONLY}" \
      nohup "${PY}" "${ROOT}/server.py" --http --port "${PORT}" >>"${SERVER_LOG}" 2>&1 &
    for _ in $(seq 1 40); do health_local && break; sleep 0.5; done
    health_local || die "服务未能在 20 秒内就绪，查看 ${SERVER_LOG}"
    say "      服务已就绪：http://127.0.0.1:${PORT}/mcp"
  fi
fi

# ---------- 4. 同步地址到仓库 ----------
if [ "${DO_SYNC}" -eq 1 ]; then
  say "[4/4] 同步地址到 server.json / agent-card / README / docs"
  if case "${ENDPOINT}" in *"<"*) true ;; *) false ;; esac; then
    say "      [预览] 地址尚未确定（需新建隧道），拿到真实域名后再同步"
  elif [ "${DRY_RUN}" -eq 1 ]; then
    "${PY}" "${ROOT}/scripts/sync_public_url.py" "${ENDPOINT}" --dry-run || die "地址同步预览失败"
  else
    "${PY}" "${ROOT}/scripts/sync_public_url.py" "${ENDPOINT}" || die "地址同步失败"
  fi
else
  say "[4/4] 按 --no-sync 跳过地址同步"
fi

if [ "${DRY_RUN}" -eq 0 ]; then
  if health_public "${BASE}"; then
    say "公网自检通过：${BASE}/health"
    if curl -sf -4 -m 12 "${BASE}/.well-known/agent-card.json" | grep -q '"/mcp"'; then
      say "发现卡片可访问：${BASE}/.well-known/agent-card.json"
    fi
  else
    say "提示：本机直连 Cloudflare 的自检未通过（本机到边缘链路抖动常见，不代表外网不可达）。"
    say "      换外部视角复核：curl -s 'https://api.microlink.io/?url=${BASE}%2Fhealth'  （看 status 是否为 success）"
  fi
  say ""
  say "MCP 端点：${ENDPOINT}"
  say "记住：隧道进程随本机会话存活，关机/重启后需再次执行本脚本。"
fi