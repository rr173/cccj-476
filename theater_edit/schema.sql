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
