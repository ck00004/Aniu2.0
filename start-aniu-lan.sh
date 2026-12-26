#!/usr/bin/env bash
# Aniu 2.1 on a trusted LAN. One GNU Screen session, one scheduler.
set -Eeuo pipefail
umask 077

die() { printf '错误：%s\n' "$*" >&2; exit 1; }
mode=${1:---check}
[[ $# -le 1 ]] || die '只接受一个操作'
case "$mode" in
  --check|--start|--status|--stop|--restart) ;;
  *) echo '用法：bash start-aniu-lan.sh [--check|--start|--status|--stop|--restart]'
     [[ "$mode" == --help || "$mode" == -h ]] && exit 0
     exit 2 ;;
esac
ROOT=$(cd -- "$(dirname -- "$0")" && pwd -P)
export ROOT
export PY="$ROOT/backend/.venv/bin/python"
export SQLITE_DB_PATH="${SQLITE_DB_PATH:-$ROOT/backend/data/aniu21-private.sqlite3}"
export ANIU_GOTDX_URL=http://127.0.0.1:18766
export STATE="${XDG_STATE_HOME:-$HOME/.local/state}/aniu-lan"
session=aniu21
for cmd in screen flock; do
  command -v "$cmd" >/dev/null || die "缺少 $cmd"
done
mkdir -p "$STATE"
exec 9>"$STATE/control.lock"
flock -n 9 || die '另一个启停操作正在进行'
cd "$ROOT/backend"

# Match the full socket name. Never send commands to a similarly named session.
find_session() {
  (screen -ls 2>/dev/null || true) | awk '$1 ~ /^[0-9]+\.aniu21$/ {print $1}'
}
owned_session() {
  socket=$(find_session)
  [[ -n "$socket" ]] || return 1
  [[ "$socket" != *$'\n'* && -f "$STATE/owner" &&
    "$(cat "$STATE/owner")" == "$socket $ROOT" ]] ||
    die '存在同名或其他目录的会话，未操作。请检查 screen -ls'
}
windows() { screen -S "$socket" -Q windows; }

stop_services() {
  if ! owned_session; then echo 'aniu21 未运行'; return 0; fi
  local name end
  for name in backend frontend marketd; do
    if windows 2>/dev/null | grep -qw "$name"; then
      echo "正在停止 $name"
      screen -S "$socket" -p "$name" -X stuff $'\003'
      end=$((SECONDS + 60))
      while windows 2>/dev/null | grep -qw "$name"; do
        (( SECONDS < end )) || die "$name 仍在退出，请进入 screen -r $socket 检查，未强杀"
        sleep 1
      done
    fi
  done
  [[ -z "$(find_session)" ]] || die "会话仍有窗口，请检查 screen -r $socket"
  rm -f "$STATE/owner"
  echo 'aniu21 已停止'
}

# All probes use loopback. Never put the gateway credential in argv or logs.
probe() {
  "$PY" - "$1" "$2" <<'PY'
import sys, time
import httpx
from app.core.config import Settings

service, timeout = sys.argv[1:]
deadline = time.monotonic() + int(timeout)
port = {"marketd": 18766, "backend": 8000, "frontend": 3003}[service]
with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=2) as c:
    if service == "marketd":
        token = Settings().gotdx_token
        if token:
            c.headers["Authorization"] = "Bearer " + token
    while True:
        try:
            health = c.get("/health").raise_for_status().json()
            if service == "marketd":
                ready = health.get("service") == "aniu-marketd"
            else:
                boot = c.get("/health/migration").raise_for_status().json()
                from app import __version__
                ready = (health.get("status") == "ok" and boot.get("status") == "ready"
                         and health.get("version") == __version__)
                if ready and service == "frontend":
                    page = c.get("/login").raise_for_status()
                    ready = 'id="app"' in page.text and "/assets/" in page.text
                if ready and c.get("/api/aniu/database/history").status_code not in (401, 403):
                    sys.exit(f"{service} 匿名 API 访问未按预期被拒绝")
            if ready:
                print(service, "就绪")
                break
        except (httpx.HTTPError, ValueError):
            pass
        if time.monotonic() >= deadline:
            sys.exit(f"{service} 未就绪，请检查 screen -r aniu21")
        time.sleep(1)
PY
}

show_status() {
  owned_session || die 'aniu21 未运行'
  windows
  printf '\n'
  local bad=0 name
  for name in marketd backend frontend; do probe "$name" 0 || bad=1; done
  (( bad == 0 )) || die '部分服务未就绪'
  echo '局域网访问地址为 http://<服务器内网IP>:3003'
  (hostname -I 2>/dev/null || true) |
    awk '{for (i=1;i<=NF;i++) if ($i ~ /^[0-9.]+$/) print "http://" $i ":3003"}'
  echo "进入窗口：screen -r $session"
}

check_idle() {
  [[ -z "$(find_session)" ]] || die "已有 $session 会话，请检查 screen -ls"
  local listeners
  listeners=$(ss -H -ltn)
  if awk '$4 ~ /:(18766|8000|3003)$/ {print; used=1} END {exit !used}' <<<"$listeners"; then
    die '端口被占用，未停止已有服务'
  fi
}

case "$mode" in
  --status) show_status; exit 0 ;;
  --stop) stop_services; exit 0 ;;
esac
for cmd in ss go npm node; do
  command -v "$cmd" >/dev/null || die "缺少 $cmd"
done
[[ -x "$PY" ]] || die "缺少 Python 虚拟环境 $PY"
[[ "$SQLITE_DB_PATH" == /* && -f "$SQLITE_DB_PATH" && -s "$SQLITE_DB_PATH" ]] ||
  die "请指定已有数据库的绝对路径，当前值为 $SQLITE_DB_PATH"
"$PY" - <<'PY'
import os, sqlite3, uvicorn, httpx
from contextlib import closing
from pathlib import Path
from app.core.config import Settings
from app.db.migrations import pending
s = Settings()
if not s.app_login_password:
    raise SystemExit("请在 backend/.env 设置 APP_LOGIN_PASSWORD")
db = Path(os.environ["SQLITE_DB_PATH"]).resolve(strict=True)
if s.sqlite_db_path.resolve() != db:
    raise SystemExit("数据库配置不一致")
if pending(db):
    raise SystemExit("数据库结构尚未就绪或暂时不可读，请先核对迁移状态和文件权限")
with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as c:
    trade = c.execute("SELECT trade_enabled FROM app_settings LIMIT 1").fetchone()
    jobs = c.execute("SELECT COUNT(*) FROM strategy_schedules WHERE enabled=1").fetchone()[0]
switch = ("开启" if trade[0] else "关闭") if trade else "未配置"
print(f"数据库 {db}\n交易开关{switch}，已启用定时任务 {jobs} 条")
PY
if [[ "$mode" == --start || "$mode" == --restart ]]; then
  [[ -t 0 ]] || die '启动或重启须在交互终端确认，可能恢复已有定时任务和交易'
  read -r -p '确认已核对数据库、停止其他实例，并允许恢复已启用调度？输入 START 继续：' confirmation
  [[ "$confirmation" == START ]] || die '未确认启动，未改变运行中的服务'
fi
if [[ "$mode" == --restart ]]; then stop_services; fi
check_idle
echo '启动后将恢复已有调度。请先停掉旧版后端及容器，HTTP 3003 仅限可信局域网。'
if [[ "$mode" == --check ]]; then echo '本机预检通过，未启动服务'; exit 0; fi

# Complete both builds before resuming any scheduled work.
(cd "$ROOT/marketd" && go build -buildvcs=false -o "$STATE/aniu-marketd" .)
(
  cd "$ROOT/frontend"
  if [[ ! -x node_modules/.bin/vite || package-lock.json -nt node_modules/.package-lock.json ]]; then
    npm ci
  fi
  npm run build
  test -s dist/index.html
)
check_idle
trap 'echo "启动未完成，后端可能已在运行。请检查 screen -ls 和 screen -r aniu21，勿重复启动。" >&2' ERR
# Close the launcher lock before handing control to the Screen server.
screen -c /dev/null -dmS "$session" -t marketd bash -ec '
  cd "$ROOT/backend"
  ANIU_GOTDX_TOKEN=$("$PY" -c "from app.core.config import Settings; print(Settings().gotdx_token)")
  export ANIU_GOTDX_TOKEN
  exec "$STATE/aniu-marketd" -listen 127.0.0.1:18766
' 9>&-
# Detached startup can return before the Screen control socket appears.
for attempt in {1..40}; do
  socket=$(find_session)
  [[ -n "$socket" ]] && break
  sleep 0.1
done
[[ -n "$socket" && "$socket" != *$'\n'* ]] || die '无法识别新会话，请检查 screen -ls'
printf '%s %s\n' "$socket" "$ROOT" > "$STATE/owner"
probe marketd 30
screen -S "$socket" -X screen -t backend bash -ec '
  cd "$ROOT/backend"
  exec "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
' 9>&-
probe backend 180
screen -S "$socket" -X screen -t frontend bash -ec '
  cd "$ROOT/frontend"
  exec ./node_modules/.bin/vite preview --host 0.0.0.0 --port 3003 --strictPort
' 9>&-
probe frontend 30
trap - ERR
show_status
