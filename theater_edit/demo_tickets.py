#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
团体巡展联票 · 资助出票 / 改退 / 核销 / 结算凭据 真实 HTTP 端到端演示
（纯标准库，与 server.py 配套；不 import server，只对运行中的服务发 HTTP）。

剧情（所有金额均为整数分，100 分 = 1 元）：
  0. 沿用现有剪辑域造出 valid 交片，用放映控制接口建 3 张放映单作为“场次编号”
     XF-TK-OLD / XF-TK-NEW / XF-TK-OTHER；登记一个学校团体。
  1. 财务登记一笔 5 秒后到期的资助 ZZ-EXPIRE-01（适用 OLD+NEW），
     在它到期前出旧票：正票价 30000，资助付 20000，自付 10000（补收 10000）。
  2. 轮询确认该资助已到期（服务按受理时刻判定，到期时刻点即到期）；
     再登记两笔长期资助，出一张三行新票，演示多资助 + 行号字典序 tie-break。
  3. 票务核销：票与场次必须一致；错场 409；重复核销幂等；已核销票保留原结算。
  4. 失败一：交回已核销票 -> 409，整次不生效，业务号不留痕、余额不变。
  5. 失败二：补收 50000 超过授权 30000 -> 409 且无任何写入；
     同一业务号放大授权后重试成功（失败请求允许重新尝试）。
  6. 主线：到期资助随旧票改到合格的 NEW 场——交回旧票，新票 25000 中
     到期资助沿用旧票上的 20000，自付 5000；新自付 5000 抵旧票自付 10000，
     本次退还 5000。凭据逐票列出资助/自付款与归还资助金额。
  7. 成功业务号原样重送 -> 200 同一份凭据（幂等）；同号改内容 -> 409 冲突；
     GET 凭据接口可取回最初凭据。
  8. 来自不同次出票的两张票一起改办（跨出票合办），自付款全额相抵。
  9. 两个线程用 Barrier 同时交回同一张票：恰一成一败，结果按办理先后可解释。
 10. 杀进程重启（同一 SQLite）：团体/资助/票/凭据原样可查；重启后仍可核销。
 11. 全局财务核对：每笔资助 用于有效票/已核销票/可用余额/到期未用 桶恒等；
     旧剪辑域与放映控制接口不受影响。

运行：python3 -I demo_tickets.py
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = "http://127.0.0.1:8743"
PORT = 8743
DATA_DIR = os.path.join(HERE, "demo_ticket_data")
DB = os.path.join(DATA_DIR, "theater_tickets.db")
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
    print("\n" + "=" * 84 + f"\n{title}\n" + "=" * 84)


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


def create_valid_program(tag):
    """用现有剪辑域接口造一条真正 valid 的交片编号（最小合法数据链）。"""
    cam = http("POST", "/api/cameras", {"name": f"联票演示用机-{tag}"})[1]["id"]
    http("POST", "/api/records", {"camera_id": cam, "local_start": 100, "local_end": 300,
                                  "offset_candidates": [-10]})
    http("POST", "/api/proofs", {"camera_id": cam, "local_frame": 120, "public_frame": 110})
    aid = http("POST", "/api/actions", {"name": f"联票演示节目动作-{tag}"})[1]["id"]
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


def operate(biz, gid, new_tickets=None, returns=None, max_self=10 ** 12):
    payload = {"biz_no": biz, "group_id": gid,
               "new_tickets": new_tickets or [],
               "max_self_charge_cents": max_self}
    if returns is not None:
        payload["return_ticket_nos"] = returns
    code, body = http("POST", "/api/tickets/operate", payload)
    return code, body, payload


def print_receipt(v):
    cs = v["cash_settlement"]
    print(f"    ┌─ 结算凭据 {v['biz_no']}（{v['kind']}，受理 {v['accepted_at_utc']}）")
    for t in v.get("new_tickets", []):
        gs = "，".join(f"{l['grant_no']} {l['amount_cents']}分" for l in t["grant_lines"]) or "无资助"
        print(f"    │ 新票 {t['ticket_no']} 行{t['line_no']} 场次 {t['sheet_no']} "
              f"正价 {t['face_price_cents']}分 → 资助[{gs}] + 自付 {t['self_cents']}分")
    for t in v.get("returned_tickets", []):
        gs = "，".join(f"{l['grant_no']} {l['amount_cents']}分" for l in t["grant_lines"]) or "无资助"
        print(f"    │ 交回 {t['ticket_no']} 行{t['line_no']} 场次 {t['sheet_no']} "
              f"正价 {t['face_price_cents']}分 原分摊[{gs}] + 自付 {t['self_cents']}分")
    for g in v.get("grant_settlements", []):
        print(f"    │ 资助 {g['grant_no']}（{'已到期' if g['expired_at_accept'] else '未到期'}）："
              f"交回占用 {g['old_held_cents']}，新用 {g['new_used_cents']}"
              f"（沿用交回款 {g['reused_returned_cents']} / 用余额 {g['used_balance_cents']}），"
              f"归还原笔 {g['returned_to_grant_cents']}")
    print(f"    └─ 现金：新自付 {cs['new_self_cents']} - 旧自付凭据 {cs['returned_self_cents']} "
          f"= 净额 {cs['net_cents']} → {cs['summary']}")


def grant(no):
    code, body = http("GET", f"/api/grants/{no}")
    assert code == 200, (code, body)
    return body


def ticket(no):
    code, body = http("GET", f"/api/tickets/{no}")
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

        section("① 沿用放映单作为场次编号：造 valid 交片 + 1 台设备 + 3 张放映单；登记团体")
        did = create_valid_program("联票")
        check("现有剪辑域可产出 valid 交片（票务沿用其放映单）", bool(did), f"deliverable=#{did}")
        code, dev = http("POST", "/api/show/devices",
                         {"code": "D-TKT-1", "name": "联票演示多功能终端", "kind": "generic"})
        check("放映控制设备登记成功", code == 201 and dev["id"], f"code={code}")
        dev_id = dev["id"]
        sid_old = create_sheet("XF-TK-OLD", "巡展·旧行程场 12-10", did, dev_id)
        sid_new = create_sheet("XF-TK-NEW", "巡展·改程后合格场 12-12", did, dev_id)
        sid_other = create_sheet("XF-TK-OTHER", "巡展·加场 12-15", did, dev_id)
        code, sheets = http("GET", "/api/show/sheets")
        check("3 张放映单在场（票务以其 id/单号为场次编号）",
              code == 200 and {s["sheet_no"] for s in sheets} >=
              {"XF-TK-OLD", "XF-TK-NEW", "XF-TK-OTHER"}, str([s["sheet_no"] for s in sheets]))
        code, group = http("POST", "/api/ticket-groups",
                            {"code": "GRP-XC-01", "name": "星辰实验小学巡展团"})
        check("团体登记成功", code == 201 and group["id"], f"code={code}")
        gid = group["id"]
        code, bad = http("POST", "/api/ticket-groups",
                         {"code": "GRP-XC-01", "name": "重复编号"})
        check("团体编号重复返回 409", code == 409 and bad["error"] == "group_code_conflict",
              f"code={code}")

        section("② 财务登记资助：一笔 5 秒后到期（适用 OLD+NEW）；到期前出旧票")
        expire_at = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
        code, g_exp = http("POST", f"/api/ticket-groups/{gid}/grants", {
            "grant_no": "ZZ-EXPIRE-01", "amount_cents": 20000,
            "expires_at": expire_at, "sheet_ids": [sid_old, sid_new],
            "note": "只补贴 OLD/NEW 两场的巡展资助"})
        check("到期资助登记成功（20000 分=200 元，5 秒后到期）",
              code == 201 and g_exp["amount_cents"] == 20000 and not g_exp["expired"],
              f"expires={expire_at}")
        code, g_bad = http("POST", f"/api/ticket-groups/{gid}/grants", {
            "grant_no": "ZZ-BAD", "amount_cents": 100, "expires_at": "2030-01-01T00:00:00Z",
            "sheet_ids": [99999]})
        check("资助引用不存在场次返回 404", code == 404 and g_bad["error"] == "sheet_not_found",
              f"code={code}")

        code, v_old, p_old = operate("BIZ-OLD-EX", gid,
                                     new_tickets=[{"line_no": 1, "sheet_id": sid_old,
                                                    "face_price_cents": 30000}],
                                     max_self=100000)
        check("到期前出旧票成功(201)", code == 201 and v_old["idempotent"] is False, f"code={code}")
        old_ex_no = v_old["new_tickets"][0]["ticket_no"]
        check("旧票分摊：ZZ-EXPIRE 20000 + 自付 10000，本次补收 10000",
              [(l["grant_no"], l["amount_cents"]) for l in v_old["new_tickets"][0]["grant_lines"]]
              == [("ZZ-EXPIRE-01", 20000)] and v_old["new_tickets"][0]["self_cents"] == 10000
              and v_old["cash_settlement"]["collect_cents"] == 10000,
              old_ex_no)
        print_receipt(v_old)

        section("③ 等待资助到期（服务端时钟判定；到期时刻起即已到期）")
        g_exp_now = None
        for _ in range(100):
            g_exp_now = grant("ZZ-EXPIRE-01")
            if g_exp_now["expired"]:
                break
            time.sleep(0.25)
        check("轮询确认 ZZ-EXPIRE-01 已到期，可用余额归零、20000 仍压在旧票上",
              g_exp_now and g_exp_now["expired"] and g_exp_now["available_cents"] == 0
              and g_exp_now["used_on_valid_cents"] == 20000
              and g_exp_now["expired_unused_cents"] == 0,
              json.dumps({k: g_exp_now[k] for k in
                          ("expired", "available_cents", "used_on_valid_cents",
                           "expired_unused_cents")}, ensure_ascii=False))
        print(f"    资助到期时刻 {expire_at} 已过；旧票 {old_ex_no} 上的 20000 资助"
              f"成为本次改办唯一可沿用的到期款")

        section("④ 再登记两笔长期资助；三行新票演示多资助分摊与并列字典序")
        code, g_keep = http("POST", f"/api/ticket-groups/{gid}/grants", {
            "grant_no": "ZZ-KEEP-01", "amount_cents": 30000,
            "expires_at": "2099-12-31T23:59:59+00:00",
            "sheet_ids": [sid_old, sid_new, sid_other]})
        check("长期资助 ZZ-KEEP 登记", code == 201 and g_keep["id"], f"code={code}")
        code, g_other = http("POST", f"/api/ticket-groups/{gid}/grants", {
            "grant_no": "ZZ-OTHER-01", "amount_cents": 10000,
            "expires_at": "2099-12-30T23:59:59+00:00",
            "sheet_ids": [sid_other]})
        check("限 OTHER 场的资助 ZZ-OTHER 登记", code == 201 and g_other["id"], f"code={code}")
        code, v_multi, _ = operate("BIZ-BUY-MULTI", gid, new_tickets=[
            {"line_no": 1, "sheet_id": sid_old, "face_price_cents": 30000},
            {"line_no": 2, "sheet_id": sid_old, "face_price_cents": 20000},
            {"line_no": 3, "sheet_id": sid_other, "face_price_cents": 10000}],
            max_self=100000)
        check("三行购买成功(201)，资助总额最大=40000",
              code == 201 and v_multi["totals"]["new_grant_cents"] == 40000
              and v_multi["totals"]["new_self_cents"] == 20000, f"code={code}")
        m = v_multi["new_tickets"]
        m1_no, m2_no, m3_no = m[0]["ticket_no"], m[1]["ticket_no"], m[2]["ticket_no"]
        check("tie-break：行1 由 ZZ-KEEP 扣满 30000（行号升序优先）",
              [(l["grant_no"], l["amount_cents"]) for l in m[0]["grant_lines"]]
              == [("ZZ-KEEP-01", 30000)] and m[0]["self_cents"] == 0)
        check("行2 无资助（KEEP 额度已按字典序集中到行1）→ 自付 20000",
              m[1]["grant_lines"] == [] and m[1]["self_cents"] == 20000)
        check("行3 OTHER 场由更早到期的 ZZ-OTHER 扣 10000",
              [(l["grant_no"], l["amount_cents"]) for l in m[2]["grant_lines"]]
              == [("ZZ-OTHER-01", 10000)] and m[2]["self_cents"] == 0)
        check("本次补收 20000 在授权内",
              v_multi["cash_settlement"]["collect_cents"] == 20000)
        print_receipt(v_multi)

        section("⑤ 观众核销由票务登记：核对票与场次；错场拒绝；重复幂等；结算保留")
        code, ci1 = http("POST", f"/api/tickets/{m1_no}/checkin", {"sheet_id": sid_old})
        check("m1 按正确 OLD 场核销成功", code == 200 and ci1["idempotent"] is False
              and ticket(m1_no)["status"] == "checked_in", f"code={code}")
        code, ci_wrong = http("POST", f"/api/tickets/{m1_no}/checkin", {"sheet_id": sid_new})
        check("m1 到 NEW 场核销被拒 409 checkin_sheet_mismatch",
              code == 409 and ci_wrong["error"] == "checkin_sheet_mismatch", f"code={code}")
        code, ci_rep = http("POST", f"/api/tickets/{m1_no}/checkin", {"sheet_no": "XF-TK-OLD"})
        check("m1 重复核销幂等返回原状态", code == 200 and ci_rep["idempotent"] is True
              and ticket(m1_no)["entry_state"] == "checked_in")
        code, ci_m2wrong = http("POST", f"/api/tickets/{m2_no}/checkin",
                                {"sheet_id": sid_other})
        check("m2（OLD 票）在 OTHER 场核销被拒",
              code == 409 and ci_m2wrong["error"] == "checkin_sheet_mismatch")
        g_keep_after_ci = grant("ZZ-KEEP-01")
        check("已核销 m1 继续保留原结算：KEEP 用于已核销票 30000、可用 0",
              g_keep_after_ci["used_on_checked_in_cents"] == 30000
              and g_keep_after_ci["used_on_valid_cents"] == 0
              and g_keep_after_ci["available_cents"] == 0,
              json.dumps({k: g_keep_after_ci[k] for k in
                          ("used_on_valid_cents", "used_on_checked_in_cents",
                           "available_cents")}, ensure_ascii=False))

        section("⑥ 失败一：交回已核销票 → 整次不生效，原票/余额/业务号均原状")
        snap_grants = {g["grant_no"]: (g["used_live_cents"], g["available_cents"],
                                       g["expired_unused_cents"])
                       for g in http("GET", "/api/grants?group_id=%d" % gid)[1]}
        code, fail_checked, _ = operate("BIZ-FAIL-CHECKED", gid, returns=[m1_no])
        check("交回已核销 m1 返回 409 ticket_already_checked_in",
              code == 409 and fail_checked["error"] == "ticket_already_checked_in",
              f"code={code} {fail_checked.get('error')}")
        code, op_missing = http("GET", "/api/ticket-ops/BIZ-FAIL-CHECKED")
        check("失败请求未留业务凭据（GET 404，允许同号重试）", code == 404
              and op_missing["error"] == "op_not_found", f"code={code}")
        check("m1 仍是 checked_in", ticket(m1_no)["status"] == "checked_in")
        now_grants = {g["grant_no"]: (g["used_live_cents"], g["available_cents"],
                                      g["expired_unused_cents"])
                      for g in http("GET", "/api/grants?group_id=%d" % gid)[1]}
        check("各资助余额与失败前完全一致", now_grants == snap_grants,
              f"before={snap_grants} after={now_grants}")
        code, tl = http("GET", f"/api/tickets?group_id={gid}")
        check("票数量仍为 4（old_ex/m1/m2/m3）", code == 200 and len(tl) == 4,
              f"n={len(tl)}")

        section("⑦ 失败二：补收超授权 → 409 无写入；同号放大授权重试成功")
        code, fail_cap, _ = operate("BIZ-FAIL-CAP", gid,
                                    new_tickets=[{"line_no": 1, "sheet_id": sid_other,
                                                   "face_price_cents": 50000}],
                                    max_self=30000)
        check("应补收 50000 超过授权 30000 → 409 self_charge_exceeds_authorization",
              code == 409 and fail_cap["error"] == "self_charge_exceeds_authorization"
              and fail_cap["required_collect_cents"] == 50000
              and fail_cap["max_self_charge_cents"] == 30000, f"code={code}")
        check("超授权失败未建票/未留业务号",
              len(http("GET", f"/api/tickets?group_id={gid}")[1]) == 4
              and http("GET", "/api/ticket-ops/BIZ-FAIL-CAP")[0] == 404)
        code, v_cap, _ = operate("BIZ-FAIL-CAP", gid,
                                 new_tickets=[{"line_no": 1, "sheet_id": sid_other,
                                                "face_price_cents": 50000}],
                                 max_self=60000)
        check("同一业务号放大授权后重试成功(201)，全额自付 50000、补收 50000",
              code == 201 and v_cap["cash_settlement"]["collect_cents"] == 50000
              and v_cap["new_tickets"][0]["self_cents"] == 50000, f"code={code}")
        c1_no = v_cap["new_tickets"][0]["ticket_no"]
        check("重试后票数量为 5", len(http("GET", f"/api/tickets?group_id={gid}")[1]) == 5)

        section("⑧ 主线：到期资助随旧票改到合格 NEW 场；本次退还 5000")
        g_exp_before = grant("ZZ-EXPIRE-01")
        check("办理前到期资助的 20000 仍由有效旧票 old_ex 持有",
              g_exp_before["expired"] and g_exp_before["used_on_valid_cents"] == 20000)
        code, v_main, payload_main = operate(
            "BIZ-CHANGE-MAIN", gid,
            new_tickets=[{"line_no": 1, "sheet_id": sid_new, "face_price_cents": 25000}],
            returns=[old_ex_no], max_self=100000)
        check("改办成功(201)", code == 201 and v_main["idempotent"] is False
              and v_main["kind"] == "change", f"code={code} {v_main.get('error','')}")
        n_main = v_main["new_tickets"][0]
        check("新票在 XF-TK-NEW（资助指定的合格场次）",
              n_main["sheet_no"] == "XF-TK-NEW" and n_main["sheet_id"] == sid_new)
        check("新票分摊：到期 ZZ-EXPIRE 沿用旧票款 20000 + 自付 5000",
              [(l["grant_no"], l["amount_cents"]) for l in n_main["grant_lines"]]
              == [("ZZ-EXPIRE-01", 20000)] and n_main["self_cents"] == 5000,
              json.dumps(n_main["grant_lines"], ensure_ascii=False))
        gs_exp = next(g for g in v_main["grant_settlements"] if g["grant_no"] == "ZZ-EXPIRE-01")
        check("资助级结算：交回占用 20000=新用 20000=沿用交回款；归还 0；判定已到期",
              gs_exp["expired_at_accept"] is True
              and (gs_exp["old_held_cents"], gs_exp["new_used_cents"],
                    gs_exp["reused_returned_cents"], gs_exp["used_balance_cents"],
                    gs_exp["returned_to_grant_cents"]) == (20000, 20000, 20000, 0, 0),
              json.dumps(gs_exp, ensure_ascii=False))
        cs = v_main["cash_settlement"]
        check("现金公式：新自付 5000 - 旧票自付凭据 10000 = 净 -5000 → 退还 5000",
              (cs["new_self_cents"], cs["returned_self_cents"], cs["net_cents"],
               cs["refund_cents"], cs["collect_cents"]) == (5000, 10000, -5000, 5000, 0),
              json.dumps(cs, ensure_ascii=False))
        check("凭据逐票保留旧票原分摊（ZZ-EXPIRE 20000 + 自付 10000）",
              [(l["grant_no"], l["amount_cents"]) for l in v_main["returned_tickets"][0]["grant_lines"]]
              == [("ZZ-EXPIRE-01", 20000)]
              and v_main["returned_tickets"][0]["self_cents"] == 10000)
        print_receipt(v_main)
        t_old = ticket(old_ex_no)
        t_new = ticket(n_main["ticket_no"])
        check("旧票交回后 status=returned、入场状态 returned、指向本业务号",
              t_old["status"] == "returned" and t_old["entry_state"] == "returned"
              and t_old["returned_biz_no"] == "BIZ-CHANGE-MAIN", json.dumps(
                  {k: t_old.get(k) for k in ("status", "entry_state", "returned_biz_no")},
                  ensure_ascii=False))
        check("新票 status=valid / admissible，结算行可逐笔核对",
              t_new["status"] == "valid" and t_new["entry_state"] == "admissible"
              and t_new["grant_total_cents"] == 20000 and t_new["self_cents"] == 5000)
        g_exp_after = grant("ZZ-EXPIRE-01")
        check("办理后到期资助 20000 仍用于有效新票，可用 0、到期未用 0（钱随票合规迁移）",
              g_exp_after["used_on_valid_cents"] == 20000
              and g_exp_after["used_on_checked_in_cents"] == 0
              and g_exp_after["available_cents"] == 0
              and g_exp_after["expired_unused_cents"] == 0,
              json.dumps({k: g_exp_after[k] for k in
                          ("used_on_valid_cents", "used_on_checked_in_cents",
                           "available_cents", "expired_unused_cents")}, ensure_ascii=False))
        code, ci_returned = http("POST", f"/api/tickets/{old_ex_no}/checkin",
                                 {"sheet_id": sid_old})
        check("交回后的旧票核销被拒 409 ticket_returned_no_entry",
              code == 409 and ci_returned["error"] == "ticket_returned_no_entry", f"code={code}")

        section("⑨ 幂等与冲突：成功业务号原样重送返回最初凭据；同号改内容报冲突")
        code, v_replay = http("POST", "/api/tickets/operate", payload_main)
        check("原样重送返回 200 且 idempotent=true",
              code == 200 and v_replay.get("idempotent") is True
              and v_replay["biz_no"] == "BIZ-CHANGE-MAIN", f"code={code}")
        first_core = {k: v for k, v in v_main.items() if k != "idempotent"}
        replay_core = {k: v for k, v in v_replay.items() if k != "idempotent"}
        check("重送凭据与最初凭据逐字段一致（同 op_id/同票号/同金额）",
              replay_core == first_core and v_replay["op_id"] == v_main["op_id"])
        check("重送没有产生第二张新票（票总数仍为 6）",
              len(http("GET", f"/api/tickets?group_id={gid}")[1]) == 6)
        changed = json.loads(json.dumps(payload_main))
        changed["new_tickets"][0]["face_price_cents"] = 26000
        code, v_conflict = http("POST", "/api/tickets/operate", changed)
        check("同业务号修改内容返回 409 biz_no_content_conflict，并带回最初凭据",
              code == 409 and v_conflict["error"] == "biz_no_content_conflict"
              and v_conflict["original_voucher"]["biz_no"] == "BIZ-CHANGE-MAIN"
              and v_conflict["original_voucher"]["cash_settlement"]["refund_cents"] == 5000,
              f"code={code}")
        code, op_doc = http("GET", "/api/ticket-ops/BIZ-CHANGE-MAIN")
        check("GET 业务凭据取回最初结算凭据（退款 5000、新票号一致）",
              code == 200 and op_doc["voucher"]["cash_settlement"]["refund_cents"] == 5000
              and op_doc["voucher"]["new_tickets"][0]["ticket_no"] == n_main["ticket_no"])

        section("⑩ 不同次出票的票一起改办：m2（BIZ-BUY-MULTI）+ c1（BIZ-FAIL-CAP 重试）")
        code, v_cross, _ = operate("BIZ-CHANGE-CROSS", gid, new_tickets=[
            {"line_no": 1, "sheet_id": sid_new, "face_price_cents": 40000},
            {"line_no": 2, "sheet_id": sid_old, "face_price_cents": 30000}],
            returns=[m2_no, c1_no], max_self=200000)
        check("跨两次出票的两张旧票合并改办成功(201)",
              code == 201 and len(v_cross["returned_tickets"]) == 2, f"code={code} {v_cross.get('error','')}")
        rnos = {t["ticket_no"]: t for t in v_cross["returned_tickets"]}
        check("凭据逐票保留各自原结算：m2 原自付 20000；c1 原自付 50000",
              set(rnos) == {m2_no, c1_no} and rnos[m2_no]["self_cents"] == 20000
              and rnos[c1_no]["self_cents"] == 50000
              and rnos[m2_no]["grant_lines"] == [] and rnos[c1_no]["grant_lines"] == [])
        csx = v_cross["cash_settlement"]
        check("两张新票全自付 70000，抵两张旧票自付凭据 70000 → 净额 0",
              v_cross["totals"]["new_self_cents"] == 70000
              and csx["returned_self_cents"] == 70000 and csx["net_cents"] == 0)
        check("m2/c1 均已 returned；两张新票 valid",
              ticket(m2_no)["status"] == "returned" and ticket(c1_no)["status"] == "returned"
              and all(ticket(t["ticket_no"])["status"] == "valid"
                      for t in v_cross["new_tickets"]))
        print_receipt(v_cross)
        check("票总数为 8", len(http("GET", f"/api/tickets?group_id={gid}")[1]) == 8)

        section("⑪ 并发争用同一张旧票（真实线程 + Barrier）：恰一成一败")
        race_results = [None, None]
        barrier = threading.Barrier(2)

        def race_worker(idx, biz):
            barrier.wait(timeout=10)
            race_results[idx] = operate(biz, gid, returns=[m3_no])

        t1 = threading.Thread(target=race_worker, args=(0, "BIZ-RACE-A"))
        t2 = threading.Thread(target=race_worker, args=(1, "BIZ-RACE-B"))
        t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
        check("两个并发请求都有结果", all(r is not None for r in race_results))
        race_codes = sorted(r[0] for r in race_results)
        check("同一票同时交回恰为一成(201)一败(409)，无重复办理",
              race_codes == [201, 409], str(race_codes))
        win = next(r for r in race_results if r[0] == 201)[1]
        lose = next(r for r in race_results if r[0] == 409)[1]
        check("败方错误为 ticket_already_returned（胜方先完整提交）",
              lose["error"] == "ticket_already_returned", json.dumps(lose, ensure_ascii=False)[:200])
        check("胜方是退款办理且 m3 原 ZZ-OTHER 10000 归还资助余额",
              win["kind"] == "refund"
              and any(g["grant_no"] == "ZZ-OTHER-01" and g["returned_to_grant_cents"] == 10000
                      for g in win["grant_settlements"]))
        check("m3 最终 returned；ZZ-OTHER 可用余额恢复 10000",
              ticket(m3_no)["status"] == "returned"
              and grant("ZZ-OTHER-01")["available_cents"] == 10000)

        section("⑫ 重启服务（同一 SQLite）：凭据/票/资助余额原样沿用，重启后仍可写")
        print("    …… 终止并重新启动 server.py（同一 DB、同一端口）……")
        stop_server(proc)
        logf.close()
        logf = open(LOG, "a", encoding="utf-8")
        proc = start_server(logf)
        wait_health()
        print("    服务已重启，继续同一 DB")
        code, group2 = http("GET", f"/api/ticket-groups/{gid}")
        fs = group2["finance_summary"]
        check("重启后团体视图与票计数原样（8 票：3 有效/1 已核销/4 交回）",
              code == 200 and fs["ticket_count"] == 8
              and fs["admissible_count"] == 3 and fs["checked_in_count"] == 1
              and fs["returned_count"] == 4, json.dumps(fs, ensure_ascii=False))
        code, op_doc2 = http("GET", "/api/ticket-ops/BIZ-CHANGE-MAIN")
        check("重启后最初凭据 BIZ-CHANGE-MAIN 原样可取",
              code == 200 and op_doc2["voucher"]["cash_settlement"]["refund_cents"] == 5000
              and op_doc2["voucher"]["new_tickets"][0]["ticket_no"] == n_main["ticket_no"])
        check("重启后到期资助迁移结果仍在（20000 挂在 n_main）",
              grant("ZZ-EXPIRE-01")["used_on_valid_cents"] == 20000)
        code, ci_post = http("POST", f"/api/tickets/{n_main['ticket_no']}/checkin",
                             {"sheet_no": "XF-TK-NEW"})
        check("重启后票务核销写入成功（n_main 按 NEW 场核销）",
              code == 200 and ci_post["idempotent"] is False
              and ticket(n_main["ticket_no"])["status"] == "checked_in", f"code={code}")
        g_exp_ci = grant("ZZ-EXPIRE-01")
        check("核销后原结算保留：ZZ-EXPIRE 的 20000 转为用于已核销票",
              g_exp_ci["used_on_checked_in_cents"] == 20000
              and g_exp_ci["used_on_valid_cents"] == 0
              and g_exp_ci["used_live_cents"] == 20000)

        section("⑬ 全局财务核对与回归")
        code, grants_all = http("GET", f"/api/grants?group_id={gid}")
        reconcile_ok = True
        rows = []
        for g in grants_all:
            bucket_sum = (g["used_on_valid_cents"] + g["used_on_checked_in_cents"]
                          + g["available_cents"] + g["expired_unused_cents"])
            ok = bucket_sum == g["amount_cents"]
            reconcile_ok = reconcile_ok and ok
            rows.append((g["grant_no"], g["amount_cents"], g["used_on_valid_cents"],
                         g["used_on_checked_in_cents"], g["available_cents"],
                         g["expired_unused_cents"], "到期" if g["expired"] else "未到期",
                         "OK" if ok else f"不平({bucket_sum})"))
        print("    资助台账（分）：编号 初始 | 有效票占用 | 已核销票占用 | 可用余额 | 到期未用 | 状态 | 桶核对")
        for r in rows:
            print("      %-14s %8d | %8d | %8d | %8d | %8d | %s | %s" % r)
        check("每笔资助 初始 = 有效占用 + 已核销占用 + 可用 + 到期未用", reconcile_ok)
        code, t_all = http("GET", "/api/tickets")
        check("票清单接口返回全部 8 张且含当前入场状态",
              code == 200 and len(t_all) == 8
              and all("entry_state" in t for t in t_all))
        code, hp = http("GET", "/api/health")
        check("健康检查正常", code == 200 and hp.get("ok") is True)
        code, cams = http("GET", "/api/cameras")
        check("旧剪辑域接口 /api/cameras 不受影响", code == 200 and isinstance(cams, list))
        code, ov = http("GET", "/api/show/overview")
        check("放映控制总览仍正常（场次单仍在）",
              code == 200 and len(ov["sheets"]) >= 3)

        print("\n" + "=" * 84)
        if check.failed:
            print(f"演示结束：{check.failed} 个断言失败")
            print("=" * 84)
            return 1
        print("演示结束：全部断言通过 —— 团体联票出票/改退、到期资助随旧票迁移、")
        print("失败原子性与同号重试/重送、跨次合办、并发先后、重启续存均已真实 HTTP 验证；")
        print("票务与财务可凭同一 biz_no 凭据逐票核对。")
        print("=" * 84)
        return 0
    finally:
        stop_server(proc)
        try:
            logf.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main())
