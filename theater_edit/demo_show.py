#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
巡展现场 · 放映控制真实 HTTP 端到端演示（纯标准库，与 server.py 配套）。

用“模拟播放设备”对正在运行的 server.py 发真实 HTTP 请求，完整演出：
  ① 沿用现有有效交片编号建放映单；登记主屏/字幕屏/听障终端三类输出与候选设备
  ② 放行前换单（修订 v1 -> v2，主屏包摘要更换）：旧修订就绪不生效，
     按新修订+新包重新报告后才放行；重复放行重试返回原安排；
     设备轮询重试取得同一份许可、按许可编号去重；逐台确认结束后原单收尾
  ③ 两张放映单并发争抢同一台多功能终端（真实线程 + Barrier 同时发请求）：
     一台赢、一台收到 409 且能查到卡住的设备/许可；赢家结束后输家重试放行
  ④ 中止时序：一组两台，一台已轮询取得许可、一台尚未轮询（许可未发出）；
     中止后未发出者立即收回并可立刻服务下一场；已发出者等待确认结束，
     期间服务重启（同一 SQLite）占用与原许可依旧；设备收到 abort、拉黑许可后
     确认结束，它才能为下一场放行；重复/迟到结束消息不释放新占用
  ⑤ 全局核对：所有单收尾、无未解除占用；扁平别名路由可用；旧剪辑域接口不受影响

运行：python3 -I demo_show.py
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
BASE = "http://127.0.0.1:8739"
PORT = 8739
DATA_DIR = os.path.join(HERE, "demo_show_data")
DB = os.path.join(DATA_DIR, "theater_show.db")
LOG = os.path.join(DATA_DIR, "server.log")


# ---------------------------------------------------------------- HTTP 小工具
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
    print("\n" + "=" * 78 + f"\n{title}\n" + "=" * 78)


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


# ---------------------------------------------------------------- 服务进程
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


# ---------------------------------------------------------------- 模拟设备
class SimDevice:
    """一台模拟播放设备：只通过 HTTP 与服务交互，本地按许可编号去重执行。"""

    def __init__(self, dev_id, code, name):
        self.id = dev_id
        self.code = code
        self.name = name
        self.executed = {}          # permit_no -> 已“开播”记录（去重）
        self.aborted = set()        # 设备本地拉黑、今后绝不启动的许可

    def report(self, sheet_id, output_key, digest, revision=None, ready=True):
        payload = {"sheet_id": sheet_id, "output_key": output_key,
                   "package_digest": digest, "ready": ready}
        if revision is not None:
            payload["revision"] = revision
        code, body = http("POST", f"/api/show/devices/{self.id}/readiness", payload)
        assert code == 200, f"就绪上报失败 {self.code}: {code} {body}"
        return body

    def report_for_sheet(self, sheet_view, revision=None):
        """按单的当前（或指定）修订，对本设备担任候选的输出、按其包摘要报告就绪。"""
        sid = sheet_view["sheet"]["id"]
        rev = revision or sheet_view["sheet"]["current_revision"]
        for o in sheet_view["outputs"]:
            if self.id not in [c["device_id"] for c in o["candidates"]]:
                continue
            self.report(sid, o["output_key"], o["package_digest"], revision=rev)

    def poll(self):
        """轮询本次开播许可；返回响应体。start 时按 permit_no 去重执行。"""
        code, body = http("GET", f"/api/show/devices/{self.id}/poll")
        assert code == 200, f"轮询失败 {self.code}: {code} {body}"
        action, permit = body.get("action"), body.get("permit")
        if action == "start" and permit:
            pno = permit["permit_no"]
            if pno in self.aborted:
                raise AssertionError(f"设备 {self.code} 试图启动已中止拉黑的许可 {pno}")
            if pno not in self.executed:
                self.executed[pno] = {
                    "sheet_no": permit["sheet_no"], "output_key": permit["output_key"],
                    "package_digest": permit["package_digest"], "at": time.time()}
                print(f"    ▶ 设备 {self.code} 按许可 {pno} 开播 "
                      f"({permit['output_label']} 包={permit['package_digest']})")
            else:
                print(f"    ↻ 设备 {self.code} 重试轮询，仍取同一许可 {pno}（本地去重，不重复开播）")
        elif action == "abort" and permit:
            pno = permit["permit_no"]
            self.aborted.add(pno)
            self.executed.pop(pno, None)
            print(f"    ■ 设备 {self.code} 收到中止指令 {pno}：停止该次放映，"
                  f"并在本地拉黑该许可（今后迟到的开播消息也不能启动）")
        return body

    def fetch_permit(self, pno):
        code, body = http("GET", f"/api/show/permits/{pno}")
        if code == 200 and body.get("instruction") in ("abort", "revoked"):
            # 设备查到该许可已被中止/收回 -> 本地拉黑，今后迟到的开播消息也不启动
            self.aborted.add(pno)
            self.executed.pop(pno, None)
        return code, body

    def late_start_arrives(self, pno, stale_payload=None):
        """模拟“开播消息比中止晚到”：一份迟到的 start 载荷到达设备本地。"""
        if pno in self.aborted:
            return "blocked_by_device_blacklist"
        if pno in self.executed:
            return "dedup_ignored"
        self.executed[pno] = {"late": True}
        return "started"

    def finish(self, pno, outcome="completed"):
        code, body = http("POST", f"/api/show/devices/{self.id}/finish",
                          {"permit_no": pno, "outcome": outcome})
        assert code == 200, f"结束确认失败 {self.code} {pno}: {code} {body}"
        print(f"    ✓ 设备 {self.code} 确认结束许可 {pno}（outcome={outcome}，"
              f"幂等重试={body.get('idempotent', False)}）")
        return body


def print_sheet_status(sid, tag):
    code, st = http("GET", f"/api/show/sheets/{sid}/status")
    assert code == 200, (code, st)
    s = st["sheet"]
    print(f"  [{tag}] 单 {s['sheet_no']}《{s.get('title')}》 状态={s['status']} "
          f"修订=v{s['current_revision']} 交片=#{s['deliverable_id']}")
    for o in st["outputs"]:
        a = o.get("assigned")
        if a:
            print(f"      · {o['label']}({o['output_key']}) 包={o['package_digest']} "
                  f"→ {a['device_code']} 许可 {a['permit_no']} "
                  f"占用态={a['state']} 指令={a['instruction']}")
        else:
            msgs = [r["message"] for c in o["candidates"] for r in c["reasons"]]
            print(f"      · {o['label']}({o['output_key']}) 要求包={o['package_digest']} "
                  f"→ {'；'.join(msgs) if msgs else '候选均可分配'}")
    return st


def create_valid_program(tag):
    """用现有剪辑域接口造一条真正 valid 的交片编号（最小合法数据链）。"""
    cam = http("POST", "/api/cameras", {"name": f"巡展交片用机-{tag}"})[1]["id"]
    http("POST", "/api/records", {"camera_id": cam, "local_start": 100, "local_end": 300,
                                  "offset_candidates": [-10]})
    http("POST", "/api/proofs", {"camera_id": cam, "local_frame": 120, "public_frame": 110})
    aid = http("POST", "/api/actions", {"name": f"巡展节目动作-{tag}"})[1]["id"]
    http("POST", "/api/spans", {"action_id": aid, "public_start": 100, "public_end": 199})
    code, body = http("POST", "/api/solve")
    assert code == 201 and body["status"] == "valid", (code, body)
    return body["deliverable_id"]


# ---------------------------------------------------------------- 主流程
def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(DB):
        os.remove(DB)
    logf = open(LOG, "w", encoding="utf-8")
    proc = start_server(logf)
    try:
        wait_health()
        print(f"服务已就绪：{BASE}（DB={DB}），模拟设备将发真实 HTTP 请求")

        section("① 沿用现有有效交片编号；登记 5 台模拟播放设备")
        did_a = create_valid_program("节目A")
        did_b = create_valid_program("节目B")
        check("两张节目均产出有效交片", did_a and did_b, f"deliverable A=#{did_a} B=#{did_b}")
        code, delivs = http("GET", "/api/deliverables")
        check("交片清单含本次两张 valid 交片",
              code == 200 and any(d["id"] == did_a and d["status"] == "valid" for d in delivs)
              and any(d["id"] == did_b and d["status"] == "valid" for d in delivs))

        dev_specs = [
            ("D-MAIN-1", "主屏播放器甲", "main"),
            ("D-MAIN-2", "主屏播放器乙", "main"),
            ("D-SUB-1", "字幕屏播放器甲", "subtitle"),
            ("D-HA-1", "听障辅助终端甲", "hearing"),
            ("D-MULTI", "多功能终端（可兼字幕/听障）", "generic"),
        ]
        devs = {}
        for code_d, name, kind in dev_specs:
            c, b = http("POST", "/api/show/devices",
                        {"code": code_d, "name": name, "kind": kind})
            assert c == 201, (c, b)
            devs[code_d] = SimDevice(b["id"], code_d, name)
        M1, M2 = devs["D-MAIN-1"], devs["D-MAIN-2"]
        S1, H1, X = devs["D-SUB-1"], devs["D-HA-1"], devs["D-MULTI"]
        c, overview = http("GET", "/api/show/overview")
        check("总览返回 5 台设备", c == 200 and len(overview["devices"]) == 5)
        c, alias_sheets = http("GET", "/api/sheets")  # 扁平别名
        check("扁平别名 /api/sheets 可用", c == 200 and isinstance(alias_sheets, list))
        c, alias_devs = http("GET", "/api/playback-devices")
        check("扁平别名 /api/playback-devices 可用", c == 200 and len(alias_devs) == 5)

        section("② 换单（修订 v1→v2）：旧修订就绪无效；整组放行；同许可重试去重；逐台结束收尾")
        spec_a_v1 = [
            {"output_key": "main", "label": "主屏", "package_digest": "sha256:main-A-v1",
             "candidate_device_ids": [M1.id, M2.id]},
            {"output_key": "subtitle", "label": "字幕屏", "package_digest": "sha256:sub-A-v1",
             "candidate_device_ids": [S1.id, X.id]},
            {"output_key": "hearing", "label": "听障辅助终端", "package_digest": "sha256:ha-A-v1",
             "candidate_device_ids": [H1.id, X.id]},
        ]
        c, sheet_a = http("POST", "/api/show/sheets",
                          {"sheet_no": "XF-TOUR-A", "title": "巡展第1场·节目A",
                           "deliverable_id": did_a, "outputs": spec_a_v1})
        check("放映单 XF-TOUR-A 建单为修订 v1", c == 201 and sheet_a["sheet"]["current_revision"] == 1,
              f"code={c}")
        sid_a = sheet_a["sheet"]["id"]
        # 所有候选设备按 v1 的输出与包报告就绪（设备可为单预载）
        for d in (M1, M2, S1, H1, X):
            d.report_for_sheet(sheet_a)
        check("v1 就绪上报被记录", True)

        # 放行前换单：主屏包重新出包，摘要变为 v2 —— 追加修订 v2
        spec_a_v2 = [
            {"output_key": "main", "label": "主屏", "package_digest": "sha256:main-A-v2",
             "candidate_device_ids": [M1.id, M2.id]},
            {"output_key": "subtitle", "label": "字幕屏", "package_digest": "sha256:sub-A-v1",
             "candidate_device_ids": [S1.id, X.id]},
            {"output_key": "hearing", "label": "听障辅助终端", "package_digest": "sha256:ha-A-v1",
             "candidate_device_ids": [H1.id, X.id]},
        ]
        c, rev2 = http("POST", f"/api/show/sheets/{sid_a}/revisions",
                       {"outputs": spec_a_v2, "reason": "主屏包重出，换修订 v2"})
        check("放行前换单成功，当前修订=v2", c == 201 and rev2["sheet"]["current_revision"] == 2)
        # 一条重复/迟到的 v1 主屏就绪（旧修订消息）
        M1.report(sid_a, "main", "sha256:main-A-v1", revision=1)

        # 尚未按 v2 报告 -> 放行失败，且无任何占用
        c, fail = http("POST", f"/api/show/sheets/{sid_a}/release")
        check("v2 就绪不足时放行被拒(409 allocation_failed)",
              c == 409 and fail.get("error") == "allocation_failed" and fail["released"] is False,
              f"code={c}")
        st_a = print_sheet_status(sid_a, "换单后未就绪")
        main_out = next(o for o in st_a["outputs"] if o["output_key"] == "main")
        check("状态视图逐台给出主屏阻塞原因（旧 v1 包不匹配 v2）",
              any(r["code"] in ("readiness_missing", "package_digest_mismatch")
                  for cd in main_out["candidates"] for r in cd["reasons"]),
              json.dumps([r["code"] for cd in main_out["candidates"] for r in cd["reasons"]]))
        c, st_now = http("GET", f"/api/show/sheets/{sid_a}/status")
        check("分配失败没有半组占用（无 screening）", st_now["screening"] is None)

        # 值班员确认 v2 包已在设备备好：只让最终拟用的三台按 v2 报告
        M1.report(sid_a, "main", "sha256:main-A-v2", revision=2)
        S1.report(sid_a, "subtitle", "sha256:sub-A-v1", revision=2)
        H1.report(sid_a, "hearing", "sha256:ha-A-v1", revision=2)
        c, rel_a = http("POST", f"/api/show/sheets/{sid_a}/release")
        check("v2 完整就绪后放行成功(201)", c == 201 and rel_a["released"] and not rel_a["idempotent"],
              f"code={c} {rel_a.get('error', '')}")
        sc_a = rel_a["screening"]
        perms_a = {a["output_key"]: a for a in sc_a["assignments"]}
        check("整组一次占住 3 个输出、设备互不相同",
              len(sc_a["assignments"]) == 3 and
              len({a["device_id"] for a in sc_a["assignments"]}) == 3)
        check("固定本次放映的设备与包（主屏=M1 且包=v2）",
              perms_a["main"]["device_id"] == M1.id and
              perms_a["main"]["package_digest"] == "sha256:main-A-v2" and
              perms_a["subtitle"]["device_id"] == S1.id and
              perms_a["hearing"]["device_id"] == H1.id,
              json.dumps({k: (v["device_code"], v["permit_no"]) for k, v in perms_a.items()},
                         ensure_ascii=False))
        pno_a_main = perms_a["main"]["permit_no"]

        # 对已放行修订重试：返回原安排
        c, retry_a = http("POST", f"/api/show/sheets/{sid_a}/release")
        check("已放行修订重试返回原安排（200 幂等，同 screening/同许可）",
              c == 200 and retry_a["idempotent"] and
              retry_a["screening"]["id"] == sc_a["id"] and
              [a["permit_no"] for a in retry_a["screening"]["assignments"]] ==
              [a["permit_no"] for a in sc_a["assignments"]])

        # 设备轮询取许可；M1 连续重试两次，编号不变、本地只执行一次
        b1 = M1.poll()
        b1r = M1.poll()
        check("M1 首次轮询取得 start 许可且重试为同一份",
              b1["action"] == "start" and b1["permit"]["permit_no"] == pno_a_main and
              b1r["permit"]["permit_no"] == pno_a_main and
              b1r["permit"]["poll_count"] == 2)
        check("模拟设备按许可编号去重，实际开播仅 1 次", len(M1.executed) == 1)
        S1.poll(); H1.poll()
        c, pv = M1.fetch_permit(pno_a_main)
        check("按许可编号查询返回同一许可且指令为 start",
              c == 200 and pv["permit_no"] == pno_a_main and pv["instruction"] == "start")

        # 正常播完：逐台确认结束；最后一台确认后原单才收尾
        f_m1 = M1.finish(pno_a_main, "completed")
        check("M1 结束后放映仍未收尾（还有 S1/H1 占用）",
              f_m1["screening_closed"] is False and
              http("GET", f"/api/show/sheets/{sid_a}/status")[1]["sheet"]["status"] == "released")
        f_s1 = S1.finish(perms_a["subtitle"]["permit_no"], "completed")
        check("S1 结束后仍未收尾", f_s1["screening_closed"] is False)
        f_h1 = H1.finish(perms_a["hearing"]["permit_no"], "completed")
        check("H1 结束后整组解除、原单 closed 收尾",
              f_h1["screening_closed"] is True and
              http("GET", f"/api/show/sheets/{sid_a}/status")[1]["sheet"]["status"] == "closed")
        dup = M1.finish(pno_a_main, "completed")
        check("重复结束消息幂等", dup["idempotent"] is True)
        check("已结束设备轮询为 idle，可服务下一场", M1.poll()["action"] == "idle")
        # 放行后试图换修订 -> 拒绝，提示另开一单
        c, rev_bad = http("POST", f"/api/show/sheets/{sid_a}/revisions", {"outputs": spec_a_v2})
        check("放行后换单被拒(409)，要求另开一单",
              c == 409 and rev_bad["error"] == "sheet_released_cannot_revise")

        section("③ 不同放映单并发争同一台设备（真实并发 HTTP）")
        race_spec = [{"output_key": "subtitle", "label": "字幕屏",
                      "package_digest": "sha256:race-shared-pkg",
                      "candidate_device_ids": [X.id]}]
        c, r1 = http("POST", "/api/show/sheets",
                     {"sheet_no": "XF-RACE-1", "title": "竞争单甲",
                      "deliverable_id": did_b, "outputs": race_spec})
        sid_r1 = r1["sheet"]["id"]
        c, r2 = http("POST", "/api/show/sheets",
                     {"sheet_no": "XF-RACE-2", "title": "竞争单乙",
                      "deliverable_id": did_b, "outputs": race_spec})
        sid_r2 = r2["sheet"]["id"]
        X.report(sid_r1, "subtitle", "sha256:race-shared-pkg")
        X.report(sid_r2, "subtitle", "sha256:race-shared-pkg")

        results = [None, None]
        barrier = threading.Barrier(2)

        def race_worker(idx, sid):
            barrier.wait(timeout=10)
            results[idx] = http("POST", f"/api/show/sheets/{sid}/release")

        t1 = threading.Thread(target=race_worker, args=(0, sid_r1))
        t2 = threading.Thread(target=race_worker, args=(1, sid_r2))
        t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
        check("两个并发请求都返回了结果", all(r is not None for r in results))
        codes = sorted(r[0] for r in results)
        check("竞争结果恰为一成一败（201 与 409），无半组占用", codes == [201, 409], str(codes))
        win = next(r for r in results if r[0] == 201)[1]
        lose = next(r for r in results if r[0] == 409)[1]
        win_sid = win["sheet"]["sheet"]["id"]
        win_pno = win["screening"]["assignments"][0]["permit_no"]
        win_sheet_no = win["sheet"]["sheet"]["sheet_no"]
        check("赢家一次占住共享终端 X",
              win["screening"]["assignments"][0]["device_id"] == X.id and not win["idempotent"],
              f"{win_sheet_no} / {win_pno}")
        check("输家失败原因可查：卡住的设备 X 被赢家许可占用",
              lose["error"] == "allocation_failed" and
              any(b["device_id"] == X.id and b["permit_no"] == win_pno
                  for b in lose["blocking"]["busy_devices"]) and
              any(r["code"] == "device_busy" and r["held_by"]["sheet_no"] == win_sheet_no
                  for o in lose["blocking"]["outputs"] for cd in o["candidates"]
                  for r in cd["reasons"]),
              json.dumps(lose["blocking"]["busy_devices"], ensure_ascii=False))
        loser_sid = next(sid for sid, r in zip((sid_r1, sid_r2), results) if r[0] == 409)
        print_sheet_status(loser_sid, "竞争输家状态")

        # 赢家设备取许可并正常结束 -> X 释放
        X.poll()
        X.finish(win_pno, "completed")
        X.finish(win_pno, "completed")  # 重复确认
        # 输家重试放行 -> 成功
        c, retry_lose = http("POST", f"/api/show/sheets/{loser_sid}/release")
        check("赢家结束释放 X 后，输家重试放行成功(201)",
              c == 201 and retry_lose["released"] and
              retry_lose["screening"]["assignments"][0]["device_id"] == X.id, f"code={c}")
        x_poll = X.poll()
        check("X 轮询拿到输家单的新许可（同设备服务下一场）",
              x_poll["action"] == "start" and
              x_poll["permit"]["permit_no"] != win_pno)
        X.finish(x_poll["permit"]["permit_no"], "completed")
        check("两张竞争单最终都 closed",
              http("GET", f"/api/show/sheets/{sid_r1}/status")[1]["sheet"]["status"] == "closed"
              and http("GET", f"/api/show/sheets/{sid_r2}/status")[1]["sheet"]["status"] == "closed")

        section("④ 中止时序：一台已取得许可 / 一台未取得；重启续存；各自何时能放行下一场")
        spec_c = [
            {"output_key": "main", "label": "主屏", "package_digest": "sha256:c-main",
             "candidate_device_ids": [M1.id]},
            {"output_key": "subtitle", "label": "字幕屏", "package_digest": "sha256:c-sub",
             "candidate_device_ids": [S1.id]},
        ]
        c, sheet_c = http("POST", "/api/show/sheets",
                           {"sheet_no": "XF-ABORT", "title": "中止演练场·节目A",
                            "deliverable_id": did_a, "outputs": spec_c})
        sid_c = sheet_c["sheet"]["id"]
        M1.report_for_sheet(sheet_c)
        S1.report_for_sheet(sheet_c)
        c, rel_c = http("POST", f"/api/show/sheets/{sid_c}/release")
        check("中止演练单放行成功", c == 201, f"code={c} {rel_c.get('error','')}")
        sc_c = rel_c["screening"]
        p_c_m = next(a["permit_no"] for a in sc_c["assignments"] if a["output_key"] == "main")
        p_c_s = next(a["permit_no"] for a in sc_c["assignments"] if a["output_key"] == "subtitle")
        print(f"    本次放映 {sc_c['screening_no']}：M1 许可 {p_c_m}（将轮询取得）；"
              f"S1 许可 {p_c_s}（中止前不轮询）")

        # M1 已轮询取得许可（响应可能到达）；S1 完全不轮询（许可尚未发出）
        pm_poll = M1.poll()
        pm_retry = M1.poll()  # 重试取同一份
        check("M1 已取得 P_c-M；重试轮询为同一编号且本地不重复执行",
              pm_poll["action"] == "start" and pm_poll["permit"]["permit_no"] == p_c_m and
              pm_retry["permit"]["permit_no"] == p_c_m and p_c_m in M1.executed and
              M1.executed[p_c_m]["sheet_no"] == "XF-ABORT")
        c, st_before = http("GET", f"/api/show/sheets/{sid_c}/status")
        check("中止前两许可均为 granted/pending 占用",
              {a["permit_no"]: a["state"] for a in st_before["screening"]["assignments"]}
              == {p_c_m: "granted", p_c_s: "pending"})

        # 值班员下令中止
        c, ab = http("POST", f"/api/show/sheets/{sid_c}/abort")
        check("中止请求 200 且返回两种处置分组",
              c == 200 and ab.get("aborted") and
              set(ab["abort_disposition"]) >= {"released_immediately", "awaiting_confirmation"},
              f"code={c} immediate={len(ab.get('abort_disposition', {}).get('released_immediately', []))} "
              f"await={len(ab.get('abort_disposition', {}).get('awaiting_confirmation', []))}")
        disp = ab["abort_disposition"]
        check("未发出许可 P_c-S 被立即收回并释放 S1",
              [a["permit_no"] for a in disp["released_immediately"]] == [p_c_s] and
              disp["released_immediately"][0]["state"] == "abort_revoked")
        check("已发出许可 P_c-M 转入等待设备确认（M1 仍占用）",
              [a["permit_no"] for a in disp["awaiting_confirmation"]] == [p_c_m] and
              disp["awaiting_confirmation"][0]["state"] == "abort_pending_confirm" and
              disp["screening_closed"] is False)
        print_sheet_status(sid_c, "中止后")
        c, pv_s = S1.fetch_permit(p_c_s)
        check("未发出许可事后按编号查询为 revoked（今后不能启动）",
              c == 200 and pv_s["instruction"] == "revoked")

        # —— 时序点 A：S1 此刻即可交给下一场 ——
        spec_n1 = [{"output_key": "subtitle", "label": "字幕屏",
                    "package_digest": "sha256:next-sub-1",
                    "candidate_device_ids": [S1.id]}]
        c, sheet_n1 = http("POST", "/api/show/sheets",
                           {"sheet_no": "XF-NEXT-SUB", "title": "下一场·字幕",
                            "deliverable_id": did_b, "outputs": spec_n1})
        sid_n1 = sheet_n1["sheet"]["id"]
        S1.report(sid_n1, "subtitle", "sha256:next-sub-1")
        c, rel_n1 = http("POST", f"/api/show/sheets/{sid_n1}/release")
        p_n1 = rel_n1["screening"]["assignments"][0]["permit_no"] if c == 201 else None
        check("中止即刻：S1（未取得许可者）已能为下一场放行(201)",
              c == 201 and rel_n1["screening"]["assignments"][0]["device_id"] == S1.id,
              f"code={c} {rel_n1.get('error','')}")
        s1_poll = S1.poll()
        check("S1 首次轮询拿到的是新单许可 P_N1（旧 P_c-S 从未发出）",
              s1_poll["action"] == "start" and s1_poll["permit"]["permit_no"] == p_n1)
        # 旧许可的重复/迟到结束消息 + 迟到开播消息，都不得影响新占用
        late_fin = S1.finish(p_c_s, "aborted")
        check("S1 对旧 revoked 许可的迟到 finish 幂等", late_fin["idempotent"] is True)
        late_start = S1.late_start_arrives(p_c_s)
        check("迟到的旧开播消息在设备侧被拉黑/去重拦截", late_start == "blocked_by_device_blacklist",
              late_start)
        check("S1 当前轮询仍是新许可 P_N1（新占用未被旧消息释放）",
              S1.poll()["permit"]["permit_no"] == p_n1)

        # —— 时序点 B：M1 仍被中止中的原操作占用，尚不能服务下一场 ——
        spec_n2 = [{"output_key": "main", "label": "主屏",
                    "package_digest": "sha256:next-main-2",
                    "candidate_device_ids": [M1.id]}]
        c, sheet_n2 = http("POST", "/api/show/sheets",
                           {"sheet_no": "XF-NEXT-MAIN", "title": "下一场·主屏",
                            "deliverable_id": did_b, "outputs": spec_n2})
        sid_n2 = sheet_n2["sheet"]["id"]
        M1.report(sid_n2, "main", "sha256:next-main-2")
        c, rel_n2 = http("POST", f"/api/show/sheets/{sid_n2}/release")
        check("M1 未确认结束前，下一场主屏放行被拒(409 device_busy)",
              c == 409 and rel_n2["error"] == "allocation_failed" and
              any(b["device_id"] == M1.id and b["permit_no"] == p_c_m
                  for b in rel_n2["blocking"]["busy_devices"]),
              f"code={c}")

        # —— 服务重启：沿用原放行结果与尚未解除的占用 ——
        print("    …… 重启 server.py（同一 SQLite 文件、同一端口）……")
        stop_server(proc)
        logf.close()
        logf = open(LOG, "a", encoding="utf-8")
        proc = start_server(logf)
        wait_health()
        print("    服务已重启，继续同一 DB")
        c, st_c2 = http("GET", f"/api/show/sheets/{sid_c}/status")
        check("重启后中止单仍为 aborting，许可编号与状态沿用",
              c == 200 and st_c2["sheet"]["status"] == "aborting" and
              {a["permit_no"]: a["state"] for a in st_c2["screening"]["assignments"]}
              == {p_c_m: "abort_pending_confirm", p_c_s: "abort_revoked"})
        c, rel_n2_after = http("POST", f"/api/show/sheets/{sid_n2}/release")
        check("重启后未解除的 M1 占用仍在，N2 依旧 409 且指向同一许可",
              c == 409 and any(b["permit_no"] == p_c_m
                                for b in rel_n2_after["blocking"]["busy_devices"]))
        # 设备在重启后重新轮询：仍拿到同一份中止指令（不是新许可）
        m_abort = M1.poll()
        check("重启后 M1 轮询仍收到 P_c-M 的 abort（重试同一份操作）",
              m_abort["action"] == "abort" and m_abort["permit"]["permit_no"] == p_c_m)
        c, pv_m = M1.fetch_permit(p_c_m)
        check("重启后按编号取旧许可仍为 abort，迟到开播不可能变成 start",
              c == 200 and pv_m["instruction"] == "abort")
        late_start_m = M1.late_start_arrives(p_c_m)
        check("M1 本地已拉黑 P_c-M，迟到开播消息被拦截",
              late_start_m == "blocked_by_device_blacklist", late_start_m)

        # M1 停映并保证许可永不启动后，才确认结束
        fin_m_c = M1.finish(p_c_m, "aborted")
        check("M1 确认结束后中止放映全部解除、XF-ABORT 收尾 closed",
              fin_m_c["screening_closed"] is True and
              http("GET", f"/api/show/sheets/{sid_c}/status")[1]["sheet"]["status"] == "closed")
        check("M1 重复确认结束幂等", M1.finish(p_c_m, "aborted")["idempotent"] is True)

        # —— 时序点 C：M1 此刻才能为下一场放行 ——
        c, rel_n2b = http("POST", f"/api/show/sheets/{sid_n2}/release")
        p_n2 = rel_n2b["screening"]["assignments"][0]["permit_no"] if c == 201 else None
        check("M1 确认结束后 N2 放行成功(201)",
              c == 201 and rel_n2b["screening"]["assignments"][0]["device_id"] == M1.id,
              f"code={c} {rel_n2b.get('error','')}")
        m_poll_n2 = M1.poll()
        check("M1 轮询拿到 N2 新许可 P_N2",
              m_poll_n2["action"] == "start" and m_poll_n2["permit"]["permit_no"] == p_n2)
        # 旧 P_c-M 的迟到 finish 再次到达：不得释放 N2 的新占用
        M1.finish(p_c_m, "aborted")
        check("旧许可迟到结束不覆盖新单状态：M1 当前许可仍是 P_N2",
              M1.poll()["permit"]["permit_no"] == p_n2)

        print("\n  中止时序结论：")
        print(f"    · {S1.code}（未取得许可 {p_c_s}）：中止生效瞬间即收回，"
              f"在重启前就已用于下一场 {sheet_n1['sheet']['sheet_no']}（{p_n1}）")
        print(f"    · {M1.code}（已取得许可 {p_c_m}）：中止后进入等待确认，"
              f"历经服务重启仍被占用；直到模拟设备停映、拉黑许可并确认结束后，"
              f"才用于下一场 {sheet_n2['sheet']['sheet_no']}（{p_n2}）")

        section("⑤ 收尾与全局核对")
        S1.finish(p_n1, "completed")
        M1.finish(p_n2, "completed")
        c, ov = http("GET", "/api/show/overview")
        open_sc = ov["active_screenings"]
        occupied = [d["code"] for d in ov["devices"] if d["occupied_by"]]
        sheet_statuses = [(s["sheet_no"], s["status"]) for s in ov["sheets"]]
        print("  全部放映单状态：")
        for no, st in sheet_statuses:
            print(f"    {no}: {st}")
        check("无 active/aborting 放映残留", c == 200 and open_sc == [],
              json.dumps([(s["screening_no"], s["status"]) for s in open_sc], ensure_ascii=False))
        check("全部设备占用已解除", occupied == [], str(occupied))
        check("6 张放映单全部 closed 收尾",
              len(sheet_statuses) == 6 and all(st == "closed" for _, st in sheet_statuses),
              str(sheet_statuses))
        c, hp = http("GET", "/api/health")
        check("旧剪辑域健康检查仍正常", c == 200 and hp.get("ok") is True)
        c, old_demo_data = http("GET", "/api/cameras")
        check("旧剪辑域接口 /api/cameras 不受影响", c == 200 and isinstance(old_demo_data, list))
        c, alias_permit = http("GET", f"/api/permits/{p_n2}")
        check("扁平别名 /api/permits/{no} 可用且指向最终许可",
              c == 200 and alias_permit["permit_no"] == p_n2 and alias_permit["instruction"] == "ended")

        print("\n" + "=" * 78)
        if check.failed:
            print(f"演示结束：{check.failed} 个断言失败")
            print("=" * 78)
            return 1
        print("演示结束：全部断言通过 —— 换单/竞争/中止分时释放/重启续存均已真实 HTTP 验证")
        print("=" * 78)
        return 0
    finally:
        stop_server(proc)
        try:
            logf.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main())
