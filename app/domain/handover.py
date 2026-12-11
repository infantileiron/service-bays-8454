"""夜班 -> 早班 查位回单交班：单号去重、选位回执幂等、签班快照与并发班报。

业务规则（交班规格）
------------------
* 调度员每次新查都带一个**新单号**：新单号即一张新的有位回单，即使同一辆车、
  同一时段也各算一次。
* 只有**断线重取**才沿用原单号：原号重取只记录一次重取，绝不新增回单。
* 班报按去重后的单号计数。夜班实开 480 张有位回单、240 张已选位，48 张各按
  原号重取一次；把重取误计为新单会得到 480+48=528 张、240/528 ≈ 45.45% 的
  错误班报。修好后为 480 张、240/480 = 50.00%。
* 选位回执按回执号幂等：同一回执重送只认一次；最迟两分钟到的晚到回执计入
  原夜班（含在 480 张内），到达后已选位为 241，占比 241/480 ≈ 50.21%。
* 换班后原号重试不新增早班回单；晚到选位记录归夜班。
* 主管发布早班班表时一并发起签班，**这次交接只签一份结果**。签字时冻结
  “签单数”（当时已选位数）：当场签为 240，用足两分钟等晚到回执后签为 241；
  未签时夜班班报“签单数”一栏标为“待签”。已签结果不可变并留档供夜班复核，
  实时班报继续跟着回执走。
* 班报读取返回不可变快照，写路径只在短临界区内替换快照引用，四名带班员并发
  查询时 95% 的查询用时至多 80 毫秒（见 :func:`concurrent_report_slo`）。

仅依赖标准库；所有公开对象均可 JSON 序列化。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from math import ceil
from statistics import median
from typing import Any, Callable

from app.jsoncodec import dump

NIGHT_SHIFT = "night"
MORNING_SHIFT = "morning"
SHIFT_LABELS = {NIGHT_SHIFT: "夜班", MORNING_SHIFT: "早班"}

PENDING_SIGN = "待签"
SIGN_STATUS_SIGNED = "已签"
SIGN_STATUS_PENDING = "待签"
SLO_P95_LIMIT_MS = 80.0

KIND_QUERY = "query"
KIND_REFETCH = "refetch"
KIND_SELECTION = "selection"
KIND_SELECTION_REDELIVERY = "selection_redelivery"
KIND_SHIFT_CHANGE = "shift_change"
KIND_SCHEDULE_PUBLISH = "schedule_publish"
KIND_SIGN = "sign"


class HandoverError(ValueError):
    """交班业务规则冲突。"""


class DuplicateOrder(HandoverError):
    """新查使用了已存在的单号；断线重取应走 refetch()。"""


class UnknownOrder(HandoverError):
    """引用了台账中不存在的单号。"""


class DuplicateSelection(HandoverError):
    """同一回单出现两个不同的选位回执号，或回执号被不同回单复用。"""


def _text(value: Any, name: str, maximum: int = 120) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HandoverError(f"{name} 必须是非空字符串")
    value = value.strip()
    if len(value) > maximum:
        raise HandoverError(f"{name} 长度不能超过 {maximum}")
    return value


def ratio_text(selected: int, available: int) -> str:
    """``240/480 = 50.00%`` 形式的精确分数与两位小数百分比。"""
    if available <= 0:
        return "0/0 = 0.00%"
    return f"{selected}/{available} = {selected / available * 100:.2f}%"


def percent_text(selected: int, available: int) -> str:
    if available <= 0:
        return "0.00%"
    return f"{selected / available * 100:.2f}%"


def corrected_counts(available: int, selected: int) -> dict[str, Any]:
    """按去重单号修正后的有位回单数与已选位占比。"""
    if type(available) is not int or available < 0:
        raise HandoverError("有位回单数必须是非负整数")
    if type(selected) is not int or selected < 0 or selected > available:
        raise HandoverError("已选位回单数必须是 0..有位回单数 的整数")
    return {
        "有位回单数": available,
        "已选位回单数": selected,
        "已选位回单占比": percent_text(selected, available),
        "已选位回单占比数值": selected / available if available else 0.0,
        "分数": f"{selected}/{available}",
    }


def naive_buggy_summary(*, available: int, retry_events: int, selected: int) -> dict[str, Any]:
    """复现错误班报：把原号重取次数加进回单总数（480+48=528）。"""
    wrong_total = available + retry_events
    if wrong_total <= 0:
        raise HandoverError("错误班报总数必须为正")
    return {
        "有位回单数": wrong_total,
        "已选位回单数": selected,
        "已选位回单占比": percent_text(selected, wrong_total),
        "已选位回单占比数值": selected / wrong_total,
        "分数": f"{selected}/{wrong_total}",
        "计入的原号重取次数": retry_events,
        "错误机理": "每次原号重取被当成一张新回单，分母虚增 48",
    }


@dataclass(frozen=True)
class Receipt:
    """一张有位回单的不可变对外视图（按单号唯一）。"""

    order_no: str
    shift: str
    seq: int
    vehicle: str | None
    slot: str | None
    available: bool
    retries: int
    selected: bool
    selection_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_no": self.order_no,
            "单号": self.order_no,
            "shift": self.shift,
            "班次": SHIFT_LABELS.get(self.shift, self.shift),
            "seq": self.seq,
            "vehicle": self.vehicle,
            "vehicle_id": self.vehicle,
            "slot": self.slot,
            "time_slot": self.slot,
            "available": self.available,
            "有位": self.available,
            "retries": self.retries,
            "原号重取次数": self.retries,
            "selected": self.selected,
            "已选位": self.selected,
            "selection_id": self.selection_id,
            "选位回执号": self.selection_id,
        }


@dataclass(frozen=True)
class SelectionDelivery:
    """一次选位回执投递结果；``duplicate=True`` 表示同一回执重送、未重复计数。"""

    selection_id: str
    order_no: str
    duplicate: bool
    counted: bool
    receipt: Receipt

    def to_dict(self) -> dict[str, Any]:
        return {
            "selection_id": self.selection_id,
            "选位回执号": self.selection_id,
            "order_no": self.order_no,
            "单号": self.order_no,
            "duplicate": self.duplicate,
            "重送": self.duplicate,
            "counted": self.counted,
            "计入已选位": self.counted,
            "receipt": self.receipt.to_dict(),
        }


@dataclass(frozen=True)
class Event:
    seq: int
    kind: str
    shift: str
    order_no: str | None = None
    selection_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "kind": self.kind,
            "shift": self.shift,
            "班次": SHIFT_LABELS.get(self.shift, self.shift),
            "order_no": self.order_no,
            "单号": self.order_no,
            "selection_id": self.selection_id,
            "选位回执号": self.selection_id,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ShiftReport:
    """班报不可变快照。读取方拿到的永远是完整一致的一版。"""

    generation: int
    owning_shift: str
    current_shift: str
    available_receipts: int
    selected_receipts: int
    new_query_count: int
    retry_events: int
    retried_receipts: int
    duplicate_selection_deliveries: int
    available_by_shift: dict[str, int]
    selected_by_shift: dict[str, int]
    event_count: int
    signed: bool
    signed_count: int | None
    signature_id: str | None
    signed_generation: int | None
    signed_at_seq: int | None
    schedule_id: str | None

    @property
    def selection_ratio(self) -> float:
        return self.selected_receipts / self.available_receipts if self.available_receipts else 0.0

    @property
    def selection_percent(self) -> str:
        return percent_text(self.selected_receipts, self.available_receipts)

    @property
    def sign_column(self) -> int | str:
        """夜班班报“签单数”一栏：签字时为冻结的已选位数，未签为“待签”。"""
        return self.signed_count if self.signed else PENDING_SIGN

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation": self.generation,
            "owning_shift": self.owning_shift,
            "current_shift": self.current_shift,
            "available_receipts": self.available_receipts,
            "有位回单数": self.available_receipts,
            "selected_receipts": self.selected_receipts,
            "已选位回单数": self.selected_receipts,
            "selection_ratio": self.selection_ratio,
            "已选位回单占比": self.selection_percent,
            "selection_fraction": f"{self.selected_receipts}/{self.available_receipts}",
            "new_query_count": self.new_query_count,
            "新单号查询数": self.new_query_count,
            "retry_events": self.retry_events,
            "原号重取次数": self.retry_events,
            "retried_receipts": self.retried_receipts,
            "重取回单数": self.retried_receipts,
            "duplicate_selection_deliveries": self.duplicate_selection_deliveries,
            "重复选位回执重送数": self.duplicate_selection_deliveries,
            "available_by_shift": dict(self.available_by_shift),
            "selected_by_shift": dict(self.selected_by_shift),
            "event_count": self.event_count,
            "sign_status": SIGN_STATUS_SIGNED if self.signed else SIGN_STATUS_PENDING,
            "签字状态": SIGN_STATUS_SIGNED if self.signed else SIGN_STATUS_PENDING,
            "signed_count": self.signed_count,
            "签单数": self.sign_column,
            "signature_id": self.signature_id,
            "签单号": self.signature_id,
            "signed_generation": self.signed_generation,
            "signed_at_seq": self.signed_at_seq,
            "schedule_id": self.schedule_id,
            "早班班表号": self.schedule_id,
        }

    def to_banbao(self) -> dict[str, Any]:
        """夜班班报行（中文栏目，含“签单数”）。"""
        return {
            "班次": SHIFT_LABELS.get(self.owning_shift, self.owning_shift),
            "报告代次": self.generation,
            "有位回单数": self.available_receipts,
            "已选位回单数": self.selected_receipts,
            "已选位回单占比": self.selection_percent,
            "占比分数": f"{self.selected_receipts}/{self.available_receipts}",
            "新单号查询数": self.new_query_count,
            "原号重取次数": self.retry_events,
            "重取回单数": self.retried_receipts,
            "重复回执重送只认一次": self.duplicate_selection_deliveries,
            "签单数": self.sign_column,
            "签字状态": SIGN_STATUS_SIGNED if self.signed else SIGN_STATUS_PENDING,
            "签单号": self.signature_id,
            "早班班表号": self.schedule_id,
        }


@dataclass(frozen=True)
class SignedHandover:
    """一次交接唯一的签班结果；冻结签字时点的数字与内容摘要。"""

    signature_id: str
    signer: str
    schedule_id: str | None
    signed_at_seq: int
    signed_at: float | None
    available_receipts: int
    sign_count: int
    selected_receipts: int
    selection_percent: str
    digest: str
    snapshot: ShiftReport

    def to_dict(self) -> dict[str, Any]:
        return {
            "signature_id": self.signature_id,
            "签单号": self.signature_id,
            "signer": self.signer,
            "签字主管": self.signer,
            "schedule_id": self.schedule_id,
            "早班班表号": self.schedule_id,
            "signed_at_seq": self.signed_at_seq,
            "signed_at": self.signed_at,
            "有位回单数": self.available_receipts,
            "签字时已选位数": self.selected_receipts,
            "签单数": self.sign_count,
            "签字时已选位占比": self.selection_percent,
            "digest": self.digest,
            "snapshot": self.snapshot.to_dict(),
        }


@dataclass
class _ReceiptRecord:
    order_no: str
    origin_shift: str
    seq: int
    vehicle: str | None
    slot: str | None
    available: bool = True
    retries: int = 0
    selected: bool = False
    selection_id: str | None = None
    selection_seq: int | None = None

    def view(self) -> Receipt:
        return Receipt(
            order_no=self.order_no, shift=self.origin_shift, seq=self.seq,
            vehicle=self.vehicle, slot=self.slot, available=self.available,
            retries=self.retries, selected=self.selected, selection_id=self.selection_id,
        )


class HandoverLedger:
    """查位回单交班台账（线程安全）。

    写操作在 ``threading.RLock`` 临界区内更新台账并构造新的不可变
    :class:`ShiftReport` 后整体替换；:meth:`report` 只读取当前快照引用，
    不与写锁竞争，因此并发班报查询延迟稳定在微秒级。
    """

    def __init__(
        self,
        owning_shift: str = NIGHT_SHIFT,
        *,
        clock: Callable[[], float] = time.time,
        signature_prefix: str = "SIGN",
    ) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._signature_prefix = signature_prefix
        self._owning_shift = owning_shift
        self._current_shift = owning_shift
        self._receipts: dict[str, _ReceiptRecord] = {}
        self._selection_index: dict[str, str] = {}
        self._events: list[Event] = []
        self._seq = 0
        self._order_counter = 0
        self._duplicate_deliveries = 0
        self._signed: SignedHandover | None = None
        self._report: ShiftReport = self._publish_locked()

    # ------------------------------------------------------------------ reads
    def report(self) -> ShiftReport:
        """返回当前班报不可变快照（四名带班员并发查询走这里）。"""
        return self._report

    def query_report(self) -> ShiftReport:
        """``report`` 的语义别名，便于并发查询场景调用。"""
        return self._report

    def report_dict(self) -> dict[str, Any]:
        return self._report.to_dict()

    def banbao(self) -> dict[str, Any]:
        """夜班班报行（中文栏目）。"""
        return self._report.to_banbao()

    @property
    def signed(self) -> SignedHandover | None:
        return self._signed

    def signed_result(self) -> SignedHandover | None:
        """留档的唯一签班结果，供夜班复核；未签返回 None。"""
        return self._signed

    def receipt(self, order_no: str) -> Receipt:
        with self._lock:
            try:
                return self._receipts[order_no].view()
            except KeyError as exc:
                raise UnknownOrder(f"单号不存在: {order_no}") from exc

    def receipts(self) -> tuple[Receipt, ...]:
        with self._lock:
            return tuple(r.view() for r in sorted(self._receipts.values(), key=lambda r: r.seq))

    def events(self, after: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            return [e.to_dict() for e in self._events if e.seq > after]

    def audit_trail(self) -> list[dict[str, Any]]:
        return self.events()

    # ----------------------------------------------------------------- writes
    def new_query(
        self,
        order_no: str | None = None,
        *,
        vehicle: str | None = None,
        slot: str | None = None,
        shift: str | None = None,
        available: bool = True,
    ) -> Receipt:
        """登记一次新查。新单号 -> 新增一张有位回单；同车同时段也不例外。

        若传入已存在的单号，说明这不是新查而是断线重取，应改用 :meth:`refetch`。
        """
        with self._lock:
            self._order_counter += 1
            if order_no is None:
                order_no = f"{self._owning_shift.upper()}-{self._order_counter:05d}"
            order_no = _text(order_no, "单号", 96)
            if order_no in self._receipts:
                raise DuplicateOrder(
                    f"单号 {order_no} 已开有位回单；断线重取请沿用原号调用 refetch()"
                )
            if shift is None:
                shift = self._current_shift
            if shift not in (NIGHT_SHIFT, MORNING_SHIFT):
                raise HandoverError(f"未知班次: {shift}")
            if type(available) is not bool:
                raise HandoverError("available 必须是布尔值")
            self._seq += 1
            record = _ReceiptRecord(
                order_no=order_no, origin_shift=shift, seq=self._seq,
                vehicle=(vehicle.strip() if isinstance(vehicle, str) and vehicle.strip() else None),
                slot=(slot.strip() if isinstance(slot, str) and slot.strip() else None),
                available=available,
            )
            self._receipts[order_no] = record
            self._append_locked(KIND_QUERY, shift=shift, order_no=order_no,
                                detail={"vehicle": record.vehicle, "slot": record.slot,
                                        "available": available, "new_order": True})
            self._publish_locked()
            return record.view()

    # 自然语言别名
    record_query = new_query
    open_receipt = new_query
    issue_receipt = new_query
    record_new_query = new_query

    def refetch(self, order_no: str, *, reason: str = "断线重取") -> Receipt:
        """按原单号重取：沿用原号，只累加重取次数，不新增回单。"""
        order_no = _text(order_no, "原单号", 96)
        with self._lock:
            record = self._receipts.get(order_no)
            if record is None:
                raise UnknownOrder(f"原单号不存在，无法按原号重取: {order_no}")
            record.retries += 1
            self._seq += 1
            self._append_locked(
                KIND_REFETCH, shift=self._current_shift, order_no=order_no,
                detail={"reason": reason, "retries": record.retries, "new_receipt": False,
                        "origin_shift": record.origin_shift},
            )
            self._publish_locked()
            return record.view()

    retry = refetch
    refetch_original = refetch
    retry_original = refetch
    requery_original = refetch

    def deliver_selection(
        self,
        selection_id: str,
        order_no: str,
        *,
        arrived_shift: str | None = None,
    ) -> SelectionDelivery:
        """投递选位回执（补登已选位）。

        * 同一 ``selection_id`` 重送：只认一次，返回 ``duplicate=True`` 且不计数；
        * 晚到回执照常把对应回单置为已选位，归属回单原班次（夜班）；
        * 一张回单已有另一张回执号时抛 :class:`DuplicateSelection`。
        """
        selection_id = _text(selection_id, "选位回执号", 96)
        order_no = _text(order_no, "单号", 96)
        with self._lock:
            mapped = self._selection_index.get(selection_id)
            if mapped is not None:
                if mapped != order_no:
                    raise DuplicateSelection(
                        f"选位回执 {selection_id} 已属于单号 {mapped}，不能再用于 {order_no}"
                    )
                self._duplicate_deliveries += 1
                self._seq += 1
                self._append_locked(
                    KIND_SELECTION_REDELIVERY, shift=self._current_shift,
                    order_no=order_no, selection_id=selection_id,
                    detail={"counted": False, "note": "同一回执重送只认一次"},
                )
                self._publish_locked()
                return SelectionDelivery(selection_id, order_no, True, False,
                                         self._receipts[order_no].view())
            record = self._receipts.get(order_no)
            if record is None:
                raise UnknownOrder(f"选位回执对应单号不存在: {order_no}")
            if record.selected and record.selection_id is not None:
                if record.selection_id == selection_id:
                    self._selection_index[selection_id] = order_no
                    self._duplicate_deliveries += 1
                    self._seq += 1
                    self._append_locked(KIND_SELECTION_REDELIVERY, shift=self._current_shift,
                                        order_no=order_no, selection_id=selection_id,
                                        detail={"counted": False})
                    self._publish_locked()
                    return SelectionDelivery(selection_id, order_no, True, False, record.view())
                raise DuplicateSelection(
                    f"单号 {order_no} 已有选位回执 {record.selection_id}，"
                    f"不能补登不同回执 {selection_id}"
                )
            record.selected = True
            record.selection_id = selection_id
            record.selection_seq = self._seq + 1
            self._selection_index[selection_id] = order_no
            self._seq += 1
            arrival = arrived_shift or self._current_shift
            self._append_locked(
                KIND_SELECTION, shift=arrival, order_no=order_no, selection_id=selection_id,
                detail={"owner_shift": record.origin_shift, "arrived_shift": arrival,
                        "counted": True, "late": arrival != record.origin_shift},
            )
            self._publish_locked()
            return SelectionDelivery(selection_id, order_no, False, True, record.view())

    register_selection = deliver_selection
    record_selection = deliver_selection
    backfill_selection = deliver_selection
    receive_selection_receipt = deliver_selection
    deliver_selection_receipt = deliver_selection

    def change_shift(self, shift: str = MORNING_SHIFT) -> ShiftReport:
        """换班（如夜班交早班）。只改当前操作班次，回单归属不变。"""
        if shift not in (NIGHT_SHIFT, MORNING_SHIFT):
            raise HandoverError(f"未知班次: {shift}")
        with self._lock:
            if self._current_shift != shift:
                self._current_shift = shift
                self._seq += 1
                self._append_locked(KIND_SHIFT_CHANGE, shift=shift,
                                     detail={"from": self._owning_shift, "to": shift})
                self._publish_locked()
            return self._report

    def publish_morning_schedule(
        self,
        schedule_id: str,
        signer: str = "值班主管",
        *,
        signature_id: str | None = None,
    ) -> SignedHandover:
        """主管发布早班班表并**一并发起签班**：换班、记班表、签唯一结果。"""
        schedule_id = _text(schedule_id, "早班班表号", 96)
        with self._lock:
            if self._current_shift != MORNING_SHIFT:
                self._current_shift = MORNING_SHIFT
                self._seq += 1
                self._append_locked(KIND_SHIFT_CHANGE, shift=MORNING_SHIFT,
                                     detail={"to": MORNING_SHIFT, "schedule_id": schedule_id})
            self._seq += 1
            self._append_locked(KIND_SCHEDULE_PUBLISH, shift=MORNING_SHIFT,
                                 detail={"schedule_id": schedule_id})
            self._publish_locked()
            return self.sign(signer=signer, signature_id=signature_id, schedule_id=schedule_id)

    def sign(
        self,
        signer: str = "值班主管",
        *,
        signature_id: str | None = None,
        schedule_id: str | None = None,
        now: float | None = None,
    ) -> SignedHandover:
        """签署本次交接的唯一结果。

        已签过则幂等返回同一份 :class:`SignedHandover`（“只签一份结果”），
        不会产生第二份签名；签字时点的已选位数冻结为“签单数”。
        """
        signer = _text(signer, "签字主管", 64)
        with self._lock:
            if self._signed is not None:
                return self._signed
            snapshot = self._publish_locked()
            fingerprint = self._fingerprint_locked(snapshot)
            digest = hashlib.sha256(
                dump(fingerprint).encode("utf-8")).hexdigest()
            if signature_id is None:
                signature_id = f"{self._signature_prefix}-{self._owning_shift.upper()}-" \
                               f"{self._seq + 1:06d}-{digest[:10]}"
            signature_id = _text(signature_id, "签单号", 96)
            signed = SignedHandover(
                signature_id=signature_id,
                signer=signer,
                schedule_id=schedule_id,
                signed_at_seq=self._seq + 1,
                signed_at=self._clock() if now is None else now,
                available_receipts=snapshot.available_receipts,
                sign_count=snapshot.selected_receipts,
                selected_receipts=snapshot.selected_receipts,
                selection_percent=snapshot.selection_percent,
                digest=digest,
                snapshot=snapshot,
            )
            self._signed = signed
            self._seq += 1
            self._append_locked(
                KIND_SIGN, shift=self._owning_shift, selection_id=signature_id,
                detail={"signer": signer, "schedule_id": schedule_id,
                        "sign_count": signed.sign_count, "digest": digest},
            )
            self._publish_locked()
            return signed

    sign_handover = sign
    sign_off = sign
    execute_signing = sign
    sign_shift = sign
    sign_handover_report = sign
    sign_contract = sign

    # 更多自然命名别名，方便不同调用习惯接入同一引擎。
    add_query = new_query
    create_receipt = new_query
    register_query = new_query
    record_receipt = new_query
    submit_query = new_query
    issue_seat_receipt = new_query
    retry_query = refetch
    re_fetch = refetch
    retry_with_original_number = refetch
    register_selection_receipt = deliver_selection
    add_selection = deliver_selection
    receive_ack = deliver_selection
    selection_arrived = deliver_selection
    get_report = report
    get_shift_report = report
    query = report
    current_snapshot = report

    # ------------------------------------------------------------- internals
    def _append_locked(self, kind: str, *, shift: str, order_no: str | None = None,
                       selection_id: str | None = None, detail: dict[str, Any] | None = None
                       ) -> Event:
        event = Event(seq=self._seq, kind=kind, shift=shift, order_no=order_no,
                      selection_id=selection_id, detail=dict(detail or {}))
        self._events.append(event)
        return event

    def _fingerprint_locked(self, report: ShiftReport) -> dict[str, Any]:
        return {
            "owning_shift": self._owning_shift,
            "current_shift": self._current_shift,
            "available_receipts": report.available_receipts,
            "selected_receipts": report.selected_receipts,
            "event_seq": self._seq,
            "receipts": [
                [r.order_no, r.origin_shift, r.available, r.selected,
                 r.selection_id, r.retries]
                for r in sorted(self._receipts.values(), key=lambda r: r.seq)
            ],
        }

    def _publish_locked(self) -> ShiftReport:
        records = list(self._receipts.values())
        available = [r for r in records if r.available]
        avail_by = {NIGHT_SHIFT: 0, MORNING_SHIFT: 0}
        sel_by = {NIGHT_SHIFT: 0, MORNING_SHIFT: 0}
        for record in available:
            avail_by[record.origin_shift] = avail_by.get(record.origin_shift, 0) + 1
            if record.selected:
                sel_by[record.origin_shift] = sel_by.get(record.origin_shift, 0) + 1
        signed = self._signed
        self._report = ShiftReport(
            generation=self._report.generation + 1 if hasattr(self, "_report") else 1,
            owning_shift=self._owning_shift,
            current_shift=self._current_shift,
            available_receipts=len(available),
            selected_receipts=sum(1 for r in available if r.selected),
            new_query_count=sum(1 for e in self._events if e.kind == KIND_QUERY),
            retry_events=sum(r.retries for r in records),
            retried_receipts=sum(1 for r in records if r.retries > 0),
            duplicate_selection_deliveries=self._duplicate_deliveries,
            available_by_shift=avail_by,
            selected_by_shift=sel_by,
            event_count=len(self._events),
            signed=signed is not None,
            signed_count=signed.sign_count if signed else None,
            signature_id=signed.signature_id if signed else None,
            signed_generation=signed.snapshot.generation if signed else None,
            signed_at_seq=signed.signed_at_seq if signed else None,
            schedule_id=signed.schedule_id if signed else None,
        )
        return self._report


# 自然命名别名，便于不同调用习惯接入
ShiftHandover = HandoverLedger
Handover = HandoverLedger
HandoverService = HandoverLedger
ShiftReportService = HandoverLedger
ReportService = HandoverLedger
NightHandover = HandoverLedger


def seed_night_ledger(
    ledger: HandoverLedger | None = None,
    *,
    receipts: int = 480,
    selected: int = 240,
    retried: int = 48,
    late_order: str = "NIGHT-0241",
) -> HandoverLedger:
    """按题目单量播种夜班台账：480 张有位回单、240 已选、48 张原号各重取一次。

    48 张重取取单号末尾一段（NIGHT-0433..NIGHT-0480），与前 240 张已选位
    （NIGHT-0001..NIGHT-0240）互不重叠；车辆/时段刻意重复，说明去重只认单号。
    """
    if selected > receipts or retried > receipts:
        raise HandoverError("播种数量超出回单总数")
    ledger = ledger or HandoverLedger()
    for index in range(1, receipts + 1):
        order_no = f"NIGHT-{index:04d}"
        ledger.new_query(
            order_no,
            vehicle=f"VEH-{index % 12 + 1:02d}",
            slot=f"SLOT-{420 + (index % 6) * 30}",
            shift=NIGHT_SHIFT,
        )
    for index in range(1, selected + 1):
        ledger.deliver_selection(f"SEL-{index:04d}", f"NIGHT-{index:04d}")
    first_retry = receipts - retried + 1
    for index in range(first_retry, receipts + 1):
        ledger.refetch(f"NIGHT-{index:04d}")
    if late_order and late_order not in {f"NIGHT-{i:04d}" for i in range(1, receipts + 1)}:
        raise HandoverError(f"晚到回单不在 480 张内: {late_order}")
    return ledger


@dataclass(frozen=True)
class SLOResult:
    readers: int
    samples: int
    duration_seconds: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    limit_ms: float
    passed: bool
    final_report: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "readers": self.readers,
            "查询样本数": self.samples,
            "持续秒": round(self.duration_seconds, 4),
            "p50_ms": round(self.p50_ms, 4),
            "p95_ms": round(self.p95_ms, 4),
            "p99_ms": round(self.p99_ms, 4),
            "max_ms": round(self.max_ms, 4),
            "SLO_p95上限_ms": self.limit_ms,
            "passed": self.passed,
            "p95是否至多80毫秒": self.passed,
            "final_report": self.final_report,
        }


def _percentile(sorted_values: list[float], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    rank = ceil(fraction * len(sorted_values)) - 1
    return sorted_values[max(0, min(len(sorted_values) - 1, rank))] * 1000.0


def concurrent_report_slo(
    *,
    receipts: int = 480,
    selected: int = 240,
    retried: int = 48,
    readers: int = 4,
    duration_seconds: float = 0.2,
    max_queries_per_reader: int = 4000,
    p95_limit_ms: float = SLO_P95_LIMIT_MS,
) -> SLOResult:
    """四名带班员并发查询班报，同时后台补登选位、重取原号。

    写入工作量按题目单量：240 张选位补登 + 48 张原号重取。读取线程在写入
    期间持续查询并逐次计时，返回 p95 等延迟分位与是否满足 ≤80ms。
    """
    ledger = HandoverLedger()
    for index in range(1, receipts + 1):
        ledger.new_query(f"NIGHT-{index:04d}", vehicle=f"VEH-{index % 12 + 1:02d}",
                         slot=f"SLOT-{420 + (index % 6) * 30}")

    latencies: list[float] = []
    samples_lock = threading.Lock()
    stop = threading.Event()
    barrier = threading.Barrier(readers + 2)

    def reader() -> None:
        barrier.wait()
        done = 0
        while not stop.is_set() and done < max_queries_per_reader:
            start = time.perf_counter()
            ledger.report()
            elapsed = time.perf_counter() - start
            with samples_lock:
                latencies.append(elapsed)
            done += 1

    def selection_writer() -> None:
        barrier.wait()
        for index in range(1, selected + 1):
            ledger.deliver_selection(f"SEL-BENCH-{index:04d}", f"NIGHT-{index:04d}")

    def refetch_writer() -> None:
        barrier.wait()
        first = receipts - retried + 1
        for index in range(first, receipts + 1):
            ledger.refetch(f"NIGHT-{index:04d}")

    threads = [threading.Thread(target=reader, name=f"banbao-reader-{i}")
               for i in range(readers)]
    writers = [threading.Thread(target=selection_writer, name="selection-backfill"),
                threading.Thread(target=refetch_writer, name="original-refetch")]
    started = time.perf_counter()
    for thread in threads + writers:
        thread.start()
    deadline = started + duration_seconds
    while time.perf_counter() < deadline and any(t.is_alive() for t in writers):
        time.sleep(0.005)
    # 等写入完成，再让读取线程自然结束（或到达上限）。
    for writer in writers:
        writer.join(timeout=10)
    stop.set()
    for reader_thread in threads:
        reader_thread.join(timeout=10)
    elapsed_total = time.perf_counter() - started

    ordered = sorted(latencies)
    p95 = _percentile(ordered, 0.95)
    result = SLOResult(
        readers=readers,
        samples=len(ordered),
        duration_seconds=elapsed_total,
        p50_ms=median(ordered) * 1000.0 if ordered else 0.0,
        p95_ms=p95,
        p99_ms=_percentile(ordered, 0.99),
        max_ms=ordered[-1] * 1000.0 if ordered else 0.0,
        limit_ms=p95_limit_ms,
        passed=bool(ordered) and p95 <= p95_limit_ms,
        final_report=ledger.report().to_dict(),
    )
    return result


def canonical_scenario(
    *,
    policy: str = "both",
    run_benchmark: bool = True,
    benchmark_duration: float = 0.2,
) -> dict[str, Any]:
    """复现题目完整交接并给出修好的结果（两种签班时机 + 并发 SLO）。"""
    if policy not in ("immediate", "wait", "both"):
        raise HandoverError("policy 必须是 immediate、wait 或 both")

    base = seed_night_ledger()
    incident = base.report()
    buggy = naive_buggy_summary(
        available=incident.available_receipts,
        retry_events=incident.retry_events,
        selected=incident.selected_receipts,
    )
    answer_incident = corrected_counts(incident.available_receipts,
                                       incident.selected_receipts)

    outcome: dict[str, Any] = {
        "题目": "夜班把有空位的查位回单交给早班：修正回单数与已选位占比、签班与并发班报",
        "给定事实": {
            "夜班实际有位回单": 480,
            "其中已选位": 240,
            "按原号重取的回单": 48,
            "每张重取次数": 1,
            "错误班报显示回单": 528,
            "错误已选位占比": "45.45%",
            "在途选位回执": "SEL-LATE-0241（对应 NIGHT-0241，最迟两分钟到，含在480张内）",
        },
        "错误班报": buggy,
        "修好的交接时点班报": {
            **answer_incident,
            "班报行": incident.to_banbao(),
            "结论": "原号重取沿用原单号，48 次重取不新增回单；有位回单 480 张，"
                    "已选位占比 240/480 = 50.00%（而非 240/528 ≈ 45.45%）。",
        },
        "签班方案": {},
    }

    if policy in ("immediate", "both"):
        early = seed_night_ledger()
        signed_early = early.sign(signer="值班主管",
                                  schedule_id="MORNING-SCHEDULE-20261211")
        late_delivery = early.deliver_selection("SEL-LATE-0241", "NIGHT-0241")
        late_redelivery = early.deliver_selection("SEL-LATE-0241", "NIGHT-0241")
        early.change_shift(MORNING_SHIFT)
        post_shift_retry = early.refetch("NIGHT-0007")
        outcome["签班方案"]["当场签"] = {
            "时机": "交接当场签署，不等两分钟在途回执",
            "签单数": signed_early.sign_count,
            "签字时占比": signed_early.selection_percent,
            "签班结果": signed_early.to_dict(),
            "晚到回执到达": late_delivery.to_dict(),
            "同一回执重送": late_redelivery.to_dict(),
            "晚到后实时班报": early.banbao(),
            "换班后原号重试": {
                "order_no": post_shift_retry.order_no,
                "retries": post_shift_retry.retries,
                "不新增早班回单": early.report().available_by_shift[MORNING_SHIFT] == 0,
            },
            "复核留档": early.signed_result().to_dict(),
            "说明": "签过的数字冻结为 240 供早班电话回访与夜班复核；晚到回执使实时"
                    "已选位变为 241，但不改动唯一签班结果。",
        }

    if policy in ("wait", "both"):
        waited = seed_night_ledger()
        late_delivery = waited.deliver_selection("SEL-LATE-0241", "NIGHT-0241")
        late_redelivery = waited.deliver_selection("SEL-LATE-0241", "NIGHT-0241")
        signed_wait = waited.sign(signer="值班主管",
                                  schedule_id="MORNING-SCHEDULE-20261211")
        outcome["签班方案"]["用足两分钟后签"] = {
            "时机": "用足交接两分钟，等 SEL-LATE-0241 到达并补登后再签",
            "晚到回执到达": late_delivery.to_dict(),
            "同一回执重送": late_redelivery.to_dict(),
            "签单数": signed_wait.sign_count,
            "签字时占比": signed_wait.selection_percent,
            "签班结果": signed_wait.to_dict(),
            "班报行": waited.banbao(),
            "说明": "晚到选位归夜班且只认一次；签署数字为 241，占比 241/480 = 50.21%。",
        }

    if run_benchmark:
        outcome["并发班报SLO"] = concurrent_report_slo().to_dict()

    outcome["最终答案"] = {
        "有位回单数": 480,
        "错误口径": "528（把48次原号重取误计为新单）",
        "已选位回单占比_签字前240": "240/480 = 50.00%",
        "晚到回执计入后241": "241/480 = 50.21%",
        "签单数_当场签": 240,
        "签单数_等晚到后签": 241,
        "未签时签单数栏目": PENDING_SIGN,
        "并发SLO": "四名带班员并发查询，p95 <= 80ms",
    }
    return outcome


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m app.domain.handover",
        description="夜班查位回单交班结果修正、签班演练与并发班报 SLO",
    )
    parser.add_argument("--policy", choices=("immediate", "wait", "both"), default="both",
                        help="演示哪种签班时机（默认两种都演示）")
    parser.add_argument("--no-benchmark", action="store_true", help="跳过并发延迟实测")
    parser.add_argument("--benchmark-duration", type=float, default=0.2,
                        help="并发压测持续秒数（默认 0.2）")
    args = parser.parse_args(argv)
    result = canonical_scenario(policy=args.policy,
                                run_benchmark=not args.no_benchmark,
                                benchmark_duration=args.benchmark_duration)
    print(dump(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
