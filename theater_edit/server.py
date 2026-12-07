#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
社区剧院巡展多机位剪辑 · 交片约束 HTTP 后端
- 仅 Python 标准库 + SQLite，不做任何媒体解码
- 公共帧(public frame)：全片统一时间轴；本地帧(local frame)：单机记录轴
- 关系：公共帧 = 本地帧 + 偏移(offset)
"""
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
from collections import deque
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# 兼容 `python3 -I /abs/path/server.py`：隔离模式（隐含 -P）不会把脚本目录
# 放进 sys.path，而 seating.py 是同目录领域模块。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import seating

DB_PATH = os.environ.get("THEATER_DB", "/workspace/theater_edit/theater.db")
SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")
WRITE_LOCK = threading.Lock()
ENUMERATION_CAP = 5000  # 解算器枚举上限


# ---------------------------------------------------------------- 基础工具
def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def init_db():
    with connect() as conn:
        with open(SCHEMA_PATH, "r", encoding="utf-8") as f:
            conn.executescript(f.read())
        # 轻量迁移：旧库的 tickets 表可能没有无障碍需求列（新库已在 schema.sql 中包含）
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(tickets)")}
        if "accessibility_required" not in cols:
            conn.execute("ALTER TABLE tickets ADD COLUMN accessibility_required "
                         "INTEGER NOT NULL DEFAULT 0")
        cur = conn.execute("SELECT value FROM meta WHERE key='version'")
        if cur.fetchone() is None:
            conn.execute("INSERT INTO meta(key, value) VALUES('version', '0')")


def get_version(conn):
    return int(conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()[0])


def bump_version(conn):
    conn.execute("UPDATE meta SET value = CAST(CAST(value AS INTEGER)+1 AS TEXT) WHERE key='version'")
    return get_version(conn)


def intersect(a0, a1, b0, b1):
    lo, hi = max(a0, b0), min(a1, b1)
    return (lo, hi) if lo <= hi else None


def covers(s0, s1, q0, q1):
    """闭区间 [s0,s1] 是否完整覆盖 [q0,q1]"""
    return s0 <= q0 and s1 >= q1


def union_covers(intervals, q0, q1):
    """若干闭区间的并集是否完整覆盖 [q0,q1]，返回 (是否覆盖, 缺口列表)。
    帧轴上相邻区间（前段 end+1 == 下段 start）视为连续。"""
    gaps = []
    cursor = q0
    for s0, s1 in sorted(intervals):
        if s1 < cursor:
            continue
        if s0 > cursor:
            gaps.append([cursor, min(s0 - 1, q1)])
            cursor = s0
        cursor = max(cursor, s1 + 1)  # 下一帧需求点
    if cursor <= q1:
        gaps.append([max(q0, cursor), q1])
    return (not gaps), gaps


# ---------------------------------------------------------------- 领域查询
def effective_proofs(conn, camera_id, at_version=None):
    """当前有效（或某历史版本下）的校对锚点"""
    sql = ("SELECT * FROM proofs WHERE camera_id=? AND active=1 AND superseded=0")
    params = [camera_id]
    if at_version is not None:
        sql += " AND version<=?"
        params.append(at_version)
    sql += " ORDER BY id"
    return [dict(r) for r in conn.execute(sql, params)]


def chain_root(conn, proof_id):
    """沿 replaces_id 找到替代链的根校对（根是独立校对）。"""
    seen = set()
    cur = conn.execute("SELECT * FROM proofs WHERE id=?", (proof_id,)).fetchone()
    while cur and cur["replaces_id"] is not None and cur["id"] not in seen:
        seen.add(cur["id"])
        cur = conn.execute("SELECT * FROM proofs WHERE id=?",
                           (cur["replaces_id"],)).fetchone()
    return cur


def compatible_offsets(conn, camera_id, at_version=None):
    """
    返回该相机各记录允许偏移中，与全部有效校对锚点兼容的偏移集合。
    一个剪辑版内同一台机全段只能取一个偏移 —— 兼容集合在机级别计算。
    被暂停（独立校对冲突累计）的机位不提供任何合法偏移。
    """
    cam = conn.execute("SELECT * FROM cameras WHERE id=?", (camera_id,)).fetchone()
    if cam is None:
        return [], {}
    if cam["suspended"] or not cam["active"]:
        return [], {"__suspended__": [{"type": "camera_suspended", "camera_id": camera_id}]}
    recs = conn.execute(
        "SELECT r.id, r.local_start, r.local_end, "
        "GROUP_CONCAT(ro.offset_candidate) AS offs "
        "FROM records r JOIN record_offsets ro ON ro.record_id=r.id "
        "WHERE r.camera_id=? GROUP BY r.id", (camera_id,)).fetchall()
    proofs = effective_proofs(conn, camera_id, at_version)
    candidates = set()
    for r in recs:
        candidates.update(int(x) for x in r["offs"].split(","))
    result = {}
    for off in sorted(candidates):
        bad = []
        for p in proofs:
            if p["local_frame"] + off != p["public_frame"]:
                bad.append({"proof_id": p["id"],
                            "local_frame": p["local_frame"],
                            "public_frame": p["public_frame"],
                            "implied_offset": p["public_frame"] - p["local_frame"]})
        if not bad:
            result[off] = []
        else:
            result[off] = bad
    return [off for off, bad in result.items() if not bad], result


def record_coverage(conn, camera_id, offset):
    """该机用该偏移时，记录区间映射到公共帧轴上的并集区间"""
    rows = conn.execute(
        "SELECT r.local_start, r.local_end FROM records r WHERE r.camera_id=? ORDER BY r.id",
        (camera_id,)).fetchall()
    return [(r["local_start"] + offset, r["local_end"] + offset) for r in rows]


def active_obscurations(conn, camera_id):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM obscurations WHERE camera_id=? AND active=1 ORDER BY id", (camera_id,))]


def latest_authorized(conn, person_id):
    row = conn.execute("SELECT face_authorized FROM persons WHERE id=?", (person_id,)).fetchone()
    return bool(row["face_authorized"]) if row else False


def required_masks(conn, camera_id, pstart, pend):
    """
    计算机位 camera 在公共帧 [pstart,pend] 上：
      mask_ids  : 必须采用的遮挡（覆盖未授权露脸者的可见帧）
      uncovered : 遮挡未盖住的未授权露脸者片段
      blocks    : 遮住后当前动作不可见的遮挡（blocks_action=1）
    即使人只是另一镜头的背景，visibility 登记同样生效。
    """
    mask_ids, uncovered, blocks = set(), [], []
    vis_rows = conn.execute(
        "SELECT v.*, p.name AS person_name FROM visibility v "
        "JOIN persons p ON p.id=v.person_id "
        "WHERE v.camera_id=? AND v.public_start<=? AND v.public_end>=? ORDER BY v.id",
        (camera_id, pend, pstart)).fetchall()
    obs = active_obscurations(conn, camera_id)
    for v in vis_rows:
        if latest_authorized(conn, v["person_id"]):
            continue  # 已授权露脸，无需遮挡
        v0, v1 = max(pstart, v["public_start"]), min(pend, v["public_end"])
        covering = []
        for o in obs:
            seg = intersect(v0, v1, o["public_start"], o["public_end"])
            if seg:
                covering.append(seg)
                mask_ids.add(o["id"])
        ok, gaps = union_covers(covering, v0, v1)
        for g0, g1 in gaps:
            uncovered.append({"person_id": v["person_id"], "person_name": v["person_name"],
                              "public_start": g0, "public_end": g1})
    for o in obs:
        if o["blocks_action"] and intersect(pstart, pend, o["public_start"], o["public_end"]):
            blocks.append({"obscuration_id": o["id"],
                           "public_start": max(pstart, o["public_start"]),
                           "public_end": min(pend, o["public_end"])})
    return {"mask_ids": sorted(mask_ids), "uncovered": uncovered, "blocks": blocks}


def evaluate_option(conn, camera_id, offset, pstart, pend):
    """评估 (机位, 全机偏移) 对公共帧段的可行性，返回原因清单与所需遮挡。"""
    reasons = []
    cam = conn.execute("SELECT * FROM cameras WHERE id=?", (camera_id,)).fetchone()
    if cam is None:
        return {"feasible": False, "reasons": [{"type": "camera_missing"}], "masks": []}
    if not cam["active"] or cam["suspended"]:
        reasons.append({"type": "camera_suspended", "camera_id": camera_id})
    good, detail = compatible_offsets(conn, camera_id)
    if offset not in good:
        reasons.append({"type": "offset_incompatible", "offset": offset,
                        "detail": detail.get(offset, [{"note": "偏移不在任何记录候选中"}])})
    else:
        ok, gaps = union_covers(record_coverage(conn, camera_id, offset), pstart, pend)
        if not ok:
            reasons.append({"type": "coverage_gap", "gaps": gaps})
    rm = required_masks(conn, camera_id, pstart, pend)
    for u in rm["uncovered"]:
        reasons.append({"type": "privacy_unauthorized", **u})
    for b in rm["blocks"]:
        reasons.append({"type": "action_blocked", **b})
    return {"feasible": not reasons, "reasons": reasons, "masks": rm["mask_ids"]}


def span_cells(conn, span):
    """按跨度内切点把跨度切成单元；无切点时整个跨度就是一个单元（必须单机连续）。"""
    cuts = [r["at_frame"] for r in conn.execute(
        "SELECT at_frame FROM cut_points WHERE span_id=? ORDER BY at_frame", (span["id"],))]
    cells, cur = [], span["public_start"]
    for f in cuts:
        if span["public_start"] <= f < span["public_end"]:
            cells.append((cur, f))
            cur = f + 1
    cells.append((cur, span["public_end"]))
    return cells


def signoff_match(conn, signoff, camera_id, offset, pstart, pend):
    """某候选是否满足与该单元重叠的签认：机位、偏移、遮挡指纹全部一致。"""
    seg = intersect(pstart, pend, signoff["public_start"], signoff["public_end"])
    if not seg:
        return True, None
    if camera_id != signoff["camera_id"] or offset != signoff["offset_value"]:
        return False, {"type": "signoff_conflict", "signoff_id": signoff["id"],
                       "requires_camera": signoff["camera_id"],
                       "requires_offset": signoff["offset_value"]}
    rm = required_masks(conn, camera_id, seg[0], seg[1])
    fp = json.dumps(rm["mask_ids"], separators=(",", ":"))
    if fp != signoff["mask_fingerprint"]:
        return False, {"type": "signoff_mask_changed", "signoff_id": signoff["id"],
                       "signed_fingerprint": signoff["mask_fingerprint"],
                       "current_fingerprint": fp}
    return True, None


def cell_options(conn, span, cell):
    """单元的全部可行候选（含签认过滤），以及单元级阻塞原因。"""
    pstart, pend = cell
    signoffs = [dict(r) for r in conn.execute(
        "SELECT * FROM signoffs WHERE status='active' AND public_start<=? AND public_end>=? ORDER BY id",
        (pend, pstart))]
    cams = [dict(r) for r in conn.execute("SELECT * FROM cameras ORDER BY id")]
    options, blocked_reasons = [], []
    for cam in cams:
        good, _ = compatible_offsets(conn, cam["id"])
        for off in good:
            ev = evaluate_option(conn, cam["id"], off, pstart, pend)
            if not ev["feasible"]:
                blocked_reasons.append({"camera_id": cam["id"], "offset": off,
                                        "reasons": ev["reasons"]})
                continue
            conflict = None
            for so in signoffs:
                ok, why = signoff_match(conn, so, cam["id"], off, pstart, pend)
                if not ok:
                    conflict = why
                    break
            if conflict:
                blocked_reasons.append({"camera_id": cam["id"], "offset": off,
                                        "reasons": [conflict]})
                continue
            options.append({"camera_id": cam["id"], "offset": off, "masks": ev["masks"]})
    return options, blocked_reasons, signoffs


def solve_span(conn, span):
    """
    解算一个跨度：
    - 无切点 => 只有一个单元，天然要求一台机连续覆盖
    - 有切点 => 单元间只能在切点换镜；同一台机在整个剪辑版内偏移必须一致
    返回 best 赋值或 blocked 详情（含上位选择冲突）。
    """
    cells = span_cells(conn, span)
    per_cell, all_blocked, all_signoffs = [], [], []
    for c in cells:
        opts, blocked, signoffs = cell_options(conn, span, c)
        per_cell.append({"cell": c, "options": opts})
        all_blocked.append({"cell": list(c), "blocked": blocked})
        all_signoffs.extend(signoffs)
    best = None
    seen = 0

    def score(assignment):
        # 偏好：用机最少（无切点时即单机连续）> 覆盖签认最多 > 机位编号稳定
        cams = sorted(set(a["camera_id"] for a in assignment))
        signed = 0
        for a in assignment:
            for s in all_signoffs:
                ok, _ = signoff_match(conn, s, a["camera_id"], a["offset"],
                                      a["cell"][0], a["cell"][1])
                if ok and intersect(a["cell"][0], a["cell"][1],
                                    s["public_start"], s["public_end"]):
                    signed += 1
                    break
        return (len(cams), -signed, cams)

    chosen_offsets = {}

    def dfs(i, assignment):
        nonlocal best, seen
        if best is not None and score(best)[0] == 1:
            return
        if i == len(per_cell):
            seen += 1
            if best is None or score(assignment) < score(best):
                best = [dict(a) for a in assignment]
            return
        if seen >= ENUMERATION_CAP:
            return
        for opt in per_cell[i]["options"]:
            cid, off = opt["camera_id"], opt["offset"]
            if cid in chosen_offsets and chosen_offsets[cid] != off:
                continue  # 同一台机全剪辑版只能取一个偏移
            chosen_offsets[cid] = off
            assignment.append({"cell": per_cell[i]["cell"], **opt})
            dfs(i + 1, assignment)
            assignment.pop()
            if cid not in {a["camera_id"] for a in assignment}:
                chosen_offsets.pop(cid, None)

    dfs(0, [])

    if best is not None:
        return {"feasible": True, "span_id": span["id"],
                "assignment": best, "cells": [list(c) for c in cells]}

    # 无合法解：汇总原因与上位选择冲突
    upper = []
    if len(cells) == 1:
        upper.append({"type": "no_cut_single_camera_required",
                      "message": "跨度内无指定可切点，必须由一台机连续覆盖，"
                                 "但不存在满足全部约束的单机候选"})
    else:
        cam_sets = [sorted({o["camera_id"] for o in c["options"]}) for c in per_cell]
        if cam_sets and all(cam_sets):
            common = set(cam_sets[0])
            for s in cam_sets[1:]:
                common &= set(s)
            if not common:
                upper.append({"type": "no_camera_spans_all_cells",
                              "message": "各单元均有可用机位，但没有同一台机/同一偏移可贯穿，"
                                         "且切点之外不允许换镜",
                              "camera_sets": cam_sets})
    suspended = [r["id"] for r in conn.execute(
        "SELECT id FROM cameras WHERE active=0 OR suspended=1")]
    if suspended:
        upper.append({"type": "camera_suspended", "camera_ids": suspended,
                      "message": "机位因累加的独立校对冲突被暂停"})
    if all_signoffs:
        upper.append({"type": "signoff_conflict",
                      "message": "导演签认钉住的机位/偏移/遮挡与当前可行候选不兼容"})
    if not upper:
        upper.append({"type": "constraint_unsatisfied",
                      "message": "隐私遮挡、动作可见性或记录覆盖约束无法同时满足"})
    return {"feasible": False, "span_id": span["id"],
            "cells": [list(c) for c in cells],
            "blocked_detail": all_blocked, "upper_conflicts": upper}


# ---------------------------------------------------------------- 签认复核
def reevaluate_signoffs(conn):
    """
    新遮挡/可见登记/校对导致签认的机位、原帧区间或遮挡发生变化 => 撤资格；
    仍有完全相同的有效签认则沿用。
    """
    rows = conn.execute("SELECT * FROM signoffs WHERE status='active' ORDER BY id").fetchall()
    for r in rows:
        r = dict(r)
        good, _ = compatible_offsets(conn, r["camera_id"])
        reason = None
        if r["offset_value"] not in good:
            reason = "校对变化使签认偏移不再兼容"
        else:
            ok, gaps = union_covers(
                record_coverage(conn, r["camera_id"], r["offset_value"]),
                r["public_start"], r["public_end"])
            if not ok:
                reason = "记录覆盖变化使签认原帧区间不再成立"
            else:
                rm = required_masks(conn, r["camera_id"], r["public_start"], r["public_end"])
                if rm["uncovered"] or rm["blocks"]:
                    reason = "隐私/动作可见性变化使签认遮挡不再满足要求"
                elif json.dumps(rm["mask_ids"], separators=(",", ":")) != r["mask_fingerprint"]:
                    reason = "遮挡登记变化使签认遮挡指纹改变"
        if reason:
            twin = conn.execute(
                "SELECT id FROM signoffs WHERE status='active' AND id<>? "
                "AND camera_id=? AND public_start=? AND public_end=? AND local_start=? "
                "AND local_end=? AND offset_value=? AND mask_fingerprint=?",
                (r["id"], r["camera_id"], r["public_start"], r["public_end"],
                 r["local_start"], r["local_end"], r["offset_value"],
                 r["mask_fingerprint"])).fetchone()
            if twin is None:
                conn.execute(
                    "UPDATE signoffs SET status='revoked', revoke_reason=? WHERE id=?",
                    (reason, r["id"]))
            # 存在完全相同的签认 => 沿用，不撤


# ---------------------------------------------------------------- 持久化解算
def create_deliverable(conn):
    spans = [dict(r) for r in conn.execute("SELECT * FROM spans ORDER BY id")]
    results = [solve_span(conn, s) for s in spans]
    ver = get_version(conn)
    blocked = [r for r in results if not r["feasible"]]
    status = "blocked" if blocked else "valid"
    reason = "存在无合法解的动作跨度" if blocked else None
    cur = conn.execute(
        "INSERT INTO deliverables(status, system_version, reason, created_at) VALUES(?,?,?,?)",
        (status, ver, reason, now_iso()))
    did = cur.lastrowid
    proofs = [dict(p) for p in conn.execute("SELECT * FROM proofs ORDER BY id")]
    for p in proofs:
        conn.execute("INSERT INTO deliverable_anchor_snapshot"
                     "(deliverable_id, proof_id, camera_id, local_frame, public_frame, active) "
                     "VALUES(?,?,?,?,?,?)",
                     (did, p["id"], p["camera_id"], p["local_frame"], p["public_frame"],
                      1 if (p["active"] and not p["superseded"]) else 0))
    for s, res in zip(spans, results):
        if res["feasible"]:
            for a in res["assignment"]:
                c0, c1 = a["cell"]
                conn.execute(
                    "INSERT INTO deliverable_segments(deliverable_id, span_id, public_start, "
                    "public_end, camera_id, local_start, local_end, offset_value, masks_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (did, s["id"], c0, c1, a["camera_id"],
                     c0 - a["offset"], c1 - a["offset"], a["offset"],
                     json.dumps(a["masks"], separators=(",", ":"))))
        else:
            first = res["blocked_detail"][0]
            c0, c1 = first["cell"]
            conn.execute(
                "INSERT INTO deliverable_segments(deliverable_id, span_id, public_start, "
                "public_end, blocked_reason, upper_conflict) VALUES(?,?,?,?,?,?)",
                (did, s["id"], c0, c1,
                 json.dumps(first["blocked"], ensure_ascii=False),
                 json.dumps(res["upper_conflicts"], ensure_ascii=False)))
    return did, status, results


# ---------------------------------------------------------------- 放映控制
# 现场三屏（主屏 / 字幕屏 / 听障辅助终端）按同一张放映单开场。
# 关键不变量：
#   1) 放行 = 对某张单的“当前修订”做一次整组匹配，完整分配才一次性占住整组；
#   2) 设备占用由 screening_assignments 的未解除状态推导，跨单竞争由此判定；
#   3) 许可按 permit_no 幂等；轮询首次发出即记 served（响应丢失按可能已到达）；
#   4) 中止时未发出许可立即收回并释放设备，已发出许可等设备结束确认才释放；
#   5) 所有结束/就绪消息按其携带的 permit_no / 单-修订-输出 作用于所属操作，
#      重复消息幂等，迟到消息不会触碰新单或新占用。
OPEN_ASSIGNMENT_STATES = ("pending", "granted", "abort_pending_confirm")
TERMINAL_ASSIGNMENT_STATES = ("abort_revoked", "finished")


class ShowControlError(Exception):
    """放映控制的结构化业务错误（直接以给定 code/payload 返回 HTTP）。"""

    def __init__(self, code, payload):
        super().__init__(json.dumps(payload, ensure_ascii=False))
        self.code = code
        self.payload = payload


def _show_ts_date():
    return datetime.now(timezone.utc).strftime("%Y%m%d")


def _get_sheet(conn, sid):
    row = conn.execute("SELECT * FROM show_sheets WHERE id=?", (sid,)).fetchone()
    if row is None:
        raise ApiError(404, f"放映单 {sid} 不存在")
    return row


def _require_valid_deliverable(conn, did):
    d = conn.execute("SELECT * FROM deliverables WHERE id=?", (did,)).fetchone()
    if d is None:
        raise ApiError(404, f"交片编号 {did} 不存在")
    if d["status"] != "valid":
        raise ApiError(400, {"error": "deliverable_not_valid",
                             "message": f"放映单只能沿用有效交片（status=valid），"
                                        f"交片 #{did} 当前状态为 {d['status']}",
                             "deliverable_id": did, "deliverable_status": d["status"]})
    return d


def _validate_output_specs(conn, outputs):
    if not isinstance(outputs, list) or not outputs:
        raise ApiError(400, "outputs 必须是非空数组，每个必需输出一项")
    seen, norm = set(), []
    for i, o in enumerate(outputs):
        if not isinstance(o, dict):
            raise ApiError(400, f"outputs[{i}] 必须是 JSON 对象")
        key = str(o.get("output_key") or "").strip()
        label = str(o.get("label") or "").strip()
        digest = str(o.get("package_digest") or "").strip()
        cands = o.get("candidate_device_ids")
        if not key:
            raise ApiError(400, f"outputs[{i}] 缺少 output_key")
        if key in seen:
            raise ApiError(400, f"output_key 重复: {key}")
        seen.add(key)
        if not digest:
            raise ApiError(400, f"输出 {key} 缺少 package_digest（媒体包摘要）")
        if not isinstance(cands, list) or not cands:
            raise ApiError(400, f"输出 {key} 至少需要一个 candidate_device_ids")
        cids = []
        for c in cands:
            cid = int(c)
            if cid not in cids:
                cids.append(cid)
        for cid in cids:
            if conn.execute("SELECT 1 FROM playback_devices WHERE id=?", (cid,)).fetchone() is None:
                raise ApiError(404, f"候选播放设备不存在: {cid}（输出 {key}）")
        norm.append({"output_key": key, "label": label or key,
                     "package_digest": digest, "candidate_device_ids": cids,
                     "sort_order": i})
    return norm


def _insert_outputs(conn, revision_id, outputs):
    for o in outputs:
        oid = conn.execute(
            "INSERT INTO show_outputs(revision_id,output_key,label,package_digest,sort_order) "
            "VALUES(?,?,?,?,?)",
            (revision_id, o["output_key"], o["label"], o["package_digest"],
             o["sort_order"])).lastrowid
        conn.executemany(
            "INSERT INTO show_output_candidates(output_id,device_id) VALUES(?,?)",
            [(oid, cid) for cid in o["candidate_device_ids"]])


def show_create_device(conn, d):
    name = str(d.get("name") or "").strip()
    if not name:
        raise ApiError(400, "缺少设备 name")
    code = str(d.get("code") or "").strip()
    if not code:
        n = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM playback_devices").fetchone()[0]
        code = f"DEV-{n:04d}"
    if conn.execute("SELECT 1 FROM playback_devices WHERE code=?", (code,)).fetchone():
        raise ApiError(409, f"播放设备编号已存在: {code}")
    cur = conn.execute(
        "INSERT INTO playback_devices(code,name,kind,active,created_at) VALUES(?,?,?,1,?)",
        (code, name, d.get("kind"), now_iso()))
    conn.commit()
    return show_device_view(conn, cur.lastrowid)


def _open_occupation(conn, device_id):
    """该设备当前未解除的占用（至多一条；分配规则保证）。"""
    return conn.execute(
        "SELECT a.id AS assignment_id, a.permit_no, a.state, a.output_key, "
        "a.package_digest, a.screening_id, s.screening_no, s.status AS screening_status, "
        "s.abort_requested_at AS screening_abort_at, sh.id AS sheet_id, sh.sheet_no, "
        "sh.title AS sheet_title, sh.status AS sheet_status "
        "FROM screening_assignments a "
        "JOIN screenings s ON s.id=a.screening_id "
        "JOIN show_sheets sh ON sh.id=s.sheet_id "
        "WHERE a.device_id=? AND a.state IN ('pending','granted','abort_pending_confirm') "
        "ORDER BY a.id DESC LIMIT 1", (device_id,)).fetchone()


def _busy_holder(occ):
    if occ is None:
        return None
    return {"assignment_id": occ["assignment_id"], "permit_no": occ["permit_no"],
            "state": occ["state"], "output_key": occ["output_key"],
            "package_digest": occ["package_digest"], "screening_id": occ["screening_id"],
            "screening_no": occ["screening_no"], "screening_status": occ["screening_status"],
            "sheet_id": occ["sheet_id"], "sheet_no": occ["sheet_no"],
            "sheet_title": occ["sheet_title"], "sheet_status": occ["sheet_status"]}


def show_device_view(conn, did):
    row = conn.execute("SELECT * FROM playback_devices WHERE id=?", (did,)).fetchone()
    if row is None:
        raise ApiError(404, f"播放设备 {did} 不存在")
    dev = dict(row)
    occ = _open_occupation(conn, did)
    dev["occupied_by"] = _busy_holder(occ)
    return dev


def show_list_devices(conn):
    return [show_device_view(conn, r["id"])
            for r in conn.execute("SELECT id FROM playback_devices ORDER BY id")]


def show_create_sheet(conn, d):
    if d.get("deliverable_id") is None:
        raise ApiError(400, "缺少字段: deliverable_id（沿用现有有效交片编号）")
    did = int(d["deliverable_id"])
    _require_valid_deliverable(conn, did)
    outputs = _validate_output_specs(conn, d.get("outputs"))
    sheet_no = str(d.get("sheet_no") or "").strip()
    if sheet_no:
        if conn.execute("SELECT 1 FROM show_sheets WHERE sheet_no=?", (sheet_no,)).fetchone():
            raise ApiError(409, f"放映单号已存在: {sheet_no}")
    else:
        n = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM show_sheets").fetchone()[0]
        sheet_no = f"XF-{_show_ts_date()}-{n:04d}"
    ts = now_iso()
    sid = conn.execute(
        "INSERT INTO show_sheets(sheet_no,title,deliverable_id,status,current_revision,"
        "created_at,note) VALUES(?,?,?,'draft',1,?,?)",
        (sheet_no, d.get("title"), did, ts, d.get("note"))).lastrowid
    rid = conn.execute(
        "INSERT INTO show_revisions(sheet_id,revision,deliverable_id,reason,created_at) "
        "VALUES(?,1,?,?,?)", (sid, did, d.get("revision_reason") or "建单（修订 v1）", ts)).lastrowid
    _insert_outputs(conn, rid, outputs)
    conn.commit()
    return sheet_status_view(conn, sid)


def show_add_revision(conn, sid, d):
    """放行前换单：追加修订。就绪只对所报告的修订有效。"""
    sheet = _get_sheet(conn, sid)
    if sheet["status"] != "draft":
        raise ShowControlError(409, {
            "error": "sheet_released_cannot_revise",
            "message": f"放映单 {sheet['sheet_no']} 已放行（状态 {sheet['status']}），"
                       "放行后不能换单/换修订；换节目请另开一张放映单。",
            "sheet_id": sid, "sheet_no": sheet["sheet_no"], "status": sheet["status"]})
    did = int(d.get("deliverable_id", sheet["deliverable_id"]))
    _require_valid_deliverable(conn, did)
    outputs = _validate_output_specs(conn, d.get("outputs"))
    rev = sheet["current_revision"] + 1
    ts = now_iso()
    conn.execute(
        "INSERT INTO show_revisions(sheet_id,revision,deliverable_id,reason,created_at) "
        "VALUES(?,?,?,?,?)", (sid, rev, did, d.get("reason") or f"放行前换单（修订 v{rev}）", ts))
    rid = conn.execute("SELECT id FROM show_revisions WHERE sheet_id=? AND revision=?",
                       (sid, rev)).fetchone()["id"]
    _insert_outputs(conn, rid, outputs)
    conn.execute("UPDATE show_sheets SET current_revision=?, deliverable_id=? WHERE id=?",
                 (rev, did, sid))
    conn.commit()
    return sheet_status_view(conn, sid)


def show_report_readiness(conn, did, d):
    dev = conn.execute("SELECT * FROM playback_devices WHERE id=?", (did,)).fetchone()
    if dev is None:
        raise ApiError(404, f"播放设备 {did} 不存在")
    sid = d.get("sheet_id")
    key = d.get("output_key")
    digest = str(d.get("package_digest") or "").strip()
    if sid is None or not key or not digest:
        raise ApiError(400, "缺少 sheet_id / output_key / package_digest")
    sid = int(sid)
    sheet = _get_sheet(conn, sid)
    rev = int(d.get("revision") or sheet["current_revision"])
    rev_row = conn.execute("SELECT id FROM show_revisions WHERE sheet_id=? AND revision=?",
                           (sid, rev)).fetchone()
    if rev_row is None:
        raise ApiError(404, f"放映单 {sheet['sheet_no']} 不存在修订 v{rev}")
    out = conn.execute("SELECT * FROM show_outputs WHERE revision_id=? AND output_key=?",
                       (rev_row["id"], str(key))).fetchone()
    if out is None:
        raise ApiError(400, f"修订 v{rev} 下没有输出 {key}")
    ready = 1 if d.get("ready", True) else 0
    ts = now_iso()
    existing = conn.execute(
        "SELECT id, report_count FROM device_readiness WHERE device_id=? AND sheet_id=? "
        "AND revision=? AND output_key=? AND package_digest=?",
        (did, sid, rev, str(key), digest)).fetchone()
    if existing is not None:
        conn.execute("UPDATE device_readiness SET ready=?, report_count=report_count+1, "
                     "last_reported_at=? WHERE id=?", (ready, ts, existing["id"]))
        report_id, count = existing["id"], existing["report_count"] + 1
    else:
        report_id = conn.execute(
            "INSERT INTO device_readiness(device_id,sheet_id,revision,output_key,"
            "package_digest,ready,report_count,first_reported_at,last_reported_at) "
            "VALUES(?,?,?,?,?,?,1,?,?)",
            (did, sid, rev, str(key), digest, ready, ts, ts)).lastrowid
        count = 1
    conn.commit()
    return {"report_id": report_id, "device_id": did, "device_code": dev["code"],
            "sheet_id": sid, "sheet_no": sheet["sheet_no"], "revision": rev,
            "output_key": str(key), "package_digest": digest, "ready": bool(ready),
            "report_count": count, "revision_is_current": rev == sheet["current_revision"],
            "required_digest_for_output": out["package_digest"],
            "digest_matches_required": digest == out["package_digest"],
            "last_reported_at": ts}


def _bipartite_match(feasible_lists):
    """输出(左侧，按顺序) -> 设备(右侧) 的 Kuhn 匹配；返回 {输出下标: 设备id}。"""
    match_dev = {}

    def augment(oi, seen):
        for did in feasible_lists[oi]:
            if did in seen:
                continue
            seen.add(did)
            if did not in match_dev or augment(match_dev[did], seen):
                match_dev[did] = oi
                return True
        return False

    for oi in range(len(feasible_lists)):
        augment(oi, set())
    return {oi: did for did, oi in match_dev.items()}


def compute_allocation(conn, sheet):
    """
    对放映单当前修订做整组匹配诊断（不落库）：
    每个输出的候选设备逐台给出 就绪/包摘要/占用 原因；再做设备互斥匹配。
    放行与值班员状态视图共用本函数，保证“看到的卡住原因”与“放行失败原因”一致。
    """
    sid, rev = sheet["id"], sheet["current_revision"]
    rev_row = conn.execute("SELECT id FROM show_revisions WHERE sheet_id=? AND revision=?",
                           (sid, rev)).fetchone()
    out_rows = conn.execute(
        "SELECT * FROM show_outputs WHERE revision_id=? ORDER BY sort_order,id",
        (rev_row["id"],)).fetchall()
    outputs, busy_devices, seen_busy = [], [], set()
    for o in out_rows:
        o = dict(o)
        cands = conn.execute(
            "SELECT device_id FROM show_output_candidates WHERE output_id=? ORDER BY device_id",
            (o["id"],)).fetchall()
        cand_diags, feasible_ids = [], []
        for c in cands:
            did = c["device_id"]
            dev = conn.execute("SELECT * FROM playback_devices WHERE id=?", (did,)).fetchone()
            reasons = []
            if dev is None:
                cand_diags.append({"device_id": did, "code": None, "name": None, "kind": None,
                                    "active": False, "ready": False, "readiness": None,
                                    "busy": None, "feasible": False,
                                    "reasons": [{"code": "device_missing",
                                                 "message": f"候选设备 {did} 已不存在"}]})
                continue
            dev = dict(dev)
            if not dev["active"]:
                reasons.append({"code": "device_inactive",
                                "message": f"设备 {dev['code']} 已停用"})
            exact = conn.execute(
                "SELECT * FROM device_readiness WHERE device_id=? AND sheet_id=? AND revision=? "
                "AND output_key=? AND package_digest=? AND ready=1",
                (did, sid, rev, o["output_key"], o["package_digest"])).fetchone()
            latest = conn.execute(
                "SELECT * FROM device_readiness WHERE device_id=? AND sheet_id=? AND revision=? "
                "AND output_key=? ORDER BY last_reported_at DESC,id DESC LIMIT 1",
                (did, sid, rev, o["output_key"])).fetchone()
            readiness = None
            if exact is not None:
                readiness = {"package_digest": exact["package_digest"], "ready": True,
                             "report_count": exact["report_count"],
                             "first_reported_at": exact["first_reported_at"],
                             "last_reported_at": exact["last_reported_at"]}
            elif latest is None:
                reasons.append({"code": "readiness_missing",
                                "message": f"设备 {dev['code']} 未按修订 v{rev}、输出 "
                                           f"{o['output_key']}、包 {o['package_digest']} 报告就绪"})
            else:
                lr = dict(latest)
                readiness = {"package_digest": lr["package_digest"], "ready": bool(lr["ready"]),
                             "report_count": lr["report_count"],
                             "first_reported_at": lr["first_reported_at"],
                             "last_reported_at": lr["last_reported_at"]}
                if lr["package_digest"] != o["package_digest"]:
                    reasons.append({"code": "package_digest_mismatch",
                                    "message": f"设备 {dev['code']} 报告包摘要 {lr['package_digest']}，"
                                               f"与本输出要求 {o['package_digest']} 不一致",
                                    "reported_digest": lr["package_digest"],
                                    "required_digest": o["package_digest"]})
                elif not lr["ready"]:
                    reasons.append({"code": "readiness_reported_not_ready",
                                    "message": f"设备 {dev['code']} 报告输出 {o['output_key']} 未就绪"})
            holder = _busy_holder(_open_occupation(conn, did))
            if holder is not None:
                reasons.append({"code": "device_busy",
                                "message": f"设备 {dev['code']} 正被 {holder['sheet_no']} 的放映 "
                                           f"{holder['screening_no']} 许可 {holder['permit_no']} "
                                           f"（{holder['state']}）占用，确认结束后才释放",
                                "held_by": holder})
                if did not in seen_busy:
                    seen_busy.add(did)
                    busy_devices.append({"device_id": did, "code": dev["code"],
                                         "name": dev["name"], **holder})
            feasible = not reasons
            if feasible:
                feasible_ids.append(did)
            cand_diags.append({"device_id": did, "code": dev["code"], "name": dev["name"],
                               "kind": dev["kind"], "active": bool(dev["active"]),
                               "ready": exact is not None, "readiness": readiness,
                               "busy": holder, "feasible": feasible, "reasons": reasons})
        blocking = []
        if not cand_diags:
            blocking.append({"code": "no_candidate_devices",
                             "message": f"输出 {o['label']} 未登记候选设备"})
        elif not feasible_ids:
            codes = {r["code"] for c in cand_diags for r in c["reasons"]}
            if all(c["busy"] is not None for c in cand_diags):
                blocking.append({"code": "all_candidates_busy",
                                 "message": f"输出 {o['label']} 的全部候选设备都被其他放映占用"})
            elif codes & {"readiness_missing", "package_digest_mismatch",
                          "readiness_reported_not_ready"}:
                blocking.append({"code": "no_ready_candidate",
                                 "message": f"输出 {o['label']} 没有对本修订与包摘要报告就绪的候选设备"})
            elif "device_inactive" in codes:
                blocking.append({"code": "no_active_candidate",
                                 "message": f"输出 {o['label']} 的候选设备均已停用"})
            else:
                blocking.append({"code": "no_feasible_candidate",
                                 "message": f"输出 {o['label']} 没有当前可用候选设备"})
        outputs.append({**o, "candidates": cand_diags,
                        "feasible_device_ids": feasible_ids, "blocking": blocking})
    match = _bipartite_match([o["feasible_device_ids"] for o in outputs])
    assignment, conflicts = [], []
    for oi, o in enumerate(outputs):
        did = match.get(oi)
        if did is not None:
            assignment.append({"output_id": o["id"], "output_key": o["output_key"],
                               "label": o["label"], "device_id": did})
        else:
            conflicts.append({"code": "matching_conflict", "output_key": o["output_key"],
                              "label": o["label"],
                              "feasible_device_ids": o["feasible_device_ids"],
                              "message": f"输出 {o['label']} 有就绪候选，但整组匹配时与其他输出/"
                                         f"其他单争夺同一台设备，无法一次占住整组"})
    stuck_outputs = []
    conflict_keys = {c["output_key"] for c in conflicts}
    for o in outputs:
        if o["blocking"] or o["output_key"] in conflict_keys:
            stuck_outputs.append({
                "output_id": o["id"], "output_key": o["output_key"], "label": o["label"],
                "package_digest": o["package_digest"], "blocking": o["blocking"],
                "candidate_blocking": [
                    {"device_id": c["device_id"], "code": c["code"], "name": c["name"],
                     "feasible": c["feasible"], "reasons": c["reasons"]}
                    for c in o["candidates"] if not c["feasible"]]})
    feasible = len(assignment) == len(outputs)
    return {"revision": rev, "feasible": feasible, "assignment": assignment,
            "outputs": outputs, "stuck_outputs": stuck_outputs, "conflicts": conflicts,
            "busy_devices": busy_devices}


def assignment_view(conn, aid):
    r = conn.execute(
        "SELECT a.*, d.code AS device_code, d.name AS device_name, d.kind AS device_kind, "
        "s.screening_no, s.status AS screening_status, s.abort_requested_at AS screening_abort_at, "
        "s.revision AS screening_revision, s.deliverable_id AS screening_deliverable_id, "
        "sh.sheet_no, sh.title AS sheet_title, sh.status AS sheet_status "
        "FROM screening_assignments a "
        "JOIN playback_devices d ON d.id=a.device_id "
        "JOIN screenings s ON s.id=a.screening_id "
        "JOIN show_sheets sh ON sh.id=s.sheet_id WHERE a.id=?", (aid,)).fetchone()
    if r is None:
        raise ApiError(404, f"分配/许可记录 {aid} 不存在")
    a = dict(r)
    if a["state"] in ("pending", "granted") and a["screening_status"] == "active":
        a["instruction"] = "start"
    elif a["state"] == "abort_pending_confirm":
        a["instruction"] = "abort"
    elif a["state"] == "abort_revoked":
        a["instruction"] = "revoked"
    else:
        a["instruction"] = "ended"
    return a


def show_permit_view(conn, permit_no):
    r = conn.execute("SELECT id FROM screening_assignments WHERE permit_no=?",
                     (permit_no,)).fetchone()
    if r is None:
        raise ApiError(404, f"许可编号不存在: {permit_no}")
    return assignment_view(conn, r["id"])


def screening_view(conn, scid):
    r = conn.execute("SELECT * FROM screenings WHERE id=?", (scid,)).fetchone()
    if r is None:
        raise ApiError(404, f"放映操作 {scid} 不存在")
    sc = dict(r)
    sc["assignments"] = [
        assignment_view(conn, a["id"]) for a in conn.execute(
            "SELECT id FROM screening_assignments WHERE screening_id=? ORDER BY seq", (scid,))]
    sc["open_count"] = sum(1 for a in sc["assignments"] if a["state"] in OPEN_ASSIGNMENT_STATES)
    return sc


def sheet_status_view(conn, sid):
    sheet = dict(_get_sheet(conn, sid))
    rev_row = conn.execute("SELECT * FROM show_revisions WHERE sheet_id=? AND revision=?",
                          (sid, sheet["current_revision"])).fetchone()
    alloc = compute_allocation(conn, sheet)
    sc = conn.execute("SELECT id FROM screenings WHERE sheet_id=? ORDER BY id DESC LIMIT 1",
                      (sid,)).fetchone()
    screening = screening_view(conn, sc["id"]) if sc else None
    assigned_by_output = {}
    if screening:
        for a in screening["assignments"]:
            assigned_by_output[a["output_id"]] = a
    for o in alloc["outputs"]:
        o["assigned"] = assigned_by_output.get(o["id"])
    deliv = conn.execute("SELECT id,status,system_version,reason FROM deliverables WHERE id=?",
                        (sheet["deliverable_id"],)).fetchone()
    return {
        "sheet": sheet,
        "revision": dict(rev_row) if rev_row else None,
        "deliverable": dict(deliv) if deliv else None,
        "allocation": {"revision": alloc["revision"], "feasible": alloc["feasible"],
                        "assignment": alloc["assignment"], "stuck_outputs": alloc["stuck_outputs"],
                        "conflicts": alloc["conflicts"], "busy_devices": alloc["busy_devices"]},
        "outputs": alloc["outputs"],
        "blocking_summary": {
            "ready_to_release": sheet["status"] == "draft" and alloc["feasible"],
            "stuck_output_count": len(alloc["stuck_outputs"]),
            "busy_device_count": len(alloc["busy_devices"])},
        "screening": screening,
    }


def show_list_sheets(conn):
    out = []
    for r in conn.execute("SELECT * FROM show_sheets ORDER BY id"):
        s = dict(r)
        sc = conn.execute("SELECT screening_no,status,created_at,released_at FROM screenings "
                          "WHERE sheet_id=? ORDER BY id DESC LIMIT 1", (s["id"],)).fetchone()
        s["latest_screening"] = dict(sc) if sc else None
        out.append(s)
    return out


def show_overview(conn):
    return {
        "devices": show_list_devices(conn),
        "sheets": show_list_sheets(conn),
        "active_screenings": [screening_view(conn, r["id"]) for r in conn.execute(
            "SELECT id FROM screenings WHERE status IN ('active','aborting') ORDER BY id")],
    }


def show_release(conn, sid):
    """放行当前修订：完整匹配才一次占住整组；已放行修订重试返回原安排。"""
    sheet_row = _get_sheet(conn, sid)
    sheet = dict(sheet_row)
    existing = conn.execute("SELECT * FROM screenings WHERE sheet_id=? ORDER BY id DESC LIMIT 1",
                            (sid,)).fetchone()
    if existing is not None and existing["revision"] == sheet["current_revision"] \
            and sheet["status"] in ("released", "aborting", "closed"):
        return {"idempotent": True, "released": True,
                "message": f"修订 v{sheet['current_revision']} 已放行，重试返回原安排",
                "sheet": sheet_status_view(conn, sid),
                "screening": screening_view(conn, existing["id"])}
    alloc = compute_allocation(conn, sheet)
    if not alloc["feasible"]:
        raise ShowControlError(409, {
            "error": "allocation_failed",
            "message": "整组分配未完成：没有任何设备被占用（无半组占用），可按 blocking 排查后重试",
            "sheet_id": sid, "sheet_no": sheet["sheet_no"],
            "revision": sheet["current_revision"], "released": False,
            "blocking": {"stuck_outputs": alloc["stuck_outputs"],
                         "conflicts": alloc["conflicts"],
                         "busy_devices": alloc["busy_devices"],
                         "outputs": [{"output_key": o["output_key"], "label": o["label"],
                                      "blocking": o["blocking"],
                                      "candidates": o["candidates"]}
                                     for o in alloc["outputs"]]}})
    ts = now_iso()
    n = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM screenings").fetchone()[0]
    screening_no = f"SC-{_show_ts_date()}-{n:04d}"
    rev_id = conn.execute("SELECT id FROM show_revisions WHERE sheet_id=? AND revision=?",
                          (sid, sheet["current_revision"])).fetchone()["id"]
    scid = conn.execute(
        "INSERT INTO screenings(screening_no,sheet_id,revision,revision_id,deliverable_id,"
        "status,created_at,released_at) VALUES(?,?,?,?,?,'active',?,?)",
        (screening_no, sid, sheet["current_revision"], rev_id, sheet["deliverable_id"], ts, ts)
    ).lastrowid
    out_by_id = {o["id"]: o for o in alloc["outputs"]}
    for seq, a in enumerate(alloc["assignment"], start=1):
        o = out_by_id[a["output_id"]]
        permit_no = f"{screening_no}-P{seq:02d}"
        conn.execute(
            "INSERT INTO screening_assignments(screening_id,output_id,output_key,output_label,"
            "package_digest,device_id,permit_no,seq,state) VALUES(?,?,?,?,?,?,?,?, 'pending')",
            (scid, a["output_id"], o["output_key"], o["label"], o["package_digest"],
             a["device_id"], permit_no, seq))
    conn.execute("UPDATE show_sheets SET status='released', released_at=? WHERE id=?", (ts, sid))
    conn.commit()
    return {"idempotent": False, "released": True,
            "message": f"已按修订 v{sheet['current_revision']} 一次占住整组 {len(alloc['assignment'])} 台设备",
            "sheet": sheet_status_view(conn, sid),
            "screening": screening_view(conn, scid)}


def _abort_brief_list(conn, scid):
    return [assignment_view(conn, a["id"]) for a in conn.execute(
        "SELECT id FROM screening_assignments WHERE screening_id=? ORDER BY seq", (scid,))]


def show_abort(conn, sid):
    sheet = _get_sheet(conn, sid)
    sc = conn.execute("SELECT * FROM screenings WHERE sheet_id=? ORDER BY id DESC LIMIT 1",
                     (sid,)).fetchone()
    if sc is None:
        raise ShowControlError(409, {"error": "not_released",
                                    "message": f"放映单 {sheet['sheet_no']} 尚未放行，没有可中止的放映",
                                    "sheet_id": sid})
    if sc["status"] == "completed":
        raise ShowControlError(409, {"error": "screening_already_completed",
                                     "message": "该放映已正常播完并收尾，无需中止",
                                     "screening_no": sc["screening_no"]})
    already = sc["status"] == "aborting"
    ts = now_iso()
    if sc["status"] == "active":
        conn.execute("UPDATE screenings SET status='aborting', abort_requested_at=? WHERE id=?",
                     (ts, sc["id"]))
        conn.execute("UPDATE show_sheets SET status='aborting', abort_requested_at=? WHERE id=?",
                     (ts, sid))
    released_immediately, awaiting = [], []
    for a in conn.execute(
            "SELECT * FROM screening_assignments WHERE screening_id=? ORDER BY seq", (sc["id"],)):
        a = dict(a)
        if a["state"] == "pending":
            # 许可从未发出：立即收回并释放设备
            conn.execute(
                "UPDATE screening_assignments SET state='abort_revoked', abort_requested_at=?, "
                "released_at=? WHERE id=?", (ts, ts, a["id"]))
            released_immediately.append(assignment_view(conn, a["id"]))
        elif a["state"] == "granted":
            # 许可可能已到达设备：转等待确认，设备仍占用
            conn.execute(
                "UPDATE screening_assignments SET state='abort_pending_confirm', "
                "abort_requested_at=? WHERE id=?", (ts, a["id"]))
            awaiting.append(assignment_view(conn, a["id"]))
        elif a["state"] == "abort_pending_confirm":
            awaiting.append(assignment_view(conn, a["id"]))
        # finished / abort_revoked 已解除，不动
    remaining = conn.execute(
        "SELECT COUNT(*) FROM screening_assignments WHERE screening_id=? AND state IN "
        "('pending','granted','abort_pending_confirm')", (sc["id"],)).fetchone()[0]
    screening_closed = False
    if remaining == 0:
        conn.execute("UPDATE screenings SET status='aborted', closed_at=? WHERE id=?",
                     (ts, sc["id"]))
        conn.execute("UPDATE show_sheets SET status='closed', closed_at=? WHERE id=?", (ts, sid))
        screening_closed = True
    conn.commit()
    return {"idempotent": already, "aborted": True,
            "abort_disposition": {
                "released_immediately": released_immediately,
                "awaiting_confirmation": awaiting,
                "screening_closed": screening_closed,
                "message": ("未发出的许可已立即收回、对应设备即刻可交给下一场；"
                            "已发出（可能到达）的许可等待设备确认结束后才释放")},
            "sheet": sheet_status_view(conn, sid),
            "screening": screening_view(conn, sc["id"])}


def show_device_finish(conn, did, d):
    dev = conn.execute("SELECT * FROM playback_devices WHERE id=?", (did,)).fetchone()
    if dev is None:
        raise ApiError(404, f"播放设备 {did} 不存在")
    permit_no = d.get("permit_no")
    if not permit_no:
        raise ApiError(400, "缺少 permit_no（按许可编号确认结束）")
    a = conn.execute("SELECT * FROM screening_assignments WHERE permit_no=?",
                     (permit_no,)).fetchone()
    if a is None:
        raise ApiError(404, f"许可编号不存在: {permit_no}")
    if a["device_id"] != did:
        raise ShowControlError(403, {"error": "permit_device_mismatch",
                                     "message": f"许可 {permit_no} 不属于设备 {dev['code']}",
                                     "permit_no": permit_no, "device_id": did,
                                     "assigned_device_id": a["device_id"]})
    sc = conn.execute("SELECT * FROM screenings WHERE id=?", (a["screening_id"],)).fetchone()
    outcome = d.get("outcome")
    if outcome is None:
        outcome = "aborted" if sc["abort_requested_at"] else "completed"
    if outcome not in ("completed", "aborted"):
        raise ApiError(400, "outcome 只能是 completed 或 aborted")
    if a["state"] in TERMINAL_ASSIGNMENT_STATES:
        # 重复/迟到结束：只回原操作状态，绝不触碰该设备的新分配
        return {"idempotent": True, "finished": True,
                "message": f"许可 {permit_no} 已是终态 {a['state']}，重复结束消息忽略",
                "assignment": assignment_view(conn, a["id"]),
                "screening": screening_view(conn, sc["id"]),
                "sheet": sheet_status_view(conn, sc["sheet_id"])}
    ts = now_iso()
    conn.execute(
        "UPDATE screening_assignments SET state='finished', finished_at=?, released_at=?, "
        "finish_outcome=?, finish_count=finish_count+1 WHERE id=?",
        (ts, ts, outcome, a["id"]))
    remaining = conn.execute(
        "SELECT COUNT(*) FROM screening_assignments WHERE screening_id=? AND state IN "
        "('pending','granted','abort_pending_confirm')", (sc["id"],)).fetchone()[0]
    screening_closed = False
    if remaining == 0:
        new_status = "aborted" if sc["abort_requested_at"] else "completed"
        conn.execute("UPDATE screenings SET status=?, closed_at=? WHERE id=?",
                     (new_status, ts, sc["id"]))
        conn.execute("UPDATE show_sheets SET status='closed', closed_at=? WHERE id=?",
                     (ts, sc["sheet_id"]))
        screening_closed = True
    conn.commit()
    return {"idempotent": False, "finished": True,
            "released_device": {"device_id": did, "code": dev["code"], "name": dev["name"],
                               "permit_no": permit_no},
            "screening_closed": screening_closed,
            "assignment": assignment_view(conn, a["id"]),
            "screening": screening_view(conn, sc["id"]),
            "sheet": sheet_status_view(conn, sc["sheet_id"])}


def show_device_poll(conn, did):
    """设备轮询：返回该设备当前唯一指令；重试始终拿到同一份许可（按 permit_no 去重）。"""
    dev = conn.execute("SELECT * FROM playback_devices WHERE id=?", (did,)).fetchone()
    if dev is None:
        raise ApiError(404, f"播放设备 {did} 不存在")
    ts = now_iso()
    occ = _open_occupation(conn, did)
    if occ is None:
        return {"device_id": did, "device_code": dev["code"], "action": "idle",
                "permit": None, "server_time": ts}
    a = conn.execute("SELECT * FROM screening_assignments WHERE id=?",
                     (occ["assignment_id"],)).fetchone()
    sc = conn.execute("SELECT status FROM screenings WHERE id=?", (a["screening_id"],)).fetchone()
    if a["state"] == "abort_pending_confirm" or \
            (a["state"] == "granted" and sc["status"] == "aborting"):
        # 中止指令：设备须停映并保证该许可今后不能启动，然后 POST finish
        return {"device_id": did, "device_code": dev["code"], "action": "abort",
                "permit": assignment_view(conn, a["id"]), "server_time": ts}
    if a["state"] == "pending":
        # 首次随轮询发出：标记 served —— 此后响应丢失也按“可能已到达”处理
        conn.execute(
            "UPDATE screening_assignments SET state='granted', served=1, served_at=?, "
            "poll_count=poll_count+1, last_poll_at=? WHERE id=?", (ts, ts, a["id"]))
    else:
        conn.execute("UPDATE screening_assignments SET poll_count=poll_count+1, "
                     "last_poll_at=? WHERE id=?", (ts, a["id"]))
    conn.commit()
    return {"device_id": did, "device_code": dev["code"], "action": "start",
            "permit": assignment_view(conn, a["id"]), "server_time": ts}


# ====================================================================
# 团体巡展联票 · 资助结算（出票 / 改退 / 核销 / 凭据与余额查询）
#
# 资金模型（金额全部为整数分）：
#   * 一笔资助 G 有初始额度 A、适用场次集合 S_G（放映单）、UTC 到期时刻 E_G。
#   * 每张票的结算由若干 ticket_settlement_lines 组成：多笔 grant 行 + 至多一条 self 行，
#     同一票各行金额之和 == 正票价。结算行 append-only；票被交回后行仍留痕。
#   * 一次改退受理时刻 now：now >= E_G 即已到期（到期时刻点本身算到期）。
#   * 办理时 G 可用于新票的额度：
#       未到期：r_G（本次交回旧票上 G 的占用额）+ b_G（G 当前未被任何票占用的余额）
#       已到期：仅 r_G（交回票上由 G 支付的金额在同一次改办内直接沿用）
#     且 G 只能付给场次 ∈ S_G 的新票。
#   * 同一笔 G 的新扣款先归因于 r_G，再归因于 b_G：
#       reused_returned = min(u_G, r_G)；used_balance = max(0, u_G - r_G)；
#       returned_to_grant = r_G - reused_returned（旧票资助没用完的部分退回原笔；
#       已到期的退回款此后不再可用，计入到期未用）。
#   * 现金差额：net = 新票自付款合计 - 交回旧票凭据记载的自付款合计；
#       net>0 为本次补收（不得超过 max_self_charge_cents 授权），net<0 为退还。
#   * 分配优化：先最大化资助总额；并列时按 (资助到期时刻, 资助编号字典序)、
#     再按新票行号升序排列扣款单元，逐单元取“实际扣款更大”的方案（基数编码 + 最小费用流）。
#   * 整次办理一个事务：任一旧票不合格 / 补收超授权 / 校验失败 -> 全部不写，
#     旧票、资助余额、自付款保持原状；biz_no 仅在成功提交后落库，失败可用同号重试。
# ====================================================================

class TicketError(Exception):
    """票务/结算的结构化业务错误（直接以给定 code/payload 返回 HTTP）。"""

    def __init__(self, code, payload):
        super().__init__(json.dumps(payload, ensure_ascii=False))
        self.code = code
        self.payload = payload


def ticket_error(http_code, error, message, **extra):
    payload = {"error": error, "message": message}
    payload.update(extra)
    raise TicketError(http_code, payload)


def ticket_parse_dt(value):
    """解析 UTC ISO8601；naive 时间按 UTC 处理；结尾 Z 兼容。"""
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def ticket_ts(dt=None):
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


def ticket_date(dt=None):
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%d")


def ticket_cents(value, field):
    """金额入参：必须是整数分（拒绝浮点/布尔/负数由调用方再判）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        # 兼容 "123" 之类的整数字符串；拒绝 12.5 这类小数（金额必须整数分）
        if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
            value = int(value.strip())
        else:
            ticket_error(400, "bad_amount", f"{field} 必须是整数分（integer cents）",
                         field=field, got=value)
    return int(value)


def ticket_canonical_hash(payload):
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def ticket_resolve_sheet(conn, sheet_id=None, sheet_no=None, field="sheet"):
    """按 id 或放映单号解析场次（沿用 show_sheets）。"""
    if sheet_id is not None:
        try:
            sid = int(sheet_id)
        except (TypeError, ValueError):
            ticket_error(400, "bad_sheet", f"{field} 的 sheet_id 必须是整数", got=sheet_id)
        row = conn.execute("SELECT * FROM show_sheets WHERE id=?", (sid,)).fetchone()
        if row is None:
            ticket_error(404, "sheet_not_found", f"放映单（场次）#{sid} 不存在", sheet_id=sid)
        return row
    if sheet_no is not None and str(sheet_no).strip():
        no = str(sheet_no).strip()
        row = conn.execute("SELECT * FROM show_sheets WHERE sheet_no=?", (no,)).fetchone()
        if row is None:
            ticket_error(404, "sheet_not_found", f"放映单（场次）单号不存在: {no}", sheet_no=no)
        return row
    ticket_error(400, "missing_sheet", f"{field} 缺少场次（sheet_id 或 sheet_no）")


def ticket_get_group(conn, gid):
    row = conn.execute("SELECT * FROM ticket_groups WHERE id=?", (int(gid),)).fetchone()
    if row is None:
        ticket_error(404, "group_not_found", f"团体 {gid} 不存在", group_id=gid)
    return row


def ticket_create_group(conn, d):
    name = str(d.get("name") or "").strip()
    if not name:
        ticket_error(400, "missing_name", "缺少团体 name")
    code = str(d.get("code") or "").strip()
    if not code:
        n = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM ticket_groups").fetchone()[0]
        code = f"GRP-{n:04d}"
    if conn.execute("SELECT 1 FROM ticket_groups WHERE code=?", (code,)).fetchone():
        ticket_error(409, "group_code_conflict", f"团体编号已存在: {code}", code=code)
    ts = ticket_ts()
    gid = conn.execute(
        "INSERT INTO ticket_groups(code,name,note,created_at) VALUES(?,?,?,?)",
        (code, name, d.get("note"), ts)).lastrowid
    conn.commit()
    return ticket_group_view(conn, gid)


def ticket_create_grant(conn, gid, d):
    group = ticket_get_group(conn, gid)
    amount = ticket_cents(d.get("amount_cents", d.get("initial_amount_cents")), "amount_cents")
    if amount < 0:
        ticket_error(400, "bad_amount", "资助初始金额不能为负", amount_cents=amount)
    expires_raw = d.get("expires_at")
    if not expires_raw:
        ticket_error(400, "missing_expires_at", "资助必须给出 UTC 到期时刻 expires_at")
    try:
        expires_dt = ticket_parse_dt(expires_raw)
    except (ValueError, TypeError):
        ticket_error(400, "bad_expires_at", "expires_at 必须是 ISO8601 UTC 时刻", got=expires_raw)
    sheet_refs = d.get("sheet_ids")
    sheet_nos = d.get("sheet_nos")
    if sheet_refs is None and sheet_nos is None:
        ticket_error(400, "missing_sheets", "资助必须指定至少一个适用场次 sheet_ids / sheet_nos")
    sheet_rows = []
    seen = set()
    for ref in (sheet_refs or []):
        row = ticket_resolve_sheet(conn, sheet_id=ref, field="grant.sheet_ids")
        if row["id"] not in seen:
            seen.add(row["id"]); sheet_rows.append(row)
    for no in (sheet_nos or []):
        row = ticket_resolve_sheet(conn, sheet_no=no, field="grant.sheet_nos")
        if row["id"] not in seen:
            seen.add(row["id"]); sheet_rows.append(row)
    if not sheet_rows:
        ticket_error(400, "missing_sheets", "资助至少适用一个场次")
    grant_no = str(d.get("grant_no") or "").strip()
    if not grant_no:
        n = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM ticket_grants").fetchone()[0]
        grant_no = f"ZZ-{ticket_date()}-{n:04d}"
    if conn.execute("SELECT 1 FROM ticket_grants WHERE grant_no=?", (grant_no,)).fetchone():
        ticket_error(409, "grant_no_conflict", f"资助编号已存在: {grant_no}", grant_no=grant_no)
    ts = ticket_ts()
    geid = conn.execute(
        "INSERT INTO ticket_grants(grant_no,group_id,amount_cents,expires_at,note,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (grant_no, group["id"], amount, expires_dt.isoformat(), d.get("note"), ts)).lastrowid
    conn.executemany(
        "INSERT INTO ticket_grant_sheets(grant_id,sheet_id) VALUES(?,?)",
        [(geid, s["id"]) for s in sheet_rows])
    conn.commit()
    return ticket_grant_view(conn, geid)


def ticket_grant_usage(conn, grant_id):
    """资助金额按票当前状态汇总（结算行 append-only；交回票的行计入 on_returned 留痕）。"""
    rows = conn.execute(
        "SELECT t.status AS st, COALESCE(SUM(l.amount_cents),0) AS amt "
        "FROM ticket_settlement_lines l JOIN tickets t ON t.id=l.ticket_id "
        "WHERE l.grant_id=? AND l.source_kind='grant' GROUP BY t.status", (grant_id,)).fetchall()
    by = {r["st"]: int(r["amt"]) for r in rows}
    return {"on_valid_cents": by.get("valid", 0),
            "on_checked_in_cents": by.get("checked_in", 0),
            "on_returned_cents": by.get("returned", 0),
            "live_cents": by.get("valid", 0) + by.get("checked_in", 0)}


def ticket_grant_view(conn, grant_id=None, grant_no=None, at=None):
    if grant_id is not None:
        g = conn.execute("SELECT * FROM ticket_grants WHERE id=?", (grant_id,)).fetchone()
    else:
        g = conn.execute("SELECT * FROM ticket_grants WHERE grant_no=?", (grant_no,)).fetchone()
    if g is None:
        ticket_error(404, "grant_not_found", f"资助不存在: {grant_id or grant_no}")
    g = dict(g)
    at_dt = at or datetime.now(timezone.utc)
    if at_dt.tzinfo is None:
        at_dt = at_dt.replace(tzinfo=timezone.utc)
    expires_dt = ticket_parse_dt(g["expires_at"])
    expired = at_dt >= expires_dt  # 到期时刻起即视为已到期（含相等）
    usage = ticket_grant_usage(conn, g["id"])
    amount = int(g["amount_cents"])
    # 桶恒等：initial = used_valid + used_checked_in + available + expired_unused
    if expired:
        available = 0
        expired_unused = amount - usage["live_cents"]
    else:
        available = amount - usage["live_cents"]
        expired_unused = 0
    sheets = [dict(r) for r in conn.execute(
        "SELECT s.id AS sheet_id, s.sheet_no, s.title, s.status AS sheet_status "
        "FROM ticket_grant_sheets gs JOIN show_sheets s ON s.id=gs.sheet_id "
        "WHERE gs.grant_id=? ORDER BY s.id", (g["id"],))]
    group = conn.execute("SELECT id,code,name FROM ticket_groups WHERE id=?",
                         (g["group_id"],)).fetchone()
    g.update({
        "group": dict(group) if group else None,
        "expires_at_utc": expires_dt.isoformat(),
        "expired": expired,
        "accepted_at_utc": at_dt.astimezone(timezone.utc).isoformat(),
        "used_on_valid_cents": usage["on_valid_cents"],
        "used_on_checked_in_cents": usage["on_checked_in_cents"],
        "used_on_returned_history_cents": usage["on_returned_cents"],
        "used_live_cents": usage["live_cents"],
        "available_cents": available,
        "expired_unused_cents": expired_unused,
        "applicable_sheets": sheets,
    })
    return g


def ticket_list_grants(conn, group_id=None):
    sql = "SELECT id FROM ticket_grants"
    params = ()
    if group_id is not None:
        sql += " WHERE group_id=?"
        params = (int(group_id),)
    sql += " ORDER BY id"
    return [ticket_grant_view(conn, r["id"]) for r in conn.execute(sql, params)]


def ticket_settlement_lines_view(conn, ticket_id):
    out = []
    for r in conn.execute(
            "SELECT l.*, g.grant_no FROM ticket_settlement_lines l "
            "LEFT JOIN ticket_grants g ON g.id=l.grant_id "
            "WHERE l.ticket_id=? ORDER BY l.id", (ticket_id,)):
        out.append({"source_kind": r["source_kind"],
                    "grant_id": r["grant_id"],
                    "grant_no": r["grant_no"],
                    "amount_cents": int(r["amount_cents"])})
    return out


def ticket_entry_state(status):
    return {"valid": "admissible", "checked_in": "checked_in",
            "returned": "returned"}.get(status, status)


def ticket_view(conn, ticket_id=None, ticket_no=None):
    if ticket_id is not None:
        t = conn.execute(
            "SELECT t.*, g.code AS group_code, g.name AS group_name, "
            "s.sheet_no, s.title AS sheet_title, "
            "cs.sheet_no AS checkin_sheet_no, "
            "o.biz_no AS issued_biz_no, ro.biz_no AS returned_biz_no "
            "FROM tickets t "
            "JOIN ticket_groups g ON g.id=t.group_id "
            "JOIN show_sheets s ON s.id=t.sheet_id "
            "LEFT JOIN show_sheets cs ON cs.id=t.checkin_sheet_id "
            "JOIN ticket_ops o ON o.id=t.issued_op_id "
            "LEFT JOIN ticket_ops ro ON ro.id=t.returned_op_id "
            "WHERE t.id=?", (ticket_id,)).fetchone()
    else:
        t = conn.execute(
            "SELECT t.*, g.code AS group_code, g.name AS group_name, "
            "s.sheet_no, s.title AS sheet_title, "
            "cs.sheet_no AS checkin_sheet_no, "
            "o.biz_no AS issued_biz_no, ro.biz_no AS returned_biz_no "
            "FROM tickets t "
            "JOIN ticket_groups g ON g.id=t.group_id "
            "JOIN show_sheets s ON s.id=t.sheet_id "
            "LEFT JOIN show_sheets cs ON cs.id=t.checkin_sheet_id "
            "JOIN ticket_ops o ON o.id=t.issued_op_id "
            "LEFT JOIN ticket_ops ro ON ro.id=t.returned_op_id "
            "WHERE t.ticket_no=?", (ticket_no,)).fetchone()
    if t is None:
        ticket_error(404, "ticket_not_found", f"票不存在: {ticket_id or ticket_no}")
    t = dict(t)
    lines = ticket_settlement_lines_view(conn, t["id"])
    grant_total = sum(l["amount_cents"] for l in lines if l["source_kind"] == "grant")
    self_cents = sum(l["amount_cents"] for l in lines if l["source_kind"] == "self")
    t["lines"] = lines
    t["grant_total_cents"] = grant_total
    t["self_cents"] = self_cents
    t["entry_state"] = ticket_entry_state(t["status"])
    t["admissible"] = t["status"] == "valid"
    return t


def ticket_list_tickets(conn, group_id=None, status=None, sheet_id=None):
    sql = "SELECT id FROM tickets WHERE 1=1"
    params = []
    if group_id is not None:
        sql += " AND group_id=?"; params.append(int(group_id))
    if status:
        sql += " AND status=?"; params.append(str(status))
    if sheet_id is not None:
        sql += " AND sheet_id=?"; params.append(int(sheet_id))
    sql += " ORDER BY id"
    return [ticket_view(conn, ticket_id=r["id"])
            for r in conn.execute(sql, params)]


def ticket_group_view(conn, gid):
    g = dict(ticket_get_group(conn, gid))
    g["grants"] = ticket_list_grants(conn, gid)
    g["tickets"] = ticket_list_tickets(conn, group_id=gid)
    g["finance_summary"] = {
        "grant_initial_cents": sum(x["amount_cents"] for x in g["grants"]),
        "grant_used_live_cents": sum(x["used_live_cents"] for x in g["grants"]),
        "grant_available_cents": sum(x["available_cents"] for x in g["grants"]),
        "grant_expired_unused_cents": sum(x["expired_unused_cents"] for x in g["grants"]),
        "ticket_count": len(g["tickets"]),
        "admissible_count": sum(1 for t in g["tickets"] if t["status"] == "valid"),
        "checked_in_count": sum(1 for t in g["tickets"] if t["status"] == "checked_in"),
        "returned_count": sum(1 for t in g["tickets"] if t["status"] == "returned"),
    }
    return g


# ------------------------------------------------------------ 分配优化
def _dinic_max_flow(n, edge_specs, s, t):
    """edge_specs: [(u, v, cap), ...]；返回最大流整数。"""
    graph = [[] for _ in range(n)]

    def add_edge(u, v, cap):
        graph[u].append([v, len(graph[v]), int(cap)])
        graph[v].append([u, len(graph[u]) - 1, 0])

    for u, v, cap in edge_specs:
        if cap > 0:
            add_edge(u, v, cap)
    total = 0
    INF = 10 ** 100
    while True:
        level = [-1] * n
        level[s] = 0
        q = deque([s])
        while q:
            u = q.popleft()
            for v, _rev, cap in graph[u]:
                if cap > 0 and level[v] < 0:
                    level[v] = level[u] + 1
                    q.append(v)
        if level[t] < 0:
            return total
        it = [0] * n

        def dfs(u, push):
            if u == t:
                return push
            while it[u] < len(graph[u]):
                e = graph[u][it[u]]
                v, rev, cap = e
                if cap > 0 and level[v] == level[u] + 1:
                    got = dfs(v, min(push, cap))
                    if got:
                        e[2] -= got
                        graph[v][rev][2] += got
                        return got
                it[u] += 1
            return 0

        while True:
            pushed = dfs(s, INF)
            if not pushed:
                break
            total += pushed


def _weighted_lexicographic_flow(cell_specs, grant_nodes, ticket_nodes, sink,
                                grant_caps, ticket_prices, u_max, priority_cells):
    """
    在二分网络上求“资助总额 == u_max”前提下的字典序最优扣款向量。
    priority_cells: 按比较顺序排列的 (cell_key, weight_i)，weight_i 为基数位权。
    用单一目标  Σ x_e*(BASE^E + w_i)  编码：
      主项 BASE^E * 总扣款 保证资助总额最大优先；
      低位 w_i = BASE^(E-1-i) 且每个 x_e < BASE，故次级目标正是规定的字典序。
    返回 {cell_key: 实际扣款}。
    """
    if u_max <= 0 or not priority_cells:
        return {key: 0 for key, _w in priority_cells}
    base = max(1, max(cap for _k, _meta, cap, _cost in cell_specs)) + 1
    e_count = len(priority_cells)
    primary = base ** e_count
    weight_by_key = {key: base ** (e_count - 1 - i)
                      for i, (key, _cap) in enumerate(priority_cells)}
    n = sink + 1
    graph = [[] for _ in range(n)]
    # 边表示为 [to, rev, cap, cost, key]；保留前向引用以回读流量
    forward = {}

    def add_edge(u, v, cap, cost, key=None):
        fwd = [v, len(graph[v]), int(cap), int(cost), key]
        rev = [u, len(graph[u]), 0, -int(cost), None]
        graph[u].append(fwd)
        graph[v].append(rev)
        if key is not None:
            forward[key] = (fwd, int(cap))

    source = 0
    for gid, gnode in grant_nodes.items():
        add_edge(source, gnode, grant_caps[gid], 0)
    for tid, tnode in ticket_nodes.items():
        add_edge(tnode, sink, ticket_prices[tid], 0)
    for key, meta, cap, _unused in cell_specs:
        gid, tid = meta
        cost = -(primary + weight_by_key[key])
        add_edge(grant_nodes[gid], ticket_nodes[tid], cap, cost, key)

    #  successive shortest path（SPFA，支持负费用）+ 瓶颈推送
    flow = 0
    while flow < u_max:
        dist = [None] * n
        inq = [False] * n
        prev_v = [-1] * n
        prev_e = [-1] * n
        dist[source] = 0
        q = deque([source])
        inq[source] = True
        while q:
            u = q.popleft()
            inq[u] = False
            for ei, e in enumerate(graph[u]):
                v, _rev, cap, cost, _key = e
                if cap > 0 and dist[u] is not None and (
                        dist[v] is None or dist[u] + cost < dist[v]):
                    dist[v] = dist[u] + cost
                    prev_v[v] = u
                    prev_e[v] = ei
                    if not inq[v]:
                        q.append(v)
                        inq[v] = True
        if dist[sink] is None:
            break
        add = u_max - flow
        v = sink
        while v != source:
            u = prev_v[v]
            e = graph[u][prev_e[v]]
            add = min(add, e[2])
            v = u
        v = sink
        while v != source:
            u = prev_v[v]
            ei = prev_e[v]
            e = graph[u][ei]
            e[2] -= add
            graph[v][e[1]][2] += add
            v = u
        flow += add
    result = {}
    for key, (fwd_edge, cap0) in forward.items():
        result[key] = cap0 - fwd_edge[2]
    return result


def ticket_allocate(grants, new_tickets):
    """
    纯规划（不落库）。
    grants: [{"grant_id", "grant_no", "expires_dt"(aware), "cap_cents",
              "sheet_ids": set(sheet_id)}]，顺序任意；
    new_tickets: [{"ticket_key"/index, "line_no", "sheet_id", "price_cents"}]，
                 顺序应为请求行顺序。
    返回 {"alloc": {(grant_id, ticket_index): amount}, "total_grant": U,
          "grant_order": [grant_id...], "cell_order": [(gid, ti)...]}
    同时给出每张票的自付款 self[ti] = price - 资助合计。
    """
    # 资助比较顺序：到期时刻升序 -> 资助编号字典序
    grant_order = sorted(grants, key=lambda g: (g["expires_dt"], g["grant_no"]))
    ticket_order = sorted(range(len(new_tickets)),
                         key=lambda i: (new_tickets[i]["line_no"], i))
    grant_nodes = {g["grant_id"]: 1 + i for i, g in enumerate(grant_order)}
    ticket_base = 1 + len(grant_order)
    ticket_nodes = {ti: ticket_base + j for j, ti in enumerate(ticket_order)}
    sink = ticket_base + len(new_tickets)
    n = sink + 1
    source = 0

    grant_caps = {g["grant_id"]: int(g["cap_cents"]) for g in grant_order}
    ticket_prices = {ti: int(new_tickets[ti]["price_cents"])
                     for ti in range(len(new_tickets))}

    cell_specs = []          # (key, (gid, ti), edge_cap, cost_placeholder)
    priority_cells = []      # (key, cap)  按字典序比较顺序
    edge_specs_maxflow = []
    for g in grant_order:
        gid = g["grant_id"]
        edge_specs_maxflow.append((source, grant_nodes[gid], grant_caps[gid]))
        for ti in ticket_order:
            t = new_tickets[ti]
            if t["sheet_id"] not in g["sheet_ids"]:
                continue  # 不合格场次：该扣款单元恒为 0，不进入比较序列
            cap = min(grant_caps[gid], ticket_prices[ti])
            if cap <= 0:
                continue
            key = (gid, ti)
            cell_specs.append((key, (gid, ti), cap, 0))
            priority_cells.append((key, cap))
            edge_specs_maxflow.append((grant_nodes[gid], ticket_nodes[ti], cap))
        # 票 -> 汇点
    for ti in range(len(new_tickets)):
        edge_specs_maxflow.append((ticket_nodes[ti], sink, ticket_prices[ti]))
    u_max = _dinic_max_flow(n, edge_specs_maxflow, source, sink)
    alloc = _weighted_lexicographic_flow(
        cell_specs, grant_nodes, ticket_nodes, sink,
        grant_caps, ticket_prices, u_max, priority_cells)
    # alloc 的 key 就是 (gid, ti)
    by_ticket = [0] * len(new_tickets)
    by_grant = {g["grant_id"]: 0 for g in grant_order}
    for (gid, ti), amt in alloc.items():
        amt = int(amt)
        if amt:
            by_ticket[ti] += amt
            by_grant[gid] += amt
    self_by_ticket = [new_tickets[i]["price_cents"] - by_ticket[i]
                      for i in range(len(new_tickets))]
    return {"alloc": {k: int(v) for k, v in alloc.items() if int(v) > 0},
            "total_grant": int(u_max),
            "grant_order": [g["grant_id"] for g in grant_order],
            "grant_order_rows": grant_order,
            "ticket_order": ticket_order,
            "grant_used": by_grant,
            "ticket_grant": by_ticket,
            "self_by_ticket": self_by_ticket}


# ------------------------------------------------------------ 办理（出票/改退）
def _load_returned_tickets(conn, group_id, d):
    """解析并严格校验交回旧票：存在、同团体、有效未核销、不重复。"""
    refs = []
    for no in (d.get("return_ticket_nos") or []):
        refs.append(("no", str(no)))
    for tid in (d.get("return_ticket_ids") or []):
        refs.append(("id", tid))
    tickets_out, seen = [], set()
    for kind, ref in refs:
        if kind == "no":
            t = conn.execute("SELECT * FROM tickets WHERE ticket_no=?", (ref,)).fetchone()
            if t is None:
                ticket_error(404, "ticket_not_found", f"交回票号不存在: {ref}",
                             ticket_no=ref)
            key = t["id"]
        else:
            try:
                tid = int(ref)
            except (TypeError, ValueError):
                ticket_error(400, "bad_ticket_ref", "return_ticket_ids 必须是整数", got=ref)
            t = conn.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
            if t is None:
                ticket_error(404, "ticket_not_found", f"交回票不存在: #{tid}", ticket_id=tid)
            key = t["id"]
        if key in seen:
            ticket_error(400, "duplicate_return_ticket",
                         f"同一张票在交回清单中重复: {t['ticket_no']}",
                         ticket_no=t["ticket_no"])
        seen.add(key)
        if t["group_id"] != group_id:
            ticket_error(409, "ticket_group_mismatch",
                         f"票 {t['ticket_no']} 属于其他团体，不能在本团体办理中交回",
                         ticket_no=t["ticket_no"], ticket_group_id=t["group_id"],
                         request_group_id=group_id)
        if t["status"] == "checked_in":
            ticket_error(409, "ticket_already_checked_in",
                         f"票 {t['ticket_no']} 已核销，结算保留原票，不能交回改退",
                         ticket_no=t["ticket_no"], status=t["status"])
        if t["status"] == "returned":
            ticket_error(409, "ticket_already_returned",
                         f"票 {t['ticket_no']} 已在先前办理中交回，失去入场资格，不能再次交回",
                         ticket_no=t["ticket_no"], status=t["status"])
        if t["status"] != "valid":
            ticket_error(409, "ticket_not_returnable",
                         f"票 {t['ticket_no']} 当前状态 {t['status']}，不可交回",
                         ticket_no=t["ticket_no"], status=t["status"])
        tickets_out.append(dict(t))
    return tickets_out


def ticket_operate(conn, d, now=None):
    """
    统一办理入口：只出新票=购买；只交回旧票=退款；两者都有=改办。
    成功返回 (voucher, replayed)；任何业务失败抛 TicketError 且不留下任何写入。
    """
    if not isinstance(d, dict):
        ticket_error(400, "bad_request", "请求体必须是 JSON 对象")
    biz_no = str(d.get("biz_no") or "").strip()
    if not biz_no:
        ticket_error(400, "missing_biz_no", "缺少业务号 biz_no（幂等键，由办理方生成）")
    if len(biz_no) > 128:
        ticket_error(400, "bad_biz_no", "biz_no 最长 128 字符")
    try:
        group_id = int(d.get("group_id"))
    except (TypeError, ValueError):
        ticket_error(400, "missing_group", "缺少整数 group_id")
    group = ticket_get_group(conn, group_id)
    accepted_dt = now or datetime.now(timezone.utc)
    if accepted_dt.tzinfo is None:
        accepted_dt = accepted_dt.replace(tzinfo=timezone.utc)
    accepted_dt = accepted_dt.astimezone(timezone.utc)
    accepted_at = accepted_dt.isoformat()

    request_hash = ticket_canonical_hash(d)
    existing = conn.execute("SELECT * FROM ticket_ops WHERE biz_no=?", (biz_no,)).fetchone()
    if existing is not None:
        if existing["request_hash"] != request_hash:
            ticket_error(409, "biz_no_content_conflict",
                         f"业务号 {biz_no} 已办成且请求内容不同：同号重送必须原样；"
                         "如需新办理请使用新业务号",
                         biz_no=biz_no,
                         stored_request_hash=existing["request_hash"],
                         request_hash=request_hash,
                         original_voucher=json.loads(existing["voucher_json"]))
        return json.loads(existing["voucher_json"]), True

    # ---- 解析新票行
    raw_new = d.get("new_tickets")
    if raw_new is None:
        raw_new = []
    if not isinstance(raw_new, list):
        ticket_error(400, "bad_new_tickets", "new_tickets 必须是数组")
    norm_new, seen_lines = [], set()
    for i, t in enumerate(raw_new):
        if not isinstance(t, dict):
            ticket_error(400, "bad_new_ticket", f"new_tickets[{i}] 必须是对象")
        line = ticket_cents(t.get("line_no"), f"new_tickets[{i}].line_no")
        if line <= 0:
            ticket_error(400, "bad_line_no", f"new_tickets[{i}].line_no 必须是正整数",
                         index=i, line_no=line)
        if line in seen_lines:
            ticket_error(400, "duplicate_line_no", f"新票行号重复: {line}", line_no=line)
        seen_lines.add(line)
        sheet = ticket_resolve_sheet(
            conn, sheet_id=t.get("sheet_id"), sheet_no=t.get("sheet_no"),
            field=f"new_tickets[{i}]")
        price = ticket_cents(t.get("face_price_cents", t.get("price_cents")),
                            f"new_tickets[{i}].face_price_cents")
        if price < 0:
            ticket_error(400, "bad_price", f"新票行 {line} 正票价不能为负", line_no=line)
        access = 1 if t.get("accessibility_required") else 0
        norm_new.append({"line_no": line, "sheet_id": sheet["id"],
                         "sheet_no": sheet["sheet_no"], "sheet_title": sheet["title"],
                         "price_cents": price, "accessibility_required": access})

    old_tickets = _load_returned_tickets(conn, group_id, d)
    if not norm_new and not old_tickets:
        ticket_error(400, "empty_operation",
                     "新票与交回旧票至少提供一项（只提交新票为购买，只交回旧票为退款）")
    max_self = ticket_cents(d.get("max_self_charge_cents", 0), "max_self_charge_cents")
    if max_self < 0:
        ticket_error(400, "bad_authorization", "max_self_charge_cents 不能为负",
                     max_self_charge_cents=max_self)

    kind = "purchase" if norm_new and not old_tickets else \
           "refund" if old_tickets and not norm_new else "change"

    # ---- 载入本团体全部资助及办理前占用
    grant_rows = conn.execute("SELECT * FROM ticket_grants WHERE group_id=? ORDER BY id",
                               (group_id,)).fetchall()
    returned_ids = [t["id"] for t in old_tickets]
    grants_plan = []
    grant_settlement_calc = []
    for gr in grant_rows:
        gr = dict(gr)
        exp_dt = ticket_parse_dt(gr["expires_at"])
        expired = accepted_dt >= exp_dt
        sheet_ids = {r["sheet_id"] for r in conn.execute(
            "SELECT sheet_id FROM ticket_grant_sheets WHERE grant_id=?", (gr["id"],))}
        usage = ticket_grant_usage(conn, gr["id"])
        live = usage["live_cents"]
        # 本次交回旧票上该资助的占用额 r_G（旧票结算行是既定凭据）
        if returned_ids:
            placeholders = ",".join("?" * len(returned_ids))
            r_g = int(conn.execute(
                f"SELECT COALESCE(SUM(l.amount_cents),0) FROM ticket_settlement_lines l "
                f"WHERE l.grant_id=? AND l.source_kind='grant' "
                f"AND l.ticket_id IN ({placeholders})",
                [gr["id"], *returned_ids]).fetchone()[0])
        else:
            r_g = 0
        balance_before = int(gr["amount_cents"]) - live  # 未被任何票占用的原可用余额
        cap = r_g + balance_before if not expired else r_g
        cap = max(cap, 0)
        grants_plan.append({"grant_id": gr["id"], "grant_no": gr["grant_no"],
                           "expires_dt": exp_dt, "expired": expired,
                           "amount_cents": int(gr["amount_cents"]),
                           "sheet_ids": sheet_ids, "cap_cents": cap})
        grant_settlement_calc.append({
            "grant_id": gr["id"], "grant_no": gr["grant_no"],
            "expires_at_utc": exp_dt.isoformat(), "expired_at_accept": expired,
            "initial_cents": int(gr["amount_cents"]),
            "old_held_cents": r_g, "balance_before_cents": balance_before,
            "cap_cents": cap})

    # ---- 最优分法
    plan = ticket_allocate(grants_plan, norm_new) if norm_new else \
        {"alloc": {}, "total_grant": 0, "grant_order": [], "grant_order_rows": grants_plan,
         "ticket_order": [], "grant_used": {g["grant_id"]: 0 for g in grants_plan},
         "ticket_grant": [0] * len(norm_new),
         "self_by_ticket": [0] * len(norm_new)}
    alloc = plan["alloc"]

    # ---- 现金差额（新票自付款 - 旧票凭据自付款）
    new_self_total = sum(plan["self_by_ticket"])
    old_self_total = 0
    old_grant_total = 0
    for t in old_tickets:
        lines = ticket_settlement_lines_view(conn, t["id"])
        old_self_total += sum(l["amount_cents"] for l in lines
                              if l["source_kind"] == "self")
        old_grant_total += sum(l["amount_cents"] for l in lines
                               if l["source_kind"] == "grant")
    net = new_self_total - old_self_total
    collect = net if net > 0 else 0
    refund = -net if net < 0 else 0
    if collect > max_self:
        ticket_error(409, "self_charge_exceeds_authorization",
                     f"本次应补收自付款 {collect} 分，超过授权上限 "
                     f"{max_self} 分；整次办理未生效，原票与资助余额保持原状",
                     biz_no=biz_no, required_collect_cents=collect,
                     max_self_charge_cents=max_self, net_cents=net,
                     new_self_cents=new_self_total,
                     returned_self_cents=old_self_total)

    # ================= 写入阶段（一个事务，一次提交） =================
    ts = ticket_ts(accepted_dt)
    try:
        op_id = conn.execute(
            "INSERT INTO ticket_ops(biz_no,group_id,kind,request_hash,request_json,"
            "voucher_json,accepted_at,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (biz_no, group_id, kind, request_hash,
             json.dumps(d, ensure_ascii=False), "{}", accepted_at, ts)).lastrowid

        new_voucher_tickets = []
        for ti, t in enumerate(norm_new):
            ticket_no = f"LP-{ticket_date(accepted_dt)}-{op_id:04d}-L{t['line_no']:02d}"
            tid = conn.execute(
                "INSERT INTO tickets(ticket_no,group_id,line_no,sheet_id,face_price_cents,"
                "accessibility_required,status,issued_op_id,created_at) "
                "VALUES(?,?,?,?,?,?,'valid',?,?)",
                (ticket_no, group_id, t["line_no"], t["sheet_id"], t["price_cents"],
                 t.get("accessibility_required", 0), op_id, ts)).lastrowid
            grant_lines = []
            for g in plan["grant_order_rows"]:
                amt = int(alloc.get((g["grant_id"], ti), 0))
                if amt > 0:
                    conn.execute(
                        "INSERT INTO ticket_settlement_lines(ticket_id,op_id,source_kind,"
                        "grant_id,amount_cents,created_at) VALUES(?,?, 'grant',?,?,?)",
                        (tid, op_id, g["grant_id"], amt, ts))
                    grant_lines.append({"source_kind": "grant",
                                        "grant_id": g["grant_id"],
                                        "grant_no": g["grant_no"],
                                        "amount_cents": amt})
            self_amt = int(plan["self_by_ticket"][ti])
            if self_amt > 0:
                conn.execute(
                    "INSERT INTO ticket_settlement_lines(ticket_id,op_id,source_kind,"
                    "grant_id,amount_cents,created_at) VALUES(?,?, 'self',NULL,?,?)",
                    (tid, op_id, self_amt, ts))
            all_lines = list(grant_lines)
            if self_amt > 0:
                all_lines.append({"source_kind": "self", "grant_id": None,
                                  "grant_no": None, "amount_cents": self_amt})
            new_voucher_tickets.append({
                "ticket_no": ticket_no, "ticket_id": tid,
                "line_no": t["line_no"],
                "sheet_id": t["sheet_id"], "sheet_no": t["sheet_no"],
                "sheet_title": t["sheet_title"],
                "face_price_cents": t["price_cents"],
                "settlement_lines": all_lines,
                "grant_lines": grant_lines,
                "grant_total_cents": sum(x["amount_cents"] for x in grant_lines),
                "self_cents": self_amt})

        returned_voucher_tickets = []
        for t in old_tickets:
            cur = conn.execute(
                "UPDATE tickets SET status='returned', returned_op_id=?, returned_at=? "
                "WHERE id=? AND status='valid'", (op_id, ts, t["id"]))
            if cur.rowcount != 1:
                # 并发/状态变化兜底：整次回滚
                raise sqlite3.IntegrityError(f"票 {t['ticket_no']} 状态已变化，交回失败")
            # 座位管理：交回即释放该票的预留（与票务办理同一事务；未启用场次为空操作）
            seating.release_ticket_seat_on_return(conn, t["id"], ts, request_no=biz_no)
            lines = ticket_settlement_lines_view(conn, t["id"])
            returned_voucher_tickets.append({
                "ticket_no": t["ticket_no"], "ticket_id": t["id"],
                "line_no": t["line_no"],
                "sheet_id": t["sheet_id"],
                "sheet_no": conn.execute("SELECT sheet_no FROM show_sheets WHERE id=?",
                                         (t["sheet_id"],)).fetchone()["sheet_no"],
                "sheet_title": conn.execute("SELECT title FROM show_sheets WHERE id=?",
                                            (t["sheet_id"],)).fetchone()["title"],
                "face_price_cents": int(t["face_price_cents"]),
                "settlement_lines": lines,
                "grant_lines": [l for l in lines if l["source_kind"] == "grant"],
                "grant_total_cents": sum(l["amount_cents"] for l in lines
                                         if l["source_kind"] == "grant"),
                "self_cents": sum(l["amount_cents"] for l in lines
                                  if l["source_kind"] == "self"),
                "returned_at": ts})

        # ---- 资助级结算：归因 + 归还 + 办理后余额（按受理时刻口径）
        grant_settlements = []
        for calc in grant_settlement_calc:
            gid = calc["grant_id"]
            u_g = int(plan["grant_used"].get(gid, 0))
            r_g = calc["old_held_cents"]
            reused_returned = min(u_g, r_g)
            used_balance = max(0, u_g - r_g)
            returned_to_grant = r_g - reused_returned
            # 办理后该资助仍压在有效/已核销票上的金额（含本次新票）
            post_usage = ticket_grant_usage(conn, gid)
            amount = calc["initial_cents"]
            if calc["expired_at_accept"]:
                post_available = 0
                post_expired_unused = amount - post_usage["live_cents"]
            else:
                post_available = amount - post_usage["live_cents"]
                post_expired_unused = 0
            grant_settlements.append({
                "grant_id": gid, "grant_no": calc["grant_no"],
                "expires_at_utc": calc["expires_at_utc"],
                "expired_at_accept": calc["expired_at_accept"],
                "initial_cents": amount,
                "old_held_cents": r_g,
                "balance_before_cents": calc["balance_before_cents"],
                "usable_cap_cents": calc["cap_cents"],
                "new_used_cents": u_g,
                "reused_returned_cents": reused_returned,
                "used_balance_cents": used_balance,
                "returned_to_grant_cents": returned_to_grant,
                "used_on_valid_after_cents": post_usage["on_valid_cents"],
                "used_on_checked_in_after_cents": post_usage["on_checked_in_cents"],
                "available_after_cents": post_available,
                "expired_unused_after_cents": post_expired_unused})

        voucher = {
            "biz_no": biz_no,
            "op_id": op_id,
            "kind": kind,
            "accepted_at_utc": accepted_at,
            "group": {"group_id": group["id"], "code": group["code"], "name": group["name"]},
            "cash_settlement": {
                "new_self_cents": new_self_total,
                "returned_self_cents": old_self_total,
                "net_cents": net,
                "collect_cents": collect,
                "refund_cents": refund,
                "max_self_charge_cents": max_self,
                "authorized": collect <= max_self,
                "currency": "CNY_CENTS",
                "summary": (f"本次应补收 {collect} 分" if collect
                            else f"本次应退还 {refund} 分" if refund
                            else "本次无现金差额（新票自付款与交回旧票自付款相抵）")},
            "totals": {
                "new_face_cents": sum(t["price_cents"] for t in norm_new),
                "new_grant_cents": int(plan["total_grant"]),
                "new_self_cents": new_self_total,
                "returned_face_cents": sum(int(t["face_price_cents"]) for t in old_tickets),
                "returned_grant_cents": old_grant_total,
                "returned_self_cents": old_self_total,
                "new_ticket_count": len(norm_new),
                "returned_ticket_count": len(old_tickets)},
            "new_tickets": new_voucher_tickets,
            "returned_tickets": returned_voucher_tickets,
            "grant_settlements": grant_settlements,
            "allocation_rule": "资助总额最大；并列按(到期时刻,资助编号)、新票行号升序逐扣款单元取多",
            "message": "整次办理已一起生效；本凭据由票务与财务共同核对，重送同 biz_no 返回本凭据",
        }
        conn.execute("UPDATE ticket_ops SET voucher_json=? WHERE id=?",
                     (json.dumps(voucher, ensure_ascii=False), op_id))
        conn.commit()
        return voucher, False
    except Exception:
        conn.rollback()
        raise


def ticket_checkin(conn, ticket_no, d):
    t = conn.execute("SELECT * FROM tickets WHERE ticket_no=?", (str(ticket_no),)).fetchone()
    if t is None:
        ticket_error(404, "ticket_not_found", f"票不存在: {ticket_no}")
    t = dict(t)
    sheet_ref = d.get("sheet_id", d.get("sheet_no"))
    if sheet_ref is not None and str(sheet_ref).strip() != "":
        sheet = ticket_resolve_sheet(conn, sheet_id=d.get("sheet_id"),
                                     sheet_no=d.get("sheet_no"), field="checkin")
        if sheet["id"] != t["sheet_id"]:
            ticket_error(409, "checkin_sheet_mismatch",
                         f"票 {t['ticket_no']} 的场次是 {t['sheet_id']}，"
                         f"核销登记场次为 {sheet['id']}（{sheet['sheet_no']}），票与场次不一致",
                         ticket_no=t["ticket_no"], ticket_sheet_id=t["sheet_id"],
                         checkin_sheet_id=sheet["id"],
                         ticket_sheet_no=conn.execute(
                             "SELECT sheet_no FROM show_sheets WHERE id=?",
                             (t["sheet_id"],)).fetchone()["sheet_no"],
                         checkin_sheet_no=sheet["sheet_no"])
    if t["status"] == "returned":
        ticket_error(409, "ticket_returned_no_entry",
                     f"票 {t['ticket_no']} 已交回改退，失去入场资格，不能核销",
                     ticket_no=t["ticket_no"], status=t["status"])
    if t["status"] == "checked_in":
        return {"idempotent": True, "checked_in": True,
                "message": f"票 {t['ticket_no']} 已核销，重复登记返回原核销状态",
                "ticket": ticket_view(conn, ticket_id=t["id"])}
    ts = ticket_ts()
    # 座位管理门禁：已启用场次必须有属于该票、需求匹配且开放的预留，成功才转实际占用。
    # 未启用场次返回 None，原核销流程与行为完全不变。
    seat_info = seating.seat_apply_checkin(conn, t, ts)
    conn.execute(
        "UPDATE tickets SET status='checked_in', checked_in_at=?, checkin_sheet_id=? "
        "WHERE id=?", (ts, t["sheet_id"], t["id"]))
    conn.commit()
    return {"idempotent": False, "checked_in": True,
            "message": f"票 {t['ticket_no']} 已按场次 "
                       f"{conn.execute('SELECT sheet_no FROM show_sheets WHERE id=?', (t['sheet_id'],)).fetchone()['sheet_no']} 核销",
            "seat": seat_info,
            "ticket": ticket_view(conn, ticket_id=t["id"])}


def ticket_get_op_voucher(conn, biz_no):
    row = conn.execute("SELECT * FROM ticket_ops WHERE biz_no=?", (str(biz_no),)).fetchone()
    if row is None:
        ticket_error(404, "op_not_found", f"业务号不存在（可能办理失败未留痕，可重试）: {biz_no}",
                     biz_no=biz_no)
    return {"biz_no": row["biz_no"], "op_id": row["id"], "kind": row["kind"],
            "group_id": row["group_id"], "accepted_at_utc": row["accepted_at"],
            "created_at": row["created_at"],
            "request": json.loads(row["request_json"]),
            "voucher": json.loads(row["voucher_json"])}


# ---------------------------------------------------------------- HTTP 层
class Handler(BaseHTTPRequestHandler):
    server_version = "TheaterEdit/1.0"

    def log_message(self, fmt, *args):
        pass  # 演示脚本自行打印；保持服务端安静

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length", 0))
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as e:
            raise ApiError(400, f"JSON 解析失败: {e}")
        if not isinstance(data, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        return data

    def do_GET(self):
        try:
            self.route("GET")
        except ApiError as e:
            self._send(e.code, {"error": e.msg})
        except Exception as e:  # noqa: BLE001
            self._send(500, {"error": f"服务器内部错误: {e}"})

    def do_POST(self):
        try:
            with WRITE_LOCK:
                self.route("POST")
        except ApiError as e:
            self._send(e.code, {"error": e.msg})
        except Exception as e:  # noqa: BLE001
            self._send(500, {"error": f"服务器内部错误: {e}"})

    def route(self, method):
        u = urlparse(self.path)
        path, qs = u.path, parse_qs(u.query)
        conn = connect()
        try:
            if self.route_seat(method, path, conn):
                return
            if self.route_ticket(method, path, conn):
                return
            if self.route_show(method, path, conn):
                return
            if method == "GET" and path == "/":
                return self.index()
            if method == "GET" and path == "/api/health":
                return self._send(200, {"ok": True, "version": get_version(conn)})
            if method == "GET" and path == "/api/cameras":
                return self.list_cameras(conn)
            if method == "GET" and path == "/api/conflicts":
                return self.list_conflicts(conn)
            if method == "GET" and path == "/api/signoffs":
                return self._send(200, [dict(r) for r in conn.execute(
                    "SELECT * FROM signoffs ORDER BY id")])
            if method == "GET" and path == "/api/deliverables":
                return self._send(200, [dict(r) for r in conn.execute(
                    "SELECT * FROM deliverables ORDER BY id")])
            m = re.fullmatch(r"/api/deliverables/(\d+)/table", path)
            if method == "GET" and m:
                return self.deliverable_table(conn, int(m.group(1)))
            if method == "GET" and path == "/api/anchors/as-of":
                return self.anchors_as_of(conn, qs)
            if method == "GET" and path == "/api/spans":
                return self._send(200, [self.span_view(conn, dict(r))
                                        for r in conn.execute("SELECT * FROM spans ORDER BY id")])

            if method == "POST":
                return self.post_routes(conn, path)
            raise ApiError(404, f"无此路由: {method} {path}")
        finally:
            conn.close()

    # ------------------------------------------------------------ 团体联票路由
    TICKET_PREFIXES = ("/api/ticket-groups", "/api/tickets", "/api/grants",
                       "/api/ticket-ops")

    def route_ticket(self, method, path, conn):
        if not any(path == p or path.startswith(p + "/") for p in self.TICKET_PREFIXES):
            return False
        try:
            self._ticket_dispatch(method, path, conn)
        except TicketError as e:
            self._send(e.code, e.payload)
        except seating.SeatError as e:
            # 核销入口内嵌的座位门禁（已启用场次缺预留/座位封闭/需求不符等）
            self._send(e.code, e.payload)
        return True

    def _ticket_dispatch(self, method, path, conn):
        # 统一办理：出票 / 改退（POST，随 do_POST 的 WRITE_LOCK 串行化）
        if method == "POST" and path == "/api/tickets/operate":
            voucher, replayed = ticket_operate(conn, self._body())
            return self._send(200 if replayed else 201,
                              {**voucher, "idempotent": replayed})
        # 团体
        if method == "POST" and path == "/api/ticket-groups":
            return self._send(201, ticket_create_group(conn, self._body()))
        if method == "GET" and path == "/api/ticket-groups":
            rows = [ticket_group_view(conn, r["id"])
                    for r in conn.execute("SELECT id FROM ticket_groups ORDER BY id")]
            return self._send(200, rows)
        m = re.fullmatch(r"/api/ticket-groups/(\d+)", path)
        if method == "GET" and m:
            return self._send(200, ticket_group_view(conn, int(m.group(1))))
        m = re.fullmatch(r"/api/ticket-groups/(\d+)/grants", path)
        if method == "POST" and m:
            return self._send(201, ticket_create_grant(conn, int(m.group(1)), self._body()))
        # 资助
        if method == "GET" and path == "/api/grants":
            qs = parse_qs(urlparse(self.path).query)
            gid = qs["group_id"][0] if "group_id" in qs else None
            return self._send(200, ticket_list_grants(conn, gid))
        m = re.fullmatch(r"/api/grants/([A-Za-z0-9._\-]+)", path)
        if method == "GET" and m:
            return self._send(200, ticket_grant_view(conn, grant_no=m.group(1)))
        # 业务凭据
        m = re.fullmatch(r"/api/ticket-ops/([A-Za-z0-9._\-]+)", path)
        if method == "GET" and m:
            return self._send(200, ticket_get_op_voucher(conn, m.group(1)))
        # 票清单 / 单票 / 核销
        if method == "GET" and path == "/api/tickets":
            qs = parse_qs(urlparse(self.path).query)
            gid = qs["group_id"][0] if "group_id" in qs else None
            status = qs["status"][0] if "status" in qs else None
            sheet_id = qs["sheet_id"][0] if "sheet_id" in qs else None
            return self._send(200, ticket_list_tickets(
                conn, group_id=gid, status=status, sheet_id=sheet_id))
        m = re.fullmatch(r"/api/tickets/([A-Za-z0-9._\-]+)/(checkin|check-in|verify|entry)", path)
        if method == "POST" and m:
            return self._send(200, ticket_checkin(conn, m.group(1), self._body()))
        m = re.fullmatch(r"/api/tickets/([A-Za-z0-9._\-]+)", path)
        if method == "GET" and m:
            return self._send(200, ticket_view(conn, ticket_no=m.group(1)))
        raise ApiError(404, f"无此团体票务路由: {method} {path}")

    # ------------------------------------------------------------ 现场换座路由
    def route_seat(self, method, path, conn):
        # 兼容 /api/seating 前缀别名（规范前缀为 /api/seats）
        if path == "/api/seating" or path.startswith("/api/seating/"):
            path = "/api/seats" + path[len("/api/seating"):]
        if path != "/api/seats" and not path.startswith("/api/seats/"):
            return False
        try:
            self._seat_dispatch(method, path, conn)
        except seating.SeatError as e:
            self._send(e.code, e.payload)
        return True

    def _seat_dispatch(self, method, path, conn):
        qs = parse_qs(urlparse(self.path).query)

        def q(name):
            return qs[name][0] if name in qs else None

        # ---- 查询：查座 / 进展 / 计划 / 指令 / 请求回执 / 票座
        if method == "GET":
            m = re.fullmatch(r"/api/seats/sheets/(\d+)/progress", path)
            if m:
                return self._send(200, seating.seat_progress_view(conn, int(m.group(1))))
            m = re.fullmatch(r"/api/seats/sheets/(\d+)/plans", path)
            if m:
                return self._send(200, seating.seat_list_plans(conn, int(m.group(1))))
            m = re.fullmatch(r"/api/seats/sheets/(\d+)/seats", path)
            if m:
                view = seating.seat_sheet_view(conn, int(m.group(1)))
                positions = view["positions"]
                kind, acc, closed, avail = q("kind"), q("accessibility"), q("closed"), q("available")
                if kind:
                    positions = [p for p in positions if p["kind"] == kind]
                if acc:
                    positions = [p for p in positions if p["accessibility"] == acc]
                if closed is not None:
                    want = closed in ("1", "true", "yes")
                    positions = [p for p in positions if p["closed"] == want]
                if avail is not None:
                    want = avail in ("1", "true", "yes")
                    positions = [p for p in positions if p["available_for_new_arrangement"] == want]
                return self._send(200, {"sheet_id": view["sheet_id"], "positions": positions,
                                         "summary": view["summary"]})
            m = re.fullmatch(r"/api/seats/sheets/(\d+)", path)
            if m:
                return self._send(200, seating.seat_sheet_view(conn, int(m.group(1))))
            m = re.fullmatch(r"/api/seats/plans/([A-Za-z0-9._\-]+)", path)
            if m:
                return self._send(200, seating.seat_plan_view_by_no(conn, m.group(1)))
            m = re.fullmatch(r"/api/seats/moves/([A-Za-z0-9._\-]+)", path)
            if m:
                return self._send(200, seating.seat_move_view_by_no(conn, m.group(1)))
            m = re.fullmatch(r"/api/seats/requests/([A-Za-z0-9._\-]+)", path)
            if m:
                return self._send(200, seating.get_request_result(conn, m.group(1)))
            m = re.fullmatch(r"/api/seats/tickets/([A-Za-z0-9._\-]+)", path)
            if m:
                return self._send(200, seating.ticket_seat_view(conn, ticket_no=m.group(1)))
            if path in ("/api/seats", "/api/seats/"):
                return self._send(200, {"service": "community-theater-live-seating",
                                        "endpoints": [
                                            "POST /api/seats/sheets/{sid}/enable",
                                            "POST /api/seats/sheets/{sid}/positions",
                                            "POST /api/seats/sheets/{sid}/closures",
                                            "POST /api/seats/sheets/{sid}/reservations",
                                            "POST /api/seats/sheets/{sid}/plans",
                                            "POST /api/seats/moves/{move_no}/confirm",
                                            "GET  /api/seats/sheets/{sid}",
                                            "GET  /api/seats/sheets/{sid}/seats",
                                            "GET  /api/seats/sheets/{sid}/progress",
                                            "GET  /api/seats/sheets/{sid}/plans",
                                            "GET  /api/seats/plans/{plan_no}",
                                            "GET  /api/seats/moves/{move_no}",
                                            "GET  /api/seats/requests/{request_no}",
                                            "GET  /api/seats/tickets/{ticket_no}"]})
            raise ApiError(404, f"无此座位路由: GET {path}")

        # ---- 写入（随 do_POST 的 WRITE_LOCK 串行化 + 单 SQLite 事务）
        m = re.fullmatch(r"/api/seats/sheets/(\d+)/enable", path)
        if method == "POST" and m:
            res = seating.seat_enable(conn, int(m.group(1)), self._body())
            return self._send(200 if res.get("idempotent") else 201, res)
        m = re.fullmatch(r"/api/seats/sheets/(\d+)/positions", path)
        if method == "POST" and m:
            res = seating.seat_add_positions(conn, int(m.group(1)), self._body())
            return self._send(200 if res.get("idempotent") else 201, res)
        m = re.fullmatch(r"/api/seats/sheets/(\d+)/closures", path)
        if method == "POST" and m:
            res = seating.seat_close(conn, int(m.group(1)), self._body())
            return self._send(200 if res.get("idempotent") else 201, res)
        m = re.fullmatch(r"/api/seats/sheets/(\d+)/reservations", path)
        if method == "POST" and m:
            res = seating.seat_assign(conn, int(m.group(1)), self._body())
            return self._send(200 if res.get("idempotent") else 201, res)
        m = re.fullmatch(r"/api/seats/sheets/(\d+)/plans", path)
        if method == "POST" and m:
            res = seating.submit_plan(conn, int(m.group(1)), self._body())
            return self._send(200 if res.get("idempotent") else 201, res)
        m = re.fullmatch(r"/api/seats/moves/([A-Za-z0-9._\-]+)/confirm", path)
        if method == "POST" and m:
            res = seating.confirm_move(conn, m.group(1), self._body())
            return self._send(200, res)
        raise ApiError(404, f"无此座位路由: {method} {path}")

    # ------------------------------------------------------------ 放映控制路由
    def _show_normalize(self, path):
        """把 /api/show/... 规范路径与一组扁平别名归一为内部 rest 路径。"""
        if path == "/api/show" or path.startswith("/api/show/"):
            return path[len("/api/show"):] or "/"
        if path == "/api/sheets" or path.startswith("/api/sheets/"):
            return "/sheets" + path[len("/api/sheets"):]
        if path == "/api/playback-devices" or path.startswith("/api/playback-devices/"):
            return "/devices" + path[len("/api/playback-devices"):]
        if path == "/api/devices" or path.startswith("/api/devices/"):
            return "/devices" + path[len("/api/devices"):]
        if path.startswith("/api/permits/"):
            return "/permits" + path[len("/api/permits"):]
        return None

    def route_show(self, method, path, conn):
        rest = self._show_normalize(path)
        if rest is None:
            return False
        try:
            self._show_dispatch(method, rest, conn)
        except ShowControlError as e:
            self._send(e.code, e.payload)
        return True

    def _show_dispatch(self, method, rest, conn):
        m = re.fullmatch(r"/devices/(\d+)/(poll|next-permit|permit-poll)", rest)
        if method == "GET" and m:
            # 轮询会把许可标记为“已发出”并提交；与中止/放行共用 WRITE_LOCK 串行化，
            # 保证“先发出还是先中止”的判定严格且与响应发送顺序一致。
            with WRITE_LOCK:
                view = show_device_poll(conn, int(m.group(1)))
                self._send(200, view)
            return
        m = re.fullmatch(r"/devices/(\d+)", rest)
        if method == "GET" and m:
            return self._send(200, show_device_view(conn, int(m.group(1))))
        m = re.fullmatch(r"/devices/(\d+)/(readiness|ready|report-ready)", rest)
        if method == "POST" and m:
            return self._send(200, show_report_readiness(conn, int(m.group(1)), self._body()))
        m = re.fullmatch(r"/devices/(\d+)/(finish|end|confirm-end|ack)", rest)
        if method == "POST" and m:
            return self._send(200, show_device_finish(conn, int(m.group(1)), self._body()))
        m = re.fullmatch(r"/sheets/(\d+)/(status|state|view)", rest)
        if method == "GET" and m:
            return self._send(200, sheet_status_view(conn, int(m.group(1))))
        m = re.fullmatch(r"/sheets/(\d+)/(revisions|revision)", rest)
        if method == "POST" and m:
            return self._send(201, show_add_revision(conn, int(m.group(1)), self._body()))
        m = re.fullmatch(r"/sheets/(\d+)/(release|go|dispatch)", rest)
        if method == "POST" and m:
            res = show_release(conn, int(m.group(1)))
            return self._send(201 if not res.get("idempotent") else 200, res)
        m = re.fullmatch(r"/sheets/(\d+)/(abort|cancel|stop)", rest)
        if method == "POST" and m:
            return self._send(200, show_abort(conn, int(m.group(1))))
        m = re.fullmatch(r"/sheets/(\d+)", rest)
        if method == "GET" and m:
            return self._send(200, sheet_status_view(conn, int(m.group(1))))
        m = re.fullmatch(r"/permits/([A-Za-z0-9._-]+)", rest)
        if method == "GET" and m:
            return self._send(200, show_permit_view(conn, m.group(1)))
        if method == "GET" and rest in ("/overview", "/status", "/"):
            return self._send(200, show_overview(conn))
        if method == "GET" and rest == "/devices":
            return self._send(200, show_list_devices(conn))
        if method == "POST" and rest == "/devices":
            return self._send(201, show_create_device(conn, self._body()))
        if method == "GET" and rest == "/sheets":
            return self._send(200, show_list_sheets(conn))
        if method == "POST" and rest == "/sheets":
            return self._send(201, show_create_sheet(conn, self._body()))
        raise ApiError(404, f"无此放映控制路由: {method} {rest}")

    def index(self):
        html = ("<html><head><meta charset='utf-8'><title>巡展剪辑后端</title></head>"
                "<body><h2>社区剧院巡展多机位剪辑 HTTP 后端</h2>"
                "<p>纯 Python 标准库 + SQLite，无媒体解码。见 README.md 接口清单。</p>"
                "<pre>GET /api/health · /api/cameras · /api/spans · /api/conflicts · "
                "/api/signoffs · /api/deliverables · /api/deliverables/{id}/table · "
                "/api/anchors/as-of?version=N\n"
                "POST /api/persons · /api/authorizations · /api/cameras · /api/records · "
                "/api/proofs · /api/actions · /api/spans · /api/cut-points · "
                "/api/visibility · /api/obscurations · /api/obscurations/{id}/deactivate · "
                "/api/signoffs · /api/solve · /api/validate-plan\n"
                "放映控制（/api/show，扁平别名 /api/sheets、/api/playback-devices、/api/permits）：\n"
                "POST /api/show/devices · GET /api/show/devices · GET /api/show/overview\n"
                "POST /api/show/sheets · GET /api/show/sheets · GET /api/show/sheets/{id} "
                "· GET /api/show/sheets/{id}/status\n"
                "POST /api/show/sheets/{id}/revisions · POST /api/show/sheets/{id}/release "
                "· POST /api/show/sheets/{id}/abort\n"
                "POST /api/show/devices/{id}/readiness · GET /api/show/devices/{id}/poll "
                "· POST /api/show/devices/{id}/finish · GET /api/show/permits/{permit_no}\n"
                "团体联票与资助结算（/api/ticket-groups、/api/grants、/api/tickets、"
                "/api/ticket-ops）：\n"
                "POST /api/ticket-groups · GET /api/ticket-groups · "
                "GET /api/ticket-groups/{id} · POST /api/ticket-groups/{id}/grants\n"
                "GET /api/grants[?group_id=] · GET /api/grants/{grant_no}\n"
                "POST /api/tickets/operate（biz_no 幂等；new_tickets / return_ticket_nos / "
                "max_self_charge_cents）\n"
                "GET /api/tickets[?group_id=&status=&sheet_id=] · GET /api/tickets/{ticket_no} "
                "· POST /api/tickets/{ticket_no}/checkin\n"
                "GET /api/ticket-ops/{biz_no}（最初结算凭据）\n"
                "现场换座（/api/seats；按放映单启用，详见 README「现场换座」节）：\n"
                "POST /api/seats/sheets/{sid}/enable（positions + initial_occupancies 一次登记）"
                "· POST .../positions · POST .../closures（封座独立事实）\n"
                "POST .../reservations（有效票分配/改派常设位）· POST .../plans（整组目标派发，"
                "返回稳定 move_no 指令序列）· POST /api/seats/moves/{move_no}/confirm"
                "（outcome=arrived|cancelled，request_no 幂等）\n"
                "GET /api/seats/sheets/{sid}（查座：持有/封座/指令锁）· "
                "GET .../seats?kind=&accessibility=&closed=&available= · GET .../progress（进展/障碍/完成判定）\n"
                "GET .../plans · GET /api/seats/plans/{plan_no} · GET /api/seats/moves/{move_no} "
                "· GET /api/seats/requests/{request_no}（取回同一次派发/确认）· "
                "GET /api/seats/tickets/{ticket_no}\n"
                "现场换座端到端示例：python3 -I demo_seats.py（113 项真实 HTTP 断言，含重启/并发）"
                "</pre></body></html>")
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------ GET 视图
    def list_cameras(self, conn):
        out = []
        for c in conn.execute("SELECT * FROM cameras ORDER BY id"):
            c = dict(c)
            good, detail = compatible_offsets(conn, c["id"])
            c["compatible_offsets"] = good
            c["offset_reject_detail"] = {str(k): v for k, v in detail.items() if v}
            c["effective_proofs"] = effective_proofs(conn, c["id"])
            out.append(c)
        self._send(200, out)

    def list_conflicts(self, conn):
        conflicts = [dict(r) for r in conn.execute(
            "SELECT * FROM proofs WHERE active=0 OR superseded=1 ORDER BY id")]
        suspended = [dict(r) for r in conn.execute(
            "SELECT * FROM cameras WHERE active=0 OR suspended=1")]
        self._send(200, {"suspended_cameras": suspended, "proof_records": conflicts})

    def span_view(self, conn, span):
        span["cut_points"] = [r["at_frame"] for r in conn.execute(
            "SELECT at_frame FROM cut_points WHERE span_id=? ORDER BY at_frame", (span["id"],))]
        res = solve_span(conn, span)
        span["solution"] = res
        return span

    def deliverable_table(self, conn, did):
        d = conn.execute("SELECT * FROM deliverables WHERE id=?", (did,)).fetchone()
        if d is None:
            raise ApiError(404, f"交片记录 {did} 不存在")
        segs = []
        for r in conn.execute(
                "SELECT * FROM deliverable_segments WHERE deliverable_id=? ORDER BY id", (did,)):
            r = dict(r)
            if r["camera_id"]:
                cam = conn.execute("SELECT name FROM cameras WHERE id=?",
                                   (r["camera_id"],)).fetchone()
                r["camera_name"] = cam["name"] if cam else None
                r["masks"] = json.loads(r["masks_json"]) if r["masks_json"] else []
                # 公开取用：按最新露脸授权重新评估
                rm = required_masks(conn, r["camera_id"], r["public_start"], r["public_end"])
                r["public_latest_check"] = {
                    "required_masks_now": rm["mask_ids"],
                    "unauthorized_visible_now": rm["uncovered"],
                    "action_blocked_now": rm["blocks"],
                    "compliant_with_latest_authorization":
                        not rm["uncovered"] and not rm["blocks"]}
            if r["upper_conflict"]:
                r["upper_conflict"] = json.loads(r["upper_conflict"])
            if r["blocked_reason"]:
                r["blocked_reason"] = json.loads(r["blocked_reason"])
            segs.append(r)
        snaps = [dict(r) for r in conn.execute(
            "SELECT * FROM deliverable_anchor_snapshot WHERE deliverable_id=? ORDER BY id", (did,))]
        self._send(200, {"deliverable": dict(d), "segments": segs,
                         "anchor_snapshot_at_delivery": snaps})

    def anchors_as_of(self, conn, qs):
        if "version" not in qs or "camera_id" not in qs:
            raise ApiError(400, "需要 version 与 camera_id 查询参数")
        ver = int(qs["version"][0])
        cam = int(qs["camera_id"][0])
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM proofs WHERE camera_id=? AND version<=? ORDER BY id", (cam, ver))]
        self._send(200, {"version": ver, "camera_id": cam, "proofs": rows,
                         "effective_then": [r for r in rows
                                            if r["active"] and not r["superseded"]]})

    # ------------------------------------------------------------ POST 路由
    def post_routes(self, conn, path):
        m = re.fullmatch(r"/api/obscurations/(\d+)/deactivate", path)
        if m:
            return self.deactivate_obscuration(conn, int(m.group(1)))
        table = {
            "/api/persons": self.create_person,
            "/api/authorizations": self.create_authorization,
            "/api/cameras": self.create_camera,
            "/api/records": self.create_record,
            "/api/proofs": self.create_proof,
            "/api/actions": self.create_action,
            "/api/spans": self.create_span,
            "/api/cut-points": self.create_cut_point,
            "/api/visibility": self.create_visibility,
            "/api/obscurations": self.create_obscuration,
            "/api/signoffs": self.create_signoff,
            "/api/solve": self.solve,
            "/api/validate-plan": self.validate_plan,
        }
        if path not in table:
            raise ApiError(404, f"无此路由: POST {path}")
        table[path](conn)

    def create_person(self, conn):
        d = self._body()
        self.require(d, "name")
        ver = bump_version(conn)
        cur = conn.execute(
            "INSERT INTO persons(name, face_authorized, version, changed_at) VALUES(?,?,?,?)",
            (d["name"], 1 if d.get("face_authorized", True) else 0, ver, now_iso()))
        pid = cur.lastrowid
        conn.execute("INSERT INTO authorization_history(person_id, authorized, version, changed_at)"
                     " VALUES(?,?,?,?)",
                     (pid, 1 if d.get("face_authorized", True) else 0, ver, now_iso()))
        conn.commit()
        self._send(201, {"id": pid, "version": ver})

    def create_authorization(self, conn):
        d = self._body()
        self.require(d, "person_id", "authorized")
        if not conn.execute("SELECT 1 FROM persons WHERE id=?", (d["person_id"],)).fetchone():
            raise ApiError(404, "人员不存在")
        ver = bump_version(conn)
        conn.execute("UPDATE persons SET face_authorized=?, version=?, changed_at=? WHERE id=?",
                     (1 if d["authorized"] else 0, ver, now_iso(), d["person_id"]))
        conn.execute("INSERT INTO authorization_history(person_id, authorized, version, changed_at,"
                     " reason) VALUES(?,?,?,?,?)",
                     (d["person_id"], 1 if d["authorized"] else 0, ver, now_iso(),
                      d.get("reason")))
        conn.commit()
        self._send(201, {"person_id": d["person_id"], "authorized": bool(d["authorized"]),
                         "version": ver,
                         "note": "公开取用按最新授权重新评估；已交片段的锚点仍按交片版本查询"})

    def create_camera(self, conn):
        d = self._body()
        self.require(d, "name")
        cur = conn.execute("INSERT INTO cameras(name, note) VALUES(?,?)",
                           (d["name"], d.get("note")))
        conn.commit()
        self._send(201, {"id": cur.lastrowid})

    def create_record(self, conn):
        d = self._body()
        self.require(d, "camera_id", "local_start", "local_end", "offset_candidates")
        if not conn.execute("SELECT 1 FROM cameras WHERE id=?", (d["camera_id"],)).fetchone():
            raise ApiError(404, "机位不存在")
        if int(d["local_end"]) < int(d["local_start"]):
            raise ApiError(400, "local_end 不能小于 local_start")
        offs = sorted(set(int(x) for x in d["offset_candidates"]))
        if not offs:
            raise ApiError(400, "至少需要一个整数偏移候选")
        ver = bump_version(conn)
        cur = conn.execute(
            "INSERT INTO records(camera_id, local_start, local_end, version, created_at) "
            "VALUES(?,?,?,?,?)",
            (d["camera_id"], d["local_start"], d["local_end"], ver, now_iso()))
        rid = cur.lastrowid
        conn.executemany("INSERT INTO record_offsets(record_id, offset_candidate) VALUES(?,?)",
                         [(rid, o) for o in offs])
        conn.commit()
        self._send(201, {"id": rid, "version": ver, "offset_candidates": offs})

    def create_proof(self, conn):
        d = self._body()
        self.require(d, "camera_id", "local_frame", "public_frame")
        cid = d["camera_id"]
        if not conn.execute("SELECT 1 FROM cameras WHERE id=?", (cid,)).fetchone():
            raise ApiError(404, "机位不存在")
        implied = int(d["public_frame"]) - int(d["local_frame"])
        replaces = d.get("replaces_id")
        independent = 1
        if replaces is not None:
            old = conn.execute("SELECT * FROM proofs WHERE id=? AND camera_id=?",
                               (replaces, cid)).fetchone()
            if old is None:
                raise ApiError(404, "被替代的同相机校对不存在")
            if not old["active"] or old["superseded"]:
                raise ApiError(400, "被替代校对已失效，不能作为替代目标")
            if old["public_frame"] != int(d["public_frame"]):
                raise ApiError(400, "替代校对必须锚定同一公共帧，仅修正本地帧映射")
            conn.execute("UPDATE proofs SET active=0, superseded=1 WHERE id=?", (replaces,))
            independent = 0
        ver = bump_version(conn)
        cur = conn.execute(
            "INSERT INTO proofs(camera_id, local_frame, public_frame, replaces_id, independent, "
            "version, created_at) VALUES(?,?,?,?,?,?,?)",
            (cid, d["local_frame"], d["public_frame"], replaces, independent, ver, now_iso()))
        new_id = cur.lastrowid

        # 独立校对冲突累计：
        #  - 替代链(replaces_id)上的更新不是独立校对，只替换同相机同公共帧的旧锚点
        #  - 独立校对与既有有效锚点隐含偏移不一致 => 累计一次冲突；存在对家时双方互标去活，
        #    无存活对家（此前冲突已去活）时新锚点自身去活并指向最近一条历史冲突锚点
        #  - 累计达到 2 次独立冲突 => 暂停该机（受影响段全部不可用）
        cam = conn.execute("SELECT * FROM cameras WHERE id=?", (cid,)).fetchone()
        suspended_now = False
        if independent and not (cam["suspended"] or not cam["active"]):
            new_off = implied
            roots = [p for p in effective_proofs(conn, cid)
                     if p["independent"] == 1 and p["id"] != new_id]
            peer = next((p for p in roots
                         if p["public_frame"] - p["local_frame"] != new_off), None)
            if peer is not None:
                conn.execute("UPDATE proofs SET active=0, conflict_with=? WHERE id=?",
                             (peer["id"], new_id))
                conn.execute("UPDATE proofs SET active=0, conflict_with=? WHERE id=?",
                             (new_id, peer["id"]))
            else:
                historic = conn.execute(
                    "SELECT id FROM proofs WHERE camera_id=? AND independent=1 AND active=0 "
                    "ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
                if historic is None:
                    # 无任何历史冲突锚点：这是该机首条独立校对，不构成冲突
                    reevaluate_signoffs(conn)
                    conn.commit()
                    self._send(201, {"id": new_id, "implied_offset": implied,
                                     "replaces": replaces, "independent": bool(independent),
                                     "camera_suspended": False, "version": ver})
                    return
                conn.execute("UPDATE proofs SET active=0, conflict_with=? WHERE id=?",
                             (historic["id"], new_id))
            n = cam["indep_conflict_count"] + 1
            if n >= 2:
                conn.execute(
                    "UPDATE cameras SET suspended=1, active=0, indep_conflict_count=? "
                    "WHERE id=?", (n, cid))
                suspended_now = True
            else:
                conn.execute(
                    "UPDATE cameras SET indep_conflict_count=? WHERE id=?", (n, cid))
        reevaluate_signoffs(conn)
        conn.commit()
        self._send(201, {"id": new_id, "implied_offset": implied,
                         "replaces": replaces, "independent": bool(independent),
                         "camera_suspended": suspended_now, "version": ver})

    def create_action(self, conn):
        d = self._body()
        self.require(d, "name")
        cur = conn.execute("INSERT INTO actions(name, description) VALUES(?,?)",
                           (d["name"], d.get("description")))
        conn.commit()
        self._send(201, {"id": cur.lastrowid})

    def create_span(self, conn):
        d = self._body()
        self.require(d, "action_id", "public_start", "public_end")
        if not conn.execute("SELECT 1 FROM actions WHERE id=?", (d["action_id"],)).fetchone():
            raise ApiError(404, "动作不存在")
        if int(d["public_end"]) < int(d["public_start"]):
            raise ApiError(400, "public_end 不能小于 public_start")
        ver = bump_version(conn)
        cur = conn.execute(
            "INSERT INTO spans(action_id, public_start, public_end, version, created_at) "
            "VALUES(?,?,?,?,?)",
            (d["action_id"], d["public_start"], d["public_end"], ver, now_iso()))
        conn.commit()
        self._send(201, {"id": cur.lastrowid, "version": ver})

    def create_cut_point(self, conn):
        d = self._body()
        self.require(d, "span_id", "at_frame")
        span = conn.execute("SELECT * FROM spans WHERE id=?", (d["span_id"],)).fetchone()
        if span is None:
            raise ApiError(404, "跨度不存在")
        if not (span["public_start"] <= int(d["at_frame"]) < span["public_end"]):
            raise ApiError(400, "切点必须落在跨度内部（f 与 f+1 之间）")
        ver = bump_version(conn)
        conn.execute("INSERT INTO cut_points(span_id, at_frame, version, created_at) "
                     "VALUES(?,?,?,?)", (d["span_id"], d["at_frame"], ver, now_iso()))
        conn.commit()
        self._send(201, {"span_id": d["span_id"], "at_frame": d["at_frame"], "version": ver})

    def create_visibility(self, conn):
        d = self._body()
        self.require(d, "camera_id", "person_id", "public_start", "public_end")
        ver = bump_version(conn)
        cur = conn.execute(
            "INSERT INTO visibility(camera_id, person_id, public_start, public_end, version, "
            "created_at) VALUES(?,?,?,?,?,?)",
            (d["camera_id"], d["person_id"], d["public_start"], d["public_end"], ver, now_iso()))
        reevaluate_signoffs(conn)
        conn.commit()
        self._send(201, {"id": cur.lastrowid, "version": ver})

    def create_obscuration(self, conn):
        d = self._body()
        self.require(d, "camera_id", "public_start", "public_end")
        ver = bump_version(conn)
        cur = conn.execute(
            "INSERT INTO obscurations(camera_id, public_start, public_end, blocks_action, reason, "
            "version, created_at) VALUES(?,?,?,?,?,?,?)",
            (d["camera_id"], d["public_start"], d["public_end"],
             1 if d.get("blocks_action", False) else 0, d.get("reason"), ver, now_iso()))
        reevaluate_signoffs(conn)
        conn.commit()
        self._send(201, {"id": cur.lastrowid, "version": ver,
                         "blocks_action": bool(d.get("blocks_action", False))})

    def deactivate_obscuration(self, conn, oid):
        row = conn.execute("SELECT * FROM obscurations WHERE id=?", (oid,)).fetchone()
        if row is None:
            raise ApiError(404, "遮挡登记不存在")
        ver = bump_version(conn)
        conn.execute("UPDATE obscurations SET active=0, version=? WHERE id=?", (ver, oid))
        reevaluate_signoffs(conn)
        conn.commit()
        self._send(200, {"id": oid, "active": False, "version": ver})

    def create_signoff(self, conn):
        d = self._body()
        self.require(d, "camera_id", "public_start", "public_end")
        cid, p0, p1 = d["camera_id"], int(d["public_start"]), int(d["public_end"])
        cam = conn.execute("SELECT * FROM cameras WHERE id=?", (cid,)).fetchone()
        if cam is None:
            raise ApiError(404, "机位不存在")
        if not cam["active"] or cam["suspended"]:
            raise ApiError(400, "该机位已被暂停，不能签认")
        good, detail = compatible_offsets(conn, cid)
        if not good:
            raise ApiError(400, {"error": "不存在与全部有效校对兼容的偏移，无法签认",
                                 "detail": detail})
        if len(good) > 1:
            raise ApiError(400, {"error": "兼容偏移不唯一，签认需先由校对锚定唯一偏移",
                                 "compatible_offsets": good})
        off = good[0]
        ok, gaps = union_covers(record_coverage(conn, cid, off), p0, p1)
        if not ok:
            raise ApiError(400, {"error": "记录区间不能连续覆盖签认公共帧段", "gaps": gaps})
        rm = required_masks(conn, cid, p0, p1)
        if rm["uncovered"]:
            raise ApiError(400, {"error": "存在未被遮挡覆盖的未授权露脸者，不能签认",
                                 "uncovered": rm["uncovered"]})
        if rm["blocks"]:
            raise ApiError(400, {"error": "遮挡后当前动作不可见，不能签认", "blocks": rm["blocks"]})
        fp = json.dumps(rm["mask_ids"], separators=(",", ":"))
        ver = bump_version(conn)
        cur = conn.execute(
            "INSERT INTO signoffs(camera_id, public_start, public_end, local_start, local_end, "
            "offset_value, mask_fingerprint, version, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (cid, p0, p1, p0 - off, p1 - off, off, fp, ver, now_iso()))
        conn.commit()
        self._send(201, {"id": cur.lastrowid, "camera_id": cid,
                         "public_range": [p0, p1], "local_range": [p0 - off, p1 - off],
                         "offset_value": off, "mask_fingerprint": fp, "version": ver})

    def solve(self, conn):
        did, status, results = create_deliverable(conn)
        conn.commit()
        self._send(201, {"deliverable_id": did, "status": status,
                         "system_version": get_version(conn), "results": results})

    def validate_plan(self, conn):
        d = self._body()
        self.require(d, "segments")
        segs = d["segments"]
        violations = []
        offset_by_camera = {}
        for i, s in enumerate(segs):
            self.require(s, "span_id", "camera_id")
            span = conn.execute("SELECT * FROM spans WHERE id=?", (s["span_id"],)).fetchone()
            if span is None:
                violations.append({"segment": i, "type": "span_missing"})
                continue
            p0 = int(s.get("public_start", span["public_start"]))
            p1 = int(s.get("public_end", span["public_end"]))
            good, _ = compatible_offsets(conn, s["camera_id"])
            off = s.get("offset")
            cam_row = conn.execute("SELECT * FROM cameras WHERE id=?",
                                   (s["camera_id"],)).fetchone()
            if off is None and not (cam_row and (cam_row["suspended"] or not cam_row["active"])):
                if len(good) == 1:
                    off = good[0]
                else:
                    violations.append({"segment": i, "type": "offset_ambiguous",
                                       "compatible_offsets": good})
                    continue
            if off is None:
                off = 0  # 停权机位：偏移无关紧要，交给 evaluate_option 给出 camera_suspended
            off = int(off)
            cid = s["camera_id"]
            if cid in offset_by_camera and offset_by_camera[cid] != off:
                violations.append({"segment": i, "type": "camera_offset_drift",
                                   "camera_id": cid,
                                   "existing_offset": offset_by_camera[cid], "offset": off})
            offset_by_camera[cid] = off
            ev = evaluate_option(conn, cid, off, p0, p1)
            if not ev["feasible"]:
                violations.append({"segment": i, "type": "option_infeasible",
                                   "camera_id": cid, "offset": off, "reasons": ev["reasons"]})
            for so in conn.execute(
                    "SELECT * FROM signoffs WHERE status='active' AND public_start<=? AND "
                    "public_end>=?", (p1, p0)):
                ok, why = signoff_match(conn, dict(so), cid, off, p0, p1)
                if not ok:
                    violations.append({"segment": i, **why})
            # 拼接边界必须在切点上
            if i > 0 and segs[i - 1].get("span_id") == s["span_id"]:
                prev = segs[i - 1]
                boundary = int(prev.get("public_end", span["public_end"])) + 1
                cut = conn.execute("SELECT 1 FROM cut_points WHERE span_id=? AND at_frame=?",
                                   (s["span_id"], boundary - 1)).fetchone()
                if not cut:
                    violations.append({"segment": i, "type": "cut_outside_cut_point",
                                       "boundary_before_frame": boundary})
        self._send(200, {"valid": not violations, "violations": violations,
                         "camera_offsets": offset_by_camera})

    @staticmethod
    def require(d, *keys):
        for k in keys:
            if k not in d:
                raise ApiError(400, f"缺少字段: {k}")


class ApiError(Exception):
    def __init__(self, code, msg):
        super().__init__(str(msg))
        self.code = code
        self.msg = msg


def main():
    init_db()
    host = os.environ.get("THEATER_HOST", "127.0.0.1")
    port = int(os.environ.get("THEATER_PORT", "8731"))
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"theater-edit backend on http://{host}:{port} (db={DB_PATH})")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
