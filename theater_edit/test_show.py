#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""放映控制核心状态机单元测试（临时 SQLite，不起 HTTP）。

覆盖：
- 建单必须引用 valid 交片；修订换单后旧修订就绪不生效
- 完整匹配一次占住整组、同设备不担任两个输出、失败无半组占用
- 已放行修订重试返回原安排（同 screening / 同 permit）
- 跨单竞争同一台设备：后者拿到 device_busy；前者结束后后者可放行
- 中止：未发出许可立即收回并释放；已发出许可等待 finish
- 重复/迟到 finish 只作用于所属许可，不释放新占用
- 轮询重试取得同一份许可、按编号去重所需的服务端语义
- 新连接（模拟重启）后放行结果与未解除占用仍在
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server  # noqa: E402


class ShowControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        server.DB_PATH = os.path.join(self.tmp.name, "unit_show.db")
        server.init_db()
        self.conn = server.connect()
        # 直接放一条“有效交片”（放映域只认 deliverables.status='valid'）
        self.did = self.conn.execute(
            "INSERT INTO deliverables(status,system_version,reason,created_at) "
            "VALUES('valid',1,NULL,'t')").lastrowid
        self.d_busy = server.show_create_device(self.conn, {"name": "共享终端", "code": "D-SHARED"})["id"]
        self.d_main1 = server.show_create_device(self.conn, {"name": "主屏甲", "code": "D-M1"})["id"]
        self.d_sub1 = server.show_create_device(self.conn, {"name": "字幕甲", "code": "D-S1"})["id"]
        self.d_ha1 = server.show_create_device(self.conn, {"name": "听障甲", "code": "D-H1"})["id"]

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def sheet_payload(self, outputs, deliverable=None, no=None):
        p = {"deliverable_id": deliverable or self.did, "outputs": outputs}
        if no:
            p["sheet_no"] = no
        return p

    def three_outputs(self, main_digest="pkg-main-v1", sub_digest="pkg-sub-v1",
                      ha_digest="pkg-ha-v1"):
        return [
            {"output_key": "main", "label": "主屏", "package_digest": main_digest,
             "candidate_device_ids": [self.d_main1]},
            {"output_key": "subtitle", "label": "字幕屏", "package_digest": sub_digest,
             "candidate_device_ids": [self.d_sub1, self.d_busy]},
            {"output_key": "hearing", "label": "听障辅助终端", "package_digest": ha_digest,
             "candidate_device_ids": [self.d_ha1, self.d_busy]},
        ]

    def ready_all(self, sid, rev, outputs):
        for o in outputs:
            for did in o["candidate_device_ids"]:
                server.show_report_readiness(self.conn, did, {
                    "sheet_id": sid, "revision": rev, "output_key": o["output_key"],
                    "package_digest": o["package_digest"], "ready": True})

    def test_sheet_requires_valid_deliverable(self):
        self.conn.execute(
            "INSERT INTO deliverables(status,system_version,reason,created_at) "
            "VALUES('blocked',2,'x','t')")
        blocked_did = self.conn.execute("SELECT MAX(id) FROM deliverables").fetchone()[0]
        with self.assertRaises(server.ApiError) as cm:
            server.show_create_sheet(self.conn, self.sheet_payload(
                self.three_outputs(), deliverable=blocked_did))
        self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(server.ApiError) as cm2:
            server.show_create_sheet(self.conn, self.sheet_payload(
                self.three_outputs(), deliverable=9999))
        self.assertEqual(cm2.exception.code, 404)

    def test_revision_scopes_readiness_and_release_is_atomic(self):
        view = server.show_create_sheet(self.conn, self.sheet_payload(
            self.three_outputs(), no="XF-T1"))
        sid = view["sheet"]["id"]
        outs_v1 = self.three_outputs()
        self.ready_all(sid, 1, outs_v1)
        # 放行前换单：主屏包摘要 v1 -> v2，产生修订 v2
        outs_v2 = self.three_outputs(main_digest="pkg-main-v2")
        server.show_add_revision(self.conn, sid, {"outputs": outs_v2, "reason": "换包"})
        # 迟到的 v1 主屏就绪不能满足 v2
        late = server.show_report_readiness(self.conn, self.d_main1, {
            "sheet_id": sid, "revision": 1, "output_key": "main",
            "package_digest": "pkg-main-v1", "ready": True})
        self.assertFalse(late["revision_is_current"])
        with self.assertRaises(server.ShowControlError) as cm:
            server.show_release(self.conn, sid)
        self.assertEqual(cm.exception.code, 409)
        body = cm.exception.payload
        self.assertFalse(body["released"])
        # 没有任何半组占用
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM screenings").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM screening_assignments").fetchone()[0], 0)
        # 状态视图给出卡住的输出与原因
        st = server.sheet_status_view(self.conn, sid)
        main_out = next(o for o in st["outputs"] if o["output_key"] == "main")
        self.assertTrue(any(r["code"] == "readiness_missing"
                            for c in main_out["candidates"] for r in c["reasons"]))
        # 按 v2 重新报告后放行成功，整组三台、设备互异、包固定为 v2
        self.ready_all(sid, 2, outs_v2)
        res = server.show_release(self.conn, sid)
        self.assertFalse(res["idempotent"])
        sc = res["screening"]
        self.assertEqual(len(sc["assignments"]), 3)
        devs = [a["device_id"] for a in sc["assignments"]]
        self.assertEqual(len(set(devs)), 3)
        main_a = next(a for a in sc["assignments"] if a["output_key"] == "main")
        self.assertEqual(main_a["package_digest"], "pkg-main-v2")
        self.assertEqual(main_a["device_id"], self.d_main1)
        # 重试放行返回原安排
        retry = server.show_release(self.conn, sid)
        self.assertTrue(retry["idempotent"])
        self.assertEqual(retry["screening"]["id"], sc["id"])
        self.assertEqual([a["permit_no"] for a in retry["screening"]["assignments"]],
                         [a["permit_no"] for a in sc["assignments"]])
        # 已放行后再换修订被拒，要求另开一单
        with self.assertRaises(server.ShowControlError) as cm2:
            server.show_add_revision(self.conn, sid, {"outputs": outs_v2})
        self.assertEqual(cm2.exception.code, 409)
        self.assertEqual(cm2.exception.payload["error"], "sheet_released_cannot_revise")

    def test_poll_same_permit_and_dedup_states(self):
        view = server.show_create_sheet(self.conn, self.sheet_payload(
            [{"output_key": "main", "label": "主屏", "package_digest": "p",
              "candidate_device_ids": [self.d_main1]}], no="XF-T2"))
        sid = view["sheet"]["id"]
        server.show_report_readiness(self.conn, self.d_main1,
                                     {"sheet_id": sid, "output_key": "main", "package_digest": "p"})
        sc = server.show_release(self.conn, sid)["screening"]
        pno = sc["assignments"][0]["permit_no"]
        p1 = server.show_device_poll(self.conn, self.d_main1)
        self.assertEqual(p1["action"], "start")
        self.assertEqual(p1["permit"]["permit_no"], pno)
        self.assertEqual(p1["permit"]["state"], "granted")
        # 重试取得同一份许可，poll_count 增加但编号不变（设备按编号去重）
        p2 = server.show_device_poll(self.conn, self.d_main1)
        self.assertEqual(p2["permit"]["permit_no"], pno)
        self.assertEqual(p2["permit"]["poll_count"], 2)
        # 按编号查许可
        pv = server.show_permit_view(self.conn, pno)
        self.assertEqual(pv["instruction"], "start")
        # 无任务设备轮询为 idle
        idle = server.show_device_poll(self.conn, self.d_ha1)
        self.assertEqual(idle["action"], "idle")

    def test_contention_between_sheets_and_release_after_finish(self):
        spec = [{"output_key": "subtitle", "label": "字幕屏", "package_digest": "race-pkg",
                 "candidate_device_ids": [self.d_busy]}]
        s1 = server.show_create_sheet(self.conn, self.sheet_payload(spec, no="XF-R1"))["sheet"]["id"]
        s2 = server.show_create_sheet(self.conn, self.sheet_payload(spec, no="XF-R2"))["sheet"]["id"]
        for sid in (s1, s2):
            server.show_report_readiness(self.conn, self.d_busy,
                                         {"sheet_id": sid, "output_key": "subtitle",
                                          "package_digest": "race-pkg"})
        r1 = server.show_release(self.conn, s1)
        self.assertFalse(r1["idempotent"])
        pno = r1["screening"]["assignments"][0]["permit_no"]
        with self.assertRaises(server.ShowControlError) as cm:
            server.show_release(self.conn, s2)
        self.assertEqual(cm.exception.code, 409)
        blocking = cm.exception.payload["blocking"]
        self.assertTrue(any(d["device_id"] == self.d_busy for d in blocking["busy_devices"]))
        cand = blocking["outputs"][0]["candidates"][0]
        self.assertTrue(any(r["code"] == "device_busy" and r["held_by"]["permit_no"] == pno
                            for r in cand["reasons"]))
        # 占用期间新单状态可见同一阻塞
        st2 = server.sheet_status_view(self.conn, s2)
        self.assertFalse(st2["blocking_summary"]["ready_to_release"])
        # 赢家设备正常确认结束 -> 释放
        fin = server.show_device_finish(self.conn, self.d_busy,
                                        {"permit_no": pno, "outcome": "completed"})
        self.assertTrue(fin["screening_closed"])
        self.assertEqual(fin["sheet"]["sheet"]["status"], "closed")
        # 重复结束幂等
        again = server.show_device_finish(self.conn, self.d_busy, {"permit_no": pno})
        self.assertTrue(again["idempotent"])
        # 输家重试放行成功
        r2 = server.show_release(self.conn, s2)
        self.assertTrue(r2["released"])
        self.assertEqual(r2["screening"]["assignments"][0]["device_id"], self.d_busy)

    def test_abort_split_delivery_timing_and_late_finish_scoping(self):
        outputs = [
            {"output_key": "main", "label": "主屏", "package_digest": "cm",
             "candidate_device_ids": [self.d_main1]},       # 会先轮询、已取得许可
            {"output_key": "subtitle", "label": "字幕屏", "package_digest": "cs",
             "candidate_device_ids": [self.d_sub1]},        # 中止前不轮询、许可未发出
        ]
        sid = server.show_create_sheet(self.conn, self.sheet_payload(outputs, no="XF-C"))["sheet"]["id"]
        for o in outputs:
            server.show_report_readiness(self.conn, o["candidate_device_ids"][0],
                                         {"sheet_id": sid, "output_key": o["output_key"],
                                          "package_digest": o["package_digest"]})
        sc = server.show_release(self.conn, sid)["screening"]
        pm = next(a["permit_no"] for a in sc["assignments"] if a["output_key"] == "main")
        ps = next(a["permit_no"] for a in sc["assignments"] if a["output_key"] == "subtitle")
        # 主屏设备取得许可；字幕设备不轮询
        poll_m = server.show_device_poll(self.conn, self.d_main1)
        self.assertEqual(poll_m["action"], "start")
        # 中止
        ab = server.show_abort(self.conn, sid)
        disp = ab["abort_disposition"]
        self.assertEqual([a["permit_no"] for a in disp["released_immediately"]], [ps])
        self.assertEqual([a["permit_no"] for a in disp["awaiting_confirmation"]], [pm])
        self.assertFalse(disp["screening_closed"])
        # 未发出许可：按编号查为 revoked，轮询也不再给 start
        self.assertEqual(server.show_permit_view(self.conn, ps)["instruction"], "revoked")
        # 字幕设备立即自由 -> 可立刻为下一场放行
        n1 = server.show_create_sheet(self.conn, self.sheet_payload(
            [{"output_key": "subtitle", "label": "字幕屏", "package_digest": "n1",
              "candidate_device_ids": [self.d_sub1]}], no="XF-N1"))["sheet"]["id"]
        server.show_report_readiness(self.conn, self.d_sub1,
                                     {"sheet_id": n1, "output_key": "subtitle", "package_digest": "n1"})
        rn1 = server.show_release(self.conn, n1)
        pn1 = rn1["screening"]["assignments"][0]["permit_no"]
        # 旧许可的迟到 finish 必须幂等且不释放新占用
        late = server.show_device_finish(self.conn, self.d_sub1, {"permit_no": ps})
        self.assertTrue(late["idempotent"])
        poll_s = server.show_device_poll(self.conn, self.d_sub1)
        self.assertEqual(poll_s["action"], "start")
        self.assertEqual(poll_s["permit"]["permit_no"], pn1)
        # 主屏设备仍被中止中的原操作占用 -> 新单分配失败
        n2 = server.show_create_sheet(self.conn, self.sheet_payload(
            [{"output_key": "main", "label": "主屏", "package_digest": "n2",
              "candidate_device_ids": [self.d_main1]}], no="XF-N2"))["sheet"]["id"]
        server.show_report_readiness(self.conn, self.d_main1,
                                     {"sheet_id": n2, "output_key": "main", "package_digest": "n2"})
        with self.assertRaises(server.ShowControlError) as cm:
            server.show_release(self.conn, n2)
        holder = cm.exception.payload["blocking"]["busy_devices"][0]
        self.assertEqual(holder["permit_no"], pm)
        # 主屏设备轮询收到 abort；晚到的开播许可查询也只能得到 abort
        self.assertEqual(server.show_device_poll(self.conn, self.d_main1)["action"], "abort")
        self.assertEqual(server.show_permit_view(self.conn, pm)["instruction"], "abort")
        # 设备停映并保证许可永不启动后确认结束
        fin = server.show_device_finish(self.conn, self.d_main1,
                                        {"permit_no": pm, "outcome": "aborted"})
        self.assertTrue(fin["screening_closed"])
        self.assertEqual(server.sheet_status_view(self.conn, sid)["sheet"]["status"], "closed")
        # 重复 finish 幂等；之后 N2 才能放行
        self.assertTrue(server.show_device_finish(self.conn, self.d_main1, {"permit_no": pm})["idempotent"])
        rn2 = server.show_release(self.conn, n2)
        pn2 = rn2["screening"]["assignments"][0]["permit_no"]
        # 旧 pm 的迟到 finish 不影响新占用 pn2
        server.show_device_finish(self.conn, self.d_main1, {"permit_no": pm})
        self.assertEqual(server.show_device_poll(self.conn, self.d_main1)["permit"]["permit_no"], pn2)
        # 收尾新单
        server.show_device_finish(self.conn, self.d_sub1, {"permit_no": pn1, "outcome": "completed"})
        server.show_device_finish(self.conn, self.d_main1, {"permit_no": pn2, "outcome": "completed"})
        self.assertEqual(server.sheet_status_view(self.conn, n1)["sheet"]["status"], "closed")
        self.assertEqual(server.sheet_status_view(self.conn, n2)["sheet"]["status"], "closed")

    def test_single_shared_device_cannot_serve_two_outputs_in_one_group(self):
        # 两个输出都只有同一台候选设备：匹配必须失败且无半组占用
        spec = [
            {"output_key": "main", "label": "主屏", "package_digest": "p1",
             "candidate_device_ids": [self.d_busy]},
            {"output_key": "subtitle", "label": "字幕屏", "package_digest": "p2",
             "candidate_device_ids": [self.d_busy]},
        ]
        sid = server.show_create_sheet(self.conn, self.sheet_payload(spec, no="XF-SHARE"))["sheet"]["id"]
        for o in spec:
            server.show_report_readiness(self.conn, self.d_busy,
                                         {"sheet_id": sid, "output_key": o["output_key"],
                                          "package_digest": o["package_digest"]})
        with self.assertRaises(server.ShowControlError) as cm:
            server.show_release(self.conn, sid)
        self.assertEqual(cm.exception.code, 409)
        self.assertTrue(any(c["code"] == "matching_conflict"
                            for c in cm.exception.payload["blocking"]["conflicts"]))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM screenings").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM screening_assignments").fetchone()[0], 0)
        self.assertIsNone(server.show_device_view(self.conn, self.d_busy)["occupied_by"])

    def test_abort_all_unsent_closes_immediately_and_devices_reusable(self):
        spec = [
            {"output_key": "main", "label": "主屏", "package_digest": "a1",
             "candidate_device_ids": [self.d_main1]},
            {"output_key": "subtitle", "label": "字幕屏", "package_digest": "a2",
             "candidate_device_ids": [self.d_sub1]},
        ]
        sid = server.show_create_sheet(self.conn, self.sheet_payload(spec, no="XF-ALLUNSENT"))["sheet"]["id"]
        for o in spec:
            server.show_report_readiness(self.conn, o["candidate_device_ids"][0],
                                         {"sheet_id": sid, "output_key": o["output_key"],
                                          "package_digest": o["package_digest"]})
        sc = server.show_release(self.conn, sid)["screening"]
        pnos = [a["permit_no"] for a in sc["assignments"]]
        # 两台设备都不轮询 -> 两条许可都未发出
        ab = server.show_abort(self.conn, sid)
        self.assertTrue(ab["abort_disposition"]["screening_closed"])
        self.assertEqual(len(ab["abort_disposition"]["released_immediately"]), 2)
        self.assertEqual(ab["abort_disposition"]["awaiting_confirmation"], [])
        self.assertEqual(server.sheet_status_view(self.conn, sid)["sheet"]["status"], "closed")
        for pno in pnos:
            self.assertEqual(server.show_permit_view(self.conn, pno)["instruction"], "revoked")
        self.assertEqual(server.show_device_poll(self.conn, self.d_main1)["action"], "idle")
        # 两台设备立即可服务下一场（这里用主屏设备开新单）
        nid = server.show_create_sheet(self.conn, self.sheet_payload(
            [{"output_key": "main", "label": "主屏", "package_digest": "next",
              "candidate_device_ids": [self.d_main1]}], no="XF-NEXT-AU"))["sheet"]["id"]
        server.show_report_readiness(self.conn, self.d_main1,
                                     {"sheet_id": nid, "output_key": "main", "package_digest": "next"})
        rn = server.show_release(self.conn, nid)
        self.assertTrue(rn["released"])
        self.assertEqual(rn["screening"]["assignments"][0]["device_id"], self.d_main1)

    def test_finish_rejects_permit_of_other_device(self):
        sid = server.show_create_sheet(self.conn, self.sheet_payload(
            [{"output_key": "main", "label": "主屏", "package_digest": "p",
              "candidate_device_ids": [self.d_main1]}], no="XF-MISMATCH"))["sheet"]["id"]
        server.show_report_readiness(self.conn, self.d_main1,
                                     {"sheet_id": sid, "output_key": "main", "package_digest": "p"})
        pno = server.show_release(self.conn, sid)["screening"]["assignments"][0]["permit_no"]
        # 另一台设备拿该许可号来确认 -> 403，原占用不受影响
        with self.assertRaises(server.ShowControlError) as cm:
            server.show_device_finish(self.conn, self.d_ha1, {"permit_no": pno})
        self.assertEqual(cm.exception.code, 403)
        a = server.show_permit_view(self.conn, pno)
        self.assertEqual(a["state"], "pending")
        self.assertIsNotNone(server.show_device_view(self.conn, self.d_main1)["occupied_by"])
        # 属主设备确认后正常释放
        fin = server.show_device_finish(self.conn, self.d_main1,
                                         {"permit_no": pno, "outcome": "completed"})
        self.assertTrue(fin["screening_closed"])

    def test_state_survives_new_connection(self):
        """模拟服务重启：用全新连接（同一 DB 文件）读到原放行结果与未解除占用。"""
        sid = server.show_create_sheet(self.conn, self.sheet_payload(
            [{"output_key": "main", "label": "主屏", "package_digest": "p",
              "candidate_device_ids": [self.d_main1]}], no="XF-RESTART"))["sheet"]["id"]
        server.show_report_readiness(self.conn, self.d_main1,
                                     {"sheet_id": sid, "output_key": "main", "package_digest": "p"})
        sc = server.show_release(self.conn, sid)["screening"]
        pno = sc["assignments"][0]["permit_no"]
        server.show_device_poll(self.conn, self.d_main1)  # 已发出
        server.show_abort(self.conn, sid)                 # 进入等待确认
        self.conn.close()
        conn2 = server.connect()
        try:
            st = server.sheet_status_view(conn2, sid)
            self.assertEqual(st["sheet"]["status"], "aborting")
            a = st["screening"]["assignments"][0]
            self.assertEqual(a["permit_no"], pno)
            self.assertEqual(a["state"], "abort_pending_confirm")
            # 新连接上轮询仍是 abort，finish 后才释放
            self.assertEqual(server.show_device_poll(conn2, self.d_main1)["action"], "abort")
            server.show_device_finish(conn2, self.d_main1,
                                      {"permit_no": pno, "outcome": "aborted"})
            self.assertEqual(server.sheet_status_view(conn2, sid)["sheet"]["status"], "closed")
        finally:
            conn2.close()
        # 重新打开主连接以便 tearDown 关闭
        self.conn = server.connect()


if __name__ == "__main__":
    unittest.main(verbosity=2)
