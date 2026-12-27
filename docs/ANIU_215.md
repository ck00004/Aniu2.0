# Aniu 2.1.5 升级与验收

适用于运行 2.1.4、结构号 20104 的单实例部署。更新主模型请求组装、调度重试和运行审计。短线擒龙策略、完整提示词模板、风控阈值、原有定时配置、交易开关、模型分配和 Token 预算均沿用原值。工具摘录的长度会随本轮余量变化。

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
  git show "$TARGET:backend/app/__init__.py" | grep -F '__version__ = "2.1.5"'
  ./start-aniu-lan.sh --stop
  ss -H -ltn | awk '$4 ~ /:(18766|8000|3003)$/ {print; used=1} END {exit !!used}'
  SAVE="$HOME/aniu-backups/$(date +%Y%m%d-%H%M%S)-pre215"
  mkdir -p "$SAVE"
  echo "请记录备份目录 $SAVE"
  git rev-parse HEAD > "$SAVE/previous-commit"
  if test -f backend/.env; then cp backend/.env "$SAVE/backend.env"; fi
  git merge --ff-only "$TARGET"
  test "$(git rev-parse HEAD)" = "$TARGET"
  backend/.venv/bin/python -m pip install -r backend/requirements.txt pytest-socket socksio
  ./check-aniu-215.sh
  (
    cd backend
    .venv/bin/python -m scripts.verify_upgrade_215 --db "$SQLITE_DB_PATH" --backup "$SAVE/before.sqlite3"
  )
  ./start-aniu-lan.sh --check
)
```


若验证失败请保留停机状态并检查输出。备份含私密数据。核验脚本只读打开原库，用 SQLite Backup API 备份，在独立临时副本上执行初始化并对比完整应用与研究配置、定时记录、记忆和意图等。没有迁移步骤，也无需清理历史或重新导入提示词。重复执行时指定新的备份路径。

单独复测可在仓库根目录执行 `./check-aniu-215.sh`。它使用 Git 归档隔离部署文件和真实数据库，保留原 25 项验收文件的指纹检查，覆盖后端禁网测试、前端测试与生产构建、Go test、vet、build 和脚本语法。已有依赖与锁文件一致时可用 `ANIU_TEST_REUSE_NODE_MODULES=1 ./check-aniu-215.sh`。只跑新增用例可执行下列命令。

```bash
(
  set -euo pipefail
  cd "$HOME/Aniu2.0"
  (cd backend && PYTHONPATH=.:tests ANIU_GOTDX_URL= ANIU_MX_BREADTH=false MX_API_URL=https://test.invalid \
    .venv/bin/python -m pytest -q --disable-socket --allow-unix-socket tests/test_release_215.py)
  (cd frontend && node --test tests/context215.test.ts)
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


健康检查的 version 应为 2.1.5，schema_version 仍为 2.1.4，迁移状态为 ready。按 Ctrl+A 再按 D 脱离。前端监听 0.0.0.0:3003，可信局域网访问 `http://服务器内网IP:3003`。后端和行情网关仍监听本机。

## 4. 运行后验收

进入「研究工作台」，选择新版运行，查看「主模型逐轮上下文」。可直接查看自然产生的记录，无需手动重跑交易任务。

| 范围 | 结果与限制 |
|---|---|
| 条件选股 | 主模型接收带原始行号的候选摘录，保留数据日期、已有字段和来源标记。按板块交替取样，优先保留风险线索。收到数、上游声明总数与展示数分别记录。查原件时用运行、工具调用编号和行号定位。需要深入核实时可细化查询。 |
| 妙想新闻 | 同一响应按完整行去重，区分不同来源、时间、修订和相反报道。来源或时间缺失会标注。长文摘录可能省略细节。金十、财联社仍按独立来源、日期和版本核验。 |
| 每轮预算 | 首轮保留既有预留量。工具循环、补读、复核和非流式重试都重算，计入定义、调用、推理续接、并发预留和已消耗量。先精简旧输入，再给同批工具分配剩余空间。选股和新闻摘录分别最多约 12000 和 6000 个估算 Token，实际可更少。完整当前规则、持仓、资产、委托和自选清单不截断。必要证据放不下就拒发。 |
| 重试 | 本地确定性超限停止整轮自动重试。上游明确报上下文超限时，只在尚未尝试写入、资料仍有效并能缩减时，最多重新发送一次缩小后的模型请求。网络故障按原时限和次数处理，进入执行阶段或存在未确认意图时不重新发起整轮。 |
| 失败历史 | 失败的旧输入在下一轮以摘要出现，保留后端事实及未知状态。保留原始记录和失败时点的工具原件。当日尝试次数仍含失败，分析序号仅按当日已完成分析递增。 |
| 用量 | 请求前估算与回执分列。主模型消耗已包含在研究运行汇总中。没有完整回执时可出现估算，不能当作服务商账单。被本地拦截的请求不计消耗。任务表 API 次数是工具次数。历史缺失回执不回填，旧记录可查运行消耗分环节统计。 |
| 资讯协调 | 定时重试提前准备，必要时让出调度轮询，等待至多 90 秒且不超过快照时限的一半，保留原截止前的处理时间。新时段优先。超时、修订、过期或缺源保持原有只读限制。 |

回归使用合成数据按 57635、665365 和 1108822 字节生成不同规模的选股响应，其他用例覆盖同批新闻、精确边界、重试、未确认意图及失败存储。测试不连接真实账户、模型或行情服务。真实来源结构变化可能导致不可识别，需检查工具原件和数据缺口。

## 5. 回退到升级前代码

先核对是否存在运行中任务和待确认委托。两个版本结构相同，回退代码继续用现库，避免丢失新的委托和防重记录。以下命令会切换到升级前提交的分离 HEAD，保留本地 main 分支。停止旧实例并核对版本后才可再次启动。

```bash
(
  set -euo pipefail
  cd "$HOME/Aniu2.0"
  read -r -p '请输入升级备份目录的绝对路径 ' SAVE
  OLD=$(cat "$SAVE/previous-commit")
  git show "$OLD:backend/app/__init__.py" | grep -F '__version__ = "2.1.4"'
  git diff --quiet
  git diff --cached --quiet
  export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
  ./start-aniu-lan.sh --stop
  git switch --detach "$OLD"
  ./start-aniu-lan.sh --check
  ./start-aniu-lan.sh --start
  ./start-aniu-lan.sh --status
)
```
