# Aniu 2.1.3 记忆升级、验收与回退

适用于已经运行 2.1.2 的 Linux 单实例。应用升级为 2.1.3，数据库仍为 20101，健康检查中结构版本仍为 2.1.1。没有新 DDL，无需执行迁移或重新导入提示词。更早版本先按 [2.1.2 升级说明](ANIU_212.md) 准备数据库。

本次没有更改短线擒龙核心策略、风控阈值、定时配置或交易开关。记忆的可见范围会变化，模型输出也可能变化。升级工具仅备份并检查，不做历史清理，不启动服务。

## 七项变化

| 功能 | 实际处理 |
|---|---|
| 当日观察 | 以上海日期计算创建与最后编辑的较晚日期，当日和未来版本不进入任务检索或研究快照。管理页可查看。次日仅解除时间限制。 |
| L3 指令 | 同时检查正文和原因，规范全半角、空格等写法。拦截模型新增的强制仓位、时点、交易阈值与自证声明。旧条目在读取时筛选。L2 也只供参考。 |
| 条件和反例 | 研究摘要最多 350 字，优先保留反例、失效边界、适用条件。混合风险的旧 L3 原结论隔离，仅保留通过独立检查的无引用、无交易动作、无数字边界句，页面展示实际片段。 |
| 验证日 | 仅接受用户针对同一记忆版本登记的交易日证据。任务须已完成、无错误，交易日已收盘，快照时间、记忆编号、版本、正文与原因摘要指纹均匹配。同日一次，支持与反例冲突时反例优先。编辑后重新统计。 |
| 引用 | 对正文和原因的显式编号建立依赖关系。缺失、软删除、L4、自引、环路、较新目标或隔离目标不能为旧结论背书。执行记录不能间接进入策略。 |
| 分区管理 | 记忆页可按策略经验或执行记录筛选。执行记录可加【执行】前缀，委托、回执等典型内容自动归类。交易状态以实际后端记录为准。 |
| 梦境 | 只新建待审提案，记录来源日期。模型无权修改和删除旧记忆。核对历史及已删除记录的重复与近似文本。重复整理不能增加验证次数、提高等级或刷新旧版本。 |

### 怎样登记验证

打开「记忆仓库」，在可供研究的策略条目下点「登记验证」。输入研究快照里包含该版本的交易任务运行编号、人工判定和具体依据。收盘前、非交易日、失败、跨日、旧版本、无快照的运行均不计入。活动页可按运行号追溯。核验依据由用户判断，系统只核对来源和时间，不能由调用次数、未成交或旧文本声称的样本数推导验证成功。结果不会自动升为 L2。提案须在页面人工审阅、编辑保存后重新进入观察期。仅保留边界的条目不能直接登记为原结论的验证，先整理成独立经验。

文本和相似度筛选存在误判及漏判。建议优先检查「仅保留边界」和「已隔离」，在原库中保留原文与证据，不批量提级。历史运行报告和对话原文仍保留，不能据此增加交易条件。记忆只读预览给出可用范围，具体运行还受检索词、排序、数量和上下文预算限制。

## 1. 停机前检查

下文假设部署目录为 ~/Aniu2.0，数据库为 backend/data/aniu21-private.sqlite3。使用原部署用户，先确认实际库路径、运行任务、在途委托和待核实回执。勿覆盖本地改动。需要 GNU Screen、已有后端虚拟环境、Node.js 24、npm 和兼容项目版本的 Go 工具链。

```bash
cd "$HOME/Aniu2.0"
git status --short --branch
git remote get-url origin
screen -ls || true
./start-aniu-lan.sh --status
ss -ltnp | grep -E ':(18766|8000|3003)\b' || true
```

## 2. 拉取、回归和只读备份

先核实 origin 为 ck00004/Aniu2.0。以下脚本只允许快进。可以提前 export ANIU_REV 指定发布提交，否则取远端 main 并核对版本。检查命令使用归档，部署的 .env 和真实数据库不进入测试。Python 测试禁止外联。安装依赖及下载 Go 模块可能需要网络。备份预检需要库与 WAL 总量四倍且至少 256 MiB 可用空间。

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
  git show "$TARGET:backend/app/__init__.py" | grep -F '__version__ = "2.1.3"'
  ./start-aniu-lan.sh --stop
  ss -H -ltn | awk '$4 ~ /:(18766|8000|3003)$/ {print; used=1} END {exit !!used}'
  SAVE="$HOME/aniu-backups/$(date +%Y%m%d-%H%M%S)-pre213"
  mkdir -p "$SAVE"
  echo "请记录备份目录 $SAVE"
  git rev-parse HEAD > "$SAVE/previous-commit"
  if test -f backend/.env; then cp backend/.env "$SAVE/backend.env"; fi
  git merge --ff-only "$TARGET"
  test "$(git rev-parse HEAD)" = "$TARGET"
  backend/.venv/bin/python -m pip install -r backend/requirements.txt pytest-socket socksio
  ./check-aniu-213.sh
  (
    cd backend
    .venv/bin/python -m scripts.verify_upgrade_213 --db "$SQLITE_DB_PATH" --backup "$SAVE/before.sqlite3"
  )
  ./start-aniu-lan.sh --check
)
```

任一步失败时保持停机，核对报错。verify_upgrade_213 使用 SQLite Backup API，比较应用、研究、定时配置以及记忆、活动和梦境三张表。仅在一次性副本试运行初始化。备份文件必须为全新路径，包含私密信息，勿上传到仓库。

## 3. 历史清理与单独复测

如果另有按个人导出数据生成的清理脚本，建议在上述步骤通过后、启动前自行预览，核对范围再执行。已做过的批次不用重跑。遇到版本或指纹冲突时不要跳过校验。清理与升级独立，仓库不分发私人清单。清理完可用以下命令复核，新备份放在独立目录。

```bash
(
  set -euo pipefail
  umask 077
  cd "$HOME/Aniu2.0/backend"
  .venv/bin/python -m scripts.verify_upgrade_213 \
    --db "$PWD/data/aniu21-private.sqlite3" \
    --backup "$HOME/aniu-backups/$(date +%Y%m%d-%H%M%S)-post213/checked.sqlite3"
)
```

完整测试可单独执行 `./check-aniu-213.sh`。已有匹配锁文件的依赖时可执行 `ANIU_TEST_REUSE_NODE_MODULES=1 ./check-aniu-213.sh`，该模式会复制并检查已有依赖的版本和完整性字段。默认使用 npm ci。包含原有后端、前端测试和 2.1.3 新增验收，另有 Vue 类型检查、生产构建、Go test、vet、build 及脚本语法检查。原 25 项独立验收在测试前校验文件指纹，旧版健康检查断言的版本值已同步到 2.1.3。

## 4. 恢复三个 Screen 窗口

确认无其他实例且准备恢复原有定时任务后执行，在交互终端输入 START。已启用的调度可能立即产生模型请求与模拟账户写入。

```bash
cd "$HOME/Aniu2.0"
export SQLITE_DB_PATH="$PWD/backend/data/aniu21-private.sqlite3"
./start-aniu-lan.sh --start
./start-aniu-lan.sh --status
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/health/migration
screen -r aniu21
```

健康检查应返回应用 2.1.3、结构 2.1.1，迁移状态为 ready。使用 Ctrl+A 再按 D 脱离。行情网关监听 127.0.0.1:18766，后端监听 127.0.0.1:8000，前端监听 0.0.0.0:3003。在可信局域网访问 http://服务器内网IP:3003 。

## 5. 回退

2.1.2 不识别新提案的隔离标记。若已产生新记忆、执行过清理或已运行任务，不要直接用旧代码接管新库，也不要覆盖现库。先保存当前库和 WAL，核对最新委托、意图、回执和人工修改。清理操作的回滚须使用对应清理回执。仅在尚未产生新写入时，可准备升级前副本。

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
