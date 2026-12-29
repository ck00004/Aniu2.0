#!/usr/bin/env bash
# Test the committed release in an isolated tree without server .env or trading data.
set -euo pipefail
umask 077
root=$(cd -- "$(dirname -- "$0")" && pwd -P)
cd "$root"
py=${ANIU_TEST_PYTHON:-"$root/backend/.venv/bin/python"}
[[ "$py" = /* && -x "$py" ]] || { echo '请指定后端虚拟环境的 Python 绝对路径'; exit 1; }
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
echo "验收提交 $(git rev-parse HEAD)"
git archive HEAD | tar -x -C "$tmp"
cd "$tmp"
bash -n start-aniu-lan.sh
bash -n check-aniu-2111.sh
bash -n upgrade-aniu-2111.sh
(
  cd backend
  unset SQLITE_DB_PATH MX_APIKEY OPENAI_API_KEY OPENAI_BASE_URL OPENAI_MODEL
  unset JIN10_API_BASE_URL CLS_API_BASE_URL APP_LOGIN_PASSWORD ANIU_RESEARCH_PROVIDERS
  export ANIU_GOTDX_URL= ANIU_MX_BREADTH=false MX_API_URL=https://test.invalid
  export PYTHONPATH=.:tests
  echo "1ca8d1bd80c4bc9541c689406f3297100a3a30d84720eeaae99876416f55b2a8  tests/test_aniu211_review.py" | sha256sum -c -
  "$py" -m pytest -q --disable-socket --allow-unix-socket --tb=short
)
(
  cd frontend
  if [[ "${ANIU_TEST_REUSE_NODE_MODULES:-0}" == 1 ]]; then
    # Only reuse an installation matching the release lock. No change to the live tree.
    cp -a "$root/frontend/node_modules" .
    "$py" - <<'PY'
import json
from pathlib import Path
lock, installed = [json.loads(Path(p).read_text())['packages'] for p in
                   ['package-lock.json', 'node_modules/.package-lock.json']]
for name, info in lock.items():
    if not name or (info.get('optional') and name not in installed):
        continue
    if any(info.get(k) != installed.get(name, {}).get(k) for k in ('version', 'integrity')):
        raise SystemExit('依赖与锁文件不符，请使用 npm ci 重装')
PY
  else
    npm ci
  fi
  npm test
  npm run build
  test -s dist/index.html
)
(cd marketd && go test -count=1 ./... && go vet ./... && go build -buildvcs=false -o "$tmp/aniu-marketd" .)
echo "Aniu 2.1.11 回归通过，未启动部署服务"
