# 路径委托与路由管理服务

多团队共用一个托管站点时的**路由管理面**：管理路径空间的委托树、精确路由、
不中断的委托移交和撤销。本服务只解析到本地登记的后端标识（`backend_id`），
**不代理任何真实请求**。

## 规则模型

1. **段级路径空间**：路径按完整段比较。`/shop` 覆盖 `/shop`、`/shop/cart`，
   但永远不覆盖 `/shopping`。根路径 `/` 之外的所有空间默认未配置。
2. **委托树**：站点管理员可创建顶级委托；受托团队可在自己空间内创建更窄的
   直接子委托。同一授权下的直接子委托互不覆盖（段前缀冲突一律拒绝）。
3. **精确路由**：团队只能在**最深有效受托者**为自己的空间发布精确路径路由。
   路由不会被子路径匹配，也不存在父级回退——未配置的精确路径返回
   `unconfigured`。
4. **委托不得暗中接管路由**：新委托覆盖的空间内若存在任何活跃路由（含上级已
   发布的），请求被拒绝并在响应 `routes` 字段列出冲突路由，必须先下线再委托。
5. **不中断移交**：上级发起换任提案，快照当时的**全部直接活跃路由 + 全部仍
   有效的直接子委托**（清单与 SHA-256 哈希）。接任团队确认时校验哈希；提案后
   任何路由/直接子委托变化都会使提案作废（自动标记 `superseded` 或确认时
   `proposal_stale`），必须重新提案。确认后整块委托原子切换，后代委托与现有
   路由目标原样保留，原团队立即失去写权，访客解析结果不中断。未列入清单的下
   级必须先另行处理（撤销/移交），不存在静默剥夺。
6. **撤销**：上级可直接撤销下级委托，整棵子树的委托置 `revoked`、路由立即
   `offline`，父级不会自动接管；之后重新委托产生的是全新委托，旧路由不会
   复活（活跃路由的唯一索引保证同路径只能重新发布）。
7. **单版本并发**：所有写操作在 `BEGIN IMMEDIATE` 事务内串行完成，读已提交，
   访问结果与写权永远对应一个完整版本。
8. **可检查**：提供访问解析、团队管理范围、完整操作审计接口。
9. **配置版本与增量下发**：每次改变有效路由集的写操作（发布路由、下线路由、
   撤销委托导致的批量下线）在同一写事务内追加一个全局递增的**配置版本**
   （含全量 `{path: backend_id}` 快照）。仅换任而未改目标、新建/撤销不含路由
   的委托等不改变路由集的操作**不产生新版本**。管理员登记边缘副本（唯一名称
   + 固定的路径前缀，按整段规则规范化），副本订阅其前缀下**所有团队**的精确
   路由。副本以自己收过的一个版本为基线拉取补丁：响应给出基础版本、目标版本
   （当前最新）以及两版之间的新增（`add`）、改指向（`update`）与删除
   （`delete`），只列其前缀内的路径；对基线整份应用补丁后恰好得到目标版本。
   副本从空配置开始，初次拉取以版本 `0`（空配置）为基。
10. **副本确认游标**：每个副本独立维护 `acked_version`——持久化安装成功后
    才回报确认。**拉取不是确认**；有多个未确认版本也能继续拉取，无需等待上一
    次确认。确认单调前进：重复或乱序确认是幂等空操作，不会倒退；服务端拒绝以
    落后于确认位置的基线拉取（`base_version_stale`）。补丁与确认严格按副本隔
    离（响应携带 `replica_id`，客户端应核对后丢弃误投补丁），一个副本的确认
    不会推进另一个副本的状态。副本被抹盘重装时，由管理员 `reset` 后才能重新
    从空版本引导；重置后其可安装区间重新从 0 起算，下线检查会保守地把它视为
    仍可能安装任何已发版本。
11. **后端排空与安全下线**：管理员可将后端置为 `draining`——已有路由继续
    解析（不主动中断），但此后禁止再发布指向它的新路由。完成下线
    （`decommission`）需同时满足：① 源站没有活跃路由指向它；② 对每个副本，
    其仍可能安装或再安装的版本区间 `[acked_version, 最新版本]` 内，没有任何
    版本在其前缀下包含该后端——未确认的已发版本不限于最近一次，一直没回报
    的副本按版本 0 起算、绝不忽略；③ 没有**已签发且未过期**的会话凭据仍能
    解析到该后端（见规则 12；响应以 `blocking_credential_paths` 列出受阻
    路径，不列具体凭据）。检查与标记在同一个串行写事务内原子完成；
    未满足时返回 409 及 `blocking_routes`、`blocking_replicas`、
    `blocking_credential_paths`，状态保持 `draining`，绝不提前标记。已下线
    的标识永远不得重新发布。登记、版本、确认与下线状态全部落库（SQLite），
    服务重启后保留。
12. **跨路径灰度试运行（限源站）**：能管理某委托直属路由的操作者（受托团队
    或管理员）可选该委托下一组**现役精确路由**，为每条登记一个候选后端，
    开启一次试运行并随时调整**新会话**的灰度比例（候选侧百分比 0–100）。
    同一委托同时最多一组 `active` 试运行；试运行不产生配置版本，边缘副本
    永远只收到正式路由。访客向试运行领取**有固定期限**（创建时设定）的会话
    凭据：一次签发按当前比例为**整个会话**选定正式侧或候选侧（0% 只选正式
    侧、100% 只选候选侧），并快照该侧在组内各路径的目标。调比例、停止、
    转正或后续试运行都不改写已发凭据的目标与期限。凭据解析只认签发时的
    **原路由行**：该路由下线或随委托撤销而消失，凭据立即永久失去这条路径
    （同路径重新发布也不恢复）；无效、过期或不覆盖该路径的凭据返回各自的
    专用状态，**绝不回退成普通解析**。停止只结束新签发，不动正式路由；
    **转正**把全组候选**就地改写**为现役路由的目标（不是下线再发布）——
    同一事务内恰好产生一个配置版本，源站与边缘都不会看到半组更新，同时
    作废基于旧目标的待确认移交。委托换任或任一原路由下线会立即结束试运
    行（不可再签发/转正，已发凭据中仍在役的路径不受影响）。开始与签发时
    两侧所有目标都必须未排空且未下线；转正只检查组内候选仍可用（允许从
    已排空的正式后端迁出）；排空不影响已发凭据。签发、转正、撤销与后端
    状态变更都在串行写事务内完成，凭据与正式配置永远不依赖未提交状态；
    试运行与凭据全部落库，重启后保持效力。

## 目录结构

```
app/
  paths.py       # 段级路径规范化与覆盖规则
  database.py    # SQLite schema、连接与写事务
  services.py    # 全部业务规则（委托/路由/移交/撤销/解析/审计）
  main.py        # FastAPI 装配、鉴权与端点
tests/
  test_api.py    # 34 个端到端规则测试（含增量下发、安全下线、灰度试运行与并发）
  smoke_live.py  # 针对真实 uvicorn 进程的全生命周期冒烟脚本
run.sh           # 本地启动脚本
```

## 运行

依赖安装在本地 `.vendor/`（环境无 pip/venv 时可用
`python3 get-pip.py --break-system-packages` 后
`pip install --target=.vendor -r requirements.txt`）。

```bash
./run.sh                      # 默认 127.0.0.1:8080，库文件 ./router.db
ROUTER_DB=/tmp/x.db PORT=9000 ./run.sh
# 交互式文档： http://127.0.0.1:8080/docs
```

## 鉴权（本地模式）

- 不带 `X-Actor-Team-Id` 请求头 = 站点管理员；
- `X-Actor-Team-Id: <id>` = 以该团队身份操作。团队只能写自己受托的空间，
  顶级委托与顶级移交提案仅管理员可办。

## API 一览

| 方法 & 路径 | 说明 |
| --- | --- |
| `POST /teams` | 管理员创建团队 |
| `GET /teams` / `GET /teams/{id}/scope` | 团队列表 / 团队管理范围 |
| `POST /delegations` | 创建委托（体：`prefix`, `team_id`） |
| `GET /delegations?team_id=&status=` | 委托列表（含历史撤销记录） |
| `DELETE /delegations/{id}` | 撤销委托（整棵子树立即下线） |
| `POST /routes` | 发布精确路由（体：`path`, `backend_id`） |
| `DELETE /routes?path=` | 下线路由（重新指向需先下线再发布） |
| `GET /routes?delegation_id=&status=` | 路由列表 |
| `GET /resolve?path=` | **访问检查**：`configured` + `backend_id` 或 `unconfigured` |
| `POST /transfers` | 上级发起移交提案（体含 `delegation_id`, `to_team_id`） |
| `GET /transfers?delegation_id=&status=` | 提案与清单快照 |
| `POST /transfers/{id}/confirm` | 接任团队确认（哈希乐观校验） |
| `POST /transfers/{id}/cancel` | 提案人撤回 |
| `GET /audit?action=&limit=` | 操作记录（新到旧，最多 1000 条） |
| `POST /replicas` | 管理员登记副本（体：`name`, `prefix`；前缀固定、整段规范化） |
| `GET /replicas` / `GET /replicas/{id}` | 副本列表 / 详情（含 `acked_version` 与 `latest_version`） |
| `GET /replicas/{id}/patch?base_version=N` | **增量下发**：基线 `N`（0=空配置）到最新版本的补丁（`add`/`update`/`delete`，仅限本副本前缀） |
| `POST /replicas/{id}/ack` | 副本持久化安装后回报确认（体：`version`；单调、幂等、按副本隔离） |
| `POST /replicas/{id}/reset` | 管理员重置确认游标（抹盘副本重新引导用） |
| `POST /backends/drain` | 管理员将后端置为排空（体：`backend_id`；已有路由不中断，禁止新发布） |
| `POST /backends/decommission` | 原子校验并完成下线；未满足时 409 返回 `blocking_routes` / `blocking_replicas` / `blocking_credential_paths` |
| `GET /backends` / `GET /backends/status?backend_id=` | 后端生命周期列表 / 详情（含下线阻挡预览） |
| `POST /trials` | 开启跨路径试运行（体：`delegation_id`, `entries[{path, candidate_backend}]`, `ratio`, `credential_ttl_seconds`；限源站，不产生配置版本） |
| `GET /trials?delegation_id=&status=` / `GET /trials/{id}` | 试运行列表 / 详情（含条目与已发凭据数） |
| `POST /trials/{id}/ratio` | 调整新会话的灰度比例（0–100；不影响已发凭据） |
| `POST /trials/{id}/stop` | 停止试运行：只结束新签发，不修改正式路由 |
| `POST /trials/{id}/promote` | 全组候选一次转正：就地改写现役路由目标，恰好一个配置版本，作废旧目标的待确认移交 |
| `POST /trials/{id}/credentials` | **访客领取会话凭据**（无需身份头）：按当前比例为整个会话选定一侧并快照目标，固定期限 |
| `GET /credentials/{token}` | 凭据详情：侧别、期限、快照目标、仍有效路径 / 已永久失去路径 |
| `GET /resolve?path=&credential=` | 带凭据解析：命中返回签发时该侧目标；无效/过期/不覆盖/路径已失分别返回 `credential_invalid` / `credential_expired` / `path_not_covered` / `credential_path_lost`，绝不回退普通解析 |

### 典型流程

```bash
# 管理员建团队、委托 /shop
curl -s localhost:8080/teams -d '{"name":"shop"}' -H 'Content-Type: application/json'
curl -s localhost:8080/delegations -d '{"prefix":"/shop","team_id":1}' \
  -H 'Content-Type: application/json'
# 团队 1 发布精确路由（只存后端标识，不代理）
curl -s localhost:8080/routes -H 'X-Actor-Team-Id: 1' -H 'Content-Type: application/json' \
  -d '{"path":"/shop/cart","backend_id":"cart-backend-v3"}'
# 本地检查访问结果
curl -s 'localhost:8080/resolve?path=/shop/cart'
# -> {"status":"configured","backend_id":"cart-backend-v3", ...}
curl -s 'localhost:8080/resolve?path=/shop/cart/extra'
# -> {"status":"unconfigured", ...}   （不回退父级）
```

### 副本增量下发与安全下线流程

```bash
# 管理员登记副本（固定前缀，订阅该前缀下所有团队的路由）
curl -s localhost:8080/replicas -d '{"name":"edge-1","prefix":"/shop"}' \
  -H 'Content-Type: application/json'        # -> id=1, acked_version=0

# 副本从空配置开始：以版本 0 为基线拉取补丁（响应含基础/目标版本）
curl -s 'localhost:8080/replicas/1/patch?base_version=0'
# -> {"base_version":0,"target_version":3,
#     "changes":[{"op":"add","path":"/shop/cart","backend_id":"cart-backend-v3"}]}
# 副本校验 base_version == 本地版本后整份应用、持久化，然后才确认：
curl -s localhost:8080/replicas/1/ack -d '{"version":3}' -H 'Content-Type: application/json'
# 之后每次以本地版本为基线拉增量；落后确认位置的基线会被拒绝（base_version_stale）

# 运维准备下线后端：先排空（已有路由继续解析，新发布被拒绝）
curl -s localhost:8080/backends/drain -d '{"backend_id":"cart-backend-v3"}' \
  -H 'Content-Type: application/json'
# 源站下线指向它的路由（撤销委托导致的下线同样产生 delete 补丁）
curl -s -X DELETE 'localhost:8080/routes?path=/shop/cart' -H 'X-Actor-Team-Id: 1'
# 下线检查：会列出阻挡的源站路径与副本（含一直没回报的副本）
curl -s localhost:8080/backends/decommission -d '{"backend_id":"cart-backend-v3"}' \
  -H 'Content-Type: application/json'
# -> 409 {"blocking_routes":[], "blocking_replicas":[{"name":"edge-1", ...}]}
# 等所有副本确认越过不含该后端的版本后重试 -> 200 {"status":"decommissioned"}
# 此后该标识永远不得重新发布（backend_decommissioned）
```

### 跨路径灰度试运行流程

```bash
# 团队为 /shop 下互相配合的一组页面接口开启试运行（购物车 + 结算）
curl -s localhost:8080/trials -H 'X-Actor-Team-Id: 1' -H 'Content-Type: application/json' -d '{
  "delegation_id": 1,
  "entries": [{"path": "/shop/cart", "candidate_backend": "cart-v4"},
              {"path": "/shop/checkout", "candidate_backend": "checkout-v4"}],
  "ratio": 10, "credential_ttl_seconds": 3600}'        # -> id=1, status=active
# 同一委托同时只能有一组 active 试运行（trial_active_exists）

# 访客领取会话凭据：一次签发为整个会话选定一侧并快照整组目标
curl -s -X POST localhost:8080/trials/1/credentials
# -> {"token":"...","side":"candidate","targets":{"/shop/cart":"cart-v4",
#      "/shop/checkout":"checkout-v4"},"expires_at":"..."}

# 带凭据解析：整个会话一致地走同一侧；无凭据照常走正式路由
curl -s 'localhost:8080/resolve?path=/shop/cart&credential=<token>'
# -> {"status":"configured","backend_id":"cart-v4","source":"credential", ...}
curl -s 'localhost:8080/resolve?path=/shop/cart&credential=bogus'
# -> {"status":"credential_invalid", ...}   （无效凭据绝不回退成普通解析）

# 灰度过程中：调比例只影响新签发；边缘副本始终只收到正式路由
curl -s -X POST localhost:8080/trials/1/ratio -H 'X-Actor-Team-Id: 1' \
  -H 'Content-Type: application/json' -d '{"ratio": 50}'

# 全组一次转正：就地改写正式目标，恰好一个配置版本，边缘一次收齐
curl -s -X POST localhost:8080/trials/1/promote -H 'X-Actor-Team-Id: 1'
# -> {"status":"promoted","config_version":N, ...}
# 已发凭据仍按签发时的快照解析，直到过期或原路由下线；
# 因此旧后端在凭据未过期前无法完成下线：
curl -s localhost:8080/backends/decommission -H 'Content-Type: application/json' \
  -d '{"backend_id": "cart-v3"}'
# -> 409 {"blocking_credential_paths":["/shop/cart"], ...}
```

## 测试

```bash
PYTHONPATH=.vendor python3 -I tests/test_api.py          # 34 项规则/并发测试
PYTHONPATH=.vendor python3 tests/smoke_live.py           # 需先 ./run.sh 起服务
```

## 本地验证上述接口

1. **规则与并发测试**（内存级，覆盖增量补丁精确性、确认游标、排空/下线阻挡、
   未确认中间版本、重启保留、并发下拉/确认/发布/撤销时的下线原子性，以及
   灰度试运行的签发一致性、转正原子性、凭据不失效/不回退、凭据阻挡下线）：

   ```bash
   PYTHONPATH=.vendor python3 -I tests/test_api.py
   ```

2. **真实进程冒烟**（完整生命周期：登记副本 → 空基线首拉 → 增量补丁 → 确认 →
   排空 → 阻挡 → 副本追平 → 下线完成 → 禁止再发布；以及试运行创建 → 访客
   领取凭据 → 调比例 → 凭据解析/不回退 → 转正一次下发 → 旧后端被未过期
   凭据阻挡下线）：

   ```bash
   ROUTER_DB=/tmp/demo.db PORT=8077 ./run.sh &            # 用全新库文件
   PYTHONPATH=.vendor python3 tests/smoke_live.py http://127.0.0.1:8077
   ```

3. **重启持久化**：上一步之后 `Ctrl-C` 停止服务，用同一库文件重启
   （`ROUTER_DB=/tmp/demo.db PORT=8077 ./run.sh`），然后检查状态仍在：

   ```bash
   curl -s localhost:8077/replicas/1                       # acked_version 保留
   curl -s 'localhost:8077/backends/status?backend_id=be-shop-home'   # 仍 decommissioned
   curl -s 'localhost:8077/replicas/1/patch?base_version=0'           # 版本历史保留
   curl -s localhost:8077/trials/1                         # 试运行状态保留（promoted）
   curl -s 'localhost:8077/backends/status?backend_id=cart-v1'        # 仍被未过期凭据阻挡
   ```

4. **交互式文档**：`http://127.0.0.1:8080/docs` 中 `replicas`、`backends`
   与 `trials` 标签下可直接调用全部新接口。

## 关键设计取舍

- **唯一性约束**：部分索引 `ux_active_delegation`、`ux_active_route` 保证同一
  前缀/路径同时只有一条活跃记录；撤销、下线的历史行保留供审计，且永不复活。
- **最近祖先判定**：在严格包含新前缀的活跃委托中取段数最多者，避免字符串
  前缀造成的 `/shop` 误认作 `/shop2` 父级。
- **提案失效双保险**：路由/子委托的每次写操作主动作废旧提案；确认时再用
  清单 SHA-256 做乐观并发校验。陈旧提案的作废标记在确认事务回滚后以独立
  事务持久化，接口始终能看到真实状态。
- **移交不触碰子树**：确认只更新委托行的 `team_id`，后代 `parent_id`、
  路由 `backend_id` 均不变，因此访客无中断；下级团队的权限与目标不被更改。
- **版本即快照**：每个配置版本在同一写事务内保存全量路由快照，补丁由两份
  快照直接 diff 得出，"应用补丁后恰好得到目标版本" 由构造保证；版本 0 是
  隐式空配置，无需落库。
- **下线判定的保守性**：服务端只知道副本的确认位置 `acked_version`，副本
  实际安装版本可能是 `[acked_version, 最新版本]` 中的任何一个（拉了未确认
  不可见），因此只有整个区间都不含该后端才允许下线；这也天然覆盖了"一直
  没回报的副本"（区间为 `[0, 最新版本]`）。检查与标记在同一 `BEGIN
  IMMEDIATE` 事务内完成，并发拉取/确认/发布/撤销不会使结论对应到半个状态。
- **凭据即快照**：会话凭据在签发事务内固化整组目标与固定期限（服务端时钟
  计算 `expires_at`），之后试运行调比例、停止、转正乃至新一轮试运行都与
  它无关；凭据解析只额外校验"原路由行仍在役"（`trial_paths.route_id`
  对应行的状态），因此路由下线/委托撤销立即生效、同路径重新发布绝不复活，
  而转正（就地改目标、路由行不变）不会打断已发会话。
- **试运行不进版本流**：`trials`/`trial_paths`/`credentials` 与配置版本
  完全分离，边缘补丁永远只含正式路由；转正在同一事务内就地 `UPDATE` 全组
  路由目标并只记录一个版本，源站与边缘看到的都是全量切换。
- **结束即终态**：`ux_active_trial` 部分唯一索引保证同委托最多一组
  `active`；原路由下线、委托撤销、换任确认都在各自的写事务内把试运行置为
  `ended`（只关签发与转正，不动已发凭据），与触发变更同生同灭。
