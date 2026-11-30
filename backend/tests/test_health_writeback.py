"""健康档案回写重构测试：来源回执校核、中断补确认、幂等与随访名额。

场景对应：
- 体检先写档案、确认中断、回执迟到；探访同时交回反馈；
- 两个入口各自校核、字段口径不变、重试不重复追加；
- 探访关单必须核验本来源回执，不能拿体检在途回写冒认；
- 同一老人当天仅一次随访，复诊与到户先到先得、另一项顺延下个时段。
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.store import store


def _new_visit(client: str, elder_id: int) -> int:
    """从照护计划 1 安排一笔探访并补上关联老人，返回探访编号。"""
    resp = client.post("/api/business/schedule-home-visit", params={
        "care_plan_id": 1, "visit_date": "2025-11-26", "visitor": "护理员-张"})
    visit_id = resp.json()["visit_id"]
    store.find("home_visit", visit_id)["关联老人ID"] = elder_id
    return visit_id


class TestTwoPhaseReceipt:
    """档案变更与来源确认分离：在途 → 已确认。"""

    def test_check_writeback_interrupted_then_late_confirmation(
            self, client: TestClient, seed_store):
        # 体检结果先落档，但体检端确认中断（confirm=false）
        resp = client.post("/api/business/update-health-from-check", params={
            "check_id": 1, "confirm": False})
        data = resp.json()
        assert data["ok"] is True
        assert data["receipt_status"] == "在途"

        # 档案已经变更，体检记录仍挂起等待来源确认
        hf = client.get("/api/health_file/1").json()
        assert "体检更新" in hf["备注说明"]
        check = client.get("/api/health_check/1").json()
        assert check["pending"] is True

        # 回执台账可查到在途回执
        receipts = client.get("/api/business/writeback-receipts", params={
            "health_file_id": 1, "source": "health_check"}).json()
        assert receipts["total"] == 1
        assert receipts["items"][0]["status"] == "在途"

        # 体检完成回执迟到，单独补送
        confirm_resp = client.post("/api/business/confirm-check-writeback",
                                   params={"check_id": 1})
        assert confirm_resp.json()["ok"] is True
        assert confirm_resp.json()["receipt_status"] == "已确认"
        assert client.get("/api/health_check/1").json()["pending"] is False

    def test_visit_writeback_interrupted_then_late_confirmation(
            self, client: TestClient, seed_store):
        visit_id = _new_visit(client, elder_id=1)
        resp = client.post("/api/business/visit-feedback-to-health", params={
            "visit_id": visit_id, "health_file_id": 1,
            "mental_state": "良好", "self_care": "完全自理",
            "abnormal_signs": "无", "confirm": False})
        data = resp.json()
        assert data["ok"] is True
        assert data["receipt_status"] == "在途"

        visit = store.find("home_visit", visit_id)
        assert visit["精神状态"] == "良好"
        assert visit["pending"] is True

        # 关单前回执仍在途，必须拒绝
        close_resp = client.post("/api/business/close-home-visit",
                                 params={"visit_id": visit_id})
        assert close_resp.json()["ok"] is False
        assert "在途" in close_resp.json()["message"]

        # 探访回写回执补送后才能关单
        client.post("/api/business/confirm-visit-writeback",
                    params={"visit_id": visit_id})
        close_resp = client.post("/api/business/close-home-visit",
                                 params={"visit_id": visit_id})
        assert close_resp.json()["ok"] is True
        assert store.find("home_visit", visit_id)["status"] == "已确认"

    def test_default_behavior_keeps_confirmed_receipt(
            self, client: TestClient, seed_store):
        """不传 confirm 时沿用旧行为：回写即确认。"""
        resp = client.post("/api/business/update-health-from-check",
                           params={"check_id": 2})
        assert resp.json()["receipt_status"] == "已确认"
        assert store.find("health_check", 2)["pending"] is False


class TestIdempotentWriteback:
    """一方重试不会重复追加另一方结果，也不会重复追加自身结果。"""

    def test_check_retry_appends_once(self, client: TestClient, seed_store):
        client.post("/api/business/update-health-from-check",
                    params={"check_id": 1, "confirm": False})
        note_after_first = store.find("health_file", 1)["备注说明"]

        # 中断后重试同一笔体检
        retry = client.post("/api/business/update-health-from-check",
                            params={"check_id": 1, "confirm": False})
        assert retry.json()["duplicate"] is True
        assert store.find("health_file", 1)["备注说明"] == note_after_first

        # 迟到确认后再重试，仍只保留一段
        client.post("/api/business/confirm-check-writeback",
                    params={"check_id": 1})
        client.post("/api/business/update-health-from-check",
                    params={"check_id": 1})
        assert store.find("health_file", 1)["备注说明"].count("体检更新") == 1

    def test_visit_retry_appends_once_and_keeps_own_field(
            self, client: TestClient, seed_store):
        visit_id = _new_visit(client, elder_id=1)
        params = {
            "visit_id": visit_id, "health_file_id": 1,
            "mental_state": "一般", "self_care": "部分自理",
            "abnormal_signs": "血压偏高 148/88", "confirm": False,
        }
        client.post("/api/business/visit-feedback-to-health", params=params)
        bp_after_first = store.find("health_file", 1)["血压记录"]

        retry = client.post("/api/business/visit-feedback-to-health",
                            params=params)
        assert retry.json()["duplicate"] is True
        assert store.find("health_file", 1)["血压记录"] == bp_after_first
        assert store.find("health_file", 1)["血压记录"].count("探访") == 1

    def test_two_sources_write_separate_fields_and_receipts(
            self, client: TestClient, seed_store):
        visit_id = _new_visit(client, elder_id=1)
        # 体检写备注说明，探访写血压记录，互不串字段
        client.post("/api/business/update-health-from-check",
                    params={"check_id": 1, "confirm": False})
        client.post("/api/business/visit-feedback-to-health", params={
            "visit_id": visit_id, "health_file_id": 1,
            "mental_state": "良好", "self_care": "完全自理",
            "abnormal_signs": "无", "confirm": False})

        hf = store.find("health_file", 1)
        assert "体检更新" in hf["备注说明"]
        assert "探访" in hf["血压记录"]
        assert "体检更新" not in hf["血压记录"]
        assert "探访" not in hf["备注说明"]

        receipts = client.get("/api/business/writeback-receipts",
                              params={"health_file_id": 1}).json()["items"]
        sources = {r["source"] for r in receipts}
        assert sources == {"health_check", "home_visit"}
        # 字段口径各自保留
        by_source = {r["source"]: r for r in receipts}
        assert by_source["health_check"]["field"] == "备注说明"
        assert by_source["home_visit"]["field"] == "血压记录"


class TestSourceIsolation:
    """体检关联不接受探访编号，探访关单不接受体检编号。"""

    def test_check_confirmation_rejects_visit_id(
            self, client: TestClient, seed_store):
        visit_id = _new_visit(client, elder_id=1)
        client.post("/api/business/visit-feedback-to-health", params={
            "visit_id": visit_id, "health_file_id": 1,
            "mental_state": "良好", "self_care": "完全自理"})

        # 拿探访编号去确认体检回执：必须校核失败
        resp = client.post("/api/business/confirm-check-writeback",
                           params={"check_id": visit_id})
        assert resp.json()["ok"] is False
        assert "探访" in resp.json()["message"]

    def test_visit_close_rejects_check_receipt(
            self, client: TestClient, seed_store):
        # 体检 1 的回执已在档（在途），探访 1 自身没有回执
        client.post("/api/business/update-health-from-check",
                    params={"check_id": 1, "confirm": False})
        resp = client.post("/api/business/close-home-visit",
                           params={"visit_id": 1})
        assert resp.json()["ok"] is False
        # 不能把体检的在途回写当成探访已归档
        assert "回执" in resp.json()["message"]

    def test_visit_confirmation_rejects_check_id(
            self, client: TestClient, seed_store):
        client.post("/api/business/update-health-from-check",
                    params={"check_id": 1, "confirm": False})
        resp = client.post("/api/business/confirm-visit-writeback",
                           params={"visit_id": 1})
        assert resp.json()["ok"] is False
        assert "体检" in resp.json()["message"]

    def test_unknown_receipt_number(self, client: TestClient, seed_store):
        resp = client.post("/api/business/confirm-check-writeback",
                           params={"check_id": 99999})
        assert resp.json()["ok"] is False


class TestEntryRequiredFields:
    """两个入口保持各自核对的对象和必填条件。"""

    def test_visit_entry_requires_mental_and_self_care(
            self, client: TestClient, seed_store):
        visit_id = _new_visit(client, elder_id=1)
        resp = client.post("/api/business/visit-feedback-to-health", params={
            "visit_id": visit_id, "health_file_id": 1,
            "mental_state": "", "self_care": ""})
        data = resp.json()
        assert data["ok"] is False
        assert "精神状态" in data["message"]
        assert "生活自理" in data["message"]
        # 必填缺失时不产生任何回执、不写档案
        assert client.get("/api/business/writeback-receipts").json()["total"] == 0

    def test_visit_entry_requires_existing_records(
            self, client: TestClient, seed_store):
        resp = client.post("/api/business/visit-feedback-to-health", params={
            "visit_id": 99999, "health_file_id": 1,
            "mental_state": "良好", "self_care": "完全自理"})
        assert resp.json()["ok"] is False
        assert "不存在" in resp.json()["message"]

    def test_check_entry_requires_linked_health_file(
            self, client: TestClient, seed_store):
        check = store.find("health_check", 1)
        check["关联健康档案ID"] = None
        resp = client.post("/api/business/update-health-from-check",
                           params={"check_id": 1})
        assert resp.json()["ok"] is False
        assert "健康档案" in resp.json()["message"]

    def test_check_entry_unknown_record(self, client: TestClient, seed_store):
        resp = client.post("/api/business/update-health-from-check",
                           params={"check_id": 99999})
        assert resp.json()["ok"] is False


class TestRemarkCompatibility:
    """已存储的非结构化备注仍按原样读取，回执机制不改变既有显示。"""

    def test_existing_remark_reads_unchanged(self, client: TestClient, seed_store):
        before = client.get("/api/health_file/1").json()["备注说明"]
        # 只读不写，内容逐字不变
        assert before == store.find("health_file", 1)["备注说明"]
        again = client.get("/api/health_file/1").json()["备注说明"]
        assert again == before

    def test_original_remark_remains_prefix_after_writebacks(
            self, client: TestClient, seed_store):
        original = store.find("health_file", 1)["备注说明"]
        client.post("/api/business/update-health-from-check",
                    params={"check_id": 1})
        assert store.find("health_file", 1)["备注说明"].startswith(original)
        # 回执数据不落到档案行内
        hf_row = set(store.find("health_file", 1).keys())
        assert not any("receipt" in key or "回执" in key for key in hf_row)

    def test_internal_tables_not_counted_as_modules(
            self, client: TestClient, seed_store):
        client.post("/api/business/update-health-from-check",
                    params={"check_id": 1})
        health = client.get("/api/health").json()
        assert health["modules"] == 18
        overview_modules = {m["name"] for m in client.get("/api/overview").json()["modules"]}
        assert "_writeback_receipt" not in overview_modules
        assert "_followup_booking" not in overview_modules


class TestFollowupQuota:
    """同一老人当天仅一次随访：复诊与到户先到先得，另一项顺延。"""

    DAY = "2025-12-03"

    def test_inflight_check_receipt_cannot_book_followup(
            self, client: TestClient, seed_store):
        # 体检回执被扣（在途），复诊不能排期
        client.post("/api/business/update-health-from-check",
                    params={"check_id": 1, "confirm": False})
        resp = client.post("/api/business/schedule-followup-from-check",
                           params={"check_id": 1, "visit_date": self.DAY})
        assert resp.json()["ok"] is False
        assert "在途" in resp.json()["message"]

    def test_followup_requires_signed_suggestion_and_application(
            self, client: TestClient, seed_store):
        # 体检 6 的复诊建议为“保持现状”但字段非空；清空后应被拒
        client.post("/api/business/update-health-from-check",
                    params={"check_id": 6})
        store.find("health_check", 6)["复诊建议"] = ""
        resp = client.post("/api/business/schedule-followup-from-check",
                           params={"check_id": 6, "visit_date": self.DAY})
        assert resp.json()["ok"] is False
        assert "复诊建议" in resp.json()["message"]

        # 探访回执已确认但家属未签到户申请
        visit_id = _new_visit(client, elder_id=10)
        client.post("/api/business/visit-feedback-to-health", params={
            "visit_id": visit_id, "health_file_id": 10,
            "mental_state": "良好", "self_care": "完全自理"})
        resp = client.post("/api/business/apply-visit-followup", params={
            "visit_id": visit_id, "visit_date": self.DAY,
            "family_signed": False})
        assert resp.json()["ok"] is False
        assert "到户申请" in resp.json()["message"]

    def test_visit_confirmed_first_takes_slot_check_defers(
            self, client: TestClient, seed_store):
        """两项反馈均已送档、仅体检回执被扣：到户先兑现，复诊顺延次日。"""
        # 体检落档但回执在途
        client.post("/api/business/update-health-from-check",
                    params={"check_id": 1, "confirm": False})
        # 探访交回反馈并拿到确认回执
        visit_id = _new_visit(client, elder_id=1)
        client.post("/api/business/visit-feedback-to-health", params={
            "visit_id": visit_id, "health_file_id": 1,
            "mental_state": "良好", "self_care": "完全自理"})

        # 体检在途时复诊排期被拒
        blocked = client.post("/api/business/schedule-followup-from-check",
                              params={"check_id": 1, "visit_date": self.DAY})
        assert blocked.json()["ok"] is False

        # 家属签署到户申请，探访侧先占用当天名额
        booked = client.post("/api/business/apply-visit-followup", params={
            "visit_id": visit_id, "visit_date": self.DAY,
            "family_signed": True})
        assert booked.json()["ok"] is True
        assert booked.json()["slot_date"] == self.DAY
        assert booked.json()["followup_type"] == "到户"

        # 补到体检回执后，复诊只能接到下个时段
        client.post("/api/business/confirm-check-writeback",
                    params={"check_id": 1})
        conflict = client.post("/api/business/schedule-followup-from-check",
                               params={"check_id": 1, "visit_date": self.DAY})
        assert conflict.json()["ok"] is False
        assert conflict.json()["next_available_date"] == "2025-12-04"

        deferred = client.post("/api/business/schedule-followup-from-check",
                               params={"check_id": 1, "visit_date": self.DAY,
                                       "allow_defer": True})
        assert deferred.json()["ok"] is True
        assert deferred.json()["deferred"] is True
        assert deferred.json()["slot_date"] == "2025-12-04"
        assert deferred.json()["followup_type"] == "复诊"

        # 当天只有一次随访，没有被办成两次
        bookings = client.get("/api/business/followup-bookings",
                              params={"elder_id": 1}).json()["items"]
        assert len(bookings) == 2
        assert [b["slot_date"] for b in bookings] == ["2025-12-03", "2025-12-04"]
        day_bookings = [b for b in bookings if b["slot_date"] == self.DAY]
        assert len(day_bookings) == 1
        assert day_bookings[0]["source"] == "home_visit"

    def test_check_confirmed_first_takes_slot_visit_defers(
            self, client: TestClient, seed_store):
        """复诊先兑现时，到户随访顺延下个时段。"""
        client.post("/api/business/update-health-from-check",
                    params={"check_id": 1})
        first = client.post("/api/business/schedule-followup-from-check",
                            params={"check_id": 1, "visit_date": self.DAY})
        assert first.json()["ok"] is True
        assert first.json()["slot_date"] == self.DAY

        visit_id = _new_visit(client, elder_id=1)
        client.post("/api/business/visit-feedback-to-health", params={
            "visit_id": visit_id, "health_file_id": 1,
            "mental_state": "一般", "self_care": "部分自理",
            "abnormal_signs": "无"})
        deferred = client.post("/api/business/apply-visit-followup", params={
            "visit_id": visit_id, "visit_date": self.DAY,
            "family_signed": True, "allow_defer": True})
        assert deferred.json()["ok"] is True
        assert deferred.json()["deferred"] is True
        assert deferred.json()["slot_date"] == "2025-12-04"

        # 再次申领同一天仍被拒，不会产生重复名额
        again = client.post("/api/business/apply-visit-followup", params={
            "visit_id": visit_id, "visit_date": self.DAY,
            "family_signed": True})
        assert again.json()["ok"] is False

    def test_receipt_can_only_book_one_slot(self, client: TestClient, seed_store):
        """同一回执不能重复占用名额。"""
        client.post("/api/business/update-health-from-check",
                    params={"check_id": 1})
        first = client.post("/api/business/schedule-followup-from-check",
                            params={"check_id": 1, "visit_date": self.DAY})
        assert first.json()["ok"] is True
        second = client.post("/api/business/schedule-followup-from-check",
                             params={"check_id": 1, "visit_date": "2025-12-10"})
        # 已占用过名额的回执再次申领：当天虽空，但同一来源记录只办一次随访
        assert second.json()["ok"] is False

    def test_close_visit_requires_its_own_confirmed_receipt(
            self, client: TestClient, seed_store):
        """探访关单核验本次探访回执，体检回执不能替代。"""
        # 体检回执已确认，探访还没送档
        client.post("/api/business/update-health-from-check",
                    params={"check_id": 1})
        visit_id = _new_visit(client, elder_id=1)
        resp = client.post("/api/business/close-home-visit",
                           params={"visit_id": visit_id})
        assert resp.json()["ok"] is False

        # 探访送档但回执在途，仍不能关单
        client.post("/api/business/visit-feedback-to-health", params={
            "visit_id": visit_id, "health_file_id": 1,
            "mental_state": "良好", "self_care": "完全自理",
            "confirm": False})
        assert client.post("/api/business/close-home-visit",
                           params={"visit_id": visit_id}).json()["ok"] is False

        # 本来源回执确认后关单成功
        client.post("/api/business/confirm-visit-writeback",
                    params={"visit_id": visit_id})
        assert client.post("/api/business/close-home-visit",
                           params={"visit_id": visit_id}).json()["ok"] is True
