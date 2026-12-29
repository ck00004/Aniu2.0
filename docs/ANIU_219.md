# Aniu 2.1.9 升级与验收

适用于 2.1.8 主分支提交 `6a714e8dd21e3af3589439e29d2fe0953445d8c0`，SQLite 结构保持 20104。无新运行依赖。不改短线擒龙策略、提示词、风控阈值、定时配置、交易开关、模型或 Token 预算。请在没有任务运行的维护窗口操作。启动会恢复已有调度。

## 本次改动

1. 以服务器部署的本地交易日历和上海时间区分盘前、集合竞价、上午、午休、下午、盘后、非交易日。日历月份缺失时不猜测交易日。交易日的切换点为 09:15、09:30、11:30、13:00、15:00。
2. 盘前和非交易日向前找最近可核验交易日的 15:00 收盘。午休检查当日 11:30 前的 120 根已收盘分钟线，盘后检查当日 240 根。最多取自选前 90 只，约 40 秒后不再发起新请求。覆盖不足、仍在形成或有异常隔离的序列不作已核验收盘价。未请求与缺失分别计数。
3. 历史收盘与实时自选行情各自留档，绝不以历史数据替代实时写入凭据。盘前和非交易日不重采实时账户以争取写入。午休和盘后如有操作计划，仍须满足原有全部校验。
4. 行情、资讯和研究快照分别计时。默认有效期由 300 秒改为 600 秒，年龄必须非负且严格小于 600 秒。资讯从原始采集截止时间计时。网关接收时间、报价时钟、分钟线容差、跨阶段检查、修订检查、任务截止和执行前核验继续生效。
5. 用最近 20 轮中最多 5 个同模型、同配置的主决策耗时估算资讯所需余量。允许只差 300 与 600 秒时限的旧配置贡献耗时样本。重采实时数据前后检查资讯，每轮决策至多一次补采，全任务仍至多一次重新决策。两路资讯独立，不放宽模型、工具或 Token 预算。
6. 分析任务没有操作计划时，记录资料缺口和时效，不凭空增加被拦截的动作。实际拦截、未确认操作和未落地声明仍按后端执行记录展示。已有计划继续执行原有数据门禁和复核。
7. 任务详情和研究工作台区分分析完成、数据降级、证据过期和计划已拦截。研究工作台展示行情日期、报价过滤统计和补采余量。分析完成不授予写入资格。
8. 保存各批次预期日期、实际日期、有限的心跳错误类型和报价过滤计数。只读核查命令兼容旧任务，不补写缺失原因。新增离线用例按 #2941 的六轮主模型耗时和实际资讯时间回放，使用模拟行情覆盖完整、部分缺失和拦截情形。

2026 年 12 月 29 日 #2941 的正式资讯截止于 08:43:23.241590，结束时已用约 401.68 秒。按新上限等效余量约 198.32 秒。旧快照显示 0/90 报价、0 个指数和日期未确认，不能据此断言上游具体返回了哪一天。不会改写或重跑原任务。

## 升级

在服务器 Bash 运行。需要现有的后端虚拟环境、GNU Screen、Node.js、npm、Go 和原启动脚本所需的工具。请预留数据库大小至少四倍的可用空间，另留出构建所需空间。先验证版本和其他改动，再从 Git 归档运行所有回归测试，成功后才停止本项目的 `aniu21` 会话。测试依赖已安装时不会安装新包。

```bash
(
  set -Eeuo pipefail
  umask 077
  cd "$HOME/Aniu2.0"
  export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
  git fetch origin main
  BASE=6a714e8dd21e3af3589439e29d2fe0953445d8c0
  REV=$(git rev-list --first-parent --reverse "$BASE..origin/main" | sed -n '1p')
  test -n "$REV"
  git show "$REV:backend/app/__init__.py" | grep -Fx '__version__ = "2.1.9"'
  PY="$PWD/backend/.venv/bin/python"
  "$PY" -c 'import pytest,pytest_socket,socksio' || "$PY" -m pip install pytest pytest-socket socksio
  SCRIPT=$(mktemp)
  trap 'rm -f -- "$SCRIPT"' EXIT
  git show "$REV:upgrade-aniu-219.sh" > "$SCRIPT"
  bash "$SCRIPT" "$REV"
)
```

默认使用 `npm ci` 安装隔离测试依赖。已有 2.1.8 的完整依赖时，可在上面的 `bash "$SCRIPT" "$REV"` 前加入 `export ANIU_TEST_REUSE_NODE_MODULES=1`，脚本会比对锁文件。Go 依赖需预先缓存或可下载。禁网约束针对后端用例。

升级允许 `backend/app/data/trading_calendar.json` 有未暂存修改。要求两个提交的日历内容完全相同。停机前后均会备份日历，以停机后的文件为准。快进合并前后和启动预检后逐字节核对，不会还原、清空或暂存日历。出现其他已跟踪修改、已暂存改动或同名新文件时会停止并提示。升级后 Git 仍可显示日历为 `M`，这是预期现象。

终端会打印独立目录 `~/aniu-backups/*-pre219-*`。其中包括原提交、最终日历、可选的私有配置备份、验收日志及 SQLite 一致性备份。脚本先在副本初始化和验证，再快进代码。停机备份与当前库核对一致后，只将已保存的研究配置 `max_age` 从 300 改为 600。已为 600 时不重复更新，缺省时使用新默认值。其他自定义值会中止升级。核对范围包括应用和研究配置、完整提示词、定时记录、记忆、意图及接口调用记录。任何失败都请先核对所在阶段和服务状态。不要上传数据库或环境文件。

## 本地只读核查及复测

可先核查历史记录，例如 12 月 29 日的 #2941。命令仅按任务读取状态、执行动作与意图的统计数，不访问券商、新闻或模型，不输出账号、委托详情或原提示词。旧任务可能没有新版时效信息。`error_class` 只有在库中存在重启标记时才会显示 `restart`。空记录不能证明未发送委托。若有中断或未决意图，先对照远端订单、成交和自选状态，勿直接重跑。

```bash
(
  set -Eeuo pipefail
  cd "$HOME/Aniu2.0/backend"
  DB="$PWD/data/aniu21-private.sqlite3"
  .venv/bin/python -m scripts.audit_freshness_219 --db "$DB" --run-id 2941
  .venv/bin/python -m scripts.audit_freshness_219 --db "$DB" --latest 5
)
```

全量验收已经包含在升级流程中。需要单独复测时执行以下命令。脚本从提交归档提取源码，绕开部署目录的 .env 和生产数据库，校验原 25 项独立验收文件指纹，运行后端禁网测试、前端测试和生产构建、Go test、vet、build 以及脚本语法检查。

```bash
cd "$HOME/Aniu2.0" && ./check-aniu-219.sh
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

## 回退代码与证据时限

数据库结构未改变。请使用本次升级输出的准确备份目录。下方脚本先备份当前库，再按升级前备份恢复有效期，保留运行期间的新记录、其他配置和当前日历。请在无任务运行时操作。此操作将临时进入分离 HEAD，主分支仍保留 2.1.9。

```bash
(
  set -Eeuo pipefail
  umask 077
  cd "$HOME/Aniu2.0"
  export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
  read -r -p '输入本次升级的 pre219 备份目录绝对路径 ' ORIGINAL
  test -s "$ORIGINAL/before.sqlite3"
  OLD=6a714e8dd21e3af3589439e29d2fe0953445d8c0
  test "$(cat "$ORIGINAL/previous-commit")" = "$OLD"
  CAL=backend/app/data/trading_calendar.json
  test "$(git rev-parse HEAD^)" = "$OLD"
  git show HEAD:backend/app/__init__.py | grep -Fx '__version__ = "2.1.9"'
  git diff --cached --exit-code --stat
  git diff --exit-code --stat -- . ":(exclude)$CAL"
  git diff --exit-code --stat "$OLD" HEAD -- "$CAL"
  ./start-aniu-lan.sh --stop
  ./start-aniu-lan.sh --check
  SAVE=$(mktemp -d "$HOME/aniu-backups/pre-rollback219-XXXXXX")
  cp -p -- "$CAL" "$SAVE/trading_calendar.json"
  (cd backend && .venv/bin/python -m scripts.verify_upgrade_219 --db "$SQLITE_DB_PATH" --backup "$SAVE/before.sqlite3" --rollback-from "$ORIGINAL/before.sqlite3")
  git switch --detach "$OLD"
  cmp "$CAL" "$SAVE/trading_calendar.json"
  ./start-aniu-lan.sh --check
)
```

确认后按上方启动命令恢复。如需切回新版，请停机后核对主分支仍为原 2.1.9 提交，再切回 main。按上面的脚本在新目录创建停机备份，先执行 `verify_upgrade_219 --backup` 验证，再使用该备份执行 `--apply-from` 启用 600 秒。
