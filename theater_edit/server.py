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
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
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
                "/api/signoffs · /api/solve · /api/validate-plan</pre></body></html>")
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
