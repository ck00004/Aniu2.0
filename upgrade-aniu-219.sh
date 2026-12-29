#!/usr/bin/env bash
# Run at the root of the deployment checkout, from a copy of the target script.
set -Eeuo pipefail
umask 077
die() { printf '升级停止。%s\n' "$*" >&2; exit 1; }
phase=预检
trap 'printf "升级中止，阶段为 %s，出错行 %s。请核对终端输出和服务状态。\n" "$phase" "$LINENO" >&2' ERR
echo '===== Aniu 2.1.9 升级预检 ====='
[[ $# == 1 && $1 =~ ^[0-9a-f]{40}$ ]] || die '请提供已获取的 2.1.9 完整提交号'
target=$1
base=6a714e8dd21e3af3589439e29d2fe0953445d8c0
root=$(git rev-parse --show-toplevel)
[[ "$(pwd -P)" == "$root" ]] || die '请先进入 Aniu2.0 仓库根目录'
py="$root/backend/.venv/bin/python"
export SQLITE_DB_PATH="${SQLITE_DB_PATH:-$root/backend/data/aniu21-private.sqlite3}"
cal=backend/app/data/trading_calendar.json
[[ -x "$py" && "$SQLITE_DB_PATH" == /* && -f "$SQLITE_DB_PATH" && -s "$SQLITE_DB_PATH" ]] ||
  die '请检查 Python 虚拟环境和已有数据库的绝对路径'
for cmd in screen ss npm node go flock cmp; do
  command -v "$cmd" >/dev/null || die "缺少 $cmd"
done
exec 8>"$(git rev-parse --git-path upgrade-aniu-219.lock)"
flock -n 8 || die '另一次升级正在运行'
git merge-base --is-ancestor "$target" refs/remotes/origin/main || die '目标提交未在 origin/main 上找到'
[[ "$(git rev-parse "$target^")" == "$base" ]] || die '目标提交的基线不匹配'
git show "$target:backend/app/__init__.py" | grep -Fx '__version__ = "2.1.9"' || die '目标版本不符'
git diff --exit-code --stat "$base" "$target" -- "$cal" || die '远端日历已更改，请先核对'
check_checkout() {
  [[ "$(git branch --show-current)" == main && "$(git rev-parse HEAD)" == "$base" ]] ||
    die '仅支持从 6a714e8（2.1.8）所在的 main 分支升级'
  git diff --cached --exit-code --stat || die '暂存区存在修改'
  git diff --exit-code --stat -- . ":(exclude)$cal" || die '除本地日历外存在其他修改'
  [[ -s "$cal" && -f "$cal" && ! -L "$cal" ]] || die '找不到本地交易日历或其类型异常'
  while IFS= read -r -d '' name; do
    [[ ! -e "$name" && ! -L "$name" ]] || die "新文件与本地文件重名 $name"
  done < <(git diff --diff-filter=A --name-only -z "$base" "$target")
}
check_checkout
"$py" -c 'import pytest, pytest_socket, socksio' || die '请先按文档安装测试依赖'
mkdir -p "$HOME/aniu-backups"
save=$(mktemp -d "$HOME/aniu-backups/$(date +%Y%m%d-%H%M%S)-pre219-XXXXXX")
echo "本次备份目录 $save"
git rev-parse HEAD > "$save/previous-commit"
cp -p -- "$cal" "$save/calendar-preflight.json"
workdir=$(mktemp -d)
tree=$workdir/candidate
cleanup() {
  if [[ -f "$tree/.git" ]]; then
    git -C "$root" worktree remove "$tree" || echo "请核对临时工作树 $tree" >&2
  fi
  rmdir "$workdir" 2>/dev/null || true
}
trap cleanup EXIT
phase=隔离验收
echo "===== $phase，当前服务保持原状态 ====="
git worktree add --detach "$tree" "$target"
if [[ "${ANIU_TEST_REUSE_NODE_MODULES:-0}" == 1 ]]; then
  [[ -d "$root/frontend/node_modules" ]] || die '没有可复用的前端依赖'
  cp -a "$root/frontend/node_modules" "$tree/frontend/"
fi
ANIU_TEST_PYTHON="$py" "$tree/check-aniu-219.sh" 2>&1 | tee "$save/acceptance-219.log"
check_checkout
phase=停止旧服务
echo "===== $phase，请在无任务运行的维护窗口执行 ====="
./start-aniu-lan.sh --stop
ss -H -ltn | awk '$4 ~ /:(18766|8000|3003)$/ {print; used=1} END {exit !!used}' ||
  die '旧服务端口仍被占用，未更新代码'
phase=备份与数据库副本验证
echo "===== $phase ====="
check_checkout
cp -p -- "$cal" "$save/trading_calendar.json"
if [[ -f backend/.env ]]; then cp -p -- backend/.env "$save/backend.env"; fi
(
  cd "$tree/backend"
  "$py" -m scripts.verify_upgrade_219 --db "$SQLITE_DB_PATH" --backup "$save/before.sqlite3"
)
phase=快进与日历核对
echo "===== $phase ====="
check_checkout
cmp -- "$cal" "$save/trading_calendar.json"
git merge --ff-only "$target"
[[ "$(git rev-parse HEAD)" == "$target" ]] || die '当前提交与目标不符'
cmp -- "$cal" "$save/trading_calendar.json"
sha256sum "$cal" "$save/trading_calendar.json"
phase=启用证据有效期
echo "===== $phase ====="
(
  cd backend
  "$py" -m scripts.verify_upgrade_219 --db "$SQLITE_DB_PATH" --apply-from "$save/before.sqlite3"
)
phase=启动前检查
./start-aniu-lan.sh --check
cmp -- "$cal" "$save/trading_calendar.json"
echo "Aniu 2.1.9 验收完成，日历逐字节一致，未启动服务。备份目录 $save"
