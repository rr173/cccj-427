#!/usr/bin/env python3
"""现金交班 · 财务调用示例（可运行的端到端演练）。

一条命令跑通题目指定的财务流程（自动拉起/清理 中心 + 一个现金窗口子进程，
状态持久化在 runtime-cash/ 下，凭单与结算单 JSON 也会落盘供财务查看）：

    python3 examples/cash_shift_demo.py

剧情与题目示例一一对应：
  1. 中心离线（kill -9 中心）期间，窗口照常开班、收现金、交第一个班，
     拿到固定交班凭单 V1；期间还演示同请求号幂等/换内容拒绝、
     无金额普通票照常占座但不进现金账。
  2. 窗口自身 kill -9 重启：原凭单与交易回执仍可查回。
  3. 开第二个班；在新班里按票号部分退第一张旧票的 1/3（退款记到新班，
     按原实收单价），演示累计退票上限、失败不动账/席、退款幂等与冲突；
     再卖一笔现金票后交第二个班，实点比应交少 20 分（差额如实保留）。
  4. 中心恢复后，财务先把「后班凭单 V2」交给中心：seq1 缺交、seq2 待核。
  5. 财务登记结算单 ST-... 覆盖该窗口第 1、2 班 → PENDING。
  6. 再补交「前班凭单 V1」→ 中心从首个班起连续核对通过（退款追到 V1
     原票、累计退票 1≤3）→ 结算单自动签发，逐窗列出应交/实点/差额/凭单。
  7. 重复凭单只认一份、冲突内容 409；同编号改清单 409；已结算班次不能
     再进另一张结算单；中心 kill -9 重启后结算单与凭单结果不变。

金额全程整数分；输出同时给出元（仅展示换算，记账不使用浮点）。
仅使用 Python 标准库；不连接支付系统。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

from museum.cash import yuan  # noqa: E402
from museum.common import EndpointUnreachable, http_json  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

RUNTIME = PROJECT / "runtime-cash"
LOGDIR = RUNTIME / "logs"
SECRET = "cash-finance-demo-secret"

WINDOW_ID = "W-CASH"
ZONE_ID = "Z-CASH"
ZONE_NAME = "现金售票演示厅"
SESSION_ID = "CASH-DAY-1"
SETTLEMENT_ID = "ST-FIN-20261204-001"


# --------------------------------------------------------------------------
# 输出与断言
# --------------------------------------------------------------------------

def banner(title: str) -> None:
    print("\n" + "=" * 82)
    print(title)
    print("=" * 82)


def step(msg: str) -> None:
    print(f"\n  ▸ {msg}")


def show(label: str, obj) -> None:
    print(f"    {label}:")
    print("    " + json.dumps(obj, ensure_ascii=False, indent=2).replace("\n", "\n    "))


class Reporter:
    def __init__(self):
        self.checks: list[tuple[bool, str]] = []

    def check(self, cond: bool, label: str, detail: str = "") -> bool:
        self.checks.append((bool(cond), label))
        mark = "✅" if cond else "❌"
        print(f"    {mark} {label}" + (f"  —— {detail}" if detail and not cond else ""))
        if not cond and detail:
            print(f"       detail: {str(detail)[:400]}")
        return bool(cond)

    def summary(self) -> bool:
        passed = sum(1 for ok, _ in self.checks if ok)
        total = len(self.checks)
        banner("财务演练结论")
        for ok, label in self.checks:
            print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
        print(f"\n  校验合计：{passed}/{total} 通过")
        return passed == total


# --------------------------------------------------------------------------
# 进程监督（与 examples/demo.py 同一套做法）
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


class Proc:
    def __init__(self, name: str, cmd: list[str], log_path: Path):
        self.name = name
        self.logf = open(log_path, "ab")
        self.proc = subprocess.Popen(
            cmd, cwd=str(PROJECT),
            env={**os.environ, "PYTHONPATH": str(PROJECT), "PYTHONIOENCODING": "utf-8"},
            stdout=self.logf, stderr=subprocess.STDOUT, start_new_session=True)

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


def wait_health(url: str, timeout: float = 25.0) -> bool:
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


class CashStack:
    def __init__(self, rep: Reporter):
        self.rep = rep
        if RUNTIME.exists():
            shutil.rmtree(RUNTIME)
        LOGDIR.mkdir(parents=True, exist_ok=True)
        self.center_port = pick_port(18090)
        self.window_port = pick_port(18190)
        self.center_proc: Proc | None = None
        self.window_proc: Proc | None = None
        self.procs: list[Proc] = []

    @property
    def center_url(self) -> str:
        return f"http://127.0.0.1:{self.center_port}"

    @property
    def window_url(self) -> str:
        return f"http://127.0.0.1:{self.window_port}"

    def start_center(self) -> None:
        data = RUNTIME / "center"
        data.mkdir(parents=True, exist_ok=True)
        p = Proc("center", [
            sys.executable, "-u", "-m", "museum.center_server",
            "--data-dir", str(data), "--host", "127.0.0.1",
            "--port", str(self.center_port), "--secret", SECRET],
            LOGDIR / "center.log")
        self.center_proc = p
        self.procs.append(p)
        if not wait_health(self.center_url):
            raise RuntimeError("center failed to start; see runtime-cash/logs/center.log")
        print(f"    [进程] 中心已启动 pid={p.proc.pid} @ {self.center_url}")

    def stop_center(self) -> None:
        assert self.center_proc is not None
        print(f"    [进程] kill -9 中心 pid={self.center_proc.proc.pid}（模拟中心离线）")
        self.center_proc.kill()

    def start_window(self) -> None:
        data = RUNTIME / WINDOW_ID
        data.mkdir(parents=True, exist_ok=True)
        p = Proc("window-cash", [
            sys.executable, "-u", "-m", "museum.window_server",
            "--data-dir", str(data), "--window-id", WINDOW_ID, "--zone", ZONE_ID,
            "--host", "127.0.0.1", "--port", str(self.window_port),
            "--center-url", self.center_url, "--secret", SECRET],
            LOGDIR / "window-cash.log")
        self.window_proc = p
        self.procs.append(p)
        if not wait_health(self.window_url):
            raise RuntimeError("window failed to start; see runtime-cash/logs/window-cash.log")
        print(f"    [进程] 现金窗口已启动 pid={p.proc.pid} @ {self.window_url} "
              f"（数据 runtime-cash/{WINDOW_ID}）")

    def stop_window(self) -> None:
        assert self.window_proc is not None
        print(f"    [进程] kill -9 窗口 pid={self.window_proc.proc.pid}（模拟窗口重启）")
        self.window_proc.kill()

    def shutdown_all(self) -> None:
        for p in reversed(self.procs):
            try:
                p.kill()
            except Exception:
                pass


# --------------------------------------------------------------------------
# HTTP 便捷封装
# --------------------------------------------------------------------------

class Client:
    def __init__(self, stack: CashStack, rep: Reporter):
        self.stack = stack
        self.rep = rep

    def call(self, url: str, path: str, body=None, method: str = "POST"):
        try:
            st, obj = http_json(method, url.rstrip("/") + path, body=body, timeout=15)
            return st, obj
        except EndpointUnreachable as exc:
            return None, {"_transport_error": str(exc)}

    def cpost(self, path, body):
        return self.call(self.stack.center_url, path, body)

    def cget(self, path):
        return self.call(self.stack.center_url, path, None, "GET")

    def wpost(self, path, body):
        return self.call(self.stack.window_url, path, body)

    def wget(self, path):
        return self.call(self.stack.window_url, path, None, "GET")

    def wait_center(self, timeout=25.0):
        return wait_health(self.stack.center_url, timeout)

    def wait_window(self, timeout=25.0):
        return wait_health(self.stack.window_url, timeout)

    def wait_center_windows(self, count=1, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st, obj = self.cget("/windows")
            if st == 200 and len(obj.get("windows", [])) >= count:
                return True
            time.sleep(0.3)
        return False

    def wait_center_session(self, sid, timeout=15.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st, obj = self.cget("/sessions")
            if st == 200 and any(s["session_id"] == sid for s in obj.get("sessions", [])):
                return True
            time.sleep(0.3)
        return False


def dump_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def run() -> bool:
    rep = Reporter()
    stack = CashStack(rep)
    cli = Client(stack, rep)

    banner("博物馆售票后端 · 现金交班与馆级结算 · 财务调用示例")
    print(f"  中心入口 : {stack.center_url}   数据 runtime-cash/center")
    print(f"  现金窗口 : {stack.window_url}   窗口 {WINDOW_ID} / 展区 {ZONE_ID}({ZONE_NAME})")
    print("  金额单位 : 整数分（CNY-CENT）；演示换算用 yuan() 整数除法，记账无浮点")

    v1: dict | None = None
    v2: dict | None = None
    settlement_doc: dict | None = None

    try:
        # ------------------------------------------------------------ 准备
        banner("准备：中心登记展区、启动现金窗口、开设场次（容量 30）")
        stack.start_center()
        st, obj = cli.cpost("/admin/zones", {"zone_id": ZONE_ID, "name": ZONE_NAME})
        rep.check(st == 200 and obj.get("ok"), "中心登记现金展区", str(obj)[:200])
        stack.start_window()
        rep.check(cli.wait_center_windows(), "窗口向中心注册服务入口")
        st, obj = cli.wpost("/window/sessions",
                            {"session_id": SESSION_ID, "capacity": 30,
                             "title": "现金厅·当日场", "start_at": "2026-12-04T09:30:00"})
        rep.check(st == 200 and obj.get("session", {}).get("capacity") == 30,
                  "窗口开设现金售票场次 CASH-DAY-1，容量 30（与普通票/团体共用）",
                  str(obj)[:200])
        rep.check(cli.wait_center_session(SESSION_ID), "场次已同步中心索引")

        # ------------------------------------------- 阶段 1：中心离线交第一班
        banner("阶段 1：中心离线 —— 窗口收现金、幂等售票、交第一个班（凭单 V1）")
        stack.stop_center()
        step("中心已 kill -9（断网等价）；所有现金操作只打窗口，本地持久化即时提交")

        st, sh1 = cli.wpost("/cash/shifts/open",
                            {"request_id": "FIN-OPEN-1", "operator": "出纳·林晓"})
        rep.check(st == 200 and sh1["shift"]["seq"] == 1
                  and sh1["shift"]["state"] == "OPEN",
                  "按顺序开出第 1 个现金班次", str(sh1)[:200])
        sid1 = sh1["shift"]["shift_id"]

        step("现金售票 A：3 张 × 5000 分（¥50.00）= 15000 分，请求号 FIN-S1-A")
        st, sale_a = cli.wpost("/cash/sales", {
            "request_id": "FIN-S1-A", "shift_id": sid1, "session_id": SESSION_ID,
            "qty": 3, "unit_price_cents": 5000, "buyer": "散客·王女士"})
        rep.check(st == 200 and sale_a["amount_cents"] == 15000
                  and sale_a["unit_price_cents"] == 5000,
                  f"现金票 A 售出 {sale_a.get('ticket_id')}，实收 {yuan(15000)}",
                  str(sale_a)[:300])
        tid_a = sale_a["ticket_id"]

        step("现金售票 B：2 张 × 3000 分（¥30.00）= 6000 分，请求号 FIN-S1-B")
        st, sale_b = cli.wpost("/cash/sales", {
            "request_id": "FIN-S1-B", "shift_id": sid1, "session_id": SESSION_ID,
            "qty": 2, "unit_price_cents": 3000, "buyer": "散客·李先生"})
        rep.check(st == 200 and sale_b["amount_cents"] == 6000,
                  f"现金票 B 售出 {sale_b.get('ticket_id')}，实收 {yuan(6000)}",
                  str(sale_b)[:200])
        tid_b = sale_b["ticket_id"]

        step("同时有一笔【无金额普通票】5 张（旧接口）：照常占座，但不进现金账")
        st, plain = cli.wpost("/window/ordinary-tickets", {
            "request_id": "FIN-PLAIN-1", "session_id": SESSION_ID,
            "qty": 5, "buyer": "普通散客"})
        rep.check(st == 200, "无金额普通票 5 张售出并占用容量", str(plain)[:200])
        tid_plain = plain["ticket"]["ticket_id"]

        st, rec = cli.wget("/admin/reconcile")
        sess_acct = next(x for x in rec["sessions"] if x["session_id"] == SESSION_ID)
        rep.check(sess_acct["occupied"] == 10 and sess_acct["cash_seats"] == 5
                  and sess_acct["ordinary_seats"] == 10,
                  "容量台账：现金 5 席（3+2）+ 无金额普通 5 席 = 10/30；"
                  "现金账只含 5 张现金票",
                  json.dumps(sess_acct, ensure_ascii=False))

        step("同请求号 FIN-S1-A 重送同一内容 → 取回原回执（同票号、不重新记账）")
        st, replay = cli.wpost("/cash/sales", {
            "request_id": "FIN-S1-A", "shift_id": sid1, "session_id": SESSION_ID,
            "qty": 3, "unit_price_cents": 5000, "buyer": "散客·王女士"})
        rep.check(st == 200 and replay.get("duplicate")
                  and replay["ticket_id"] == tid_a,
                  "同号同内容重放返回原回执", f"{st} {str(replay)[:200]}")

        step("同请求号 FIN-S1-A 改张数（3→4）→ 409 内容冲突，拒绝")
        st, conflict = cli.wpost("/cash/sales", {
            "request_id": "FIN-S1-A", "shift_id": sid1, "session_id": SESSION_ID,
            "qty": 4, "unit_price_cents": 5000, "buyer": "散客·王女士"})
        rep.check(st == 409 and conflict.get("code") == "IDEMPOTENCY_CONTENT_MISMATCH",
                  "换内容的同编号请求被拒绝", f"{st} {conflict.get('code')}")

        step("交班：提交实点交款净额 21000 分（与应交一致），取得固定凭单 V1")
        st, close1 = cli.wpost(f"/cash/shifts/{sid1}/close", {
            "request_id": "FIN-CLOSE-1", "counted_net_cents": 21000})
        rep.check(st == 200 and not close1.get("duplicate"), "第一班交班成功")
        v1 = close1["voucher"]
        show("交班凭单 V1（固定）", {
            "voucher_id": v1["voucher_id"], "window_id": v1["window_id"],
            "shift_seq": v1["shift_seq"], "operator": v1["operator"],
            "entries": [{k: e[k] for k in ("entry_id", "kind", "request_id",
                                           "ticket_id", "qty", "unit_price_cents",
                                           "amount_cents")} for e in v1["entries"]],
            "expected_net_cents": v1["expected_net_cents"],
            "counted_net_cents": v1["counted_net_cents"],
            "difference_cents": v1["difference_cents"],
            "voucher_hash": v1["voucher_hash"],
        })
        rep.check(v1["voucher_id"] == f"VCH-{WINDOW_ID}-0001"
                  and v1["expected_net_cents"] == 21000
                  and v1["counted_net_cents"] == 21000
                  and v1["difference_cents"] == 0
                  and len(v1["entries"]) == 2,
                  "V1 逐笔仅含 2 笔现金售票（普通票不入账），应交=实点=21000 分",
                  json.dumps(v1["summary"], ensure_ascii=False))
        dump_json(RUNTIME / "voucher-seq1.json", v1)

        # ------------------------------------------- 阶段 2：窗口重启可查回
        banner("阶段 2：窗口 kill -9 并用同一数据目录重启 —— 原凭单/回执仍在")
        stack.stop_window()
        stack.start_window()
        rep.check(cli.wait_window(), "窗口重启后健康")
        st, vgot = cli.wget(f"/cash/vouchers/{v1['voucher_id']}")
        rep.check(st == 200 and vgot["voucher"]["voucher_hash"] == v1["voucher_hash"]
                  and vgot["voucher"]["expected_net_cents"] == 21000,
                  "重启后查回原凭单 V1（哈希一致、金额不变）", f"{st}")
        st, rgot = cli.wget("/cash/receipts/FIN-S1-A")
        rep.check(st == 200 and rgot["receipt"]["ticket_id"] == tid_a
                  and rgot["receipt"]["amount_cents"] == 15000,
                  "重启后查回现金交易回执 FIN-S1-A（原票号/金额）", f"{st}")
        st, shifts = cli.wget("/cash/shifts")
        rep.check(shifts["next_seq"] == 1 and shifts["shifts"][0]["state"] == "CLOSED"
                  and shifts["current_shift"] is None,
                  "重启后班次序号与 CLOSED 状态保留，当前无开班")

        # ----------------------------- 阶段 3：第二班退旧票（退款记新班）
        banner("阶段 3：开第二个班；部分退第一班旧票 1/3，退款记入新班；再售新票")
        st, sh2 = cli.wpost("/cash/shifts/open",
                            {"request_id": "FIN-OPEN-2", "operator": "出纳·林晓"})
        rep.check(st == 200 and sh2["shift"]["seq"] == 2 and sh2["shift"]["state"] == "OPEN",
                  "按顺序开出第 2 个现金班次", str(sh2)[:200])
        sid2 = sh2["shift"]["shift_id"]

        step(f"在第 2 班对第一班现金票 A（{tid_a}，原售 3 张 @5000）按票号退 1 张")
        st, rf1 = cli.wpost("/cash/refunds", {
            "request_id": "FIN-R2-A1", "shift_id": sid2,
            "ticket_id": tid_a, "qty": 1, "reason": "散客临时无法观展，退 1 张"})
        rep.check(st == 200, "部分退票受理", str(rf1)[:300])
        rep.check(rf1["amount_cents"] == -5000
                  and rf1["unit_price_cents"] == 5000
                  and rf1["handling_shift_id"] == sid2
                  and rf1["original_shift_id"] == sid1
                  and rf1["cumulative_refunded_qty"] == 1
                  and rf1["remaining_qty"] == 2,
                  f"退款按原单价 {yuan(5000)} 支出并记入【第 2 班】；"
                  f"累计退 1/3，余 2 张；可追到原班 {sid1}",
                  json.dumps({k: rf1.get(k) for k in
                              ("amount_cents", "handling_shift_id",
                               "original_shift_id", "cumulative_refunded_qty")},
                             ensure_ascii=False))

        st, rec = cli.wget("/admin/reconcile")
        acct = next(x for x in rec["sessions"] if x["session_id"] == SESSION_ID)
        # 原占用 10；退票释放 1 -> 9
        rep.check(acct["occupied"] == 9 and acct["refunded_seats"] == 1,
                  "成功退票立即释放 1 个席位（台账 10 → 9）",
                  json.dumps({k: acct[k] for k in ("occupied", "refunded_seats",
                                                   "cash_seats")}, ensure_ascii=False))

        step("超量退票：对同票申请退 3 张（仅剩 2 张）→ 409，席位/现金不动")
        st, over = cli.wpost("/cash/refunds", {
            "request_id": "FIN-R2-OVER", "shift_id": sid2,
            "ticket_id": tid_a, "qty": 3})
        rep.check(st == 409 and over.get("code") == "REFUND_QTY_EXCEEDED"
                  and over.get("remaining") == 2,
                  "累计退票不得超过原售张数（含本次后 4>3）", str(over)[:250])
        st, rec = cli.wget("/admin/reconcile")
        acct = next(x for x in rec["sessions"] if x["session_id"] == SESSION_ID)
        rep.check(acct["occupied"] == 9 and acct["refunded_seats"] == 1,
                  "失败退票未增减席位、未记账")

        step("退票请求号重送同内容 → 原退款回执；改张数 → 409")
        st, rf_rep = cli.wpost("/cash/refunds", {
            "request_id": "FIN-R2-A1", "shift_id": sid2,
            "ticket_id": tid_a, "qty": 1, "reason": "散客临时无法观展，退 1 张"})
        rep.check(st == 200 and rf_rep.get("duplicate")
                  and rf_rep["refund_id"] == rf1["refund_id"],
                  "退票同号同内容取回原回执（不重复退款）")
        st, rf_conf = cli.wpost("/cash/refunds", {
            "request_id": "FIN-R2-A1", "shift_id": sid2,
            "ticket_id": tid_a, "qty": 2})
        rep.check(st == 409 and rf_conf.get("code") == "IDEMPOTENCY_CONTENT_MISMATCH",
                  "退票同号换内容被拒绝")

        step("对无金额普通票办理现金退款 → 409 NOT_CASH_TICKET（不纳入现金账）")
        st, plain_rf = cli.wpost("/cash/refunds", {
            "request_id": "FIN-R2-PLAIN", "shift_id": sid2,
            "ticket_id": tid_plain, "qty": 1})
        rep.check(st == 409 and plain_rf.get("code") == "NOT_CASH_TICKET",
                  "无金额普通票不能走现金退款")

        step("第二班再卖现金票 C：2 张 × 4000 分（¥40.00）= 8000 分")
        st, sale_c = cli.wpost("/cash/sales", {
            "request_id": "FIN-S2-C", "shift_id": sid2, "session_id": SESSION_ID,
            "qty": 2, "unit_price_cents": 4000, "buyer": "散客·赵女士"})
        rep.check(st == 200 and sale_c["amount_cents"] == 8000,
                  f"第二班现金票 C 售出 {sale_c.get('ticket_id')}，实收 {yuan(8000)}")

        st, rec = cli.wget("/admin/reconcile")
        acct = next(x for x in rec["sessions"] if x["session_id"] == SESSION_ID)
        # 现金活跃：A 剩 2 + B 2 + C 2 = 6；普通 5；合计 11
        rep.check(acct["occupied"] == 11 and acct["cash_seats"] == 6,
                  "班次结束前台账 11/30（现金活跃 6 + 普通 5，已退 1 席释放）",
                  json.dumps({k: acct[k] for k in ("occupied", "cash_seats",
                                                   "refunded_seats", "ordinary_seats")},
                             ensure_ascii=False))

        step("交第二班：应交 = +8000（新售）-5000（退旧票）= 3000 分；"
             "实点 2980 分（短款 20 分），差额 -20 如实列入凭单")
        st, close2 = cli.wpost(f"/cash/shifts/{sid2}/close", {
            "request_id": "FIN-CLOSE-2", "counted_net_cents": 2980})
        rep.check(st == 200, "第二班交班成功")
        v2 = close2["voucher"]
        show("交班凭单 V2（含追到原票的退款）", {
            "voucher_id": v2["voucher_id"], "shift_seq": v2["shift_seq"],
            "entries": [{k: e.get(k) for k in ("entry_id", "kind", "request_id",
                                               "ticket_id", "original_ticket_id",
                                               "original_shift_id", "qty",
                                               "unit_price_cents", "amount_cents")}
                        for e in v2["entries"]],
            "summary": v2["summary"],
            "expected_net_cents": v2["expected_net_cents"],
            "counted_net_cents": v2["counted_net_cents"],
            "difference_cents": v2["difference_cents"],
        })
        rep.check(v2["voucher_id"] == f"VCH-{WINDOW_ID}-0002"
                  and v2["expected_net_cents"] == 3000
                  and v2["counted_net_cents"] == 2980
                  and v2["difference_cents"] == -20
                  and len(v2["entries"]) == 2,
                  "V2 应交 3000 / 实点 2980 / 差额 -20；退款分录带 original_ticket_id="
                  f"{tid_a} 与原班 {sid1}",
                  json.dumps(v2["summary"], ensure_ascii=False))
        refund_entry = next(e for e in v2["entries"] if e["kind"] == "REFUND")
        rep.check(refund_entry["original_ticket_id"] == tid_a
                  and refund_entry["original_shift_id"] == sid1
                  and refund_entry["unit_price_cents"] == 5000,
                  "V2 退款逐笔可追到 V1 的原售票与原实收单价")
        dump_json(RUNTIME / "voucher-seq2.json", v2)

        # ----------------------------- 阶段 4：中心恢复，后班凭单先交
        banner("阶段 4：中心恢复；财务先交【后班凭单 V2】—— 缺交/待核查询")
        stack.start_center()
        rep.check(cli.wait_center(), "中心重启健康（同一数据目录）")
        rep.check(cli.wait_center_windows(), "窗口重新与中心建立服务入口")

        step("把 V2（第 2 班凭单）先送给中心服务入口 POST /cash/vouchers")
        st, acc2 = cli.cpost("/cash/vouchers", v2)
        rep.check(st == 200 and not acc2.get("duplicate"),
                  "中心接收 V2（可迟到/乱序）", str(acc2)[:300])
        rep.check(acc2.get("verify_state") == "BLOCKED"
                  and acc2.get("chain_verified_prefix") == 0,
                  "V2 虽逐笔自洽，但退款原票在第 1 班凭单中尚未到 → 待核(BLOCKED)")

        st, status = cli.cpost("/cash/shift-status", {"shifts": [
            {"window_id": WINDOW_ID, "shift_seq": 1},
            {"window_id": WINDOW_ID, "shift_seq": 2}]})
        rep.check(st == 200, "查询班次状态成功")
        by_seq = {x["shift_seq"]: x for x in status["shifts"]}
        show("财务班次状态查询（缺交 / 待核 / 已核）", status["shifts"])
        rep.check(by_seq[1]["status"] == "MISSING" and by_seq[1]["status_label"] == "缺交",
                  "第 1 班：缺交（V1 未送）")
        rep.check(by_seq[2]["status"] == "PENDING" and by_seq[2]["status_label"] == "待核"
                  and by_seq[2]["verify_state"] == "BLOCKED",
                  "第 2 班：待核（证据链未连续）")

        step(f"财务指定结算单编号 {SETTLEMENT_ID} 与本次应交的两班 [seq1, seq2]")
        st, reg = cli.cpost("/cash/settlements", {
            "settlement_id": SETTLEMENT_ID,
            "shifts": [{"window_id": WINDOW_ID, "shift_seq": 1},
                       {"window_id": WINDOW_ID, "shift_seq": 2}]})
        rep.check(st == 200 and reg["settlement"]["status"] == "PENDING",
                  "结算单已登记但暂不能签发（凭证不齐）",
                  json.dumps(reg["settlement"].get("blockers"), ensure_ascii=False))
        st, got = cli.cget(f"/cash/settlements/{SETTLEMENT_ID}")
        rep.check(got["settlement"]["status"] == "PENDING", "按编号重取：PENDING")

        step("V2 重复重送 → 只认一份；篡改 V2 实点金额同号再送 → 409 冲突不覆盖")
        st, dup_v2 = cli.cpost("/cash/vouchers", v2)
        rep.check(st == 200 and dup_v2.get("duplicate"), "相同凭单重送返回重复确认（仅一份）")
        tampered = dict(v2)
        tampered["counted_net_cents"] = 12345
        st, conflict_v = cli.cpost("/cash/vouchers", tampered)
        rep.check(st == 409 and conflict_v.get("code") == "VOUCHER_CONTENT_CONFLICT",
                  "冲突内容不能覆盖先前凭单", f"{st} {conflict_v.get('code')}")
        st, v2view = cli.cget(f"/cash/vouchers/{v2['voucher_id']}")
        rep.check(v2view["document"]["counted_net_cents"] == 2980,
                  "中心保存的 V2 仍是原固定内容（实点 2980）")

        # ----------------------------- 阶段 5：补齐 V1 -> 结算单签发
        banner("阶段 5：补交前班凭单 V1（补齐）→ 连续可核 → 结算单自动签发")
        step("提交 V1；中心从该窗口首个现金班起逐笔核对、退款追原票、累计退票张数")
        st, acc1 = cli.cpost("/cash/vouchers", v1)
        rep.check(st == 200, "中心接收 V1", str(acc1)[:300])
        rep.check(acc1.get("verify_state") == "VERIFIED"
                  and acc1.get("chain_verified_prefix") == 2
                  and SETTLEMENT_ID in acc1.get("settlements_issued", []),
                  "V1 入库后链前缀=2：V1/V2 均核对通过，待签结算单自动签发",
                  json.dumps(acc1, ensure_ascii=False)[:400])

        st, status2 = cli.cpost("/cash/shift-status", {"shifts": [
            {"window_id": WINDOW_ID, "shift_seq": 1},
            {"window_id": WINDOW_ID, "shift_seq": 2}]})
        by_seq2 = {x["shift_seq"]: x for x in status2["shifts"]}
        rep.check(by_seq2[1]["status"] == "VERIFIED"
                  and by_seq2[2]["status"] == "VERIFIED"
                  and by_seq2[2]["verify_reasons"] == [],
                  "两个班次均为「已核」；V2 退款追到 V1 原票、累计退 1≤3")

        st, got = cli.cget(f"/cash/settlements/{SETTLEMENT_ID}")
        rep.check(st == 200 and got["settlement"]["status"] == "ISSUED",
                  "结算单已签发（GET 原编号取结果）")
        settlement_doc = got["settlement"]["settlement"]
        show("馆级结算单（签发后固定）", settlement_doc)
        dump_json(RUNTIME / "finance-settlement.json", settlement_doc)

        w = settlement_doc["windows"][0]
        rep.check(settlement_doc["settlement_id"] == SETTLEMENT_ID
                  and len(settlement_doc["windows"]) == 1
                  and w["window_id"] == WINDOW_ID
                  and w["voucher_ids"] == [v1["voucher_id"], v2["voucher_id"]],
                  "结算单逐窗列出并关联两张凭单")
        rep.check(w["expected_net_cents"] == 24000
                  and w["counted_net_cents"] == 23980
                  and w["difference_cents"] == -20,
                  f"逐窗合计：应交 {yuan(24000)}、实点 {yuan(23980)}、"
                  f"差额 {yuan(-20)}（短款如实列出）",
                  json.dumps(w, ensure_ascii=False))
        rep.check(settlement_doc["totals"] ==
                  {"expected_net_cents": 24000, "counted_net_cents": 23980,
                   "difference_cents": -20},
                  "馆级合计与逐窗一致")

        step("同编号同清单重取 → 同一固定结算单（hash/签发时间不变）")
        st, replay_st = cli.cpost("/cash/settlements", {
            "settlement_id": SETTLEMENT_ID,
            "shifts": [{"window_id": WINDOW_ID, "shift_seq": 1},
                       {"window_id": WINDOW_ID, "shift_seq": 2}]})
        rep.check(st == 200 and replay_st.get("duplicate")
                  and replay_st["settlement"]["settlement"]["hash"] == settlement_doc["hash"]
                  and replay_st["settlement"]["settlement"]["issued_at"]
                  == settlement_doc["issued_at"],
                  "同编号按原清单重取得到同一结算单")

        step("同编号改清单（只留 seq1）→ 409 SETTLEMENT_LIST_MISMATCH")
        st, changed = cli.cpost("/cash/settlements", {
            "settlement_id": SETTLEMENT_ID,
            "shifts": [{"window_id": WINDOW_ID, "shift_seq": 1}]})
        rep.check(st == 409 and changed.get("code") == "SETTLEMENT_LIST_MISMATCH",
                  "改清单被拒绝，已签发结算单不可变")

        step("已结算的 seq1 再进另一张结算单 ST-FIN-20261204-002 → 不得签发")
        st, st2 = cli.cpost("/cash/settlements", {
            "settlement_id": "ST-FIN-20261204-002",
            "shifts": [{"window_id": WINDOW_ID, "shift_seq": 1}]})
        rep.check(st == 200 and st2["settlement"]["status"] == "PENDING"
                  and st2["settlement"]["blockers"][0]["code"] == "ALREADY_SETTLED"
                  and st2["settlement"]["blockers"][0]["settled_by"] == SETTLEMENT_ID,
                  "已结算班次不能再进另一张结算单",
                  json.dumps(st2["settlement"]["blockers"], ensure_ascii=False))

        # ----------------------------- 阶段 6：中心重启结果不变
        banner("阶段 6：中心 kill -9 重启 —— 结算单/凭单/核验结果不变")
        stack.stop_center()
        stack.start_center()
        rep.check(cli.wait_center(), "中心再次重启健康")
        st, got2 = cli.cget(f"/cash/settlements/{SETTLEMENT_ID}")
        rep.check(st == 200 and got2["settlement"]["status"] == "ISSUED"
                  and got2["settlement"]["settlement"]["hash"] == settlement_doc["hash"],
                  "中心重启后结算单仍为 ISSUED 且哈希一致")
        st, v1view = cli.cget(f"/cash/vouchers/{v1['voucher_id']}")
        rep.check(st == 200 and v1view["voucher"]["verify_state"] == "VERIFIED",
                  "中心重启后凭单核验状态保留（V1 已核）")
        st, dup_after = cli.cpost("/cash/vouchers", v2)
        rep.check(st == 200 and dup_after.get("duplicate"),
                  "中心重启与窗口续交都不改变去重结果（V2 仍只一份）")
        st, status3 = cli.cpost("/cash/shift-status", {"shifts": [
            {"window_id": WINDOW_ID, "shift_seq": 1},
            {"window_id": WINDOW_ID, "shift_seq": 2}]})
        rep.check(all(x["status"] == "VERIFIED" for x in status3["shifts"]),
                  "重启后两班仍为已核")

        # 财务摘要
        banner("给财务的对账摘要（整数分 / 元）")
        print(f"  窗口 {WINDOW_ID}（{ZONE_NAME}）")
        for line in settlement_doc["shifts"]:
            print(f"    第 {line['shift_seq']} 班 {line['voucher_id']}: "
                  f"应交 {yuan(line['expected_net_cents']):>10}  "
                  f"实点 {yuan(line['counted_net_cents']):>10}  "
                  f"差额 {yuan(line['difference_cents']):>10}")
        t = settlement_doc["totals"]
        print(f"  馆级结算单 {SETTLEMENT_ID} ({settlement_doc['hash'][:16]}…):")
        print(f"    合计应交 {yuan(t['expected_net_cents'])}；"
              f"合计实点 {yuan(t['counted_net_cents'])}；"
              f"合计差额 {yuan(t['difference_cents'])}（负数为短款，已如实列示）")
        print(f"\n  落盘凭证：")
        for p in (RUNTIME / "voucher-seq1.json", RUNTIME / "voucher-seq2.json",
                  RUNTIME / "finance-settlement.json"):
            print(f"    - {p}")
        print(f"  节点日志：{LOGDIR}")

        return rep.summary()

    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"\n[CASH DEMO ERROR] {exc}")
        return False
    finally:
        stack.shutdown_all()
        print("\n[清理] 已停止本示例启动的全部进程；持久状态保留在", RUNTIME)


def main() -> int:
    return 0 if run() else 1


if __name__ == "__main__":
    sys.exit(main())
