from unittest import TestCase

from app.domain.contracts import DEMOS, MAIN, POLICY, RECORDS
from app.domain.engine import evaluate
from app.domain.shifts import first_gap
from app.domain.workflow import apply


ACTOR = {"actor": "bay-lead", "role": "publisher", "generation": 1}
OUTAGE = {"id": "OUT-199", "bay": "BAY-17", "start": 420, "end": 600, "reason": "Walk-through bench outage"}


def changed(rows):
    merged = {row["id"]: row for row in RECORDS}
    merged.update({row["id"]: row for row in rows})
    return list(merged.values())


class ServiceBayTests(TestCase):
    def test_examples(self):
        for query, expected in DEMOS:
            self.assertEqual(next((row["id"] for row in evaluate(query, RECORDS, POLICY, ACTOR)["items"]), None), expected)

    def test_adjacent_shift_is_not_overlap(self):
        self.assertEqual(first_gap(120, 180, 20, [(95, 120), (140, 150)]), 120)

    def test_shared_hoists_block_second_bay(self):
        rows = evaluate(MAIN, RECORDS, POLICY, ACTOR)["items"]
        self.assertEqual(next(row["start"] for row in rows if row["id"] == "BAY-22"), 450)

    def test_same_route_repair_shares_downtime_across_hoists(self):
        rows = evaluate({**MAIN, "text": "pump", "route": "rural"}, RECORDS, POLICY, ACTOR)["items"]
        self.assertTrue(all(row["start"] >= 450 for row in rows))

    def test_confirmed_outage_reassigns_affected_booked_job(self):
        update = apply("confirm_outage", OUTAGE, RECORDS, POLICY, ACTOR)
        self.assertEqual(update["response"]["reschedule"], ["JOB-810"])
        rows = evaluate(MAIN, changed(update["changes"]), POLICY, ACTOR)["items"]
        self.assertEqual(rows[0]["id"], "BAY-22")
        self.assertEqual(rows[0]["start"], 440)

    def test_end_at_job_start_does_not_evict_job(self):
        result = apply("confirm_outage", {**OUTAGE, "end": 425}, RECORDS, POLICY, ACTOR)
        self.assertFalse(result["response"]["reschedule"])

    def test_booked_candidate_cannot_be_reused_concurrently(self):
        row = evaluate(MAIN, RECORDS, POLICY, ACTOR)["items"][0]
        booking = {**row, "id": "JOB-811", "bay": row["id"], "query": MAIN}
        result = apply("book_maintenance", booking, RECORDS, POLICY, ACTOR)
        with self.assertRaisesRegex(ValueError, "slot changed"):
            apply("book_maintenance", {**booking, "id": "JOB-812"}, changed(result["changes"]), POLICY, ACTOR)

    def test_noninteger_shift_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "earliest"):
            evaluate({**MAIN, "from": True}, RECORDS, POLICY, ACTOR)

    def test_malformed_shared_booking_closes_affected_hoist(self):
        damaged = changed([{**RECORDS[-1], "end": "unknown"}])
        outcome = evaluate(MAIN, damaged, POLICY, ACTOR)
        self.assertEqual(outcome["quarantined"], 2)
