-- 社区剧院巡展多机位剪辑后端 · SQLite 结构
-- 所有帧号均为整数；公共帧(public frame)是全片统一时间轴，本地帧(local frame)是单机记录轴。
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 人员（含“不授权露脸”状态；授权随时间订正，最新一条生效）
CREATE TABLE IF NOT EXISTS persons (
    id              INTEGER PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE,
    face_authorized INTEGER NOT NULL,           -- 1/0
    version         INTEGER NOT NULL,
    changed_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS authorization_history (
    id              INTEGER PRIMARY KEY,
    person_id       INTEGER NOT NULL REFERENCES persons(id),
    authorized      INTEGER NOT NULL,
    version         INTEGER NOT NULL,
    changed_at      TEXT NOT NULL,
    reason          TEXT
);

-- 摄像机
CREATE TABLE IF NOT EXISTS cameras (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    active      INTEGER NOT NULL DEFAULT 1,     -- 独立校对冲突累计后可被停用
    suspended   INTEGER NOT NULL DEFAULT 0,
    indep_conflict_count INTEGER NOT NULL DEFAULT 0, -- 累加的独立校对冲突次数
    note        TEXT
);

-- 原始记录区间（不可漂移）：本机本地帧区间 + 允许的整数偏移候选
CREATE TABLE IF NOT EXISTS records (
    id          INTEGER PRIMARY KEY,
    camera_id   INTEGER NOT NULL REFERENCES cameras(id),
    local_start INTEGER NOT NULL,
    local_end   INTEGER NOT NULL,
    version     INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    CHECK (local_end >= local_start)
);
CREATE TABLE IF NOT EXISTS record_offsets (
    record_id INTEGER NOT NULL REFERENCES records(id),
    offset_candidate INTEGER NOT NULL,          -- 公共帧 = 本地帧 + offset
    PRIMARY KEY (record_id, offset_candidate)
);

-- 可信校对（锚点）：本地帧 <-> 公共帧；可标注替代同相机旧校对
CREATE TABLE IF NOT EXISTS proofs (
    id            INTEGER PRIMARY KEY,
    camera_id     INTEGER NOT NULL REFERENCES cameras(id),
    local_frame   INTEGER NOT NULL,
    public_frame  INTEGER NOT NULL,
    replaces_id   INTEGER REFERENCES proofs(id),
    independent   INTEGER NOT NULL DEFAULT 1,   -- 1=独立校对（参与冲突累计）；0=替代链上的更新
    superseded    INTEGER NOT NULL DEFAULT 0,
    active        INTEGER NOT NULL DEFAULT 1,
    conflict_with INTEGER REFERENCES proofs(id), -- 与哪条不兼容
    version       INTEGER NOT NULL,
    created_at    TEXT NOT NULL
);

-- 场记：动作
CREATE TABLE IF NOT EXISTS actions (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    description TEXT
);

-- 必要连贯的动作跨度（公共帧区间，闭区间）
CREATE TABLE IF NOT EXISTS spans (
    id          INTEGER PRIMARY KEY,
    action_id   INTEGER NOT NULL REFERENCES actions(id),
    public_start INTEGER NOT NULL,
    public_end  INTEGER NOT NULL,
    version     INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    CHECK (public_end >= public_start)
);

-- 跨度内允许换镜的切点（整数公共帧；切点在 f 与 f+1 之间）。无切点 => 必须单机连续覆盖。
CREATE TABLE IF NOT EXISTS cut_points (
    id          INTEGER PRIMARY KEY,
    span_id     INTEGER NOT NULL REFERENCES spans(id),
    at_frame    INTEGER NOT NULL,
    version     INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (span_id, at_frame)
);

-- 机位可见人登记：某机在某公共帧区间内能看到某人（可能只是背景）
CREATE TABLE IF NOT EXISTS visibility (
    id           INTEGER PRIMARY KEY,
    camera_id    INTEGER NOT NULL REFERENCES cameras(id),
    person_id    INTEGER NOT NULL REFERENCES persons(id),
    public_start INTEGER NOT NULL,
    public_end   INTEGER NOT NULL,
    version      INTEGER NOT NULL,
    created_at   TEXT NOT NULL
);

-- 供选机位遮挡登记，精确到帧
CREATE TABLE IF NOT EXISTS obscurations (
    id           INTEGER PRIMARY KEY,
    camera_id    INTEGER NOT NULL REFERENCES cameras(id),
    public_start INTEGER NOT NULL,
    public_end   INTEGER NOT NULL,
    blocks_action INTEGER NOT NULL DEFAULT 0,   -- 1=遮住后当前动作不可见 => 该片段不可用
    reason       TEXT,
    active       INTEGER NOT NULL DEFAULT 1,
    version      INTEGER NOT NULL,
    created_at   TEXT NOT NULL
);

-- 导演签认：钉住 公共帧段 + 机位 + 全机偏移 + 所需遮挡指纹
CREATE TABLE IF NOT EXISTS signoffs (
    id            INTEGER PRIMARY KEY,
    camera_id     INTEGER NOT NULL REFERENCES cameras(id),
    public_start  INTEGER NOT NULL,
    public_end    INTEGER NOT NULL,
    local_start   INTEGER NOT NULL,
    local_end     INTEGER NOT NULL,
    offset_value  INTEGER NOT NULL,
    mask_fingerprint TEXT NOT NULL,             -- 排序后的遮挡 id 列表 JSON
    status        TEXT NOT NULL DEFAULT 'active', -- active / revoked
    revoke_reason TEXT,
    version       INTEGER NOT NULL,
    created_at    TEXT NOT NULL
);

-- 已交片记录（按交片时刻的版本快照，旧版查锚点）
CREATE TABLE IF NOT EXISTS deliverables (
    id           INTEGER PRIMARY KEY,
    status       TEXT NOT NULL,                 -- valid / blocked
    system_version INTEGER NOT NULL,
    reason       TEXT,
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliverable_segments (
    id             INTEGER PRIMARY KEY,
    deliverable_id INTEGER NOT NULL REFERENCES deliverables(id),
    span_id        INTEGER NOT NULL,
    public_start   INTEGER NOT NULL,
    public_end     INTEGER NOT NULL,
    camera_id      INTEGER REFERENCES cameras(id),
    local_start    INTEGER,
    local_end      INTEGER,
    offset_value   INTEGER,
    masks_json     TEXT,                        -- 实际采用遮挡 id 列表
    blocked_reason TEXT,
    upper_conflict TEXT
);
-- 交片时的锚点快照（旧版查锚点）
CREATE TABLE IF NOT EXISTS deliverable_anchor_snapshot (
    id             INTEGER PRIMARY KEY,
    deliverable_id INTEGER NOT NULL REFERENCES deliverables(id),
    proof_id       INTEGER NOT NULL,
    camera_id      INTEGER NOT NULL,
    local_frame    INTEGER NOT NULL,
    public_frame   INTEGER NOT NULL,
    active         INTEGER NOT NULL
);

-- ====================================================================
-- 放映控制（巡展现场：主屏 / 字幕屏 / 听障辅助终端同一张放映单开场）
-- 媒体不在服务端：每个必需输出只登记“包摘要”，媒体包由设备自行准备。
-- ====================================================================

-- 播放设备（主屏播放器、字幕屏机、听障辅助终端、多功能终端……）
-- 注意：与剪辑域的 cameras（拍摄机位）是两类实体。
CREATE TABLE IF NOT EXISTS playback_devices (
    id         INTEGER PRIMARY KEY,
    code       TEXT NOT NULL UNIQUE,          -- 设备编号，如 DEV-MAIN-01
    name       TEXT NOT NULL,
    kind       TEXT,                          -- main / subtitle / hearing / generic
    active     INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

-- 放映单：一张单沿用一个“有效交片编号”；放行前可出修订换单，
-- 放行后修订冻结，换节目必须另开一单。
CREATE TABLE IF NOT EXISTS show_sheets (
    id              INTEGER PRIMARY KEY,
    sheet_no        TEXT NOT NULL UNIQUE,     -- 值班员可读单号，如 XF-20261207-0001
    title           TEXT,                     -- 场次/节目名
    deliverable_id  INTEGER NOT NULL REFERENCES deliverables(id),  -- 现有有效交片编号
    status          TEXT NOT NULL DEFAULT 'draft',
                    -- draft 可修订放行；released 已放行（组占用中）；
                    -- aborting 已发中止、等待已送达设备确认结束；closed 全部占用解除、收尾
    current_revision INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    released_at     TEXT,
    abort_requested_at TEXT,
    closed_at       TEXT,
    note            TEXT
);

-- 放映单修订：每次“换单”（改交片/输出/包摘要/候选）生成一条；就绪只对所报告的修订有效。
CREATE TABLE IF NOT EXISTS show_revisions (
    id             INTEGER PRIMARY KEY,
    sheet_id       INTEGER NOT NULL REFERENCES show_sheets(id),
    revision       INTEGER NOT NULL,
    deliverable_id INTEGER NOT NULL REFERENCES deliverables(id),
    reason         TEXT,
    created_at     TEXT NOT NULL,
    UNIQUE (sheet_id, revision)
);

-- 修订下的必需输出（每个输出对应一类现场屏/终端，带本次要求的包摘要）
CREATE TABLE IF NOT EXISTS show_outputs (
    id              INTEGER PRIMARY KEY,
    revision_id     INTEGER NOT NULL REFERENCES show_revisions(id),
    output_key      TEXT NOT NULL,            -- main / subtitle / hearing ...（单内稳定键）
    label           TEXT NOT NULL,            -- 主屏 / 字幕屏 / 听障辅助终端
    package_digest  TEXT NOT NULL,            -- 媒体包摘要（设备自行备包）
    sort_order      INTEGER NOT NULL DEFAULT 0,
    UNIQUE (revision_id, output_key)
);

-- 每个输出的候选设备
CREATE TABLE IF NOT EXISTS show_output_candidates (
    id         INTEGER PRIMARY KEY,
    output_id  INTEGER NOT NULL REFERENCES show_outputs(id),
    device_id  INTEGER NOT NULL REFERENCES playback_devices(id),
    UNIQUE (output_id, device_id)
);

-- 设备就绪报告：按 单×修订×输出×包摘要 报告；重复上报累加次数，迟到旧修订消息只落旧修订行。
CREATE TABLE IF NOT EXISTS device_readiness (
    id               INTEGER PRIMARY KEY,
    device_id        INTEGER NOT NULL REFERENCES playback_devices(id),
    sheet_id         INTEGER NOT NULL REFERENCES show_sheets(id),
    revision         INTEGER NOT NULL,
    output_key       TEXT NOT NULL,
    package_digest   TEXT NOT NULL,
    ready            INTEGER NOT NULL DEFAULT 1,
    report_count     INTEGER NOT NULL DEFAULT 1,
    first_reported_at TEXT NOT NULL,
    last_reported_at TEXT NOT NULL,
    UNIQUE (device_id, sheet_id, revision, output_key, package_digest)
);

-- 一次放行 = 一次放映操作（固定修订、交片、整组设备与包）。
-- 对已放行修订重试放行：返回同一条 screening 与同一份安排。
CREATE TABLE IF NOT EXISTS screenings (
    id               INTEGER PRIMARY KEY,
    screening_no     TEXT NOT NULL UNIQUE,    -- 如 SC-20261207-0001
    sheet_id         INTEGER NOT NULL REFERENCES show_sheets(id),
    revision         INTEGER NOT NULL,
    revision_id      INTEGER NOT NULL REFERENCES show_revisions(id),
    deliverable_id   INTEGER NOT NULL REFERENCES deliverables(id),
    status           TEXT NOT NULL DEFAULT 'active',
                     -- active 组已占住、许可流转中；aborting 中止中等待确认；
                     -- completed 全部输出正常结束；aborted 中止路径全部占用解除
    created_at       TEXT NOT NULL,
    released_at      TEXT NOT NULL,
    abort_requested_at TEXT,
    closed_at        TEXT
);

-- 组内每个输出一条分配 + 一个开播许可；同一设备在同一 screening 内只担任一个输出，
-- 且任何时刻最多被一条未解除分配占用（跨单竞争由此判定）。
CREATE TABLE IF NOT EXISTS screening_assignments (
    id                 INTEGER PRIMARY KEY,
    screening_id       INTEGER NOT NULL REFERENCES screenings(id),
    output_id          INTEGER NOT NULL REFERENCES show_outputs(id),
    output_key         TEXT NOT NULL,
    output_label       TEXT NOT NULL,
    package_digest     TEXT NOT NULL,          -- 固定这次放映的包
    device_id          INTEGER NOT NULL REFERENCES playback_devices(id),  -- 固定这次放映的设备
    permit_no          TEXT NOT NULL UNIQUE,   -- 开播许可编号（设备按此去重）
    seq                INTEGER NOT NULL,
    -- 许可投递：served=1 表示已至少随一次轮询响应发出（响应丢失也按“可能已到达”处理）
    served             INTEGER NOT NULL DEFAULT 0,
    served_at          TEXT,
    poll_count         INTEGER NOT NULL DEFAULT 0,
    last_poll_at       TEXT,
    -- 生命周期：
    -- pending                 许可已生成、尚未发出（中止时立即收回并释放设备）
    -- granted                 已发出至少一次、可能已到达（重试取同一份；中止后等设备确认结束）
    -- abort_pending_confirm    已发出许可收到中止，设备须停映并保证许可永不启动，确认后才释放
    -- abort_revoked           未发出即被中止收回（设备占用已立即解除）
    -- finished                设备确认结束（正常播完或中止停映），占用已解除
    state              TEXT NOT NULL DEFAULT 'pending',
    abort_requested_at TEXT,
    finished_at        TEXT,
    released_at        TEXT,                   -- 设备占用实际解除时刻
    finish_outcome     TEXT,                    -- completed / aborted
    finish_count       INTEGER NOT NULL DEFAULT 0,
    UNIQUE (screening_id, output_id)
);

CREATE INDEX IF NOT EXISTS idx_readiness_sheet_rev
    ON device_readiness(sheet_id, revision, output_key);
CREATE INDEX IF NOT EXISTS idx_assignment_device_open
    ON screening_assignments(device_id, state);
CREATE INDEX IF NOT EXISTS idx_screenings_sheet ON screenings(sheet_id);
