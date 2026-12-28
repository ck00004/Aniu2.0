# Aniu 2.1.7 升级与验收

适用于 2.1.6 主分支提交 `6b0e50d979f535c0a4088617fb535c66fe14afd5`，SQLite 结构保持 20104。无新运行依赖。不改短线擒龙策略、提示词、风控阈值、定时配置、交易开关、模型或 Token 预算。请在没有任务运行的维护窗口操作。启动会恢复已有调度。

## 本次改动

1. 每次主模型请求记录剩余任务时间、行情、研究快照、资讯和交易阶段余量。行情日期、阶段和采集时间同时核验，300 秒边界到达即失效。缺失、未来或无时区的证据不能通过检查。
2. 只在写操作前且原任务还有余量时允许一次重新决策。旧轮次归档，动作失效。重新构造会话输入，必需工具从新一轮单独核验，按原规则执行反方复核和清单复查。已发生的写入、未知副作用、否决及执行中的动作不能靠此流程重放。
3. 定时资讯按任务 ID、实际计划时刻和配置匹配，重试用本次重试时间。按近期慢批次提前预热，预热不授予写入资格。金十与财联社保留各自的来源、版本、诊断和用量。
4. 研究结束再检查本时段批次。只有确实在准备时才短等，至多 90 秒，并为任务和阶段截止预留时间。迟到批次可触发一次新决策。可在原预算内补采一次，时间从采集开始算，补采失败或超时不能放行。
5. 区分慢速背景意见和实时证据。必要时在主模型决策前重新采集自选、指数、行情、分钟数据和原模式所需账户信息，注明背景研究时间。最新实时证据仍受原有风控和交易开关约束。
6. 按任务、下一个时段、交易阶段和各证据中最早到期的一项限制写入。执行器与最终发请求前重复核验。无足够时效时停止无效补查并保持只读。重新决策不重置任务预算，不能保证慢模型总能在窗口内完成。
7. 研究工作台记录每轮主模型耗时、发起原因和同角色同参数重复调用次数。统计包含必要复查。新统计不保存参数、密钥或提示词。重新决策的用量与原轮次同计。后台准备仍按原方式单独核算。
8. 任务详情区分上游异常、行情过期、批次未就绪、资料修订和服务重启。研究工作台单列决策时的证据资格。已完成的任务仍可能只读。增加合成时钟回放、旧计划隔离、复核、拒发与前端测试，以及历史中断的本地只读检查工具。

## 升级

在服务器 Bash 运行。需要现有的后端虚拟环境、GNU Screen、Node.js、npm、Go 和原启动脚本所需的工具。请预留数据库大小至少四倍的可用空间，另留出构建所需空间。先验证版本和其他改动，再从 Git 归档运行所有回归测试，成功后才停止本项目的 `aniu21` 会话。测试依赖已安装时不会安装新包。

```bash
(
  set -Eeuo pipefail
  umask 077
  cd "$HOME/Aniu2.0"
  export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
  git fetch origin main
  BASE=6b0e50d979f535c0a4088617fb535c66fe14afd5
  REV=$(git rev-list --first-parent --reverse "$BASE..origin/main" | sed -n '1p')
  test -n "$REV"
  git show "$REV:backend/app/__init__.py" | grep -Fx '__version__ = "2.1.7"'
  PY="$PWD/backend/.venv/bin/python"
  "$PY" -c 'import pytest,pytest_socket,socksio' || "$PY" -m pip install pytest pytest-socket socksio
  SCRIPT=$(mktemp)
  trap 'rm -f -- "$SCRIPT"' EXIT
  git show "$REV:upgrade-aniu-217.sh" > "$SCRIPT"
  bash "$SCRIPT" "$REV"
)
```

默认使用 `npm ci` 安装隔离测试依赖。已有 2.1.6 的完整依赖时，可在上面的 `bash "$SCRIPT" "$REV"` 前加入 `export ANIU_TEST_REUSE_NODE_MODULES=1`，脚本会比对锁文件。Go 依赖需预先缓存或可下载。禁网约束针对后端用例。

升级允许 `backend/app/data/trading_calendar.json` 有未暂存修改。要求两个提交的日历内容完全相同。停机前后均会备份日历，以停机后的文件为准。快进合并前后和启动预检后逐字节核对，不会还原、清空或暂存日历。出现其他已跟踪修改、已暂存改动或同名新文件时会停止并提示。升级后 Git 仍可显示日历为 `M`，这是预期现象。

终端会打印独立目录 `~/aniu-backups/*-pre217-*`。其中包括原提交、最终日历、可选的私有配置备份、验收日志及 SQLite 一致性备份。脚本只初始化临时数据库副本，核对应用和研究配置、完整提示词、定时记录、记忆、意图及接口调用记录。任何失败都请先核对所在阶段和服务状态。不要上传数据库或环境文件。

## 本地只读核查及复测

先核查历史中断，例如 12 月 28 日的 #2924。命令仅按任务读取状态、执行动作与意图的统计数，不访问券商、新闻或模型，不输出账号、委托详情或原提示词。旧任务可能没有新版时效信息。`error_class` 只有在库中存在重启标记时才会显示 `restart`。空记录不能证明未发送委托。若有中断或未决意图，先对照远端订单、成交和自选状态，勿直接重跑。

```bash
(
  set -Eeuo pipefail
  cd "$HOME/Aniu2.0/backend"
  DB="$PWD/data/aniu21-private.sqlite3"
  .venv/bin/python -m scripts.audit_freshness_217 --db "$DB" --run-id 2924
  .venv/bin/python -m scripts.audit_freshness_217 --db "$DB" --latest 5
)
```

全量验收已经包含在升级流程中。需要单独复测时执行以下命令。脚本从提交归档提取源码，绕开部署目录的 .env 和生产数据库，校验原 25 项独立验收文件指纹，运行后端禁网测试、前端测试和生产构建、Go test、vet、build 以及脚本语法检查。

```bash
cd "$HOME/Aniu2.0" && ./check-aniu-217.sh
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

数据库结构未改变。保留运行期间的新记录和当前日历，避免旧数据库覆盖新意图。请在无任务运行时操作。此操作将临时进入分离 HEAD，主分支仍保留 2.1.7。

```bash
(
  set -Eeuo pipefail
  umask 077
  cd "$HOME/Aniu2.0"
  export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
  OLD=6b0e50d979f535c0a4088617fb535c66fe14afd5
  CAL=backend/app/data/trading_calendar.json
  test "$(git rev-parse HEAD^)" = "$OLD"
  git show HEAD:backend/app/__init__.py | grep -Fx '__version__ = "2.1.7"'
  git diff --cached --exit-code --stat
  git diff --exit-code --stat -- . ":(exclude)$CAL"
  git diff --exit-code --stat "$OLD" HEAD -- "$CAL"
  ./start-aniu-lan.sh --stop
  ./start-aniu-lan.sh --check
  SAVE=$(mktemp -d "$HOME/aniu-backups/pre-rollback217-XXXXXX")
  cp -p -- "$CAL" "$SAVE/trading_calendar.json"
  (cd backend && .venv/bin/python -m scripts.verify_upgrade_217 --db "$SQLITE_DB_PATH" --backup "$SAVE/before.sqlite3")
  git switch --detach "$OLD"
  cmp "$CAL" "$SAVE/trading_calendar.json"
  ./start-aniu-lan.sh --check
)
```

确认后按上方启动命令恢复。需再切回新版时先停机、检查工作树和日历，再执行 `git switch main`。
