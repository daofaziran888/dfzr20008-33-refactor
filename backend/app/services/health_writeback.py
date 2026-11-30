"""健康档案回写中心：收拢上门探访与定期体检共用的来源处理回执校核。

两类记录（上门探访 home_visit、定期体检 health_check）仍通过各自的业务入口
送档，本模块只收拢双方共用的能力：

- 回执台账：每次档案回写先登记「在途」回执，来源端确认后才变为「已确认」；
  档案变更与来源确认因此可以分离，支持“先落档、回执迟到”的中断场景。
- 来源校核：回执按 (来源类型, 来源记录编号) 唯一匹配，体检关联不接受探访编号，
  探访关单也不得拿体检的在途回写充当探访已归档。
- 幂等：同一来源记录重试只返回原回执，不重复追加档案内容。
- 随访名额：同一老人同一天仅一次随访，仅已确认回执可以申领；先兑现者占用当天，
  另一来源只能顺延到下一可用时段。

回执与名额保存在 store 的内部表（下划线前缀）中，随种子数据一起重置，
不计入 18 个业务模块，也不写入健康档案行本身——既有非结构化备注的读取与
显示口径保持不变。
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from app.store import store

SOURCE_HEALTH_CHECK = "health_check"
SOURCE_HOME_VISIT = "home_visit"

RECEIPT_TABLE = "_writeback_receipt"
BOOKING_TABLE = "_followup_booking"

RECEIPT_IN_FLIGHT = "在途"
RECEIPT_CONFIRMED = "已确认"

VALID_SOURCES = (SOURCE_HEALTH_CHECK, SOURCE_HOME_VISIT)
SOURCE_LABELS = {
    SOURCE_HEALTH_CHECK: "定期体检",
    SOURCE_HOME_VISIT: "上门探访",
}


class HealthWritebackService:
    """档案回写回执与随访名额的统一登记、校核组件。"""

    # ------------------------------------------------------------------
    # 内部表访问
    # ------------------------------------------------------------------

    def _receipts(self) -> list[dict[str, Any]]:
        return store.rows(RECEIPT_TABLE)

    def _bookings(self) -> list[dict[str, Any]]:
        return store.rows(BOOKING_TABLE)

    @staticmethod
    def _next_id(rows: list[dict[str, Any]]) -> int:
        return max((int(row.get("id", 0)) for row in rows), default=0) + 1

    # ------------------------------------------------------------------
    # 回执登记与查询
    # ------------------------------------------------------------------

    def find_receipt(self, source: str, source_id: int) -> dict[str, Any] | None:
        """按来源类型 + 来源编号精确匹配回执；类型不符视为不存在。"""
        for receipt in self._receipts():
            if receipt.get("source") == source and int(receipt.get("source_id", 0)) == source_id:
                return receipt
        return None

    def register_writeback(
        self,
        *,
        source: str,
        source_id: int,
        health_file_id: int,
        elder_id: int | None,
        field: str,
        appended_text: str,
    ) -> tuple[dict[str, Any], bool]:
        """登记一笔回写回执。

        返回 (回执, 是否新建)。同一来源记录重复送档时返回原回执，
        调用方据此跳过档案追加，保证重试不重复写入。
        """
        if source not in VALID_SOURCES:
            raise ValueError(f"未知回写来源：{source}")

        existing = self.find_receipt(source, source_id)
        if existing is not None:
            return existing, False

        receipts = self._receipts()
        receipt = {
            "id": self._next_id(receipts),
            "source": source,
            "source_id": source_id,
            "health_file_id": health_file_id,
            "elder_id": elder_id,
            "field": field,
            "appended_text": appended_text,
            "status": RECEIPT_IN_FLIGHT,
            "write_seq": len(receipts) + 1,
            "confirm_seq": None,
        }
        receipts.append(receipt)
        return receipt, True

    def confirm_writeback(
        self, source: str, source_id: int
    ) -> tuple[dict[str, Any] | None, str]:
        """确认来源回写回执。来源类型与编号必须同时匹配，否则校核失败。"""
        if source not in VALID_SOURCES:
            return None, f"未知回写来源：{source}"

        receipt = self.find_receipt(source, source_id)
        if receipt is None:
            # 编号存在但属于另一来源：明确指出来源不符，避免跨来源串用。
            other = next(
                (r for r in self._receipts() if int(r.get("source_id", 0)) == source_id),
                None,
            )
            if other is not None:
                other_label = SOURCE_LABELS.get(other["source"], other["source"])
                if source == SOURCE_HEALTH_CHECK:
                    return None, (
                        f"来源回执校核失败：编号 {source_id} 属于{other_label}回写，"
                        "体检关联不接受探访编号"
                    )
                return None, (
                    f"来源回执校核失败：编号 {source_id} 属于{other_label}回写，"
                    "探访关单不接受体检编号"
                )
            return None, f"未找到{SOURCE_LABELS[source]}编号 {source_id} 的回写回执"

        if receipt["status"] == RECEIPT_CONFIRMED:
            return receipt, "回写回执已确认，重复确认已忽略"

        receipt["status"] = RECEIPT_CONFIRMED
        receipt["confirm_seq"] = sum(
            1 for r in self._receipts() if r["status"] == RECEIPT_CONFIRMED
        )
        return receipt, f"{SOURCE_LABELS[source]}回写回执已确认"

    def require_confirmed(
        self, source: str, source_id: int, *, action: str
    ) -> tuple[dict[str, Any] | None, str]:
        """供关单/排期调用：回执必须存在且已确认，否则返回失败原因。"""
        receipt = self.find_receipt(source, source_id)
        if receipt is None:
            return None, (
                f"{SOURCE_LABELS.get(source, source)}编号 {source_id} "
                f"缺少本次回写回执，不能{action}"
            )
        if receipt["status"] != RECEIPT_CONFIRMED:
            return None, (
                f"{SOURCE_LABELS.get(source, source)}编号 {source_id} 的回写回执仍为"
                f"「{RECEIPT_IN_FLIGHT}」，来源归档确认到达前不能{action}"
            )
        return receipt, ""

    def list_receipts(
        self,
        *,
        health_file_id: int | None = None,
        source: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = self._receipts()
        if health_file_id is not None:
            rows = [r for r in rows if r.get("health_file_id") == health_file_id]
        if source is not None:
            rows = [r for r in rows if r.get("source") == source]
        if status is not None:
            rows = [r for r in rows if r.get("status") == status]
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # 随访名额
    # ------------------------------------------------------------------

    def _slot_taken(self, elder_id: int, slot_date_text: str) -> dict[str, Any] | None:
        for booking in self._bookings():
            if int(booking.get("elder_id", 0)) == elder_id and \
                    booking.get("slot_date") == slot_date_text:
                return booking
        return None

    @staticmethod
    def _shift_date(slot_date_text: str, days: int) -> str:
        return (date.fromisoformat(slot_date_text) + timedelta(days=days)).isoformat()

    def next_available_date(self, elder_id: int, slot_date_text: str) -> str:
        """从指定日期起向后找第一个未被该老人占用的日期。"""
        candidate = slot_date_text
        for _ in range(366):
            if self._slot_taken(elder_id, candidate) is None:
                return candidate
            candidate = self._shift_date(candidate, 1)
        return candidate

    def reserve_followup_slot(
        self,
        *,
        elder_id: int,
        slot_date_text: str,
        source: str,
        source_id: int,
        receipt: dict[str, Any],
        slot: str = "上午",
        allow_defer: bool = False,
    ) -> dict[str, Any]:
        """申领同一老人当天唯一的随访名额。

        只有已确认回执可以申领；当天名额已被任一来源占用时，默认拒绝并给出
        下一可用时段，allow_defer=True 时自动顺延，确保一次随访不会办成两次。
        """
        if receipt.get("status") != RECEIPT_CONFIRMED:
            return {
                "ok": False,
                "message": (
                    f"{SOURCE_LABELS.get(source, source)}编号 {source_id} 的回写回执"
                    f"仍为「{RECEIPT_IN_FLIGHT}」，不能申领随访名额"
                ),
            }

        # 同一来源回执只能占用一次名额，重试/换日期都不能把一次随访办成两次。
        already = next(
            (b for b in self._bookings()
             if b.get("source") == source and int(b.get("source_id", 0)) == source_id),
            None,
        )
        if already is not None:
            return {
                "ok": False,
                "message": (
                    f"{SOURCE_LABELS.get(source, source)}编号 {source_id} 已占用 "
                    f"{already['slot_date']} 的随访名额，同一回执不能重复预约"
                ),
                "elder_id": elder_id,
                "existing_slot_date": already["slot_date"],
            }

        occupied = self._slot_taken(elder_id, slot_date_text)
        if occupied is not None:
            next_date = self.next_available_date(elder_id, slot_date_text)
            owner_label = SOURCE_LABELS.get(occupied["source"], occupied["source"])
            message = (
                f"老人 {elder_id} 在 {slot_date_text} 已有随访安排"
                f"（{owner_label}编号 {occupied['source_id']} 已占用当天名额），"
                "同一老人当天仅一次随访"
            )
            if not allow_defer:
                return {
                    "ok": False,
                    "message": message,
                    "elder_id": elder_id,
                    "requested_date": slot_date_text,
                    "next_available_date": next_date,
                }
            slot_date_text = next_date
            deferred = True
        else:
            deferred = False

        bookings = self._bookings()
        booking = {
            "id": self._next_id(bookings),
            "elder_id": elder_id,
            "slot_date": slot_date_text,
            "slot": slot,
            "source": source,
            "source_id": source_id,
            "receipt_id": receipt.get("id"),
            "health_file_id": receipt.get("health_file_id"),
        }
        bookings.append(booking)
        return {
            "ok": True,
            "message": (
                f"已顺延至下一可用时段 {slot_date_text} 安排随访"
                if deferred else f"已占用 {slot_date_text} 当天随访名额"
            ),
            "elder_id": elder_id,
            "slot_date": slot_date_text,
            "slot": slot,
            "deferred": deferred,
            "source": source,
            "source_id": source_id,
            "booking_id": booking["id"],
        }

    def list_bookings(self, *, elder_id: int | None = None) -> list[dict[str, Any]]:
        rows = self._bookings()
        if elder_id is not None:
            rows = [r for r in rows if int(r.get("elder_id", 0)) == elder_id]
        return [dict(r) for r in rows]


writeback_service = HealthWritebackService()
