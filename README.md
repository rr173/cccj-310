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

## 目录结构

```
app/
  paths.py       # 段级路径规范化与覆盖规则
  database.py    # SQLite schema、连接与写事务
  services.py    # 全部业务规则（委托/路由/移交/撤销/解析/审计）
  main.py        # FastAPI 装配、鉴权与端点
tests/
  test_api.py    # 13 个端到端规则测试（含并发与乐观校验）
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

## 测试

```bash
PYTHONPATH=.vendor python3 -I tests/test_api.py          # 13 项规则/并发测试
PYTHONPATH=.vendor python3 tests/smoke_live.py           # 需先 ./run.sh 起服务
```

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
