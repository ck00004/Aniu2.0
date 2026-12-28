# Aniu 2.1.6 升级与验收

适用于 2.1.5 主分支提交 `59894c71d314c8005ef3d3106002f095fe195065`，SQLite 结构保持 20104。无新运行依赖。不改短线擒龙策略、提示词、风控阈值、定时配置、交易开关、模型或 Token 预算。请在没有任务运行的维护窗口操作。启动会恢复已有调度。

## 本次改动

1. 优先解析 `result.data.data.llmSearchResponse.data`，保留旧版列表及 JSON 字符串兼容。检索请求、拆分词、追踪字段均不可作为新闻。
2. 逐条保留原序号、标题、正文摘录、日期、发布日期、来源及可用的机构、代码、链接、权威等级、社区标记、类型与评分。缺失来源保持未知。只对同一响应内完全相同的原记录去重，保留不同来源和修订。原件仍随工具结果归档。
3. 明确区分成功、业务或 HTTP 错误、网络故障、额度用尽、合法空结果、结构未知、有记录但不可用和预算不足。成功返回空列表仍缺少新闻证据，可换词查询。没有有效新闻的分析任务仍拦截写操作。
4. 同一轮对解析失败的同一查询只在本地重解析。连续两次上游响应发生同类、同结构解析失败，暂停本轮后续新闻请求。保留工具配对和原有工具次数上限。仅缺新闻且已确定解析失败或额度耗尽时，跳过无效的补查，避免整轮自动重跑。下一轮独立判定，业务码 113 仍由已有的接口日额度保护处理。
5. 原始条数等于可用、重复和无效之和，可用条数等于展示和省略之和。选股和新闻的空列表展示数、遗漏数均为零。主模型的预算仍按每次请求核算，最小证据放不下时拒发。
6. 研究工作台的“妙想新闻检索”按工具调用统计。可用占比为可用条数除以已知原始条数。送达按同一调用在有成功回执的主模型请求中展示最多的一轮计算。节省是该轮原始载荷和摘录的估算差额，不能当作账单。失败与本地重解析不计节省。金十和财联社仍独立统计。旧记录不回填。
7. 新增结构、异常、隔离、审计、预算和执行限制测试，提供原始 SQLite 归档只读回放。诊断包仅有字段结构，自动化测试使用合成值。回放核对本地解析及新闻必需项，不重跑历史决策。

## 升级

在服务器 Bash 运行。需要现有的后端虚拟环境、GNU Screen、Node.js、npm、Go 和原启动脚本所需的工具。请预留数据库大小至少四倍的可用空间，另留出构建所需空间。先验证版本和其他改动，再从 Git 归档运行所有回归测试，成功后才停止本项目的 `aniu21` 会话。测试依赖已安装时不会安装新包。

```bash
(
  set -Eeuo pipefail
  umask 077
  cd "$HOME/Aniu2.0"
  export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
  git fetch origin main
  BASE=59894c71d314c8005ef3d3106002f095fe195065
  REV=$(git rev-list --first-parent --reverse "$BASE..origin/main" | sed -n '1p')
  test -n "$REV"
  git show "$REV:backend/app/__init__.py" | grep -Fx '__version__ = "2.1.6"'
  PY="$PWD/backend/.venv/bin/python"
  "$PY" -c 'import pytest_socket,socksio' || "$PY" -m pip install pytest-socket socksio
  SCRIPT=$(mktemp)
  trap 'rm -f -- "$SCRIPT"' EXIT
  git show "$REV:upgrade-aniu-216.sh" > "$SCRIPT"
  bash "$SCRIPT" "$REV"
)
```

默认使用 `npm ci` 安装隔离测试依赖。已有 2.1.5 的完整依赖时，可在上面的 `bash "$SCRIPT" "$REV"` 前加入 `export ANIU_TEST_REUSE_NODE_MODULES=1`，脚本会比对锁文件。Go 依赖需预先缓存或可下载。禁网约束针对后端用例。

升级允许 `backend/app/data/trading_calendar.json` 有未暂存修改。要求两个提交的日历内容完全相同。停机前后均会备份日历，以停机后的文件为准。快进合并前后和启动预检后逐字节核对，不会还原、清空或暂存日历。出现其他已跟踪修改、已暂存改动或同名新文件时会停止并提示。升级后 Git 仍可显示日历为 `M`，这是预期现象。

终端会打印独立目录 `~/aniu-backups/*-pre216-*`。其中包括原提交、最终日历、可选的私有配置备份、验收日志及 SQLite 一致性备份。脚本只初始化临时数据库副本，核对应用和研究配置、完整提示词、定时记录、记忆、意图及接口调用记录。任何失败都请先核对所在阶段和服务状态。不要上传数据库或环境文件。

## 离线回放及复测

停机后执行。严格模式要求原来两个任务的 1 次和 6 次搜索各收到 15 条原始记录，每次至少有一条可用且通过新闻必需项核验。`shown_preview` 是当前单次摘录的预览条数，无法据此推断历史送达量。若已清理归档或样本不同，严格检查会返回非零。可用 `--run 其他任务号` 代替 `--check-1228` 检查其他记录。

```bash
(
  set -Eeuo pipefail
  cd "$HOME/Aniu2.0"
  git log -1 --oneline
  git status --short
  export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
  (cd backend && .venv/bin/python -m scripts.replay_news_216 --db "$SQLITE_DB_PATH" --check-1228)
  ./start-aniu-lan.sh --check
)
```

全量验收已经包含在升级流程中。需要单独复测时执行以下命令。脚本从提交归档提取源码，绕开部署目录的 .env 和生产数据库，校验原 25 项独立验收文件指纹，运行后端禁网测试、前端测试和生产构建、Go test、vet、build 以及脚本语法检查。

```bash
cd "$HOME/Aniu2.0" && ./check-aniu-216.sh
```

## 启动和核验

确认当前数据库与调度后在交互终端输入 `START`。只在可信局域网开放前端 3003。网关和后端仅监听本机。观察下一次正常任务的检索状态和新闻必需项，无需主动触发交易。

```bash
(
  set -Eeuo pipefail
  cd "$HOME/Aniu2.0"
  export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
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

数据库结构未改变。保留运行期间的新记录和当前日历，避免旧数据库覆盖新意图。请在无任务运行时操作。此操作将临时进入分离 HEAD，主分支仍保留 2.1.6。

```bash
(
  set -Eeuo pipefail
  umask 077
  cd "$HOME/Aniu2.0"
  export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
  OLD=59894c71d314c8005ef3d3106002f095fe195065
  CAL=backend/app/data/trading_calendar.json
  test "$(git rev-parse HEAD^)" = "$OLD"
  git show HEAD:backend/app/__init__.py | grep -Fx '__version__ = "2.1.6"'
  git diff --cached --exit-code --stat
  git diff --exit-code --stat -- . ":(exclude)$CAL"
  git diff --exit-code --stat "$OLD" HEAD -- "$CAL"
  ./start-aniu-lan.sh --stop
  ./start-aniu-lan.sh --check
  SAVE=$(mktemp -d "$HOME/aniu-backups/pre-rollback216-XXXXXX")
  cp -p -- "$CAL" "$SAVE/trading_calendar.json"
  (cd backend && .venv/bin/python -m scripts.verify_upgrade_216 --db "$SQLITE_DB_PATH" --backup "$SAVE/before.sqlite3")
  git switch --detach "$OLD"
  cmp "$CAL" "$SAVE/trading_calendar.json"
  ./start-aniu-lan.sh --check
)
```

确认后按上方启动命令恢复。需再切回新版时先停机、检查工作树和日历，再执行 `git switch main`。
