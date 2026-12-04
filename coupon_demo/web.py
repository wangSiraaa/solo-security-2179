"""Dependency-free local web UI and JSON API."""
from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .scenario import (
    build_full_correction_demo,
    incident_setup,
    migration_demo,
    migration_stop_probes,
)
from .service import CouponError, CouponService

STATIC_DIR = Path(__file__).resolve().parent / "static"


def migration_seed(service: CouponService, *, with_probes: bool = False) -> dict:
    if with_probes:
        return migration_stop_probes(service)
    return migration_demo(service)


def create_server(service: CouponService, *, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "CouponDemo/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep local terminal output concise; never log request bodies here.
            super().log_message("%s - %s", self.address_string(), fmt % args)

        def _send_json(self, value: Any, status: int = 200) -> None:
            body = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_static(self, filename: str, content_type: str) -> None:
            if filename not in {"index.html", "app.js", "styles.css"}:
                self.send_error(404)
                return
            path = STATIC_DIR / filename
            body = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                value = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise CouponError("request body must be valid JSON object") from exc
            if not isinstance(value, dict):
                raise CouponError("request body must be a JSON object")
            return value

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                if path == "/":
                    self._send_static("index.html", "text/html; charset=utf-8")
                elif path == "/app.js":
                    self._send_static("app.js", "text/javascript; charset=utf-8")
                elif path == "/styles.css":
                    self._send_static("styles.css", "text/css; charset=utf-8")
                elif path == "/api/state":
                    self._send_json({"ok": True, "state": service.get_state()})
                elif path == "/api/evaluate":
                    qs = parse_qs(parsed.query)
                    ticket = qs.get("ticket_no", [""])[0]
                    counter = qs.get("counter_id", [None])[0]
                    self._send_json(
                        {"ok": True, "evaluation": service.evaluate_coupon(ticket, counter)}
                    )
                elif m := re.fullmatch(r"/api/segments/([^/]+)/continuation", path):
                    qs = parse_qs(parsed.query)
                    machine_id = qs.get("machine_id", [""])[0]
                    self._send_json(
                        {"ok": True, "continuation": service.can_continue_segment(m.group(1), machine_id)}
                    )
                elif path == "/api/migration/public":
                    self._send_json({"ok": True, "migration": service.migration_public_state()})
                elif path == "/api/migration/notice":
                    self._send_json({"ok": True, "notice": service.public_notice()})
                elif path == "/api/migration/slip":
                    qs = parse_qs(parsed.query)
                    code = qs.get("tracking_code", [""])[0]
                    self._send_json({"ok": True, "slip": service.external_slip(code)})
                elif path == "/api/migration/letters/verify":
                    qs = parse_qs(parsed.query)
                    code = qs.get("tracking_code", [""])[0]
                    self._send_json({"ok": True, "verification": service.verify_letter(code)})
                elif path == "/api/migration/service-desk":
                    self._send_json({"ok": True, "service_desk": service.service_desk_view()})
                elif path == "/api/migration/ledger":
                    self._send_json({"ok": True, "ledger": service.delivery_ledger_view()})
                else:
                    self.send_error(404, "not found")
            except CouponError as exc:
                self._send_json(
                    {"ok": False, "error": exc.code, "message": exc.message, "details": exc.details},
                    exc.http_status,
                )
            except Exception as exc:  # local demo: surface failure in JSON
                self._send_json({"ok": False, "error": "internal", "message": str(exc)}, 500)

        def do_POST(self) -> None:  # noqa: N802,C901
            path = urlparse(self.path).path
            try:
                body = self._read_json()
                result = self._route_post(path, body)
                self._send_json({"ok": True, "result": result})
            except CouponError as exc:
                self._send_json(
                    {"ok": False, "error": exc.code, "message": exc.message, "details": exc.details},
                    exc.http_status,
                )
            except Exception as exc:
                self._send_json({"ok": False, "error": "internal", "message": str(exc)}, 500)

        def _route_post(self, path: str, body: dict[str, Any]) -> Any:  # noqa: C901
            s = service

            if path == "/api/demo/seed":
                if body.get("reset", True):
                    s.reset_data()
                return build_full_correction_demo(s)
            if path == "/api/demo/incident-setup":
                if body.get("reset", False):
                    s.reset_data()
                return incident_setup(s)

            if path == "/api/materials":
                return s.register_material(**_pick(body, ["lot_id", "kind", "quantity", "note"]))

            if path == "/api/backups":
                return s.create_shared_backup(**_pick(body, ["backup_id", "seed", "segment_id"]))
            if path == "/api/backups/restore":
                return s.restore_source_from_backup(
                    body["backup_id"], body["machine_id"],
                    **_pick(body, ["source_id", "start_seq"]),
                )

            if path == "/api/sources/independent":
                return s.install_independent_source(
                    body["machine_id"], **_pick(body, ["source_id", "seed", "freeze_old_state"])
                )
            if path == "/api/station/new-seed":
                return s.visit_new_seed_station(
                    body.get("machine_id", "printer-b"), seed=body.get("seed")
                )
            if path == "/api/station/old-cabinet":
                return s.visit_old_cabinet(
                    body["stack_id"],
                    **_pick(body, ["inspector", "seal_intact", "witness_id", "note"]),
                )
            if m := re.fullmatch(r"/api/sources/([^/]+)/reseed", path):
                return s.reseed_source(m.group(1), body.get("new_seed"))

            if path == "/api/packets/print":
                options = _pick(body, [
                    "source_id", "material_lot_id", "count", "ticket_prefix",
                    "ticket_nos", "title", "purpose", "planned_count",
                    "holder_names", "real_name", "seal_id", "note",
                ])
                return s.print_packet(body.get("stack_id"), **options)

            if path == "/api/handoffs":
                return s.create_handoff(body["stack_id"], **_pick(body, [
                    "handoff_id", "from_party", "to_party", "complete",
                    "documents", "missing", "signed_by", "note",
                ]))
            if m := re.fullmatch(r"/api/handoffs/([^/]+)/complete", path):
                return s.complete_handoff(m.group(1), **_pick(body, [
                    "documents", "signed_by", "counter_id", "create_counter_receipt",
                ]))

            if path == "/api/deliver":
                return s.deliver_to_counter(body["stack_id"], **_pick(body, [
                    "counter_id", "signed_by", "receipt_id", "documents",
                ]))
            if m := re.fullmatch(r"/api/receipts/([^/]+)/retarget", path):
                return s.retarget_counter_receipt(
                    m.group(1), body["new_stack_id"], **_pick(body, ["reason", "signed_by"])
                )

            if m := re.fullmatch(r"/api/coupons/([^/]+)/claim", path):
                return s.claim_coupon(m.group(1), **_pick(body, [
                    "holder_name", "id_reference", "counter_id",
                ]))
            if m := re.fullmatch(r"/api/coupons/([^/]+)/legacy-claim", path):
                return s.record_legacy_claim(m.group(1), **_pick(body, [
                    "holder_name", "id_reference", "note",
                ]))
            if path == "/api/redeem":
                return s.redeem_coupon(
                    body["ticket_no"], body["secret"], **_pick(body, ["counter_id", "benefit"])
                )

            if m := re.fullmatch(r"/api/segments/([^/]+)/witness", path):
                return s.update_segment_witness(m.group(1), **_pick(body, [
                    "witness_scope", "reprint_confirmed", "machine_ids",
                    "note", "confirmation_ref",
                ]))
            if m := re.fullmatch(r"/api/segments/([^/]+)/confirm-reprint", path):
                return s.confirm_reprint_from_witnesses(m.group(1))
            if m := re.fullmatch(r"/api/replacements/([^/]+)/complete", path):
                return s.complete_replacement_order(
                    m.group(1), body["new_stack_id"], body["new_ticket_no"]
                )

            # ----- counter relocation / migration continuation -----
            if path == "/api/demo/migration":
                if body.get("reset", True):
                    s.reset_data()
                return migration_seed(s, with_probes=body.get("with_probes", False))
            if path == "/api/migration/slot":
                s.set_slot(int(body["slot"]))
                return {"current_slot": s.current_slot, "now": s._now()}
            if path == "/api/migration/old-cabinet/link":
                s.set_old_cabinet_reachable(bool(body.get("reachable", True)))
                return {"old_cabinet_reachable": s.old_cabinet_reachable}
            if path == "/api/migration/persons":
                return s.register_person(
                    body["person_id"], body["holder_name"],
                    **_pick(body, ["id_reference", "anchor_ticket_no"]),
                )
            if path == "/api/migration/counter-migrations":
                return s.register_counter_migration(
                    body["migration_id"], body["old_counter_id"], body["new_station_id"],
                    **_pick(body, ["service_window", "effective_slot", "status",
                                   "correction_ref", "note"]),
                )
            if path == "/api/migration/services":
                return s.register_person_service(
                    body["service_id"], body["person_id"], body["service_name"],
                    **_pick(body, ["progress_step", "condition_text",
                                   "condition_met", "state"]),
                )
            if m := re.fullmatch(r"/api/migration/services/([^/]+)/condition", path):
                return s.mark_service_condition_met(
                    m.group(1), **_pick(body, ["met", "progress_step"])
                )
            if path == "/api/migration/consents":
                return s.record_contact_consent(
                    body["person_id"], body["channel"],
                    **_pick(body, ["destination", "allowed"]),
                )
            if path == "/api/migration/historical-notes":
                return s.add_historical_note(
                    body["ref_type"], body["ref_id"],
                    kind=body["kind"],
                    actually_claimed=bool(body["actually_claimed"]),
                    **_pick(body, ["supersedes", "content"]),
                )
            if m := re.fullmatch(r"/api/migration/cases/([^/]+)/apply", path):
                return s.apply_migration_case(
                    body["person_id"], body["migration_id"], body["route"],
                    **_pick(body, ["urgency"]),
                )
            if m := re.fullmatch(r"/api/migration/cases/([^/]+)/evaluate", path):
                return s.evaluate_migration(
                    body["person_id"], body["migration_id"], body["route"]
                )
            if m := re.fullmatch(r"/api/migration/cases/([^/]+)/accept", path):
                return s.record_arrangement_accepted(m.group(1))
            if m := re.fullmatch(r"/api/migration/cases/([^/]+)/readiness", path):
                return s.notification_readiness(m.group(1))
            if m := re.fullmatch(r"/api/migration/cases/([^/]+)/letters", path):
                return s.issue_offline_letter(m.group(1), valid_until=body["valid_until"])
            if m := re.fullmatch(r"/api/migration/cases/([^/]+)/jit-notification", path):
                return s.generate_jit_notification(m.group(1))
            if m := re.fullmatch(r"/api/migration/cases/([^/]+)/queue", path):
                return s.take_queue_ticket(m.group(1))
            if m := re.fullmatch(r"/api/migration/cases/([^/]+)/check-original", path):
                return s.check_original_service(m.group(1))
            if m := re.fullmatch(r"/api/migration/cases/([^/]+)/appointment", path):
                return s.hand_back_appointment(m.group(1))
            if m := re.fullmatch(r"/api/migration/cases/([^/]+)/complete", path):
                return s.complete_continuation(m.group(1))
            if path == "/api/migration/guide":
                return s.accept_and_guide(
                    body["person_id"], body["migration_id"], body["route"],
                    **_pick(body, ["valid_until"]),
                )
            if m := re.fullmatch(r"/api/migration/letters/([^/]+)/stop", path):
                return s.stop_letter(m.group(1), reference=body.get("reference", ""))
            if path == "/api/migration/schedule":
                return s.schedule_intake_slot(
                    body["ref_type"], body["ref_id"], int(body["requested_slot"]),
                    int(body.get("priority", 100)), **_pick(body, ["title"]),
                )
            if path == "/api/migration/acks":
                return s.record_in_person_ack(
                    body["ref_type"], body["ref_id"], body["purpose"],
                    **_pick(body, ["person_id"]),
                )

            raise CouponError(f"unknown API route: {path}")

    return ThreadingHTTPServer((host, port), Handler)


def _pick(body: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    return {k: body[k] for k in keys if k in body}
