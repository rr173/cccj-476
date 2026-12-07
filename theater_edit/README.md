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

# 领域规则单元测试（临时 SQLite，不起 HTTP）
python3 -I test_rules.py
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
schema.sql     SQLite 表结构（含版本列与历史表）
server.py      HTTP 后端 + 约束解算器（约 900 行，零第三方依赖）
demo.py        真实 HTTP 端到端演示与断言
test_rules.py  核心规则单元测试
```
