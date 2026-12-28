# Aniu 2.1.8 升级与验收

适用于 2.1.7 主分支提交 `3109581f60f5df26882902578a863903c8a7e394`，SQLite 结构保持 20104。无新运行依赖。不改短线擒龙策略、提示词、风控阈值、定时配置、交易开关、模型或 Token 预算。请在没有任务运行的维护窗口操作。启动会恢复已有调度。

## 本次改动

1. 正式批次与预热独立。预热按近期耗时提前，在正式采集开始时让位。已经在途的模型请求可能仍会计费，返回后不能覆盖新的检查点。分析任务的计划时间不变。
2. 金十、财联社按各自记录增量分析，单路完成即可供研究读取。部分结果不授予写资格。正式采集时间和各路版本都必须有效，不能用摘要完成时间延长有效期。
3. 资讯未就绪时，行情和研究快照仍独立计时。各项年龄必须非负且小于原有上限，300 秒整即失效。跨交易阶段、修订、撤回和未来时间继续拒绝。
4. 协作任务在有完整行情、时间和预算允许时，将候选研究与实时决策分开。按同配置、同主模型最近 20 次中最多 5 次复核耗时估算余量。原预算内最多重新决策一次。旧动作作废，新决策独立读取必需工具，重做复核和执行前核验。否决、已发送或状态未知的写操作不重放。若仍然太慢，本轮只读。
5. 自选规划保留 reason、purpose、trigger、invalidate、evidence 和单个目标代码。协作运行缺少依据或证据无法核对时拦截，妙想只收到操作指令。
6. 为复核提供目标行情、候选材料、研究意见和自选清单回读时间、总数、成员关系及一致性。新标的可额外读取 gotdx，不能用候选报价替代自选全量核验。
7. 在研究工作台查看预热、正式采集、各来源分块与合并耗时、锁占用和等待、复核余量。任务详情并列显示多项阻断原因。历史数据只展示原有记录。
8. 离线回放 #2939 时序，覆盖超慢预热、复核迟到、证据修订、旧草案隔离、引用错误和零次写入。只读脚本不重跑任务，不返回提示词或模型摘要。

## 升级

在服务器 Bash 运行。需要现有的后端虚拟环境、GNU Screen、Node.js、npm、Go 和原启动脚本所需的工具。请预留数据库大小至少四倍的可用空间，另留出构建所需空间。先验证版本和其他改动，再从 Git 归档运行所有回归测试，成功后才停止本项目的 `aniu21` 会话。测试依赖已安装时不会安装新包。

```bash
(
  set -Eeuo pipefail
  umask 077
  cd "$HOME/Aniu2.0"
  export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
  git fetch origin main
  BASE=3109581f60f5df26882902578a863903c8a7e394
  REV=$(git rev-list --first-parent --reverse "$BASE..origin/main" | sed -n '1p')
  test -n "$REV"
  git show "$REV:backend/app/__init__.py" | grep -Fx '__version__ = "2.1.8"'
  PY="$PWD/backend/.venv/bin/python"
  "$PY" -c 'import pytest,pytest_socket,socksio' || "$PY" -m pip install pytest pytest-socket socksio
  SCRIPT=$(mktemp)
  trap 'rm -f -- "$SCRIPT"' EXIT
  git show "$REV:upgrade-aniu-218.sh" > "$SCRIPT"
  bash "$SCRIPT" "$REV"
)
```

默认使用 `npm ci` 安装隔离测试依赖。已有 2.1.7 的完整依赖时，可在上面的 `bash "$SCRIPT" "$REV"` 前加入 `export ANIU_TEST_REUSE_NODE_MODULES=1`，脚本会比对锁文件。Go 依赖需预先缓存或可下载。禁网约束针对后端用例。

升级允许 `backend/app/data/trading_calendar.json` 有未暂存修改。要求两个提交的日历内容完全相同。停机前后均会备份日历，以停机后的文件为准。快进合并前后和启动预检后逐字节核对，不会还原、清空或暂存日历。出现其他已跟踪修改、已暂存改动或同名新文件时会停止并提示。升级后 Git 仍可显示日历为 `M`，这是预期现象。

终端会打印独立目录 `~/aniu-backups/*-pre218-*`。其中包括原提交、最终日历、可选的私有配置备份、验收日志及 SQLite 一致性备份。脚本只初始化临时数据库副本，核对应用和研究配置、完整提示词、定时记录、记忆、意图及接口调用记录。任何失败都请先核对所在阶段和服务状态。不要上传数据库或环境文件。

## 本地只读核查及复测

可先核查历史拦截，例如 12 月 28 日的 #2939。命令仅按任务读取状态、执行动作与意图的统计数，不访问券商、新闻或模型，不输出账号、委托详情或原提示词。旧任务可能没有新版时效信息。`error_class` 只有在库中存在重启标记时才会显示 `restart`。空记录不能证明未发送委托。若有中断或未决意图，先对照远端订单、成交和自选状态，勿直接重跑。

```bash
(
  set -Eeuo pipefail
  cd "$HOME/Aniu2.0/backend"
  DB="$PWD/data/aniu21-private.sqlite3"
  .venv/bin/python -m scripts.audit_freshness_218 --db "$DB" --run-id 2939
  .venv/bin/python -m scripts.audit_freshness_218 --db "$DB" --latest 5
)
```

全量验收已经包含在升级流程中。需要单独复测时执行以下命令。脚本从提交归档提取源码，绕开部署目录的 .env 和生产数据库，校验原 25 项独立验收文件指纹，运行后端禁网测试、前端测试和生产构建、Go test、vet、build 以及脚本语法检查。

```bash
cd "$HOME/Aniu2.0" && ./check-aniu-218.sh
```

## 启动和核验

确认当前数据库与调度后在交互终端输入 `START`。只在可信局域网开放前端 3003。网关和后端仅监听本机。观察下一次正常任务，再运行上面的 `--latest 5`，无需主动触发交易。核对 `freshness.events` 中的批次、时刻和截止余量。`renewals` 最多为 1。`eligible` 只表示决策时证据核验结果，实际执行以动作记录为准。

```bash
(
  set -Eeuo pipefail
  cd "$HOME/Aniu2.0"
  export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
  ./start-aniu-lan.sh --check
  ./start-aniu-lan.sh --start
  ./start-aniu-lan.sh --status
  curl --noproxy '*' -fsS http://127.0.0.1:8000/health
  echo
  curl --noproxy '*' -fsS http://127.0.0.1:8000/health/migration
  echo
  screen -ls
)
```

## 仅回退代码

数据库结构未改变。保留运行期间的新记录和当前日历，避免旧数据库覆盖新意图。请在无任务运行时操作。此操作将临时进入分离 HEAD，主分支仍保留 2.1.8。

```bash
(
  set -Eeuo pipefail
  umask 077
  cd "$HOME/Aniu2.0"
  export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
  OLD=3109581f60f5df26882902578a863903c8a7e394
  CAL=backend/app/data/trading_calendar.json
  test "$(git rev-parse HEAD^)" = "$OLD"
  git show HEAD:backend/app/__init__.py | grep -Fx '__version__ = "2.1.8"'
  git diff --cached --exit-code --stat
  git diff --exit-code --stat -- . ":(exclude)$CAL"
  git diff --exit-code --stat "$OLD" HEAD -- "$CAL"
  ./start-aniu-lan.sh --stop
  ./start-aniu-lan.sh --check
  SAVE=$(mktemp -d "$HOME/aniu-backups/pre-rollback218-XXXXXX")
  cp -p -- "$CAL" "$SAVE/trading_calendar.json"
  (cd backend && .venv/bin/python -m scripts.verify_upgrade_218 --db "$SQLITE_DB_PATH" --backup "$SAVE/before.sqlite3")
  git switch --detach "$OLD"
  cmp "$CAL" "$SAVE/trading_calendar.json"
  ./start-aniu-lan.sh --check
)
```

确认后按上方启动命令恢复。需再切回新版时先停机、检查工作树和日历，再执行 `git switch main`。
