# 定向赛补判台 + 指卡借还台（Flask + SQLite）

本仓库包含两个同库协同的页面：

- **定向赛补判台**：指卡漏记时，裁判依据控制站保留的备份读数进行补判（`/`）。
- **指卡借还台**：器材员凭现有卡号开编号借条、登记借用人与整数分押金；回收员按袋提交借条号名单，一次结清一袋并计退押金（`/loans`）。

读数、裁决、借条与袋账全部落 SQLite，通过 Docker Compose 启动。

## 启动

```bash
docker compose up --build
# 补判台：http://localhost:8000
# 借还页：http://localhost:8000/loans
```

数据库保存在命名卷 `judging-data`（容器内 `/data/judging.db`），重建容器不丢数据；
借条、袋结算与首次明细都在同一个库文件中，服务重启后重交仍返回首次结果。

本地开发（无 Docker 时）：

```bash
pip install -r requirements.txt
python run.py        # 补判台 http://127.0.0.1:5000，借还页 /loans；SQLite 落在 ./data/judging.db
# 或与容器一致的 WSGI 启动：
gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 wsgi:app
```

## 业务规则与实现对照

| 需求 | 实现 |
| --- | --- |
| 录入一条路线的站号顺序，允许重过同站 | `/course` 页保存有序站号到 `course_control(position, station)`，站号可重复 |
| 按卡号分别录入指卡、站点备份读数，均带编号/站号/发令后秒数 | 每卡两类读数入 `reading` 表；编号按“卡+来源”各自递增且唯一 |
| 可跳过多余读数 | 贪心匹配只挑需要的读数，未使用的在裁决页列为“被跳过的多余读数” |
| 各次过站须用不同读数、时间严格递增 | `app/matching.py` 贪心匹配，秒数相等的读数不能连续认定；跨来源拼接显式去重 |
| 指卡凑不齐时，列出“单条即可补齐”的备份及可补站次，裁判选一项确认 | `backup_suggestions()` 对每条备份逐站次做前后缀可行性演算，页面逐行给出确认按钮 |
| 读卡员补录时裁判仍可核对确认 | 录入与裁决分离；确认时**始终重查库内最新读数**，不依赖页面旧状态 |
| 指卡已够用 / 所选备份不能补在指定站次 → 退回 | `adjudicate` 路由分别退回并写 `adjudication_log`（reject） |
| 每卡只能确认一次 | `verdict.card_no` 唯一；再次确认一律退回 |
| 确认后可查所用备份和站次 | 裁决留痕页 `/cards/<卡号>/verdict` + 首页一览 + 操作日志 |

### 裁决算法（`app/matching.py`）

1. **指卡单源匹配**：读数按（秒数, id）排序，沿路线顺序贪心取站号相同且秒数严格递增的读数。
   贪心在此可行：尽早取走当前站号的读数，不会让后续站次少掉可行选择。
2. **单备份补齐建议**：对备份读数 b 与候选站次 p，分别检验
   前缀（站次 1..p-1）能否全部用 `秒数 < b` 的指卡读数凑齐、
   后缀（站次 p+1..n）能否全部用 `秒数 > b` 的指卡读数凑齐。
   两条同时成立才建议；同一条备份能补多个站次时分行列出。
3. **确认**：按最新库内读数重算；纯指卡可行则直接确认，否则只接受建议列表内的
   （备份 id, 站次）组合，杜绝旧页面提交失效选择。

### 角色

页面右上角在 **读卡员 / 裁判** 间切换（存 session，仅用于界面与按钮门禁，非认证）：

- 读卡员：录入指卡与备份读数、查看核对信息，确认按钮禁用且后端拒绝；
- 裁判：可执行确认/退回，所有动作写裁决日志。

## 借还页：借条与袋结算（`/loans`）

指卡是实物卡片：器材员把卡借给参赛人时开**借条**，回收员收卡装袋后按**袋**结清。
借还模块复用补判台的 `card` 卡号名录——开借条时只能从已建卡号的下拉框中选卡
（还没有卡号时先到首页“新建指卡”）。

### 业务规则与实现对照

| 需求 | 实现 |
| --- | --- |
| 器材员从现有卡号选卡，填借用人和押金（整数分），开有编号的借条 | `/loans` 表单下拉来自 `card` 表（有未还借条的卡禁用）；`POST /loans/receipts` → `loan_service.create_receipt`；押金字段 `deposit_fen` 只接受整数字面量（分，1 元=100 分），编号 `JYYYYMMDD-序号`（如 `J20261202-0001`），`loan_receipt.receipt_no` 唯一 |
| 同一卡只能有一张未归还的借条 | 应用内先查 `status='open'` 拒绝；库层部分唯一索引 `uq_loan_open_card ... WHERE status='open'` 兜底并发；归还后同一卡可再开新借条 |
| 回收员填袋号和本袋借条号，一次结清一袋 | `POST /loans/bags/settle`（HTML）与 `POST /loans/api/settle`（JSON `{bag_no, receipt_nos}`），核心逻辑都在 `loan_service.settle_bag` |
| 借条号先去重 | `normalize_receipt_list()` 支持换行/空格/中英文逗号/顿号/分号分隔，按首次出现顺序去重；`[A,A]` 与 `[A]` 等价 |
| 未归还借条当场结清，押金计入本袋应退 | 事务内对每张 open 借条执行条件更新 `... SET status='returned', settled_bag_no=? WHERE id=? AND status='open'`，`rowcount=1` 才把 `deposit_fen` 累加进袋总额，写 `outcome='settled'` 明细 |
| 已归还 / 查无借条逐项说明 | 已归还 → `outcome='already_returned'`，说明由哪个袋结清、押金已计入该袋、本袋 0 计退；查无 → `outcome='not_found'`。每项一条 `bag_item.detail`，袋明细页 `/loans/bags/<袋号>` 逐行展示并合计 |
| 两袋同时交来同一张借条，只有一袋计入退款 | 每个结算事务 `BEGIN IMMEDIATE` 取写锁，并发袋结算在 SQLite 层串行；条件认领 + rowcount 校验保证只有一袋得到 `settled` 与押金，另一袋得到“已归还”说明。实测双线程齐发两袋，退款总额只含一次押金 |
| 保存失败，借条和袋账都照旧 | 袋主记录、逐项明细、借条状态变更在同一事务，任何异常 `ROLLBACK`；故障注入（`bag_item` 触发器 `RAISE(ABORT)`）测试验证借条仍 open、无袋账 |
| 同袋号同名单重交，返回首次明细和总额，重启后也一样 | `bag_settlement` 以袋号为主键固化首次 `list_json/total_fen`，`bag_item` 固化逐项原文；重交时去重集合相同即 `replayed=true` 原样回放，零写入；数据在 SQLite 文件/命名卷中，新进程（已实测重启 gunicorn）结果不变 |
| 同袋改名单就退回 | 去重集合与首次不同 → 抛 `BagListMismatch`：HTML 闪错退回 `/loans`，API 返回 409 `bag_list_mismatch` 并附首次名单/总额；不写任何数据，借条状态不变 |

### 数据模型（新增 3 表 + 2 索引）

- `loan_receipt`：借条（编号唯一、卡号外键、借用人、`deposit_fen` 整数分、
  `status open/returned`、`returned_at`、`settled_bag_no`）；
  部分唯一索引保证一卡至多一张 open。
- `bag_settlement`：袋结算主记录（`bag_no` 主键、首次名单 JSON、`total_fen`、条数、时间）。
- `bag_item`：袋内逐项结果（outcome 三态、计入退款的 `deposit_fen`、说明原文、借条 id）。

### 页面与接口

- `GET /loans`：借还台（开借条表单 + 袋结算表单 + 未还借条表 + 最近袋结算）。
- `POST /loans/receipts`：器材员开借条（表单，PRG）。
- `POST /loans/bags/settle`：回收员袋结算（表单，PRG → `/loans/bags/<袋号>?replay=1`）。
- `GET /loans/bags/<bag_no>`：袋首次结算明细（重交跳转带 `replay=1` 显示幂等横幅）。
- `POST /loans/api/receipts`、`POST /loans/api/settle`：JSON 接口（201/200；
  冲突 409、输入错 400、保存失败 500），返回结构含 `total_fen/total_yuan/items[].outcome/detail`。

借还模块不做登录/角色门禁（与路线设置、建卡等既有写路由一致），
页面上以“① 器材员 / ② 回收员”分区标明操作角色；右上角的读卡员/裁判切换只服务补判台。

## 测试

```bash
pip install pytest
python -m pytest tests/ -q
```

- `tests/test_matching.py`：算法单元测试（重站、跳读、同秒严格递增、乱序录入、
  备份补首/中/末站次、错误时间窗、同秒备份拒绝等）。
- `tests/test_app.py`：Flask 端到端测试（建路线/建卡/录入/角色门禁/确认/退回/
  补录后旧选择失效/编号唯一/日志留痕/每卡一次）。
- `tests/test_loans.py`：借还业务测试 20 例（开借条编号与整数分校验、
  一卡一未还、归还后再借、袋去重计退、三类逐项结果、**双线程重叠同一条借条
  只有一袋退款**、**同袋并发重交收敛**、幂等重交明细一致、**新 App 实例模拟
  重启后回放**、改名单 409/退回、**触发器故障注入验证事务回滚**、解析工具）。

## 目录

```
app/
  __init__.py        应用工厂（注册补判台 + 借还蓝图、fen_yuan 过滤器）
  db.py              SQLite 连接与建表（补判表 + 借条/袋账表）
  matching.py        匹配、备份建议、完整裁决演算（纯函数，无 Web 依赖）
  routes.py          补判台路由与裁决事务
  loan_service.py    借条/袋结算领域服务：显式事务、IMMEDIATE 锁、条件认领、
                     去重/幂等回放/改名单拒绝/失败回滚（无 Web 依赖）
  loan_routes.py     借还页路由与 /loans/api JSON 接口
  templates/         补判页面 + loans.html（借还台）+ bag.html（袋明细）
tests/               单元 + 端到端测试（含 test_loans.py 并发/重启/回滚）
Dockerfile, docker-compose.yml, wsgi.py, run.py
```

## 待补 / 已知边界

- 角色切换只是 session 标志，没有登录认证与权限体系；借还写路由同样未加门禁，
  正式使用需加账号登录与器材员/回收员权限。
- 本交付沙箱内没有 Docker 守护进程也没有 docker CLI（自身运行在容器中、无
  DinD/rootless 条件），**未在本机实际 `docker compose build/up`**；
  已做的替代验证：Compose YAML 解析通过、Dockerfile 无新增依赖（仅 Flask 栈），
  并用与镜像 CMD 完全相同的 `gunicorn --workers 1 --threads 4 wsgi:app`
  在本机起服务，跑通全部借还 HTTP 场景（重叠双袋、成功后重交、重启后回放、
  改名单拒绝、混合袋说明）与 42 个 pytest。目标机器上执行
  `docker compose up --build` 即可在 http://localhost:8000/loans 交付页面。
- 秒数按整数处理；若需要毫秒级精度，需把 `seconds` 改为 REAL 并同步调整校验。
- 押金目前只登记整数分与展示，没有对接真实退款流水/支付；袋账是结算台账。
- 没有分页与并发编辑保护（借还结算本身已用事务+条件更新保证一致性）；
  SQLite 单 worker + WAL 适合小规模器材台场景。
