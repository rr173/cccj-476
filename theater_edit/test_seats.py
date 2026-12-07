#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""现场换座 / 座位管理核心规则单元测试（临时 SQLite，不起 HTTP）。

覆盖：
- 按放映单启用：位置登记（常设/临时 × 普通/无障碍）、启用时全覆盖已核销观众
- 需求匹配：无障碍票只能用无障碍位；普通票两类皆可；临时位不能预留/作为目标
- 启用后核销门禁：必须有属于该票、匹配且开放的预留，成功转实际占用
- 未核销有效票分配/改派；交回即释放预留（与 ticket_operate 同事务）
- 封座独立事实：立即阻断新分配/核销/目标；不回溯已发出指令的如实确认
- 整组规划器：链无需临时位；互换环用临时位缓冲（先腾后换）；无合适临时位报障碍
- 覆盖义务（封闭位/临时位观众必须入组）、目标去重/封闭/外部持有障碍
- 派发/确认 request_no 幂等与同号改内容冲突；重复确认不挪动后续指令观众
- 确认顺序守卫（起点须当前位、终点须空）；封座中途的如实到达与完成判定
- 取消指令后更换安排从实际位置继续；新连接（模拟重启）状态存续
- 规划器随机小实例：产出序列按序可执行且终态达标
"""
import os
import random
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server  # noqa: E402
import seating  # noqa: E402


class SeatTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        server.DB_PATH = os.path.join(self.tmp.name, "unit_seat.db")
        server.init_db()
        self.conn = server.connect()
        self.did = self.conn.execute(
            "INSERT INTO deliverables(status,system_version,reason,created_at) "
            "VALUES('valid',1,NULL,'t')").lastrowid
        self.dev = server.show_create_device(
            self.conn, {"name": "座测终端", "code": "D-SEAT"})["id"]
        sv = server.show_create_sheet(self.conn, {
            "sheet_no": "XF-SEAT-UNIT", "title": "座位单元测试场",
            "deliverable_id": self.did,
            "outputs": [{"output_key": "main", "label": "主屏",
                         "package_digest": "pkg-seat", "candidate_device_ids": [self.dev]}]})
        self.sid = sv["sheet"]["id"]
        self.gid = server.ticket_create_group(
            self.conn, {"code": "GRP-SEAT-U", "name": "座位测试团"})["id"]

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------  helpers
    def buy(self, lines, biz=None):
        """lines: [(line_no, access_bool)]；返回 ticket_no 列表（按行号）。"""
        payload = {"biz_no": biz or f"BIZ-{random.randint(1, 10**9)}",
                   "group_id": self.gid,
                   "max_self_charge_cents": 10 ** 12,
                   "new_tickets": [{"line_no": ln, "sheet_id": self.sid,
                                    "face_price_cents": 20000,
                                    "accessibility_required": bool(acc)}
                                   for ln, acc in lines]}
        voucher, _ = server.ticket_operate(self.conn, payload)
        return [t["ticket_no"] for t in sorted(voucher["new_tickets"],
                                               key=lambda x: x["line_no"])]

    def checkin(self, no):
        return server.ticket_checkin(self.conn, no, {"sheet_id": self.sid})

    def enable(self, positions, occupancies, request_no="EN-1"):
        return seating.seat_enable(self.conn, self.sid, {
            "request_no": request_no, "positions": positions,
            "initial_occupancies": occupancies})

    def pos(self, code, kind="permanent", acc="regular"):
        return {"seat_code": code, "kind": kind, "accessibility": acc}

    def occ(self, no, code):
        return {"ticket_no": no, "seat_code": code}

    def assign(self, no, code, request_no="R-1"):
        return seating.seat_assign(self.conn, self.sid,
                                   {"request_no": request_no, "ticket_no": no,
                                    "seat_code": code})

    def plan(self, targets, request_no="P-1"):
        return seating.submit_plan(self.conn, self.sid,
                                   {"request_no": request_no, "targets": targets})

    def confirm(self, move_no, req, outcome="arrived"):
        return seating.confirm_move(self.conn, move_no,
                                    {"request_no": req, "outcome": outcome})

    def move_nos(self, plan_res):
        return [m["move_no"] for m in plan_res["moves"]]

    def final_code(self, no):
        v = seating.ticket_seat_view(self.conn, ticket_no=no)
        if v["link"] is None:
            return None
        return v["link"]["position"]["seat_code"]

    def assertSeatError(self, code, error_code, fn, *args, **kwargs):
        with self.assertRaises(seating.SeatError) as cm:
            fn(*args, **kwargs)
        self.assertEqual(cm.exception.code, code,
                         f"expected HTTP {code}, got {cm.exception.code}: "
                         f"{cm.exception.payload}")
        self.assertEqual(cm.exception.payload["error"], error_code)
        return cm.exception.payload


class EnableTests(SeatTestBase):
    def test_enable_creates_positions_and_occupancies(self):
        nos = self.buy([(1, False), (2, True)], biz="B-EN")
        self.checkin(nos[0]); self.checkin(nos[1])
        view = self.enable([self.pos("A1"), self.pos("A2", acc="accessible"),
                            self.pos("T1", kind="temporary")],
                           [self.occ(nos[0], "A1"), self.occ(nos[1], "A2")])
        self.assertTrue(view["seat_management_enabled"])
        s = view["summary"]
        self.assertEqual((s["position_count"], s["permanent_count"],
                          s["temporary_count"], s["accessible_count"],
                          s["occupied_count"]), (3, 2, 1, 1, 2))
        self.assertEqual(self.final_code(nos[1]), "A2")
        # 重复启用被拒
        self.assertSeatError(409, "seat_management_already_enabled",
                             self.enable, [self.pos("A9")], [], request_no="EN-2")

    def test_enable_requires_all_checked_in(self):
        nos = self.buy([(1, False), (2, False)], biz="B-MISS")
        self.checkin(nos[0]); self.checkin(nos[1])
        payload = {"request_no": "EN-BAD",
                   "positions": [self.pos("A1"), self.pos("A2")],
                   "initial_occupancies": [self.occ(nos[0], "A1")]}
        err = self.assertSeatError(409, "initial_occupancy_incomplete",
                                   seating.seat_enable, self.conn, self.sid, payload)
        self.assertEqual([m["ticket_no"] for m in err["missing"]], [nos[1]])
        # 失败不留启用行、不写位置
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM seat_sheets WHERE sheet_id=?", (self.sid,)).fetchone())
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM seat_positions").fetchone()[0], 0)

    def test_enable_accessibility_mismatch_and_temp_accessible_ok(self):
        regular = self.buy([(1, False)], biz="B-R")
        acc = self.buy([(1, True)], biz="B-A")
        self.checkin(regular[0]); self.checkin(acc[0])
        # 无障碍观众登记到普通位 A1（普通观众坐 A2）-> 拒
        self.assertSeatError(409, "accessibility_mismatch", self.enable,
                             [self.pos("A1"), self.pos("A2"), self.pos("A3", acc="accessible")],
                             [self.occ(regular[0], "A2"), self.occ(acc[0], "A1")],
                             request_no="EN-BAD-ACC")
        # 无障碍观众登记到无障碍临时位 T2 -> 允许（启用时实际位可以是临时周转位）
        view = self.enable(
            [self.pos("A1"), self.pos("A2"),
             self.pos("T2", kind="temporary", acc="accessible")],
            [self.occ(regular[0], "A1"), self.occ(acc[0], "T2")],
            request_no="EN-OK-ACC-T")
        self.assertEqual(view["summary"]["occupied_count"], 2)
        self.assertEqual(self.final_code(acc[0]), "T2")

    def test_enable_duplicate_code_and_double_booking(self):
        nos = self.buy([(1, False), (2, False)], biz="B-DUP")
        self.checkin(nos[0]); self.checkin(nos[1])
        self.assertSeatError(400, "duplicate_seat_code", self.enable,
                             [self.pos("A1"), self.pos("A1")],
                             [self.occ(nos[0], "A1"), self.occ(nos[1], "A1")],
                             request_no="EN-DUP-CODE")
        self.assertSeatError(409, "initial_seat_double_booked", self.enable,
                             [self.pos("A1")],
                             [self.occ(nos[0], "A1"), self.occ(nos[1], "A1")],
                             request_no="EN-DUP-SEAT")

    def test_disabled_sheet_keeps_original_checkin(self):
        nos = self.buy([(1, False)], biz="B-OFF")
        # 未启用：原核销入口正常
        res = self.checkin(nos[0])
        self.assertIsNone(res["seat"])
        # 座位接口拒绝
        self.assertSeatError(409, "seat_management_disabled",
                             seating.seat_sheet_view, self.conn, self.sid)
        self.assertSeatError(409, "seat_management_disabled",
                             seating.seat_progress_view, self.conn, self.sid)


class ReservationAndCheckinTests(SeatTestBase):
    def _enabled_with_seats(self):
        nos = self.buy([(1, False), (2, True), (3, False)], biz="B-RES")
        # 第一名先核销并在启用时落座 A1
        self.checkin(nos[0])
        self.enable([self.pos("A1"), self.pos("A2", acc="accessible"),
                     self.pos("A3"), self.pos("T1", kind="temporary")],
                    [self.occ(nos[0], "A1")])
        return nos  # nos[1] 无障碍有效票；nos[2] 普通有效票

    def test_checkin_requires_open_reservation(self):
        nos = self._enabled_with_seats()
        self.assertSeatError(409, "seat_reservation_required",
                             self.checkin, nos[1])

    def test_assign_accessibility_rules_and_types(self):
        nos = self._enabled_with_seats()
        # 无障碍票不能用普通位 A3
        self.assertSeatError(409, "seat_assignment_blocked", self.assign,
                             nos[1], "A3", "R-BAD-ACC")
        # 无障碍票不能用临时位 T1（即使无障碍也不行：临时位不可预留）
        self.assertSeatError(409, "seat_assignment_blocked", self.assign,
                             nos[1], "T1", "R-BAD-TMP")
        # 无障碍票用无障碍常设 A2 成功
        r = self.assign(nos[1], "A2", "R-ACC")
        self.assertTrue(r["changed"])
        # 普通票可用普通 A3
        self.assign(nos[2], "A3", "R-REG")
        # 已核销票不能走分配
        self.assertSeatError(409, "ticket_already_checked_in", self.assign,
                             nos[0], "A2", "R-CI")
        # 重复分配同座幂等状态
        r2 = self.assign(nos[2], "A3", "R-REG-AGAIN")
        self.assertTrue(r2["idempotent_state"])

    def test_reassign_and_return_release(self):
        nos = self._enabled_with_seats()
        self.assign(nos[2], "A3", "R1")
        self.assertEqual(self.final_code(nos[2]), "A3")
        # 改派到 A2？A2 空（无障碍票未分配）；但 nos[2] 普通票可用 A2
        r = self.assign(nos[2], "A2", "R2")
        self.assertTrue(r["changed"])
        self.assertEqual(self.final_code(nos[2]), "A2")
        # A3 已释放，可分配给别人（这里给无障碍票不行（普通位），用新普通票）
        more = self.buy([(1, False)], biz="B-MORE")
        self.assign(more[0], "A3", "R3")
        self.assertEqual(self.final_code(more[0]), "A3")
        # 交回 nos[2]（退款办理）：预留释放，A2 变可用
        server.ticket_operate(self.conn, {"biz_no": "B-RET", "group_id": self.gid,
                                           "return_ticket_nos": [nos[2]]})
        view = seating.seat_sheet_view(self.conn, self.sid)
        a2 = next(p for p in view["positions"] if p["seat_code"] == "A2")
        self.assertIsNone(a2["holder"])
        self.assertTrue(a2["available_for_new_arrangement"])
        tsv = seating.ticket_seat_view(self.conn, ticket_no=nos[2])
        self.assertEqual(tsv["link"]["status"], "released")
        # 原票结算/票号仍可查，状态 returned，结算行原样保留（全自付一行）
        t = server.ticket_view(self.conn, ticket_no=nos[2])
        self.assertEqual(t["status"], "returned")
        self.assertEqual(len(t["lines"]), 1)
        self.assertEqual(t["lines"][0]["source_kind"], "self")

    def test_checkin_converts_reservation(self):
        nos = self._enabled_with_seats()
        self.assign(nos[1], "A2", "R-ACC-CI")
        res = self.checkin(nos[1])
        self.assertEqual(res["seat"]["seat_code"], "A2")
        tsv = seating.ticket_seat_view(self.conn, ticket_no=nos[1])
        self.assertEqual(tsv["link"]["status"], "occupied")
        # 重复核销幂等，不报错
        again = self.checkin(nos[1])
        self.assertTrue(again["idempotent"])
        # 查座视图中 A2 持有者为 occupied
        view = seating.seat_sheet_view(self.conn, self.sid)
        a2 = next(p for p in view["positions"] if p["seat_code"] == "A2")
        self.assertEqual(a2["holder"]["link_status"], "occupied")
        self.assertEqual(a2["holder"]["ticket_no"], nos[1])


class ClosureTests(SeatTestBase):
    def _setup(self):
        nos = self.buy([(1, False), (2, False), (3, False)], biz="B-CL")
        for n in nos:
            self.checkin(n)
        self.enable([self.pos("A1"), self.pos("A2"), self.pos("A3"),
                     self.pos("T1", kind="temporary")],
                    [self.occ(nos[0], "A1"), self.occ(nos[1], "A2"),
                     self.occ(nos[2], "A3")])
        return nos

    def test_closure_blocks_new_arrangements(self):
        nos = self._setup()
        c = seating.seat_close(self.conn, self.sid,
                                {"request_no": "C1", "seat_code": "A2", "reason": "设备故障"})
        self.assertTrue(c["closed"])
        # 重复封座事实：同号回放
        replay = seating.seat_close(self.conn, self.sid,
                                    {"request_no": "C1", "seat_code": "A2", "reason": "设备故障"})
        self.assertTrue(replay["idempotent"])
        # 同号改内容冲突
        self.assertSeatError(409, "seat_request_content_conflict",
                             seating.seat_close, self.conn, self.sid,
                             {"request_no": "C1", "seat_code": "A3"})
        # 不同请求号封已封座位 -> 回显既有事实
        c2 = seating.seat_close(self.conn, self.sid,
                               {"request_no": "C2", "seat_code": "A2"})
        self.assertTrue(c2["already_closed"])
        # 向封闭位分配被拒
        new = self.buy([(1, False)], biz="B-NEW")
        self.assertSeatError(409, "seat_assignment_blocked", self.assign,
                             new[0], "A2", "R-CLOSED")
        # 向封闭位提交目标被拒
        self.assertSeatError(409, "plan_rejected", self.plan,
                             [{"ticket_no": nos[0], "seat_code": "A2"}], "P-CLOSED")
        # 封座不影响在场观众实际位置
        self.assertEqual(self.final_code(nos[1]), "A2")
        view = seating.seat_sheet_view(self.conn, self.sid)
        a2 = next(p for p in view["positions"] if p["seat_code"] == "A2")
        self.assertTrue(a2["closed"] and a2["holder"]["ticket_no"] == nos[1])

    def test_reserved_seat_closed_blocks_checkin_then_reassign(self):
        nos = self.buy([(1, False), (2, False)], biz="B-VC")
        self.checkin(nos[0])  # P1 已入场，启用时坐 A1
        self.enable([self.pos("A1"), self.pos("A2"), self.pos("A3")],
                    [self.occ(nos[0], "A1")], request_no="EN-VC")
        # V1（nos[1]，有效未核销）预留 A2
        self.assign(nos[1], "A2", "R-VC1")
        # 预留座在核销前被封
        seating.seat_close(self.conn, self.sid,
                           {"request_no": "C-VC-A2", "seat_code": "A2"})
        self.assertSeatError(409, "reserved_seat_closed", self.checkin, nos[1])
        # 改派到开放的 A3 后核销成功并转实际占用
        self.assign(nos[1], "A3", "R-VC2")
        res = self.checkin(nos[1])
        self.assertEqual(res["seat"]["seat_code"], "A3")
        self.assertEqual(self.final_code(nos[1]), "A3")
        # A2 封座且无活动持有者（预留已在改派时迁走）
        view = seating.seat_sheet_view(self.conn, self.sid)
        a2 = next(p for p in view["positions"] if p["seat_code"] == "A2")
        self.assertTrue(a2["closed"])
        self.assertIsNone(a2["holder"])


class PlannerTests(SeatTestBase):
    def _swap_world(self, with_temp=True, temp_acc=False, cycle_acc=False):
        """构造互换场景：P1@A1 <-> P2@A2；返回 (nos, 位置规格)。"""
        lines = [(1, cycle_acc), (2, cycle_acc)] if cycle_acc else [(1, False), (2, False)]
        nos = self.buy(lines, biz="B-SWAP")
        self.checkin(nos[0]); self.checkin(nos[1])
        seat_acc = "accessible" if cycle_acc else "regular"
        pos = [self.pos("A1", acc=seat_acc), self.pos("A2", acc=seat_acc),
               self.pos("A3", acc="accessible")]
        if with_temp:
            pos.append(self.pos("T1", kind="temporary", acc="accessible" if temp_acc else "regular"))
        self.enable(pos, [self.occ(nos[0], "A1"), self.occ(nos[1], "A2")],
                    request_no="EN-SWAP")
        return nos

    def test_chain_needs_no_temp(self):
        nos = self.buy([(1, False), (2, False)], biz="B-CHAIN")
        self.checkin(nos[0]); self.checkin(nos[1])
        self.enable([self.pos("A1"), self.pos("A2"), self.pos("A3")],
                    [self.occ(nos[0], "A1"), self.occ(nos[1], "A2")])
        # P2: A2->A3(空)；P1: A1->A2(刚腾空)
        res = self.plan([{"ticket_no": nos[1], "seat_code": "A3"},
                          {"ticket_no": nos[0], "seat_code": "A2"}], "P-CHAIN")
        self.assertEqual(res["move_count"], 2)
        seq = [(m["ticket_no"], m["source"]["seat_code"], m["destination"]["seat_code"])
               for m in res["moves"]]
        self.assertEqual(seq, [(nos[1], "A2", "A3"), (nos[0], "A1", "A2")])
        for i, mv in enumerate(res["moves"], 1):
            self.confirm(mv["move_no"], f"C-CHAIN-{i}")
        prog = seating.plan_progress(self.conn, res["progress"]["plan_id"])
        self.assertTrue(prog["completion_eligible"])
        self.assertEqual((self.final_code(nos[0]), self.final_code(nos[1])), ("A2", "A3"))

    def test_swap_uses_temp_and_sequence_is_forced(self):
        nos = self._swap_world(with_temp=True)
        res = self.plan([{"ticket_no": nos[0], "seat_code": "A2"},
                          {"ticket_no": nos[1], "seat_code": "A1"}], "P-SWAP")
        self.assertEqual(res["move_count"], 3)
        seq = [(m["ticket_no"], m["source"]["seat_code"], m["destination"]["seat_code"])
               for m in res["moves"]]
        # P1 先去临时位；P2 换到 A1；P1 再到 A2
        self.assertEqual(seq, [(nos[0], "A1", "T1"),
                                (nos[1], "A2", "A1"),
                                (nos[0], "T1", "A2")])
        mnos = self.move_nos(res)
        # 最后一条先确认 -> 起点不符
        err = self.assertSeatError(409, "move_source_not_current",
                                   self.confirm, mnos[2], "C-EARLY-LAST")
        self.assertIn("A1", err["message"])
        # 第二条先确认 -> 终点 A1 仍被 P1 占
        self.assertSeatError(409, "move_destination_occupied",
                             self.confirm, mnos[1], "C-EARLY-MID")
        # 按序确认
        self.confirm(mnos[0], "C-SWAP-1")
        self.confirm(mnos[1], "C-SWAP-2")
        self.confirm(mnos[2], "C-SWAP-3")
        prog = seating.plan_progress(self.conn, res["progress"]["plan_id"])
        self.assertTrue(prog["completion_eligible"], prog["blockers"])
        self.assertEqual((self.final_code(nos[0]), self.final_code(nos[1])), ("A2", "A1"))
        # 临时位已腾空
        view = seating.seat_sheet_view(self.conn, self.sid)
        t1 = next(p for p in view["positions"] if p["seat_code"] == "T1")
        self.assertTrue(t1["available_for_new_arrangement"])

    def test_swap_without_temp_is_infeasible(self):
        nos = self._swap_world(with_temp=False)
        err = self.assertSeatError(409, "plan_not_feasible", self.plan,
                                   [{"ticket_no": nos[0], "seat_code": "A2"},
                                    {"ticket_no": nos[1], "seat_code": "A1"}],
                                   "P-NOTEMP")
        codes = [o["code"] for o in err["obstacles"]]
        self.assertIn("no_suitable_temp_buffer", codes)
        # 失败无计划落库
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM seat_plans").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM seat_moves").fetchone()[0], 0)

    def test_accessible_cycle_needs_accessible_temp(self):
        # 两名无障碍观众互换，只有普通临时位 -> 无解
        nos = self._swap_world(with_temp=True, temp_acc=False, cycle_acc=True)
        self.assertSeatError(409, "plan_not_feasible", self.plan,
                             [{"ticket_no": nos[0], "seat_code": "A2"},
                              {"ticket_no": nos[1], "seat_code": "A1"}], "P-ACC-NO-T")
        # 追加无障碍临时位后成功
        seating.seat_add_positions(self.conn, self.sid,
                                   {"request_no": "ADD-T2",
                                    "positions": [self.pos("T2", kind="temporary", acc="accessible")]})
        res = self.plan([{"ticket_no": nos[0], "seat_code": "A2"},
                          {"ticket_no": nos[1], "seat_code": "A1"}], "P-ACC-T")
        self.assertEqual(res["move_count"], 3)
        self.assertEqual(res["moves"][0]["destination"]["seat_code"], "T2")
        for i, mv in enumerate(res["moves"], 1):
            self.confirm(mv["move_no"], f"C-ACC-{i}")
        self.assertEqual((self.final_code(nos[0]), self.final_code(nos[1])), ("A2", "A1"))

    def test_coverage_of_closed_and_temp_audience(self):
        nos = self.buy([(1, False), (2, False), (3, False)], biz="B-COV")
        for n in nos:
            self.checkin(n)
        self.enable([self.pos("A1"), self.pos("A2"), self.pos("A3"), self.pos("A4"),
                     self.pos("T1", kind="temporary")],
                    [self.occ(nos[0], "A1"), self.occ(nos[1], "A2"),
                     self.occ(nos[2], "T1")])
        seating.seat_close(self.conn, self.sid,
                           {"request_no": "C-A1", "seat_code": "A1"})
        # 坏计划只安排 P2，完全漏掉封闭位 P1 与临时位 P3
        err = self.assertSeatError(409, "plan_rejected", self.plan,
                                    [{"ticket_no": nos[1], "seat_code": "A3"}],
                                    "P-COV-BAD")
        cov = next(o for o in err["obstacles"] if o.get("code") == "uncovered_displaced_audience")
        missing_nos = {m["ticket_no"] for m in cov["missing"]}
        self.assertEqual(missing_nos, {nos[0], nos[2]})
        # 完整覆盖：P1(closed A1)->A4(空)；P3(T1)->A3(空)；P2 A2->? 目标需安排
        # 目标：P1->A4, P3->A3, P2->A2（原地，无指令）—— P2 已在 A2
        res = self.plan([{"ticket_no": nos[0], "seat_code": "A4"},
                          {"ticket_no": nos[2], "seat_code": "A3"},
                          {"ticket_no": nos[1], "seat_code": "A2"}], "P-COV-OK")
        self.assertEqual(res["move_count"], 2)
        for i, mv in enumerate(res["moves"], 1):
            self.confirm(mv["move_no"], f"C-COV-{i}")
        prog = seating.plan_progress(self.conn, res["progress"]["plan_id"])
        self.assertTrue(prog["completion_eligible"], prog["blockers"])

    def test_target_duplicate_closed_and_external_holder(self):
        nos = self._swap_world(with_temp=True)
        # 重复目标
        self.assertSeatError(409, "duplicate_target_seat", self.plan,
                             [{"ticket_no": nos[0], "seat_code": "A2"},
                              {"ticket_no": nos[1], "seat_code": "A2"}], "P-DUP-T")
        # 封闭目标
        seating.seat_close(self.conn, self.sid, {"request_no": "C-A2", "seat_code": "A2"})
        err = self.assertSeatError(409, "plan_rejected", self.plan,
                                   [{"ticket_no": nos[0], "seat_code": "A2"},
                                    {"ticket_no": nos[1], "seat_code": "A1"}], "P-CLOSED-T")
        self.assertTrue(any(r["code"] == "target_seat_closed"
                            for o in err["obstacles"] for r in o.get("reasons", [])))
        # 外部持有：新有效票预留 A3，组内目标 A3 且不把它加入
        extra = self.buy([(1, False)], biz="B-EXT")
        self.assign(extra[0], "A3", "R-EXT")
        # 先解封? A2 仍封；改用 A3 作为 nos[0] 目标，nos[1]->A1
        err2 = self.assertSeatError(409, "plan_rejected", self.plan,
                                    [{"ticket_no": nos[0], "seat_code": "A3"},
                                     {"ticket_no": nos[1], "seat_code": "A1"}], "P-EXT")
        self.assertTrue(any(r.get("code") == "target_seat_held_by_other"
                           for o in err2["obstacles"] for r in o.get("reasons", [])))

    def test_plan_idempotency_and_conflict(self):
        nos = self._swap_world(with_temp=True)
        body = {"request_no": "P-IDEM", "targets": [
            {"ticket_no": nos[0], "seat_code": "A2"},
            {"ticket_no": nos[1], "seat_code": "A1"}]}
        r1 = seating.submit_plan(self.conn, self.sid, body)
        r2 = seating.submit_plan(self.conn, self.sid, body)
        self.assertFalse(r1["idempotent"])
        self.assertTrue(r2["idempotent"])
        self.assertEqual(r2["plan_no"], r1["plan_no"])
        self.assertEqual([m["move_no"] for m in r2["moves"]],
                         [m["move_no"] for m in r1["moves"]])
        # 同号改内容
        changed = {"request_no": "P-IDEM", "targets": [
            {"ticket_no": nos[0], "seat_code": "A1"},
            {"ticket_no": nos[1], "seat_code": "A2"}]}
        self.assertSeatError(409, "seat_request_content_conflict",
                             seating.submit_plan, self.conn, self.sid, changed)
        doc = seating.get_request_result(self.conn, "P-IDEM")
        self.assertEqual(doc["kind"], "plan")
        self.assertEqual(doc["result"]["plan_no"], r1["plan_no"])
        self.assertSeatError(404, "seat_request_not_found",
                             seating.get_request_result, self.conn, "NO-SUCH-REQ")

    def test_duplicate_confirm_does_not_move_later_audience(self):
        nos = self._swap_world(with_temp=True)
        res = self.plan([{"ticket_no": nos[0], "seat_code": "A2"},
                          {"ticket_no": nos[1], "seat_code": "A1"}], "P-DUP-CONF")
        mnos = self.move_nos(res)
        self.confirm(mnos[0], "C-D1")
        self.confirm(mnos[1], "C-D2")
        self.confirm(mnos[2], "C-D3")  # P1 最终到 A2
        self.assertEqual(self.final_code(nos[0]), "A2")
        # 同一确认请求号原样重放 -> 同结果
        replay = seating.confirm_move(self.conn, mnos[0],
                                     {"request_no": "C-D1", "outcome": "arrived"})
        self.assertTrue(replay["idempotent"])
        # 用新请求号重复确认早已结清的第一条指令（P1 此后还执行了 T1->A2）
        dup = self.confirm(mnos[0], "C-DUP-NEW")
        self.assertFalse(dup["applied"])
        self.assertTrue(dup["idempotent"])
        # 观众绝不能被挪回 A1/T1
        self.assertEqual(self.final_code(nos[0]), "A2")
        self.assertEqual(self.final_code(nos[1]), "A1")

    def test_closure_midflight_truthful_and_replacement(self):
        nos = self._swap_world(with_temp=True)
        res = self.plan([{"ticket_no": nos[0], "seat_code": "A2"},
                          {"ticket_no": nos[1], "seat_code": "A1"}], "P-MID")
        mnos = self.move_nos(res)
        self.confirm(mnos[0], "C-M1")  # P1 A1->T1
        # 派发后封掉 P1 的最终目标 A2（此刻 P2 仍在 A2）
        seating.seat_close(self.conn, self.sid,
                           {"request_no": "C-CLOSE-A2", "seat_code": "A2",
                            "reason": "临时封座"})
        # P2 从已封的 A2 移出到 A1：允许，如实确认
        r2 = self.confirm(mnos[1], "C-M2")
        self.assertTrue(r2["applied"])
        self.assertTrue(r2["move"]["source_closed"])
        self.assertEqual(self.final_code(nos[1]), "A1")
        # P1 移入已封的 A2：现场确已移动则如实落账，带 destination_closed 标记
        r3 = self.confirm(mnos[2], "C-M3")
        self.assertTrue(r3["applied"])
        self.assertTrue(r3["destination_closed"])
        self.assertEqual(self.final_code(nos[0]), "A2")
        prog = seating.plan_progress(self.conn, res["progress"]["plan_id"])
        self.assertFalse(prog["completion_eligible"])
        self.assertIn("spectator_on_closed_seat", [b["code"] for b in prog["blockers"]])
        # 指令全部结清后更换整组安排：P1 从实际位置 A2(封闭) 移到 A3(开放)
        res2 = self.plan([{"ticket_no": nos[0], "seat_code": "A3"}], "P-REPLACE")
        self.assertEqual(res2["move_count"], 1)
        self.assertEqual(res2["moves"][0]["source"]["seat_code"], "A2")
        self.confirm(res2["moves"][0]["move_no"], "C-REPLACE-1")
        prog2 = seating.plan_progress(self.conn, res2["progress"]["plan_id"])
        self.assertTrue(prog2["completion_eligible"], prog2["blockers"])
        self.assertEqual(self.final_code(nos[0]), "A3")
        # 已完成的旧指令仍在、状态 arrived，未被抹掉
        old = seating.seat_move_view_by_no(self.conn, mnos[2])
        self.assertEqual(old["state"], "arrived")
        self.assertEqual(old["source"]["seat_code"], "T1")
        self.assertEqual(old["destination"]["seat_code"], "A2")

    def test_cancel_then_replace_from_actual_positions(self):
        nos = self.buy([(1, False), (2, False)], biz="B-CAN")
        self.checkin(nos[0]); self.checkin(nos[1])
        self.enable([self.pos("A1"), self.pos("A2"), self.pos("A3"), self.pos("A4")],
                    [self.occ(nos[0], "A1"), self.occ(nos[1], "A2")])
        res = self.plan([{"ticket_no": nos[0], "seat_code": "A3"},
                          {"ticket_no": nos[1], "seat_code": "A4"}], "P-CANCEL")
        mnos = self.move_nos(res)
        self.confirm(mnos[0], "C-CAN-1")  # P1 -> A3
        canc = self.confirm(mnos[1], "C-CAN-2", outcome="cancelled")
        self.assertTrue(canc["applied"])
        self.assertEqual(canc["move"]["state"], "cancelled")
        self.assertEqual(self.final_code(nos[1]), "A2")  # 没动
        prog = seating.plan_progress(self.conn, res["progress"]["plan_id"])
        self.assertEqual(prog["status"], "settled")
        self.assertFalse(prog["completion_eligible"])
        # 未结清计划已无 issued；可以更换安排，从实际位置 A2 继续到 A4
        res2 = self.plan([{"ticket_no": nos[1], "seat_code": "A4"}], "P-CANCEL2")
        self.assertEqual(res2["moves"][0]["source"]["seat_code"], "A2")
        self.confirm(res2["moves"][0]["move_no"], "C-CAN-3")
        prog2 = seating.plan_progress(self.conn, res2["progress"]["plan_id"])
        self.assertTrue(prog2["completion_eligible"], prog2["blockers"])

    def test_locks_block_new_assignment_but_uninvolved_seat_free(self):
        nos = self._swap_world(with_temp=True)
        res = self.plan([{"ticket_no": nos[0], "seat_code": "A2"},
                          {"ticket_no": nos[1], "seat_code": "A1"}], "P-LOCK")
        # 新有效票
        extra = self.buy([(1, False), (2, False)], biz="B-LOCK")
        # A2 是 move seq1? 实际 seq: P1 A1->T1(端点 A1/T1), P2 A2->A1(端点 A2/A1),
        # P1 T1->A2(端点 T1/A2)；A1/A2/T1 全部被锁。A3 空闲。
        self.assertSeatError(409, "seat_assignment_blocked", self.assign,
                             extra[0], "A2", "R-LOCKED")
        r = self.assign(extra[1], "A3", "R-FREE")
        self.assertTrue(r["changed"])
        # 计划进行中再提交新计划 -> active_plan_unsettled 障碍
        err = self.assertSeatError(409, "plan_rejected", self.plan,
                                   [{"ticket_no": extra[1], "seat_code": "A3"}], "P-NEW")
        self.assertTrue(any(o.get("code") == "active_plan_unsettled"
                            for o in err["obstacles"]))

    def test_restart_new_connection_preserves_state(self):
        nos = self._swap_world(with_temp=True)
        res = self.plan([{"ticket_no": nos[0], "seat_code": "A2"},
                          {"ticket_no": nos[1], "seat_code": "A1"}], "P-RESTART")
        mnos = self.move_nos(res)
        self.confirm(mnos[0], "C-RS-1")
        # 模拟重启：新连接（同一 SQLite 文件）
        self.conn.commit()
        conn2 = server.connect()
        try:
            doc = seating.get_request_result(conn2, "P-RESTART")
            self.assertEqual(doc["result"]["plan_no"], res["plan_no"])
            prog = seating.plan_progress(conn2, res["progress"]["plan_id"])
            self.assertEqual(prog["counts"]["arrived"], 1)
            self.assertEqual(prog["counts"]["issued"], 2)
            mv = seating.seat_move_view_by_no(conn2, mnos[0])
            self.assertEqual(mv["state"], "arrived")
            # 重启后继续确认其余指令
            seating.confirm_move(conn2, mnos[1], {"request_no": "C-RS-2", "outcome": "arrived"})
            seating.confirm_move(conn2, mnos[2], {"request_no": "C-RS-3", "outcome": "arrived"})
            prog2 = seating.plan_progress(conn2, res["progress"]["plan_id"])
            self.assertTrue(prog2["completion_eligible"])
        finally:
            conn2.close()

    def test_planner_random_instances_sequence_executable(self):
        """随机构造链/环混合布局：若规划器给出序列，则按序用确认守卫模拟必须成功。"""
        rng = random.Random(20261207)
        for case in range(60):
            tmp = tempfile.TemporaryDirectory()
            try:
                server.DB_PATH = os.path.join(tmp.name, f"rand_{case}.db")
                server.init_db()
                c = server.connect()
                did = c.execute(
                    "INSERT INTO deliverables(status,system_version,reason,created_at) "
                    "VALUES('valid',1,NULL,'t')").lastrowid
                dev = server.show_create_device(c, {"name": "d", "code": f"D{case}"})["id"]
                sv = server.show_create_sheet(c, {"sheet_no": f"XF-R{case}", "title": "r",
                    "deliverable_id": did,
                    "outputs": [{"output_key": "main", "label": "m", "package_digest": "p",
                                 "candidate_device_ids": [dev]}]})
                sid = sv["sheet"]["id"]
                gid = server.ticket_create_group(c, {"code": f"G{case}", "name": "g"})["id"]
                n = rng.randint(2, 6)
                lines = [(i + 1, rng.random() < 0.3) for i in range(n)]
                payload = {"biz_no": f"B-R{case}", "group_id": gid,
                           "max_self_charge_cents": 10 ** 12,
                           "new_tickets": [{"line_no": ln, "sheet_id": sid,
                                            "face_price_cents": 100,
                                            "accessibility_required": acc}
                                           for ln, acc in lines]}
                voucher, _ = server.ticket_operate(c, payload)
                tnos = [t["ticket_no"] for t in sorted(voucher["new_tickets"],
                                                        key=lambda x: x["line_no"])]
                for no in tnos:
                    server.ticket_checkin(c, no, {"sheet_id": sid})
                # 座位：n 个永久位 + 0..2 临时位（部分无障碍）
                pos_specs = [{"seat_code": f"P{i+1:02d}", "kind": "permanent",
                              "accessibility": "accessible" if lines[i][1] and rng.random() < 0.7
                              else ("accessible" if rng.random() < 0.2 else "regular")}
                             for i in range(n)]
                ntmp = rng.randint(0, 2)
                for j in range(ntmp):
                    pos_specs.append({"seat_code": f"T{j+1}", "kind": "temporary",
                                      "accessibility": "accessible" if rng.random() < 0.5
                                      else "regular"})
                # 初始落座：把 n 名观众放到前 n 个位置（可能包含临时位？临时位在列表尾部，
                # 为简化随机测试，初始只坐永久位）
                occ = [{"ticket_no": tnos[i], "seat_code": f"P{i+1:02d}"} for i in range(n)]
                try:
                    seating.seat_enable(c, sid, {"request_no": f"EN-R{case}",
                                                  "positions": pos_specs,
                                                  "initial_occupancies": occ})
                except seating.SeatError:
                    c.close(); tmp.cleanup(); continue
                # 随机目标：对永久位做一个随机排列映射（允许指向他人现位=链/环），
                # 并保证无障碍票的目标位无障碍（构造时校正）。
                perm = list(range(n))
                rng.shuffle(perm)
                code_of = {i: f"P{i+1:02d}" for i in range(n)}
                acc_seat_idx = [i for i, p in enumerate(pos_specs[:n])
                                 if p["accessibility"] == "accessible"]
                targets = []
                for i in range(n):
                    j = perm[i]
                    if lines[i][1] and pos_specs[j]["accessibility"] != "accessible":
                        if not acc_seat_idx:
                            break  # 无合规目标，跳过该实例
                        j = rng.choice(acc_seat_idx)
                    targets.append({"ticket_no": tnos[i], "seat_code": code_of[j]})
                else:
                    try:
                        res = seating.submit_plan(c, sid,
                                                  {"request_no": f"PL-R{case}",
                                                   "targets": targets})
                    except seating.SeatError as e:
                        # 只允许“确实无解”类障碍（缺临时缓冲/覆盖/持有），其余视为规划缺陷
                        codes = [o.get("code") for o in e.payload.get("obstacles", [])]
                        self.assertTrue(
                            set(codes) <= {"no_suitable_temp_buffer",
                                           "target_seat_held_by_other",
                                           "uncovered_displaced_audience",
                                           "active_plan_unsettled",
                                           "target_held_by_stationary_participant",
                                           "sequence_destination_busy",
                                           "plan_verification_failed"},
                            f"case {case} unexpected obstacles {codes}")
                        c.close(); tmp.cleanup(); continue
                    # 按序确认（每步都应通过守卫）
                    for k, mv in enumerate(res["moves"], 1):
                        r = seating.confirm_move(
                            c, mv["move_no"], {"request_no": f"C-R{case}-{k}",
                                               "outcome": "arrived"})
                        self.assertTrue(r["applied"], f"case {case} move {k} not applied")
                    prog = seating.plan_progress(c, res["progress"]["plan_id"])
                    self.assertTrue(prog["completion_eligible"],
                                    f"case {case} not complete: {[b['code'] for b in prog['blockers']]}")
                c.close()
            finally:
                tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
