# Aniu 2.1.4 自选股对账、额度监控与升级

从 2.1.3 单实例升级。数据库由 20101 升至 20104。对现有自选意图和调用日志增加字段，保留旧记录。升级不会自动清理记忆，也不修改短线擒龙核心提示词、风控阈值、定时配置或交易开关。不要在 20104 库上强行运行要求 20101 的旧清理脚本。

## 1. 先检查部署

在没有任务、下单或撤单正在执行的维护时段操作。确认 origin 指向 ck00004/Aniu2.0，检查实际数据库路径。下面默认使用 `$HOME/Aniu2.0/backend/data/aniu21-private.sqlite3`。如有其他 Screen 或 Python 进程，先核对它的工作目录和数据库，避免两个实例同时写入。不要根据进程名直接结束其他程序。

```bash
cd "$HOME/Aniu2.0"
git status --short --branch
git remote get-url origin
screen -ls || true
./start-aniu-lan.sh --status
ss -ltnp | grep -E ':(18766|8000|3003)\b' || true
```


## 2. 拉取、全量测试、备份和升级

使用原有虚拟环境、Node.js 24 和 Go 1.27 或以上版本。预留数据库与 WAL 合计至少四倍的可用空间，最低 256 MiB。安装依赖可能需要网络。可事先通过 `export ANIU_REV=发布提交号` 锁定版本，否则使用当前 main 并检查版本号。

```bash
(
  set -euo pipefail
  umask 077
  cd "$HOME/Aniu2.0"
  export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
  test -s "$SQLITE_DB_PATH"
  test -x backend/.venv/bin/python
  test "$(git branch --show-current)" = main
  git diff --quiet
  git diff --cached --quiet
  git fetch origin main
  TARGET=$(git rev-parse "${ANIU_REV:-FETCH_HEAD}^{commit}")
  git merge-base --is-ancestor HEAD "$TARGET"
  git merge-base --is-ancestor "$TARGET" FETCH_HEAD
  git show "$TARGET:backend/app/__init__.py" | grep -F '__version__ = "2.1.4"'
  ./start-aniu-lan.sh --stop
  ss -H -ltn | awk '$4 ~ /:(18766|8000|3003)$/ {print; used=1} END {exit !!used}'
  SAVE="$HOME/aniu-backups/$(date +%Y%m%d-%H%M%S)-pre214"
  mkdir -p "$SAVE"
  echo "请记录备份目录 $SAVE"
  git rev-parse HEAD > "$SAVE/previous-commit"
  if test -f backend/.env; then cp backend/.env "$SAVE/backend.env"; fi
  git merge --ff-only "$TARGET"
  test "$(git rev-parse HEAD)" = "$TARGET"
  backend/.venv/bin/python -m pip install -r backend/requirements.txt pytest-socket socksio
  ./check-aniu-214.sh
  (
    cd backend
    .venv/bin/python -m scripts.verify_upgrade_214 --db "$SQLITE_DB_PATH" --backup "$SAVE/before.sqlite3" --apply
  )
  ./start-aniu-lan.sh --check
)
```


任一步失败时保持停机。记录 SAVE 的路径，备份内有私密信息，不要上传。升级脚本用 SQLite Backup API 备份，先迁移临时副本，核对结构、外键、应用与研究配置、定时任务、记忆、两类意图及调用记录。全部通过后，`--apply` 才允许迁移指定库并再次核对。脚本不会启动服务。省略 `--apply` 只做备份与副本演练，再次运行需指定新的备份文件名。

单独复测可在仓库根目录执行 `./check-aniu-214.sh`。它使用 Git 归档隔离部署文件和真实数据库，保留原 25 项验收文件的指纹检查，覆盖后端禁网测试、前端测试与生产构建、Go test、vet、build 和脚本语法。已有依赖与锁文件一致时可用 `ANIU_TEST_REUSE_NODE_MODULES=1 ./check-aniu-214.sh`。只跑新增用例可执行下列命令。

```bash
(
  set -euo pipefail
  cd "$HOME/Aniu2.0"
  (cd backend && PYTHONPATH=.:tests ANIU_GOTDX_URL= ANIU_MX_BREADTH=false MX_API_URL=https://test.invalid \
    .venv/bin/python -m pytest -q --disable-socket --allow-unix-socket tests/test_release_214.py)
  (cd frontend && node --test tests/mx214.test.ts)
)
```

## 3. 恢复三个 Screen 窗口

确认预检通过且没有其他实例占用同一数据库后，在交互终端输入 START。原来启用的定时任务会恢复，可能触发模型请求和模拟交易。

```bash
cd "$HOME/Aniu2.0"
export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
./start-aniu-lan.sh --start
./start-aniu-lan.sh --status
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/health/migration
screen -r aniu21
```


健康检查的 version 与 schema_version 均应为 2.1.4，迁移状态为 ready。按 Ctrl+A 再按 D 脱离。前端监听 0.0.0.0:3003，可信局域网访问 `http://服务器内网IP:3003`。后端和行情网关仍监听本机。

## 4. 上线后检查

进入「账户总览 → 妙想接口用量」。点击分组查看接口合计、来源、定时任务编号和运行编号。查看页面时原有账户卡片可能读取账户信息，单独点击「刷新本地统计」只读本库。手动刷新或重新进入页面更新数据。

| 项目 | 预期行为 |
|---|---|
| 后台自选核验 | 每条意图最多 4 次。最早在发起后 1 分钟，再间隔 5、15、60 分钟。按分钟调度，忙碌、任务临近或没有启用的调度时会推迟。同批只查一次。 |
| 重启恢复 | 请求前持久化次数与下次时间，崩溃可能消耗一次尝试，不会重置额度或立即重放。已过 24 小时、次数已满或下次核验超过时限时，停止独立查询并展示人工复核。 |
| 防重复 | 未确认的 submitted / unknown 继续阻止同一标的双向写入。不会因超时删除意图、标记失败或重试写操作。交易委托对账保持独立。 |
| 复用清单 | 正常分析或定时读取的完整清单可核对历史意图。精确匹配代码或名称。计数冲突、截断和无法确认目标身份的清单不能据此解锁。核验只确认当前目标状态，不能证明某一次请求的因果。 |
| 113 熔断 | HTTP 200 内的业务 status=113 或 code=113 计作失败。从上海当日调用日志恢复状态。自选读取与管理共用额度，触发后不再发出自选查询，写入预检保持阻断。其他自动读取按具体接口暂停，次日零点后允许正常请求。交易执行前的必要核验、下单和撤单仍走原流程。 |
| 监控口径 | 成功、失败及其中的 113 分开计数。参考额度只供估计，其他客户端、套餐或多把密钥会影响准确性。统计和熔断以本库为范围。实际余量以妙想为准。升级前的调用显示历史来源未知。 |
| 人工核对 | 「查询一次」会读取一次妙想清单，仅核实所选意图。仍不确定时保留阻塞。确认远端结果后，才可用「登记结论」选择已达成或已确认未执行，填写依据并确认。保留用户、时间、原状态和依据，页面显示最近 50 条。两种操作均不向妙想发出写请求。 |

旧意图可留待正常清单核对。若只有一条超过 24 小时的未确认意图，不应再看到它造成每小时约 60 次后台自选查询。正常的研究、主模型和写操作核验仍会产生必要调用。不要只因某次查询未命中就判定原请求未执行。

## 5. 安全回退

2.1.3 无法使用 20104 数据库。仅在升级后还没有产生新业务写入时，使用下面的命令准备旧代码与升级前副本。若已产生新委托、意图或人工处置，先停机保留现库与 WAL，核实远端状态并核对增量，避免旧库丢失防重信息。

```bash
(
  set -euo pipefail
  umask 077
  cd "$HOME/Aniu2.0"
  read -r -p '请输入升级时记录的备份目录绝对路径 ' SAVE
  test -s "$SAVE/before.sqlite3"
  OLD=$(cat "$SAVE/previous-commit")
  git cat-file -e "$OLD^{commit}"
  git diff --quiet
  git diff --cached --quiet
  ./start-aniu-lan.sh --stop
  RESTORE="$SAVE/restore-$(date +%Y%m%d-%H%M%S).sqlite3"
  test ! -e "$RESTORE"
  cp "$SAVE/before.sqlite3" "$RESTORE"
  git switch --detach "$OLD"
  echo "已保留当前库。回退副本为 $RESTORE"
  SQLITE_DB_PATH="$RESTORE" ./start-aniu-lan.sh --check
)
```

此步骤不会启动旧服务。后续命令持续使用选定的 SQLITE_DB_PATH。
