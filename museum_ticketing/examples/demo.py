#!/usr/bin/env python3
"""博物馆团体订票 / 改签后端 —— 端到端调用示例。

一条命令跑完整个演示（自动启动/停止中心与三个展区窗口子进程，状态持久化
在 runtime/ 下）：

    python3 examples/demo.py

演示内容：
  场景 1  团体出票 + 普通票共用容量 + 同一请求编号幂等/换内容拒绝
  场景 2  满场时改签：不变场次保留同一批席位（满员也保留），旧场次释放
  场景 3  旧票核销 vs 改签争用：核销抢先 / 认领抢先（稍后再验）/ 真实并发
  场景 4  中心被 kill -9 后重启续办（订票与改签各一次）、中心离线时窗口
          继续卖普通票与凭签名新票核销、窗口自身重启后状态仍在、迟到消息
          最终送达且不改变已确定结果

仅使用 Python 标准库；不连接支付或实体设备。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

from museum.common import EndpointUnreachable, http_json  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

RUNTIME = PROJECT / "runtime"
LOGDIR = RUNTIME / "logs"
SECRET = "demo-shared-secret-do-not-use-in-prod"

ZONES = [("Z1", "青铜展区"), ("Z2", "陶瓷展区"), ("Z3", "书画展区")]


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------


def pick_port(preferred: int) -> int:
    for port in (preferred, 0):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", port))
            return s.getsockname()[1]
        except OSError:
            continue
        finally:
            s.close()
    raise RuntimeError("no free port")


def short(obj, depth=0):
    """Trim long tokens for readable transcript output."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "token" and isinstance(v, str):
                out[k] = v[:28] + "…(签名票据, HMAC-SHA256)"
            elif k in ("state",):
                out[k] = "<持久状态快照见 runtime/*/state.json>"
            else:
                out[k] = short(v, depth + 1)
        return out
    if isinstance(obj, list):
        return [short(v, depth + 1) for v in obj]
    if isinstance(obj, str) and len(obj) > 160 and depth == 0:
        return obj[:160] + "…"
    return obj


def show(label: str, obj) -> None:
    print(f"    {label}: {json.dumps(short(obj), ensure_ascii=False, indent=2)}")


def banner(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def step(msg: str) -> None:
    print(f"\n  ▸ {msg}")


# --------------------------------------------------------------------------
# process supervision
# --------------------------------------------------------------------------


class Proc:
    def __init__(self, name: str, cmd: list[str], log_path: Path):
        self.name = name
        self.logf = open(log_path, "ab")
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(PROJECT),
            env={**os.environ, "PYTHONPATH": str(PROJECT), "PYTHONIOENCODING": "utf-8"},
            stdout=self.logf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                self.proc.wait(timeout=5)
        try:
            self.logf.close()
        except Exception:
            pass

    def alive(self) -> bool:
        return self.proc.poll() is None


class Stack:
    """One center + one window process per zone, each with its own data dir."""

    def __init__(self):
        if RUNTIME.exists():
            import shutil
            shutil.rmtree(RUNTIME)
        LOGDIR.mkdir(parents=True, exist_ok=True)
        self.center_port = pick_port(18080)
        self.window_ports = {z: pick_port(18100 + i) for i, (z, _) in enumerate(ZONES, start=1)}
        self.center_proc: Proc | None = None
        self.window_procs: dict[str, Proc] = {}
        self.all_procs: list[Proc] = []

    def center_url(self) -> str:
        return f"http://127.0.0.1:{self.center_port}"

    def window_url(self, zid: str) -> str:
        return f"http://127.0.0.1:{self.window_ports[zid]}"

    def start_center(self) -> None:
        data = RUNTIME / "center"
        data.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, "-u", "-m", "museum.center_server",
               "--data-dir", str(data), "--host", "127.0.0.1",
               "--port", str(self.center_port), "--secret", SECRET]
        p = Proc("center", cmd, LOGDIR / "center.log")
        self.center_proc = p
        self.all_procs.append(p)
        if not wait_health(self.center_url()):
            raise RuntimeError("center failed to start; see runtime/logs/center.log")

    def stop_center(self) -> None:
        assert self.center_proc is not None
        print(f"    [进程] kill -9 中心 (pid={self.center_proc.proc.pid})")
        self.center_proc.kill()

    def start_window(self, zid: str) -> None:
        data = RUNTIME / f"W-{zid}"
        data.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, "-u", "-m", "museum.window_server",
               "--data-dir", str(data), "--window-id", f"W-{zid}", "--zone", zid,
               "--host", "127.0.0.1", "--port", str(self.window_ports[zid]),
               "--center-url", self.center_url(), "--secret", SECRET]
        p = Proc(f"window-{zid}", cmd, LOGDIR / f"window-{zid}.log")
        self.window_procs[zid] = p
        self.all_procs.append(p)
        if not wait_health(self.window_url(zid)):
            raise RuntimeError(f"window {zid} failed to start; see runtime/logs/window-{zid}.log")

    def stop_window(self, zid: str) -> None:
        p = self.window_procs[zid]
        print(f"    [进程] kill -9 窗口 {zid} (pid={p.proc.pid})")
        p.kill()

    def shutdown_all(self) -> None:
        for p in reversed(self.all_procs):
            try:
                p.kill()
            except Exception:
                pass


def wait_health(url: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            st, obj = http_json("GET", url + "/health", timeout=2.0)
            if st == 200 and isinstance(obj, dict) and obj.get("ok"):
                return True
        except EndpointUnreachable:
            pass
        time.sleep(0.2)
    return False


# --------------------------------------------------------------------------
# demo facade
# --------------------------------------------------------------------------


class Demo:
    def __init__(self):
        self.stack = Stack()
        self.checks: list[tuple[bool, str]] = []

    # -- assertions --------------------------------------------------------
    def check(self, cond: bool, label: str, detail: str = "") -> bool:
        self.checks.append((bool(cond), label))
        mark = "✅" if cond else "❌"
        print(f"    {mark} {label}" + (f"  —— {detail}" if detail and not cond else ""))
        if not cond and detail:
            print(f"       detail: {detail[:300]}")
        return bool(cond)

    # -- http --------------------------------------------------------------
    def api(self, url: str, path: str, body=None, method: str = "POST", timeout: float = 25.0):
        try:
            st, obj = http_json(method, url.rstrip("/") + path, body=body, timeout=timeout)
            return st, obj
        except EndpointUnreachable as exc:
            return None, {"_transport_error": str(exc)}

    def cpost(self, path, body, timeout=25.0):
        return self.api(self.stack.center_url(), path, body, "POST", timeout)

    def cget(self, path):
        return self.api(self.stack.center_url(), path, None, "GET", 10.0)

    def wpost(self, zid, path, body, timeout=25.0):
        return self.api(self.stack.window_url(zid), path, body, "POST", timeout)

    def wget(self, zid, path):
        return self.api(self.stack.window_url(zid), path, None, "GET", 10.0)

    # -- polling -----------------------------------------------------------
    def wait_request(self, rid: str, terminal, timeout: float = 30.0):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            st, obj = self.cget(f"/group-requests/{rid}")
            if st == 200:
                last = obj["request"]
                if last["status"] in terminal:
                    return last
            time.sleep(0.1)
        raise AssertionError(f"request {rid} did not reach {terminal}; last={last}")

    def wait_phase(self, rid: str, phases, timeout: float = 10.0):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            st, obj = self.cget(f"/group-requests/{rid}")
            if st == 200:
                last = obj["request"]
                if last["phase"] in phases:
                    return last
                if last["status"] in ("REJECTED",):
                    return last
            time.sleep(0.02)
        return last

    def wait_sessions_synced(self, ids, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st, obj = self.cget("/sessions")
            have = {s["session_id"] for s in obj.get("sessions", [])}
            if set(ids) <= have:
                return
            time.sleep(0.1)
        raise AssertionError(f"sessions not synced to center: {set(ids)}")

    def wait_windows_registered(self, count=3, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st, obj = self.cget("/windows")
            if len(obj.get("windows", [])) >= count:
                return
            time.sleep(0.2)

    def reconcile(self, zid):
        st, obj = self.wget(zid, "/admin/reconcile")
        assert st == 200, (st, obj)
        return obj

    def session_account(self, zid, sid):
        rec = self.reconcile(zid)
        return next(s for s in rec["sessions"] if s["session_id"] == sid)

    # -- domain calls ------------------------------------------------------
    def create_session(self, zid, sid, capacity, title, start="2026-12-04T10:00:00"):
        st, obj = self.wpost(zid, "/window/sessions",
                             {"session_id": sid, "capacity": capacity, "title": title,
                              "start_at": start})
        assert st == 200, (zid, sid, st, obj)
        return obj["session"]

    def book(self, rid, size, items, group_name):
        return self.cpost("/group-bookings",
                          {"request_id": rid, "group_name": group_name,
                           "size": size, "items": items})

    def reschedule(self, rid, old_tid, items, size=None):
        body = {"request_id": rid, "old_ticket_id": old_tid, "items": items}
        if size is not None:
            body["size"] = size
        return self.cpost("/group-reschedules", body)

    def checkin(self, zid, token, sid, rid=None):
        body = {"session_id": sid, "ticket_token": token}
        if rid:
            body["request_id"] = rid
        return self.wpost(zid, "/window/checkins", body)

    def ordinary(self, zid, rid, sid, qty, buyer="散客"):
        return self.wpost(zid, "/window/ordinary-tickets",
                          {"request_id": rid, "session_id": sid, "qty": qty, "buyer": buyer})

    def set_internal_delay(self, ms):
        for zid, _ in ZONES:
            self.wpost(zid, "/admin/delay", {"ms": ms})

    def thread_call(self, fn):
        box = {}

        def target():
            try:
                box["result"] = fn()
            except Exception as exc:  # noqa: BLE001
                box["error"] = repr(exc)

        t = threading.Thread(target=target, daemon=True)
        t.start()
        return t, box

    # ------------------------------------------------------------------ run
    def run(self):
        print("=" * 78)
        print(" 博物馆跨展区团体订票与改签后端 · 端到端调用示例")
        print(" 中心 + 3 个展区窗口均为独立进程，状态持久化于 runtime/")
        print("=" * 78)
        print(f"  中心入口 : {self.stack.center_url()}")
        for zid, name in ZONES:
            print(f"  窗口 {zid} {name}: {self.stack.window_url(zid)}  (数据 runtime/W-{zid})")
        print(f"  中心数据 : {RUNTIME / 'center'}")
        print(f"  日志目录 : {LOGDIR}（进程 stdout/stderr）")

        self.setup()
        self.scenario_1_booking_and_capacity()
        self.scenario_2_keep_full_session_on_reschedule()
        self.scenario_3_race_checkin_vs_reschedule()
        self.scenario_4_center_outage_and_recovery()

    def setup(self):
        banner("准备：启动中心与窗口，登记展区、开设场次")
        self.stack.start_center()
        step("中心已启动；登记 3 个已登记展区")
        for zid, name in ZONES:
            st, obj = self.cpost("/admin/zones", {"zone_id": zid, "name": name})
            assert st == 200, (st, obj)
            print(f"    展区 {zid} = {name}")
        for zid, name in ZONES:
            self.stack.start_window(zid)
        self.wait_windows_registered()
        step("三个窗口启动并向中心注册服务入口（各自持久化状态）")
        st, obj = self.cget("/windows")
        for w in obj["windows"]:
            print(f"    窗口 {w['window_id']} -> 展区 {w['zone_id']} @ {w['base_url']}")

    # ------------------------------------------------------------ scenario 1
    def scenario_1_booking_and_capacity(self):
        banner("场景 1：团体出票，普通票与团体票共用容量，请求编号幂等")
        self.create_session("Z1", "S1", 12, "青铜厅·上午场")
        self.create_session("Z2", "S2", 10, "陶瓷厅·上午场")
        self.create_session("Z3", "S3", 8, "书画厅·上午场")
        self.wait_sessions_synced(["S1", "S2", "S3"])
        step("窗口为展区开设场次：S1 容量12 / S2 容量10 / S3 容量8，且已同步中心")

        items = [{"zone_id": "Z1", "session_id": "S1"},
                 {"zone_id": "Z2", "session_id": "S2"},
                 {"zone_id": "Z3", "session_id": "S3"}]
        step("学校团体 6 人提交订票（请求编号 REQ-BOOK-1），每个展区恰好一场、每场占全团 6 席")
        st, obj = self.book("REQ-BOOK-1", 6, items, "阳光中学·初一(2)班")
        self.check(st == 200 and obj.get("status") == "ISSUED", "订票请求成功返回 ISSUED", str(obj)[:300])
        rec = self.wait_request("REQ-BOOK-1", {"ISSUED"})
        ticket = rec["response"]["ticket"]
        self.t1 = ticket["ticket_id"]
        self.t1_token = ticket["token"]
        show("中心签出的团体票（含 HMAC 签名令牌，窗口可离线验真）",
             {"ticket_id": ticket["ticket_id"], "size": ticket["size"],
              "items": ticket["items"], "token": ticket["token"]})
        self.check(len(ticket["items"]) == 3 and all(i["alloc_id"] for i in ticket["items"]),
                   "新票覆盖 3 个展区，每场对应一个持久化占用记录")

        step("断线重发：同一请求编号、同样内容再送一次")
        st2, obj2 = self.book("REQ-BOOK-1", 6, items, "阳光中学·初一(2)班")
        same = obj2.get("response", {}).get("ticket", {}).get("ticket_id") == self.t1
        self.check(st2 == 200 and same, "同一请求编号重放返回同一张票（不重复占座）",
                   f"first={self.t1} replay={obj2.get('response', {}).get('ticket', {}).get('ticket_id')}")

        step("同一请求编号但换了人数（换内容）→ 必须拒绝")
        st3, obj3 = self.book("REQ-BOOK-1", 7, items, "阳光中学·初一(2)班")
        self.check(st3 == 409 and obj3.get("code") == "IDEMPOTENCY_CONTENT_MISMATCH",
                   "换内容的同编号请求被 409 拒绝", f"status={st3} code={obj3.get('code')}")

        step("窗口同步卖本场普通票：Z1/S1 先卖 4 张、再卖 2 张（团体已占 6，容量 12 → 满）")
        st, o1 = self.ordinary("Z1", "REQ-ORD-1", "S1", 4)
        self.check(st == 200 and not o1.get("duplicate"), "普通票 4 张售出", str(o1)[:200])
        st, o2 = self.ordinary("Z1", "REQ-ORD-2", "S1", 2)
        self.check(st == 200, "普通票再售 2 张，S1 达到 12/12 满场")
        acct = self.session_account("Z1", "S1")
        self.check(acct["occupied"] == 12 and acct["ordinary_seats"] == 6
                   and acct["confirmed_group_seats"] == 6,
                   "容量台账：普通 6 + 团体 6 = 12（共用容量）", json.dumps(acct, ensure_ascii=False))
        st, o3 = self.ordinary("Z1", "REQ-ORD-3", "S1", 1)
        self.check(st == 409 and o3.get("code") == "SESSION_FULL",
                   "满场后普通票被拒绝（团体与普通票共用同一容量）", f"{o3.get('code')} {o3.get('occupied')}/{o3.get('capacity')}")

    # ------------------------------------------------------------ scenario 2
    def scenario_2_keep_full_session_on_reschedule(self):
        banner("场景 2：改签时保留已满的不变场次，释放旧的变更场次")
        self.create_session("Z2", "S2-PM", 20, "陶瓷厅·下午场")
        self.create_session("Z3", "S3-PM", 20, "书画厅·下午场")
        self.wait_sessions_synced(["S2-PM", "S3-PM"])
        step("新行程：Z1 仍看 S1（上午，此刻已满 12/12）；Z2 改 S2→S2-PM；Z3 改 S3→S3-PM；人数不变")
        new_items = [{"zone_id": "Z1", "session_id": "S1"},
                     {"zone_id": "Z2", "session_id": "S2-PM"},
                     {"zone_id": "Z3", "session_id": "S3-PM"}]
        st, obj = self.reschedule("REQ-RS-1", self.t1, new_items)
        self.check(st == 200 and obj.get("status") == "SUCCEEDED", "改签请求成功", str(obj)[:300])
        r = self.wait_request("REQ-RS-1", {"SUCCEEDED", "REJECTED"})
        self.check(r["status"] == "SUCCEEDED", "中心状态机走到 SUCCEEDED（认领旧场→占新场→窗口提交→中心签新票）",
                   r.get("reason") or "")
        nt = r["response"]["ticket"]
        self.t2 = nt["ticket_id"]
        self.t2_token = nt["token"]
        self.check(self.t2 != self.t1, "整张旧票失效、新票使用新票号覆盖全部场次",
                   f"old={self.t1} new={self.t2}")
        show("改签后的新票", {"ticket_id": self.t2, "version": nt.get("version"),
                            "reschedule_of": nt.get("reschedule_of"), "items": nt["items"],
                            "token": nt["token"]})

        step("核验“沿用场次继续占同一批席位，即使满场也保留”")
        a1 = self.session_account("Z1", "S1")
        self.check(a1["occupied"] == 12 and a1["ordinary_seats"] == 6
                   and a1["confirmed_group_seats"] == 6,
                   "S1 仍为 12/12：沿用的团体 6 席原封不动保留（未走释放+重占）",
                   json.dumps(a1, ensure_ascii=False))
        st, o = self.ordinary("Z1", "REQ-ORD-4", "S1", 1)
        self.check(st == 409 and o.get("code") == "SESSION_FULL",
                   "保留的席位继续阻挡新的普通票销售（满场保留生效）")

        step("凭新票在各场次核销整团；每场只核销一次，重复提交取回原结果")
        st, c1 = self.checkin("Z1", self.t2_token, "S1", "CHK-NEW-Z1")
        self.check(st == 200 and c1.get("status") == "CHECKED_IN" and not c1.get("duplicate")
                   and c1.get("group_size") == 6, "新票在保留场 S1 核销整团 6 人成功", str(c1)[:200])
        st, c1b = self.checkin("Z1", self.t2_token, "S1", "CHK-NEW-Z1")
        self.check(st == 200 and c1b.get("duplicate") and c1b.get("checkin_id") == c1.get("checkin_id"),
                   "同一核销请求重复提交只返回原核销结果（不重复核销、不增减席位）")
        st, c2 = self.checkin("Z2", self.t2_token, "S2-PM", "CHK-NEW-Z2")
        self.check(st == 200 and not c2.get("duplicate"), "新票在新场 S2-PM 核销成功")
        st, c3 = self.checkin("Z3", self.t2_token, "S3-PM", "CHK-NEW-Z3")
        self.check(st == 200 and not c3.get("duplicate"), "新票在新场 S3-PM 核销成功")

        step("旧票已整张失效：再拿旧票各窗口核销 → 明确 TICKET_VOID")
        st, vo1 = self.checkin("Z1", self.t1_token, "S1")
        self.check(st == 410 and vo1.get("code") == "TICKET_VOID", "旧票在沿用场 S1 核销被拒（旧票已换）",
                   vo1.get("code", ""))
        st, vo2 = self.checkin("Z2", self.t1_token, "S2")
        self.check(st == 410 and vo2.get("code") == "TICKET_VOID", "旧票在已释放的旧场 S2 核销被拒")

        step("先前未使用的旧变更场次席位在新票确定后已释放回可售库存")
        a_s2 = self.session_account("Z2", "S2")
        a_s3 = self.session_account("Z3", "S3")
        self.check(a_s2["occupied"] == 0 and a_s2["available"] == 10,
                   "旧场 S2 团体 6 席已释放（0/10，可售）", json.dumps(a_s2, ensure_ascii=False))
        self.check(a_s3["occupied"] == 0 and a_s3["available"] == 8,
                   "旧场 S3 团体 6 席已释放（0/8，可售）", json.dumps(a_s3, ensure_ascii=False))

        step("改签请求重放同一编号 → 同一新票")
        st, obj2 = self.reschedule("REQ-RS-1", self.t1, new_items)
        self.check(obj2.get("response", {}).get("ticket", {}).get("ticket_id") == self.t2,
                   "改签回执丢失后用同编号重送，得到同一办理结果")

        for zid, _ in ZONES:
            rec = self.reconcile(zid)
            self.check(not rec["violations"] and rec["active_claims"] == [],
                       f"窗口 {zid} 容量无越界、无残留改签占用锁")

    # ------------------------------------------------------------ scenario 3
    def scenario_3_race_checkin_vs_reschedule(self):
        banner("场景 3：旧票核销与改签争用 —— 以窗口上的原子落盘先后决定结果")

        # 3a 核销先完成 -> 改签必然失败，旧票与核销记录保留
        step("3a 确定性次序：先在 Z1/R1 核销旧票，再提交改签")
        self.create_session("Z1", "R1", 30, "争用场 R1")
        self.create_session("Z2", "R2", 30, "争用场 R2")
        self.create_session("Z3", "R3", 30, "争用场 R3")
        self.create_session("Z2", "R2-NEW", 30, "争用新场 R2-NEW")
        self.create_session("Z3", "R3-NEW", 30, "争用新场 R3-NEW")
        self.wait_sessions_synced(["R1", "R2", "R3", "R2-NEW", "R3-NEW"])
        items = [{"zone_id": "Z1", "session_id": "R1"},
                 {"zone_id": "Z2", "session_id": "R2"},
                 {"zone_id": "Z3", "session_id": "R3"}]
        self.book("REQ-BOOK-RACE1", 4, items, "争用A班")
        r = self.wait_request("REQ-BOOK-RACE1", {"ISSUED"})
        ta = r["response"]["ticket"]
        st, ci = self.checkin("Z1", ta["token"], "R1", "CHK-RACE1-FIRST")
        self.check(st == 200 and not ci.get("duplicate"), "旧票在 R1 核销被窗口接受（核销记录持久化）", str(ci)[:200])

        new_items = [{"zone_id": "Z1", "session_id": "R1"},
                     {"zone_id": "Z2", "session_id": "R2-NEW"},
                     {"zone_id": "Z3", "session_id": "R3-NEW"}]
        self.reschedule("REQ-RS-RACE1", ta["ticket_id"], new_items)
        rr = self.wait_request("REQ-RS-RACE1", {"SUCCEEDED", "REJECTED"})
        self.check(rr["status"] == "REJECTED" and rr.get("reason") == "OLD_CHECKED_IN",
                   "改签发现任一场已核销 → 失败，原因 OLD_CHECKED_IN", f"reason={rr.get('reason')}")
        st, tview = self.cget(f"/tickets/{ta['ticket_id']}")
        self.check(tview["ticket"]["status"] == "ISSUED", "旧票仍然有效（核销与已有记录不受改签失败影响）")
        st, dup = self.checkin("Z1", ta["token"], "R1", "CHK-RACE1-AGAIN")
        self.check(st == 200 and dup.get("duplicate") and dup.get("checkin_id") == ci["checkin_id"],
                   "重复核销只取回原核销结果；迟到消息不能再增减席位")
        self.check(self.reconcile("Z1")["active_claims"] == [], "失败改签的临时认领已全部释放")

        # 3b 认领先落盘 -> 窗口请核销方稍后再验；改签随后成功
        step("3b 确定性次序：改签认领先在窗口落盘（与中心同一请求编号），核销得到“稍后再验”")
        self.create_session("Z1", "P1", 30, "锁定场 P1")
        self.create_session("Z2", "P2", 30, "锁定场 P2")
        self.create_session("Z3", "P3", 30, "锁定场 P3")
        self.create_session("Z2", "P2-NEW", 30, "锁定新场 P2-NEW")
        self.create_session("Z3", "P3-NEW", 30, "锁定新场 P3-NEW")
        self.wait_sessions_synced(["P1", "P2", "P3", "P2-NEW", "P3-NEW"])
        items = [{"zone_id": "Z1", "session_id": "P1"},
                 {"zone_id": "Z2", "session_id": "P2"},
                 {"zone_id": "Z3", "session_id": "P3"}]
        self.book("REQ-BOOK-RACE2", 3, items, "争用B班")
        r = self.wait_request("REQ-BOOK-RACE2", {"ISSUED"})
        tb = r["response"]["ticket"]
        z1_alloc = next(i["alloc_id"] for i in tb["items"] if i["zone_id"] == "Z1")

        st, claim = self.wpost("Z1", "/internal/reschedule/claim", {
            "op_id": "DEMO-PRECLAIM-1", "reschedule_id": "REQ-RS-RACE2",
            "ticket_id": tb["ticket_id"], "session_id": "P1", "alloc_id": z1_alloc})
        self.check(st == 200 and claim.get("ok"), "窗口侧改签认领已先落盘（原子 CAS：无核销、无其他认领）",
                   str(claim)[:200])

        st, wait_ci = self.checkin("Z1", tb["token"], "P1", "CHK-WAIT-LATER")
        self.check(st == 409 and wait_ci.get("code") == "RETRY_LATER" and wait_ci.get("retryable"),
                   "窗口尚不能确认旧票最终效力 → 返回 RETRY_LATER，请稍后再验",
                   f"status={st} code={wait_ci.get('code')}")
        print("    窗口答复原文:", json.dumps(short(wait_ci), ensure_ascii=False))

        new_items = [{"zone_id": "Z1", "session_id": "P1"},
                     {"zone_id": "Z2", "session_id": "P2-NEW"},
                     {"zone_id": "Z3", "session_id": "P3-NEW"}]
        self.reschedule("REQ-RS-RACE2", tb["ticket_id"], new_items)
        rr = self.wait_request("REQ-RS-RACE2", {"SUCCEEDED", "REJECTED"})
        self.check(rr["status"] == "SUCCEEDED", "中心用同一请求编号完成改签（认领调用幂等，不重复锁）",
                   rr.get("reason") or "")
        ntb = rr["response"]["ticket"]
        st, void_ci = self.checkin("Z1", tb["token"], "P1")
        self.check(st == 410 and void_ci.get("code") == "TICKET_VOID",
                   "改签成功后再验旧票 → 明确作废（旧票失效消息/墓碑已在窗口持久化）")
        st, ok1 = self.checkin("Z1", ntb["token"], "P1", "CHK-RACE2-NEW-Z1")
        self.check(st == 200 and not ok1.get("duplicate"), "新票在沿用场 P1 核销成功（认领释放、席位仍在）")
        st, ok2 = self.checkin("Z2", ntb["token"], "P2-NEW", "CHK-RACE2-NEW-Z2")
        self.check(st == 200 and not ok2.get("duplicate"), "新票在新场 P2-NEW 核销成功")

        # 3c 真实并发：两个请求同时打向系统，观察线性化结果
        step("3c 真实并发：屏障同时放行“旧票核销”与“改签”，由窗口原子状态决定胜负")
        self.create_session("Z1", "U1", 40, "并发场 U1")
        self.create_session("Z2", "U2", 40, "并发场 U2")
        self.create_session("Z3", "U3", 40, "并发场 U3")
        self.create_session("Z2", "U2-NEW", 40, "并发新场 U2-NEW")
        self.create_session("Z3", "U3-NEW", 40, "并发新场 U3-NEW")
        self.wait_sessions_synced(["U1", "U2", "U3", "U2-NEW", "U3-NEW"])
        items = [{"zone_id": "Z1", "session_id": "U1"},
                 {"zone_id": "Z2", "session_id": "U2"},
                 {"zone_id": "Z3", "session_id": "U3"}]
        self.book("REQ-BOOK-RACE3", 2, items, "争用C班")
        r = self.wait_request("REQ-BOOK-RACE3", {"ISSUED"})
        tc = r["response"]["ticket"]
        new_items = [{"zone_id": "Z1", "session_id": "U1"},
                     {"zone_id": "Z2", "session_id": "U2-NEW"},
                     {"zone_id": "Z3", "session_id": "U3-NEW"}]

        barrier = threading.Barrier(2)
        outcomes = {}

        def race_checkin():
            barrier.wait()
            time.sleep(0.004)
            outcomes["checkin"] = self.checkin("Z1", tc["token"], "U1", "CHK-CONCURRENT")

        def race_reschedule():
            barrier.wait()
            time.sleep(0.004)
            outcomes["reschedule"] = self.reschedule("REQ-RS-CONCUR", tc["ticket_id"], new_items)

        t1 = threading.Thread(target=race_checkin)
        t2 = threading.Thread(target=race_reschedule)
        t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
        rr = self.wait_request("REQ-RS-CONCUR", {"SUCCEEDED", "REJECTED"}, timeout=20)
        cst, cobj = outcomes.get("checkin", (None, {}))
        print(f"    并发核销返回: HTTP {cst} code={cobj.get('code')} status={cobj.get('status')} "
              f"duplicate={cobj.get('duplicate')}")
        print(f"    并发改签终态: {rr['status']} reason={rr.get('reason')} phase={rr['phase']}")

        if cst == 200 and cobj.get("status") == "CHECKED_IN" and not cobj.get("duplicate"):
            self.check(rr["status"] == "REJECTED" and rr.get("reason") == "OLD_CHECKED_IN",
                       "裁决：核销事务先提交 → 改签失败；窗口已接受的核销永久阻断改签",
                       f"rs={rr['status']}/{rr.get('reason')}")
            self.check(self.cget(f"/tickets/{tc['ticket_id']}")[1]["ticket"]["status"] == "ISSUED",
                       "旧票保持有效，团体可继续其余场次核销")
        else:
            self.check(rr["status"] == "SUCCEEDED",
                       "裁决：改签认领/提交先提交 → 改签成功；并发核销得到稍后再验或旧票作废",
                       f"rs={rr['status']} checkin_http={cst} code={cobj.get('code')}")
            self.check(cst in (409, 410) and cobj.get("code") in ("RETRY_LATER", "TICKET_VOID"),
                       "落败的核销请求拿到确定性答复（可重试或明确作废），而非悬空",
                       f"http={cst} code={cobj.get('code')}")
            ntc = rr["response"]["ticket"]
            st, ci = self.checkin("Z1", ntc["token"], "U1", "CHK-CONCUR-AFTER")
            self.check(st == 200 and ci.get("status") == "CHECKED_IN",
                       "改签成功后新票立刻可在沿用场核销（不依赖中心在线）")

        # settle any abort cleanup and verify global invariants
        deadline = time.time() + 8
        while time.time() < deadline:
            if all(self.reconcile(z)["active_claims"] == [] for z, _ in ZONES):
                break
            time.sleep(0.1)
        for zid, _ in ZONES:
            rec = self.reconcile(zid)
            self.check(rec["violations"] == [] and rec["active_claims"] == [],
                       f"并发争用后窗口 {zid} 台账无越界、无残留锁")

    # ------------------------------------------------------------ scenario 4
    def scenario_4_center_outage_and_recovery(self):
        banner("场景 4：中心中断/重启后接着办；窗口离线营业、独立重启、消息迟达")
        self.set_internal_delay(450)
        print("    [注入] 窗口内部服务调用增加 450ms 延迟，便于在编排中途杀死中心")

        # 4a booking interrupted by SIGKILL, recovered after center restart
        step("4a 订票编排进行到 RESERVING 时 kill -9 中心；调用方只看到断线，凭请求编号重连续办")
        self.create_session("Z1", "C1", 20, "恢复场 C1")
        self.create_session("Z2", "C2", 20, "恢复场 C2")
        self.create_session("Z3", "C3", 20, "恢复场 C3")
        self.wait_sessions_synced(["C1", "C2", "C3"])
        items = [{"zone_id": "Z1", "session_id": "C1"},
                 {"zone_id": "Z2", "session_id": "C2"},
                 {"zone_id": "Z3", "session_id": "C3"}]
        t, box = self.thread_call(
            lambda: self.book("REQ-REC-BOOK1", 5, items, "中断恢复班"))
        phase = self.wait_phase("REQ-REC-BOOK1", {"RESERVING", "CONFIRMING", "CLAIMING"})
        self.check(phase is not None and phase["phase"] in ("RESERVING", "CONFIRMING"),
                   f"中心已持久化订票请求并进入编排（phase={phase and phase['phase']}）")
        self.stack.stop_center()
        t.join(timeout=15)
        call_result = box.get("result") or {}
        st_b, obj_b = call_result if isinstance(call_result, tuple) else (None, {})
        self.check(st_b is None and "_transport_error" in obj_b,
                   "订票调用方收到连接中断（可返回处理中/稍后重试），请求编号 REQ-REC-BOOK1 保留",
                   str(obj_b.get("_transport_error", box.get("error", "")))[:160])

        step("用同一数据目录与端口重启中心：恢复扫描自动续跑（所有窗口调用按 op_id 幂等）")
        self.stack.start_center()
        r = self.wait_request("REQ-REC-BOOK1", {"ISSUED", "REJECTED"}, timeout=45)
        self.check(r["status"] == "ISSUED", "中心重启后订票自动完成并签票", r.get("reason") or "")
        te = r["response"]["ticket"]
        self.te_token = te["token"]
        self.check(len(te["items"]) == 3, "恢复出的团体票仍覆盖 3 个展区")

        st, replay = self.book("REQ-REC-BOOK1", 5, items, "中断恢复班")
        same_t = replay.get("response", {}).get("ticket", {}).get("ticket_id") == te["ticket_id"]
        self.check(st == 200 and same_t, "连接恢复后调用方以同编号重送，查到同一办理结果（同一票号）")
        for zid, sid in [("Z1", "C1"), ("Z2", "C2"), ("Z3", "C3")]:
            a = self.session_account(zid, sid)
            self.check(a["confirmed_group_seats"] == 5 and a["held_group_seats"] == 0,
                       f"窗口 {zid}/{sid} 恰好有一笔 5 人团体占用（崩溃重试未重复占座）",
                       json.dumps({k: a[k] for k in ('occupied', 'held_group_seats', 'confirmed_group_seats')}, ensure_ascii=False))

        # 4b center down: windows keep selling + offline check-in; window restart
        step("4b 再次停机中心：窗口凭本地持久状态继续卖普通票，并凭签名新票办理团体核销")
        self.stack.stop_center()
        st, o = self.ordinary("Z2", "ORD-REC-1", "C2", 2)
        self.check(st == 200, "中心不可用期间，Z2/C2 普通票售出 2 张（本地容量台账即时提交）", str(o)[:160])
        st, ov = self.ordinary("Z2", "ORD-REC-OVER", "C2", 14)
        self.check(st == 409 and ov.get("code") == "SESSION_FULL",
                   "容量判定包含团体占用与在途预留：20 容量中已占 7，卖 14 会越界被拒",
                   f"occupied={ov.get('occupied')} capacity={ov.get('capacity')}")
        st, o2 = self.ordinary("Z2", "ORD-REC-2", "C2", 13)
        self.check(st == 200, "改卖 13 张成功：C2 达到 20/20（5 团体 + 15 普通）")
        st, o3 = self.ordinary("Z2", "ORD-REC-3", "C2", 1)
        self.check(st == 409, "满员后普通票继续被拒")

        st, ci = self.checkin("Z1", self.te_token, "C1", "CHK-REC-W1")
        self.check(st == 200 and ci.get("status") == "CHECKED_IN" and ci.get("token_verified"),
                   "中心离线：Z1 用 HMAC 签名令牌 + 本地占用记录完成整团核销（无需中心）", str(ci)[:200])
        st, cidup = self.checkin("Z1", self.te_token, "C1", "CHK-REC-W1")
        self.check(st == 200 and cidup.get("duplicate"), "离线重复核销仍只返回原结果")

        step("重启窗口 Z3（独立停机/重启，数据目录不变）：持久状态应保留")
        self.stack.stop_window("Z3")
        self.stack.start_window("Z3")
        st, sess = self.wget("Z3", "/window/sessions/C3")
        self.check(st == 200 and sess["session"]["capacity"] == 20,
                   "Z3 窗口重启后场次 C3 仍在（各自保管持久状态）")
        st, ci3 = self.checkin("Z3", self.te_token, "C3", "CHK-REC-W3")
        self.check(st == 200 and ci3.get("status") == "CHECKED_IN" and ci3.get("group_size") == 5,
                   "Z3 重启后凭新票完成 C3 核销（占用记录与核销记录均持久化）", str(ci3)[:200])

        step("重启中心：窗口 outbox 中持久化的核销事件（含中心停机期间产生的）最终送达")
        self.stack.start_center()
        deadline = time.time() + 15
        events = []
        while time.time() < deadline:
            st, tv = self.cget(f"/tickets/{te['ticket_id']}")
            events = tv.get("checkin_events", []) if st == 200 else []
            if len(events) >= 2:
                break
            time.sleep(0.5)
        got_sessions = sorted(e["session_id"] for e in events)
        self.check(got_sessions == ["C1", "C3"],
                   f"迟到的核销消息送达中心且按场次去重：{got_sessions}")
        st, replay_ci = self.checkin("Z1", self.te_token, "C1", "CHK-REC-W1")
        self.check(st == 200 and replay_ci.get("checkin_id") == ci["checkin_id"],
                   "迟到/重复消息不能改变已确定的核销结果或再次增减席位")
        for zid, _ in ZONES:
            rec = self.reconcile(zid)
            self.check(rec["violations"] == [], f"中断恢复后窗口 {zid} 容量台账无越界")

        # 4c reschedule interrupted mid-orchestration and recovered
        step("4c 改签编排中途杀死中心：重启后同一请求编号把改签办完（含临时席位清理/提交）")
        self.create_session("Z1", "D1", 20, "改签恢复场 D1")
        self.create_session("Z2", "D2", 20, "改签恢复场 D2")
        self.create_session("Z3", "D3", 20, "改签恢复场 D3")
        self.create_session("Z2", "D2-NEW", 20, "改签恢复新场 D2-NEW")
        self.create_session("Z3", "D3-NEW", 20, "改签恢复新场 D3-NEW")
        self.wait_sessions_synced(["D1", "D2", "D3", "D2-NEW", "D3-NEW"])
        items = [{"zone_id": "Z1", "session_id": "D1"},
                 {"zone_id": "Z2", "session_id": "D2"},
                 {"zone_id": "Z3", "session_id": "D3"}]
        self.book("REQ-REC-BOOK2", 3, items, "改签中断班")
        rb = self.wait_request("REQ-REC-BOOK2", {"ISSUED"}, timeout=30)
        tf = rb["response"]["ticket"]
        self.tf_token = tf["token"]

        new_items = [{"zone_id": "Z1", "session_id": "D1"},
                     {"zone_id": "Z2", "session_id": "D2-NEW"},
                     {"zone_id": "Z3", "session_id": "D3-NEW"}]
        t2, box2 = self.thread_call(lambda: self.reschedule("REQ-REC-RS1", tf["ticket_id"], new_items))
        phase = self.wait_phase("REQ-REC-RS1", {"CLAIMING", "RESERVE_NEW", "COMMITTING"})
        self.check(phase is not None and phase["phase"] in ("CLAIMING", "RESERVE_NEW", "COMMITTING"),
                   f"改签已进入多窗口编排（phase={phase and phase['phase']}）")
        self.stack.stop_center()
        t2.join(timeout=15)
        cr = box2.get("result") or ()
        st_r, obj_r = cr if isinstance(cr, tuple) else (None, {})
        self.check(st_r is None, "改签调用同样收到断线，请求编号 REQ-REC-RS1 保留")

        self.stack.start_center()
        rr = self.wait_request("REQ-REC-RS1", {"SUCCEEDED", "REJECTED"}, timeout=50)
        self.check(rr["status"] == "SUCCEEDED", "中心重启后改签续办成功（认领/预留/提交均幂等重放）",
                   rr.get("reason") or "")
        ntf = rr["response"]["ticket"]

        step("再次停机中心：改签新票的占用在签出前已落窗口，凭签名新票离线核销")
        self.stack.stop_center()
        st, k1 = self.checkin("Z1", ntf["token"], "D1", "CHK-REC-RS-Z1")
        self.check(st == 200 and k1.get("status") == "CHECKED_IN" and k1.get("token_verified"),
                   "中心离线：改签新票在沿用场 D1 核销成功（HMAC 验真 + 本地 allocation）", str(k1)[:200])
        st, k2 = self.checkin("Z2", ntf["token"], "D2-NEW", "CHK-REC-RS-Z2")
        self.check(st == 200 and k2.get("status") == "CHECKED_IN",
                   "中心离线：改签新票在新场 D2-NEW 核销成功（不依赖中心后续消息）")
        st, k1d = self.checkin("Z1", ntf["token"], "D1", "CHK-REC-RS-Z1")
        self.check(st == 200 and k1d.get("duplicate") and k1d.get("checkin_id") == k1.get("checkin_id"),
                   "离线重复核销仍只取回原结果")

        d1 = self.session_account("Z1", "D1")
        d2 = self.session_account("Z2", "D2")
        d3 = self.session_account("Z3", "D3")
        d2n = self.session_account("Z2", "D2-NEW")
        d3n = self.session_account("Z3", "D3-NEW")
        self.check(d1["confirmed_group_seats"] == 3 and d1["occupied"] == 3,
                   "沿用场 D1 保留同一批 3 席", json.dumps(d1, ensure_ascii=False))
        self.check(d2["occupied"] == 0 and d3["occupied"] == 0,
                   "旧变更场 D2/D3 的临时占用在新票确定后释放回库存")
        self.check(d2n["confirmed_group_seats"] == 3 and d3n["confirmed_group_seats"] == 3,
                   "新场 D2-NEW/D3-NEW 各有一笔 3 人确认占用（无重复）")
        for zid, _ in ZONES:
            rec = self.reconcile(zid)
            self.check(rec["violations"] == [] and rec["active_claims"] == [],
                       f"改签中断恢复后窗口 {zid} 无越界、无残留在途锁/临时席位")
        self.set_internal_delay(0)
        print("    [注入] 窗口内部延迟已复位为 0")
        self.stack.start_center()
        step("中心重新拉起；离线期间窗口 outbox 中的核销事件随后续送达（不改变结果）")
        deadline = time.time() + 12
        rs_events = []
        while time.time() < deadline:
            st, tv = self.cget(f"/tickets/{ntf['ticket_id']}")
            rs_events = tv.get("checkin_events", []) if st == 200 else []
            if len(rs_events) >= 2:
                break
            time.sleep(0.5)
        rs_sessions = sorted(e["session_id"] for e in rs_events)
        self.check(rs_sessions == ["D1", "D2-NEW"],
                   f"改签离线核销的持久 outbox 事件在中心重启后送达并按场次去重：{rs_sessions}")

    # --------------------------------------------------------------- summary
    def summary(self):
        banner("示例结论：本后端如何满足题目中的关键保证")
        passed = sum(1 for ok, _ in self.checks if ok)
        total = len(self.checks)
        for ok, label in self.checks:
            print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
        print("\n  关键机制对照：")
        print("  - 容量共享：窗口台账 = 普通票 + HELD/CONFIRMED 团体占用；在途 HELD 预留")
        print("    对普通售票同样不可售（场景1/4 实测满员拒绝）。")
        print("  - 改签裁决：旧票每场在所属窗口有一条原子认领/核销 CAS；核销先落盘则")
        print("    改签 OLD_CHECKED_IN 失败；认领先落盘则核销得 RETRY_LATER，改签可成（场景3）。")
        print("  - 满场保留：不变场次不释放不重占，直接把同一 allocation 改挂新票，")
        print("    满场也保留（场景2 S1=12/12）。")
        print("  - 失败回滚：新场满员或认领失败时释放全部新预留与认领，终态 REJECTED，")
        print("    旧票与核销记录不变，席位最终回到可售库存（tests/test_flow.py 覆盖）。")
        print("  - 断线幂等：请求编号 + 内容哈希；窗口 op_id 幂等命令表；中心持久化")
        print("    阶段机 + 恢复扫描；同编号同内容恒得同一结果，换内容 409。")
        print("  - 中断续办：中心/窗口各自 state.json 原子持久化，可分别 kill/重启；")
        print("    新票为 HMAC 签名令牌且占用在签出前已落窗口，中心离线仍可核销；")
        print("    中心→窗口消息走持久 outbox，迟达不改变已确定结果。")
        print(f"\n  校验合计：{passed}/{total} 通过")
        if passed == total:
            print("  🎉 全部端到端示例校验通过。")
        else:
            print(f"  ⚠️  {total - passed} 项校验失败，请查看上方 ❌ 与 runtime/logs。")
        return passed == total


def main():
    demo = Demo()
    exit_code = 0
    try:
        demo.run()
        if not demo.summary():
            exit_code = 1
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"\n[DEMO ERROR] {exc}")
        exit_code = 2
    finally:
        demo.stack.shutdown_all()
        print("\n[清理] 已停止本示例启动的全部进程；持久状态保留在", RUNTIME)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
