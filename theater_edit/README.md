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

# 领域规则单元测试（临时 SQLite，不起 HTTP）
python3 -I test_rules.py
# 放映控制状态机单元测试（分配/幂等/中止/迟到消息/新连接续存）
python3 -I test_show.py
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
schema.sql     SQLite 表结构（剪辑域版本/历史表 + 放映控制 单/修订/输出/就绪/放映/许可表）
server.py      HTTP 后端 + 约束解算器 + 放映控制状态机（约 1400 行，零第三方依赖）
demo.py        剪辑约束真实 HTTP 端到端演示与断言（30 项）
demo_show.py   放映控制真实 HTTP 演示：换单/竞争/中止分时释放/重启（60 项）
test_rules.py  剪辑核心规则单元测试
test_show.py   放映控制分配/幂等/中止/迟到消息/续存单元测试（9 项）
```
