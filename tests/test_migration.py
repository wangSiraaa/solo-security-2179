from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from coupon_demo.scenario import (
    migration_demo,
    migration_stop_probes,
)
from coupon_demo.service import CouponError, CouponService


class MigrationNarrativeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = CouponService(":memory:")
        self.report = migration_demo(self.service)

    def tearDown(self) -> None:
        self.service.close()

    def test_two_claimants_finish_in_slot_three_through_distinct_routes(self) -> None:
        r = self.report
        self.assertEqual(r["slot1"]["case_a"]["status"], "eligible")
        self.assertEqual(r["slot1"]["case_a"]["route"], "offline_letter")
        # The offline letter verifies without any live link to the old cabinet.
        self.assertTrue(r["slot2"]["letter_check_a"]["valid"])
        self.assertEqual(r["slot2"]["letter_check_a"]["reasons"], [])
        # B's JIT notice is blocked while the old cabinet is offline.
        self.assertEqual(
            r["slot2"]["b_notification_blocked"]["details"]["block_step"],
            "old_cabinet_link",
        )
        self.assertEqual(r["slot3"]["notification_b"]["status"], "delivered")
        self.assertEqual(r["slot3"]["completed_a"]["status"], "completed")
        self.assertEqual(r["slot3"]["completed_b"]["status"], "completed")

    def test_routine_service_is_rescheduled_behind_urgent_migration(self) -> None:
        routine = self.report["slot1"]["routine_schedule"]
        self.assertEqual(routine["status"], "rescheduled_to_backup")
        self.assertEqual(routine["scheduled_slot"], 3)
        self.assertEqual(routine["rescheduled_reason"], "slot1_urgent_migration_first")

    def test_appointment_is_retained_until_service_condition_met(self) -> None:
        retained = self.report["slot2"]["appointment_retained"]
        self.assertEqual(retained["error"], "eligibility_blocked")
        self.assertEqual(retained["details"]["step"], "service_condition")
        self.assertEqual(retained["details"]["unmet_service_ids"], ["SVC-A"])
        # A cannot complete before an appointment exists.
        case_a = self.report["slot1"]["case_a"]["case_id"]
        with self.assertRaises(CouponError):
            self.service.complete_continuation(case_a)

    def test_each_completion_has_two_independent_signins(self) -> None:
        signins = self.report["service_desk"]["signins"]
        by_case: dict[str, set[str]] = {}
        for row in signins:
            by_case.setdefault(row["case_id"], set()).add(row["kind"])
        for kinds in by_case.values():
            self.assertEqual(kinds, {"queue_pickup", "completion"})
        case_a = self.report["slot1"]["case_a"]["case_id"]
        # UNIQUE(case_id, kind) makes each sign-in one-time.
        with self.assertRaises(CouponError):
            self.service.record_in_person_ack(
                "case", case_a, "letter_face_sign"
            )

    def test_notification_is_generated_once_and_never_delivered_twice(self) -> None:
        case_a = self.report["slot1"]["case_a"]["case_id"]
        notification = self.report["slot1"]["notification_a"]
        # Re-issuing returns the same notification instead of creating another.
        again = self.service.generate_jit_notification  # route guard first
        with self.assertRaises(CouponError):
            again(case_a)
        rows = self.service.conn.execute(
            "SELECT COUNT(*) AS n FROM migration_notifications WHERE case_id=?",
            (case_a,),
        ).fetchone()["n"]
        self.assertEqual(rows, 1)
        ledger_rows = self.service.conn.execute(
            "SELECT COUNT(*) AS n FROM delivery_ledger WHERE notification_id=?",
            (notification["notification_id"],),
        ).fetchone()["n"]
        self.assertEqual(ledger_rows, 1)

    def test_queue_ticket_is_one_per_case(self) -> None:
        case_a = self.report["slot1"]["case_a"]["case_id"]
        first = self.service.take_queue_ticket(case_a)
        second = self.service.take_queue_ticket(case_a)
        self.assertEqual(first["queue_id"], second["queue_id"])

    def test_reception_desk_can_trace_who_got_a_path_and_when(self) -> None:
        ledger = self.report["service_desk"]["ledger"]
        holders = {row["holder_name"] for row in ledger}
        self.assertEqual(holders, {"安同格", "白安全", "鄂引导"})
        slots = {row["holder_name"]: row["slot"] for row in ledger}
        self.assertEqual(slots["安同格"], 1)
        self.assertEqual(slots["白安全"], 3)
        schedule = self.service.schedule_view()
        routine = next(x for x in schedule if x["ref_id"] == "ROUTINE-1")
        self.assertEqual(routine["scheduled_slot"], 3)

    def test_public_models_never_reveal_identity_activity_or_origin(self) -> None:
        public = json.dumps(self.report["public_state"], ensure_ascii=False)
        # Personal data must never appear: names, anchor tickets or activities.
        for secret in ("安同格", "白安全", "MIG-A", "MIG-B", "席未领",
                       "帮扶续办甲", "公益券叠"):
            self.assertNotIn(secret, public)
        # The generic counter/station identifier is part of the universal
        # public notice and is not personal data.
        self.assertIn("COUNTER-OLD", public)
        # Public slip exposes only validity and the generic station/window.
        code = self.report["slot1"]["letter_a_tracking_code"]
        slip = self.service.external_slip(code)
        slip_json = json.dumps(slip, ensure_ascii=False)
        self.assertNotIn("安同格", slip_json)
        self.assertTrue(slip["valid"])
        self.assertEqual(slip["new_station_id"], "STATION-NEW")
        # Unknown codes fail closed without hinting who might own them.
        unknown = self.service.external_slip("TRK-DOES-NOT-EXIST")
        self.assertFalse(unknown["valid"])

    def test_notification_does_not_grant_any_benefit(self) -> None:
        before = self.service.conn.execute(
            "SELECT COUNT(*) AS n FROM redemptions"
        ).fetchone()["n"]
        # Run the whole migration again on a fresh database and compare.
        other = CouponService(":memory:")
        migration_demo(other)
        after = other.conn.execute(
            "SELECT COUNT(*) AS n FROM redemptions"
        ).fetchone()["n"]
        other.close()
        self.assertEqual(before, after)
        # The migration narrative claims coupons but never redeems them.
        self.assertEqual(after, 0)

    def test_fresh_migration_order_is_notified_and_guided(self) -> None:
        guided = self.report["slot3"]["guided_e"]
        self.assertTrue(guided["case"]["guided"])
        self.assertEqual(guided["case"]["route"], "jit")
        self.assertEqual(guided["notice"]["status"], "delivered")

    def test_letter_survives_restart_until_written_expiry_or_stop_notice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "migration.db")
            first = CouponService(db)
            report = migration_demo(first)
            code = report["slot1"]["letter_a_tracking_code"]
            first.close()

            reopened = CouponService(db)
            try:
                reopened.set_slot(2)
                self.assertTrue(reopened.verify_letter(code)["valid"])
                letter_id = reopened.conn.execute(
                    "SELECT letter_id FROM offline_letters WHERE tracking_code=?",
                    (code,),
                ).fetchone()["letter_id"]
                reopened.stop_letter(letter_id, reference="STOP-FORMAL")
                self.assertFalse(reopened.verify_letter(code)["valid"])
                self.assertIn(
                    "stopped_by_formal_notice",
                    reopened.verify_letter(code)["reasons"],
                )
            finally:
                reopened.close()


class MigrationGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = CouponService(":memory:")
        self.report = migration_demo(self.service)

    def tearDown(self) -> None:
        self.service.close()

    def test_fully_redeemed_person_stops_at_open_service_gate(self) -> None:
        result = self.service.evaluate_migration(
            "P-R", "MIG-OLD-TO-NEW", "offline_letter"
        )
        self.assertFalse(result["eligible"])
        self.assertEqual(result["block_step"], "open_service")
        self.assertEqual(result["block_code"], "no_open_followup_service")

    def test_receipt_book_line_only_stops_at_claim_fact_gate(self) -> None:
        result = self.service.evaluate_migration(
            "P-X", "MIG-OLD-TO-NEW", "jit"
        )
        self.assertFalse(result["eligible"])
        self.assertEqual(result["block_step"], "claim_fact")
        self.assertEqual(result["block_code"], "not_actually_claimed")

    def test_missing_permit_blocks_at_permit_gate(self) -> None:
        self.service.register_person("P-NP", "无许可", anchor_ticket_no="MIG-E")
        self.service.register_person_service("SVC-NP", "P-NP", "后续")
        self.service.record_contact_consent("P-NP", "secure_channel", allowed=True)
        result = self.service.evaluate_migration(
            "P-NP", "MIGRATION-NOPE", "jit"
        )
        self.assertEqual(result["block_step"], "migration_permit")
        self.assertEqual(result["block_code"], "migration_permit_missing")

    def test_jit_route_requires_old_cabinet_link_offline_letter_does_not(self) -> None:
        # A fresh narrative stopped in slot 2 keeps both claimants open.
        fresh = CouponService(":memory:")
        migration_demo(fresh)
        fresh.set_slot(2)
        fresh.set_old_cabinet_reachable(False)
        # Reopen both services: the full demo completes them in slot 3, but
        # the route distinction must be observable while follow-up work is open.
        fresh.conn.execute(
            "UPDATE person_services SET state='open' WHERE person_id IN ('P-A','P-B')"
        )
        letter_eval = fresh.evaluate_migration(
            "P-A", "MIG-OLD-TO-NEW", "offline_letter"
        )
        jit_eval = fresh.evaluate_migration(
            "P-B", "MIG-OLD-TO-NEW", "jit"
        )
        self.assertTrue(letter_eval["eligible"])
        self.assertFalse(jit_eval["eligible"])
        self.assertEqual(jit_eval["block_step"], "old_cabinet_link")
        fresh.close()

    def test_jit_route_has_no_preexisting_letter_promise(self) -> None:
        case_b = self.report["slot3"]["notification_b"]
        with self.assertRaises(CouponError):
            self.service.issue_offline_letter(
                case_b["case_id"], valid_until="2026-12-31T00:00:00+00:00"
            )


class MigrationStopProbeTests(unittest.TestCase):
    def test_probes_report_exact_stop_steps(self) -> None:
        service = CouponService(":memory:")
        report = migration_stop_probes(service)
        probes = report["probes"]
        service.close()

        self.assertEqual(
            probes["claim_fact_replaced"]["block_step"], "claim_fact"
        )
        self.assertEqual(
            probes["claim_fact_replaced"]["block_code"],
            "receipt_book_line_is_not_issuance",
        )
        self.assertEqual(probes["claim_fact_replaced"]["case_status"], "blocked")

        self.assertEqual(
            probes["fully_redeemed_person"]["block_step"], "open_service"
        )
        self.assertEqual(
            probes["receipt_book_line_only"]["block_step"], "claim_fact"
        )

        # Changing only the consent blocks new/just-in-time notifications at
        # the consent step, but cannot retire the lawfully issued letter.
        consent = probes["consent_withdrawn_only"]
        self.assertFalse(consent["new_notifications_ready"])
        self.assertEqual(consent["readiness_block_step"], "contact_consent")
        self.assertTrue(consent["letter_still_valid"])
        self.assertEqual(consent["letter_status"], "active")

        stop = probes["after_formal_stop_notice"]
        self.assertFalse(stop["letter_valid"])
        self.assertEqual(stop["letter_status"], "stopped")
        self.assertIn("stopped_by_formal_notice", stop["reasons"])

    def test_superseding_note_on_another_person_does_not_block_this_one(self) -> None:
        service = CouponService(":memory:")
        migration_demo(service)
        # Reopen A's service so the claim-fact gate is actually reached.
        service.conn.execute(
            "UPDATE person_services SET state='open' WHERE service_id='SVC-A'"
        )
        service.set_slot(4)
        service.add_historical_note(
            "person", "P-X", kind="upstream_replacement_note",
            actually_claimed=False, supersedes=True,
        )
        result = service.evaluate_migration(
            "P-A", "MIG-OLD-TO-NEW", "offline_letter"
        )
        # A's own claim fact is untouched by a note scoped to another person.
        self.assertTrue(result["eligible"])
        service.close()


if __name__ == "__main__":
    unittest.main()
