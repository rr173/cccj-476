#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心规则单元测试（不起 HTTP，直接在临时 SQLite 上验证领域函数）。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server  # noqa: E402


class CoreRuleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        server.DB_PATH = os.path.join(self.tmp.name, "unit.db")
        server.init_db()
        self.conn = server.connect()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_union_covers_with_gaps(self):
        # 帧区间相邻（end+1==start）即连续覆盖；中间缺帧 4 才是缺口
        ok, gaps = server.union_covers([(1, 3), (6, 7)], 1, 7)
        self.assertFalse(ok)
        self.assertEqual(gaps, [[4, 5]])
        ok, gaps = server.union_covers([(1, 4), (5, 8)], 1, 8)
        self.assertTrue(ok)
        self.assertEqual(gaps, [])
        ok, gaps = server.union_covers([], 1, 2)
        self.assertFalse(ok)
        self.assertEqual(gaps, [[1, 2]])

    def test_span_cells_no_cut_is_single_cell(self):
        c = self.conn
        aid = c.execute("INSERT INTO actions(name) VALUES('a')").lastrowid
        sid = c.execute(
            "INSERT INTO spans(action_id,public_start,public_end,version,created_at) "
            "VALUES(?,100,199,1,'t')", (aid,)).lastrowid
        c.commit()
        span = dict(c.execute("SELECT * FROM spans WHERE id=?", (sid,)).fetchone())
        self.assertEqual(server.span_cells(c, span), [(100, 199)])
        c.execute("INSERT INTO cut_points(span_id,at_frame,version,created_at) VALUES(?,140,1,'t')",
                  (sid,))
        c.commit()
        self.assertEqual(server.span_cells(c, span), [(100, 140), (141, 199)])

    def _camera_with_record(self, name="机"):
        c = self.conn
        cid = c.execute("INSERT INTO cameras(name) VALUES(?)", (name,)).lastrowid
        rid = c.execute(
            "INSERT INTO records(camera_id,local_start,local_end,version,created_at) "
            "VALUES(?,0,99,1,'t')", (cid,)).lastrowid
        c.executemany("INSERT INTO record_offsets(record_id,offset_candidate) VALUES(?,?)",
                      [(rid, o) for o in (-5, 10)])
        c.commit()
        return cid

    def test_proof_pins_single_offset(self):
        cid = self._camera_with_record()
        good, detail = server.compatible_offsets(self.conn, cid)
        self.assertEqual(good, [-5, 10])
        self.conn.execute(
            "INSERT INTO proofs(camera_id,local_frame,public_frame,independent,version,created_at)"
            " VALUES(?,20,15,1,1,'t')", (cid,))
        self.conn.commit()
        good, detail = server.compatible_offsets(self.conn, cid)
        self.assertEqual(good, [-5])
        self.assertIn(10, detail)

    def test_suspended_camera_has_no_offsets(self):
        cid = self._camera_with_record()
        self.conn.execute("UPDATE cameras SET suspended=1, active=0 WHERE id=?", (cid,))
        self.conn.commit()
        good, detail = server.compatible_offsets(self.conn, cid)
        self.assertEqual(good, [])
        self.assertIn("__suspended__", detail)

    def test_privacy_mask_required_including_background(self):
        c = self.conn
        pid = c.execute(
            "INSERT INTO persons(name,face_authorized,version,changed_at) "
            "VALUES('乙',0,1,'t')").lastrowid
        cid = self._camera_with_record()
        c.execute("INSERT INTO visibility(camera_id,person_id,public_start,public_end,version,"
                  "created_at) VALUES(?,?,10,20,1,'t')", (cid, pid))
        oid = c.execute(
            "INSERT INTO obscurations(camera_id,public_start,public_end,version,created_at) "
            "VALUES(?,12,18,1,'t')", (cid,)).lastrowid
        c.commit()
        rm = server.required_masks(c, cid, 5, 25)
        self.assertEqual(rm["mask_ids"], [oid])
        # 遮挡只盖住 12-18，10-11 与 19-20 仍是未授权露脸缺口
        self.assertEqual(rm["uncovered"],
                         [{"person_id": pid, "person_name": "乙",
                           "public_start": 10, "public_end": 11},
                          {"person_id": pid, "person_name": "乙",
                           "public_start": 19, "public_end": 20}])

    def test_blocks_action_makes_clip_unusable(self):
        cid = self._camera_with_record()
        self.conn.execute(
            "INSERT INTO obscurations(camera_id,public_start,public_end,blocks_action,version,"
            "created_at) VALUES(?,0,50,1,1,'t')", (cid,))
        self.conn.execute(
            "INSERT INTO proofs(camera_id,local_frame,public_frame,independent,version,created_at)"
            " VALUES(?,0,-5,1,1,'t')", (cid,))
        self.conn.commit()
        ev = server.evaluate_option(self.conn, cid, -5, 0, 40)
        self.assertFalse(ev["feasible"])
        self.assertTrue(any(r["type"] == "action_blocked" for r in ev["reasons"]))

    def test_dfs_rejects_offset_drift_for_same_camera(self):
        # 单台机两条记录候选不同；校对把全机偏移钉死为 10，另一个候选必须整体排除
        c = self.conn
        cid = c.execute("INSERT INTO cameras(name) VALUES('x')").lastrowid
        r1 = c.execute(
            "INSERT INTO records(camera_id,local_start,local_end,version,created_at) "
            "VALUES(?,0,49,1,'t')", (cid,)).lastrowid
        r2 = c.execute(
            "INSERT INTO records(camera_id,local_start,local_end,version,created_at) "
            "VALUES(?,50,99,1,'t')", (cid,)).lastrowid
        c.executemany("INSERT INTO record_offsets(record_id,offset_candidate) VALUES(?,?)",
                      [(r1, 10), (r2, 10), (r2, 20)])
        c.execute("INSERT INTO proofs(camera_id,local_frame,public_frame,independent,version,"
                  "created_at) VALUES(?,0,10,1,1,'t')", (cid,))
        aid = c.execute("INSERT INTO actions(name) VALUES('a')").lastrowid
        sid = c.execute(
            "INSERT INTO spans(action_id,public_start,public_end,version,created_at) "
            "VALUES(?,10,109,1,'t')", (aid,)).lastrowid
        c.commit()
        span = dict(c.execute("SELECT * FROM spans WHERE id=?", (sid,)).fetchone())
        res = server.solve_span(c, span)
        self.assertTrue(res["feasible"])
        self.assertTrue(all(a["offset"] == 10 for a in res["assignment"]))
        # 偏移 20 虽在第二条记录候选中，但与校对锚点冲突，不得出现
        self.assertTrue(all(a["offset"] != 20 for a in res["assignment"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
