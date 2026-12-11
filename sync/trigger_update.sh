#!/bin/zsh
# fork 仓库不执行 GitHub cron，此脚本由本机 launchd（com.local.esign-tmy.sync）每天 6 次触发 Update source workflow。
#
# 网络策略（2026-12-11 用 launchctl 干净环境实测修正）：
#   1) 默认路由（不加 --noproxy、不加 -x）→ 多数情况稳定 HTTP 204；
#      但 launchd 子进程偶发「首连失败」：curl (28) 超时 或 (35) Connection reset by peer /
#      SSL_ERROR_SYSCALL，所以每条路径都要重试。
#   2) --noproxy '*' 强制直连 → 也会偶发 SSL_ERROR_SYSCALL，作为第二路径。
#   3) 旧的 socks5://127.0.0.1:7890 回退已删除：7890 实际是 Docker 容器端口，不是 socks5
#      代理，必现 "Can't complete SOCKS5 connection"（curl 97）。代理仅在显式设置
#      ESIGN_TMY_PROXY 时才使用。
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
REPO=leafshow/esign-tmy-sources
LOGDIR="$HOME/Library/Logs/esign-tmy-sync"
LOG="$LOGDIR/trigger.log"
mkdir -p "$LOGDIR"
PROXY="${ESIGN_TMY_PROXY:-}"
BODY=/tmp/esign_dispatch_body
API="https://api.github.com/repos/$REPO/actions/workflows/update.yml/dispatches"
ts() { date '+%F %T'; }
echo "[$(ts)] triggering workflow_dispatch on $REPO" >> "$LOG"
TOKEN=$(/opt/homebrew/bin/gh auth token 2>/dev/null)
if [ -z "$TOKEN" ]; then
  echo "[$(ts)] FAILED: gh auth token 为空" >> "$LOG"
  exit 1
fi

# 单次尝试，$1 为 curl 模式：default=系统默认路由 / direct=强制直连 / proxy=走 $PROXY
# 成功返回 0（HTTP 204），否则返回 1 并把 HTTP 码写进全局 LAST_CODE。
dispatch() {
  local mode="$1" code
  case "$mode" in
    default)
      code=$(/usr/bin/curl -sS --max-time 20 -o "$BODY" -w '%{http_code}' \
        -X POST "$API" \
        -H "Authorization: Bearer $TOKEN" \
        -H "Accept: application/vnd.github+json" \
        -H "X-GitHub-Api-Version: 2022-11-28" \
        -d '{"ref":"main"}' 2>>"$LOG")
      ;;
    direct)
      code=$(/usr/bin/curl -sS --max-time 20 --noproxy '*' -o "$BODY" -w '%{http_code}' \
        -X POST "$API" \
        -H "Authorization: Bearer $TOKEN" \
        -H "Accept: application/vnd.github+json" \
        -H "X-GitHub-Api-Version: 2022-11-28" \
        -d '{"ref":"main"}' 2>>"$LOG")
      ;;
    proxy)
      code=$(/usr/bin/curl -sS --max-time 20 -x "$PROXY" -o "$BODY" -w '%{http_code}' \
        -X POST "$API" \
        -H "Authorization: Bearer $TOKEN" \
        -H "Accept: application/vnd.github+json" \
        -H "X-GitHub-Api-Version: 2022-11-28" \
        -d '{"ref":"main"}' 2>>"$LOG")
      ;;
    *) return 2 ;;
  esac
  LAST_CODE="$code"
  [ "$code" = "204" ]
}

# dispatch_retry MODE [次数] [间隔秒]
# launchd 子进程首连偶发失败，靠重试吸收；任一 204 即返回 0。
dispatch_retry() {
  local mode="$1" tries="${2:-3}" gap="${3:-3}" i
  for ((i = 1; i <= tries; i++)); do
    if dispatch "$mode"; then
      return 0
    fi
    if (( i < tries )); then
      echo "[$(ts)] $mode attempt $i failed (HTTP $LAST_CODE), retry in ${gap}s" >> "$LOG"
      sleep "$gap"
    fi
  done
  return 1
}

# 1) 系统默认路由（launchd 下最稳）
if dispatch_retry default 3 3; then
  echo "[$(ts)] dispatched OK (default route)" >> "$LOG"
  exit 0
fi

# 2) 强制直连
echo "[$(ts)] default route failed (last HTTP $LAST_CODE body=$(head -c 120 "$BODY" 2>/dev/null)), retry with --noproxy '*'" >> "$LOG"
if dispatch_retry direct 3 3; then
  echo "[$(ts)] dispatched OK (direct)" >> "$LOG"
  exit 0
fi

# 3) 显式代理（仅当 ESIGN_TMY_PROXY 已设置）
if [ -n "$PROXY" ]; then
  echo "[$(ts)] direct failed (last HTTP $LAST_CODE body=$(head -c 120 "$BODY" 2>/dev/null)), retry via $PROXY" >> "$LOG"
  if dispatch_retry proxy 2 3; then
    echo "[$(ts)] dispatched OK (proxy $PROXY)" >> "$LOG"
    exit 0
  fi
fi

echo "[$(ts)] FAILED: HTTP $LAST_CODE (body=$(head -c 200 "$BODY" 2>/dev/null)); default/direct 各重试 3 次均未通过" >> "$LOG"
exit 1
