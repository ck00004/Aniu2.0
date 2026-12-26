# Aniu 2.1.1 稳定性与决策质量修复

不调整用户已有的短线擒龙交易策略、系统/任务提示词、账号或定时开关，不以增加交易次数为目标。数据库结构版本 `2.1.1` / `PRAGMA user_version=20101`，兼容旧 2.1.0 的一致性迁移，执行前建立备份。迁移会验证关键数据及外键，默认旧记忆为 L3，不删除或把未经核验的经验升级成策略规则。不要用真账户做回归，不要让多个后端连接同一个交易账户。

|阶段|修复与限制|
|---|---|
|1 执行权威|历史自动化回放以执行后的后端事实为准，明确 `BLOCKED_NOT_SENT`、写入次数 0 与 UNKNOWN 的差别。保留原始审计，不因旧模型草案自动补发。对明确有后端阻断证据的历史记录可从已有冷表重建；证据不足不猜测。启动恢复及计划替换阻塞不确定写入。|
|2 行情证据|交易任务全自选报价独立核验，先持仓/未终结委托、后自选顺序取最多 12 个盘中明细，研究角色候选可补最多 6 个。此范围只是采集预算，不是入场规则。分钟 120 秒容差与 is_closed 边界保留，影子/历史回放不使用未收盘分钟。VWAP 只显示单位及完整覆盖已核验的常规已收盘分钟加权均价，不冒充交易所累计均价；缺失则不计算。历史收盘研究明确日期，不能取得实时写入资格。第一次主决策前过期可重新采集一次，决策后过期则拦截并需要新任务，不刷新时间戳冒充复核。|
|3 研究协作|按角色预算输出完整可解析 JSON，风险节选及省略数量明确，保留完整研究记录。失败角色降级，不以不完整意见放行协作交易。已确认空仓且无未终结委托时不重复分析自选；存在未完成委托/不确定时单独核验。|
|4 上下文与费用|金十、财联社保持独立增量与版本失效；只对同来源同日的可核实重复承接文本做引用，旧版本不能当新证据。裁剪旧回合而非本轮完整规则，保留审计链，设置目标输入预算与工具后续预留，必要时停止超预算请求。工作台分别展示失败模型请求的估算、单次输入峰值和后台资讯批次用量，不重复累计复用批次；估算并非供应商账单。|
|5 定时与截止时间|启用的任务前后台独立预准备资讯，定时决策不会等待新闻模型，读取最新同日、同配置并核验版本的缓存；未就绪、修订或过期不授权写入。旧时段跳过，手动运行不消耗正常槽位，未确认写请求禁止自动重试，后台空闲时只读对账。网络客户端超时与流式检查使用余下时间；阻塞中的同步网络或操作系统 I/O 不能保证在精确毫秒截止，返回过期结果不授权执行。后台模型与资讯服务会产生调用，只在启用任务的临近时段准备。|
|6 记忆等级|L0 系统硬风控与 L1 用户明确配置策略仍优先；L2 人工复核经验只辅助、L3 未验证仅研究、L4 失效不采纳。模型不得升级为 L2/L4 或修改人工复核记录。管理页可填写证据或反例；旧记录默认 L3，内容不删除。|

## 安全升级步骤（Linux，默认已有 2.1.0 局域网部署）

以下命令以 `~/Aniu2.0`、`backend/data/aniu21-private.sqlite3` 为示例，**请先确认与真实数据库一致**。使用已有虚拟环境。等待任务结束、检查在途委托后停掉旧后端；不要在真实账户上通过 `--start` 自测。

```bash
cd ~/Aniu2.0
export ROOT="$PWD"
export DB="$ROOT/backend/data/aniu21-private.sqlite3"
test -s "$DB" || { echo '数据库路径错误，停止'; exit 1; }
./start-aniu-lan.sh --status
# 确认任务已结束，才自行执行；勿强制杀进程。
./start-aniu-lan.sh --stop
screen -ls || true
ss -ltn | grep -E ':(18766|8000|3003)\b' || true
# 如仍有监听、旧容器或另一个后端实例，先检查，不要继续。
git status --short
# 如有未提交的源码修改，请先另存；不覆盖本地专有配置。
git pull --ff-only origin main
git rev-parse HEAD
cd backend
.venv/bin/python -m pip install -r requirements.txt pytest-socket socksio
cd ../frontend
npm ci
cd ..
```

### 完整离线回归（不使用生产数据库）

```bash
cd "$ROOT"
TEST_DIR=$(mktemp -d)
git archive HEAD | tar -x -C "$TEST_DIR"
# 干净源码目录不包含生产 .env、数据或本地未跟踪文件。
(cd "$TEST_DIR/backend" && env -u SQLITE_DB_PATH -u MX_APIKEY \
  -u OPENAI_API_KEY -u OPENAI_BASE_URL -u OPENAI_MODEL -u JIN10_API_BASE_URL \
  -u CLS_API_BASE_URL -u APP_LOGIN_PASSWORD -u ANIU_RESEARCH_PROVIDERS \
  ANIU_GOTDX_URL= ANIU_MX_BREADTH=false MX_API_URL=https://test.invalid \
  "$ROOT/backend/.venv/bin/python" -m pytest -q --disable-socket --allow-unix-socket)
(cd "$TEST_DIR/frontend" && npm ci && npm test && npm run build)
(cd "$TEST_DIR/marketd" && go test ./... && go vet ./...)
bash -n "$TEST_DIR/start-aniu-lan.sh"
```

若有任何测试失败，先停止升级。测试夹具使用独立数据库及模拟客户端；外网套接字禁止，未连接真实账户。

### 先验证数据库副本，不启动应用

```bash
cd "$ROOT/backend"
.venv/bin/python scripts/verify_upgrade_211.py --db "$DB"
```

工具用 SQLite Backup API 读取一致性快照（包括 WAL 中的已提交事务），验证完整性，保留一份私有备份；在临时副本上仅运行结构迁移，核验版本 20101。源库仅只读打开，不迁移、不启动服务，不输出提示词或密钥。请确保备份文件仅本人可读，并保留到升级验收完成。

只有副本验证成功、确认所有原实例仍停止，才在真实库上手动执行实际结构迁移（仅数据库初始化，不启动后端）：

```bash
cd "$ROOT/backend"
SQLITE_DB_PATH="$DB" .venv/bin/python - <<'PY'
import os, sqlite3
from pathlib import Path
from contextlib import closing
from app.core.config import get_settings
from app.db.database import init_db
p=Path(os.environ['SQLITE_DB_PATH']).resolve(strict=True)
assert get_settings().sqlite_db_path.resolve()==p and p.stat().st_size>0
init_db()
with closing(sqlite3.connect(p.as_uri()+'?mode=ro',uri=True)) as db:
    assert db.execute('PRAGMA user_version').fetchone()[0]==20101
    assert db.execute('PRAGMA integrity_check').fetchone()==('ok',)
    assert not db.execute('PRAGMA foreign_key_check').fetchone()
    print('2.1.1 结构与完整性核验通过，未启动服务')
    print('启用定时任务数:',db.execute('SELECT COUNT(*) FROM strategy_schedules WHERE enabled=1').fetchone()[0])
PY
cd "$ROOT"
SQLITE_DB_PATH="$DB" ./start-aniu-lan.sh --check
```

### 由你决定是否恢复原运行

测试和迁移通过不表示真实账户已联调。确认原配置、交易开关、定时任务、未决意图、资讯缓存状态和实际账户风险后，若确实要恢复，**在交互终端自行执行**：

```bash
cd "$ROOT"
SQLITE_DB_PATH="$DB" ./start-aniu-lan.sh --start
# 阅读提示后输入 START 仅在你确实允许原调度恢复时。
./start-aniu-lan.sh --status
screen -r aniu21
```

前端 `0.0.0.0:3003`；后端 `127.0.0.1:8000`；行情网关 `127.0.0.1:18766`。仅可信局域网访问。启动自动恢复原数据库中启用的调度，并运行独立资讯、只读意图对账后台任务；不得把这当成干跑。使用 `--status`／日志诊断启动，不重复启动或盲目补发请求。

若需回退：停掉所有新旧实例，隔离保留升级后的数据库和 WAL，再从升级前一致性备份恢复到另一个路径并切换回旧版本；如果新版本曾启动或产生真实外部请求，先核对账户订单、意图及实际成交，**不能直接用旧备份覆盖后启动**。
