"""现金交班领域逻辑 (cash shift ledger) —— 纯标准库。

本模块把「窗口现金班次 / 现金售票 / 散客退票 / 固定交班凭单」与「中心凭单
接收、连续可核校验、馆级结算单」的业务规则集中在对持久化 state 字典的
纯函数上；HTTP 路由只负责解析请求、加 Store 锁与序列化。

金额一律使用整数「分」(cents)，只模拟馆内现金，不接任何支付系统。

关键不变量
----------
* 每个窗口的班次按 seq=1,2,... 顺序开班，同一窗口同时至多一个 OPEN 班次。
* 现金售票在 ``ordinary_tickets`` 中落一条 ``kind=CASH`` 的票档，因此与
  无金额普通票、团体占用共用同一场次容量台账；退票按张数调减
  ``refunded_qty``，对应席位立即释放。
* 每笔现金交易带调用方 ``request_id`` 与规范化内容哈希：同号同内容恒取回
  原回执；同号异内容 409。回执记录在案，班次切换后重放也不会重新记账。
* 退票的现金支出记入调用方指定的「正在办理的班次」（可以是原售票班次之后
  的新班），退款单价永远取原票实收单价；累计退票张数不得超过原售张数。
* 交班在 Store 的同一把锁内完成「汇总本班逐笔 -> 计算应交/实点/差额 ->
  冻结凭单 -> 班次 CLOSED」。与交易的临界区串行化：先取得锁的交易要么进入
  本凭单，要么看到班次已关而被拒（由调用方在新班重办），不存在跨班暗记。
* 凭单一经交班即固定（voucher_id = VCH-<window>-<seq>），重交只认一份，
  同号异内容在中心 409，绝不覆盖。
* 中心对每个窗口要求 ``seq`` 从 1 起连续收到且逐笔可核，才把前缀班次置为
  VERIFIED；结算单只可包含 VERIFIED 且未被其他结算单占用的班次；签发后
  文档冻结，同编号同清单重取同一结果，改清单 409。
"""

from __future__ import annotations

import copy

from .common import ApiError, content_hash, new_id, now_ms

# ---------------------------------------------------------------------------
# 常量与小工具
# ---------------------------------------------------------------------------

CURRENCY = "CNY-CENT"  # 整数分；仅馆内现金模拟

SHIFT_OPEN = "OPEN"
SHIFT_CLOSED = "CLOSED"

VOUCHER_RECEIVED = "RECEIVED"
VERIFY_RECEIVED = VOUCHER_RECEIVED  # 凭单已收件、尚未进入链核验
VERIFY_VERIFIED = "VERIFIED"
VERIFY_BLOCKED = "BLOCKED"   # 凭证已到但证据链尚未补齐（如前班凭单迟到）
VERIFY_INVALID = "INVALID"    # 凭单内容与逐笔/原票/累计规则矛盾

STATUS_MISSING = "MISSING"    # 缺交
STATUS_PENDING = "PENDING"    # 待核
STATUS_VERIFIED = "VERIFIED"  # 已核

SETTLEMENT_PENDING = "PENDING"
SETTLEMENT_ISSUED = "ISSUED"


def default_cash_state() -> dict:
    """Window-side cash sub-state (lives inside the window state.json)."""
    return {
        "next_seq": 0,
        "shifts": {},     # shift_id -> shift record
        "vouchers": {},   # voucher_id -> frozen voucher document
        "requests": {},   # request_id -> {kind, content_hash, response, at}
    }


def default_center_cash_state() -> dict:
    """Center-side cash sub-state (lives inside the center state.json)."""
    return {
        "vouchers": {},          # voucher_id -> {voucher, content_hash, received_at,
                                 #            verify_state, verify_reasons, verified_at}
        "shift_index": {},       # f"{window_id}:{seq}" -> voucher_id
        "settlements": {},       # settlement_id -> settlement record
        "settled_shifts": {},    # f"{window_id}:{seq}" -> settlement_id
    }


def ensure_window_cash(state: dict) -> dict:
    cash = state.get("cash")
    if not isinstance(cash, dict):
        cash = default_cash_state()
        state["cash"] = cash
    cash.setdefault("next_seq", 0)
    cash.setdefault("shifts", {})
    cash.setdefault("vouchers", {})
    cash.setdefault("requests", {})
    return cash


def ensure_center_cash(state: dict) -> dict:
    cash = state.get("cash")
    if not isinstance(cash, dict):
        cash = default_center_cash_state()
        state["cash"] = cash
    cash.setdefault("vouchers", {})
    cash.setdefault("shift_index", {})
    cash.setdefault("settlements", {})
    cash.setdefault("settled_shifts", {})
    return cash


def strict_int(value, field: str, *, allow_negative: bool = False) -> int:
    """Money/qty fields must be genuine JSON integers (bool is not an int here)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(400, "BAD_INTEGER", f"{field} 必须是整数")
    if not allow_negative and value <= 0:
        raise ApiError(400, "BAD_POSITIVE_INTEGER", f"{field} 必须是正整数")
    return value


def yuan(cents: int) -> str:
    """Integer-cent -> display string without floating point."""
    sign = "-" if cents < 0 else ""
    a = abs(int(cents))
    return f"{sign}¥{a // 100}.{a % 100:02d}"


def shift_key(window_id: str, seq: int) -> str:
    return f"{window_id}:{int(seq)}"


# ---------------------------------------------------------------------------
# 回执幂等（窗口侧）
# ---------------------------------------------------------------------------

def _request_replay(cash: dict, rid: str, kind: str, content: dict):
    """Return the stored response when rid+content replays; None for a new call.

    Raises 409 on same request id with a different kind or content.
    """
    if not rid:
        raise ApiError(400, "REQUEST_ID_REQUIRED", "现金交易必须提供 request_id")
    chash = content_hash(content)
    rec = cash["requests"].get(rid)
    if rec is not None:
        if rec.get("kind") != kind:
            raise ApiError(409, "REQUEST_KIND_MISMATCH",
                           f"请求编号 {rid} 已用于 {rec.get('kind')}")
        if rec.get("content_hash") != chash:
            raise ApiError(409, "IDEMPOTENCY_CONTENT_MISMATCH",
                           "同一请求编号携带了不同内容，拒绝重新记账")
        return rec["response"]
    return None


def _store_request(cash: dict, rid: str, kind: str, chash: str, response: dict):
    cash["requests"][rid] = {
        "kind": kind, "content_hash": chash, "response": response, "at": now_ms(),
    }


def _replayed(response: dict) -> dict:
    out = copy.deepcopy(response)
    out["ok"] = True
    out["duplicate"] = True
    out["replayed"] = True
    return out


# ---------------------------------------------------------------------------
# 窗口：开班 / 查班
# ---------------------------------------------------------------------------

def shift_view(shift: dict) -> dict:
    """Public, JSON-safe view of a shift (entries/voucher referenced separately)."""
    return {
        "shift_id": shift["shift_id"],
        "window_id": shift["window_id"],
        "zone_id": shift["zone_id"],
        "seq": shift["seq"],
        "operator": shift.get("operator"),
        "state": shift["state"],
        "opened_at": shift.get("opened_at"),
        "closed_at": shift.get("closed_at"),
        "counted_net_cents": shift.get("counted_net_cents"),
        "expected_net_cents": shift.get("expected_net_cents"),
        "difference_cents": shift.get("difference_cents"),
        "voucher_id": shift.get("voucher_id"),
        "entry_count": len(shift.get("entries", [])),
        "sale_count": shift.get("sale_count", 0),
        "refund_count": shift.get("refund_count", 0),
    }


def open_shift(state: dict, window_id: str, zone_id: str, body: dict) -> dict:
    cash = ensure_window_cash(state)
    rid = body.get("request_id")
    operator = str(body.get("operator") or "值班出纳")
    content = {"operator": operator}
    if rid:
        stored = _request_replay(cash, rid, "SHIFT_OPEN", content)
        if stored is not None:
            return _replayed(stored)

    open_shifts = [s for s in cash["shifts"].values() if s["state"] == SHIFT_OPEN]
    if open_shifts:
        raise ApiError(409, "SHIFT_ALREADY_OPEN",
                       f"窗口 {window_id} 已有进行中的班次 {open_shifts[0]['shift_id']}",
                       current_shift=shift_view(open_shifts[0]))

    seq = int(cash.get("next_seq", 0)) + 1
    sid = body.get("shift_id") or new_id("CS")
    if sid in cash["shifts"]:
        raise ApiError(409, "SHIFT_ID_EXISTS", sid)

    shift = {
        "shift_id": sid,
        "window_id": window_id,
        "zone_id": zone_id,
        "seq": seq,
        "operator": operator,
        "state": SHIFT_OPEN,
        "opened_at": now_ms(),
        "closed_at": None,
        "entries": [],
        "sale_count": 0,
        "refund_count": 0,
        "counted_net_cents": None,
        "expected_net_cents": None,
        "difference_cents": None,
        "voucher_id": None,
        "voucher": None,
    }
    cash["shifts"][sid] = shift
    cash["next_seq"] = seq
    response = {"ok": True, "duplicate": False, "shift": shift_view(shift)}
    if rid:
        _store_request(cash, rid, "SHIFT_OPEN", content_hash(content), response)
    return response


def get_shift(state: dict, shift_id: str) -> dict:
    cash = ensure_window_cash(state)
    shift = cash["shifts"].get(shift_id)
    if shift is None:
        raise ApiError(404, "SHIFT_NOT_FOUND", shift_id)
    return {"ok": True, "shift": shift_view(shift),
            "entries": copy.deepcopy(shift.get("entries", [])),
            "voucher": copy.deepcopy(shift.get("voucher"))}


def list_shifts(state: dict) -> dict:
    cash = ensure_window_cash(state)
    shifts = sorted(cash["shifts"].values(), key=lambda s: s["seq"])
    return {"ok": True, "window_id": _window_id_of(state),
            "next_seq": cash.get("next_seq", 0),
            "current_shift": next((shift_view(s) for s in shifts
                                   if s["state"] == SHIFT_OPEN), None),
            "shifts": [shift_view(s) for s in shifts]}


def _window_id_of(state: dict) -> str:
    return state.get("window_id", "?")


def current_shift(state: dict) -> dict:
    cash = ensure_window_cash(state)
    cur = next((s for s in cash["shifts"].values() if s["state"] == SHIFT_OPEN), None)
    return {"ok": True, "current_shift": shift_view(cur) if cur else None}


def get_voucher_window(state: dict, voucher_id: str) -> dict:
    cash = ensure_window_cash(state)
    voucher = cash["vouchers"].get(voucher_id)
    if voucher is None:
        raise ApiError(404, "VOUCHER_NOT_FOUND", voucher_id)
    return {"ok": True, "voucher": copy.deepcopy(voucher)}


def get_receipt(state: dict, rid: str) -> dict:
    cash = ensure_window_cash(state)
    rec = cash["requests"].get(rid)
    if rec is None:
        raise ApiError(404, "CASH_REQUEST_NOT_FOUND", rid)
    return {"ok": True, "request_id": rid, "kind": rec["kind"],
            "at": rec.get("at"), "receipt": copy.deepcopy(rec["response"])}


def get_cash_ticket(state: dict, ticket_id: str) -> dict:
    ticket = state.get("ordinary_tickets", {}).get(ticket_id)
    if ticket is None:
        raise ApiError(404, "CASH_TICKET_NOT_FOUND", ticket_id)
    return {"ok": True, "ticket": copy.deepcopy(ticket)}


# ---------------------------------------------------------------------------
# 窗口：现金售票（占用与普通票同一容量台账）
# ---------------------------------------------------------------------------

def _require_open_shift(cash: dict, shift_id: str) -> dict:
    shift = cash["shifts"].get(shift_id)
    if shift is None:
        raise ApiError(404, "SHIFT_NOT_FOUND", f"班次 {shift_id} 不存在")
    if shift["state"] != SHIFT_OPEN:
        raise ApiError(409, "SHIFT_NOT_OPEN",
                       f"班次 {shift_id} 已交班（seq={shift['seq']}）；"
                       f"请在当前开班的新班次办理",
                       shift=shift_view(shift))
    return shift


def cash_sale(state: dict, window_id: str, body: dict, occupied_fn) -> dict:
    """现金售票。``occupied_fn(state, session_id)`` 复用窗口容量台账。"""
    cash = ensure_window_cash(state)
    rid = body.get("request_id")
    content = {
        "kind": "CASH_SALE",
        "shift_id": body.get("shift_id"),
        "session_id": body.get("session_id"),
        "qty": body.get("qty"),
        "unit_price_cents": body.get("unit_price_cents"),
        "buyer": body.get("buyer", "散客"),
    }
    if rid:
        stored = _request_replay(cash, rid, "CASH_SALE", content)
        if stored is not None:
            return _replayed(stored)

    shift_id = body.get("shift_id")
    if not shift_id:
        raise ApiError(400, "SHIFT_REQUIRED", "现金售票必须指定正在办理的 shift_id")
    shift = _require_open_shift(cash, shift_id)

    sid = body.get("session_id")
    if not sid:
        raise ApiError(400, "SESSION_REQUIRED")
    sess = state.get("sessions", {}).get(sid)
    if sess is None:
        raise ApiError(404, "SESSION_NOT_FOUND", sid)

    qty = strict_int(body.get("qty", 1), "qty")
    unit = strict_int(body.get("unit_price_cents"), "unit_price_cents")
    buyer = str(body.get("buyer") or "散客")

    occupied = int(occupied_fn(state, sid))
    capacity = int(sess["capacity"])
    if occupied + qty > capacity:
        raise ApiError(409, "SESSION_FULL",
                       f"session {sid}: {occupied}/{capacity} occupied",
                       capacity=capacity, occupied=occupied,
                       available=max(0, capacity - occupied))

    tid = new_id("CT")
    amount = qty * unit
    entry_id = new_id("CE")
    at = now_ms()
    ticket = {
        "ticket_id": tid,
        "kind": "CASH",                # 与无金额普通票区分；仍计入 ordinary_tickets
        "request_id": rid,
        "sale_request_id": rid,
        "session_id": sid,
        "zone_id": state.get("zone_id"),
        "window_id": window_id,
        "qty": qty,
        "active_qty": qty,             # 退票后 = qty - refunded_qty（容量台账用）
        "refunded_qty": 0,
        "unit_price_cents": unit,      # 正整数实收单价（分），退款永远按此价
        "shift_id": shift["shift_id"],
        "shift_seq": shift["seq"],
        "buyer": buyer,
        "at": at,
        "refunds": [],
    }
    state["ordinary_tickets"][tid] = ticket

    entry = {
        "entry_id": entry_id,
        "kind": "SALE",
        "at": at,
        "request_id": rid,
        "ticket_id": tid,
        "session_id": sid,
        "qty": qty,
        "unit_price_cents": unit,
        "amount_cents": amount,        # 收：正
        "buyer": buyer,
        "shift_id": shift["shift_id"],
        "shift_seq": shift["seq"],
    }
    shift["entries"].append(entry)
    shift["sale_count"] += 1

    receipt = {
        "ok": True,
        "duplicate": False,
        "entry_id": entry_id,
        "receipt_id": entry_id,
        "kind": "CASH_SALE",
        "request_id": rid,
        "shift_id": shift["shift_id"],
        "shift_seq": shift["seq"],
        "ticket_id": tid,
        "session_id": sid,
        "qty": qty,
        "unit_price_cents": unit,
        "amount_cents": amount,
        "amount_yuan": yuan(amount),
        "at": at,
        "ticket": copy.deepcopy(ticket),
        "occupied_after": occupied + qty,
    }
    if rid:
        _store_request(cash, rid, "CASH_SALE", content_hash(content), receipt)
    return receipt


# ---------------------------------------------------------------------------
# 窗口：散客部分退票（退款记到实际办理班次）
# ---------------------------------------------------------------------------

def cash_refund(state: dict, window_id: str, body: dict) -> dict:
    cash = ensure_window_cash(state)
    rid = body.get("request_id")
    content = {
        "kind": "CASH_REFUND",
        "request_id": rid,
        "shift_id": body.get("shift_id"),
        "ticket_id": body.get("ticket_id"),
        "qty": body.get("qty"),
        "reason": body.get("reason", ""),
    }
    if rid:
        stored = _request_replay(cash, rid, "CASH_REFUND", content)
        if stored is not None:
            return _replayed(stored)

    handling_sid = body.get("shift_id")
    if not handling_sid:
        raise ApiError(400, "SHIFT_REQUIRED", "退票必须指定正在办理的 shift_id")
    handling = _require_open_shift(cash, handling_sid)

    tid = body.get("ticket_id")
    if not tid:
        raise ApiError(400, "TICKET_REQUIRED")
    ticket = state.get("ordinary_tickets", {}).get(tid)
    if ticket is None:
        # 只能在原出票窗口退：票档只存在于出票窗口的持久状态中。
        raise ApiError(404, "CASH_TICKET_NOT_FOUND",
                       f"本窗口没有现金票 {tid}（退票须回原出票窗口）")
    if ticket.get("kind") != "CASH" or not isinstance(ticket.get("unit_price_cents"), int):
        raise ApiError(409, "NOT_CASH_TICKET",
                       "该票是无金额普通票/团体票，不纳入现金账，不能办理现金退款")

    qty = strict_int(body.get("qty", 1), "qty")
    original_qty = int(ticket["qty"])
    already = int(ticket.get("refunded_qty", 0))
    if already + qty > original_qty:
        raise ApiError(409, "REFUND_QTY_EXCEEDED",
                       f"票 {tid} 原售 {original_qty} 张，已退 {already} 张，"
                       f"本次申请 {qty} 张，累计不得超过原售张数",
                       ticket_id=tid, original_qty=original_qty,
                       refunded_qty=already, requested_qty=qty,
                       remaining=original_qty - already)

    unit = int(ticket["unit_price_cents"])  # 永远按原实收单价
    amount = qty * unit                    # 退款支出（正数金额，分录记负）
    at = now_ms()
    refund_id = new_id("RF")
    entry_id = new_id("CE")

    # ---- 以下为同一临界区内的提交：先全部校验通过，再改动席位/现金 ----
    ticket["refunded_qty"] = already + qty
    ticket["active_qty"] = original_qty - (already + qty)
    refund_record = {
        "refund_id": refund_id,
        "entry_id": entry_id,
        "request_id": rid,
        "qty": qty,
        "unit_price_cents": unit,
        "amount_cents": amount,
        "handling_shift_id": handling["shift_id"],   # 实际退款班次（可能晚于原班）
        "handling_shift_seq": handling["seq"],
        "original_shift_id": ticket.get("shift_id"),
        "original_shift_seq": ticket.get("shift_seq"),
        "at": at,
        "reason": body.get("reason") or "",
    }
    ticket.setdefault("refunds", []).append(refund_record)

    entry = {
        "entry_id": entry_id,
        "kind": "REFUND",
        "at": at,
        "request_id": rid,
        "refund_id": refund_id,
        # 退款可追到原票与原售票交易：
        "original_ticket_id": tid,
        "original_sale_request_id": ticket.get("sale_request_id"),
        "original_entry_id": ticket.get("sale_entry_id"),
        "original_shift_id": ticket.get("shift_id"),
        "original_shift_seq": ticket.get("shift_seq"),
        "session_id": ticket["session_id"],
        "qty": qty,
        "unit_price_cents": unit,
        "amount_cents": -amount,        # 现金支出：负
        "reason": body.get("reason") or "",
        "shift_id": handling["shift_id"],
        "shift_seq": handling["seq"],
    }
    handling["entries"].append(entry)
    handling["refund_count"] += 1

    receipt = {
        "ok": True,
        "duplicate": False,
        "entry_id": entry_id,
        "refund_id": refund_id,
        "kind": "CASH_REFUND",
        "request_id": rid,
        "handling_shift_id": handling["shift_id"],
        "handling_shift_seq": handling["seq"],
        "original_ticket_id": tid,
        "original_sale_request_id": ticket.get("sale_request_id"),
        "original_shift_id": ticket.get("shift_id"),
        "session_id": ticket["session_id"],
        "qty": qty,
        "unit_price_cents": unit,
        "amount_cents": -amount,
        "refunded_amount_cents": amount,
        "amount_yuan": yuan(-amount),
        "cumulative_refunded_qty": already + qty,
        "original_qty": original_qty,
        "remaining_qty": original_qty - already - qty,
        "seats_released": qty,          # 立即释放对应席位
        "at": at,
        "ticket": copy.deepcopy(ticket),
    }
    if rid:
        _store_request(cash, rid, "CASH_REFUND", content_hash(content), receipt)
    return receipt


# ---------------------------------------------------------------------------
# 窗口：交班 -> 固定凭单
# ---------------------------------------------------------------------------

def build_voucher(shift: dict, counted_net_cents: int) -> dict:
    entries = copy.deepcopy(shift.get("entries", []))
    expected = sum(int(e["amount_cents"]) for e in entries)
    diff = int(counted_net_cents) - expected
    sales = [e for e in entries if e["kind"] == "SALE"]
    refunds = [e for e in entries if e["kind"] == "REFUND"]
    voucher = {
        "voucher_id": f"VCH-{shift['window_id']}-{int(shift['seq']):04d}",
        "currency": CURRENCY,
        "window_id": shift["window_id"],
        "zone_id": shift["zone_id"],
        "shift_id": shift["shift_id"],
        "shift_seq": int(shift["seq"]),
        "operator": shift.get("operator"),
        "opened_at": shift.get("opened_at"),
        "closed_at": now_ms(),
        "entries": entries,
        "summary": {
            "sale_count": len(sales),
            "refund_count": len(refunds),
            "sale_qty": sum(int(e["qty"]) for e in sales),
            "refund_qty": sum(int(e["qty"]) for e in refunds),
            "gross_sales_cents": sum(int(e["amount_cents"]) for e in sales),
            "gross_refund_payout_cents": sum(-int(e["amount_cents"]) for e in refunds),
            "expected_net_cents": expected,
            "counted_net_cents": int(counted_net_cents),
            "difference_cents": diff,
        },
        # 顶层冗余字段，便于财务/中心直接核对：
        "expected_net_cents": expected,   # 应交净额 = 逐笔收退款之和
        "counted_net_cents": int(counted_net_cents),  # 实点交款净额（可为负）
        "difference_cents": diff,        # 差额 = 实点 - 应交
    }
    voucher["voucher_hash"] = content_hash(
        {k: v for k, v in voucher.items() if k != "voucher_hash"})
    return voucher


def close_shift(state: dict, shift_id: str, body: dict) -> dict:
    cash = ensure_window_cash(state)
    counted = strict_int(body.get("counted_net_cents"), "counted_net_cents",
                         allow_negative=True)
    rid = body.get("request_id")
    content = {"shift_id": shift_id, "counted_net_cents": counted}
    if rid:
        stored = _request_replay(cash, rid, "SHIFT_CLOSE", content)
        if stored is not None:
            return _replayed(stored)

    shift = cash["shifts"].get(shift_id)
    if shift is None:
        raise ApiError(404, "SHIFT_NOT_FOUND", shift_id)

    if shift["state"] == SHIFT_CLOSED:
        # 交班凭单固定：任何重试/迟来的关闭请求都取回同一张凭单，不改写。
        resp = {"ok": True, "duplicate": True,
                "voucher": copy.deepcopy(shift["voucher"]),
                "shift": shift_view(shift)}
        if rid:
            _store_request(cash, rid, "SHIFT_CLOSE", content_hash(content), resp)
        return resp

    voucher = build_voucher(shift, counted)
    # 确定性 voucher_id 与 seq 绑定；若异常碰撞则拒绝而不是覆盖。
    if voucher["voucher_id"] in cash["vouchers"]:
        raise ApiError(409, "VOUCHER_ALREADY_EXISTS", voucher["voucher_id"])

    shift["state"] = SHIFT_CLOSED
    shift["closed_at"] = voucher["closed_at"]
    shift["counted_net_cents"] = counted
    shift["expected_net_cents"] = voucher["expected_net_cents"]
    shift["difference_cents"] = voucher["difference_cents"]
    shift["voucher_id"] = voucher["voucher_id"]
    shift["voucher"] = voucher
    cash["vouchers"][voucher["voucher_id"]] = voucher

    resp = {"ok": True, "duplicate": False, "voucher": copy.deepcopy(voucher),
            "shift": shift_view(shift)}
    if rid:
        _store_request(cash, rid, "SHIFT_CLOSE", content_hash(content), resp)
    return resp


# ---------------------------------------------------------------------------
# 中心：凭单接收（迟到 / 重复 / 乱序 / 冲突）
# ---------------------------------------------------------------------------

def _voucher_self_hash(voucher: dict) -> str:
    return content_hash({k: v for k, v in voucher.items() if k != "voucher_hash"})


def validate_voucher_shape(voucher: dict) -> None:
    if not isinstance(voucher, dict):
        raise ApiError(400, "BAD_VOUCHER", "凭单必须是 JSON 对象")
    for field in ("voucher_id", "window_id", "shift_id"):
        if not isinstance(voucher.get(field), str) or not voucher[field]:
            raise ApiError(400, "BAD_VOUCHER", f"凭单缺少 {field}")
    seq = voucher.get("shift_seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
        raise ApiError(400, "BAD_VOUCHER", "shift_seq 必须是正整数")
    if not isinstance(voucher.get("entries"), list):
        raise ApiError(400, "BAD_VOUCHER", "entries 必须是数组")
    for field in ("expected_net_cents", "counted_net_cents", "difference_cents"):
        v = voucher.get(field)
        if isinstance(v, bool) or not isinstance(v, int):
            raise ApiError(400, "BAD_VOUCHER", f"{field} 必须是整数分")
    for e in voucher["entries"]:
        if not isinstance(e, dict):
            raise ApiError(400, "BAD_ENTRY", "逐笔记录必须是对象")
        if e.get("kind") not in ("SALE", "REFUND"):
            raise ApiError(400, "BAD_ENTRY", f"未知分录类型 {e.get('kind')}")
        if isinstance(e.get("qty"), bool) or not isinstance(e.get("qty"), int) or e["qty"] <= 0:
            raise ApiError(400, "BAD_ENTRY", "分录 qty 必须是正整数")
        if (isinstance(e.get("unit_price_cents"), bool)
                or not isinstance(e.get("unit_price_cents"), int)
                or e["unit_price_cents"] <= 0):
            raise ApiError(400, "BAD_ENTRY", "分录 unit_price_cents 必须是正整数")
        if isinstance(e.get("amount_cents"), bool) or not isinstance(e.get("amount_cents"), int):
            raise ApiError(400, "BAD_ENTRY", "分录 amount_cents 必须是整数")


def _window_vouchers(cash: dict, window_id: str) -> list[dict]:
    out = []
    for rec in cash["vouchers"].values():
        v = rec["voucher"]
        if v.get("window_id") == window_id:
            out.append(v)
    return sorted(out, key=lambda v: int(v["shift_seq"]))


def verify_voucher(voucher: dict, sibling_vouchers: list[dict]) -> dict:
    """独立核对一张凭单。

    返回 ``{state: VERIFIED|BLOCKED|INVALID, reasons:[...], checks:{...}}``。
    核对内容：逐笔金额 = 张数 × 原单价（退款为负且单价沿用原票）；
    应交/差额重算；voucher_hash；退款跨凭单追到原售票、单价一致、
    同一原票累计退票张数 ≤ 原售张数。
    """
    reasons: list[str] = []
    checks: dict = {}

    # 1) 凭单自哈希（窗口固定时计算；被篡改且未重算会在此暴露）
    embedded = voucher.get("voucher_hash")
    if isinstance(embedded, str) and embedded:
        if embedded != _voucher_self_hash(voucher):
            reasons.append("VOUCHER_HASH_MISMATCH: 凭单内容与固定哈希不符")
    checks["voucher_hash_checked"] = bool(embedded)

    # 2) 逐笔金额
    recomputed_expected = 0
    sale_index: dict[str, dict] = {}
    for e in voucher["entries"]:
        qty = int(e["qty"])
        unit = int(e["unit_price_cents"])
        amount = int(e["amount_cents"])
        if e["kind"] == "SALE":
            if amount != qty * unit:
                reasons.append(
                    f"ENTRY_AMOUNT_MISMATCH: 售票 {e.get('ticket_id')} "
                    f"{qty}×{unit} != {amount}")
            recomputed_expected += amount
            tid = e.get("ticket_id")
            if tid:
                sale_index[tid] = e
        else:
            if amount != -(qty * unit):
                reasons.append(
                    f"ENTRY_AMOUNT_MISMATCH: 退款 {e.get('entry_id')} "
                    f"{qty}×{unit} 应为 {-qty * unit}，实为 {amount}")
            recomputed_expected += amount

    # 3) 顶层应交 / 差额
    if recomputed_expected != int(voucher["expected_net_cents"]):
        reasons.append(
            f"EXPECTED_NET_MISMATCH: 逐笔重算 {recomputed_expected} "
            f"!= 凭单应交 {voucher['expected_net_cents']}")
    expected = int(voucher["expected_net_cents"])
    counted = int(voucher["counted_net_cents"])
    diff = int(voucher["difference_cents"])
    if diff != counted - expected:
        reasons.append(
            f"DIFFERENCE_MISMATCH: 差额应为 实点{counted}-应交{expected}="
            f"{counted - expected}，凭单写 {diff}")
    summary = voucher.get("summary") or {}
    if isinstance(summary, dict):
        for key, val in (("expected_net_cents", expected),
                         ("counted_net_cents", counted),
                         ("difference_cents", diff)):
            if key in summary and summary[key] != val:
                reasons.append(f"SUMMARY_MISMATCH: summary.{key}={summary[key]} != {val}")
    checks["recomputed_expected_net_cents"] = recomputed_expected

    # 4) 退款追原票 + 累计退票张数（跨该窗口全部已收凭单）
    all_sales: dict[str, dict] = {}
    all_refunds: list[dict] = []
    for v in sibling_vouchers:
        for e in v.get("entries", []):
            if e.get("kind") == "SALE" and e.get("ticket_id"):
                # 同票号在不同凭单出现属于异常（票只在一个班次售出）
                if e["ticket_id"] in all_sales and all_sales[e["ticket_id"]] is not e:
                    reasons.append(
                        f"DUPLICATE_SALE_TICKET: 原票 {e['ticket_id']} "
                        f"在多张凭单中作为售票出现")
                all_sales[e["ticket_id"]] = e
            elif e.get("kind") == "REFUND":
                all_refunds.append(e)
    # 本凭单内的售票也纳入（sibling 已含本凭单）
    for tid, e in sale_index.items():
        all_sales.setdefault(tid, e)

    blocked = False
    refund_qty_by_ticket: dict[str, int] = {}
    for r in all_refunds:
        orig = r.get("original_ticket_id")
        qty = int(r["qty"])
        refund_qty_by_ticket[orig] = refund_qty_by_ticket.get(orig, 0) + qty
        sale = all_sales.get(orig)
        if sale is None:
            # 原售票凭单尚未到达（典型：后班凭单先交）-> 证据链待补齐
            blocked = True
            reasons.append(
                f"ORIGINAL_SALE_VOUCHER_MISSING: 退款 {r.get('entry_id')} "
                f"指向原票 {orig}，其售票凭单尚未收到")
            continue
        if int(sale["unit_price_cents"]) != int(r["unit_price_cents"]):
            reasons.append(
                f"REFUND_PRICE_MISMATCH: 退款 {r.get('entry_id')} "
                f"单价 {r['unit_price_cents']} != 原售票单价 "
                f"{sale['unit_price_cents']}（退款须按原实收单价）")
        if sale.get("session_id") and r.get("session_id") and \
                sale["session_id"] != r["session_id"]:
            reasons.append(
                f"REFUND_SESSION_MISMATCH: 退款 {r.get('entry_id')} 场次 "
                f"{r.get('session_id')} 与原票场次 {sale.get('session_id')} 不一致")

    for tid, cum_qty in refund_qty_by_ticket.items():
        sale = all_sales.get(tid)
        if sale is None:
            continue  # 已记 blocked
        orig_qty = int(sale["qty"])
        if cum_qty > orig_qty:
            reasons.append(
                f"REFUND_QTY_EXCEEDED: 原票 {tid} 原售 {orig_qty} 张，"
                f"累计退票 {cum_qty} 张，超过原售张数")
    checks["refund_qty_by_ticket"] = refund_qty_by_ticket

    if reasons and any(r.startswith(("ENTRY_AMOUNT", "EXPECTED_NET", "DIFFERENCE",
                                     "SUMMARY_MISMATCH", "VOUCHER_HASH",
                                     "REFUND_PRICE", "REFUND_SESSION",
                                     "REFUND_QTY", "DUPLICATE_SALE")) for r in reasons):
        state = VERIFY_INVALID
    elif blocked or reasons:
        state = VERIFY_BLOCKED
    else:
        state = VERIFY_VERIFIED
    return {"state": state, "reasons": reasons, "checks": checks}


def evaluate_window_chain(cash: dict, window_id: str) -> int:
    """从 seq=1 起连续核对，刷新每张凭单的核验状态；返回连续可核前缀长度。"""
    prefix = 0
    seq = 1
    while True:
        vid = cash["shift_index"].get(shift_key(window_id, seq))
        if not vid:
            break
        rec = cash["vouchers"][vid]
        result = verify_voucher(rec["voucher"], _window_vouchers(cash, window_id))
        was_verified = rec.get("verify_state") == VERIFY_VERIFIED
        rec["verify_state"] = result["state"]
        rec["verify_reasons"] = result["reasons"]
        rec["verify_checks"] = result["checks"]
        if result["state"] == VERIFY_VERIFIED and not was_verified:
            rec["verified_at"] = now_ms()
        if result["state"] == VERIFY_VERIFIED:
            prefix = seq
            seq += 1
            continue
        break
    return prefix


def accept_voucher(state: dict, body: dict) -> dict:
    """中心服务入口：接收一张交班凭单。同 voucher_id 同内容只认一份。"""
    cash = ensure_center_cash(state)
    voucher = body.get("voucher") if isinstance(body, dict) and "voucher" in body \
        and isinstance(body["voucher"], dict) else body
    validate_voucher_shape(voucher)
    vid = voucher["voucher_id"]
    wid = voucher["window_id"]
    seq = int(voucher["shift_seq"])
    chash = content_hash(voucher)
    key = shift_key(wid, seq)

    existing = cash["vouchers"].get(vid)
    if existing is not None:
        if existing["content_hash"] != chash:
            raise ApiError(409, "VOUCHER_CONTENT_CONFLICT",
                           f"凭单 {vid} 已以不同内容接收，冲突内容不得覆盖先前凭单",
                           voucher_id=vid,
                           stored_hash=existing["content_hash"],
                           received_hash=chash)
        # 重复送达：只认一份；仍重算链与待签结算（幂等）。
        prefix = evaluate_window_chain(cash, wid)
        issued = issue_pending_settlements(cash)
        return {
            "ok": True, "duplicate": True, "voucher_id": vid,
            "window_id": wid, "shift_seq": seq,
            "verify_state": existing.get("verify_state", VERIFY_RECEIVED),
            "chain_verified_prefix": prefix,
            "settlements_issued": issued,
        }

    occupied_key = cash["shift_index"].get(key)
    if occupied_key is not None:
        raise ApiError(409, "SHIFT_VOUCHER_CONFLICT",
                       f"窗口 {wid} 第 {seq} 班已有凭单 {occupied_key}，"
                       f"不能再用 {vid} 占用同一班次",
                       window_id=wid, shift_seq=seq, existing_voucher_id=occupied_key)

    rec = {
        "voucher": copy.deepcopy(voucher),
        "content_hash": chash,
        "received_at": now_ms(),
        "verify_state": VERIFY_RECEIVED,
        "verify_reasons": [],
        "verify_checks": {},
        "verified_at": None,
    }
    cash["vouchers"][vid] = rec
    cash["shift_index"][key] = vid

    # 先对新凭单做一次独立核对（乱序到达时可能 BLOCKED），再跑连续链。
    first = verify_voucher(voucher, _window_vouchers(cash, wid))
    rec["verify_state"] = first["state"]
    rec["verify_reasons"] = first["reasons"]
    rec["verify_checks"] = first["checks"]

    prefix = evaluate_window_chain(cash, wid)
    issued = issue_pending_settlements(cash)
    return {
        "ok": True, "duplicate": False, "voucher_id": vid,
        "window_id": wid, "shift_seq": seq,
        "verify_state": cash["vouchers"][vid]["verify_state"],
        "verify_reasons": cash["vouchers"][vid]["verify_reasons"],
        "chain_verified_prefix": prefix,
        "settlements_issued": issued,
    }


def voucher_view(rec: dict) -> dict:
    return {
        "voucher_id": rec["voucher"]["voucher_id"],
        "window_id": rec["voucher"]["window_id"],
        "shift_id": rec["voucher"]["shift_id"],
        "shift_seq": rec["voucher"]["shift_seq"],
        "received_at": rec.get("received_at"),
        "verified_at": rec.get("verified_at"),
        "content_hash": rec.get("content_hash"),
        "verify_state": rec.get("verify_state"),
        "verify_reasons": rec.get("verify_reasons", []),
        "expected_net_cents": rec["voucher"].get("expected_net_cents"),
        "counted_net_cents": rec["voucher"].get("counted_net_cents"),
        "difference_cents": rec["voucher"].get("difference_cents"),
        "summary": rec["voucher"].get("summary"),
    }


# ---------------------------------------------------------------------------
# 中心：班次状态查询（缺交 / 待核 / 已核）
# ---------------------------------------------------------------------------

def resolve_shift_ref(cash: dict, ref: dict) -> tuple[str, int]:
    wid = ref.get("window_id")
    if not isinstance(wid, str) or not wid:
        raise ApiError(400, "BAD_SHIFT_SELECTOR", "每个班次必须含 window_id")
    seq = ref.get("shift_seq")
    if seq is None and ref.get("shift_id"):
        # 仅有 shift_id 时，从已收凭单反查 seq（凭单未到则无法定位）。
        for v in cash["vouchers"].values():
            if v["voucher"].get("window_id") == wid and \
                    v["voucher"].get("shift_id") == ref["shift_id"]:
                return wid, int(v["voucher"]["shift_seq"])
        raise ApiError(404, "SHIFT_NOT_KNOWN",
                       f"中心尚未收到窗口 {wid} 班次 {ref['shift_id']} 的凭单，"
                       f"请改用 window_id+shift_seq 查询")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
        raise ApiError(400, "BAD_SHIFT_SELECTOR", "shift_seq 必须是正整数")
    return wid, seq


def build_shift_statuses(state: dict, refs: list[dict], *, refresh: bool = False) -> list[dict]:
    cash = ensure_center_cash(state)
    if refresh:
        windows = {wid for wid, _ in (resolve_shift_ref(cash, r) for r in refs)}
        prefixes = {wid: evaluate_window_chain(cash, wid) for wid in windows}
    else:
        prefixes = {}
        for wid in {r.get("window_id") for r in refs if r.get("window_id")}:
            prefixes[wid] = _computed_prefix(cash, wid)

    out = []
    for ref in refs:
        wid, seq = resolve_shift_ref(cash, ref)
        key = shift_key(wid, seq)
        vid = cash["shift_index"].get(key)
        prefix = prefixes.get(wid)
        if prefix is None:
            prefix = _computed_prefix(cash, wid)
        base = {"window_id": wid, "shift_seq": seq}
        if not vid:
            out.append({**base, "status": STATUS_MISSING,
                        "status_label": "缺交",
                        "voucher_id": None,
                        "settled_by": cash["settled_shifts"].get(key)})
            continue
        rec = cash["vouchers"][vid]
        v = rec["voucher"]
        if seq <= prefix and rec.get("verify_state") == VERIFY_VERIFIED:
            status = STATUS_VERIFIED
            label = "已核"
        else:
            status = STATUS_PENDING
            label = "待核"
        out.append({
            **base,
            "shift_id": v.get("shift_id"),
            "status": status,
            "status_label": label,
            "voucher_id": vid,
            "verify_state": rec.get("verify_state"),
            "verify_reasons": rec.get("verify_reasons", []),
            "expected_net_cents": v.get("expected_net_cents"),
            "counted_net_cents": v.get("counted_net_cents"),
            "difference_cents": v.get("difference_cents"),
            "chain_verified_prefix": prefix,
            "settled_by": cash["settled_shifts"].get(key),
        })
    return out


def _computed_prefix(cash: dict, window_id: str) -> int:
    """Read-only-ish prefix from currently stored verify states (no flush)."""
    prefix = 0
    seq = 1
    while True:
        vid = cash["shift_index"].get(shift_key(window_id, seq))
        if not vid:
            break
        rec = cash["vouchers"][vid]
        if rec.get("verify_state") == VERIFY_VERIFIED:
            prefix = seq
            seq += 1
        else:
            break
    return prefix


def list_window_shifts(state: dict, window_id: str) -> dict:
    cash = ensure_center_cash(state)
    refs = [{"window_id": window_id, "shift_seq": int(v["voucher"]["shift_seq"])}
            for v in cash["vouchers"].values()
            if v["voucher"].get("window_id") == window_id]
    statuses = build_shift_statuses(state, refs)
    statuses.sort(key=lambda s: s["shift_seq"])
    return {"ok": True, "window_id": window_id,
            "verified_prefix": _computed_prefix(cash, window_id),
            "shifts": statuses}


# ---------------------------------------------------------------------------
# 中心：馆级结算单
# ---------------------------------------------------------------------------

def _normalize_shifts(shifts) -> list[dict]:
    if not isinstance(shifts, list) or not shifts:
        raise ApiError(400, "EMPTY_SHIFTS", "结算单必须指定至少一个窗口班次")
    norm = []
    seen = set()
    for ref in shifts:
        if not isinstance(ref, dict):
            raise ApiError(400, "BAD_SHIFT_SELECTOR")
        wid = ref.get("window_id")
        seq = ref.get("shift_seq")
        if not isinstance(wid, str) or not wid:
            raise ApiError(400, "BAD_SHIFT_SELECTOR", "每个班次必须含 window_id")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
            raise ApiError(400, "BAD_SHIFT_SELECTOR",
                           f"{wid} 的 shift_seq 必须是正整数（凭单未到也用序号登记）")
        key = shift_key(wid, seq)
        if key in seen:
            raise ApiError(400, "DUPLICATE_SHIFT_IN_LIST", f"清单中班次重复: {key}")
        seen.add(key)
        norm.append({"window_id": wid, "shift_seq": seq})
    norm.sort(key=lambda r: (r["window_id"], r["shift_seq"]))
    return norm


def _settlement_view(rec: dict) -> dict:
    return {
        "settlement_id": rec["settlement_id"],
        "status": rec["status"],
        "created_at": rec.get("created_at"),
        "issued_at": rec.get("issued_at"),
        "shifts": rec["shifts"],
        "blockers": rec.get("blockers", []),
        "settlement": rec.get("document"),
    }


def _build_settlement_document(sid: str, shifts: list[dict],
                               cash: dict) -> dict:
    shift_lines = []
    windows_map: dict[str, dict] = {}
    totals = {"expected_net_cents": 0, "counted_net_cents": 0, "difference_cents": 0}
    for ref in shifts:
        wid, seq = ref["window_id"], ref["shift_seq"]
        vid = cash["shift_index"][shift_key(wid, seq)]
        v = cash["vouchers"][vid]["voucher"]
        line = {
            "window_id": wid,
            "shift_seq": seq,
            "shift_id": v["shift_id"],
            "voucher_id": vid,
            "operator": v.get("operator"),
            "expected_net_cents": int(v["expected_net_cents"]),
            "counted_net_cents": int(v["counted_net_cents"]),
            "difference_cents": int(v["difference_cents"]),
        }
        shift_lines.append(line)
        w = windows_map.setdefault(wid, {
            "window_id": wid, "voucher_ids": [], "shift_seqs": [],
            "expected_net_cents": 0, "counted_net_cents": 0,
            "difference_cents": 0,
        })
        w["voucher_ids"].append(vid)
        w["shift_seqs"].append(seq)
        for k in totals:
            totals[k] += line[k]
        for k in ("expected_net_cents", "counted_net_cents", "difference_cents"):
            w[k] += line[k]

    windows = [windows_map[wid] for wid in sorted(windows_map)]
    for w in windows:
        w["voucher_ids"].sort()
        w["shift_seqs"] = sorted(w["shift_seqs"])
    return {
        "settlement_id": sid,
        "document_kind": "MUSEUM_CASH_SETTLEMENT_V1",
        "currency": CURRENCY,
        "issued_at": now_ms(),
        "shifts": shift_lines,
        "windows": windows,
        "totals": totals,
        "difference_note": "差额 = 实点交款净额 - 应交净额；如实列示，可为负（长短款）。",
        "hash": content_hash({
            "settlement_id": sid,
            "shifts": [{"window_id": s["window_id"], "shift_seq": s["shift_seq"],
                        "voucher_id": s["voucher_id"],
                        "expected_net_cents": s["expected_net_cents"],
                        "counted_net_cents": s["counted_net_cents"],
                        "difference_cents": s["difference_cents"]}
                       for s in shift_lines],
        }),
    }


def issue_settlement_if_ready(cash: dict, rec: dict) -> bool:
    """Check the frozen list; issue iff every shift is VERIFIED & unoccupied.

    Returns True when the settlement is ISSUED after this call.
    """
    if rec["status"] == SETTLEMENT_ISSUED:
        return True

    blockers = []
    involved_windows = sorted({r["window_id"] for r in rec["shifts"]})
    prefixes = {wid: evaluate_window_chain(cash, wid) for wid in involved_windows}

    for ref in rec["shifts"]:
        wid, seq = ref["window_id"], ref["shift_seq"]
        key = shift_key(wid, seq)
        vid = cash["shift_index"].get(key)
        if not vid:
            blockers.append({"code": "MISSING_VOUCHER", "window_id": wid,
                             "shift_seq": seq,
                             "message": f"{wid} 第 {seq} 班凭单缺交"})
            continue
        rec_v = cash["vouchers"][vid]
        if seq > prefixes[wid] or rec_v.get("verify_state") != VERIFY_VERIFIED:
            blockers.append({
                "code": "SHIFT_NOT_VERIFIED", "window_id": wid, "shift_seq": seq,
                "voucher_id": vid,
                "verify_state": rec_v.get("verify_state"),
                "verify_reasons": rec_v.get("verify_reasons", []),
                "message": f"{wid} 第 {seq} 班尚未连续可核"})
        owner = cash["settled_shifts"].get(key)
        if owner and owner != rec["settlement_id"]:
            blockers.append({"code": "ALREADY_SETTLED", "window_id": wid,
                             "shift_seq": seq, "settled_by": owner,
                             "message": f"{key} 已进入结算单 {owner}"})

    rec["blockers"] = blockers
    rec["updated_at"] = now_ms()
    if blockers:
        rec["status"] = SETTLEMENT_PENDING
        return False

    document = _build_settlement_document(rec["settlement_id"], rec["shifts"], cash)
    rec["status"] = SETTLEMENT_ISSUED
    rec["document"] = document
    rec["issued_at"] = document["issued_at"]
    for ref in rec["shifts"]:
        cash["settled_shifts"][shift_key(ref["window_id"], ref["shift_seq"])] = \
            rec["settlement_id"]
    return True


def issue_pending_settlements(cash: dict) -> list[str]:
    issued = []
    for rec in list(cash["settlements"].values()):
        if rec["status"] == SETTLEMENT_PENDING and issue_settlement_if_ready(cash, rec):
            issued.append(rec["settlement_id"])
    return issued


def register_settlement(state: dict, body: dict) -> dict:
    cash = ensure_center_cash(state)
    sid = body.get("settlement_id")
    if not isinstance(sid, str) or not sid:
        raise ApiError(400, "SETTLEMENT_ID_REQUIRED", "必须指定结算单编号")
    shifts = _normalize_shifts(body.get("shifts"))
    list_hash = content_hash({"shifts": shifts})

    existing = cash["settlements"].get(sid)
    if existing is not None:
        if existing.get("list_hash") != list_hash:
            raise ApiError(409, "SETTLEMENT_LIST_MISMATCH",
                           f"结算单 {sid} 已按原清单签发/登记，改清单必须拒绝",
                           settlement_id=sid,
                           original_shifts=existing["shifts"],
                           received_shifts=shifts)
        # 同编号同清单：重取结果；顺便再尝试签发（补齐凭单后可能自动签发）。
        issue_settlement_if_ready(cash, existing)
        return {"ok": True, "duplicate": True, "settlement": _settlement_view(existing)}

    rec = {
        "settlement_id": sid,
        "list_hash": list_hash,
        "shifts": shifts,
        "status": SETTLEMENT_PENDING,
        "blockers": [],
        "document": None,
        "created_at": now_ms(),
        "updated_at": now_ms(),
        "issued_at": None,
    }
    cash["settlements"][sid] = rec
    issue_settlement_if_ready(cash, rec)
    return {"ok": True, "duplicate": False, "settlement": _settlement_view(rec)}


def get_settlement(state: dict, sid: str) -> dict:
    cash = ensure_center_cash(state)
    rec = cash["settlements"].get(sid)
    if rec is None:
        raise ApiError(404, "SETTLEMENT_NOT_FOUND", sid)
    return {"ok": True, "settlement": _settlement_view(rec)}


def list_settlements(state: dict) -> dict:
    cash = ensure_center_cash(state)
    recs = sorted(cash["settlements"].values(), key=lambda r: r.get("created_at", 0))
    return {"ok": True, "settlements": [_settlement_view(r) for r in recs]}


def reissue_settlement(state: dict, sid: str) -> dict:
    cash = ensure_center_cash(state)
    rec = cash["settlements"].get(sid)
    if rec is None:
        raise ApiError(404, "SETTLEMENT_NOT_FOUND", sid)
    was_issued = rec["status"] == SETTLEMENT_ISSUED
    issue_settlement_if_ready(cash, rec)
    return {"ok": True,
            "issued_now": (not was_issued) and rec["status"] == SETTLEMENT_ISSUED,
            "settlement": _settlement_view(rec)}


def cash_recovery(state: dict) -> list[str]:
    """Center restart / periodic sweep: re-run chain checks and pending issues."""
    cash = ensure_center_cash(state)
    for wid in {v["voucher"].get("window_id") for v in cash["vouchers"].values()}:
        evaluate_window_chain(cash, wid)
    return issue_pending_settlements(cash)
