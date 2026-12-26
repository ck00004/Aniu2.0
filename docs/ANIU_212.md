# Aniu 2.1.2 升级、验收与回退

适用于 Linux 上的 Aniu 2.1.0 或 2.1.1，沿用 GNU Screen 三窗口和原有私有 SQLite。应用版本为 2.1.2，数据库沿用 2.1.1 结构，`PRAGMA user_version=20101`。2.1.1 已完整的库无需执行新 DDL。2.1.0 的库会先升级至 20101。请保留单实例，勿用真实账户或启动调度的方式做回归测试。

## 六阶段变更

| 范围 | 本版行为 |
|---|---|
| 执行回传 | 后端保留 VERIFIED、NOOP、未发送和待确认的区别。登记后拦截的意图解除占用，已发出且无回执的请求继续阻塞。被拦截的原计划不能手动补发。日报单独携带结构化执行结果，旧记录优先保留执行尾注 |
| 行情 | 基于原始 as_of，在复核结束、清单复读和发出前检查。跨阶段、跨日或达到配置的有效期均失效。原有分钟时间容差、形成中分钟和回测隔离保持不变 |
| 研究 | 持仓总数、分页、证券身份、数量及重复记录有冲突时，避免认定空仓。缺失和降级显式呈现，保持必需工具和角色校验 |
| 资讯 | 同日同源同版本并能精确验证的缓存尾段可引用后文。成功的单路可供限定范围分析，部分缺失不能授权写入。已就绪批次被修订后整批失效。超预算消息附带用量估算 |
| 调度 | 预检、意图登记、HTTP 发出前均检查剩余时间，传输超时受剩余预算限制。临近任务按最近批次用时选择准备时间，增量模式下慢批次可提前预热。保留真实采集时间，后台准备可能增加独立资讯调用，运行质量与每批用量在研究工作台查看 |
| 记忆 | 在交易复盘的影子研究中可勾选 L3 对照。两次调用共用预算、模型、策略说明和同一冻结快照。只改变未验证记忆的可见性。对照组保留 L2，双方排除 L4。结果只写影子研究，无交易权限，不自动晋级。运行质量按已加载记录统计，缺失项不计入分母 |

保留短线擒龙核心交易策略、风控阈值、已有定时配置与交易开关。系统向模型提供的证据和历史内容会根据修复结果变化，无法承诺输出与旧版本逐字相同，也不能由无交易推断收益。

## 1. 确认旧实例和数据库

以下命令假设当前使用 `~/Aniu2.0`、`backend/.venv` 和 `backend/data/aniu21-private.sqlite3`。在实际部署账号下执行。若原启动路径、会话或数据库不同，先核对并改为实际值。确认没有进行中的任务，核对在途委托、自选意图和不确定的回执。切勿用另一个库试启动。

```bash
cd "$HOME/Aniu2.0"
export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
test -s "$SQLITE_DB_PATH" && realpath "$SQLITE_DB_PATH"
git status --short --branch
git remote get-url origin
screen -ls || true
ss -ltnp | grep -E ':(18766|8000|3003)\b' || true
./start-aniu-lan.sh --status
```

若已停机，状态命令可显示未运行。检查是否有其他目录下运行的进程、容器或守护程序。脚本只操作由同一目录启动且有所有权记录的 aniu21 会话，不接管其他实例。

## 2. 停机、更新、完整隔离测试并验证升级

需要现有 Python 虚拟环境、GNU Screen、Node.js 24、npm、Go 1.27 或兼容工具链。确认原始库路径后执行。命令使用当前仓库的 main，只允许快进。已部署其他分支时先核实版本，勿强制重置。测试使用提交归档，排除工作目录中的 .env 与实际数据库。安装依赖和下载模块可能需要网络，后端 pytest 禁止外部套接字。先保留足够磁盘空间，升级工具以库与 WAL 总量的四倍且至少 256 MiB 预检。

```bash
(
  set -euo pipefail
  umask 077
  cd "$HOME/Aniu2.0"
  DB="$PWD/backend/data/aniu21-private.sqlite3"
  export SQLITE_DB_PATH="$DB"
  test -s "$DB"
  test -x backend/.venv/bin/python
  test "$(git branch --show-current)" = main
  git diff --quiet
  git diff --cached --quiet
  git fetch origin main
  TARGET=$(git rev-parse FETCH_HEAD)
  git merge-base --is-ancestor HEAD "$TARGET"
  git show "$TARGET:backend/app/__init__.py" | grep -F '__version__ = "2.1.2"'
  ./start-aniu-lan.sh --stop
  ss -H -ltn | awk '$4 ~ /:(18766|8000|3003)$/ {print; used=1} END {exit !!used}'
  SAVE="$HOME/aniu-backups/$(date +%Y%m%d-%H%M%S)-pre212"
  mkdir -p "$SAVE"
  echo "请记录备份目录 $SAVE"
  git rev-parse HEAD > "$SAVE/previous-commit"
  if test -f backend/.env; then cp backend/.env "$SAVE/backend.env"; fi
  git merge --ff-only "$TARGET"
  test "$(git rev-parse HEAD)" = "$TARGET"
  backend/.venv/bin/python -m pip install -r backend/requirements.txt pytest-socket socksio
  ./check-aniu-212.sh
  (
    cd backend
    .venv/bin/python -m scripts.verify_upgrade_212 --db "$DB" --backup "$SAVE/before.sqlite3" --apply
  )
  ./start-aniu-lan.sh --check
)
```

上一步任一命令失败时，保持停机并定位原因。备份路径必须是尚不存在的新文件。`--apply` 先使用 SQLite Backup API 创建一致性备份，再在临时副本迁移并核验，之后才按需升级指定库。对比原有应用设置、定时记录和研究配置中的全部原字段，检查完整性及外键。命令不启动服务，也不输出提示词或令牌。

仅验证副本可在停机后执行下列命令，省略 `--apply`。

```bash
cd "$HOME/Aniu2.0/backend"
.venv/bin/python -m scripts.verify_upgrade_212 --db "$PWD/data/aniu21-private.sqlite3"
```

## 3. 单独复跑测试

```bash
cd "$HOME/Aniu2.0"
./check-aniu-212.sh
```

已有匹配锁文件的本地依赖时，可用 `ANIU_TEST_REUSE_NODE_MODULES=1 ./check-aniu-212.sh`。该模式复制已安装的 node_modules 并核对依赖版本及锁文件完整性字段，保留工作目录。默认在临时目录中运行 npm ci。Go 模块已缓存时可另外设置 GOPROXY=off。

完整回归包括原后端 750 项、原样保留的 25 项独立验收及新增的 12 项边界测试。前端包括原有 106 项及 3 项补测，另执行类型检查、生产构建、Go test、vet、构建与两个脚本的语法检查。要将三组后端测试分别计数，执行下列命令。

```bash
(
  set -euo pipefail
  cd "$HOME/Aniu2.0"
  PY="$PWD/backend/.venv/bin/python"
  T=$(mktemp -d)
  trap 'rm -rf -- "$T"' EXIT
  git archive HEAD | tar -x -C "$T"
  cd "$T/backend"
  unset SQLITE_DB_PATH MX_APIKEY OPENAI_API_KEY OPENAI_BASE_URL OPENAI_MODEL
  unset JIN10_API_BASE_URL CLS_API_BASE_URL APP_LOGIN_PASSWORD ANIU_RESEARCH_PROVIDERS
  export PYTHONPATH=.:tests ANIU_GOTDX_URL="" ANIU_MX_BREADTH=false MX_API_URL=https://test.invalid
  OPT=(-q --disable-socket --allow-unix-socket --tb=short)
  "$PY" -m pytest "${OPT[@]}" tests --ignore=tests/test_aniu211_review.py --ignore=tests/test_release_212.py
  "$PY" -m pytest "${OPT[@]}" tests/test_aniu211_review.py
  "$PY" -m pytest "${OPT[@]}" tests/test_release_212.py
)
```

## 4. 恢复 GNU Screen 三窗口

仅在检查通过、确认没有其他实例并愿意恢复原有调度后执行。启动时在交互终端输入 `START`。原先启用的任务可能立即产生模型调用与模拟账户写入。

```bash
cd "$HOME/Aniu2.0"
export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
./start-aniu-lan.sh --start
./start-aniu-lan.sh --status
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/health/migration
screen -r aniu21
```

健康检查应返回应用 2.1.2、结构 2.1.1，迁移状态应为 ready。按 Ctrl+A 再按 D 脱离。行情网关仅监听 127.0.0.1:18766，后端仅监听 127.0.0.1:8000，前端监听 0.0.0.0:3003。可信局域网使用 `http://服务器内网IP:3003`。保留原登录密码，不将 HTTP 端口开放至公网。

## 5. 回退

先停止实例，保存新库和对应 WAL。若新版本已经运行任务、修改自选或发送委托，先逐笔核对外部状态和本地意图，旧库可能缺少最新结果，不得直接用旧备份重启。同结构的 2.1.1 可以在核验兼容性后使用最新数据库。若尚未启动或产生任何写入，可以从升级前的备份复制到新路径，保留现库。以下命令仅准备回退，不会启动旧服务。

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

回退前版本仍可能有本次修复的旧问题。恢复服务前应再次确认配置、账户状态与库路径，后续命令持续使用选定的 SQLITE_DB_PATH。
