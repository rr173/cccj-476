#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
真实 HTTP 演示：启动 server.py（标准库 http.server + SQLite），通过 HTTP 走完整业务链：
  1. 两台机单剪都可用，却不能在无切点跨度内连切
  2. 导演签认的局部被钉住；隐私订正触发撤签、重签
  3. 无合法解时的原因与上位选择冲突
  4. 后补校对：替代同相机旧校对 vs 独立校对冲突累计停权
  5. 已交记录按旧版查锚点；公开取用遵守最新露脸授权
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = "http://127.0.0.1:8731"
DB = os.path.join(HERE, "demo_data", "theater.db")


def call(method, path, payload=None, expect_error=False):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body = json.loads(r.read().decode("utf-8"))
            if expect_error:
                raise AssertionError(f"{method} {path} 预期报错但成功: {body}")
            return body
    except urllib.error.HTTPError as e:
        body = json.loads(e.read().decode("utf-8"))
        if not expect_error:
            raise AssertionError(f"{method} {path} 意外失败 {e.code}: {body}")
        return e.code, body


def section(title):
    print("\n" + "=" * 72 + f"\n{title}\n" + "=" * 72)


def check(name, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))
    if not cond:
        check.failed += 1
check.failed = 0


def wait_health(proc):
    for _ in range(50):
        if proc.poll() is not None:
            raise RuntimeError("服务器进程提前退出")
        try:
            call("GET", "/api/health")
            return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError("服务器未在限定时间内就绪")


def main():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    if os.path.exists(DB):
        os.remove(DB)
    env = dict(os.environ, THEATER_DB=DB, THEATER_PORT="8731", THEATER_HOST="127.0.0.1",
               PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.Popen([sys.executable, "-I", os.path.join(HERE, "server.py")],
                            env=env, cwd=HERE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        wait_health(proc)
        print("服务已就绪：纯标准库 HTTP + SQLite，无媒体解码组件")

        section("① 建基础数据：人员/两台主用机/第三机/记录区间/偏移候选/可信校对")
        p1 = call("POST", "/api/persons", {"name": "演员甲", "face_authorized": True})["id"]
        p2 = call("POST", "/api/persons", {"name": "演员乙", "face_authorized": False})["id"]
        p3 = call("POST", "/api/persons", {"name": "演员丙", "face_authorized": False})["id"]
        c1 = call("POST", "/api/cameras", {"name": "1号机"})["id"]
        c2 = call("POST", "/api/cameras", {"name": "2号机"})["id"]
        c3 = call("POST", "/api/cameras", {"name": "独立校对演示机"})["id"]
        c4 = call("POST", "/api/cameras", {"name": "替代链演示机"})["id"]
        for cid in (c1, c2):
            call("POST", "/api/records",
                 {"camera_id": cid, "local_start": 100, "local_end": 300,
                  "offset_candidates": [-11, -10, 0, 25]})
        # 可信公共帧校对：1号/2号机锚定偏移 -10（公共帧=本地帧-10）
        pr1 = call("POST", "/api/proofs",
                   {"camera_id": c1, "local_frame": 120, "public_frame": 110})
        pr2 = call("POST", "/api/proofs",
                   {"camera_id": c2, "local_frame": 520, "public_frame": 510})
        # 2号机记录轴不同，补一条与记录区间一致的锚点（本地120->公共110）
        call("POST", "/api/proofs", {"camera_id": c2, "local_frame": 120, "public_frame": 110})
        check("1号机唯一兼容偏移=-10",
              call("GET", "/api/cameras")[c1 - 1]["compatible_offsets"] == [-10])
        check("2号机唯一兼容偏移=-10",
              call("GET", "/api/cameras")[c2 - 1]["compatible_offsets"] == [-10])

        a1 = call("POST", "/api/actions", {"name": "演示动作A"})["id"]
        a2 = call("POST", "/api/actions", {"name": "演示动作B"})["id"]
        s1 = call("POST", "/api/spans",
                  {"action_id": a1, "public_start": 100, "public_end": 199})["id"]
        s2 = call("POST", "/api/spans",
                  {"action_id": a2, "public_start": 200, "public_end": 260})["id"]

        # 演员乙未授权露脸：两台机在 150-170 都能看到（含背景镜头），各登记帧级遮挡
        call("POST", "/api/visibility",
             {"camera_id": c1, "person_id": p2, "public_start": 150, "public_end": 170})
        call("POST", "/api/visibility",
             {"camera_id": c2, "person_id": p2, "public_start": 150, "public_end": 170})
        o1 = call("POST", "/api/obscurations",
                  {"camera_id": c1, "public_start": 150, "public_end": 170,
                   "reason": "演员乙侧脸打码"})["id"]
        o2 = call("POST", "/api/obscurations",
                  {"camera_id": c2, "public_start": 150, "public_end": 170,
                   "reason": "演员乙侧脸打码"})["id"]

        section("② 两台机单剪都可用；跨度无切点 => 不能连切")
        spans = call("GET", "/api/spans")
        sol1 = next(x["solution"] for x in spans if x["id"] == s1)
        check("跨度1存在单机合法解", sol1["feasible"] and len(sol1["assignment"]) == 1)
        # 单机方案分别核对：1号机、2号机各自单剪合法
        v1 = call("POST", "/api/validate-plan",
                  {"segments": [{"span_id": s1, "camera_id": c1},
                                {"span_id": s2, "camera_id": c1}]})
        v2 = call("POST", "/api/validate-plan",
                  {"segments": [{"span_id": s1, "camera_id": c2},
                                {"span_id": s2, "camera_id": c2}]})
        check("1号机单剪全跨度合法", v1["valid"], str(v1["violations"]))
        check("2号机单剪全跨度合法", v2["valid"], str(v2["violations"]))

        # 无切点连切：同一跨度在 149/150 之间换镜，切点不存在
        lianqie = call("POST", "/api/validate-plan", {"segments": [
            {"span_id": s1, "camera_id": c1, "public_start": 100, "public_end": 149},
            {"span_id": s1, "camera_id": c2, "public_start": 150, "public_end": 199}]})
        check("无切点连切被拒",
              not lianqie["valid"] and
              any(v["type"] == "cut_outside_cut_point" for v in lianqie["violations"]),
              str(lianqie["violations"]))

        # 对照：在跨度2登记切点 230 后，切点两侧合法换镜（同一台机偏移仍各自唯一）
        call("POST", "/api/cut-points", {"span_id": s2, "at_frame": 230})
        cut_ok = call("POST", "/api/validate-plan", {"segments": [
            {"span_id": s2, "camera_id": c1, "public_start": 200, "public_end": 230},
            {"span_id": s2, "camera_id": c2, "public_start": 231, "public_end": 260}]})
        check("切点处换镜合法（对照组）", cut_ok["valid"], str(cut_ok["violations"]))

        section("③ 导演签认局部：钉住机位/原帧区间/全机偏移/遮挡指纹")
        so1 = call("POST", "/api/signoffs",
                   {"camera_id": c1, "public_start": 150, "public_end": 180})
        check("签认落库为真实本地帧区间",
              so1["local_range"] == [160, 190] and so1["offset_value"] == -10 and
              json.loads(so1["mask_fingerprint"]) == [o1],
              f"local={so1['local_range']} masks={so1['mask_fingerprint']}")
        # 签认后，含该局部的跨度解算必须采用签认机位
        sol1b = next(x["solution"] for x in call("GET", "/api/spans") if x["id"] == s1)
        check("解算沿用签认机位1号机",
              sol1b["feasible"] and
              all(a["camera_id"] == c1 for a in sol1b["assignment"]))
        bad_sign = call("POST", "/api/validate-plan", {"segments": [
            {"span_id": s1, "camera_id": c2}]}, expect_error=False)
        check("与签认冲突的2号机方案被判违规",
              not bad_sign["valid"] and
              any(v["type"] == "signoff_conflict" for v in bad_sign["violations"]),
              str(bad_sign["violations"]))

        section("④ 隐私订正：新露脸登记/遮挡/动作可见性，撤签与重签；无合法解原因")
        # 新发现演员丙在1号机172-176露脸且未授权（落在现有遮挡150-170之外）-> 该片段不可用，签认应撤
        call("POST", "/api/visibility",
             {"camera_id": c1, "person_id": p3, "public_start": 172, "public_end": 176})
        signoffs = call("GET", "/api/signoffs")
        check("原签认被撤（机位/遮挡变化）",
              any(s["id"] == so1["id"] and s["status"] == "revoked" for s in signoffs),
              next(s["revoke_reason"] for s in signoffs if s["id"] == so1["id"]))
        # 同时让2号机出现“遮挡后动作不可见” -> 两台机均不可用，跨度1彻底无合法解
        o4 = call("POST", "/api/obscurations",
                  {"camera_id": c2, "public_start": 100, "public_end": 199,
                   "blocks_action": True, "reason": "舞台立柱遮挡演示动作"})["id"]
        blocked = call("POST", "/api/solve")
        check("交片标记 blocked", blocked["status"] == "blocked")
        span1_res = next(r for r in blocked["results"] if r["span_id"] == s1)
        check("给出上位选择冲突",
              not span1_res["feasible"] and span1_res["upper_conflicts"],
              json.dumps(span1_res["upper_conflicts"], ensure_ascii=False))
        types = {x["type"] for b in span1_res["blocked_detail"] for x in
                 [reason for opt in b["blocked"] for reason in opt["reasons"]]}
        check("原因含隐私未覆盖与动作被遮",
              {"privacy_unauthorized", "action_blocked"} <= types, str(sorted(types)))

        # 订正：停用动作遮挡，补丙的帧级遮挡 -> 恢复；旧签认指纹已变，需重签
        call("POST", f"/api/obscurations/{o4}/deactivate")
        o3 = call("POST", "/api/obscurations",
                  {"camera_id": c1, "public_start": 172, "public_end": 176,
                   "reason": "演员丙补打码"})["id"]
        so2 = call("POST", "/api/signoffs",
                   {"camera_id": c1, "public_start": 150, "public_end": 180})
        check("重签指纹含两条遮挡",
              json.loads(so2["mask_fingerprint"]) == sorted([o1, o3]),
              so2["mask_fingerprint"])
        check("旧签认仍为 revoked、新签认 active",
              {(s["id"], s["status"]) for s in call("GET", "/api/signoffs")} >=
              {(so1["id"], "revoked"), (so2["id"], "active")})

        section("⑤ 正式交片：逐段机位/真实原帧区间/遮挡；旧版锚点快照")
        delivery = call("POST", "/api/solve")
        check("交片 valid", delivery["status"] == "valid")
        did = delivery["deliverable_id"]
        table = call("GET", f"/api/deliverables/{did}/table")
        for seg in table["segments"]:
            print(f"  跨度段 公共帧 {seg['public_start']}-{seg['public_end']} | "
                  f"{seg['camera_name']} | 真实原帧 {seg['local_start']}-{seg['local_end']} "
                  f"| 偏移 {seg['offset_value']} | 遮挡 {seg['masks']}")
        check("交片表逐段含真实原帧区间与遮挡",
              all(seg["local_start"] is not None and seg["masks"] is not None
                  for seg in table["segments"]))
        check("锚点快照随交片固化",
              {p["proof_id"] for p in table["anchor_snapshot_at_delivery"]} >= {pr1["id"], pr2["id"]})
        old_ver = table["deliverable"]["system_version"]

        section("⑥ 后补可信校对：替代链 vs 独立校对冲突累计停权")
        # 此时才为两台演示机登记记录（此前不参与解算）
        for cid in (c3, c4):
            call("POST", "/api/records",
                 {"camera_id": cid, "local_start": 100, "local_end": 300,
                  "offset_candidates": [-11, -10, 0, 25]})
        # 替代链：同相机、同公共帧，仅修正本地帧 -> 旧校对标 superseded，不累计冲突
        pa = call("POST", "/api/proofs",
                  {"camera_id": c4, "local_frame": 120, "public_frame": 110})
        pb = call("POST", "/api/proofs",
                  {"camera_id": c4, "local_frame": 121, "public_frame": 110,
                   "replaces_id": pa["id"]})
        check("替代校对生效、旧校对被替代", pb["replaces"] == pa["id"])
        conflicts = call("GET", "/api/conflicts")
        check("替代不触发停权",
              all(c["id"] != c4 for c in conflicts["suspended_cameras"]))
        c4view = next(c for c in call("GET", "/api/cameras") if c["id"] == c4)
        check("替代后兼容偏移切换为 -11", c4view["compatible_offsets"] == [-11])
        # 非法替代：公共帧不一致 / 已失效目标
        code, _ = call("POST", "/api/proofs",
                       {"camera_id": c4, "local_frame": 122, "public_frame": 111,
                        "replaces_id": pa["id"]}, expect_error=True)
        check("公共帧不一致的替代被拒(400)", code == 400)
        code, _ = call("POST", "/api/proofs",
                       {"camera_id": c4, "local_frame": 122, "public_frame": 110,
                        "replaces_id": pa["id"]}, expect_error=True)
        check("替代已失效校对被拒(400)", code == 400)

        # 独立校对冲突累计：第1次冲突 -> 计数1、机位未停权但无兼容偏移；第2次 -> 停权
        call("POST", "/api/proofs", {"camera_id": c3, "local_frame": 120, "public_frame": 110})
        call("POST", "/api/proofs", {"camera_id": c3, "local_frame": 130, "public_frame": 130})
        c3v1 = next(c for c in call("GET", "/api/cameras") if c["id"] == c3)
        check("首次独立冲突：未停权、累计1次、有效锚点清空（偏移失去校对锚定）",
              not c3v1["suspended"] and c3v1["effective_proofs"] == []
              and c3v1["indep_conflict_count"] == 1)
        call("POST", "/api/proofs", {"camera_id": c3, "local_frame": 140, "public_frame": 165})
        c3v2 = next(c for c in call("GET", "/api/cameras") if c["id"] == c3)
        check("二次独立冲突：该机暂停受影响",
              c3v2["suspended"] and c3v2["indep_conflict_count"] == 2)
        susp_plan = call("POST", "/api/validate-plan",
                         {"segments": [{"span_id": s1, "camera_id": c3, "offset": 25}]})
        check("停权机位方案被拒（camera_suspended）",
              any(v.get("type") == "option_infeasible" and
                  any(r["type"] == "camera_suspended" for r in v["reasons"])
                  for v in susp_plan["violations"]))

        section("⑦ 公开取用遵守最新露脸授权；已交记录仍按旧版查锚点")
        # 丙事后补授权 -> 最新公开视图不再要求遮挡丙；交片本体与锚点快照不变
        call("POST", "/api/authorizations",
             {"person_id": p3, "authorized": True, "reason": "事后签署露脸授权"})
        table2 = call("GET", f"/api/deliverables/{did}/table")
        latest = table2["segments"][0]["public_latest_check"]
        check("公开视图按最新授权重估且合规",
              latest["compliant_with_latest_authorization"] and
              not latest["unauthorized_visible_now"],
              json.dumps(latest, ensure_ascii=False))
        check("交片版本号保持不变（旧版查锚点）",
              table2["deliverable"]["system_version"] == old_ver)
        asof = call("GET", f"/api/anchors/as-of?version={old_ver}&camera_id={c1}")
        check("按交片旧版本可查到当时锚点",
              any(p["id"] == pr1["id"] and p["active"] for p in asof["effective_then"]))

        section("⑧ 最终交片表（blocked 历史单保留原因，valid 单为当前可交版本）")
        for d in call("GET", "/api/deliverables"):
            print(f"  deliverable#{d['id']} status={d['status']} version={d['system_version']} "
                  f"reason={d['reason']}")
        final = call("GET", f"/api/deliverables/{did}/table")
        for seg in final["segments"]:
            print(f"  段 {seg['public_start']}-{seg['public_end']} -> {seg['camera_name']} "
                  f"原帧 {seg['local_start']}-{seg['local_end']} 遮挡 {seg['masks']} "
                  f"最新授权合规={seg['public_latest_check']['compliant_with_latest_authorization']}")

        print("\n" + "=" * 72)
        print(f"演示结束：{check.failed} 个断言失败" if check.failed else "演示结束：全部断言通过")
        print("=" * 72)
        return 1 if check.failed else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
