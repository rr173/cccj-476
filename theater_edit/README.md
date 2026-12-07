# 社区剧院巡展多机位剪辑 · 交片约束后端

纯 Python 标准库（`http.server` + `sqlite3`）实现的 HTTP 后端，**不包含任何媒体解码**，
只处理整数帧号、偏移候选、校对锚点、切点、遮挡与露脸授权等约束数据。

## 运行

```bash
# 启动服务（默认 127.0.0.1:8731，可用环境变量覆盖）
python3 -I server.py
THEATER_HOST=0.0.0.0 THEATER_PORT=9000 THEATER_DB=/path/to/theater.db python3 -I server.py

# 真实 HTTP 端到端演示（自动起服务、建数据、断言、关服务）
python3 -I demo.py

# 放映控制（三屏同单开场）真实 HTTP 演示：换单 / 跨单抢设备 / 中止分时释放 / 重启续存
python3 -I demo_show.py

# 团体联票 + 资助结算（出票/改退/核销/到期迁移/失败重送/并发/重启）真实 HTTP 演示（67 项断言）
python3 -I demo_tickets.py

# 领域规则单元测试（临时 SQLite，不起 HTTP）
python3 -I test_rules.py
# 放映控制状态机单元测试（分配/幂等/中止/迟到消息/新连接续存）
python3 -I test_show.py
# 团体联票/资助分摊单元测试（含与暴力枚举对拍的分配器，19 项）
python3 -I test_tickets.py
```

## 帧轴模型

- 公共帧 `public frame`：全片统一时间轴。
- 本地帧 `local frame`：单机记录轴，原记录区间不可漂移。
- 关系：`公共帧 = 本地帧 + 偏移`，偏移只能取该记录登记的整数候选。
- **一个剪辑版内同一台机全段只能取一个偏移**：兼容偏移在机级别计算，
  解算器 DFS 中以 `camera_id -> offset` 钉死，换段不允许同机换偏移。

## 约束规则与落点

| 业务规则 | 实现位置 |
| --- | --- |
| 原记录区间不可漂移，只允许候选偏移 | `records` / `record_offsets`，`evaluate_option` |
| 可信公共帧校对锚定偏移；不兼容的候选偏移整体排除 | `proofs`，`compatible_offsets` |
| 后补校对替代同相机哪条旧校对（同公共帧、仅修本地帧） | `POST /api/proofs {replaces_id}`，旧锚点置 `superseded` |
| 累加的独立校对冲突暂停该机 | `indep_conflict_count`，第 2 次独立冲突置 `suspended/active=0` |
| 跨度无切点必须一台机连续覆盖 | `span_cells` 无切点时仅 1 个单元；无解时上报 `no_cut_single_camera_required` |
| 切点之外不允许换镜 | `validate-plan` 校验 `cut_outside_cut_point`；解算器只在切点切单元 |
| 未授权露脸者必须遮挡，含背景镜头 | `visibility` + `obscurations`，`required_masks`（按人员×帧区间求覆盖缺口） |
| 遮挡后看不到当前动作则该片不可用 | `obscurations.blocks_action=1` → `action_blocked` |
| 导演签认钉机位/原帧/全机偏移/遮挡指纹 | `signoffs` + `mask_fingerprint`；`signoff_match` |
| 新遮挡/校对改变机位、原帧或遮挡即撤签，完全相同的签认沿用 | `reevaluate_signoffs`（含孪生签认保留） |
| 已交记录按旧版查锚点 | 交片时写 `deliverable_anchor_snapshot`；`GET /api/anchors/as-of` |
| 公开取用遵守最新露脸授权 | 交片表接口实时重算 `public_latest_check`，不改写交片本体 |
| 无合法解给原因与上位选择冲突 | `solve_span` 返回 `blocked_detail`（逐候选原因）+ `upper_conflicts` |

## HTTP 接口

### 查询（GET）

- `/api/health` 版本号与存活检查
- `/api/cameras` 机位、暂停状态、当前兼容偏移、被拒偏移详情、有效校对
- `/api/spans` 动作跨度、切点与实时解算结果
- `/api/conflicts` 被暂停机位与失效/被替代校对
- `/api/signoffs` 全部签认（含 `revoked` 与撤签原因）
- `/api/deliverables` 交片单清单
- `/api/deliverables/{id}/table` 可交片表：逐段机位、**真实原帧区间**、偏移、遮挡，
  以及按最新授权的公开取用核验、交片时刻锚点快照
- `/api/anchors/as-of?version=N&camera_id=C` 按历史版本查锚点

### 写入（POST，串行化）

- `/api/persons`、`/api/authorizations`（露脸授权订正，保留历史）
- `/api/cameras`、`/api/records`（含 `offset_candidates`）
- `/api/proofs`（可带 `replaces_id` 走替代链；独立冲突自动累计）
- `/api/actions`、`api/spans`、`/api/cut-points`
- `/api/visibility`（机位可见人，帧区间，背景同样登记）
- `/api/obscurations`（帧级遮挡，可标 `blocks_action`）、
  `/api/obscurations/{id}/deactivate`
- `/api/signoffs`（兼容偏移不唯一/覆盖不足/隐私不达标时拒绝签认）
- `/api/solve` 生成交片单（valid 或 blocked + 原因）
- `/api/validate-plan` 校验外部剪辑方案（偏移漂移、切点、签认、隐私、停权）

## 放映控制（巡展现场三屏同单开场）

在剪辑约束后端之上新增的现场放映子系统：**主屏、字幕屏、听障辅助终端按同一张放映单开场**。
服务端不碰媒体——每个必需输出只登记**媒体包摘要**（`package_digest`），媒体包由设备自行准备；
放映单沿用剪辑域**现有 `status='valid'` 的交片编号**（`deliverables.id`）。

### 领域模型与不变量

- **放映单 `show_sheets`**：单号（如 `XF-20261207-0001`）、有效交片、状态
  `draft → released → aborting → closed`。
- **修订 `show_revisions` + `show_outputs` + `show_output_candidates`**：一张单可有多个修订
  （`revision` 从 1 递增），每个修订自带“必需输出（`output_key`/标签/包摘要）+ 候选播放设备”。
  **放行前可以换单（追加修订）；就绪报告按 单×修订×输出×包摘要 存储，只对所报告的原修订有效。**
  放行后修订冻结——再换单返回 `409 sheet_released_cannot_revise`，**换节目必须另开一张单**。
- **播放设备 `playback_devices`**：与剪辑域 `cameras`（拍摄机位）是两类实体；设备可对多张单、
  多个修订预载并报告就绪（`device_readiness` 唯一键含全部作用域）。
- **放映操作 `screenings` + 分配/许可 `screening_assignments`**：一次放行生成一条 screening，
  每个输出一条分配和一个全局唯一的**开播许可编号**（如 `SC-20261207-0001-P01`）。
  - 放行时对当前修订做“输出→设备”的二分图匹配：候选必须**属于该输出候选、对本修订本包报告就绪、
    当前空闲**；同一设备在整组中只担任一个输出。
  - **完整匹配才在一个事务里一次占住整组**并固定设备与包；任一输出卡住则返回 `409 allocation_failed`
    且不写任何 screening/分配（**没有半组占用**）。
  - 对已放行修订重试 `POST .../release`：返回**同一条 screening、同一份许可安排**（`idempotent:true`）。
  - 设备占用由分配状态推导：`pending / granted / abort_pending_confirm` 为占用中；
    `abort_revoked / finished` 已解除。因此**不同放映单并发争同一台设备**由同一套占用判定串行裁决
    （所有写请求经全局 `WRITE_LOCK` + 单 SQLite 事务）。
- **许可投递与中止分时释放**（关键时序）：
  - 设备 `GET .../poll` 取当前指令；重试永远拿到**同一个 `permit_no`**，设备按编号去重执行。
  - 许可首次随轮询响应发出时即置 `served=1` 并提交（响应写出在同一把锁内）；
    **响应丢失也按“可能已经到达设备”处理**。
  - 值班员 `POST .../abort` 时逐条分配处置：
    - `pending`（**尚未发出**）→ `abort_revoked`：许可立即收回、**设备立即释放**，可马上交给下一场；
    - `granted`（**可能已到达**）→ `abort_pending_confirm`：放映单进入 `aborting`，
      **设备仍占用**，直到设备轮询收到 `abort`、停映并在本地保证该许可今后不能启动
      （即使迟到的开播消息到达），再 `POST .../finish` 确认结束才释放。
  - 正常播完可逐台 `finish(outcome=completed)`；一台释放后即可服务下一场；
    **原单等该 screening 全部占用解除才置 `closed` 收尾**（中止路径全部解除则 screening=`aborted`）。
  - `finish` 按 `permit_no` 精确定位所属分配并校验设备归属；重复/迟到结束只幂等回原操作状态，
    **不会触碰该设备此后的新分配**。迟到的旧修订就绪只落旧修订行，不影响新修订。
  - 全部状态落 SQLite：**服务重启后原放行结果、许可编号与尚未解除的占用原样沿用**
    （`demo_show.py` 在 `abort_pending_confirm` 状态下杀进程重启并复验）。

### HTTP 接口（前缀 `/api/show`；另提供扁平别名 `/api/sheets`、`/api/playback-devices`、`/api/permits`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/show/overview` | 全部设备（含 `occupied_by`）、放映单、进行中 screening |
| POST | `/api/show/devices` | 登记播放设备 `{code?,name,kind?}`（code 可自动生成） |
| GET | `/api/show/devices` | 设备清单与当前占用 |
| GET | `/api/show/devices/{id}` | 单台设备视图 |
| POST | `/api/show/devices/{id}/readiness` | 就绪报告 `{sheet_id, revision?, output_key, package_digest, ready?}`；revision 缺省取单当前修订 |
| GET | `/api/show/devices/{id}/poll` | 设备轮询：`{action:"start\|abort\|idle", permit:{...}}`；重试同一份许可，首次发出记 served |
| POST | `/api/show/devices/{id}/finish` | 确认结束 `{permit_no, outcome:"completed\|aborted"}`；重复幂等，逐台释放并可能收尾整单 |
| GET | `/api/show/permits/{permit_no}` | 按许可编号查同一许可与当前指令（`start/abort/revoked/ended`） |
| POST | `/api/show/sheets` | 建放映单 `{sheet_no?,title?,deliverable_id,outputs:[{output_key,label,package_digest,candidate_device_ids}]}`；交片必须 valid |
| GET | `/api/show/sheets` | 放映单清单（含最近 screening 状态） |
| GET | `/api/show/sheets/{id}` / `.../status` | **值班员可读状态**：当前修订规格、每个输出每台候选的就绪/包摘要/占用原因、已固定分配与许可实时状态、`blocking_summary` |
| POST | `/api/show/sheets/{id}/revisions` | 放行前换单（追加修订）；已放行返回 409 |
| POST | `/api/show/sheets/{id}/release` | 放行当前修订：新放行 `201`；失败 `409 allocation_failed`（body 含 `blocking.stuck_outputs/busy_devices/outputs`）；重试已放行修订 `200 idempotent` |
| POST | `/api/show/sheets/{id}/abort` | 中止：返回 `abort_disposition.released_immediately[]` 与 `awaiting_confirmation[]` |

路径动作另有短别名：`.../devices/{id}/ready|end`、`.../sheets/{id}/release|go`、
`.../abort|cancel|stop`、`.../status|state`。

### 值班员排障读法

`GET /api/show/sheets/{id}/status` 中每个输出的 `candidates[].reasons[].code`：

- `readiness_missing`：设备未按本修订/输出/包摘要报告就绪；
- `package_digest_mismatch`：设备报告的包摘要与本输出要求不一致（包没备对）；
- `readiness_reported_not_ready`：设备明确报告未就绪；
- `device_inactive`：设备已停用；
- `device_busy`：设备被另一张单的某条许可占用，`held_by` 给出对方单号、放映号、许可号与占用态
  （`pending/granted` 为放映中，`abort_pending_confirm` 为中止后等确认）；
- 输出级 `no_ready_candidate / all_candidates_busy / matching_conflict / no_candidate_devices`
  汇总“卡住的输出”；`blocking_summary.ready_to_release` 表示当前修订是否可立即放行。

### 演示剧情（demo_show.py，60 项断言，真实 HTTP + 线程 + 重启）

1. 用剪辑域接口造出两张真实 `valid` 交片，登记 5 台模拟设备（含一台跨角色多功能终端）。
2. 建 `XF-TOUR-A` v1 后换修订 v2（主屏包摘要 `main-A-v1 → main-A-v2`）：旧 v1 就绪不满足 v2，
   放行 409 且无 screening；按 v2 重新报告后放行，固定 `M1/S1/H1` 与包；重复放行返回原安排；
   轮询重试同许可、设备本地按编号去重；三台逐台确认结束，最后一台才让单 closed；放行后换修订被拒。
3. `XF-RACE-1/2` 各只有一个候选 `D-MULTI`，两个线程用 Barrier 同时 POST release：
   恰一成一败；败方 409 中可查到 `D-MULTI` 被胜方许可占用；胜方结束后败方重试成功。
4. `XF-ABORT` 两输出分别只候选 `D-MAIN-1`（先轮询取得许可）与 `D-SUB-1`（中止前不轮询）：
   中止后 `D-SUB-1` 许可立即 revoked、设备当场用于下一场 `XF-NEXT-SUB`；
   `D-MAIN-1` 进入等待确认，期间**重启服务**，状态/许可/占用原样保留，N2 仍被拒；
   设备重启后轮询仍收同一 abort、拉黑许可，确认结束后 `XF-NEXT-MAIN` 才放行；
   旧许可的重复 finish / 迟到 start 均不影响新占用。
5. 收尾核对：6 张单全部 `closed`、无 active/aborting screening、无设备占用；旧剪辑域接口与 `demo.py` 不受影响。

## 团体巡展联票 · 资助出票 / 改退 / 核销 / 结算凭据

在剪辑约束与放映控制之上新增的**团体联票 + 赞助款结算**子系统：学校团按放映单（场次）
买巡展联票，财务为团体登记多笔限定场次、带 UTC 到期时刻的资助；团体临时改行程时，
原票上已到期的资助仍可随交回的旧票在同一次改办中迁移到该资助指定的合格场次。
票务与财务拿到**同一份逐票可核对的结算凭据**（业务号 `biz_no` 幂等留档）。
所有金额一律**整数分**；自付款只在本地 SQLite 记账，不接外部支付。

### 领域模型与不变量

- **团体 `ticket_groups`**：编号 `code` 唯一（可自动 `GRP-0001`）。
- **资助 `ticket_grants` + `ticket_grant_sheets`**：一个团体可登记多笔；每笔有
  编号 `grant_no`（唯一，可自动 `ZZ-YYYYMMDD-0001`）、初始金额 `amount_cents`、
  适用场次集合（`sheet_ids` / `sheet_nos`，**直接引用现有 `show_sheets`**，
  即“沿用已有放映单作为场次编号”）、UTC 到期时刻 `expires_at`（ISO8601，`Z` 可）。
- **票 `tickets`**：票号 `ticket_no`（服务端生成，如
  `LP-20261207-0004-L01`，含办理 op 与行号，重启不冲突）、团体、请求内行号
  `line_no`、场次 `sheet_id`、正票价 `face_price_cents`、状态：
  - `valid`：有效且未核销，可入场、可被改退交回（入场状态 `admissible`）；
  - `checked_in`：票务登记核销后（`checked_in_at` + 核销场次），**原结算永久保留**，
    不可再交回（入场状态 `checked_in`）；
  - `returned`：在某次改退中交回，**失去入场资格**，核销被拒（入场状态 `returned`）。
- **结算分摊 `ticket_settlement_lines`（append-only）**：每张票的结算由若干
  `grant` 行（`grant_id` + 金额）与至多一条 `self` 行（自付款）组成，
  同一票各行金额之和恒等于正票价。旧票交回后其分摊行**不删除、不改写**，
  资助“仍用于有效票/已核销票”的金额由这些行按 `tickets.status` 汇总。
- **办理 `ticket_ops`**：客户端业务号 `biz_no` 唯一；存规范化请求哈希
  `request_hash`、原始请求与**最初凭据 `voucher_json`**、服务受理时刻
  `accepted_at`（到期判定基准）。

### 一次办理的资金规则（`POST /api/tickets/operate`）

请求：

```json
{
  "biz_no": "BIZ-CHANGE-MAIN",          // 业务号（幂等键，必填，<=128 字符）
  "group_id": 1,
  "new_tickets": [                       // 新票行；可空，但与 return_ticket_nos 至少一项
    {"line_no": 1, "sheet_id": 3, "face_price_cents": 25000}
    // 也可用 "sheet_no": "XF-TK-NEW"；line_no 为请求内正整数且不重复
  ],
  "return_ticket_nos": ["LP-20261207-0001-L01"],  // 交回旧票（票号；也支持 return_ticket_ids）
  "max_self_charge_cents": 100000        // 本次最多可补收的自付款（分），缺省 0
}
```

- 只给 `new_tickets` → `kind=purchase`（购买）；只给交回票 → `kind=refund`（退款）；
  两者都有 → `kind=change`（改办）。交回票必须属于同一团体、状态 `valid` 且未核销、
  清单内不重复；**来自不同次出票（不同 `issued_op_id`）的票可在同一次办理中一起交回**。
- **到期判定**：以服务受理时刻 `now` 与 `expires_at` 比较，`now >= expires_at` 即已到期
  （**到期时刻点本身算到期**）。
- 每笔资助 G 对本次新票的可用额度：
  - 未到期：`cap_G = r_G + b_G`，其中 `r_G` = 本次交回旧票上 G 的分摊额
    （“本次交回的原票所占金额”），`b_G` = G 初始额 − 当前全部在票分摊
    （“原可用余额”，含被交回旧票之外的有效票与已核销票占用）；
  - 已到期：`cap_G = r_G`——只能把本次交回票上由 G 支付的金额在同一次改办内直接沿用；
  - 无论是否到期，G 只能支付场次 ∈ 其适用场次集合的新票（不合格场次的扣款单元恒为 0）。
- **分摊优化（确定性、可复算）**：每张新票的资助合计 ≤ 正票价，缺口即该票自付款。
  第一步最大化**资助总额**；并列时按比较序列
  `(资助到期时刻升序, 资助编号字典序)` 外循环、`新票行号升序` 内循环，
  对每个扣款单元 `(G, 新票行)` 的实际扣款做字典序最大化——第一处不同取扣得较多的方案。
  实现把该字典序编码为基数位权目标，用 Dinic 求最大流、再用最小费用流
  （SPFA + 瓶颈推送）求最大总额下的字典序最优分法；`test_tickets.py` 用独立暴力枚举
  对 120 个随机小实例对拍一致。
- **资助级归因与归还**（同一笔 G 先吃交回款、再吃余额）：
  `reused_returned = min(u_G, r_G)`，`used_balance = max(0, u_G - r_G)`，
  `returned_to_grant = r_G − reused_returned`（旧票资助没用完的部分退回原笔；
  已到期资助的退回款此后不可用，计入 `expired_unused_cents`）。
- **现金差额**：`net = 新票自付款合计 − 交回旧票凭据上记载的自付款合计`；
  `net > 0` 为本次**补收**，必须 `net ≤ max_self_charge_cents` 授权，否则
  `409 self_charge_exceeds_authorization`；`net < 0` 为本次**退还** `−net`。
- **整次原子生效**：所有校验与规划在写库前完成，写入与凭据在一个事务一次提交；
  任一旧票不合格、重复、跨团体、已核销/已交回，或补收超授权，或任何写入异常，
  全部回滚——原票状态、资助余额、自付款均保持原状，且失败请求**不落 `ticket_ops`**，
  可用同一 `biz_no` 重新尝试（重试内容允许变化）。
- **幂等与冲突**：`biz_no` 成功提交后，原样重送（规范化请求哈希相同）返回
  **同一份最初凭据**（HTTP 200，体上 `idempotent:true`，`op_id`/票号/金额不变，
  不产生第二套票与分摊）；同一 `biz_no` 但请求内容不同 →
  `409 biz_no_content_conflict`，错误体带回 `original_voucher`。
  `GET /api/ticket-ops/{biz_no}` 可随时取回最初凭据与原始请求。
- **并发先后**：所有 POST 经进程级 `WRITE_LOCK` 串行化 + 单 SQLite 事务；
  核销、改退、余额争用的结果都能按完整办理的提交先后解释
  （`demo_tickets.py` ⑪ 用真实线程 + Barrier 并发交回同一张票，恰一成一败）。
- **重启续存**：全部状态在 SQLite；杀进程重启后凭据、票状态、资助桶余额原样可查可写
  （`demo_tickets.py` ⑫ 含重启后核销）。

### 结算凭据（voucher）逐票核对结构

`POST /api/tickets/operate` 首次成功返回 `201`（重送 `200`），顶层即凭据，关键字段：

- `biz_no / op_id / kind(purchase|refund|change) / accepted_at_utc / group`；
- `cash_settlement`：`new_self_cents`、`returned_self_cents`、`net_cents`、
  `collect_cents`（补收）、`refund_cents`（退还）、`max_self_charge_cents`、
  `authorized`、`summary`；
- `new_tickets[]`：每张新票 `ticket_no / line_no / sheet_id / sheet_no / sheet_title /
  face_price_cents / grant_lines[{grant_id,grant_no,amount_cents}] /
  grant_total_cents / self_cents`；
- `returned_tickets[]`：每张交回旧票同样给出**原出票时的完整分摊**
  （`settlement_lines` / `grant_lines` / `self_cents`）与 `returned_at`；
- `grant_settlements[]`：每笔相关资助 `expired_at_accept`、`initial_cents`、
  `old_held_cents`（本次交回占用 r）、`balance_before_cents`（原可用余额 b）、
  `usable_cap_cents`、`new_used_cents`（u）、`reused_returned_cents`、
  `used_balance_cents`、`returned_to_grant_cents`（归还）、
  办理后 `used_on_valid_after_cents / used_on_checked_in_after_cents /
  available_after_cents / expired_unused_after_cents`；
- `totals` 与 `allocation_rule`（写明排序口径）。

### 财务/票务查询口径（桶恒等）

对每笔资助，按查询时刻 `at`（GET 用服务当前 UTC）判定到期后：

```
initial_cents = used_on_valid_cents + used_on_checked_in_cents
              + available_cents + expired_unused_cents
```

- `used_on_valid_cents`：仍挂在 `valid`（有效未核销）票上的资助额——这些票将来可被交回；
- `used_on_checked_in_cents`：挂在 `checked_in` 票上的资助额——核销后结算冻结、永不退回；
- 未到期：`available_cents = initial − used_live`，`expired_unused_cents = 0`；
- 已到期：`available_cents = 0`（自由余额不可再用；仅“某次办理中被交回的票上的该笔金额”
  可在该次改办内沿用），`expired_unused_cents = initial − used_live`
  （含到期时未用余额与到期后改办中没用完而归还的交回款）。

票视图 `GET /api/tickets/{ticket_no}` 给出 `status`、派生 `entry_state`
（`admissible/checked_in/returned`）、场次、完整 `lines`、`grant_total_cents/self_cents`、
`issued_biz_no/returned_biz_no`、核销时刻与核销场次。

### HTTP 接口（前缀 `/api/ticket-groups`、`/api/grants`、`/api/tickets`、`/api/ticket-ops`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/ticket-groups` | 登记团体 `{code?,name,note?}`（code 可自动）；201 返回团体视图 |
| GET | `/api/ticket-groups` | 全部团体（含 grants/tickets/finance_summary） |
| GET | `/api/ticket-groups/{id}` | 单团体：资助台账、全部票、`finance_summary` 计数与金额桶 |
| POST | `/api/ticket-groups/{id}/grants` | 登记资助 `{grant_no?,amount_cents,expires_at,sheet_ids[]? ,sheet_nos[]?,note?}`；场次必须是现有放映单 |
| GET | `/api/grants[?group_id=]` | 全部（或某团体）资助的实时财务视图（到期标记 + 四桶 + 适用场次） |
| GET | `/api/grants/{grant_no}` | 单笔资助财务视图 |
| POST | `/api/tickets/operate` | **出票/改退/退款统一办理**（body 见上；biz_no 幂等；首成 201，重送 200 `idempotent:true`，冲突 409） |
| GET | `/api/tickets[?group_id=&status=&sheet_id=]` | 票清单（含当前入场状态与分摊） |
| GET | `/api/tickets/{ticket_no}` | 单票当前入场状态与逐笔结算 |
| POST | `/api/tickets/{ticket_no}/checkin` | 票务核销登记 `{sheet_id?|sheet_no?}`；必须与票上场次一致，否则 `409 checkin_sheet_mismatch`；已核销重复登记幂等；已交回 `409 ticket_returned_no_entry` |
| GET | `/api/ticket-ops/{biz_no}` | 取回该业务号最初结算凭据（含原始请求） |

常见错误码（HTTP 状态 + JSON `error`）：`missing_biz_no/missing_group/empty_operation/
duplicate_line_no/bad_amount/bad_price/missing_sheet/sheet_not_found(404)/
group_not_found(404)/ticket_not_found(404)/grant_not_found(404)/op_not_found(404)/
group_code_conflict(409)/grant_no_conflict(409)/ticket_group_mismatch(409)/
ticket_already_checked_in(409)/ticket_already_returned(409)/ticket_not_returnable(409)/
checkin_sheet_mismatch(409)/ticket_returned_no_entry(409)/
self_charge_exceeds_authorization(409)/biz_no_content_conflict(409)`。

### HTTP 用法示例（服务默认 127.0.0.1:8731；演示用 8743）

```bash
# 1) 建团体、登记一笔限定两场、30 秒后到期的资助（金额单位：分）
curl -s -X POST localhost:8731/api/ticket-groups -H 'Content-Type: application/json' \
  -d '{"code":"GRP-XC-01","name":"星辰实验小学团"}'
curl -s -X POST localhost:8731/api/ticket-groups/1/grants -H 'Content-Type: application/json' \
  -d '{"grant_no":"ZZ-EXPIRE-01","amount_cents":20000,
       "expires_at":"2026-12-07T12:00:00+00:00","sheet_ids":[1,2]}'

# 2) 到期前出旧票：正价 30000，资助 20000 + 自付 10000，授权最多补收 100000
curl -s -X POST localhost:8731/api/tickets/operate -H 'Content-Type: application/json' \
  -d '{"biz_no":"BIZ-OLD-EX","group_id":1,
       "new_tickets":[{"line_no":1,"sheet_id":1,"face_price_cents":30000}],
       "max_self_charge_cents":100000}'

# 3) 到期后改到资助指定的新场（sheet_id=2），交回旧票：
#    到期资助沿用旧票上的 20000；新票 25000 = 资助 20000 + 自付 5000；
#    新自付 5000 - 旧自付凭据 10000 => 本次退还 5000
curl -s -X POST localhost:8731/api/tickets/operate -H 'Content-Type: application/json' \
  -d '{"biz_no":"BIZ-CHANGE-MAIN","group_id":1,
       "new_tickets":[{"line_no":1,"sheet_id":2,"face_price_cents":25000}],
       "return_ticket_nos":["LP-20261207-0001-L01"],"max_self_charge_cents":100000}'

# 4) 原样重送同一 biz_no -> 200 同一份凭据；同号改金额 -> 409
curl -s -X POST localhost:8731/api/tickets/operate -H 'Content-Type: application/json' \
  -d '上面完全相同的请求'
curl -s localhost:8731/api/ticket-ops/BIZ-CHANGE-MAIN

# 5) 票务核销（核对场次）与财务台账
curl -s -X POST localhost:8731/api/tickets/LP-20261207-0004-L01/checkin \
  -H 'Content-Type: application/json' -d '{"sheet_id":2}'
curl -s 'localhost:8731/api/grants?group_id=1'
curl -s localhost:8731/api/tickets/LP-20261207-0004-L01
```

### 可复跑示例剧情（`demo_tickets.py`，67 项真实 HTTP 断言）

`python3 -I demo_tickets.py` 会自动起服务（端口 8743，独立库
`demo_ticket_data/theater_tickets.db`，每次删除重建），完整演出：

1. 用剪辑域接口造 valid 交片、用放映控制接口建 `XF-TK-OLD/NEW/OTHER` 三张放映单
   作为场次，登记团体；
2. 登记一笔 **5 秒后到期**、适用 OLD+NEW 的资助，到期前出旧票
   （资助 20000 + 自付 10000）；轮询确认到期；
3. 再登记两笔长期资助并出三行票，验证多资助共同支付与
   “到期时刻/编号/行号”字典序 tie-break；
4. 核销核对场次（错场 409、重复幂等、已核销保留结算）；
5. **失败与重送结果**：交回已核销票 409 且余额/票/业务号全原状；
   补收超授权 409 无写入，同号放大授权重试成功；
6. **到期资助随旧票改到合格 NEW 场**：20000 到期款直接沿用、新票自付 5000、
   抵旧票自付 10000 后退还 5000；凭据与四桶台账逐笔核对；
7. 成功号原样重送返回同一凭据、同号改内容 409 冲突、GET 凭据可取；
8. 不同次出票的 m2 与 c1 合并改办、自付款全额相抵；
9. 两线程 Barrier 并发交回同一张票，恰一成一败，按提交先后可解释；
10. **杀进程重启**后 8 张票/资助桶/凭据原样，重启后核销成功且结算保留；
11. 财务桶恒等核对 + 旧剪辑域/放映控制接口回归。

核心规则另有 19 项单元测试 `test_tickets.py`（临时 SQLite、可注入受理时刻做
到期边界测试、分配器与独立暴力枚举对拍、原子性/幂等/重启新连接）。

## 演示剧情（demo.py，30 项断言）

1. 两台机各自单剪全部合法；无切点跨度内连切被拒，登记切点后换镜合法（对照）。
2. 导演签认局部后，解算器强制沿用签认机位；冲突方案被判 `signoff_conflict`。
3. 隐私订正（新未授权露脸 + 动作遮挡）触发撤签与 `blocked`，输出上位冲突与逐候选原因；
   补遮挡后重签，旧签认保留 `revoked`、新签认 `active`。
4. 正式交片表逐段给出真实原帧区间与遮挡，并固化锚点快照。
5. 替代链校对（同公共帧修本地帧）不累计冲突；非法替代被拒；
   独立校对冲突第 1 次清空有效锚点、第 2 次暂停该机，停权机位方案被拒。
6. 事后露脸授权订正后，公开视图按最新授权重估且合规，交片版本与锚点快照保持旧版可查。

## 目录

```
schema.sql     SQLite 表结构（剪辑域版本/历史表 + 放映控制 单/修订/输出/就绪/放映/许可表
               + 团体联票 团体/资助/适用场次/办理/票/结算分摊表）
server.py      HTTP 后端 + 约束解算器 + 放映控制状态机 + 团体联票结算与字典序分摊（零第三方依赖）
demo.py        剪辑约束真实 HTTP 端到端演示与断言（30 项）
demo_show.py   放映控制真实 HTTP 演示：换单/竞争/中止分时释放/重启（60 项）
demo_tickets.py 团体联票真实 HTTP 演示：到期迁移/失败重试/幂等冲突/跨次合办/并发/重启（67 项）
test_rules.py  剪辑核心规则单元测试
test_show.py   放映控制分配/幂等/中止/迟到消息/续存单元测试（9 项）
test_tickets.py 团体联票/资助分摊/到期边界/原子性/幂等/对拍单元测试（19 项）
```
