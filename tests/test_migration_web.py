from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from coupon_demo.service import CouponService
from coupon_demo.web import create_server


class MigrationWebTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = CouponService(":memory:")
        self.server: ThreadingHTTPServer = create_server(
            self.service, host="127.0.0.1", port=0
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.service.close()

    def _get(self, path: str):
        with urllib.request.urlopen(self.base + path, timeout=5) as resp:
            return resp.status, json.loads(resp.read())

    def _post(self, path: str, body: dict):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_migration_seed_and_public_state_have_no_pii(self) -> None:
        status, seeded = self._post("/api/demo/migration", {"reset": True})
        self.assertEqual(status, 200)
        self.assertTrue(seeded["ok"])
        letter_code = seeded["result"]["slot1"]["letter_a_tracking_code"]

        status, public = self._get("/api/migration/public")
        self.assertEqual(status, 200)
        public_json = json.dumps(public, ensure_ascii=False)
        for secret in ("安同格", "白安全", "MIG-A", "MIG-B"):
            self.assertNotIn(secret, public_json)

        status, slip = self._get(f"/api/migration/slip?tracking_code={letter_code}")
        self.assertEqual(status, 200)
        self.assertTrue(slip["slip"]["valid"])
        self.assertNotIn("holder_name", json.dumps(slip))

        status, verification = self._get(
            f"/api/migration/letters/verify?tracking_code={letter_code}"
        )
        self.assertEqual(status, 200)
        self.assertTrue(verification["verification"]["valid"])

    def test_service_desk_view_is_separate_from_public_views(self) -> None:
        self._post("/api/demo/migration", {"reset": True})
        status, desk = self._get("/api/migration/service-desk")
        self.assertEqual(status, 200)
        desk_json = json.dumps(desk, ensure_ascii=False)
        # Privileged view may carry identities and the delivery ledger.
        self.assertIn("安同格", desk_json)
        self.assertTrue(desk["service_desk"]["ledger"])

        status, ledger = self._get("/api/migration/ledger")
        self.assertEqual(status, 200)
        self.assertTrue(ledger["ledger"])

    def test_probe_endpoint_reports_stop_steps(self) -> None:
        status, seeded = self._post(
            "/api/demo/migration", {"reset": True, "with_probes": True}
        )
        self.assertEqual(status, 200)
        probes = seeded["result"]["probes"]
        self.assertEqual(
            probes["claim_fact_replaced"]["block_step"], "claim_fact"
        )
        self.assertEqual(
            probes["fully_redeemed_person"]["block_step"], "open_service"
        )
        self.assertFalse(
            probes["consent_withdrawn_only"]["new_notifications_ready"]
        )
        self.assertEqual(
            probes["consent_withdrawn_only"]["readiness_block_step"],
            "contact_consent",
        )
        self.assertTrue(
            probes["consent_withdrawn_only"]["letter_still_valid"]
        )
        self.assertFalse(probes["after_formal_stop_notice"]["letter_valid"])

    def test_slot_and_old_cabinet_link_controls(self) -> None:
        self._post("/api/demo/migration", {"reset": True})
        status, slot = self._post("/api/migration/slot", {"slot": 2})
        self.assertEqual(status, 200)
        self.assertEqual(slot["result"]["current_slot"], 2)

        status, link = self._post(
            "/api/migration/old-cabinet/link", {"reachable": False}
        )
        self.assertEqual(status, 200)
        self.assertFalse(link["result"]["old_cabinet_reachable"])

    def test_generic_notice_applies_to_everyone_without_identities(self) -> None:
        self._post("/api/demo/migration", {"reset": True})
        status, notice = self._get("/api/migration/notice")
        self.assertEqual(status, 200)
        body = json.dumps(notice, ensure_ascii=False)
        self.assertIn("适用于所有顾客", body)
        for secret in ("安同格", "白安全"):
            self.assertNotIn(secret, body)


if __name__ == "__main__":
    unittest.main()
