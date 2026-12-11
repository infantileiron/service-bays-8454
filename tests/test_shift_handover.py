"""夜班查位回单交班：单号去重、签班快照、回执幂等、班次归属与并发 SLO。

这些测试同时是交班规格的可执行说明。运行：

    python3 -m unittest tests.test_shift_handover -v
    pytest -q tests/test_shift_handover.py
"""

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

from app.jsoncodec import dump
from app.domain import handover as ho
from app.domain.handover import (
    MORNING_SHIFT,
    NIGHT_SHIFT,
    PENDING_SIGN,
    DuplicateOrder,
    DuplicateSelection,
    HandoverLedger,
    UnknownOrder,
    canonical_scenario,
    concurrent_report_slo,
    corrected_counts,
    naive_buggy_summary,
    seed_night_ledger,
)
from app.shift_handover import HandoverLedger as ShimHandoverLedger
from app.handover import canonical_scenario as top_level_scenario
from app.domain.shift_report import ShiftReport as DomainShiftReport

ROOT = Path(__file__).resolve().parents[1]


class CountingRulesTests(unittest.TestCase):
    def test_new_query_with_new_order_counts_even_for_same_vehicle_and_slot(self):
        ledger = HandoverLedger()
        first = ledger.new_query("Q-1", vehicle="V-7", slot="08:00-09:00")
        second = ledger.new_query("Q-2", vehicle="V-7", slot="08:00-09:00")
        self.assertNotEqual(first.order_no, second.order_no)
        report = ledger.report()
        self.assertEqual(report.available_receipts, 2)
        self.assertEqual(report.new_query_count, 2)
        self.assertEqual(len(ledger.receipts()), 2)

    def test_new_query_reusing_existing_number_is_rejected(self):
        ledger = HandoverLedger()
        ledger.new_query("Q-1")
        with self.assertRaises(DuplicateOrder):
            ledger.new_query("Q-1")
        # 原号重取才是正确入口
        view = ledger.refetch("Q-1")
        self.assertEqual(view.retries, 1)
        self.assertEqual(ledger.report().available_receipts, 1)

    def test_refetch_with_original_number_never_adds_receipt(self):
        ledger = seed_night_ledger()
        report = ledger.report()
        self.assertEqual(report.available_receipts, 480)
        self.assertEqual(report.retry_events, 48)
        self.assertEqual(report.retried_receipts, 48)
        # 48 张各重取一次后再对其中一张重取，只增加重取计数
        ledger.refetch("NIGHT-0433")
        again = ledger.report()
        self.assertEqual(again.available_receipts, 480)
        self.assertEqual(again.retry_events, 49)
        self.assertEqual(ledger.receipt("NIGHT-0433").retries, 2)

    def test_refetch_unknown_order_raises(self):
        with self.assertRaises(UnknownOrder):
            HandoverLedger().refetch("NO-SUCH-ORDER")

    def test_canonical_incident_fixes_528_to_480_and_ratio_to_50_percent(self):
        ledger = seed_night_ledger()
        report = ledger.report()
        buggy = naive_buggy_summary(
            available=report.available_receipts,
            retry_events=report.retry_events,
            selected=report.selected_receipts,
        )
        fixed = corrected_counts(report.available_receipts, report.selected_receipts)
        self.assertEqual((buggy["有位回单数"], buggy["已选位回单数"]), (528, 240))
        self.assertEqual(buggy["已选位回单占比"], "45.45%")
        self.assertAlmostEqual(buggy["已选位回单占比数值"], 240 / 528, places=6)
        self.assertEqual((fixed["有位回单数"], fixed["已选位回单数"]), (480, 240))
        self.assertEqual(fixed["已选位回单占比"], "50.00%")
        self.assertAlmostEqual(fixed["已选位回单占比数值"], 0.5)
        banbao = report.to_banbao()
        self.assertEqual(banbao["有位回单数"], 480)
        self.assertEqual(banbao["已选位回单占比"], "50.00%")
        self.assertEqual(banbao["签单数"], PENDING_SIGN)

    def test_helper_rejects_impossible_selected_count(self):
        with self.assertRaises(ho.HandoverError):
            corrected_counts(480, 481)


class SelectionIdempotencyAndAttributionTests(unittest.TestCase):
    def test_late_selection_arrives_and_duplicate_redelivery_counts_once(self):
        ledger = seed_night_ledger()
        delivery = ledger.deliver_selection("SEL-LATE-0241", "NIGHT-0241")
        self.assertTrue(delivery.counted and not delivery.duplicate)
        report = ledger.report()
        self.assertEqual(report.selected_receipts, 241)
        self.assertEqual(report.selection_percent, "50.21%")
        self.assertAlmostEqual(report.selection_ratio, 241 / 480, places=9)
        # 同一回执重送两次都只认一次
        for _ in range(2):
            redelivery = ledger.deliver_selection("SEL-LATE-0241", "NIGHT-0241")
            self.assertTrue(redelivery.duplicate)
            self.assertFalse(redelivery.counted)
        after = ledger.report()
        self.assertEqual(after.selected_receipts, 241)
        self.assertEqual(after.duplicate_selection_deliveries, 2)
        self.assertTrue(ledger.receipt("NIGHT-0241").selected)
        self.assertEqual(ledger.receipt("NIGHT-0241").selection_id, "SEL-LATE-0241")

    def test_different_selection_id_for_same_receipt_is_rejected(self):
        ledger = HandoverLedger()
        ledger.new_query("Q-1")
        ledger.deliver_selection("SEL-1", "Q-1")
        with self.assertRaises(DuplicateSelection):
            ledger.deliver_selection("SEL-2", "Q-1")
        # 原回执号重送仍然幂等
        dup = ledger.deliver_selection("SEL-1", "Q-1")
        self.assertTrue(dup.duplicate)
        self.assertEqual(ledger.report().selected_receipts, 1)

    def test_selection_id_reused_for_other_order_is_rejected(self):
        ledger = HandoverLedger()
        ledger.new_query("Q-1")
        ledger.new_query("Q-2")
        ledger.deliver_selection("SEL-X", "Q-1")
        with self.assertRaises(DuplicateSelection):
            ledger.deliver_selection("SEL-X", "Q-2")

    def test_post_shift_original_retry_adds_no_morning_receipt_and_late_selection_belongs_night(self):
        ledger = seed_night_ledger()
        ledger.change_shift(MORNING_SHIFT)
        ledger.refetch("NIGHT-0007")  # 换班后原号重试
        ledger.deliver_selection("SEL-LATE-0241", "NIGHT-0241", arrived_shift=MORNING_SHIFT)
        report = ledger.report()
        self.assertEqual(report.available_receipts, 480)
        self.assertEqual(report.available_by_shift, {NIGHT_SHIFT: 480, MORNING_SHIFT: 0})
        self.assertEqual(report.selected_by_shift, {NIGHT_SHIFT: 241, MORNING_SHIFT: 0})
        # 换班后的新查（新单号）才记为早班回单
        ledger.new_query("MORNING-0001", shift=MORNING_SHIFT, vehicle="V-9", slot="10:00")
        later = ledger.report()
        self.assertEqual(later.available_by_shift[MORNING_SHIFT], 1)
        self.assertEqual(later.available_receipts, 481)
        # 事件流完整留痕
        kinds = [e["kind"] for e in ledger.events()]
        self.assertIn("shift_change", kinds)
        self.assertIn("selection", kinds)
        self.assertTrue(any(e["kind"] == "refetch" and e["单号"] == "NIGHT-0007"
                            and e["detail"]["origin_shift"] == NIGHT_SHIFT
                            for e in ledger.events()))


class SigningTests(unittest.TestCase):
    def test_report_sign_column_is_pending_before_signing(self):
        ledger = seed_night_ledger()
        row = ledger.banbao()
        self.assertEqual(row["签单数"], PENDING_SIGN)
        self.assertEqual(row["签字状态"], "待签")
        self.assertIsNone(ledger.signed)

    def test_sign_immediately_freezes_240_and_live_report_follows_receipts(self):
        ledger = seed_night_ledger()
        signed = ledger.sign(signer="主管-周", schedule_id="SCHED-MORNING-1")
        self.assertEqual(signed.sign_count, 240)
        self.assertEqual(signed.selected_receipts, 240)
        self.assertEqual(signed.selection_percent, "50.00%")
        self.assertTrue(signed.digest)
        self.assertEqual(ledger.report().signed_count, 240)
        self.assertEqual(ledger.banbao()["签单数"], 240)
        # 晚到回执随后到达：实时班报跟随回执变为 241
        ledger.deliver_selection("SEL-LATE-0241", "NIGHT-0241")
        live = ledger.report()
        self.assertEqual(live.selected_receipts, 241)
        self.assertEqual(live.signed_count, 240)  # 签单数仍是签字时冻结值
        self.assertEqual(ledger.banbao()["签单数"], 240)
        # 留档的唯一签班结果保持 240，供夜班复核
        retained = ledger.signed_result()
        self.assertIs(retained, signed)
        self.assertEqual(retained.sign_count, 240)
        self.assertEqual(retained.snapshot.selected_receipts, 240)

    def test_waiting_two_minutes_for_late_receipt_signs_241(self):
        ledger = seed_night_ledger()
        ledger.deliver_selection("SEL-LATE-0241", "NIGHT-0241")
        ledger.deliver_selection("SEL-LATE-0241", "NIGHT-0241")  # 重送
        signed = ledger.sign(signer="主管-周", schedule_id="SCHED-MORNING-1")
        self.assertEqual(signed.sign_count, 241)
        self.assertEqual(signed.selection_percent, "50.21%")
        row = ledger.banbao()
        self.assertEqual(row["签单数"], 241)
        self.assertEqual(row["已选位回单占比"], "50.21%")

    def test_second_sign_returns_same_result_and_records_one_sign_event(self):
        ledger = seed_night_ledger()
        first = ledger.sign(signer="主管-周")
        second = ledger.sign(signer="主管-李")  # 任何人再签都只签一份
        self.assertIs(first, second)
        sign_events = [e for e in ledger.events() if e["kind"] == "sign"]
        self.assertEqual(len(sign_events), 1)
        self.assertEqual(sign_events[0]["detail"]["sign_count"], 240)

    def test_signed_result_is_immutable(self):
        ledger = seed_night_ledger()
        signed = ledger.sign()
        with self.assertRaises(AttributeError):
            signed.sign_count = 999  # type: ignore[misc]
        with self.assertRaises(AttributeError):
            signed.digest = "x"  # type: ignore[misc]

    def test_publish_morning_schedule_signs_together_atomically(self):
        ledger = seed_night_ledger()
        signed = ledger.publish_morning_schedule("SCHED-0630", signer="主管-周")
        self.assertEqual(signed.schedule_id, "SCHED-0630")
        kinds = [e["kind"] for e in ledger.events()]
        self.assertIn("schedule_publish", kinds)
        self.assertEqual(ledger.report().current_shift, MORNING_SHIFT)
        self.assertEqual(ledger.report().signed_count, 240)


class ConcurrencySLOTests(unittest.TestCase):
    def test_four_readers_p95_at_most_80ms_while_refetch_and_backfill(self):
        result = concurrent_report_slo(duration_seconds=0.15)
        self.assertEqual(result.readers, 4)
        self.assertGreater(result.samples, 100)
        self.assertLessEqual(result.p95_ms, 80.0, msg=f"p95={result.p95_ms:.4f}ms")
        self.assertTrue(result.passed)
        final = result.final_report
        self.assertEqual(final["有位回单数"], 480)
        self.assertEqual(final["已选位回单数"], 240)
        self.assertEqual(final["原号重取次数"], 48)
        self.assertEqual(final["重复选位回执重送数"], 0)

    def test_concurrent_banbao_render_and_json_queries_meet_slo(self):
        ledger = HandoverLedger()
        for i in range(1, 481):
            ledger.new_query(f"NIGHT-{i:04d}", vehicle=f"V-{i % 12}", slot=f"S-{i % 6}")
        latencies: list[float] = []
        lock = threading.Lock()
        stop = threading.Event()

        def reader() -> None:
            while not stop.is_set():
                start = time.perf_counter()
                payload = dump(ledger.banbao())  # 完整班报查询+序列化
                self.assertIn("签单数", payload)
                elapsed = time.perf_counter() - start
                with lock:
                    latencies.append(elapsed)

        def selection_writer() -> None:
            for i in range(1, 241):
                ledger.deliver_selection(f"SEL-{i:04d}", f"NIGHT-{i:04d}")

        def refetch_writer() -> None:
            for i in range(433, 481):
                ledger.refetch(f"NIGHT-{i:04d}")

        readers = [threading.Thread(target=reader, daemon=True) for _ in range(4)]
        writers = [threading.Thread(target=selection_writer),
                   threading.Thread(target=refetch_writer)]
        for thread in readers + writers:
            thread.start()
        time.sleep(0.15)
        for writer in writers:
            writer.join(10)
        stop.set()
        for reader_thread in readers:
            reader_thread.join(10)
        ordered = sorted(latencies)
        p95 = ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))] * 1000
        self.assertLessEqual(p95, 80.0, msg=f"render p95={p95:.4f}ms samples={len(ordered)}")
        report = ledger.report()
        self.assertEqual((report.available_receipts, report.selected_receipts,
                          report.retry_events), (480, 240, 48))

    def test_concurrent_new_queries_and_refetches_never_lose_updates(self):
        ledger = HandoverLedger()

        def create(start: int) -> None:
            for i in range(start, start + 50):
                ledger.new_query(f"Q-{i:04d}")

        creators = [threading.Thread(target=create, args=(base,))
                    for base in range(0, 400, 50)]
        for thread in creators:
            thread.start()
        for thread in creators:
            thread.join()
        self.assertEqual(ledger.report().available_receipts, 400)

        def refetch_many() -> None:
            for _ in range(100):
                ledger.refetch("Q-0001")

        refetchers = [threading.Thread(target=refetch_many) for _ in range(8)]
        for thread in refetchers:
            thread.start()
        for thread in refetchers:
            thread.join()
        self.assertEqual(ledger.receipt("Q-0001").retries, 800)


class ScenarioAndEntryPointTests(unittest.TestCase):
    def test_canonical_scenario_is_json_safe_and_contains_answer(self):
        scenario = canonical_scenario(policy="both", run_benchmark=False)
        encoded = dump(scenario)  # 不抛异常即 JSON 有限可序列化
        decoded = json.loads(encoded)
        self.assertEqual(decoded["错误班报"]["有位回单数"], 528)
        self.assertEqual(decoded["修好的交接时点班报"]["有位回单数"], 480)
        self.assertEqual(decoded["最终答案"]["有位回单数"], 480)
        self.assertEqual(decoded["最终答案"]["签单数_当场签"], 240)
        self.assertEqual(decoded["最终答案"]["签单数_等晚到后签"], 241)
        self.assertIn("当场签", decoded["签班方案"])
        self.assertIn("用足两分钟后签", decoded["签班方案"])

    def test_shim_modules_expose_same_engine(self):
        self.assertIs(ShimHandoverLedger, HandoverLedger)
        self.assertIs(top_level_scenario, canonical_scenario)
        self.assertIs(DomainShiftReport, ho.ShiftReport)

    def run_subprocess(self, *args):
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        return subprocess.run(
            [sys.executable, *args], cwd=str(ROOT), env=env,
            capture_output=True, text=True, timeout=30,
        )

    def test_module_cli_prints_corrected_report(self):
        result = self.run_subprocess("-m", "app.domain.handover", "--no-benchmark",
                                     "--policy", "immediate")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["修好的交接时点班报"]["有位回单数"], 480)
        self.assertEqual(report["签班方案"]["当场签"]["签单数"], 240)

    def test_app_handover_subcommand_prints_wait_path_241(self):
        result = self.run_subprocess("-m", "app", "handover", "--no-benchmark",
                                     "--policy", "wait")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(
            report["签班方案"]["用足两分钟后签"]["签单数"], 241,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
