#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
社区剧院巡展多机位剪辑 · 交片约束 HTTP 后端
- 仅 Python 标准库 + SQLite，不做任何媒体解码
- 公共帧(public frame)：全片统一时间轴；本地帧(local frame)：单机记录轴
- 关系：公共帧 = 本地帧 + 偏移(offset)
"""
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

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
                "· POST /api/show/devices/{id}/finish · GET /api/show/permits/{permit_no</pre></body></html>")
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
