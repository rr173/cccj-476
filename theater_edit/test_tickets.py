#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""团体联票 / 资助结算核心规则单元测试（临时 SQLite，不起 HTTP）。

覆盖：
- 团体与多笔资助登记（编号唯一、适用场次沿用放映单、到期时刻解析）
- 购买：多笔资助 + 自付款共同支付；整数分；补收受授权上限约束
- 到期判定边界：受理时刻 >= 到期时刻即到期（含相等）
- 到期资助只能沿用本次交回票上的该笔金额、且只能用于指定场次
- 未到期资助：先用交回票金额再用余额；没用完退回原笔；到期退回款计入到期未用
- 分配字典序：资助总额最大；并列按 (到期时刻, 资助编号)、新票行号升序取扣款多者
  （并用独立暴力枚举对随机小实例交叉验证规划器）
- 整次办理原子性：旧票不合格 / 超授权时一切原状；失败业务号可重试
- biz_no 幂等：原样重送返回同一凭据；同号改内容 409 冲突
- 核销核对票与场次；已核销票保留原结算且不可交回；已交回票失去入场资格
- 不同次出票的票可在同一次改办中一起交回；现金差额公式
- 新连接（模拟重启）后凭据与余额仍在
"""
import datetime as dt
import itertools
import json
import os
import random
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server  # noqa: E402

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
FUTURE = dt.datetime(2099, 1, 1, 0, 0, 0, tzinfo=UTC)
PAST = dt.datetime(2020, 1, 1, 0, 0, 0, tzinfo=UTC)


def brute_force_plan(grants, tickets):
    """独立暴力规划器（容量剪枝 DFS）：按比较顺序枚举扣款单元，
    求 (总资助, 字典序向量) 最优。仅用于小规模随机交叉验证。"""
    g_order = sorted(grants, key=lambda g: (g["expires_dt"], g["grant_no"]))
    t_order = sorted(range(len(tickets)), key=lambda i: (tickets[i]["line_no"], i))
    gcap = {g["grant_id"]: g["cap_cents"] for g in grants}
    g_index = {g["grant_id"]: i for i, g in enumerate(grants)}
    cells = []  # (gid, ti, upper) 按比较顺序
    for g in g_order:
        for ti in t_order:
            t = tickets[ti]
            if t["sheet_id"] in g["sheet_ids"]:
                cells.append((g["grant_id"], ti, min(g["cap_cents"], t["price_cents"])))
    g_use = {g["grant_id"]: 0 for g in grants}
    t_use = [0] * len(tickets)
    vec = [0] * len(cells)
    best_key = None
    best_alloc = {}

    def dfs(k, total):
        nonlocal best_key, best_alloc
        if k == len(cells):
            key = (total, tuple(vec))
            if best_key is None or key > best_key:
                best_key = key
                best_alloc = {(gid, ti): v for (gid, ti, _c), v in zip(cells, vec) if v > 0}
            return
        gid, ti, upper = cells[k]
        g_room = gcap[gid] - g_use[gid]
        t_room = tickets[ti]["price_cents"] - t_use[ti]
        for v in range(min(upper, g_room, t_room), -1, -1):
            vec[k] = v
            g_use[gid] += v
            t_use[ti] += v
            dfs(k + 1, total + v)
            g_use[gid] -= v
            t_use[ti] -= v
        vec[k] = 0

    dfs(0, 0)
    return best_alloc, best_key[0]


class TicketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        server.DB_PATH = os.path.join(self.tmp.name, "unit_ticket.db")
        server.init_db()
        self.conn = server.connect()
        did = self.conn.execute(
            "INSERT INTO deliverables(status,system_version,reason,created_at) "
            "VALUES('valid',1,NULL,'t')").lastrowid
        self.sheet_old = self._sheet("XF-SCH-OLD", "旧行程场", did)
        self.sheet_new = self._sheet("XF-SCH-NEW", "改程后合格场", did)
        self.sheet_other = self._sheet("XF-SCH-OTHER", "其他场", did)
        self.group = server.ticket_create_group(
            self.conn, {"code": "GRP-SCHOOL-1", "name": "星辰小学团"})
        self.gid = self.group["id"]

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _sheet(self, no, title, did):
        return self.conn.execute(
            "INSERT INTO show_sheets(sheet_no,title,deliverable_id,status,"
            "current_revision,created_at) VALUES(?,?,?,'draft',1,'t')",
            (no, title, did)).lastrowid

    def _grant(self, no, amount, sheets, expires=FUTURE, gid=None):
        return server.ticket_create_grant(self.conn, gid or self.gid, {
            "grant_no": no, "amount_cents": amount,
            "expires_at": expires.isoformat(),
            "sheet_ids": list(sheets)})

    def _operate(self, payload, now=T0):
        return server.ticket_operate(self.conn, payload, now=now)

    def _buy(self, biz, tickets, max_self=10 ** 9, now=T0, returns=None):
        p = {"biz_no": biz, "group_id": self.gid,
             "new_tickets": tickets, "max_self_charge_cents": max_self}
        if returns is not None:
            p["return_ticket_nos"] = returns
        return self._operate(p, now=now)

    def _ticket_no(self, voucher, idx=0, new=True):
        arr = voucher["new_tickets"] if new else voucher["returned_tickets"]
        return arr[idx]["ticket_no"]

    def _grants_snapshot(self):
        return {g["grant_no"]: {k: g[k] for k in
                                ("used_live_cents", "available_cents",
                                 "expired_unused_cents", "used_on_valid_cents",
                                 "used_on_checked_in_cents", "expired")}
                for g in server.ticket_list_grants(self.conn, self.gid)}

    # ------------------------------------------------------------ 登记与校验
    def test_group_and_grant_registration(self):
        g2 = server.ticket_create_group(self.conn, {"name": "第二团体"})
        self.assertTrue(g2["code"].startswith("GRP-"))
        with self.assertRaises(server.TicketError) as cm:
            server.ticket_create_group(self.conn, {"code": "GRP-SCHOOL-1", "name": "x"})
        self.assertEqual(cm.exception.code, 409)
        with self.assertRaises(server.TicketError) as cm2:
            server.ticket_create_grant(self.conn, self.gid, {
                "grant_no": "ZZ-BAD", "amount_cents": 100, "expires_at": "not-a-time",
                "sheet_ids": [self.sheet_old]})
        self.assertEqual(cm2.exception.code, 400)
        with self.assertRaises(server.TicketError) as cm3:
            server.ticket_create_grant(self.conn, self.gid, {
                "grant_no": "ZZ-NOSHEET", "amount_cents": 100,
                "expires_at": FUTURE.isoformat()})
        self.assertEqual(cm3.exception.code, 400)
        with self.assertRaises(server.TicketError) as cm4:
            server.ticket_create_grant(self.conn, self.gid, {
                "grant_no": "ZZ-MISS", "amount_cents": 100,
                "expires_at": FUTURE.isoformat(), "sheet_ids": [99999]})
        self.assertEqual(cm4.exception.code, 404)
        # 单号方式解析场次
        gr = server.ticket_create_grant(self.conn, self.gid, {
            "grant_no": "ZZ-BYNOS", "amount_cents": 5000,
            "expires_at": FUTURE.isoformat(), "sheet_nos": ["XF-SCH-NEW"]})
        self.assertEqual([s["sheet_id"] for s in gr["applicable_sheets"]], [self.sheet_new])

    def test_amounts_must_be_integer_cents(self):
        self._grant("ZZ-G", 1000, [self.sheet_old])
        with self.assertRaises(server.TicketError) as cm:
            self._buy("B-BAD-AMT", [{"line_no": 1, "sheet_id": self.sheet_old,
                                     "face_price_cents": 12.5}])
        self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(server.TicketError) as cm2:
            self._buy("B-NEG", [{"line_no": 1, "sheet_id": self.sheet_old,
                                 "face_price_cents": -1}])
        self.assertEqual(cm2.exception.code, 400)

    def test_empty_operation_and_unknown_group(self):
        with self.assertRaises(server.TicketError) as cm:
            self._operate({"biz_no": "B-EMPTY", "group_id": self.gid,
                          "new_tickets": [], "max_self_charge_cents": 0})
        self.assertEqual(cm.exception.payload["error"], "empty_operation")
        with self.assertRaises(server.TicketError) as cm2:
            self._operate({"biz_no": "B-NOGROUP", "group_id": 99999,
                           "new_tickets": [{"line_no": 1, "sheet_id": self.sheet_old,
                                            "face_price_cents": 100}]})
        self.assertEqual(cm2.exception.code, 404)

    # ------------------------------------------------------------ 购买与分摊
    def test_purchase_grant_plus_self_and_cash(self):
        self._grant("ZZ-A", 20000, [self.sheet_old])
        v, replayed = self._buy("B-PURCHASE", [
            {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 30000}],
            max_self=100000)
        self.assertFalse(replayed)
        self.assertEqual(v["kind"], "purchase")
        nt = v["new_tickets"][0]
        self.assertEqual(nt["grant_lines"],
                         [{"source_kind": "grant", "grant_id": 1,
                           "grant_no": "ZZ-A", "amount_cents": 20000}])
        self.assertEqual(nt["self_cents"], 10000)
        self.assertEqual(v["cash_settlement"]["collect_cents"], 10000)
        self.assertEqual(v["cash_settlement"]["refund_cents"], 0)
        tv = server.ticket_view(self.conn, ticket_no=nt["ticket_no"])
        self.assertEqual(tv["status"], "valid")
        self.assertEqual(tv["entry_state"], "admissible")
        gv = server.ticket_grant_view(self.conn, grant_no="ZZ-A")
        self.assertEqual(gv["used_on_valid_cents"], 20000)
        self.assertEqual(gv["available_cents"], 0)
        self.assertEqual(gv["expired_unused_cents"], 0)
        # 行号重复被拒
        with self.assertRaises(server.TicketError) as cm:
            self._buy("B-DUP-LINE", [
                {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 100},
                {"line_no": 1, "sheet_id": self.sheet_new, "face_price_cents": 100}])
        self.assertEqual(cm.exception.payload["error"], "duplicate_line_no")

    def test_purchase_cannot_exceed_self_authorization_atomically(self):
        # 无合格资助 -> 全额自付；授权 30000 < 50000
        self._grant("ZZ-ONLY-OTHER", 1000, [self.sheet_other])
        before = self._grants_snapshot()
        with self.assertRaises(server.TicketError) as cm:
            self._buy("B-CAP-FAIL", [
                {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 50000}],
                max_self=30000)
        self.assertEqual(cm.exception.code, 409)
        self.assertEqual(cm.exception.payload["error"],
                         "self_charge_exceeds_authorization")
        self.assertEqual(cm.exception.payload["required_collect_cents"], 50000)
        # 原子性：没有业务号留痕、没有票、余额不变
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM ticket_ops WHERE biz_no='B-CAP-FAIL'").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)
        self.assertEqual(self._grants_snapshot(), before)
        # 同号放大授权后重试成功（失败请求允许重新尝试，内容可不同）
        v, _ = self._buy("B-CAP-FAIL", [
            {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 50000}],
            max_self=60000)
        self.assertEqual(v["cash_settlement"]["collect_cents"], 50000)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tickets").fetchone()[0], 1)

    # ------------------------------------------------------------ 到期规则
    def test_expired_grant_unusable_without_returned_ticket(self):
        e = T0  # 受理时刻 == 到期时刻 -> 已到期
        self._grant("ZZ-EX", 20000, [self.sheet_old, self.sheet_new], expires=e)
        v, _ = self._buy("B-EX-NORET", [
            {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 30000}],
            now=e)
        nt = v["new_tickets"][0]
        self.assertEqual(nt["grant_lines"], [])
        self.assertEqual(nt["self_cents"], 30000)
        gv = server.ticket_grant_view(self.conn, grant_no="ZZ-EX", at=e)
        self.assertTrue(gv["expired"])
        self.assertEqual(gv["available_cents"], 0)
        self.assertEqual(gv["expired_unused_cents"], 20000)  # 初始额度全部到期未用

    def test_expired_grant_carried_with_old_ticket_to_qualifying_session(self):
        e = T0
        now_issue = e - dt.timedelta(seconds=30)
        self._grant("ZZ-EX", 20000, [self.sheet_old, self.sheet_new], expires=e)
        # 到期前出票：资助付 20000，自付 10000
        v1, _ = self._buy("B-OLD", [
            {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 30000}],
            max_self=100000, now=now_issue)
        old_no = self._ticket_no(v1)
        self.assertEqual(v1["new_tickets"][0]["self_cents"], 10000)
        # 到期时刻点（相等）受理改办：旧票改到该资助指定的新场次
        v2, replayed = self._buy("B-CHANGE", [
            {"line_no": 1, "sheet_id": self.sheet_new, "face_price_cents": 25000}],
            max_self=100000, now=e, returns=[old_no])
        self.assertFalse(replayed)
        self.assertEqual(v2["kind"], "change")
        nt = v2["new_tickets"][0]
        self.assertEqual(nt["sheet_id"], self.sheet_new)
        self.assertEqual([(l["grant_no"], l["amount_cents"]) for l in nt["grant_lines"]],
                         [("ZZ-EX", 20000)])
        self.assertEqual(nt["self_cents"], 5000)
        # 现金：新自付 5000 - 旧票自付凭据 10000 = 退 5000
        cs = v2["cash_settlement"]
        self.assertEqual((cs["new_self_cents"], cs["returned_self_cents"],
                          cs["net_cents"], cs["refund_cents"]), (5000, 10000, -5000, 5000))
        gs = next(g for g in v2["grant_settlements"] if g["grant_no"] == "ZZ-EX")
        self.assertTrue(gs["expired_at_accept"])
        self.assertEqual((gs["old_held_cents"], gs["new_used_cents"],
                           gs["reused_returned_cents"], gs["used_balance_cents"],
                           gs["returned_to_grant_cents"]), (20000, 20000, 20000, 0, 0))
        # 旧票失去资格；新票有效；资助 20000 仍用于有效新票，到期未用为 0
        self.assertEqual(server.ticket_view(self.conn, ticket_no=old_no)["status"],
                         "returned")
        gv = server.ticket_grant_view(self.conn, grant_no="ZZ-EX", at=e)
        self.assertEqual(gv["used_on_valid_cents"], 20000)
        self.assertEqual(gv["expired_unused_cents"], 0)

    def test_expired_grant_cannot_follow_to_non_designated_sheet(self):
        e = T0
        now_issue = e - dt.timedelta(seconds=30)
        self._grant("ZZ-EX", 20000, [self.sheet_old, self.sheet_new], expires=e)
        v1, _ = self._buy("B-OLD", [
            {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 30000}],
            now=now_issue)
        old_no = self._ticket_no(v1)
        # 改到资助未指定的 OTHER 场：办理本身成功，但到期资助不能跟随，
        # 交回的 20000 全部成为到期未用；新票全额自付，旧自付 10000 抵消后退还。
        v2, _ = self._buy("B-CHG-BAD", [
            {"line_no": 1, "sheet_id": self.sheet_other, "face_price_cents": 1000}],
            now=e, returns=[old_no])
        nt = v2["new_tickets"][0]
        self.assertEqual(nt["grant_lines"], [])
        self.assertEqual(nt["self_cents"], 1000)
        gs = v2["grant_settlements"][0]
        self.assertEqual((gs["old_held_cents"], gs["new_used_cents"],
                          gs["returned_to_grant_cents"]), (20000, 0, 20000))
        self.assertEqual(v2["cash_settlement"]["refund_cents"], 9000)
        gv = server.ticket_grant_view(self.conn, grant_no="ZZ-EX", at=e)
        self.assertEqual(gv["used_live_cents"], 0)
        self.assertEqual(gv["expired_unused_cents"], 20000)
        self.assertEqual(server.ticket_view(self.conn, ticket_no=old_no)["status"],
                         "returned")

    def test_expired_leftover_return_becomes_expired_unused(self):
        e = T0
        self._grant("ZZ-EX", 20000, [self.sheet_old, self.sheet_new], expires=e)
        v1, _ = self._buy("B-OLD", [
            {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 20000}],
            now=e - dt.timedelta(seconds=10))
        old_no = self._ticket_no(v1)
        # 新合格票只需要 12000 资助；交回的 20000 中 8000 没用完
        v2, _ = self._buy("B-CHG", [
            {"line_no": 1, "sheet_id": self.sheet_new, "face_price_cents": 12000}],
            now=e, returns=[old_no])
        gs = v2["grant_settlements"][0]
        self.assertEqual(gs["new_used_cents"], 12000)
        self.assertEqual(gs["reused_returned_cents"], 12000)
        self.assertEqual(gs["returned_to_grant_cents"], 8000)
        gv = server.ticket_grant_view(self.conn, grant_no="ZZ-EX", at=e)
        self.assertEqual(gv["used_on_valid_cents"], 12000)
        self.assertEqual(gv["expired_unused_cents"], 8000)
        self.assertEqual(gv["available_cents"], 0)

    def test_non_expired_grant_consumes_returned_first_then_balance(self):
        self._grant("ZZ-K", 50000, [self.sheet_old, self.sheet_new])
        v1, _ = self._buy("B-O1", [
            {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 30000}])
        old_no = self._ticket_no(v1)
        gv0 = server.ticket_grant_view(self.conn, grant_no="ZZ-K")
        self.assertEqual(gv0["available_cents"], 20000)  # 50000 - 30000
        # 改到新场，新票 40000：r=30000 先用，余额补 10000
        v2, _ = self._buy("B-C1", [
            {"line_no": 1, "sheet_id": self.sheet_new, "face_price_cents": 40000}],
            returns=[old_no])
        gs = v2["grant_settlements"][0]
        self.assertEqual((gs["old_held_cents"], gs["balance_before_cents"],
                          gs["new_used_cents"], gs["reused_returned_cents"],
                          gs["used_balance_cents"], gs["returned_to_grant_cents"]),
                         (30000, 20000, 40000, 30000, 10000, 0))
        gv = server.ticket_grant_view(self.conn, grant_no="ZZ-K")
        self.assertEqual(gv["used_on_valid_cents"], 40000)
        self.assertEqual(gv["available_cents"], 10000)

    def test_non_expired_grant_leftover_returned_to_balance(self):
        # 独立团体，避免其他资助干扰字典序
        g2 = server.ticket_create_group(self.conn, {"code": "GRP-ISO", "name": "隔离团"})
        gid2 = g2["id"]
        server.ticket_create_grant(self.conn, gid2, {
            "grant_no": "ZZ-K2", "amount_cents": 50000,
            "expires_at": FUTURE.isoformat(),
            "sheet_ids": [self.sheet_old, self.sheet_new]})

        def buy2(biz, tickets, returns=None):
            p = {"biz_no": biz, "group_id": gid2, "new_tickets": tickets,
                 "max_self_charge_cents": 10 ** 9}
            if returns is not None:
                p["return_ticket_nos"] = returns
            return server.ticket_operate(self.conn, p, now=T0)

        v1, _ = buy2("B-O2", [
            {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 30000}])
        old2 = v1["new_tickets"][0]["ticket_no"]
        # 新票只要 20000：交回的 30000 用 20000，剩 10000 退回原笔余额
        v4, _ = buy2("B-C2", [
            {"line_no": 1, "sheet_id": self.sheet_new, "face_price_cents": 20000}],
            returns=[old2])
        gs4 = v4["grant_settlements"][0]
        self.assertEqual((gs4["old_held_cents"], gs4["new_used_cents"],
                          gs4["reused_returned_cents"], gs4["used_balance_cents"],
                          gs4["returned_to_grant_cents"]),
                         (30000, 20000, 20000, 0, 10000))
        gv2 = server.ticket_grant_view(self.conn, grant_no="ZZ-K2")
        self.assertEqual(gv2["used_on_valid_cents"], 20000)
        self.assertEqual(gv2["available_cents"], 30000)  # 原余额 20000 + 退回 10000
        self.assertEqual(v4["cash_settlement"]["net_cents"], 0)

    # ------------------------------------------------------------ 字典序最优
    def test_tiebreak_order_expiry_grantno_lineno(self):
        e_early = dt.datetime(2029, 1, 1, tzinfo=UTC)
        e_late = dt.datetime(2030, 1, 1, tzinfo=UTC)
        # ZZ-B 到期更早 -> 即使编号字典序靠后也排第一
        self._grant("ZZ-A", 10000, [self.sheet_old], expires=e_late)
        self._grant("ZZ-B", 10000, [self.sheet_old], expires=e_early)
        v, _ = self._buy("B-TIE", [
            {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 10000},
            {"line_no": 2, "sheet_id": self.sheet_old, "face_price_cents": 10000}])
        self.assertEqual(v["totals"]["new_grant_cents"], 20000)
        t1, t2 = v["new_tickets"]
        # 第一优先单元 (ZZ-B, 行1) 取满 10000
        self.assertEqual([(l["grant_no"], l["amount_cents"]) for l in t1["grant_lines"]],
                         [("ZZ-B", 10000)])
        # ZZ-B 额度耗尽；行2 由 ZZ-A 支付
        self.assertEqual([(l["grant_no"], l["amount_cents"]) for l in t2["grant_lines"]],
                         [("ZZ-A", 10000)])

    def test_optimizer_matches_bruteforce_random(self):
        rnd = random.Random(20261207)
        base = dt.datetime(2030, 1, 1, tzinfo=UTC)
        for case in range(120):
            ng = rnd.randint(1, 2)
            nt = rnd.randint(1, 3)
            ns = rnd.randint(1, 3)
            sheet_ids = [self.sheet_old, self.sheet_new, self.sheet_other][:ns]
            grants = []
            gplan = []
            for gi in range(ng):
                gid = 1000 + gi
                cap = rnd.randint(0, 5)
                exp = base - dt.timedelta(days=rnd.randint(0, 500))
                gs = set(rnd.sample(sheet_ids, rnd.randint(1, ns)))
                no = f"ZZ-R{gi:02d}"
                grants.append({"grant_id": gid, "grant_no": no,
                              "expires_dt": exp, "cap_cents": cap, "sheet_ids": gs})
                gplan.append(grants[-1])
            tickets = []
            tplan = []
            for ti in range(nt):
                price = rnd.randint(0, 5)
                line = rnd.randint(1, 5)
                sh = rnd.choice(sheet_ids)
                tickets.append({"line_no": line, "sheet_id": sh, "price_cents": price})
                tplan.append(tickets[-1])
            plan = server.ticket_allocate(gplan, tplan)
            exp_alloc, exp_total = brute_force_plan(grants, tickets)
            self.assertEqual(plan["total_grant"], exp_total, f"case {case} total")
            self.assertEqual(plan["alloc"], exp_alloc, f"case {case} alloc")
            # 每张票资助合计不超过票价，自付非负且补齐
            for ti, t in enumerate(tplan):
                gt = sum(v for (gid, k), v in plan["alloc"].items() if k == ti)
                self.assertLessEqual(gt, t["price_cents"])
                self.assertEqual(plan["self_by_ticket"][ti], t["price_cents"] - gt)

    # ------------------------------------------------------------ 原子性 / 幂等
    def test_invalid_returned_ticket_keeps_everything(self):
        self._grant("ZZ-K", 30000, [self.sheet_old])
        v, _ = self._buy("B-OK", [
            {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 30000}])
        old_no = self._ticket_no(v)
        # 核销该票
        server.ticket_checkin(self.conn, old_no, {"sheet_id": self.sheet_old})
        snap_ticket = server.ticket_view(self.conn, ticket_no=old_no)
        snap_grants = self._grants_snapshot()
        with self.assertRaises(server.TicketError) as cm:
            self._buy("B-BAD-RET", [], returns=[old_no])
        self.assertEqual(cm.exception.code, 409)
        self.assertIn(cm.exception.payload["error"],
                      ("ticket_already_checked_in", "ticket_not_returnable"))
        # 原票与资助余额原状
        now_ticket = server.ticket_view(self.conn, ticket_no=old_no)
        self.assertEqual(now_ticket["status"], "checked_in")
        self.assertEqual(now_ticket["checked_in_at"] is not None, True)
        self.assertEqual(self._grants_snapshot(), snap_grants)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM ticket_ops WHERE biz_no='B-BAD-RET'").fetchone()[0], 0)
        # 交回不存在的票 / 别团体的票
        with self.assertRaises(server.TicketError) as cm2:
            self._buy("B-MISSING-RET", [], returns=["LP-NOPE"])
        self.assertEqual(cm2.exception.code, 404)

    def test_biz_no_replay_returns_original_and_conflict_on_change(self):
        self._grant("ZZ-K", 20000, [self.sheet_old])
        payload = {"biz_no": "B-IDEM", "group_id": self.gid,
                   "new_tickets": [{"line_no": 1, "sheet_id": self.sheet_old,
                                     "face_price_cents": 25000}],
                   "max_self_charge_cents": 100000}
        v1, r1 = self._operate(payload)
        self.assertFalse(r1)
        n_tickets = self.conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        # 原样重送
        v2, r2 = self._operate(payload)
        self.assertTrue(r2)
        self.assertEqual(v2["op_id"], v1["op_id"])
        self.assertEqual(v2, v1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0],
                         n_tickets)
        # 同号改内容 -> 冲突，且冲突载荷带回最初凭据
        changed = json.loads(json.dumps(payload, ensure_ascii=False))
        changed["new_tickets"][0]["face_price_cents"] = 26000
        with self.assertRaises(server.TicketError) as cm:
            self._operate(changed)
        self.assertEqual(cm.exception.code, 409)
        self.assertEqual(cm.exception.payload["error"], "biz_no_content_conflict")
        self.assertEqual(cm.exception.payload["original_voucher"]["op_id"], v1["op_id"])
        # 查询凭据
        got = server.ticket_get_op_voucher(self.conn, "B-IDEM")
        self.assertEqual(got["voucher"]["biz_no"], "B-IDEM")
        with self.assertRaises(server.TicketError) as cm3:
            server.ticket_get_op_voucher(self.conn, "B-NEVER")
        self.assertEqual(cm3.exception.code, 404)

    # ------------------------------------------------------------ 核销
    def test_checkin_verifies_ticket_and_sheet(self):
        self._grant("ZZ-K", 1000, [self.sheet_old, self.sheet_new])
        v, _ = self._buy("B-CI", [
            {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 1000}])
        no = self._ticket_no(v)
        # 场次不符
        with self.assertRaises(server.TicketError) as cm:
            server.ticket_checkin(self.conn, no, {"sheet_id": self.sheet_new})
        self.assertEqual(cm.exception.code, 409)
        self.assertEqual(cm.exception.payload["error"], "checkin_sheet_mismatch")
        # 正确场次核销
        r = server.ticket_checkin(self.conn, no, {"sheet_no": "XF-SCH-OLD"})
        self.assertFalse(r["idempotent"])
        tv = server.ticket_view(self.conn, ticket_no=no)
        self.assertEqual(tv["status"], "checked_in")
        self.assertEqual(tv["entry_state"], "checked_in")
        # 重复核销幂等
        r2 = server.ticket_checkin(self.conn, no, {"sheet_id": self.sheet_old})
        self.assertTrue(r2["idempotent"])
        # 已核销票不能交回
        with self.assertRaises(server.TicketError) as cm2:
            self._buy("B-RET-CHECKED", [], returns=[no])
        self.assertEqual(cm2.exception.payload["error"], "ticket_already_checked_in")
        # 交回后的票核销被拒（另造一张自付票走完整交回）
        v3, _ = self._buy("B-SELF-ONLY", [
            {"line_no": 1, "sheet_id": self.sheet_new, "face_price_cents": 500}])
        no3 = self._ticket_no(v3)
        self._buy("B-RET-SELF", [], returns=[no3])
        with self.assertRaises(server.TicketError) as cm3:
            server.ticket_checkin(self.conn, no3, {"sheet_id": self.sheet_new})
        self.assertEqual(cm3.exception.payload["error"], "ticket_returned_no_entry")

    # ------------------------------------------------------------ 跨次合办 / 退款
    def test_cross_issue_combined_return_and_cash_formula(self):
        self._grant("ZZ-K", 40000, [self.sheet_old, self.sheet_new])
        # 第一次出票：票 A（OLD，30000：资助 30000）
        va, _ = self._buy("B-A", [
            {"line_no": 7, "sheet_id": self.sheet_old, "face_price_cents": 30000}])
        no_a = self._ticket_no(va)
        # 第二次出票（不同业务号）：票 B（NEW，20000：自付 20000，因资助余额剩 10000）
        vb, _ = self._buy("B-B", [
            {"line_no": 3, "sheet_id": self.sheet_new, "face_price_cents": 20000}])
        tb = vb["new_tickets"][0]
        self.assertEqual(tb["grant_total_cents"], 10000)
        self.assertEqual(tb["self_cents"], 10000)
        no_b = tb["ticket_no"]
        # 同一次改办交回 A、B（来自不同次出票），出新票两张
        v, _ = self._buy("B-MERGE", [
            {"line_no": 1, "sheet_id": self.sheet_new, "face_price_cents": 35000},
            {"line_no": 2, "sheet_id": self.sheet_old, "face_price_cents": 15000}],
            max_self=200000, returns=[no_a, no_b])
        self.assertEqual(len(v["returned_tickets"]), 2)
        returned_nos = {t["ticket_no"] for t in v["returned_tickets"]}
        self.assertEqual(returned_nos, {no_a, no_b})
        # 旧票凭据各自保留原分摊
        ra = next(t for t in v["returned_tickets"] if t["ticket_no"] == no_a)
        rb = next(t for t in v["returned_tickets"] if t["ticket_no"] == no_b)
        self.assertEqual([(l["grant_no"], l["amount_cents"]) for l in ra["grant_lines"]],
                         [("ZZ-K", 30000)])
        self.assertEqual(rb["self_cents"], 10000)
        # 新票总额 50000；可⽤资源 r = 30000+10000=40000（两旧票 K 行），余额 0
        # => 资助总额 40000，新自付合计 10000；旧自付合计 = A 0 + B 10000 = 10000
        cs = v["cash_settlement"]
        gs_k = next(g for g in v["grant_settlements"] if g["grant_no"] == "ZZ-K")
        self.assertEqual(gs_k["old_held_cents"], 40000)  # 两张不同次旧票上的 K 占用合计
        self.assertEqual(gs_k["new_used_cents"], 40000)
        self.assertEqual(v["totals"]["new_grant_cents"], 40000)
        self.assertEqual(cs["new_self_cents"], 10000)
        self.assertEqual(cs["returned_self_cents"], 10000)
        self.assertEqual(cs["net_cents"], 0)
        # 两张旧票均 returned；两张新票 valid
        self.assertEqual(server.ticket_view(self.conn, ticket_no=no_a)["status"], "returned")
        self.assertEqual(server.ticket_view(self.conn, ticket_no=no_b)["status"], "returned")
        self.assertEqual(len(v["new_tickets"]), 2)
        for nt in v["new_tickets"]:
            self.assertEqual(server.ticket_view(self.conn,
                                               ticket_no=nt["ticket_no"])["status"], "valid")
        # 重复交回同一批票 -> 冲突且无新办理
        with self.assertRaises(server.TicketError) as cm:
            self._buy("B-RE-RET", [], returns=[no_a])
        self.assertEqual(cm.exception.code, 409)
        self.assertEqual(cm.exception.payload["error"], "ticket_already_returned")

    def test_refund_only_returns_self_and_grant_to_balance(self):
        self._grant("ZZ-K", 10000, [self.sheet_old])
        v, _ = self._buy("B-BUY", [
            {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 15000}])
        no = self._ticket_no(v)
        self.assertEqual(v["new_tickets"][0]["self_cents"], 5000)
        vr, _ = self._buy("B-REFUND", [], returns=[no])
        self.assertEqual(vr["kind"], "refund")
        self.assertEqual(vr["cash_settlement"]["refund_cents"], 5000)
        gs = vr["grant_settlements"][0]
        self.assertEqual(gs["old_held_cents"], 10000)
        self.assertEqual(gs["new_used_cents"], 0)
        self.assertEqual(gs["returned_to_grant_cents"], 10000)
        gv = server.ticket_grant_view(self.conn, grant_no="ZZ-K")
        self.assertEqual(gv["used_live_cents"], 0)
        self.assertEqual(gv["available_cents"], 10000)

    # ------------------------------------------------------------ 重启续存
    def test_state_survives_new_connection(self):
        self._grant("ZZ-K", 20000, [self.sheet_old, self.sheet_new], expires=FUTURE)
        v, _ = self._buy("B-RESTART", [
            {"line_no": 1, "sheet_id": self.sheet_old, "face_price_cents": 28000}])
        no = self._ticket_no(v)
        self._buy("B-CHG-RS", [
            {"line_no": 2, "sheet_id": self.sheet_new, "face_price_cents": 18000}],
            returns=[no])
        self.conn.close()
        conn2 = server.connect()
        try:
            voucher = server.ticket_get_op_voucher(conn2, "B-CHG-RS")["voucher"]
            self.assertEqual(voucher["biz_no"], "B-CHG-RS")
            self.assertEqual(voucher["cash_settlement"]["refund_cents"], 8000)
            gv = server.ticket_grant_view(conn2, grant_no="ZZ-K")
            self.assertEqual(gv["used_on_valid_cents"], 18000)
            tv = server.ticket_view(conn2, ticket_no=no)
            self.assertEqual(tv["status"], "returned")
            group = server.ticket_group_view(conn2, self.gid)
            self.assertEqual(group["finance_summary"]["returned_count"], 1)
            self.assertEqual(group["finance_summary"]["admissible_count"], 1)
            # 新连接上仍可写：核销新票
            new_no = voucher["new_tickets"][0]["ticket_no"]
            ci = server.ticket_checkin(conn2, new_no, {"sheet_id": self.sheet_new})
            self.assertFalse(ci["idempotent"])
            self.assertEqual(server.ticket_view(
                conn2, ticket_no=new_no)["status"], "checked_in")
        finally:
            conn2.close()
        self.conn = server.connect()


if __name__ == "__main__":
    unittest.main(verbosity=2)
