#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
现场换座 · 座位管理领域模块（纯标准库 + SQLite，由 server.py 的 HTTP 层调用）。

业务口径（与任务要求逐条对应）：
  * 座位管理按放映单 show_sheets 启用；只在 seat_sheets 有行的场次生效，
    不改变原票号、资助结算与历史凭据（tickets / ticket_settlement_lines 原样保留）。
  * seat_positions 登记有编号的常设位 permanent 与仅供周转的临时位 temporary，
    每位标注 regular / accessible；每处任何时刻至多一人。
  * tickets.accessibility_required=1 的票只能使用 accessible 位；其余票两类皆可。
  * 启用时一次性登记所有已核销观众的实际座位（initial_occupancies 必须覆盖全部
    status='checked_in' 的票）。
  * 启用后原核销入口 checkin 必须存在“属于该票、需求匹配、开放”的 reserved 预留，
    成功才转 occupied；未核销 valid 票可分配/改派常设位；票在改退中交回即释放预留
    （server.ticket_operate 事务内调用 release_ticket_seat_on_return）。
  * 封座 seat_closures 是场务登记的独立 append-only 事实：立即拒绝指向该位的
    新分配/新核销/新计划；已发出指令的到达确认仍如实落账（即使终点随后被封）。
  * 整组计划 seat_plans：目标须为互不重复、需求匹配、开放的常设位，可指向同组
    他人尚未腾出的座位（链/环）；服务用确定性构造器给出有序指令序列，环用合适的
    临时位缓冲（先腾位再换入）。只有整组序列可安全执行才接受（原子派发）。
  * 每条 seat_moves 有全局稳定 move_no（票/起点/终点/顺序）；issued 期间两端点
    都计入锁，分配/核销/其他计划不得占用；确认 arrived 才移动当前 linkage；
    cancelled 表示确认没有移动且永不执行。重复/迟到确认对终态指令幂等，
    绝不会把已执行后续指令的观众挪回去。
  * 请求编号 request_no 幂等台账 seat_requests：同号同内容返回同一次结果，
    同号改内容 409；重启后凭编号可取回派发/确认结果（全部状态在 SQLite）。
  * 完成判定：所有指令结清 + 每个参与者实际到达“仍开放”的目标 + 全场没有
    落在封闭位/临时位上的已入场观众。
"""
import hashlib
import json
from datetime import datetime, timezone

# ---------------------------------------------------------------- 基础工具


class SeatError(Exception):
    """座位子系统的结构化业务错误（HTTP 层直接以 code/payload 返回）。"""

    def __init__(self, code, payload):
        super().__init__(json.dumps(payload, ensure_ascii=False))
        self.code = code
        self.payload = payload


def seat_error(http_code, error, message, **extra):
    payload = {"error": error, "message": message}
    payload.update(extra)
    raise SeatError(http_code, payload)


def seat_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def seat_date():
    return datetime.now(timezone.utc).strftime("%Y%m%d")


def canonical_hash(payload):
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _as_int(value, field):
    if isinstance(value, bool):
        seat_error(400, "bad_ref", f"{field} 必须是整数或编号字符串", got=value)
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    seat_error(400, "bad_ref", f"{field} 必须是整数 id 或座位/票编号字符串", got=value)


# ---------------------------------------------------------------- 解析与快照


def get_sheet_row(conn, sid):
    try:
        sid = int(sid)
    except (TypeError, ValueError):
        seat_error(400, "bad_sheet", "场次 id 必须是整数", got=sid)
    row = conn.execute("SELECT * FROM show_sheets WHERE id=?", (sid,)).fetchone()
    if row is None:
        seat_error(404, "sheet_not_found", f"放映单（场次）#{sid} 不存在", sheet_id=sid)
    return dict(row)


def require_enabled(conn, sid):
    row = conn.execute("SELECT * FROM seat_sheets WHERE sheet_id=?", (sid,)).fetchone()
    if row is None:
        seat_error(409, "seat_management_disabled",
                   f"场次 #{sid} 尚未启用座位管理；座位接口只对已启用场次生效",
                   sheet_id=sid)
    return dict(row)


def resolve_position(conn, sid, ref, field="seat"):
    """按 seat_code（字符串编号）或 seat_id（整数）解析本场位置。

    字符串先按编号查（编号本身可以是 "1" 这类数字），查不到且为纯数字再按 id 查；
    整数直接按 id 查。
    """
    if ref is None:
        seat_error(400, "missing_seat_ref", f"缺少座位引用（{field} 需 seat_id 或 seat_code）")
    if isinstance(ref, bool):
        seat_error(400, "bad_ref", f"{field} 座位引用非法", got=ref)
    if isinstance(ref, int):
        row = conn.execute("SELECT * FROM seat_positions WHERE id=? AND sheet_id=?",
                           (ref, sid)).fetchone()
        if row is None:
            seat_error(404, "seat_not_found", f"本场未登记位置 id={ref}",
                       sheet_id=sid, seat_ref=ref)
        return dict(row)
    code = str(ref).strip()
    row = conn.execute("SELECT * FROM seat_positions WHERE seat_code=? AND sheet_id=?",
                       (code, sid)).fetchone()
    if row is None and code.isdigit():
        row = conn.execute("SELECT * FROM seat_positions WHERE id=? AND sheet_id=?",
                           (int(code), sid)).fetchone()
    if row is None:
        seat_error(404, "seat_not_found", f"本场未登记位置: {code}",
                   sheet_id=sid, seat_ref=code)
    return dict(row)


def resolve_seat_from_body(conn, sid, d, field="seat"):
    """优先用显式 seat_code，其次 seat_id。"""
    code = d.get("seat_code")
    if code is not None and str(code).strip() != "":
        return resolve_position(conn, sid, code, field=field + ".seat_code")
    sid_ref = d.get("seat_id")
    if sid_ref is not None:
        return resolve_position(conn, sid, sid_ref, field=field + ".seat_id")
    seat_error(400, "missing_seat_ref",
               f"{field} 必须提供 seat_code 或 seat_id")


def resolve_ticket(conn, ref, sheet_id=None, field="ticket"):
    """按 ticket_id 或 ticket_no 解析票；可限定场次。"""
    row = None
    if isinstance(ref, int) and not isinstance(ref, bool):
        row = conn.execute("SELECT * FROM tickets WHERE id=?", (ref,)).fetchone()
    elif isinstance(ref, str):
        s = ref.strip()
        if s.isdigit():
            row = conn.execute("SELECT * FROM tickets WHERE id=?", (int(s),)).fetchone()
        if row is None:
            row = conn.execute("SELECT * FROM tickets WHERE ticket_no=?", (s,)).fetchone()
    if row is None:
        seat_error(404, "ticket_not_found", f"票不存在: {ref}", ticket_ref=ref)
    row = dict(row)
    if sheet_id is not None and row["sheet_id"] != sheet_id:
        seat_error(409, "ticket_sheet_mismatch",
                   f"票 {row['ticket_no']} 不属于本场次 #{sheet_id}",
                   ticket_no=row["ticket_no"], ticket_sheet_id=row["sheet_id"],
                   requested_sheet_id=sheet_id)
    return row


def closure_map(conn, sid):
    return {r["seat_position_id"]: dict(r) for r in conn.execute(
        "SELECT * FROM seat_closures WHERE sheet_id=?", (sid,))}


def active_links(conn, sid):
    """本场票 ↔ 位置 的活动 linkage（reserved/occupied），按票与按位两个索引。"""
    by_ticket, by_seat = {}, {}
    for r in conn.execute(
            "SELECT * FROM seat_ticket_seats WHERE sheet_id=? AND status IN "
            "('reserved','occupied')", (sid,)):
        d = dict(r)
        by_ticket[d["ticket_id"]] = d
        by_seat[d["seat_position_id"]] = d
    return by_ticket, by_seat


def issued_moves(conn, sid):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM seat_moves WHERE sheet_id=? AND state='issued' ORDER BY id", (sid,))]


def endpoint_locks(conn, sid):
    """所有已发出未确认指令占用的端点：seat_id -> [lock 信息]。"""
    locks = {}
    for m in issued_moves(conn, sid):
        info = {"move_no": m["move_no"], "plan_id": m["plan_id"], "seq": m["seq"],
                "ticket_id": m["ticket_id"], "ticket_no": m["ticket_no"],
                "state": m["state"]}
        for seat_id, role, code in ((m["source_position_id"], "source", m["source_code"]),
                                    (m["dest_position_id"], "dest", m["dest_code"])):
            locks.setdefault(seat_id, []).append({**info, "role": role, "seat_code": code})
    return locks


# ---------------------------------------------------------------- 视图

def closure_view(c):
    return {"id": c["id"], "seat_position_id": c["seat_position_id"],
            "request_no": c["request_no"], "reason": c["reason"],
            "registered_at": c["registered_at"]}


def move_view(conn, m):
    m = dict(m)
    ticket = conn.execute("SELECT ticket_no, accessibility_required, status FROM tickets "
                          "WHERE id=?", (m["ticket_id"],)).fetchone()
    src = conn.execute("SELECT seat_code, kind, accessibility FROM seat_positions WHERE id=?",
                       (m["source_position_id"],)).fetchone()
    dst = conn.execute("SELECT seat_code, kind, accessibility FROM seat_positions WHERE id=?",
                       (m["dest_position_id"],)).fetchone()
    link = conn.execute("SELECT seat_position_id, status FROM seat_ticket_seats "
                        "WHERE ticket_id=?", (m["ticket_id"],)).fetchone()
    dst_holder = conn.execute(
        "SELECT t.ticket_no FROM seat_ticket_seats l JOIN tickets t ON t.id=l.ticket_id "
        "WHERE l.seat_position_id=? AND l.status IN ('reserved','occupied')",
        (m["dest_position_id"],)).fetchone()
    out = {
        "move_no": m["move_no"], "plan_id": m["plan_id"], "seq": m["seq"],
        "ticket_id": m["ticket_id"],
        "ticket_no": ticket["ticket_no"] if ticket else m["ticket_no"],
        "ticket_status": ticket["status"] if ticket else None,
        "accessibility_required": bool(ticket["accessibility_required"]) if ticket else False,
        "source": {"seat_id": m["source_position_id"], "seat_code": m["source_code"],
                   "kind": src["kind"] if src else None,
                   "accessibility": src["accessibility"] if src else None},
        "destination": {"seat_id": m["dest_position_id"], "seat_code": m["dest_code"],
                        "kind": dst["kind"] if dst else None,
                        "accessibility": dst["accessibility"] if dst else None},
        "state": m["state"],
        "issued_at": m["issued_at"], "confirmed_at": m["confirmed_at"],
        "confirm_request_no": m["confirm_request_no"], "confirm_outcome": m["confirm_outcome"],
        "confirm_note": m["confirm_note"],
        "current_seat_code": None,
        "source_is_current": False,
        "destination_free_now": dst_holder is None,
        "destination_holder_ticket_no": dst_holder["ticket_no"] if dst_holder else None,
        "destination_closed": bool(conn.execute(
            "SELECT 1 FROM seat_closures WHERE seat_position_id=?",
            (m["dest_position_id"],)).fetchone()),
        "source_closed": bool(conn.execute(
            "SELECT 1 FROM seat_closures WHERE seat_position_id=?",
            (m["source_position_id"],)).fetchone()),
    }
    if link is not None:
        cur = conn.execute("SELECT seat_code FROM seat_positions WHERE id=?",
                           (link["seat_position_id"],)).fetchone()
        out["current_seat_code"] = cur["seat_code"] if cur else None
        out["source_is_current"] = link["seat_position_id"] == m["source_position_id"]
    # 现场可执行：指令未结清、观众仍在起点、终点当前无人
    out["executable_now"] = (m["state"] == "issued" and out["source_is_current"]
                             and out["destination_free_now"])
    return out


def position_view(conn, p, closures=None, locks=None, links_by_seat=None):
    p = dict(p)
    sid = p["sheet_id"]
    if closures is None:
        closures = closure_map(conn, sid)
    if locks is None:
        locks = endpoint_locks(conn, sid)
    if links_by_seat is None:
        _, links_by_seat = active_links(conn, sid)
    closed = p["id"] in closures
    holder = links_by_seat.get(p["id"])
    holder_view = None
    if holder is not None:
        t = conn.execute("SELECT ticket_no, status, accessibility_required FROM tickets "
                         "WHERE id=?", (holder["ticket_id"],)).fetchone()
        holder_view = {
            "ticket_id": holder["ticket_id"],
            "ticket_no": t["ticket_no"] if t else None,
            "link_status": holder["status"],  # reserved / occupied
            "ticket_status": t["status"] if t else None,
            "accessibility_required": bool(t["accessibility_required"]) if t else False,
            "since": holder["updated_at"],
        }
    seat_locks = locks.get(p["id"], [])
    available = (not closed) and holder is None and not seat_locks
    return {
        "seat_id": p["id"], "seat_code": p["seat_code"], "sheet_id": sid,
        "kind": p["kind"], "accessibility": p["accessibility"],
        "closed": closed,
        "closure": closure_view(closures[p["id"]]) if closed else None,
        "holder": holder_view,
        "move_locks": seat_locks,
        "available_for_new_arrangement": available,
        "unavailable_reasons": _seat_unavailable_reasons(closed, holder_view, seat_locks),
    }


def _seat_unavailable_reasons(closed, holder, locks):
    reasons = []
    if closed:
        reasons.append({"code": "seat_closed", "message": "该位置已封座，停止安排新的入场或移动"})
    if holder is not None:
        code = "seat_occupied" if holder["link_status"] == "occupied" else "seat_reserved"
        reasons.append({"code": code,
                        "message": f"位置已由票 {holder['ticket_no']} "
                                   f"（{holder['link_status']}）持有",
                        "ticket_no": holder["ticket_no"]})
    for lk in locks:
        reasons.append({"code": "seat_locked_by_move",
                        "message": f"位置是未确认指令 {lk['move_no']} 的{('起点' if lk['role'] == 'source' else '终点')}",
                        "move_no": lk["move_no"], "role": lk["role"],
                        "ticket_no": lk["ticket_no"]})
    return reasons


def ticket_seat_view(conn, ticket_no=None, ticket_id=None):
    t = resolve_ticket(conn, ticket_id if ticket_id is not None else ticket_no) \
        if ticket_id is not None else resolve_ticket(conn, ticket_no)
    row = conn.execute("SELECT * FROM seat_ticket_seats WHERE ticket_id=?",
                       (t["id"],)).fetchone()
    events = [dict(r) for r in conn.execute(
        "SELECT id,event_type,move_no,request_no,detail_json,created_at FROM seat_events "
        "WHERE ticket_id=? ORDER BY id", (t["id"],))]
    for e in events:
        e["detail"] = json.loads(e.pop("detail_json")) if e.get("detail_json") else None
    out = {"ticket_id": t["id"], "ticket_no": t["ticket_no"],
           "sheet_id": t["sheet_id"], "ticket_status": t["status"],
           "accessibility_required": bool(t["accessibility_required"]),
           "seat_management_enabled": bool(conn.execute(
               "SELECT 1 FROM seat_sheets WHERE sheet_id=?", (t["sheet_id"],)).fetchone()),
           "link": None, "events": events}
    if row is not None:
        r = dict(row)
        pos = conn.execute("SELECT * FROM seat_positions WHERE id=?",
                           (r["seat_position_id"],)).fetchone()
        r["position"] = position_view(conn, pos) if pos else None
        out["link"] = r
    return out


# ---------------------------------------------------------------- 幂等台账

def _ledger_get(conn, request_no):
    if not request_no:
        return None
    return conn.execute("SELECT * FROM seat_requests WHERE request_no=?",
                        (request_no,)).fetchone()


def ledger_replay_or_conflict(conn, request_no, kind, sheet_id, payload):
    """返回 (replayed_result_or_None, hash)。同号同内容 -> 原结果；同号改内容 -> 409。"""
    request_hash = canonical_hash(payload)
    row = _ledger_get(conn, request_no) if request_no else None
    if row is not None:
        if row["request_hash"] != request_hash:
            old = json.loads(row["result_json"])
            seat_error(409, "seat_request_content_conflict",
                       f"请求编号 {request_no} 已受理且请求内容不同：同号重送必须原样；"
                       "新请求请使用新编号",
                       request_no=request_no, kind=row["kind"],
                       stored_request=json.loads(row["request_json"]),
                       original_result=old)
        return json.loads(row["result_json"]), request_hash
    return None, request_hash


def ledger_store(conn, request_no, kind, sheet_id, payload, result, request_hash=None):
    if not request_no:
        return
    if request_hash is None:
        request_hash = canonical_hash(payload)
    conn.execute(
        "INSERT INTO seat_requests(request_no,sheet_id,kind,request_hash,request_json,"
        "result_json,created_at) VALUES(?,?,?,?,?,?,?)",
        (request_no, sheet_id, kind, request_hash,
         json.dumps(payload, ensure_ascii=False),
         json.dumps(result, ensure_ascii=False), seat_now()))


def get_request_result(conn, request_no):
    row = _ledger_get(conn, str(request_no))
    if row is None:
        seat_error(404, "seat_request_not_found",
                   f"请求编号不存在（失败请求不留痕，可换号或修正后重试）: {request_no}",
                   request_no=request_no)
    return {"request_no": row["request_no"], "kind": row["kind"],
            "sheet_id": row["sheet_id"],
            "request": json.loads(row["request_json"]),
            "result": json.loads(row["result_json"]),
            "created_at": row["created_at"]}


# ---------------------------------------------------------------- 启用 / 登记 / 封座

def _norm_position_specs(raw):
    if not isinstance(raw, list) or not raw:
        seat_error(400, "bad_positions", "positions 必须是非空数组")
    norm, codes = [], set()
    for i, p in enumerate(raw):
        if not isinstance(p, dict):
            seat_error(400, "bad_position", f"positions[{i}] 必须是对象")
        code = str(p.get("seat_code") or p.get("code") or "").strip()
        if not code or len(code) > 32:
            seat_error(400, "bad_seat_code", f"positions[{i}] 缺少合法 seat_code（<=32 字符）",
                       index=i)
        if code in codes:
            seat_error(400, "duplicate_seat_code", f"座位编号重复: {code}", seat_code=code)
        codes.add(code)
        kind = str(p.get("kind") or "permanent").strip()
        if kind not in ("permanent", "temporary"):
            seat_error(400, "bad_seat_kind",
                       f"位置 {code} 的 kind 必须是 permanent 或 temporary", seat_code=code)
        acc = str(p.get("accessibility") or p.get("access") or "regular").strip()
        if acc not in ("regular", "accessible"):
            seat_error(400, "bad_accessibility",
                       f"位置 {code} 的 accessibility 必须是 regular 或 accessible",
                       seat_code=code)
        norm.append({"seat_code": code, "kind": kind, "accessibility": acc})
    return norm


def seat_enable(conn, sid, d):
    if not isinstance(d, dict):
        seat_error(400, "bad_request", "请求体必须是 JSON 对象")
    sid = int(sid)
    sheet = get_sheet_row(conn, sid)
    request_no = str(d.get("request_no") or "").strip()
    if len(request_no) > 128:
        seat_error(400, "bad_request_no", "request_no 最长 128 字符")
    replay, req_hash = ledger_replay_or_conflict(conn, request_no, "enable", sid, d) \
        if request_no else (None, canonical_hash(d))
    if replay is not None:
        return {**replay, "idempotent": True}
    existing = conn.execute("SELECT * FROM seat_sheets WHERE sheet_id=?", (sid,)).fetchone()
    if existing is not None:
        seat_error(409, "seat_management_already_enabled",
                   f"场次 {sheet['sheet_no']} 已启用座位管理（启用为一次性登记；"
                   "新增位置请用 positions 接口）",
                   sheet_id=sid, enabled_at=existing["enabled_at"])
    positions = _norm_position_specs(d.get("positions"))
    occ_raw = d.get("initial_occupancies") or []
    if not isinstance(occ_raw, list):
        seat_error(400, "bad_initial_occupancies", "initial_occupancies 必须是数组")

    pos_by_code = {p["seat_code"]: p for p in positions}
    # 所有已核销票必须一起登记实际座位
    checked = conn.execute(
        "SELECT * FROM tickets WHERE sheet_id=? AND status='checked_in' ORDER BY id",
        (sid,)).fetchall()
    checked_by_no = {t["ticket_no"]: dict(t) for t in checked}
    listed_ticket_ids, seen_occ_seats = set(), set()
    occupancies = []
    for i, o in enumerate(occ_raw):
        if not isinstance(o, dict):
            seat_error(400, "bad_initial_occupancy", f"initial_occupancies[{i}] 必须是对象")
        tref = o.get("ticket_no") or o.get("ticket_id")
        t = resolve_ticket(conn, tref, sheet_id=sid, field=f"initial_occupancies[{i}].ticket")
        if t["status"] != "checked_in":
            seat_error(409, "initial_occupancy_not_checked_in",
                       f"启用登记的实际座位只针对已核销观众：票 {t['ticket_no']} "
                       f"当前状态 {t['status']}（未核销有效票请启用后走预留分配）",
                       ticket_no=t["ticket_no"], ticket_status=t["status"])
        if t["id"] in listed_ticket_ids:
            seat_error(400, "duplicate_initial_occupancy",
                       f"同一观众在启用登记中出现多次: {t['ticket_no']}",
                       ticket_no=t["ticket_no"])
        listed_ticket_ids.add(t["id"])
        code = str(o.get("seat_code") or o.get("seat") or "").strip()
        pspec = pos_by_code.get(code)
        if pspec is None:
            seat_error(404, "initial_seat_not_registered",
                       f"启用登记座位 {code} 不在本次 positions 登记清单中", seat_code=code)
        if code in seen_occ_seats:
            seat_error(409, "initial_seat_double_booked",
                       f"位置 {code} 在启用登记中分配给了多名观众", seat_code=code)
        seen_occ_seats.add(code)
        if t["accessibility_required"] and pspec["accessibility"] != "accessible":
            seat_error(409, "accessibility_mismatch",
                       f"票 {t['ticket_no']} 需要无障碍位，但登记实际座位 {code} 是普通位",
                       ticket_no=t["ticket_no"], seat_code=code,
                       seat_accessibility=pspec["accessibility"], required="accessible")
        occupancies.append({"ticket": t, "seat": pspec})
    missing = [{"ticket_no": t["ticket_no"], "ticket_id": t["id"]}
               for t in checked if t["id"] not in listed_ticket_ids]
    if missing:
        seat_error(409, "initial_occupancy_incomplete",
                   f"启用时必须一起登记全部 {len(checked)} 名已核销观众的实际座位，"
                   f"尚有 {len(missing)} 名未登记", missing=missing,
                   checked_in_count=len(checked))

    ts = seat_now()
    conn.execute("INSERT INTO seat_sheets(sheet_id,request_no,enabled_at,note) "
                 "VALUES(?,?,?,?)", (sid, request_no or None, ts, d.get("note")))
    code_to_id = {}
    for p in positions:
        pid = conn.execute(
            "INSERT INTO seat_positions(sheet_id,seat_code,kind,accessibility,created_at) "
            "VALUES(?,?,?,?,?)",
            (sid, p["seat_code"], p["kind"], p["accessibility"], ts)).lastrowid
        code_to_id[p["seat_code"]] = pid
    for o in occupancies:
        t, pspec = o["ticket"], o["seat"]
        pid = code_to_id[pspec["seat_code"]]
        conn.execute(
            "INSERT INTO seat_ticket_seats(ticket_id,sheet_id,seat_position_id,status,"
            "accessibility_required,created_at,updated_at) VALUES(?,?,?, 'occupied',?,?,?)",
            (t["id"], sid, pid, 1 if t["accessibility_required"] else 0, ts, ts))
        conn.execute(
            "INSERT INTO seat_events(sheet_id,ticket_id,seat_position_id,event_type,"
            "request_no,detail_json,created_at) VALUES(?,?,?, 'enable_initial',?,?,?)",
            (sid, t["id"], pid, request_no or None,
             json.dumps({"seat_code": pspec["seat_code"], "kind": pspec["kind"],
                         "accessibility": pspec["accessibility"]}, ensure_ascii=False), ts))
    result = seat_sheet_view(conn, sid)
    result.update({"enabled": True, "request_no": request_no or None,
                   "initial_occupancy_count": len(occupancies)})
    if request_no:
        ledger_store(conn, request_no, "enable", sid, d, result, req_hash)
    conn.commit()
    return {**result, "idempotent": False}


def seat_add_positions(conn, sid, d):
    sid = int(sid)
    get_sheet_row(conn, sid)
    require_enabled(conn, sid)
    request_no = str(d.get("request_no") or "").strip()
    replay, req_hash = ledger_replay_or_conflict(conn, request_no, "positions", sid, d) \
        if request_no else (None, canonical_hash(d))
    if replay is not None:
        return {**replay, "idempotent": True}
    specs = _norm_position_specs(d.get("positions"))
    ts = seat_now()
    added = []
    for p in specs:
        if conn.execute("SELECT 1 FROM seat_positions WHERE sheet_id=? AND seat_code=?",
                        (sid, p["seat_code"])).fetchone():
            seat_error(409, "seat_code_conflict",
                       f"座位编号已登记: {p['seat_code']}", seat_code=p["seat_code"])
        pid = conn.execute(
            "INSERT INTO seat_positions(sheet_id,seat_code,kind,accessibility,created_at) "
            "VALUES(?,?,?,?,?)",
            (sid, p["seat_code"], p["kind"], p["accessibility"], ts)).lastrowid
        conn.execute(
            "INSERT INTO seat_events(sheet_id,ticket_id,seat_position_id,event_type,"
            "request_no,detail_json,created_at) VALUES(?,NULL,?, 'position_registered',?,?,?)",
            (sid, pid, request_no or None,
             json.dumps(p, ensure_ascii=False), ts))
        added.append(pid)
    result = {"added_position_ids": added,
              "positions": [position_view(conn, r) for r in conn.execute(
                  "SELECT * FROM seat_positions WHERE sheet_id=? ORDER BY id", (sid,))]}
    if request_no:
        ledger_store(conn, request_no, "positions", sid, d, result, req_hash)
    conn.commit()
    return {**result, "idempotent": False}


def seat_close(conn, sid, d):
    sid = int(sid)
    get_sheet_row(conn, sid)
    require_enabled(conn, sid)
    request_no = str(d.get("request_no") or "").strip()
    if not request_no:
        seat_error(400, "missing_request_no", "封座登记必须携带 request_no（幂等键）")
    replay, req_hash = ledger_replay_or_conflict(conn, request_no, "closure", sid, d)
    if replay is not None:
        return {**replay, "idempotent": True}
    pos = resolve_seat_from_body(conn, sid, d, field="closure")
    existing = conn.execute("SELECT * FROM seat_closures WHERE seat_position_id=?",
                            (pos["id"],)).fetchone()
    ts = seat_now()
    if existing is None:
        cur = conn.execute(
            "INSERT INTO seat_closures(sheet_id,seat_position_id,request_no,reason,"
            "registered_at) VALUES(?,?,?,?,?)",
            (sid, pos["id"], request_no, d.get("reason"), ts))
        cid = cur.lastrowid
        conn.execute(
            "INSERT INTO seat_events(sheet_id,ticket_id,seat_position_id,event_type,"
            "request_no,detail_json,created_at) VALUES(?,NULL,?, 'closure',?,?,?)",
            (sid, pos["id"], request_no,
             json.dumps({"seat_code": pos["seat_code"], "reason": d.get("reason")},
                        ensure_ascii=False), ts))
        conn.commit()
        closure = dict(conn.execute("SELECT * FROM seat_closures WHERE id=?", (cid,)).fetchone())
        result = {"closed": True, "already_closed": False,
                  "closure": closure_view(closure),
                  "seat": position_view(conn, pos)}
    else:
        # 不同请求号登记同一封座事实：事实唯一，回显既有封座（不重复落事实）
        result = {"closed": True, "already_closed": True,
                  "closure": closure_view(dict(existing)),
                  "seat": position_view(conn, pos)}
    ledger_store(conn, request_no, "closure", sid, d, result, req_hash)
    conn.commit()
    return {**result, "idempotent": False}


# ---------------------------------------------------------------- 预留分配 / 改派

def _check_seat_assignable(conn, sid, pos, ticket):
    """分配/改派前的位置可用性与需求校验；返回障碍列表（空=可分配）。"""
    obstacles = []
    closures = closure_map(conn, sid)
    if pos["id"] in closures:
        obstacles.append({"code": "seat_closed",
                          "message": f"座位 {pos['seat_code']} 已封座，停止安排新的入场或移动",
                          "seat_code": pos["seat_code"]})
    if pos["kind"] != "permanent":
        obstacles.append({"code": "temporary_seat_not_reservable",
                          "message": f"{pos['seat_code']} 是临时周转位，不能分配预留或作为入场座",
                          "seat_code": pos["seat_code"]})
    if ticket["accessibility_required"] and pos["accessibility"] != "accessible":
        obstacles.append({"code": "accessibility_mismatch",
                          "message": f"票 {ticket['ticket_no']} 需要无障碍位，"
                                     f"{pos['seat_code']} 是普通位",
                          "ticket_no": ticket["ticket_no"], "seat_code": pos["seat_code"],
                          "required": "accessible",
                          "seat_accessibility": pos["accessibility"]})
    _, by_seat = active_links(conn, sid)
    holder = by_seat.get(pos["id"])
    if holder is not None and holder["ticket_id"] != ticket["id"]:
        t = conn.execute("SELECT ticket_no FROM tickets WHERE id=?",
                         (holder["ticket_id"],)).fetchone()
        obstacles.append({"code": "seat_occupied",
                          "message": f"座位 {pos['seat_code']} 已被票 {t['ticket_no']} "
                                     f"（{holder['status']}）持有",
                          "seat_code": pos["seat_code"],
                          "holder_ticket_no": t["ticket_no"] if t else None,
                          "link_status": holder["status"]})
    locks = endpoint_locks(conn, sid).get(pos["id"])
    if locks:
        obstacles.append({"code": "seat_locked_by_move",
                          "message": f"座位 {pos['seat_code']} 是未确认移动指令的端点，"
                                     "确认结清前不能分给其他人",
                          "seat_code": pos["seat_code"], "locks": locks})
    return obstacles


def seat_assign(conn, sid, d):
    sid = int(sid)
    get_sheet_row(conn, sid)
    require_enabled(conn, sid)
    request_no = str(d.get("request_no") or "").strip()
    replay, req_hash = ledger_replay_or_conflict(conn, request_no, "assign", sid, d) \
        if request_no else (None, canonical_hash(d))
    if replay is not None:
        return {**replay, "idempotent": True}
    ticket = resolve_ticket(conn, d.get("ticket_no", d.get("ticket_id")), sheet_id=sid)
    if ticket["status"] == "checked_in":
        seat_error(409, "ticket_already_checked_in",
                   f"票 {ticket['ticket_no']} 已核销入场，座位调整请走整组换座计划",
                   ticket_no=ticket["ticket_no"], status=ticket["status"])
    if ticket["status"] == "returned":
        seat_error(409, "ticket_returned_no_seat",
                   f"票 {ticket['ticket_no']} 已交回，预留已释放，不能再分配座位",
                   ticket_no=ticket["ticket_no"], status=ticket["status"])
    if ticket["status"] != "valid":
        seat_error(409, "ticket_not_assignable",
                   f"票 {ticket['ticket_no']} 当前状态 {ticket['status']}，不能分配预留",
                   ticket_no=ticket["ticket_no"], status=ticket["status"])
    pos = resolve_seat_from_body(conn, sid, d, field="assign")
    obstacles = _check_seat_assignable(conn, sid, pos, ticket)
    if obstacles:
        seat_error(409, "seat_assignment_blocked",
                   "座位分配被拒绝：存在障碍，且未写入任何分配", obstacles=obstacles)

    ts = seat_now()
    old = conn.execute("SELECT * FROM seat_ticket_seats WHERE ticket_id=?",
                       (ticket["id"],)).fetchone()
    same_seat = old is not None and old["seat_position_id"] == pos["id"] and \
        old["status"] == "reserved"
    if same_seat:
        result = {"idempotent_state": True, "changed": False,
                  "message": f"票 {ticket['ticket_no']} 已预留 {pos['seat_code']}，重复分配返回原状",
                  "assignment": ticket_seat_view(conn, ticket_no=ticket["ticket_no"])}
    else:
        if old is not None:
            old_code = conn.execute("SELECT seat_code FROM seat_positions WHERE id=?",
                                   (old["seat_position_id"],)).fetchone()["seat_code"]
            conn.execute(
                "UPDATE seat_ticket_seats SET seat_position_id=?, status='reserved', "
                "accessibility_required=?, updated_at=? WHERE ticket_id=?",
                (pos["id"], 1 if ticket["accessibility_required"] else 0, ts, ticket["id"]))
            etype = "reassign"
            detail = {"old_seat_code": old_code, "new_seat_code": pos["seat_code"],
                      "reason": d.get("reason")}
        else:
            conn.execute(
                "INSERT INTO seat_ticket_seats(ticket_id,sheet_id,seat_position_id,status,"
                "accessibility_required,created_at,updated_at) VALUES(?,?,?, 'reserved',?,?,?)",
                (ticket["id"], sid, pos["id"],
                 1 if ticket["accessibility_required"] else 0, ts, ts))
            etype = "assign"
            detail = {"seat_code": pos["seat_code"], "reason": d.get("reason")}
        conn.execute(
            "INSERT INTO seat_events(sheet_id,ticket_id,seat_position_id,event_type,"
            "request_no,detail_json,created_at) VALUES(?,?,?,?,?,?,?)",
            (sid, ticket["id"], pos["id"], etype, request_no or None,
             json.dumps(detail, ensure_ascii=False), ts))
        conn.commit()
        result = {"idempotent_state": False, "changed": True,
                  "message": f"票 {ticket['ticket_no']} 已预留常设位 {pos['seat_code']}",
                  "assignment": ticket_seat_view(conn, ticket_no=ticket["ticket_no"]),
                  "seat": position_view(conn, pos)}
    if request_no:
        ledger_store(conn, request_no, "assign", sid, d, result, req_hash)
        conn.commit()
    return {**result, "idempotent": False}


def release_ticket_seat_on_return(conn, ticket_id, ts, request_no=None):
    """票务改退事务内调用：valid 票交回 => 释放其预留（不提交事务，由外层统一 commit）。"""
    row = conn.execute("SELECT * FROM seat_ticket_seats WHERE ticket_id=?",
                       (ticket_id,)).fetchone()
    if row is None or row["status"] != "reserved":
        return None
    pos = conn.execute("SELECT seat_code FROM seat_positions WHERE id=?",
                       (row["seat_position_id"],)).fetchone()
    conn.execute("UPDATE seat_ticket_seats SET status='released', updated_at=? WHERE ticket_id=?",
                 (ts, ticket_id))
    conn.execute(
        "INSERT INTO seat_events(sheet_id,ticket_id,seat_position_id,event_type,request_no,"
        "detail_json,created_at) VALUES(?,?,?, 'release',?,?,?)",
        (row["sheet_id"], ticket_id, row["seat_position_id"], request_no,
         json.dumps({"seat_code": pos["seat_code"] if pos else None,
                     "reason": "ticket_returned"}, ensure_ascii=False), ts))
    return row["seat_position_id"]


def seat_apply_checkin(conn, t, ts):
    """
    原核销入口在已启用场次的座位门禁（与 tickets 状态更新同事务）：
    必须有属于该票、需求匹配、开放的 reserved 预留；成功转 occupied。
    返回座位信息；场次未启用时返回 None（原流程完全不变）。
    任何不满足都抛 SeatError（此时尚未做座位写入）。
    """
    sid = t["sheet_id"]
    if conn.execute("SELECT 1 FROM seat_sheets WHERE sheet_id=?", (sid,)).fetchone() is None:
        return None
    row = conn.execute("SELECT * FROM seat_ticket_seats WHERE ticket_id=?",
                       (t["id"],)).fetchone()
    if row is None or row["status"] != "reserved":
        seat_error(409, "seat_reservation_required",
                   f"场次 #{sid} 已启用座位管理：票 {t['ticket_no']} 入场前必须先分配"
                   "符合需求且开放的常设预留座位",
                   ticket_no=t["ticket_no"], sheet_id=sid)
    pos = conn.execute("SELECT * FROM seat_positions WHERE id=?",
                       (row["seat_position_id"],)).fetchone()
    if pos is None:
        seat_error(409, "seat_position_missing", "预留座位登记已不存在",
                   ticket_no=t["ticket_no"])
    if conn.execute("SELECT 1 FROM seat_closures WHERE seat_position_id=?",
                    (pos["id"],)).fetchone():
        seat_error(409, "reserved_seat_closed",
                   f"票 {t['ticket_no']} 的预留座 {pos['seat_code']} 已被封座，"
                   "不能凭该预留入场；请值班员改派其他开放座位",
                   ticket_no=t["ticket_no"], seat_code=pos["seat_code"])
    if t["accessibility_required"] and pos["accessibility"] != "accessible":
        seat_error(409, "accessibility_mismatch",
                   f"票 {t['ticket_no']} 需要无障碍位，预留座 {pos['seat_code']} 是普通位",
                   ticket_no=t["ticket_no"], seat_code=pos["seat_code"])
    # 并发兜底：部分唯一索引之外再查活动持有者
    holder = conn.execute(
        "SELECT ticket_id FROM seat_ticket_seats WHERE seat_position_id=? "
        "AND status IN ('reserved','occupied') AND ticket_id<>?",
        (pos["id"], t["id"])).fetchone()
    if holder is not None:
        seat_error(409, "seat_double_booked",
                   f"预留座 {pos['seat_code']} 同时被其他票持有", seat_code=pos["seat_code"])
    conn.execute("UPDATE seat_ticket_seats SET status='occupied', updated_at=? "
                 "WHERE ticket_id=?", (ts, t["id"]))
    conn.execute(
        "INSERT INTO seat_events(sheet_id,ticket_id,seat_position_id,event_type,request_no,"
        "detail_json,created_at) VALUES(?,?,?, 'checkin_occupy',NULL,?,?)",
        (sid, t["id"], pos["id"],
         json.dumps({"seat_code": pos["seat_code"]}, ensure_ascii=False), ts))
    return {"seat_id": pos["id"], "seat_code": pos["seat_code"],
            "kind": pos["kind"], "accessibility": pos["accessibility"]}


# ---------------------------------------------------------------- 整组规划器

def _build_plan_sequence(participants, current_seat, target_seat, pos_map,
                         need_acc, blocked_owner, closed_seat_ids=None):
    """
    构造确定性、可按序执行的移动规格序列。

    participants: [ticket_id,...]（按确定顺序）
    current_seat: {ticket_id: seat_id}  提交时实际位置（全部为 occupied）
    target_seat:  {ticket_id: seat_id}  值班员目标（已通过基本校验）
    pos_map:      {seat_id: position row(dict)}
    need_acc:     {ticket_id: bool}
    blocked_owner:{seat_id: ticket_id}  全场活动占用/预留（含不参与观众），用于空位判定
    closed_seat_ids: 已封座位置集合（规划时目标已排除；临时缓冲也不得选封闭位）

    返回 (moves, obstacles)；moves 元素 {ticket_id, source_id, dest_id}，
    顺序即建议执行序（每条在其前置移动确认后即可执行）。
    """
    closed_seat_ids = closed_seat_ids or set()
    moves, obstacles = [], []
    # 模拟状态：seat -> ticket（只跟踪参与人；非参与人作为永久阻挡）
    sim_owner = dict(blocked_owner)
    sim_ticket_seat = {tid: sid_ for tid, sid_ in current_seat.items()}

    def seat_free_in_sim(sid_):
        return sid_ not in sim_owner

    def emit(tid, src, dst):
        moves.append({"ticket_id": tid, "source_id": src, "dest_id": dst})
        # 更新模拟
        if sim_owner.get(src) == tid:
            del sim_owner[src]
        sim_owner[dst] = tid
        sim_ticket_seat[tid] = dst

    moving = [t for t in participants if current_seat[t] != target_seat[t]]
    moving_set = set(moving)

    # 依赖：p 的目标若正被某参与人 q 占着，则 q 必须先腾空。
    # 目标互不重复 + 起点互不重复 => 依赖图是链或环（每个点入/出度 <=1）。

    # 先做静态障碍检查：目标被不参与人/不动参与人占住
    for t in moving:
        tgt = target_seat[t]
        owner = blocked_owner.get(tgt)
        if owner is not None and owner not in participants:
            obstacles.append({"code": "target_occupied_by_other",
                              "message": f"目标位 {pos_map[tgt]['seat_code']} 由未参与本组的"
                                         f"观众/预留持有，未参与的占用与预留必须保留",
                              "target_seat_code": pos_map[tgt]["seat_code"],
                              "holder_ticket_id": owner})
        elif owner is not None and owner in participants and \
                target_seat.get(owner) == current_seat[owner]:
            obstacles.append({"code": "target_held_by_stationary_participant",
                              "message": f"目标位 {pos_map[tgt]['seat_code']} 属于同组观众 "
                                         f"#{owner}，而该观众的目标就是现位、不会移动",
                              "target_seat_code": pos_map[tgt]["seat_code"],
                              "ticket_id": t, "holder_ticket_id": owner})
    if obstacles:
        return moves, obstacles

    # 构造环序：order[i] 的目标 == order[i+1] 的现位（模 k）
    def cycle_of(start):
        cyc, seen = [], set()
        cur = start
        while cur not in seen:
            seen.add(cur)
            cyc.append(cur)
            tgt = target_seat[cur]
            nxt = blocked_owner.get(tgt)  # 提交时刻的原始占有人
            if nxt is None or nxt not in moving_set:
                return None  # 不是环（是链尾）
            cur = nxt
        if cur != start:
            return None
        return cyc

    processed = set()

    # 1) 链组件：从“目标初始为空”的尾端开始反向发射
    #    找所有链尾移动者 r：其目标在提交时无人占用。
    chain_tails = []
    for t in sorted(moving):
        if t in processed:
            continue
        tgt = target_seat[t]
        if blocked_owner.get(tgt) is None:
            chain_tails.append(t)
    for tail in chain_tails:
        # 沿“谁的目标是我现在的座位”反向找整条链，按 尾->头 发射
        chain_rev = []  # 从尾到头的顺序
        cur = tail
        seen = set()
        while cur and cur not in seen:
            seen.add(cur)
            chain_rev.append(cur)
            processed.add(cur)
            # 前驱 p：target_seat[p] == current_seat[cur]
            pred = next((p for p in moving if p not in processed and
                         target_seat[p] == current_seat[cur]), None)
            if pred is None:
                break
            cur = pred
        # chain_rev[0] 是尾（目标空），依次发射即可（每步终点已被前一步腾空）
        for t in chain_rev:
            src = sim_ticket_seat[t]
            dst = target_seat[t]
            if not seat_free_in_sim(dst) and sim_owner.get(dst) != t:
                # 理论上由顺序保证；兜底报障碍
                obstacles.append({"code": "sequence_destination_busy",
                                  "message": f"链序列中 {t} 移入 {pos_map[dst]['seat_code']} 时该位仍有人",
                                  "ticket_id": t, "dest_seat_code": pos_map[dst]["seat_code"]})
                return moves, obstacles
            emit(t, src, dst)

    # 2) 环组件：每个环用一个合适的空临时位打断
    for t in sorted(moving):
        if t in processed:
            continue
        cyc = cycle_of(t)
        if not cyc:
            # 剩余的应已被链处理；若因顺序漏网，按链处理一次
            continue
        for c in cyc:
            processed.add(c)
        # 选择打断成员：优先普通需求成员（任意临时位可用）；否则需无障碍临时位
        def temp_candidates(need_acc_flag):
            out = []
            for sid_, p in pos_map.items():
                if p["kind"] != "temporary" or sid_ in closed_seat_ids:
                    continue
                if not seat_free_in_sim(sid_):
                    continue
                if need_acc_flag and p["accessibility"] != "accessible":
                    continue
                out.append(p)
            return sorted(out, key=lambda p: p["seat_code"])

        break_member = None
        chosen_temp = None
        for c in sorted(cyc):
            cands = temp_candidates(bool(need_acc.get(c)))
            if cands:
                break_member, chosen_temp = c, cands[0]
                break
        if chosen_temp is None:
            avail_temps = [{"seat_code": p["seat_code"], "accessibility": p["accessibility"],
                            "occupied": not seat_free_in_sim(p["id"])}
                           for p in sorted(pos_map.values(), key=lambda x: x["seat_code"])
                           if p["kind"] == "temporary"]
            obstacles.append({
                "code": "no_suitable_temp_buffer",
                "message": "整组中存在座位互换环，但当前没有满足需求的空闲临时位可作周转缓冲；"
                           "可先安排链上观众腾出临时位、登记新临时位或封座调整后重试",
                "cycle_ticket_ids": cyc,
                "available_temporary_positions": avail_temps})
            return moves, obstacles

        # 环序重排为 [c0 打断者, c1, ...]，使 target[ci] == current[c_{i+1}]
        order = [break_member]
        cur = break_member
        while True:
            nxt = blocked_owner.get(target_seat[cur])
            if nxt == break_member or nxt is None:
                break
            order.append(nxt)
            cur = nxt
        # 校验环完整
        if len(order) != len(cyc) or set(order) != set(cyc):
            obstacles.append({"code": "cycle_build_failed", "message": "互换环构造失败",
                             "cycle": cyc, "order": order})
            return moves, obstacles

        c0 = order[0]
        # 第一步：c0 -> 临时位
        emit(c0, sim_ticket_seat[c0], chosen_temp["id"])
        # 倒序发射 c_{k-1} ... c1 到各自最终目标（每步终点刚被上一发射者腾空）
        for c in reversed(order[1:]):
            emit(c, sim_ticket_seat[c], target_seat[c])
        # 最后：c0 从临时位 -> 其最终目标（= order[1] 的原现位，已腾空）
        emit(c0, chosen_temp["id"], target_seat[c0])

    # 3) 校验模拟终态
    for t in participants:
        if sim_ticket_seat.get(t) != target_seat[t]:
            obstacles.append({"code": "plan_verification_failed",
                              "message": f"规划结束后观众 #{t} 未到达目标",
                              "ticket_id": t})
    return moves, obstacles


def submit_plan(conn, sid, d):
    sid = int(sid)
    sheet = get_sheet_row(conn, sid)
    require_enabled(conn, sid)
    request_no = str(d.get("request_no") or "").strip()
    if not request_no:
        seat_error(400, "missing_request_no",
                   "整组派发必须携带 request_no（派发幂等键；响应丢失后凭它取回同一次安排）")
    if len(request_no) > 128:
        seat_error(400, "bad_request_no", "request_no 最长 128 字符")
    replay, req_hash = ledger_replay_or_conflict(conn, request_no, "plan", sid, d)
    if replay is not None:
        return {**replay, "idempotent": True}

    raw_targets = d.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        seat_error(400, "bad_targets", "targets 必须是非空数组（每人一项目标座位）")

    positions = {p["id"]: dict(p) for p in conn.execute(
        "SELECT * FROM seat_positions WHERE sheet_id=?", (sid,))}
    closures = closure_map(conn, sid)
    by_ticket_link, by_seat_link = active_links(conn, sid)
    all_tickets = {t["id"]: dict(t) for t in conn.execute(
        "SELECT * FROM tickets WHERE sheet_id=?", (sid,))}

    # ---- 解析与逐项校验（两阶段：先解析全部目标，再判定“目标被谁持有”，
    #      因为链/环中目标本就由同组另一名参与者暂时占用）
    targets = {}          # ticket_id -> seat_id
    target_specs = []     # 规范化留档
    obstacles = []
    parsed = []           # [{i, ticket, pos, reasons}]
    seen_tickets, seen_seats = set(), set()
    for i, item in enumerate(raw_targets):
        if not isinstance(item, dict):
            seat_error(400, "bad_target", f"targets[{i}] 必须是对象")
        tref = item.get("ticket_no", item.get("ticket_id"))
        if tref is None:
            seat_error(400, "missing_target_ticket", f"targets[{i}] 缺少 ticket_no/ticket_id")
        ticket = resolve_ticket(conn, tref, sheet_id=sid, field=f"targets[{i}].ticket")
        if ticket["id"] in seen_tickets:
            seat_error(400, "duplicate_plan_participant",
                       f"同一张票在整组目标中出现多次: {ticket['ticket_no']}",
                       ticket_no=ticket["ticket_no"])
        seen_tickets.add(ticket["id"])
        sref = item.get("seat_code", item.get("seat_id"))
        try:
            pos = resolve_position(conn, sid, sref, field=f"targets[{i}].seat")
        except SeatError as e:
            if e.code == 404:
                obstacles.append({"index": i, "code": "target_seat_not_found",
                                  "message": str(e.payload.get("message")), "seat_ref": sref})
                parsed.append({"i": i, "ticket": ticket, "pos": None, "reasons": []})
                continue
            raise
        if pos["id"] in seen_seats:
            seat_error(409, "duplicate_target_seat",
                       f"目标座位互不重复，但 {pos['seat_code']} 被多名观众指定",
                       seat_code=pos["seat_code"])
        seen_seats.add(pos["id"])
        reasons = []
        if pos["kind"] != "permanent":
            reasons.append({"code": "target_must_be_permanent",
                            "message": f"整组目标必须是开放常设座位，{pos['seat_code']} 是临时周转位"})
        if pos["id"] in closures:
            reasons.append({"code": "target_seat_closed",
                            "message": f"目标位 {pos['seat_code']} 已封座，不能作为目标"})
        if ticket["accessibility_required"] and pos["accessibility"] != "accessible":
            reasons.append({"code": "accessibility_mismatch",
                            "message": f"票 {ticket['ticket_no']} 需要无障碍位，"
                                       f"目标 {pos['seat_code']} 是普通位"})
        if ticket["status"] != "checked_in":
            reasons.append({"code": "participant_not_checked_in",
                            "message": f"整组换座只面向已入场观众；票 {ticket['ticket_no']} "
                                       f"状态为 {ticket['status']}",
                            "ticket_no": ticket["ticket_no"], "ticket_status": ticket["status"]})
        parsed.append({"i": i, "ticket": ticket, "pos": pos, "reasons": reasons})
        targets[ticket["id"]] = pos["id"]
        target_specs.append({"ticket_id": ticket["id"], "ticket_no": ticket["ticket_no"],
                             "seat_position_id": pos["id"], "seat_code": pos["seat_code"],
                             "accessibility": pos["accessibility"], "kind": pos["kind"]})

    # 第二阶段：目标当前被持有情况。持有者是同组参与者 => 链/环依赖，交给规划器排序；
    # 持有者是未参与的观众/预留 => 障碍（未参与的占用与预留必须保留）。
    for entry in parsed:
        ticket, pos = entry["ticket"], entry["pos"]
        if pos is None:
            continue
        holder = by_seat_link.get(pos["id"])
        if holder is not None and holder["ticket_id"] != ticket["id"] and \
                holder["ticket_id"] not in targets:
            ht = all_tickets.get(holder["ticket_id"])
            entry["reasons"].append(
                {"code": "target_seat_held_by_other",
                 "message": f"目标位 {pos['seat_code']} 当前由未参与本组的 "
                            f"{ht['ticket_no'] if ht else holder['ticket_id']} "
                            f"（{holder['status']}）持有；未参与的预留和占用须保留，"
                            "如需要联动请把该观众加入本组",
                 "holder_ticket_no": ht["ticket_no"] if ht else None,
                 "link_status": holder["status"]})
        if entry["reasons"]:
            obstacles.append({"index": entry["i"], "ticket_no": ticket["ticket_no"],
                              "seat_code": pos["seat_code"], "reasons": entry["reasons"]})

    # ---- 覆盖义务：所有仍在封闭位/临时位上的已入场观众必须在本组
    displaced = []
    for t in conn.execute(
            "SELECT t.* FROM tickets t JOIN seat_ticket_seats l ON l.ticket_id=t.id "
            "WHERE t.sheet_id=? AND t.status='checked_in' AND l.status='occupied'",
            (sid,)):
        t = dict(t)
        link = by_ticket_link.get(t["id"])
        if link is None:
            continue
        pos = positions.get(link["seat_position_id"])
        why = None
        if link["seat_position_id"] in closures:
            why = "closed"
        elif pos and pos["kind"] == "temporary":
            why = "temporary"
        if why:
            displaced.append({"ticket_id": t["id"], "ticket_no": t["ticket_no"],
                               "current_seat_code": pos["seat_code"] if pos else None,
                               "reason": why})
    missing_coverage = [d for d in displaced if d["ticket_id"] not in targets]
    if missing_coverage:
        obstacles.append({"code": "uncovered_displaced_audience",
                          "message": "整组目标必须覆盖所有仍在封闭位置或临时位上的已入场观众",
                          "missing": missing_coverage})

    # ---- 已有未结清计划：更换安排必须等指令结清
    active_plan = conn.execute(
        "SELECT p.* FROM seat_plans p WHERE p.sheet_id=? AND EXISTS "
        "(SELECT 1 FROM seat_moves m WHERE m.plan_id=p.id AND m.state='issued') "
        "ORDER BY p.id DESC LIMIT 1", (sid,)).fetchone()
    if active_plan is not None:
        open_n = conn.execute(
            "SELECT COUNT(*) FROM seat_moves WHERE plan_id=? AND state='issued'",
            (active_plan["id"],)).fetchone()[0]
        obstacles.append({"code": "active_plan_unsettled",
                          "message": f"场次已有安排 {active_plan['plan_no']} 尚有 {open_n} 条"
                                     "指令未确认；待指令结清后才能更换整组安排（从实际位置继续）",
                          "active_plan_no": active_plan["plan_no"], "open_move_count": open_n})

    if obstacles:
        seat_error(409, "plan_rejected",
                   "整组安排未能安全接受：未写入任何计划或指令，请按障碍调整后用新请求号重试",
                   obstacles=obstacles, accepted=False)

    # ---- 当前实际位置（参与者必须都有 occupied linkage）
    current_seat, need_acc = {}, {}
    for tid, dst in targets.items():
        link = by_ticket_link.get(tid)
        t = all_tickets[tid]
        need_acc[tid] = bool(t["accessibility_required"])
        if link is None or link["status"] != "occupied":
            seat_error(409, "plan_participant_without_actual_seat",
                       f"参与者 {t['ticket_no']} 没有已入场实际座位记录",
                       ticket_no=t["ticket_no"])
        current_seat[tid] = link["seat_position_id"]

    # 全场阻挡 owner（活动 linkage）；规划器模拟时非参与人不可动
    blocked_owner = {sid_: lk["ticket_id"] for sid_, lk in by_seat_link.items()}

    participants = sorted(targets.keys())
    move_specs, plan_obstacles = _build_plan_sequence(
        participants, current_seat, targets, positions, need_acc, blocked_owner,
        closed_seat_ids=set(closures.keys()))
    if plan_obstacles:
        for ob in plan_obstacles:
            if "cycle_ticket_ids" in ob:
                ob["cycle_ticket_nos"] = [all_tickets[c]["ticket_no"]
                                           for c in ob["cycle_ticket_ids"] if c in all_tickets]
        seat_error(409, "plan_not_feasible",
                   "整组移动无法在现有位置与临时位条件下安全完成",
                   obstacles=plan_obstacles, accepted=False)

    # ---- 落库：plan + 稳定编号指令（一个事务）
    ts = seat_now()
    pn_seq = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM seat_plans").fetchone()[0]
    plan_no = f"SP-{seat_date()}-{pn_seq:04d}"
    pid = conn.execute(
        "INSERT INTO seat_plans(plan_no,sheet_id,request_no,request_hash,request_json,"
        "targets_json,dispatch_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
        (plan_no, sid, request_no, req_hash,
         json.dumps(d, ensure_ascii=False),
         json.dumps(target_specs, ensure_ascii=False), "{}", ts)).lastrowid

    moves_out = []
    for seq, spec in enumerate(move_specs, start=1):
        src_pos = positions[spec["source_id"]]
        dst_pos = positions[spec["dest_id"]]
        t = all_tickets[spec["ticket_id"]]
        move_no = f"MV-{seat_date()}-{pid:04d}-{seq:02d}"
        conn.execute(
            "INSERT INTO seat_moves(move_no,plan_id,sheet_id,seq,ticket_id,ticket_no,"
            "source_position_id,dest_position_id,source_code,dest_code,state,issued_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,'issued',?)",
            (move_no, pid, sid, seq, t["id"], t["ticket_no"],
             src_pos["id"], dst_pos["id"], src_pos["seat_code"], dst_pos["seat_code"], ts))
        conn.execute(
            "INSERT INTO seat_events(sheet_id,ticket_id,seat_position_id,event_type,move_no,"
            "request_no,detail_json,created_at) VALUES(?,?,?, 'move_issued',?,?,?,?)",
            (sid, t["id"], dst_pos["id"], move_no, request_no,
             json.dumps({"seq": seq, "source": src_pos["seat_code"],
                         "destination": dst_pos["seat_code"]}, ensure_ascii=False), ts))
        moves_out.append({"move_no": move_no, "seq": seq, "ticket_no": t["ticket_no"],
                          "ticket_id": t["id"],
                          "source": {"seat_code": src_pos["seat_code"],
                                     "seat_id": src_pos["id"]},
                          "destination": {"seat_code": dst_pos["seat_code"],
                                          "seat_id": dst_pos["id"]},
                          "state": "issued"})

    result = {
        "accepted": True, "idempotent": False, "plan_no": plan_no, "sheet_id": sid,
        "request_no": request_no, "issued_at": ts,
        "participant_count": len(participants),
        "move_count": len(moves_out),
        "moves": moves_out,
        "message": f"整组安排已接受并发出 {len(moves_out)} 条稳定编号指令；"
                   "按 seq 顺序与现场实际逐人确认，指令两端在结清前均已锁定",
    }
    # 提交前组装完整进展视图并一并固化到派发留档与幂等台账，
    # 使响应丢失/重启后凭 request_no 取回的就是同一次派发的完整结果。
    progress = plan_progress(conn, pid)
    result["progress"] = progress
    conn.execute("UPDATE seat_plans SET dispatch_json=? WHERE id=?",
                 (json.dumps(result, ensure_ascii=False), pid))
    ledger_store(conn, request_no, "plan", sid, d, result, req_hash)
    conn.commit()
    return result


# ---------------------------------------------------------------- 确认

def confirm_move(conn, move_no, d):
    if not isinstance(d, dict):
        seat_error(400, "bad_request", "请求体必须是 JSON 对象")
    request_no = str(d.get("request_no") or "").strip()
    if not request_no:
        seat_error(400, "missing_request_no",
                   "移动确认必须携带 request_no（确认幂等键；响应丢失后凭它取回同一结果）")
    replay, _ = ledger_replay_or_conflict(conn, request_no, "confirm", None, d)
    # ledger 行的 sheet_id 允许为空，回放时不按场次过滤；上面函数已按 request_no 全局查
    if replay is not None:
        return {**replay, "idempotent": True}
    m = conn.execute("SELECT * FROM seat_moves WHERE move_no=?", (str(move_no),)).fetchone()
    if m is None:
        seat_error(404, "move_not_found", f"移动指令不存在: {move_no}", move_no=move_no)
    m = dict(m)
    outcome = str(d.get("outcome") or d.get("result") or "").strip()
    if outcome in ("arrived", "arrive", "confirmed", "done"):
        outcome = "arrived"
    elif outcome in ("cancelled", "canceled", "no_move", "not_moved", "abandon"):
        outcome = "cancelled"
    else:
        seat_error(400, "bad_confirm_outcome",
                   "outcome 必须是 arrived（已到达）或 cancelled（没有移动且此后不执行）",
                   got=d.get("outcome"))
    ts = seat_now()

    if m["state"] != "issued":
        # 重复/迟到确认：终态指令绝不重复应用，更不能挪动已执行后续指令的观众
        result = {"idempotent": True, "applied": False, "outcome": m["confirm_outcome"],
                  "message": f"指令 {m['move_no']} 已是终态 {m['state']}，"
                             "重复确认忽略，当前实际位置以最新确认结果为准",
                  "move": move_view(conn, m),
                  "plan": plan_progress(conn, m["plan_id"])}
        ledger_store(conn, request_no, "confirm", m["sheet_id"], d, result)
        conn.commit()
        return result

    link = conn.execute("SELECT * FROM seat_ticket_seats WHERE ticket_id=?",
                        (m["ticket_id"],)).fetchone()
    if link is None or link["status"] != "occupied":
        seat_error(409, "confirm_ticket_not_occupied",
                   f"指令 {m['move_no']} 对应票 {m['ticket_no']} 没有实际占用记录",
                   move_no=m["move_no"])
    if link["seat_position_id"] != m["source_position_id"]:
        cur = conn.execute("SELECT seat_code FROM seat_positions WHERE id=?",
                           (link["seat_position_id"],)).fetchone()
        seat_error(409, "move_source_not_current",
                   f"观众 {m['ticket_no']} 当前在 {cur['seat_code'] if cur else link['seat_position_id']}，"
                   f"不是指令起点 {m['source_code']}；该指令的前置/后续移动已改变实际位置，"
                   "不能按旧指令确认",
                   move_no=m["move_no"], expected_source=m["source_code"],
                   current_seat_code=cur["seat_code"] if cur else None)

    if outcome == "arrived":
        holder = conn.execute(
            "SELECT l.ticket_id, t.ticket_no FROM seat_ticket_seats l "
            "JOIN tickets t ON t.id=l.ticket_id "
            "WHERE l.seat_position_id=? AND l.status IN ('reserved','occupied')",
            (m["dest_position_id"],)).fetchone()
        if holder is not None and holder["ticket_id"] != m["ticket_id"]:
            seat_error(409, "move_destination_occupied",
                       f"指令 {m['move_no']} 终点 {m['dest_code']} 仍由 "
                       f"票 {holder['ticket_no']} 持有；请先完成其前置移动再确认本指令",
                       move_no=m["move_no"], dest_seat_code=m["dest_code"],
                       holder_ticket_no=holder["ticket_no"])
        dest_closed = bool(conn.execute(
            "SELECT 1 FROM seat_closures WHERE seat_position_id=?",
            (m["dest_position_id"],)).fetchone())
        conn.execute("UPDATE seat_ticket_seats SET seat_position_id=?, updated_at=? "
                     "WHERE ticket_id=? AND status='occupied'",
                     (m["dest_position_id"], ts, m["ticket_id"]))
        conn.execute(
            "UPDATE seat_moves SET state='arrived', confirmed_at=?, confirm_request_no=?, "
            "confirm_outcome='arrived', confirm_note=? WHERE id=?",
            (ts, request_no, d.get("note"), m["id"]))
        conn.execute(
            "INSERT INTO seat_events(sheet_id,ticket_id,seat_position_id,event_type,move_no,"
            "request_no,detail_json,created_at) VALUES(?,?,?, 'move_arrived',?,?,?,?)",
            (m["sheet_id"], m["ticket_id"], m["dest_position_id"], m["move_no"], request_no,
             json.dumps({"source": m["source_code"], "destination": m["dest_code"],
                         "destination_closed_at_confirm": dest_closed,
                         "note": d.get("note")}, ensure_ascii=False), ts))
        applied_msg = (f"已确认 {m['ticket_no']} 到达 {m['dest_code']}")
        if dest_closed:
            applied_msg += "；注意终点在派发后已封座，该观众落在封闭位置，需在安排结清后继续处置"
        result = {"idempotent": False, "applied": True, "outcome": "arrived",
                  "destination_closed": dest_closed, "message": applied_msg,
                  "move": None, "plan": None}  # 占位，提交后用新连接视图填充
        conn.commit()
        mv = move_view(conn, conn.execute("SELECT * FROM seat_moves WHERE id=?",
                                          (m["id"],)).fetchone())
        prog = plan_progress(conn, m["plan_id"])
        result["move"] = mv
        result["plan"] = prog
        ledger_store(conn, request_no, "confirm", m["sheet_id"], d, result)
        conn.commit()
        return result

    # cancelled：不改动任何位置
    conn.execute(
        "UPDATE seat_moves SET state='cancelled', confirmed_at=?, confirm_request_no=?, "
        "confirm_outcome='cancelled', confirm_note=? WHERE id=?",
        (ts, request_no, d.get("note"), m["id"]))
    conn.execute(
        "INSERT INTO seat_events(sheet_id,ticket_id,seat_position_id,event_type,move_no,"
        "request_no,detail_json,created_at) VALUES(?,?,?, 'move_cancelled',?,?,?,?)",
        (m["sheet_id"], m["ticket_id"], m["source_position_id"], m["move_no"], request_no,
         json.dumps({"source": m["source_code"], "destination": m["dest_code"],
                     "note": d.get("note")}, ensure_ascii=False), ts))
    result = {"idempotent": False, "applied": True, "outcome": "cancelled",
              "message": f"已登记指令 {m['move_no']} 没有移动且此后不再执行；"
                         "相关端点锁随该指令结清而释放，可在全部指令结清后更换整组安排",
              "move": None, "plan": None}
    conn.commit()
    mv = move_view(conn, conn.execute("SELECT * FROM seat_moves WHERE id=?",
                                      (m["id"],)).fetchone())
    prog = plan_progress(conn, m["plan_id"])
    result["move"] = mv
    result["plan"] = prog
    ledger_store(conn, request_no, "confirm", m["sheet_id"], d, result)
    conn.commit()
    return result


# ---------------------------------------------------------------- 进展与查座视图

def plan_progress(conn, plan_id):
    p = conn.execute("SELECT * FROM seat_plans WHERE id=?", (plan_id,)).fetchone()
    if p is None:
        seat_error(404, "plan_not_found", f"换座安排不存在: #{plan_id}", plan_id=plan_id)
    p = dict(p)
    targets = json.loads(p["targets_json"])
    moves = [move_view(conn, r) for r in conn.execute(
        "SELECT * FROM seat_moves WHERE plan_id=? ORDER BY seq", (plan_id,))]
    counts = {"issued": 0, "arrived": 0, "cancelled": 0}
    for mv in moves:
        counts[mv["state"]] += 1
    positions = {r["id"]: dict(r) for r in conn.execute(
        "SELECT * FROM seat_positions WHERE sheet_id=?", (p["sheet_id"],))}
    closures = closure_map(conn, p["sheet_id"])
    by_ticket, _ = active_links(conn, p["sheet_id"])

    participants = []
    blockers = []
    for tg in targets:
        tid = tg["ticket_id"]
        link = by_ticket.get(tid)
        cur_code = None
        at_target = False
        if link is not None:
            cur_pos = positions.get(link["seat_position_id"])
            cur_code = cur_pos["seat_code"] if cur_pos else None
            at_target = link["seat_position_id"] == tg["seat_position_id"]
        tgt_closed = tg["seat_position_id"] in closures
        participants.append({**tg, "current_seat_code": cur_code, "at_target": at_target,
                            "target_closed_now": tgt_closed})
        if not at_target:
            blockers.append({"code": "participant_not_at_target",
                             "message": f"观众 {tg['ticket_no']} 最后确认在 "
                                        f"{cur_code or '无记录'}，尚未到达目标 {tg['seat_code']}",
                             "ticket_no": tg["ticket_no"],
                             "current_seat_code": cur_code,
                             "target_seat_code": tg["seat_code"]})
        if tgt_closed and at_target:
            blockers.append({"code": "spectator_on_closed_target",
                             "message": f"观众 {tg['ticket_no']} 已在目标 "
                                        f"{tg['seat_code']}，但该位派发后被封座，仍需继续处置",
                             "ticket_no": tg["ticket_no"], "seat_code": tg["seat_code"]})
        elif tgt_closed:
            blockers.append({"code": "target_now_closed",
                             "message": f"目标位 {tg['seat_code']} 派发后已封座",
                             "ticket_no": tg["ticket_no"], "seat_code": tg["seat_code"]})
    for mv in moves:
        if mv["state"] == "issued":
            blockers.append({"code": "move_pending_confirmation",
                             "message": f"指令 {mv['move_no']}（{mv['ticket_no']} "
                                        f"{mv['source']['seat_code']}→"
                                        f"{mv['destination']['seat_code']}）尚未确认",
                             "move_no": mv["move_no"], "seq": mv["seq"],
                             "ticket_no": mv["ticket_no"],
                             "source_code": mv["source"]["seat_code"],
                             "dest_code": mv["destination"]["seat_code"],
                             "executable_now": mv["executable_now"]})
        elif mv["state"] == "cancelled":
            blockers.append({"code": "move_cancelled",
                             "message": f"指令 {mv['move_no']} 已确认不执行（"
                                        f"{mv['ticket_no']}）",
                             "move_no": mv["move_no"], "ticket_no": mv["ticket_no"]})

    # 全场范围：封闭位/临时位上的已入场观众（无论是否在本计划）
    displaced = []
    for t in conn.execute(
            "SELECT t.* FROM tickets t JOIN seat_ticket_seats l ON l.ticket_id=t.id "
            "WHERE t.sheet_id=? AND t.status='checked_in' AND l.status='occupied' "
            "ORDER BY t.id", (p["sheet_id"],)):
        t = dict(t)
        link = by_ticket.get(t["id"])
        if link is None:
            continue
        pos = positions.get(link["seat_position_id"])
        reason = None
        if link["seat_position_id"] in closures:
            reason = "closed"
        elif pos and pos["kind"] == "temporary":
            reason = "temporary"
        if reason:
            displaced.append({"ticket_id": t["id"], "ticket_no": t["ticket_no"],
                              "seat_id": link["seat_position_id"],
                              "seat_code": pos["seat_code"] if pos else None,
                              "reason": reason})
            if reason == "closed":
                blockers.append({"code": "spectator_on_closed_seat",
                                 "message": f"观众 {t['ticket_no']} 目前在封闭位 "
                                            f"{pos['seat_code']}，须妥善安置后才能报完成",
                                 "ticket_no": t["ticket_no"], "seat_code": pos["seat_code"]})
            else:
                blockers.append({"code": "spectator_on_temporary_seat",
                                 "message": f"观众 {t['ticket_no']} 目前在临时周转位 "
                                            f"{pos['seat_code']}，须移到开放常设目标",
                                 "ticket_no": t["ticket_no"], "seat_code": pos["seat_code"]})

    settled = counts["issued"] == 0
    all_at_target = all(x["at_target"] for x in participants)
    all_targets_open = all(not x["target_closed_now"] for x in participants)
    complete = settled and all_at_target and all_targets_open and not displaced
    return {
        "plan_no": p["plan_no"], "plan_id": p["id"], "sheet_id": p["sheet_id"],
        "request_no": p["request_no"], "created_at": p["created_at"],
        "status": "completed" if complete else ("settled" if settled else "active"),
        "settled": settled, "completion_eligible": complete,
        "counts": counts,
        "targets": participants,
        "moves": moves,
        "next_executable_moves": [m["move_no"] for m in moves if m["executable_now"]],
        "displaced_audience": displaced,
        "blockers": blockers,
        "completion_rule": "全部参与者实际到达仍开放的目标，且所有受封座/临时位影响的"
                           "已入场观众均已妥善安置",
    }


def seat_plan_view_by_no(conn, plan_no):
    p = conn.execute("SELECT id FROM seat_plans WHERE plan_no=?", (str(plan_no),)).fetchone()
    if p is None:
        seat_error(404, "plan_not_found", f"换座安排不存在: {plan_no}", plan_no=plan_no)
    return plan_progress(conn, p["id"])


def seat_move_view_by_no(conn, move_no):
    m = conn.execute("SELECT * FROM seat_moves WHERE move_no=?", (str(move_no),)).fetchone()
    if m is None:
        seat_error(404, "move_not_found", f"移动指令不存在: {move_no}", move_no=move_no)
    return move_view(conn, m)


def seat_sheet_view(conn, sid):
    sid = int(sid)
    sheet = get_sheet_row(conn, sid)
    en = require_enabled(conn, sid)
    closures = closure_map(conn, sid)
    locks = endpoint_locks(conn, sid)
    _, links_by_seat = active_links(conn, sid)
    positions = [position_view(conn, r, closures, locks, links_by_seat)
                 for r in conn.execute(
                     "SELECT * FROM seat_positions WHERE sheet_id=? ORDER BY id", (sid,))]
    latest = conn.execute("SELECT id FROM seat_plans WHERE sheet_id=? ORDER BY id DESC LIMIT 1",
                          (sid,)).fetchone()
    progress = plan_progress(conn, latest["id"]) if latest else None
    summary = {
        "position_count": len(positions),
        "permanent_count": sum(1 for p in positions if p["kind"] == "permanent"),
        "temporary_count": sum(1 for p in positions if p["kind"] == "temporary"),
        "accessible_count": sum(1 for p in positions if p["accessibility"] == "accessible"),
        "closed_count": len(closures),
        "occupied_count": sum(1 for p in positions if p["holder"] and
                              p["holder"]["link_status"] == "occupied"),
        "reserved_count": sum(1 for p in positions if p["holder"] and
                               p["holder"]["link_status"] == "reserved"),
        "locked_endpoint_count": len(locks),
        "available_count": sum(1 for p in positions if p["available_for_new_arrangement"]),
        "active_plan_no": progress["plan_no"] if progress and progress["status"] == "active"
                          else None,
        "completion_eligible": progress["completion_eligible"] if progress else True,
    }
    return {
        "sheet_id": sid, "sheet_no": sheet["sheet_no"], "title": sheet["title"],
        "seat_management_enabled": True, "enabled_at": en["enabled_at"],
        "enable_request_no": en["request_no"],
        "positions": positions,
        "closures": [closure_view(c) for c in sorted(closures.values(),
                                                     key=lambda c: c["registered_at"])],
        "summary": summary,
        "latest_plan": progress,
    }


def seat_progress_view(conn, sid):
    sid = int(sid)
    get_sheet_row(conn, sid)
    require_enabled(conn, sid)
    latest = conn.execute("SELECT id FROM seat_plans WHERE sheet_id=? ORDER BY id DESC LIMIT 1",
                          (sid,)).fetchone()
    if latest is None:
        return {"sheet_id": sid, "plan": None,
                "message": "尚未提交整组换座安排；可用 GET /api/seats/sheets/{id} 查座"}
    return {"sheet_id": sid, "plan": plan_progress(conn, latest["id"])}


def seat_list_plans(conn, sid):
    sid = int(sid)
    get_sheet_row(conn, sid)
    require_enabled(conn, sid)
    out = []
    for r in conn.execute("SELECT id FROM seat_plans WHERE sheet_id=? ORDER BY id", (sid,)):
        pr = plan_progress(conn, r["id"])
        out.append({"plan_no": pr["plan_no"], "request_no": pr["request_no"],
                    "created_at": pr["created_at"], "status": pr["status"],
                    "completion_eligible": pr["completion_eligible"],
                    "move_counts": pr["counts"], "blocker_count": len(pr["blockers"])})
    return out
