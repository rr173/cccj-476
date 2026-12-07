#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
社区剧院 · 现场封座换座 HTTP 端到端可复跑示例（纯标准库，与 server.py 配套）。

剧情（全部走真实 HTTP + 真实子进程 + 同一 SQLite，含一次杀进程重启与真实线程竞争）：
  0. 沿用剪辑域造 valid 交片、放映控制建 3 张放映单：
     XF-SEAT-LIVE（主场）、XF-SEAT-OFF（不启用座位管理的对照场）、
     XF-SEAT-CYCLE（只有两个常设位、无临时位的互换对照场）；登记团体与一笔资助。
  1. 主场出 14 张票（含 4 张无障碍需求票）；启用前先核销 7 名老观众（P1..P7），
     启用时一次性登记他们在 A-01..A-05 / T-01 / T-02 的实际座位。
  2. 启用校验：漏登记 / 无障碍错位均 409 且不留任何写入；成功启用后同号重放幂等、
     同号改内容 409。
  3. 启用后原核销入口的座位门禁：无预留 409；无障碍需求只能分配无障碍位；
     临时位不可预留；分配/改派/重复分配；V2 出票预留 A-06 后交回 -> 预留释放，
     原票号与资助结算逐笔保留；V1/V3 凭预留核销转实际占用。
  4. 场务登记封 A-04（独立事实，立即生效；幂等/冲突）；封座阻断新分配与新目标。
  5. 四类失败整组安排：漏覆盖封闭/临时观众、目标重复、目标已封、目标被未参与预留
     持有；对照场无临时位互换 -> plan_not_feasible 且给出障碍；未启用场座位接口 409、
     原核销不受影响。
  6. 主线 PLAN-001：覆盖 P4(封 A-04)、P5(临时 T-01)、P6(无障碍临时 T-02)，
     并含 P1/P2 互换。服务给出 6 条稳定编号指令（3 条链 + 互换环借 T-01 缓冲）；
     同号重放取回同一派发、同号改内容冲突；未确认端点锁定（锁 A-10 的分配被拒、
     未涉及的 A-12 仍可分配并核销入场）；乱序确认被顺序守卫拒绝。
  7. 三个互不冲突的链指令用真实线程 + Barrier 并发确认，全部如实落账。
  8. 派发后封 A-02：P2 从封闭起点移出、竞争确认恰一成一幂等；P1 被如实确认进入
     已封的 A-02（destination_closed），进展判定未完成并列出封闭位观众。
  9. PLAN-002：P1 迁出封闭位到 A-14；P7 联动到 A-13 的指令被场务确认“没有移动且
     此后不执行”（cancelled）；用新请求号重复确认 PLAN-001 旧指令，观众不被挪回。
 10. 杀进程重启：PLAN-001/PLAN-002/确认回执凭 request_no 原样取回，指令状态存续；
     重启后提交 PLAN-003 让 P7 从实际位置完成到 A-13，全场达成完成判定。
 11. 查座/进展/单指令/票座/请求回执接口核对；原票务、资助、剪辑域、放映控制回归。

运行：python3 -I demo_seats.py   （自动起服务 127.0.0.1:8747，独立库
      demo_seat_data/theater_seats.db，每次删除重建；结束自动关服务）
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = "http://127.0.0.1:8747"
PORT = 8747
DATA_DIR = os.path.join(HERE, "demo_seat_data")
DB = os.path.join(DATA_DIR, "theater_seats.db")
LOG = os.path.join(DATA_DIR, "server.log")


# ---------------------------------------------------------------- HTTP 工具
def http(method, path, payload=None, timeout=20):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            body = {}
        return e.code, body
    except OSError as e:
        raise RuntimeError(f"HTTP 请求失败 {method} {path}: {e}") from e


def section(title):
    print("\n" + "=" * 88 + f"\n{title}\n" + "=" * 88)


def check(name, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))
    if not cond:
        check.failed += 1
check.failed = 0


def wait_health():
    for _ in range(80):
        try:
            code, _ = http("GET", "/api/health", timeout=3)
            if code == 200:
                return
        except RuntimeError:
            pass
        time.sleep(0.1)
    raise RuntimeError("服务未在限定时间内就绪")


def start_server(logf):
    env = dict(os.environ, THEATER_DB=DB, THEATER_PORT=str(PORT),
               THEATER_HOST="127.0.0.1", PYTHONDONTWRITEBYTECODE="1")
    return subprocess.Popen(
        [sys.executable, "-I", os.path.join(HERE, "server.py")],
        env=env, cwd=HERE, stdout=logf, stderr=subprocess.STDOUT, text=True)


def stop_server(proc):
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=6)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def concurrent(calls):
    """calls: [lambda -> (code, body)]；Barrier 齐发，按序返回结果。"""
    results = [None] * len(calls)
    barrier = threading.Barrier(len(calls))

    def worker(i, fn):
        barrier.wait(timeout=15)
        results[i] = fn()

    threads = [threading.Thread(target=worker, args=(i, fn)) for i, fn in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=40)
    return results


def create_valid_program(tag):
    cam = http("POST", "/api/cameras", {"name": f"换座演示用机-{tag}"})[1]["id"]
    http("POST", "/api/records", {"camera_id": cam, "local_start": 100, "local_end": 300,
                                  "offset_candidates": [-10]})
    http("POST", "/api/proofs", {"camera_id": cam, "local_frame": 120, "public_frame": 110})
    aid = http("POST", "/api/actions", {"name": f"换座演示节目动作-{tag}"})[1]["id"]
    http("POST", "/api/spans", {"action_id": aid, "public_start": 100, "public_end": 199})
    code, body = http("POST", "/api/solve")
    assert code == 201 and body["status"] == "valid", (code, body)
    return body["deliverable_id"]


def create_sheet(no, title, did, dev_id):
    code, body = http("POST", "/api/show/sheets", {
        "sheet_no": no, "title": title, "deliverable_id": did,
        "outputs": [{"output_key": "main", "label": "主屏",
                     "package_digest": f"sha256:{no.lower()}-pkg",
                     "candidate_device_ids": [dev_id]}]})
    assert code == 201, (code, body)
    return body["sheet"]["id"]


def buy(gid, biz, sid, lines, max_self=10 ** 12):
    """lines: [(line_no, accessibility_required)]；返回 (code, voucher)。"""
    payload = {"biz_no": biz, "group_id": gid, "max_self_charge_cents": max_self,
               "new_tickets": [{"line_no": ln, "sheet_id": sid,
                                "face_price_cents": 20000,
                                "accessibility_required": bool(acc)}
                               for ln, acc in lines]}
    code, body = http("POST", "/api/tickets/operate", payload)
    return code, body


def nos_of(voucher):
    return [t["ticket_no"] for t in sorted(voucher["new_tickets"], key=lambda t: t["line_no"])]


def seat_get(path):
    return http("GET", "/api/seats" + path)


def seat_post(path, payload):
    return http("POST", "/api/seats" + path, payload)


def progress(sid):
    code, body = seat_get(f"/sheets/{sid}/progress")
    assert code == 200, (code, body)
    return body["plan"]


def sheet_view(sid):
    code, body = seat_get(f"/sheets/{sid}")
    assert code == 200, (code, body)
    return body


def code_of(ticket_no):
    code, body = http("GET", f"/api/tickets/{ticket_no}")
    assert code == 200, (code, body)
    return body


# ---------------------------------------------------------------- 主流程
def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(DB):
        os.remove(DB)
    logf = open(LOG, "w", encoding="utf-8")
    proc = start_server(logf)
    try:
        wait_health()
        print(f"服务已就绪：{BASE}（DB={DB}），全部走真实 HTTP")

        section("① 造 valid 交片 + 设备 + 3 张放映单；登记团体与一笔资助")
        did = create_valid_program("SEAT")
        check("剪辑域可产出 valid 交片（座位管理沿用放映单）", bool(did), f"deliverable=#{did}")
        code, dev = http("POST", "/api/show/devices",
                         {"code": "D-SEAT-LIVE", "name": "换座演示多功能终端", "kind": "generic"})
        check("放映设备登记成功", code == 201 and dev["id"], f"code={code}")
        dev_id = dev["id"]
        sid = create_sheet("XF-SEAT-LIVE", "社区剧院·临时封座换座场", did, dev_id)
        sid_off = create_sheet("XF-SEAT-OFF", "未启用座位管理对照场", did, dev_id)
        sid_cyc = create_sheet("XF-SEAT-CYCLE", "无临时位互换对照场", did, dev_id)
        check("3 张放映单建好（主场/未启用对照/无临时位对照）", all([sid, sid_off, sid_cyc]),
              f"sid={sid} off={sid_off} cyc={sid_cyc}")
        code, group = http("POST", "/api/ticket-groups",
                           {"code": "GRP-SEAT-01", "name": "社区邻里观剧团"})
        check("团体登记成功", code == 201 and group["id"], f"code={code}")
        gid = group["id"]
        code, grant = http("POST", f"/api/ticket-groups/{gid}/grants", {
            "grant_no": "ZZ-SEAT-01", "amount_cents": 60000,
            "expires_at": "2099-12-31T23:59:59+00:00", "sheet_ids": [sid],
            "note": "只补贴主场前三张票的巡展资助"})
        check("资助 ZZ-SEAT-01（600 元，限定主场）登记成功",
              code == 201 and grant["amount_cents"] == 60000, f"code={code}")

        section("② 出票：主场 11 张（P1..P7 老观众 + V1..V4）；对照场各 2 张")
        code, vmain = buy(gid, "BIZ-SEAT-BUY", sid, [
            (1, False), (2, False), (3, True), (4, False), (5, False), (6, True),
            (7, False), (8, True), (9, False), (10, False), (11, True)])
        check("主场 11 张票一次出妥(201)", code == 201 and len(vmain["new_tickets"]) == 11,
              f"code={code} {vmain.get('error', '')}")
        t = nos_of(vmain)
        P1, P2, P3, P4, P5, P6, P7 = t[0:7]
        V1, V2, V3, V4 = t[7:11]
        code, v2buy = buy(gid, "BIZ-SEAT-BUY2", sid,
                          [(12, False), (13, False), (14, False)])
        check("主场追加 3 张普通票 V5/V6/V7", code == 201 and len(v2buy["new_tickets"]) == 3)
        V5, V6, V7 = nos_of(v2buy)
        code, voff = buy(gid, "BIZ-SEAT-OFF", sid_off, [(1, False), (2, False)])
        O1, O2 = nos_of(voff)
        code, vcyc = buy(gid, "BIZ-SEAT-CYC", sid_cyc, [(1, False), (2, False)])
        C1, C2 = nos_of(vcyc)
        check("对照场票各 2 张", len(O1) == len(C1) and bool(O1 and C1))

        section("③ 启用前先核销 7 名老观众 + 对照场观众（原核销入口，座位管理尚未启用）")
        pre_checkin = {}
        for name, no in [("P1", P1), ("P2", P2), ("P3", P3), ("P4", P4),
                         ("P5", P5), ("P6", P6), ("P7", P7)]:
            code, body = http("POST", f"/api/tickets/{no}/checkin", {"sheet_id": sid})
            pre_checkin[name] = body
            check(f"启用前 {name} 核销成功且 seat=null（原流程不变）",
                  code == 200 and body.get("idempotent") is False and body.get("seat") is None,
                  f"code={code}")
        for no, sheet in ((O1, sid_off), (O2, sid_off), (C1, sid_cyc), (C2, sid_cyc)):
            code, body = http("POST", f"/api/tickets/{no}/checkin", {"sheet_id": sheet})
            assert code == 200, (no, code, body)
        check("未启用对照场 O1/O2 与无临时位场 C1/C2 核销均成功（座位门禁不生效）", True)

        section("④ 按放映单启用座位管理：登记 14 常设位 + 2 临时位（含 4 无障碍常设/1 无障碍临时）")
        positions = [
            {"seat_code": "A-01", "kind": "permanent", "accessibility": "regular"},
            {"seat_code": "A-02", "kind": "permanent", "accessibility": "regular"},
            {"seat_code": "A-03", "kind": "permanent", "accessibility": "accessible"},
            {"seat_code": "A-04", "kind": "permanent", "accessibility": "regular"},
            {"seat_code": "A-05", "kind": "permanent", "accessibility": "regular"},
            {"seat_code": "A-06", "kind": "permanent", "accessibility": "regular"},
            {"seat_code": "A-07", "kind": "permanent", "accessibility": "accessible"},
            {"seat_code": "A-08", "kind": "permanent", "accessibility": "regular"},
            {"seat_code": "A-09", "kind": "permanent", "accessibility": "accessible"},
            {"seat_code": "A-10", "kind": "permanent", "accessibility": "regular"},
            {"seat_code": "A-11", "kind": "permanent", "accessibility": "accessible"},
            {"seat_code": "A-12", "kind": "permanent", "accessibility": "regular"},
            {"seat_code": "A-13", "kind": "permanent", "accessibility": "regular"},
            {"seat_code": "A-14", "kind": "permanent", "accessibility": "regular"},
            {"seat_code": "T-01", "kind": "temporary", "accessibility": "regular"},
            {"seat_code": "T-02", "kind": "temporary", "accessibility": "accessible"},
        ]
        occupancies = [
            {"ticket_no": P1, "seat_code": "A-01"}, {"ticket_no": P2, "seat_code": "A-02"},
            {"ticket_no": P3, "seat_code": "A-03"}, {"ticket_no": P4, "seat_code": "A-04"},
            {"ticket_no": P5, "seat_code": "T-01"}, {"ticket_no": P6, "seat_code": "T-02"},
            {"ticket_no": P7, "seat_code": "A-05"},
        ]
        bad_missing = {"request_no": "SEAT-ENABLE-BAD1", "positions": positions,
                       "initial_occupancies": occupancies[:-1]}
        code, body = seat_post(f"/sheets/{sid}/enable", bad_missing)
        check("漏登记 P7 -> 409 initial_occupancy_incomplete 并列出缺失",
              code == 409 and body["error"] == "initial_occupancy_incomplete"
              and [m["ticket_no"] for m in body["missing"]] == [P7], f"code={code}")
        bad_acc = {"request_no": "SEAT-ENABLE-BAD2", "positions": positions,
                   "initial_occupancies": [
                       {"ticket_no": P1, "seat_code": "A-03"},
                       {"ticket_no": P2, "seat_code": "A-02"},
                       {"ticket_no": P3, "seat_code": "A-01"},   # 无障碍票 -> 普通位
                       {"ticket_no": P4, "seat_code": "A-04"},
                       {"ticket_no": P5, "seat_code": "T-01"},
                       {"ticket_no": P6, "seat_code": "T-02"},
                       {"ticket_no": P7, "seat_code": "A-05"}]}
        code, body = seat_post(f"/sheets/{sid}/enable", bad_acc)
        check("无障碍观众登记到普通位 -> 409 accessibility_mismatch",
              code == 409 and body["error"] == "accessibility_mismatch", f"code={code}")
        code, en = seat_post(f"/sheets/{sid}/enable",
                              {"request_no": "SEAT-ENABLE-01", "positions": positions,
                               "initial_occupancies": occupancies})
        check("启用成功 201：16 位置（14 常设/2 临时，5 无障碍）、7 实际占用",
              code == 201 and en["idempotent"] is False
              and en["summary"]["position_count"] == 16
              and en["summary"]["permanent_count"] == 14
              and en["summary"]["temporary_count"] == 2
              and en["summary"]["accessible_count"] == 5
              and en["summary"]["occupied_count"] == 7,
              f"code={code} {en.get('summary')}")
        code, en_rep = seat_post(f"/sheets/{sid}/enable",
                                 {"request_no": "SEAT-ENABLE-01", "positions": positions,
                                  "initial_occupancies": occupancies})
        check("同一启用请求号原样重放 -> 200 同一份启用结果",
              code == 200 and en_rep["idempotent"] is True
              and en_rep["enabled_at"] == en["enabled_at"], f"code={code}")
        code, en_conf = seat_post(f"/sheets/{sid}/enable",
                                  {"request_no": "SEAT-ENABLE-01", "positions": positions[:1],
                                   "initial_occupancies": []})
        check("同号改内容 -> 409 seat_request_content_conflict 并带回原结果",
              code == 409 and en_conf["error"] == "seat_request_content_conflict"
              and en_conf["original_result"]["enable_request_no"] == "SEAT-ENABLE-01",
              f"code={code}")
        # 失败的启用尝试没有留下座位/启用行
        code, sv = seat_get(f"/sheets/{sid}")
        check("失败启用无残留：位置仍为 16、启用时间来自成功请求",
              code == 200 and sv["summary"]["position_count"] == 16
              and sv["enable_request_no"] == "SEAT-ENABLE-01")

        section("⑤ 启用后的原核销门禁 + 预留分配/改派/交回释放；结算与票号保留")
        code, ci = http("POST", f"/api/tickets/{V3}/checkin", {"sheet_id": sid})
        check("V3 无预留直接核销 -> 409 seat_reservation_required（票务仍可办，门禁生效）",
              code == 409 and ci["error"] == "seat_reservation_required", f"code={code}")
        code, r = seat_post(f"/sheets/{sid}/reservations",
                            {"request_no": "RES-V1-A07", "ticket_no": V1, "seat_code": "A-07"})
        check("无障碍票 V1 分配无障碍常设 A-07 成功",
              code == 201 and r["changed"] is True
              and r["assignment"]["link"]["position"]["seat_code"] == "A-07", f"code={code} {r.get('error','')}")
        code, r2 = seat_post(f"/sheets/{sid}/reservations",
                             {"request_no": "RES-V1-A07-AGAIN", "ticket_no": V1, "seat_code": "A-07"})
        check("同票同座重复分配返回幂等状态（不产生第二预留）",
              code == 201 and r2["idempotent_state"] is True and r2["changed"] is False)
        code, ci1 = http("POST", f"/api/tickets/{V1}/checkin", {"sheet_id": sid})
        check("V1 凭合规开放预留经原核销入口入场 -> 200 且座位转实际占用 A-07",
              code == 200 and ci1["seat"]["seat_code"] == "A-07"
              and code_of(V1)["status"] == "checked_in", f"code={code}")
        code, _ = seat_post(f"/sheets/{sid}/reservations",
                            {"request_no": "RES-V2-A06", "ticket_no": V2, "seat_code": "A-06"})
        check("普通票 V2 预留 A-06", code == 201)
        code, _ = seat_post(f"/sheets/{sid}/reservations",
                            {"request_no": "RES-V4-A09", "ticket_no": V4, "seat_code": "A-09"})
        check("无障碍票 V4 预留无障碍 A-09", code == 201)
        code, bad_acc = seat_post(f"/sheets/{sid}/reservations",
                                  {"request_no": "RES-V4-A08-BAD", "ticket_no": V4,
                                   "seat_code": "A-08"})
        check("无障碍票分到普通位 A-08 -> 409 且障碍含 accessibility_mismatch",
              code == 409 and bad_acc["error"] == "seat_assignment_blocked"
              and any(o["code"] == "accessibility_mismatch" for o in bad_acc["obstacles"]),
              f"code={code}")
        code, addt = seat_post(f"/sheets/{sid}/positions",
                               {"request_no": "POS-T03",
                                "positions": [{"seat_code": "T-03", "kind": "temporary",
                                               "accessibility": "regular"}]})
        check("启用后可追加登记临时周转位 T-03", code == 201 and addt["added_position_ids"])
        code, bad_tmp = seat_post(f"/sheets/{sid}/reservations",
                                  {"request_no": "RES-V3-T03-BAD", "ticket_no": V3,
                                   "seat_code": "T-03"})
        check("临时位 T-03 不能作为预留座 -> 409 temporary_seat_not_reservable",
              code == 409 and any(o["code"] == "temporary_seat_not_reservable"
                                  for o in bad_tmp["obstacles"]), f"code={code}")
        code, r3 = seat_post(f"/sheets/{sid}/reservations",
                             {"request_no": "RES-V3-A08", "ticket_no": V3, "seat_code": "A-08"})
        check("V3 改分配常设 A-08 成功", code == 201 and r3["changed"] is True)
        code, ci3 = http("POST", f"/api/tickets/{V3}/checkin", {"sheet_id": sid})
        check("V3 凭 A-08 预留核销成功", code == 200 and ci3["seat"]["seat_code"] == "A-08")
        # V2 交回（退款办理）：预留必须在同一票务事务中释放
        code, ret = http("POST", "/api/tickets/operate",
                         {"biz_no": "BIZ-SEAT-RET-V2", "group_id": gid,
                          "return_ticket_nos": [V2], "max_self_charge_cents": 10 ** 12})
        check("V2 交回办理成功（退款）", code == 201 and ret["kind"] == "refund", f"code={code}")
        sv = sheet_view(sid)
        a06 = next(p for p in sv["positions"] if p["seat_code"] == "A-06")
        check("交回即释放 A-06 预留：无持有者且可新安排",
              a06["holder"] is None and a06["available_for_new_arrangement"]
              and not a06["move_locks"], json.dumps(a06["unavailable_reasons"], ensure_ascii=False))
        v2seat = seat_get(f"/tickets/{V2}")[1]
        check("V2 座位 linkage 置 released，事件含 release",
              v2seat["link"]["status"] == "released"
              and any(e["event_type"] == "release" for e in v2seat["events"]))
        p1doc = code_of(P1)
        grant_lines = [(l["grant_no"], l["amount_cents"]) for l in p1doc["lines"]
                      if l["source_kind"] == "grant"]
        check("座位操作全程保留原票号与资助结算：P1 仍挂 ZZ-SEAT-01 20000 分",
              p1doc["status"] == "checked_in" and grant_lines == [("ZZ-SEAT-01", 20000)],
              str(grant_lines))
        code, grants = http("GET", "/api/grants/ZZ-SEAT-01")
        check("资助桶恒等：60000 全部用于已核销的 P1/P2/P3，可用 0",
              code == 200 and grants["used_on_checked_in_cents"] == 60000
              and grants["available_cents"] == 0,
              f"checked={grants.get('used_on_checked_in_cents')} avail={grants.get('available_cents')}")

        section("⑥ 封座是场务登记的独立事实：封 A-04，立即停止一切指向它的新安排")
        code, cl = seat_post(f"/sheets/{sid}/closures",
                             {"request_no": "CLOSE-A04", "seat_code": "A-04",
                              "reason": "椅面破损，临时封座"})
        check("封 A-04 成功(201)，封座事实独立落账", code == 201 and cl["closed"] is True
              and cl["closure"]["request_no"] == "CLOSE-A04", f"code={code}")
        sv = sheet_view(sid)
        a04 = next(p for p in sv["positions"] if p["seat_code"] == "A-04")
        check("A-04 立即 closed 且 P4 仍在原位（封座不赶人、不改动实际位置）",
              a04["closed"] and a04["holder"]["ticket_no"] == P4
              and a04["available_for_new_arrangement"] is False)
        code, cl_rep = seat_post(f"/sheets/{sid}/closures",
                                 {"request_no": "CLOSE-A04", "seat_code": "A-04",
                                  "reason": "椅面破损，临时封座"})
        check("封座同号重放 -> 200 同一封座事实", code == 200 and cl_rep["idempotent"] is True)
        code, cl_conf = seat_post(f"/sheets/{sid}/closures",
                                  {"request_no": "CLOSE-A04", "seat_code": "A-02"})
        check("封座同号改座位 -> 409 冲突", code == 409
              and cl_conf["error"] == "seat_request_content_conflict")
        code, cl_other = seat_post(f"/sheets/{sid}/closures",
                                   {"request_no": "CLOSE-A04-OTHER", "seat_code": "A-04"})
        check("另一请求号封同一位置 -> 回显既有事实 already_closed",
              code == 201 and cl_other["already_closed"] is True
              and cl_other["closure"]["request_no"] == "CLOSE-A04")
        code, block_assign = seat_post(f"/sheets/{sid}/reservations",
                                       {"request_no": "RES-V5-A04-BAD", "ticket_no": V5,
                                        "seat_code": "A-04"})
        check("封座后向 A-04 分配新预留 -> 409 seat_assignment_blocked/seat_closed",
              code == 409 and any(o["code"] == "seat_closed"
                                  for o in block_assign["obstacles"]), f"code={code}")

        section("⑦ 失败的整组安排：覆盖义务 / 目标重复 / 目标已封 / 外部持有 / 无临时位 / 未启用场")
        code, bad_cov = seat_post(f"/sheets/{sid}/plans", {"request_no": "PLAN-BAD-COV",
            "targets": [{"ticket_no": P7, "seat_code": "A-12"}]})
        cov = next((o for o in bad_cov.get("obstacles", [])
                    if o.get("code") == "uncovered_displaced_audience"), None)
        check("漏覆盖 P4(封 A-04)/P5(T-01)/P6(T-02) -> 409 并列出缺失三人",
              code == 409 and bad_cov["error"] == "plan_rejected" and cov is not None
              and {m["ticket_no"] for m in cov["missing"]} == {P4, P5, P6},
              json.dumps(bad_cov, ensure_ascii=False)[:300])
        code, bad_dup = seat_post(f"/sheets/{sid}/plans", {"request_no": "PLAN-BAD-DUP",
            "targets": [{"ticket_no": P1, "seat_code": "A-02"},
                        {"ticket_no": P2, "seat_code": "A-02"}]})
        check("目标座位互不重复：重复 A-02 -> 409 duplicate_target_seat",
              code == 409 and bad_dup["error"] == "duplicate_target_seat", f"code={code}")
        code, bad_closed = seat_post(f"/sheets/{sid}/plans", {"request_no": "PLAN-BAD-CLOSED",
            "targets": [{"ticket_no": P4, "seat_code": "A-04"},
                        {"ticket_no": P5, "seat_code": "A-10"},
                        {"ticket_no": P6, "seat_code": "A-11"},
                        {"ticket_no": P1, "seat_code": "A-02"},
                        {"ticket_no": P2, "seat_code": "A-01"}]})
        check("目标指向已封 A-04 -> 409 障碍含 target_seat_closed，且无计划落库",
              code == 409
              and any(r["code"] == "target_seat_closed"
                      for o in bad_closed.get("obstacles", []) for r in o.get("reasons", [])),
              f"code={code}")
        code, bad_ext = seat_post(f"/sheets/{sid}/plans", {"request_no": "PLAN-BAD-EXT",
            "targets": [{"ticket_no": P7, "seat_code": "A-09"}]})
        check("目标被未参与的 V4 预留(A-09)持有 -> 409 target_seat_held_by_other（保留未参与预留）",
              code == 409
              and any(r["code"] == "target_seat_held_by_other"
                      for o in bad_ext.get("obstacles", []) for r in o.get("reasons", [])),
              f"code={code}")
        code, plans = seat_get(f"/sheets/{sid}/plans")
        check("所有失败派发均未留计划（主场计划列表仍为空）", code == 200 and plans == [])
        # 无临时位对照场：启用两个常设位 + 两名已核销观众，互换无解
        code, en_cyc = seat_post(f"/sheets/{sid_cyc}/enable", {"request_no": "EN-CYC",
            "positions": [{"seat_code": "C-A1", "kind": "permanent", "accessibility": "regular"},
                          {"seat_code": "C-A2", "kind": "permanent", "accessibility": "regular"}],
            "initial_occupancies": [{"ticket_no": C1, "seat_code": "C-A1"},
                                    {"ticket_no": C2, "seat_code": "C-A2"}]})
        check("对照场启用成功（只有常设位、无临时位）", code == 201, f"code={code} {en_cyc.get('error','')}")
        code, no_temp = seat_post(f"/sheets/{sid_cyc}/plans", {"request_no": "PLAN-CYC-1",
            "targets": [{"ticket_no": C1, "seat_code": "C-A2"},
                         {"ticket_no": C2, "seat_code": "C-A1"}]})
        ob = next((o for o in no_temp.get("obstacles", [])
                   if o.get("code") == "no_suitable_temp_buffer"), None)
        check("无临时位互换 -> 409 plan_not_feasible 并说明缺周转缓冲",
              code == 409 and no_temp["error"] == "plan_not_feasible" and ob is not None
              and ob["available_temporary_positions"] == [], json.dumps(no_temp, ensure_ascii=False)[:300])
        code, off_view = seat_get(f"/sheets/{sid_off}")
        check("未启用场查座 -> 409 seat_management_disabled",
              code == 409 and off_view["error"] == "seat_management_disabled")
        code, off_assign = seat_post(f"/sheets/{sid_off}/reservations",
                                      {"request_no": "R-OFF", "ticket_no": O1, "seat_code": "X-1"})
        check("未启用场分配座位 -> 409（座位管理只在已启用场次生效）",
              code == 409 and off_assign["error"] == "seat_management_disabled")
        code, off_t = http("GET", f"/api/tickets/{O1}")
        check("未启用场原票与核销状态照常可查（O1 checked_in）",
              code == 200 and off_t["status"] == "checked_in")

        section("⑧ 主线派发 PLAN-001：封座/临时观众全覆盖 + P1/P2 互换，6 条稳定指令")
        plan_body = {"request_no": "PLAN-001", "targets": [
            {"ticket_no": P4, "seat_code": "A-06"},
            {"ticket_no": P5, "seat_code": "A-10"},
            {"ticket_no": P6, "seat_code": "A-11"},
            {"ticket_no": P1, "seat_code": "A-02"},
            {"ticket_no": P2, "seat_code": "A-01"}]}
        code, plan = seat_post(f"/sheets/{sid}/plans", plan_body)
        check("整组派发成功 201：6 条指令、5 名参与者",
              code == 201 and plan["accepted"] is True and plan["move_count"] == 6
              and plan["participant_count"] == 5, f"code={code} {plan.get('error','')}")
        plan_no = plan["plan_no"]
        expected_seq = [
            (P4, "A-04", "A-06"),   # 链：迁出封闭位
            (P5, "T-01", "A-10"),   # 链：腾出 T-01 缓冲
            (P6, "T-02", "A-11"),   # 链：无障碍临时 -> 无障碍常设
            (P1, "A-01", "T-01"),   # 环打断：P1 先借 T-01
            (P2, "A-02", "A-01"),   # P2 换入 A-01
            (P1, "T-01", "A-02"),   # P1 再到目标 A-02
        ]
        actual_seq = [(m["ticket_no"], m["source"]["seat_code"], m["destination"]["seat_code"])
                      for m in plan["moves"]]
        check("指令顺序与起点/终点完全符合可安全执行的构造（链先腾临时位、互换环借缓冲）",
              actual_seq == expected_seq,
              "\n    expected=" + json.dumps(expected_seq, ensure_ascii=False)
              + "\n    actual  =" + json.dumps(actual_seq, ensure_ascii=False))
        move_nos = [m["move_no"] for m in plan["moves"]]
        check("每条指令有全局稳定编号 MV-日期-计划-序号 且互不重复",
              all(__import__("re").fullmatch(r"MV-\d{8}-\d{4}-0[1-6]", mn) for mn in move_nos)
              and len(set(move_nos)) == 6, str(move_nos))
        p0 = plan["progress"]
        check("派发即保留整组目标：3 条链指令立即可执行，环第一步因 T-01 未腾空暂不可执行",
              p0["next_executable_moves"] == move_nos[:3]
              and plan["moves"][3]["state"] == "issued",
              f"next={p0['next_executable_moves']}")
        code, plan_rep = seat_post(f"/sheets/{sid}/plans", plan_body)
        check("PLAN-001 原样重送 -> 200 同一次派发（同 plan_no/同 6 个 move_no）",
              code == 200 and plan_rep["idempotent"] is True
              and plan_rep["plan_no"] == plan_no
              and [m["move_no"] for m in plan_rep["moves"]] == move_nos, f"code={code}")
        changed_body = json.loads(json.dumps(plan_body))
        changed_body["targets"] = changed_body["targets"][:4]
        code, plan_conf = seat_post(f"/sheets/{sid}/plans", changed_body)
        check("PLAN-001 同号改内容 -> 409 冲突并带回原派发",
              code == 409 and plan_conf["error"] == "seat_request_content_conflict"
              and plan_conf["original_result"]["plan_no"] == plan_no)
        code, req_doc = seat_get("/requests/PLAN-001")
        check("GET 请求编号可取回同一次派发结果",
              code == 200 and req_doc["kind"] == "plan"
              and req_doc["result"]["move_count"] == 6)

        section("⑨ 未确认指令两端锁定；并发核销/分配不得占用；未涉及位置照常入场")
        sv = sheet_view(sid)
        a10 = next(p for p in sv["positions"] if p["seat_code"] == "A-10")
        check("A-10 被链指令 1 的终点锁定（move_locks 可见）",
              any(lk["move_no"] == move_nos[1] and lk["role"] == "dest"
                  for lk in a10["move_locks"]))
        code, lock_assign = seat_post(f"/sheets/{sid}/reservations",
                                       {"request_no": "RES-V5-A10-BAD", "ticket_no": V5,
                                        "seat_code": "A-10"})
        check("向锁定终点 A-10 分配 V5 -> 409 seat_locked_by_move",
              code == 409 and any(o["code"] == "seat_locked_by_move"
                                  for o in lock_assign["obstacles"]), f"code={code}")
        code, free_assign = seat_post(f"/sheets/{sid}/reservations",
                                      {"request_no": "RES-V5-A12", "ticket_no": V5,
                                       "seat_code": "A-12"})
        check("未涉及的空闲常设 A-12 仍可给 V5 分配预留",
              code == 201 and free_assign["changed"] is True, f"code={code} {free_assign.get('error','')}")
        code, v5ci = http("POST", f"/api/tickets/{V5}/checkin", {"sheet_id": sid})
        check("计划进行中 V5 凭 A-12 预留经原核销入口正常入场（票务不受换座影响）",
              code == 200 and v5ci["seat"]["seat_code"] == "A-12"
              and code_of(V5)["status"] == "checked_in")
        code, _ = seat_post(f"/sheets/{sid}/reservations",
                             {"request_no": "RES-V6-A13", "ticket_no": V6, "seat_code": "A-13"})
        check("另一未涉及位 A-13 可给 V6 预留", code == 201)
        # 乱序确认的 HTTP 守卫
        code, early6 = seat_post(f"/moves/{move_nos[5]}/confirm",
                                 {"request_no": "CONF-EARLY-6", "outcome": "arrived"})
        check("抢先确认最后一跳 P1 T-01->A-02 -> 409 move_source_not_current",
              code == 409 and early6["error"] == "move_source_not_current", f"code={code}")
        code, early5 = seat_post(f"/moves/{move_nos[4]}/confirm",
                                 {"request_no": "CONF-EARLY-5", "outcome": "arrived"})
        check("抢先确认 P2 A-02->A-01（终点 A-01 仍被 P1 占）-> 409 move_destination_occupied",
              code == 409 and early5["error"] == "move_destination_occupied", f"code={code}")

        section("⑩ 三个互不冲突的链指令真实线程并发确认（Barrier 齐发）")
        race_res = concurrent([
            lambda: seat_post(f"/moves/{move_nos[0]}/confirm",
                               {"request_no": "CONF-CHAIN-1", "outcome": "arrived"}),
            lambda: seat_post(f"/moves/{move_nos[1]}/confirm",
                               {"request_no": "CONF-CHAIN-2", "outcome": "arrived"}),
            lambda: seat_post(f"/moves/{move_nos[2]}/confirm",
                               {"request_no": "CONF-CHAIN-3", "outcome": "arrived"}),
        ])
        chain_ok = all(c == 200 and b.get("applied") is True for c, b in race_res)
        check("3 个并发确认全部 200 且 applied=true（服务串行裁决，互不冲突）",
              chain_ok, str([(c, b.get("applied"), b.get("error")) for c, b in race_res]))
        check("并发确认后实际位置：P4@A-06（迁出封闭 A-04）、P5@A-10、P6@A-11",
              seat_get(f"/tickets/{P4}")[1]["link"]["position"]["seat_code"] == "A-06"
              and seat_get(f"/tickets/{P5}")[1]["link"]["position"]["seat_code"] == "A-10"
              and seat_get(f"/tickets/{P6}")[1]["link"]["position"]["seat_code"] == "A-11")
        m1view = seat_get(f"/moves/{move_nos[0]}")[1]
        check("P4 那条指令的起点 A-04 已封座，但迁出确认仍如实记录 source_closed=true",
              m1view["state"] == "arrived" and m1view["source_closed"] is True)

        section("⑪ 换座中途封掉 A-02：已完成移动如实确认；落入封闭位的观众继续待处理")
        code, c4 = seat_post(f"/moves/{move_nos[3]}/confirm",
                              {"request_no": "CONF-SWAP-1", "outcome": "arrived"})
        check("确认环第一步 P1 A-01->T-01 到达", code == 200 and c4["applied"] is True
              and seat_get(f"/tickets/{P1}")[1]["link"]["position"]["seat_code"] == "T-01")
        code, close_a02 = seat_post(f"/sheets/{sid}/closures",
                                    {"request_no": "CLOSE-A02", "seat_code": "A-02",
                                     "reason": "派发后临时封座"})
        check("指令发出后封 A-02 成功（P2 仍在 A-02、A-02 是 P1 终点）",
              code == 201 and close_a02["closed"] is True)
        code, v7block = seat_post(f"/sheets/{sid}/reservations",
                                  {"request_no": "RES-V7-A02-BAD", "ticket_no": V7,
                                   "seat_code": "A-02"})
        check("封 A-02 后新分配立即被拒（即使整组尚未走完）",
              code == 409 and any(o["code"] == "seat_closed"
                                  for o in v7block["obstacles"]))
        # 同一指令两个线程用不同确认号竞争：恰一个生效，另一个幂等
        race2 = concurrent([
            lambda: seat_post(f"/moves/{move_nos[4]}/confirm",
                              {"request_no": "CONF-RACE-5A", "outcome": "arrived"}),
            lambda: seat_post(f"/moves/{move_nos[4]}/confirm",
                              {"request_no": "CONF-RACE-5B", "outcome": "arrived"}),
        ])
        applied = [b for c, b in race2 if c == 200 and b.get("applied") is True]
        idem = [b for c, b in race2 if c == 200 and b.get("applied") is False]
        check("P2 换入 A-01 的并发确认：恰 1 次生效、另 1 次终态幂等",
              len(applied) == 1 and len(idem) == 1,
              str([(c, b.get("applied"), b.get("idempotent")) for c, b in race2]))
        check("竞争后 P2 最后确认在 A-01（未被重复挪动）",
              seat_get(f"/tickets/{P2}")[1]["link"]["position"]["seat_code"] == "A-01")
        win_req = "CONF-RACE-5A" if race2[0][1].get("applied") else "CONF-RACE-5B"
        code, race_doc = seat_get(f"/requests/{win_req}")
        check("凭确认请求编号可取回竞争获胜的那次确认结果",
              code == 200 and race_doc["result"]["applied"] is True
              and race_doc["result"]["move"]["state"] == "arrived")
        code, race_rep = seat_post(f"/moves/{move_nos[4]}/confirm",
                                   {"request_no": win_req, "outcome": "arrived"})
        check("获胜确认号原样重送 -> 200 同结果幂等", code == 200 and race_rep["idempotent"] is True)
        code, c6 = seat_post(f"/moves/{move_nos[5]}/confirm",
                             {"request_no": "CONF-SWAP-3", "outcome": "arrived"})
        check("P1 最后一跳 T-01->A-02 现场确已移动：即使终点刚封座仍如实确认，"
              "响应带 destination_closed=true",
              code == 200 and c6["applied"] is True and c6.get("destination_closed") is True
              and seat_get(f"/tickets/{P1}")[1]["link"]["position"]["seat_code"] == "A-02",
              f"code={code}")
        prog1 = progress(sid)
        p1_target = next(t for t in prog1["targets"] if t["ticket_no"] == P1)
        check("PLAN-001 六条指令全部结清，但完成判定为 false：P1 落在封闭 A-02",
              prog1["status"] == "settled" and prog1["completion_eligible"] is False
              and prog1["counts"]["arrived"] == 6
              and p1_target["at_target"] is True and p1_target["target_closed_now"] is True
              and any(b["code"] == "spectator_on_closed_seat" for b in prog1["blockers"])
              and any(d["ticket_no"] == P1 and d["reason"] == "closed"
                      for d in prog1["displaced_audience"]),
              json.dumps([b["code"] for b in prog1["blockers"]]))
        sv = sheet_view(sid)
        check("查座总览：封座 2（A-04/A-02）、未结清锁 0、A-02 持有者 P1",
              sv["summary"]["closed_count"] == 2 and sv["summary"]["locked_endpoint_count"] == 0
              and next(p for p in sv["positions"] if p["seat_code"] == "A-02")["holder"]["ticket_no"] == P1)

        section("⑫ 更换整组安排 PLAN-002：P1 迁出封闭位；P7 联动指令被确认不执行（cancelled）")
        # V6 预留 A-13 交回，腾出 A-13 作为 P7 联动目标
        code, ret6 = http("POST", "/api/tickets/operate",
                          {"biz_no": "BIZ-SEAT-RET-V6", "group_id": gid,
                           "return_ticket_nos": [V6], "max_self_charge_cents": 10 ** 12})
        check("V6 交回释放 A-13", code == 201 and ret6["kind"] == "refund")
        plan2_body = {"request_no": "PLAN-002", "targets": [
            {"ticket_no": P1, "seat_code": "A-14"},
            {"ticket_no": P7, "seat_code": "A-13"}]}
        code, plan2 = seat_post(f"/sheets/{sid}/plans", plan2_body)
        check("PLAN-002 在旧安排结清后被接受（从实际位置继续，2 条独立直移指令）",
              code == 201 and plan2["move_count"] == 2, f"code={code} {plan2.get('error','')}")
        p2seq = [(m["ticket_no"], m["source"]["seat_code"], m["destination"]["seat_code"])
                 for m in plan2["moves"]]
        check("PLAN-002 序列：P1 A-02(封闭)->A-14；P7 A-05->A-13",
              p2seq == [(P1, "A-02", "A-14"), (P7, "A-05", "A-13")], str(p2seq))
        m2_1, m2_2 = plan2["moves"][0]["move_no"], plan2["moves"][1]["move_no"]
        code, c21 = seat_post(f"/moves/{m2_1}/confirm",
                              {"request_no": "CONF-P2-1", "outcome": "arrived"})
        check("P1 确认到达开放的 A-14（封闭位观众妥善迁出）",
              code == 200 and c21["applied"] is True
              and seat_get(f"/tickets/{P1}")[1]["link"]["position"]["seat_code"] == "A-14")
        code, c22 = seat_post(f"/moves/{m2_2}/confirm",
                              {"request_no": "CONF-P2-2-CANCEL", "outcome": "cancelled",
                               "note": "观众拒绝换座，该指令此后不执行"})
        check("P7 指令确认 cancelled（没有移动且此后不执行），P7 仍在 A-05",
              code == 200 and c22["applied"] is True and c22["move"]["state"] == "cancelled"
              and seat_get(f"/tickets/{P7}")[1]["link"]["position"]["seat_code"] == "A-05")
        prog2 = progress(sid)
        check("PLAN-002 已结清但未完成：cancelled/未到目标均在障碍中",
              prog2["plan_no"] == plan2["plan_no"] and prog2["status"] == "settled"
              and prog2["completion_eligible"] is False
              and any(b["code"] == "move_cancelled" for b in prog2["blockers"])
              and any(b["code"] == "participant_not_at_target" for b in prog2["blockers"]))
        a13 = next(p for p in sheet_view(sid)["positions"] if p["seat_code"] == "A-13")
        check("cancelled 指令的终点锁释放：A-13 恢复可安排",
              a13["holder"] is None and a13["available_for_new_arrangement"])
        # 关键回归：用新请求号重复确认 PLAN-001 中 P1 的旧指令（其后 P1 已执行多跳）
        code, old_dup = seat_post(f"/moves/{move_nos[3]}/confirm",
                                  {"request_no": "CONF-OLD-DUP-NEW", "outcome": "arrived"})
        check("对早已结清的旧指令发新确认 -> 终态幂等不应用；P1 仍在最新位置 A-14",
              code == 200 and old_dup["applied"] is False and old_dup["idempotent"] is True
              and seat_get(f"/tickets/{P1}")[1]["link"]["position"]["seat_code"] == "A-14",
              f"code={code}")
        p1_events = seat_get(f"/tickets/{P1}")[1]["events"]
        flow = [(e["event_type"], e.get("move_no")) for e in p1_events
                if e["event_type"] in ("enable_initial", "move_issued", "move_arrived",
                                       "move_cancelled")]
        check("P1 完整移动履历留痕：启用落座 -> A-01→T-01→A-02→A-14，已完成移动未被抹掉",
              ("enable_initial", None) in flow
              and any(e["move_no"] == move_nos[3] and e["event_type"] == "move_arrived"
                      for e in p1_events)
              and any(e["move_no"] == move_nos[5] and e["event_type"] == "move_arrived"
                      for e in p1_events)
              and any(e["move_no"] == m2_1 and e["event_type"] == "move_arrived"
                      for e in p1_events),
              json.dumps(flow, ensure_ascii=False))

        section("⑬ 杀进程重启（同一 SQLite/端口）：请求编号取回同一次派发与确认，状态续存")
        print("    …… 终止 server.py 并重新启动 ……")
        stop_server(proc)
        logf.close()
        logf = open(LOG, "a", encoding="utf-8")
        proc = start_server(logf)
        wait_health()
        print("    服务已重启，继续同一 DB")
        code, doc1 = seat_get("/requests/PLAN-001")
        check("重启后凭 PLAN-001 请求号取回同一派发（同 plan_no/6 指令）",
              code == 200 and doc1["result"]["plan_no"] == plan_no
              and [m["move_no"] for m in doc1["result"]["moves"]] == move_nos)
        code, doc2 = seat_get(f"/requests/PLAN-002")
        check("重启后 PLAN-002 派发结果原样可取（2 指令）",
              code == 200 and doc2["result"]["plan_no"] == plan2["plan_no"]
              and doc2["result"]["move_count"] == 2)
        code, mv6 = seat_get(f"/moves/{move_nos[5]}")
        check("重启后第 6 条指令仍为 arrived 且带封闭终点标记",
              code == 200 and mv6["state"] == "arrived" and mv6["destination_closed"] is True)
        code, conf_doc = seat_get("/requests/CONF-P2-2-CANCEL")
        check("重启后取消确认回执可取回（outcome=cancelled）",
              code == 200 and conf_doc["result"]["outcome"] == "cancelled"
              and conf_doc["result"]["move"]["state"] == "cancelled")
        code, plan_rep2 = seat_post(f"/sheets/{sid}/plans", plan_body)
        check("重启后重送 PLAN-001 原请求 -> 仍返回同一份派发（幂等跨重启）",
              code == 200 and plan_rep2["idempotent"] is True
              and plan_rep2["plan_no"] == plan_no)

        section("⑭ 重启后提交 PLAN-003：P7 从实际位置 A-05 完成到 A-13，全场达成完成判定")
        code, plan3 = seat_post(f"/sheets/{sid}/plans",
                                {"request_no": "PLAN-003",
                                 "targets": [{"ticket_no": P7, "seat_code": "A-13"}]})
        check("PLAN-003 接受 1 条指令（从 cancelled 后的实际位置 A-05 继续）",
              code == 201 and plan3["move_count"] == 1
              and plan3["moves"][0]["source"]["seat_code"] == "A-05"
              and plan3["moves"][0]["destination"]["seat_code"] == "A-13", f"code={code}")
        m3 = plan3["moves"][0]["move_no"]
        code, c3 = seat_post(f"/moves/{m3}/confirm",
                             {"request_no": "CONF-P3-1", "outcome": "arrived"})
        check("重启后确认到达成功", code == 200 and c3["applied"] is True
              and seat_get(f"/tickets/{P7}")[1]["link"]["position"]["seat_code"] == "A-13")
        prog3 = progress(sid)
        check("最新安排 PLAN-003 completion_eligible=true",
              prog3["plan_no"] == plan3["plan_no"] and prog3["completion_eligible"] is True
              and prog3["blockers"] == [], json.dumps([b["code"] for b in prog3["blockers"]]))
        code, v7assign = seat_post(f"/sheets/{sid}/reservations",
                                   {"request_no": "RES-V7-A05", "ticket_no": V7,
                                    "seat_code": "A-05"})
        check("换座完成后，腾出的 A-05 仍可给未核销有效票 V7 分配预留（常态入场服务恢复）",
              code == 201 and v7assign["changed"] is True
              and seat_get(f"/tickets/{V7}")[1]["link"]["position"]["seat_code"] == "A-05",
              f"code={code} {v7assign.get('error','')}")
        sv_final = sheet_view(sid)
        check("全场总览：无封闭位上的观众、无临时位观众、无未结指令；summary 完成",
              sv_final["summary"]["completion_eligible"] is True
              and sv_final["summary"]["locked_endpoint_count"] == 0
              and sv_final["latest_plan"]["plan_no"] == plan3["plan_no"]
              and sv_final["latest_plan"]["displaced_audience"] == [])
        final_pos = {p["seat_code"]: (p["holder"]["ticket_no"] if p["holder"] else None)
                     for p in sv_final["positions"]}
        expected_pos = {
            "A-01": P2, "A-02": None, "A-03": P3, "A-04": None, "A-05": V7,
            "A-06": P4, "A-07": V1, "A-08": V3, "A-09": V4, "A-10": P5, "A-11": P6,
            "A-12": V5, "A-13": P7, "A-14": P1,
            "T-01": None, "T-02": None, "T-03": None}
        check("最终座位台账逐位正确（封闭的 A-02/A-04 已空；互换/链/联动全部到位）",
              all(final_pos.get(k) == v for k, v in expected_pos.items()),
              json.dumps({k: final_pos.get(k) for k in expected_pos}, ensure_ascii=False))
        check("每位一处一人：活动持有者数量 = 12（10 已核销 + V4/V7 两张有效预留）",
              sv_final["summary"]["occupied_count"] == 10
              and sv_final["summary"]["reserved_count"] == 2)

        section("⑮ 查座与进展 HTTP 用法核对 + 既有服务回归")
        code, temps = seat_get(f"/sheets/{sid}/seats?kind=temporary")
        check("查座过滤 kind=temporary 返回 T-01/T-02/T-03",
              code == 200 and {p["seat_code"] for p in temps["positions"]} == {"T-01", "T-02", "T-03"})
        code, accs = seat_get(f"/sheets/{sid}/seats?accessibility=accessible")
        check("查座过滤 accessibility=accessible 返回 5 个无障碍位",
              code == 200 and {p["seat_code"] for p in accs["positions"]}
              == {"A-03", "A-07", "A-09", "A-11", "T-02"})
        code, closed_q = seat_get(f"/sheets/{sid}/seats?closed=true")
        check("查座过滤 closed=true 返回 A-02/A-04",
              code == 200 and {p["seat_code"] for p in closed_q["positions"]} == {"A-02", "A-04"})
        code, one_move = seat_get(f"/moves/{move_nos[0]}")
        check("GET 单条指令：稳定编号 + 票 + 起点终点 + 终态",
              code == 200 and one_move["move_no"] == move_nos[0]
              and one_move["ticket_no"] == P4 and one_move["state"] == "arrived"
              and one_move["source"]["seat_code"] == "A-04"
              and one_move["destination"]["seat_code"] == "A-06")
        code, plans_list = seat_get(f"/sheets/{sid}/plans")
        check("主场共 3 个成功计划（PLAN-001/002/003），状态可列",
              code == 200 and [p["request_no"] for p in plans_list] ==
              ["PLAN-001", "PLAN-002", "PLAN-003"],
              str([(p["request_no"], p["status"]) for p in plans_list]))
        code, hp = http("GET", "/api/health")
        check("健康检查正常", code == 200 and hp.get("ok") is True)
        code, cams = http("GET", "/api/cameras")
        check("旧剪辑域 /api/cameras 不受影响", code == 200 and isinstance(cams, list) and len(cams) >= 1)
        code, ov = http("GET", "/api/show/overview")
        check("放映控制总览仍含 3 张场次单", code == 200
              and {s["sheet_no"] for s in ov["sheets"]} >=
              {"XF-SEAT-LIVE", "XF-SEAT-OFF", "XF-SEAT-CYCLE"})
        code, all_tickets = http("GET", "/api/tickets")
        check("票务清单完整：18 张票（主场 14 + 对照 4），票号/结算原样",
              code == 200 and len(all_tickets) == 18, f"n={len(all_tickets)}")
        code, main_tickets = http("GET", f"/api/tickets?sheet_id={sid}")
        statuses = {}
        for t in main_tickets:
            statuses[t["status"]] = statuses.get(t["status"], 0) + 1
        check("主场票状态分布：10 checked_in / 2 valid / 2 returned",
              statuses == {"checked_in": 10, "valid": 2, "returned": 2}, str(statuses))
        code, req404 = seat_get("/requests/NO-SUCH-REQUEST")
        check("未知请求编号 GET -> 404 seat_request_not_found",
              code == 404 and req404["error"] == "seat_request_not_found")

        print("\n" + "-" * 88)
        print("curl 用法速查（服务默认 127.0.0.1:8747；生产可用 THEATER_PORT 覆盖）：")
        print("  # 查座（含持有者/封座/未确认指令锁）")
        print(f"  curl -s localhost:{PORT}/api/seats/sheets/{sid} | python3 -m json.tool")
        print("  # 查换座进展（下一步可执行指令 + 障碍 + 完成判定）")
        print(f"  curl -s localhost:{PORT}/api/seats/sheets/{sid}/progress")
        print("  # 取某次派发/确认的同一份结果（幂等回执）")
        print(f"  curl -s localhost:{PORT}/api/seats/requests/PLAN-001")
        print("  # 场务按稳定指令确认到达 / 确认不执行")
        print(f"  curl -s -X POST localhost:{PORT}/api/seats/moves/{move_nos[0]}/confirm "
              f"-H 'Content-Type: application/json' "
              f"-d '{{\"request_no\":\"CONF-XXX\",\"outcome\":\"arrived\"}}'")
        print("-" * 88)

        print("\n" + "=" * 88)
        if check.failed:
            print(f"演示结束：{check.failed} 个断言失败")
            print("=" * 88)
            return 1
        print("演示结束：全部断言通过 —— 启用登记/需求门禁/核销联动/交回释放/封座独立事实、")
        print("整组链环规划与临时位缓冲、稳定指令与端点锁、并发确认、中途封座如实落账、")
        print("取消与换组、请求号幂等冲突、重复确认保护、重启续存与完成判定均已真实 HTTP 验证；")
        print("原票号、资助结算与历史凭据完整保留，票务/剪辑/放映控制接口回归正常。")
        print("=" * 88)
        return 0
    finally:
        stop_server(proc)
        try:
            logf.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main())
