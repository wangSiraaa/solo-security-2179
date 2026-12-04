"""Counter relocation: eligibility gates, migration notices, offline letters
and new-station continuation intake.

Two delivery routes are modelled on purpose:

* ``offline_letter`` — the chosen primary intake route. After an in-person
  sign-off at the old cabinet, a named letter is handed over once. It can be
  verified *offline* at the new station (local HMAC + validity window + stop
  notice only; no call back to the old cabinet). It stays usable until its
  written expiry, and only a formal stop notice can retire it early.
* ``jit`` — just-in-time contact. There is no pre-existing letter promise;
  each notification uses the latest contact authorization and additionally
  requires actually reaching the old cabinet at send time.

A migration notice never grants a benefit: this module never writes coupons,
claims or redemptions. Public read models never reveal who holds a coupon,
which activity they joined or which old-cabinet record they came from.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
from typing import Any

from .service import (
    ConflictError,
    EligibilityError,
    ValidationError,
    new_id,
)

LETTER_KEY = b"local-migration-offline-letter-key-v1"

# Gate ordering used when reporting *where* a case stops.
GATE_CLAIM_FACT = "claim_fact"
GATE_OPEN_SERVICE = "open_service"
GATE_HANDOFF_HISTORY = "handoff_history"
GATE_MIGRATION_PERMIT = "migration_permit"
GATE_CURRENT_CORRECTION = "current_correction"
GATE_OLD_CABINET_LINK = "old_cabinet_link"
STEP_CONTACT_CONSENT = "contact_consent"

BLOCKING_COUPON_STATUS = {"quarantined", "review_hold", "void"}
ACTUALLY_CLAIMED_STATUS = {"claimed", "redeemed", "review_hold"}


def _letter_sign(payload: dict[str, Any]) -> str:
    body = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hmac.new(LETTER_KEY, body, hashlib.sha256).hexdigest()


def _tracking(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(6).upper()}"


def mask_person(person_id: str) -> str:
    """Stable opaque reference safe to show on public read models."""
    digest = hashlib.sha256(person_id.encode("utf-8")).hexdigest()[:10].upper()
    return f"P-{digest}"


class MigrationMixin:
    # ---------- setup: persons, relocation permits, follow-up services ----------

    def register_person(
        self,
        person_id: str,
        holder_name: str,
        *,
        id_reference: str = "",
        anchor_ticket_no: str = "",
    ) -> dict[str, Any]:
        with self.lock, self.conn:
            if self.conn.execute(
                "SELECT 1 FROM migration_persons WHERE person_id=?", (person_id,)
            ).fetchone():
                raise ConflictError(f"migration person already exists: {person_id}")
            self.conn.execute(
                """INSERT INTO migration_persons
                   (person_id, holder_name, id_reference, anchor_ticket_no, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (person_id, holder_name, id_reference, anchor_ticket_no, self._now()),
            )
            self._audit("migration_person_registered", "person", person_id)
        return self.get_person(person_id)

    def get_person(self, person_id: str) -> dict[str, Any]:
        row = self._get_row("migration_persons", "person_id", person_id)
        return dict(row)

    def register_counter_migration(
        self,
        migration_id: str,
        old_counter_id: str,
        new_station_id: str,
        *,
        service_window: str = "帮扶续办窗口",
        effective_slot: int = 1,
        status: str = "approved",
        correction_ref: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        effective_at = self.slot_times[effective_slot]
        with self.lock, self.conn:
            self.conn.execute(
                """INSERT INTO counter_migrations
                   (migration_id, old_counter_id, new_station_id, service_window,
                    status, effective_at, correction_ref, note, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    migration_id,
                    old_counter_id,
                    new_station_id,
                    service_window,
                    status,
                    effective_at,
                    correction_ref,
                    note,
                    self._now(),
                ),
            )
            self._audit(
                "counter_migration_registered",
                "migration",
                migration_id,
                {"old": old_counter_id, "new": new_station_id, "status": status},
            )
        return dict(self._get_row("counter_migrations", "migration_id", migration_id))

    def register_person_service(
        self,
        service_id: str,
        person_id: str,
        service_name: str,
        *,
        progress_step: str = "claimed",
        condition_text: str = "",
        condition_met: bool = False,
        state: str = "open",
    ) -> dict[str, Any]:
        self._get_row("migration_persons", "person_id", person_id)
        with self.lock, self.conn:
            self.conn.execute(
                """INSERT INTO person_services
                   (service_id, person_id, service_name, state, progress_step,
                    condition_text, condition_met, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    service_id,
                    person_id,
                    service_name,
                    state,
                    progress_step,
                    condition_text,
                    1 if condition_met else 0,
                    self._now(),
                    self._now(),
                ),
            )
            self._audit("person_service_registered", "service", service_id,
                        {"person_id": person_id, "state": state})
        return self.get_person_service(service_id)

    def get_person_service(self, service_id: str) -> dict[str, Any]:
        row = self._get_row("person_services", "service_id", service_id)
        out = dict(row)
        out["condition_met"] = bool(row["condition_met"])
        return out

    def mark_service_condition_met(
        self, service_id: str, *, met: bool = True, progress_step: str | None = None
    ) -> dict[str, Any]:
        self._get_row("person_services", "service_id", service_id)
        with self.lock, self.conn:
            self.conn.execute(
                """UPDATE person_services
                   SET condition_met=?, progress_step=COALESCE(?, progress_step),
                       updated_at=?
                   WHERE service_id=?""",
                (1 if met else 0, progress_step, self._now(), service_id),
            )
            self._audit("service_condition_updated", "service", service_id,
                        {"condition_met": met})
        return self.get_person_service(service_id)

    # ---------- historical notes (receipt-book line vs actual issuance) ----------

    def add_historical_note(
        self,
        ref_type: str,
        ref_id: str,
        *,
        kind: str,
        actually_claimed: bool,
        supersedes: bool = False,
        content: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        note_id = new_id("NOTE")
        with self.lock, self.conn:
            self.conn.execute(
                """INSERT INTO historical_notes
                   (note_id, ref_type, ref_id, kind, actually_claimed, supersedes,
                    content_json, slot, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    note_id,
                    ref_type,
                    ref_id,
                    kind,
                    1 if actually_claimed else 0,
                    1 if supersedes else 0,
                    json.dumps(content or {}, ensure_ascii=False),
                    self.current_slot or 0,
                    self._now(),
                ),
            )
            self._correction(
                "historical_note_recorded",
                ref_type,
                ref_id,
                f"历史笺：{kind}，实际领取={actually_claimed}，取代上游记录={supersedes}",
                after={"note_id": note_id, "actually_claimed": actually_claimed},
            )
        return dict(self._get_row("historical_notes", "note_id", note_id))

    # ---------- contact consents (service-desk managed, append-only) ----------

    def record_contact_consent(
        self,
        person_id: str,
        channel: str,
        *,
        destination: str = "",
        allowed: bool = True,
    ) -> dict[str, Any]:
        self._get_row("migration_persons", "person_id", person_id)
        consent_id = new_id("CONS")
        with self.lock, self.conn:
            self.conn.execute(
                """INSERT INTO contact_consents
                   (consent_id, person_id, channel, destination, allowed, slot, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    consent_id,
                    person_id,
                    channel,
                    destination,
                    1 if allowed else 0,
                    self.current_slot or 0,
                    self._now(),
                ),
            )
            self._audit(
                "contact_consent_recorded",
                "person",
                person_id,
                {"channel": channel, "allowed": allowed, "slot": self.current_slot},
            )
        return self.current_contact_consent(person_id)

    def current_contact_consent(self, person_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            """SELECT * FROM contact_consents WHERE person_id=?
               ORDER BY rowid DESC LIMIT 1""",
            (person_id,),
        ).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["allowed"] = bool(row["allowed"])
        return out

    def contact_is_allowed(self, person_id: str) -> bool:
        consent = self.current_contact_consent(person_id)
        return bool(consent and consent["allowed"])

    # ---------- one-time in-person sign-offs and slot scheduling ----------

    def record_in_person_ack(
        self, ref_type: str, ref_id: str, purpose: str, *, person_id: str = ""
    ) -> dict[str, Any]:
        existing = self.conn.execute(
            "SELECT * FROM acknowledgments WHERE ref_type=? AND ref_id=? AND purpose=?",
            (ref_type, ref_id, purpose),
        ).fetchone()
        if existing:
            raise ConflictError(
                "in-person sign-off already recorded; each purpose has one acknowledgment",
                details={"ack_id": existing["ack_id"], "purpose": purpose},
            )
        ack_id = new_id("ACK")
        with self.lock, self.conn:
            self.conn.execute(
                """INSERT INTO acknowledgments
                   (ack_id, person_id, ref_type, ref_id, purpose, slot, signed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    ack_id,
                    person_id,
                    ref_type,
                    ref_id,
                    purpose,
                    self.current_slot or 0,
                    self._now(),
                ),
            )
            self._audit("in_person_ack", ref_type, ref_id, {"purpose": purpose})
        return dict(self._get_row("acknowledgments", "ack_id", ack_id))

    def schedule_intake_slot(
        self,
        ref_type: str,
        ref_id: str,
        requested_slot: int,
        priority: int,
        *,
        title: str = "",
    ) -> dict[str, Any]:
        existing = self.conn.execute(
            "SELECT * FROM schedule_entries WHERE ref_type=? AND ref_id=?",
            (ref_type, ref_id),
        ).fetchone()
        if existing:
            return dict(existing)

        scheduled_slot = requested_slot
        status = "accepted"
        reason = ""
        # Urgent migration cases already accepted in slot 1 take precedence;
        # routine work is moved to the slot-3 backup sign-off.
        urgent_in_slot_one = self.conn.execute(
            """SELECT 1 FROM schedule_entries
               WHERE requested_slot=1 AND scheduled_slot=1 AND priority < 100
               LIMIT 1"""
        ).fetchone()
        if requested_slot == 1 and priority >= 100 and urgent_in_slot_one:
            scheduled_slot = 3
            status = "rescheduled_to_backup"
            reason = "slot1_urgent_migration_first"

        schedule_id = new_id("SCH")
        with self.lock, self.conn:
            self.conn.execute(
                """INSERT INTO schedule_entries
                   (schedule_id, ref_type, ref_id, title, requested_slot, priority,
                    status, scheduled_slot, rescheduled_reason, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    schedule_id,
                    ref_type,
                    ref_id,
                    title,
                    requested_slot,
                    priority,
                    status,
                    scheduled_slot,
                    reason,
                    self._now(),
                ),
            )
            self._audit(
                "intake_scheduled",
                ref_type,
                ref_id,
                {"requested": requested_slot, "scheduled": scheduled_slot, "status": status},
            )
        return dict(self._get_row("schedule_entries", "schedule_id", schedule_id))

    # ---------- eligibility gates ----------

    def _anchor_coupon(self, person: sqlite3.Row) -> sqlite3.Row | None:
        ticket = person["anchor_ticket_no"]
        if not ticket:
            return None
        return self.conn.execute(
            "SELECT * FROM coupons WHERE ticket_no=?", (ticket,)
        ).fetchone()

    def _claim_fact_gate(self, person: sqlite3.Row, coupon: sqlite3.Row | None) -> dict[str, Any]:
        ticket = person["anchor_ticket_no"]
        # Scope notes precisely: a ticket-scoped note only affects that ticket;
        # a person-scoped note only affects that person. They must not cross.
        superseding = self.conn.execute(
            """SELECT * FROM historical_notes
               WHERE supersedes=1 AND actually_claimed=0 AND (
                 (ref_type='ticket' AND ref_id=?)
                 OR (ref_type='person' AND ref_id=?)
               )
               ORDER BY rowid DESC LIMIT 1""",
            (ticket, person["person_id"]),
        ).fetchone()
        if superseding:
            return {
                "step": GATE_CLAIM_FACT,
                "pass": False,
                "code": "receipt_book_line_is_not_issuance",
                "message": "上游已被未实际领取的历史笺取代；收货簿一行不等于实际发过券",
            }
        if coupon is None:
            return {
                "step": GATE_CLAIM_FACT,
                "pass": False,
                "code": "no_coupon_record",
                "message": "找不到锚定券记录",
            }
        if coupon["status"] not in ACTUALLY_CLAIMED_STATUS:
            return {
                "step": GATE_CLAIM_FACT,
                "pass": False,
                "code": "not_actually_claimed",
                "message": f"券状态 {coupon['status']} 未实际领取",
            }
        return {"step": GATE_CLAIM_FACT, "pass": True, "code": "actual_claim_on_file"}

    def _open_service_gate(self, person_id: str) -> dict[str, Any]:
        open_rows = self.conn.execute(
            "SELECT service_id FROM person_services WHERE person_id=? AND state='open'",
            (person_id,),
        ).fetchall()
        if not open_rows:
            return {
                "step": GATE_OPEN_SERVICE,
                "pass": False,
                "code": "no_open_followup_service",
                "message": "服务已全部兑完，不重新进入办理范围",
            }
        return {
            "step": GATE_OPEN_SERVICE,
            "pass": True,
            "code": "open_followup_service",
            "service_ids": [r["service_id"] for r in open_rows],
        }

    def _handoff_gate(self, coupon: sqlite3.Row | None) -> dict[str, Any]:
        if coupon is None:
            return {"step": GATE_HANDOFF_HISTORY, "pass": False,
                    "code": "no_handoff_history", "message": "无券可查交割"}
        complete = self.conn.execute(
            "SELECT 1 FROM handoffs WHERE stack_id=? AND complete=1 LIMIT 1",
            (coupon["stack_id"],),
        ).fetchone()
        if not complete:
            return {
                "step": GATE_HANDOFF_HISTORY,
                "pass": False,
                "code": "handoff_incomplete",
                "message": "历史交割未齐全",
            }
        return {"step": GATE_HANDOFF_HISTORY, "pass": True, "code": "handoff_complete"}

    def _permit_gate(self, migration: sqlite3.Row | None) -> dict[str, Any]:
        if migration is None:
            return {"step": GATE_MIGRATION_PERMIT, "pass": False,
                    "code": "migration_permit_missing", "message": "没有柜台迁移许可"}
        if migration["status"] != "approved":
            return {"step": GATE_MIGRATION_PERMIT, "pass": False,
                    "code": f"permit_{migration['status']}",
                    "message": f"迁移许可状态 {migration['status']}"}
        return {"step": GATE_MIGRATION_PERMIT, "pass": True, "code": "permit_approved",
                "new_station_id": migration["new_station_id"],
                "service_window": migration["service_window"]}

    def _correction_gate(self, coupon: sqlite3.Row | None) -> dict[str, Any]:
        if coupon is None:
            return {"step": GATE_CURRENT_CORRECTION, "pass": False,
                    "code": "no_coupon_record", "message": "无券可查更正状态"}
        blocked = (
            coupon["status"] in BLOCKING_COUPON_STATUS
            or coupon["correction_state"].startswith("reprint")
        )
        if blocked:
            return {
                "step": GATE_CURRENT_CORRECTION,
                "pass": False,
                "code": "unresolved_correction",
                "message": f"当前更正 {coupon['correction_state']} / 状态 {coupon['status']} 未了结",
            }
        return {"step": GATE_CURRENT_CORRECTION, "pass": True,
                "code": "correction_clear", "correction_state": coupon["correction_state"]}

    def _old_cabinet_gate(self, route: str) -> dict[str, Any]:
        if route != "jit":
            # The offline letter is verifiable at the new station without it.
            return {"step": GATE_OLD_CABINET_LINK, "pass": True,
                    "code": "offline_route_needs_no_live_link"}
        if not self.old_cabinet_reachable:
            return {"step": GATE_OLD_CABINET_LINK, "pass": False,
                    "code": "old_cabinet_offline",
                    "message": "旧柜短时离线，新站此刻无法核对上游事实"}
        return {"step": GATE_OLD_CABINET_LINK, "pass": True, "code": "old_cabinet_reachable"}

    def evaluate_migration(self, person_id: str, migration_id: str, route: str) -> dict[str, Any]:
        if route not in ("offline_letter", "jit"):
            raise ValidationError("route must be offline_letter or jit")
        person = self._get_row("migration_persons", "person_id", person_id)
        migration = self.conn.execute(
            "SELECT * FROM counter_migrations WHERE migration_id=?", (migration_id,)
        ).fetchone()
        coupon = self._anchor_coupon(person)

        gates = [
            self._claim_fact_gate(person, coupon),
            self._open_service_gate(person_id),
            self._handoff_gate(coupon),
            self._permit_gate(migration),
            self._correction_gate(coupon),
            self._old_cabinet_gate(route),
        ]
        first_fail = next((g for g in gates if not g["pass"]), None)
        return {
            "person_id": person_id,
            "migration_id": migration_id,
            "route": route,
            "eligible": first_fail is None,
            "block_step": first_fail["step"] if first_fail else "",
            "block_code": first_fail["code"] if first_fail else "",
            "gates": gates,
            "slot": self.current_slot or 0,
        }

    # ---------- migration cases ----------

    def apply_migration_case(
        self,
        person_id: str,
        migration_id: str,
        route: str,
        *,
        urgency: str = "normal",
    ) -> dict[str, Any]:
        evaluation = self.evaluate_migration(person_id, migration_id, route)
        existing = self.conn.execute(
            "SELECT * FROM migration_cases WHERE person_id=? AND migration_id=?",
            (person_id, migration_id),
        ).fetchone()
        case_id = existing["case_id"] if existing else new_id("CASE")
        status = "eligible" if evaluation["eligible"] else "blocked"
        with self.lock, self.conn:
            if existing:
                self.conn.execute(
                    """UPDATE migration_cases
                       SET route=?, urgency=?, status=?, block_step=?, block_code=?,
                           gates_json=?, slot=?, updated_at=?
                       WHERE case_id=?""",
                    (
                        route,
                        urgency,
                        status,
                        evaluation["block_step"],
                        evaluation["block_code"],
                        json.dumps(evaluation["gates"], ensure_ascii=False),
                        self.current_slot or 0,
                        self._now(),
                        case_id,
                    ),
                )
            else:
                self.conn.execute(
                    """INSERT INTO migration_cases
                       (case_id, person_id, migration_id, anchor_ticket_no, route,
                        urgency, status, block_step, block_code, gates_json, slot,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        case_id,
                        person_id,
                        migration_id,
                        self._get_row("migration_persons", "person_id", person_id)["anchor_ticket_no"],
                        route,
                        urgency,
                        status,
                        evaluation["block_step"],
                        evaluation["block_code"],
                        json.dumps(evaluation["gates"], ensure_ascii=False),
                        self.current_slot or 0,
                        self._now(),
                        self._now(),
                    ),
                )
            self._audit(
                "migration_case_applied",
                "case",
                case_id,
                {"status": status, "block_step": evaluation["block_step"], "route": route},
            )
        out = self.get_case(case_id)
        out["evaluation"] = evaluation
        return out

    def get_case(self, case_id: str) -> dict[str, Any]:
        row = self._get_row("migration_cases", "case_id", case_id)
        out = dict(row)
        out["gates"] = json.loads(row["gates_json"])
        out["guided"] = bool(row["guided"])
        out["accepted_arrangement"] = bool(row["accepted_arrangement"])
        return out

    def _require_eligible_case(self, case_id: str) -> sqlite3.Row:
        case = self._get_row("migration_cases", "case_id", case_id)
        if case["status"] != "eligible":
            raise EligibilityError(
                "migration case is not eligible",
                details={"case_id": case_id, "block_step": case["block_step"],
                         "block_code": case["block_code"]},
            )
        return case

    def record_arrangement_accepted(self, case_id: str) -> dict[str, Any]:
        self._get_row("migration_cases", "case_id", case_id)
        with self.lock, self.conn:
            self.conn.execute(
                "UPDATE migration_cases SET accepted_arrangement=1, updated_at=? WHERE case_id=?",
                (self._now(), case_id),
            )
            self._audit("migration_arrangement_accepted", "case", case_id)
        return self.get_case(case_id)

    # ---------- notification readiness (separate step from eligibility) ----------

    def notification_readiness(self, case_id: str) -> dict[str, Any]:
        case = self._get_row("migration_cases", "case_id", case_id)
        steps: list[dict[str, Any]] = []
        # Re-derive eligibility from the factual gates rather than trusting the
        # persisted case status: consent changes are a separate step and must
        # not masquerade as an eligibility failure.
        evaluation = self.evaluate_migration(
            case["person_id"], case["migration_id"], case["route"]
        )
        eligible = evaluation["eligible"]
        steps.append({
            "step": "eligibility",
            "pass": eligible,
            "code": "eligible" if eligible else evaluation["block_code"],
            "block_step": "" if eligible else evaluation["block_step"],
        })
        consent = self.current_contact_consent(case["person_id"])
        consent_ok = bool(consent and consent["allowed"])
        steps.append({
            "step": STEP_CONTACT_CONSENT,
            "pass": consent_ok,
            "code": "consent_allowed" if consent_ok else "contact_consent_required",
            "channel": consent["channel"] if consent else None,
        })
        link_ok = case["route"] != "jit" or self.old_cabinet_reachable
        steps.append({"step": GATE_OLD_CABINET_LINK, "pass": link_ok,
                      "code": "ok" if link_ok else "old_cabinet_offline"})
        first_fail = next((s for s in steps if not s["pass"]), None)
        return {
            "case_id": case_id,
            "ready": first_fail is None,
            "block_step": first_fail["step"] if first_fail else "",
            "block_code": first_fail["code"] if first_fail else "",
            "steps": steps,
        }

    def _record_notification(
        self,
        case: sqlite3.Row,
        channel: str,
        *,
        letter_id: str | None = None,
        delivered: bool = True,
    ) -> dict[str, Any]:
        existing = self.conn.execute(
            "SELECT * FROM migration_notifications WHERE case_id=?", (case["case_id"],)
        ).fetchone()
        if existing:
            # Idempotent: one usable notice per case, never delivered twice.
            return dict(existing)
        notification_id = new_id("NOTIF")
        tracking_code = _tracking("TRK")
        ts = self._now()
        with self.lock, self.conn:
            self.conn.execute(
                """INSERT INTO migration_notifications
                   (notification_id, case_id, person_id, channel, tracking_code,
                    status, letter_id, slot, created_at, delivered_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    notification_id,
                    case["case_id"],
                    case["person_id"],
                    channel,
                    tracking_code,
                    "delivered" if delivered else "generated",
                    letter_id,
                    self.current_slot or 0,
                    ts,
                    ts if delivered else None,
                ),
            )
            self.conn.execute(
                """INSERT INTO delivery_ledger
                   (ledger_id, notification_id, person_id, case_id, channel,
                    tracking_code, result, slot, receipt_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    new_id("LED"),
                    notification_id,
                    case["person_id"],
                    case["case_id"],
                    channel,
                    tracking_code,
                    "delivered" if delivered else "generated",
                    self.current_slot or 0,
                    json.dumps({"receipt": "投递回执", "slot": self.current_slot},
                               ensure_ascii=False),
                    ts,
                ),
            )
            self._audit(
                "migration_notification_delivered" if delivered
                else "migration_notification_generated",
                "notification",
                notification_id,
                {"case_id": case["case_id"], "channel": channel},
            )
        return dict(self._get_row("migration_notifications", "notification_id", notification_id))

    # ---------- route A: offline named letter (primary intake) ----------

    def issue_offline_letter(self, case_id: str, *, valid_until: str) -> dict[str, Any]:
        case = self._require_eligible_case(case_id)
        if case["route"] != "offline_letter":
            raise ValidationError("jit cases have no pre-existing letter promise")
        existing_letter = self.conn.execute(
            "SELECT * FROM offline_letters WHERE case_id=?", (case_id,)
        ).fetchone()
        if existing_letter:
            return self._letter_view(existing_letter, include_named_content=False)

        readiness = self.notification_readiness(case_id)
        if not readiness["ready"]:
            raise EligibilityError(
                "cannot issue letter before contact authorization",
                details=readiness,
            )
        migration = self._get_row(
            "counter_migrations", "migration_id", case["migration_id"]
        )
        person = self._get_row("migration_persons", "person_id", case["person_id"])
        letter_id = new_id("LTR")
        tracking_code = _tracking("LTR")
        ts = self._now()
        payload = {
            "letter_id": letter_id,
            "case_id": case_id,
            "person_id": case["person_id"],
            "migration_id": case["migration_id"],
            "new_station_id": migration["new_station_id"],
            "service_window": migration["service_window"],
            "issued_at": ts,
            "valid_until": valid_until,
        }
        envelope = {"payload": payload, "signature": _letter_sign(payload)}

        with self.lock, self.conn:
            # One in-person sign-off per letter at the old cabinet.
            self.conn.execute(
                """INSERT INTO acknowledgments
                   (ack_id, person_id, ref_type, ref_id, purpose, slot, signed_at)
                   VALUES (?, ?, 'case', ?, 'letter_face_sign', ?, ?)""",
                (new_id("ACK"), case["person_id"], case_id,
                 self.current_slot or 0, ts),
            )
            self.conn.execute(
                """INSERT INTO offline_letters
                   (letter_id, case_id, person_id, tracking_code, envelope_json,
                    issued_slot, issued_at, valid_until, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)""",
                (
                    letter_id,
                    case_id,
                    case["person_id"],
                    tracking_code,
                    json.dumps(envelope, ensure_ascii=False),
                    self.current_slot or 0,
                    ts,
                    valid_until,
                    ts,
                ),
            )
            self._audit("offline_letter_issued", "letter", letter_id,
                        {"case_id": case_id, "valid_until": valid_until})
        row = self._get_row("offline_letters", "letter_id", letter_id)
        notification = self._record_notification(
            case, "offline_letter", letter_id=letter_id
        )
        view = self._letter_view(row, include_named_content=False)
        # Named letter text is shown once, like a sealed print manifest; it is
        # not reconstructed by public/verification APIs later.
        view["named_letter_once"] = {
            "holder_name": person["holder_name"],
            "letter_id": letter_id,
            "tracking_code": tracking_code,
            "new_station_id": migration["new_station_id"],
            "service_window": migration["service_window"],
            "valid_until": valid_until,
            "notice": "请凭此信在新站帮扶续办窗口取一次签到号；本通知不发放福利",
        }
        view["notification"] = dict(notification)
        return view

    def stop_letter(self, letter_id: str, *, reference: str) -> dict[str, Any]:
        letter = self._get_row("offline_letters", "letter_id", letter_id)
        if letter["status"] != "active":
            raise ConflictError(f"letter is already {letter['status']}")
        notice_id = new_id("STOP")
        with self.lock, self.conn:
            self.conn.execute(
                """INSERT INTO stop_notices
                   (notice_id, letter_id, reference, received_slot, received_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (notice_id, letter_id, reference, self.current_slot or 0,
                 self._now(), self._now()),
            )
            self.conn.execute(
                "UPDATE offline_letters SET status='stopped', stop_notice_id=? WHERE letter_id=?",
                (notice_id, letter_id),
            )
            self._correction(
                "offline_letter_stopped",
                "letter",
                letter_id,
                f"新站收到正式停止信件通知：{reference}",
                before={"status": letter["status"]},
                after={"status": "stopped", "notice_id": notice_id},
            )
        return self._letter_view(
            self._get_row("offline_letters", "letter_id", letter_id),
            include_named_content=False,
        )

    def verify_letter(self, tracking_code: str) -> dict[str, Any]:
        """Offline verification at the new station.

        Uses only local facts: the HMAC envelope, the written validity window
        and any formal stop notice. Contact consent is deliberately *not*
        consulted: a lawfully issued letter survives later consent withdrawal
        until expiry or a stop notice. No holder identity is returned.
        """
        row = self.conn.execute(
            "SELECT * FROM offline_letters WHERE tracking_code=?", (tracking_code,)
        ).fetchone()
        if row is None:
            return {"valid": False, "tracking_code": tracking_code,
                    "reasons": ["unknown_tracking_code"]}
        envelope = json.loads(row["envelope_json"])
        reasons: list[str] = []
        if not hmac.compare_digest(
            envelope.get("signature", ""), _letter_sign(envelope.get("payload", {}))
        ):
            reasons.append("bad_signature")
        if row["status"] == "stopped":
            reasons.append("stopped_by_formal_notice")
        if self._now() > row["valid_until"]:
            reasons.append("expired")
        payload = envelope["payload"]
        return {
            "valid": not reasons,
            "tracking_code": tracking_code,
            "letter_id": row["letter_id"],
            "case_id": row["case_id"],
            "new_station_id": payload["new_station_id"],
            "service_window": payload["service_window"],
            "valid_until": row["valid_until"],
            "status": row["status"],
            "reasons": reasons,
        }

    def _letter_view(self, row: sqlite3.Row, *, include_named_content: bool) -> dict[str, Any]:
        out = dict(row)
        out["envelope"] = json.loads(row["envelope_json"])
        del out["envelope_json"]
        return out

    # ---------- route B: just-in-time contact (no letter promise) ----------

    def generate_jit_notification(self, case_id: str) -> dict[str, Any]:
        case = self._require_eligible_case(case_id)
        if case["route"] != "jit":
            raise ValidationError("offline-letter cases use issue_offline_letter")
        if self.conn.execute(
            "SELECT 1 FROM offline_letters WHERE case_id=?", (case_id,)
        ).fetchone():
            raise ConflictError("jit route cannot rely on a pre-existing letter")
        readiness = self.notification_readiness(case_id)
        if not readiness["ready"]:
            raise EligibilityError(
                "jit notification not ready", details=readiness
            )
        consent = self.current_contact_consent(case["person_id"])
        return dict(self._record_notification(case, consent["channel"]))

    # ---------- new station: queue ticket, progress check, appointment, sign-in ----------

    def _usable_notification(self, case: sqlite3.Row) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM migration_notifications WHERE case_id=? AND status='delivered'",
            (case["case_id"],),
        ).fetchone()

    def take_queue_ticket(self, case_id: str) -> dict[str, Any]:
        case = self._get_row("migration_cases", "case_id", case_id)
        existing = self.conn.execute(
            "SELECT * FROM queue_tickets WHERE case_id=?", (case_id,)
        ).fetchone()
        if existing:
            return dict(existing)

        notification = self._usable_notification(case)
        if notification is None:
            raise EligibilityError(
                "no usable migration notice on file",
                details={"case_id": case_id, "step": "notification"},
            )
        if case["route"] == "offline_letter":
            letter = self.conn.execute(
                "SELECT * FROM offline_letters WHERE case_id=?", (case_id,)
            ).fetchone()
            verification = self.verify_letter(letter["tracking_code"])
            if not verification["valid"]:
                raise EligibilityError(
                    "offline letter cannot be used at the new station",
                    details=verification,
                )
        migration = self._get_row(
            "counter_migrations", "migration_id", case["migration_id"]
        )
        queue_id = new_id("QUEUE")
        tracking_code = _tracking("Q")
        ts = self._now()
        with self.lock, self.conn:
            self.conn.execute(
                """INSERT INTO queue_tickets
                   (queue_id, case_id, tracking_code, window_id, slot, status, created_at)
                   VALUES (?, ?, ?, ?, ?, 'issued', ?)""",
                (queue_id, case_id, tracking_code,
                 migration["service_window"], self.current_slot or 0, ts),
            )
            # First independent sign-in: picking up the continuation number.
            self.conn.execute(
                """INSERT INTO signins
                   (signin_id, case_id, queue_id, kind, slot, signed_at)
                   VALUES (?, ?, ?, 'queue_pickup', ?, ?)""",
                (new_id("SIGN"), case_id, queue_id, self.current_slot or 0, ts),
            )
            self._audit("queue_ticket_issued", "queue", queue_id,
                        {"case_id": case_id, "window": migration["service_window"]})
        return dict(self._get_row("queue_tickets", "queue_id", queue_id))

    def check_original_service(self, case_id: str) -> dict[str, Any]:
        """The clerk must inspect how far the original service actually got."""
        case = self._get_row("migration_cases", "case_id", case_id)
        services = [
            self.get_person_service(r["service_id"])
            for r in self.conn.execute(
                "SELECT service_id FROM person_services WHERE person_id=? ORDER BY rowid",
                (case["person_id"],),
            ).fetchall()
        ]
        snapshot = {"case_id": case_id, "checked_at": self._now(), "services": services}
        self._audit("original_service_checked", "case", case_id,
                    {"open": [s["service_id"] for s in services if s["state"] == "open"]})
        return snapshot

    def hand_back_appointment(self, case_id: str) -> dict[str, Any]:
        case = self._get_row("migration_cases", "case_id", case_id)
        queue = self.conn.execute(
            "SELECT * FROM queue_tickets WHERE case_id=?", (case_id,)
        ).fetchone()
        if queue is None:
            raise EligibilityError("take a continuation queue number first")
        if self.conn.execute(
            "SELECT 1 FROM appointments WHERE case_id=?", (case_id,)
        ).fetchone():
            return dict(self.conn.execute(
                "SELECT * FROM appointments WHERE case_id=?", (case_id,)
            ).fetchone())

        snapshot = self.check_original_service(case_id)
        open_services = [s for s in snapshot["services"] if s["state"] == "open"]
        unmet = [s["service_id"] for s in open_services if not s["condition_met"]]
        if unmet:
            # The chosen service must be handled once its condition is in place;
            # until then the new-station appointment cannot be handed back.
            raise EligibilityError(
                "service condition not yet met; appointment retained",
                details={"step": "service_condition", "unmet_service_ids": unmet},
            )
        appointment_id = new_id("APT")
        ts = self._now()
        with self.lock, self.conn:
            self.conn.execute(
                """INSERT INTO appointments
                   (appointment_id, case_id, queue_id, service_id,
                    progress_snapshot_json, status, slot, created_at)
                   VALUES (?, ?, ?, ?, ?, 'held', ?, ?)""",
                (
                    appointment_id,
                    case_id,
                    queue["queue_id"],
                    open_services[0]["service_id"] if open_services else "",
                    json.dumps(snapshot, ensure_ascii=False),
                    self.current_slot or 0,
                    ts,
                ),
            )
            self._audit("appointment_handed_back", "appointment", appointment_id,
                        {"case_id": case_id})
        return dict(self._get_row("appointments", "appointment_id", appointment_id))

    def complete_continuation(self, case_id: str) -> dict[str, Any]:
        case = self._get_row("migration_cases", "case_id", case_id)
        appointment = self.conn.execute(
            "SELECT * FROM appointments WHERE case_id=?", (case_id,)
        ).fetchone()
        if appointment is None:
            raise EligibilityError("no held appointment to complete")
        ts = self._now()
        with self.lock, self.conn:
            try:
                # Second, independent sign-in at completion.
                self.conn.execute(
                    """INSERT INTO signins
                       (signin_id, case_id, queue_id, kind, slot, signed_at)
                       VALUES (?, ?, ?, 'completion', ?, ?)""",
                    (new_id("SIGN"), case_id, appointment["queue_id"],
                     self.current_slot or 0, ts),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(
                    "completion sign-in already recorded; it is a one-time independent record"
                ) from exc
            self.conn.execute(
                """UPDATE appointments SET status='completed', returned_at=?
                   WHERE appointment_id=?""",
                (ts, appointment["appointment_id"]),
            )
            self.conn.execute(
                "UPDATE person_services SET state='completed', updated_at=? WHERE person_id=? AND state='open'",
                (ts, case["person_id"]),
            )
            self.conn.execute(
                "UPDATE migration_cases SET status='completed', updated_at=? WHERE case_id=?",
                (ts, case_id),
            )
            self._audit("continuation_completed", "case", case_id,
                        {"appointment_id": appointment["appointment_id"]})
        return self.get_case(case_id)

    # ---------- guided new migration order ----------

    def accept_and_guide(
        self, person_id: str, migration_id: str, route: str, *, valid_until: str | None = None
    ) -> dict[str, Any]:
        """Fill a fresh migration order, actually notify and finish guidance."""
        case = self.apply_migration_case(person_id, migration_id, route, urgency="normal")
        if not case["evaluation"]["eligible"]:
            raise EligibilityError("guided case is not eligible",
                                   details=case["evaluation"])
        if route == "offline_letter":
            if not valid_until:
                raise ValidationError("valid_until required for offline letter route")
            notice = self.issue_offline_letter(case["case_id"], valid_until=valid_until)
        else:
            notice = self.generate_jit_notification(case["case_id"])
        with self.lock, self.conn:
            self.conn.execute(
                "UPDATE migration_cases SET guided=1, updated_at=? WHERE case_id=?",
                (self._now(), case["case_id"]),
            )
            self._audit("migration_guided", "case", case["case_id"])
        return {"case": self.get_case(case["case_id"]), "notice": notice}

    # ---------- verification slips and read models ----------

    def external_slip(self, tracking_code: str) -> dict[str, Any]:
        """Generic slip usable by anyone; never reveals identity/activity/origin."""
        letter = self.conn.execute(
            "SELECT * FROM offline_letters WHERE tracking_code=?", (tracking_code,)
        ).fetchone()
        if letter:
            verification = self.verify_letter(tracking_code)
            return {
                "kind": "offline_letter",
                "valid": verification["valid"],
                "new_station_id": verification.get("new_station_id"),
                "service_window": verification.get("service_window"),
                "valid_until": letter["valid_until"],
                "reasons": verification["reasons"],
                "notice": "本凭条仅说明通知是否有效，不含持券人信息",
            }
        notification = self.conn.execute(
            "SELECT * FROM migration_notifications WHERE tracking_code=?",
            (tracking_code,),
        ).fetchone()
        if notification:
            case = self._get_row("migration_cases", "case_id", notification["case_id"])
            migration = self._get_row(
                "counter_migrations", "migration_id", case["migration_id"]
            )
            return {
                "kind": "migration_notification",
                "valid": notification["status"] == "delivered",
                "new_station_id": migration["new_station_id"],
                "service_window": migration["service_window"],
                "notice": "本凭条仅说明通知是否有效，不含持券人信息",
            }
        return {"valid": False, "reasons": ["unknown_tracking_code"],
                "notice": "本凭条仅说明通知是否有效，不含持券人信息"}

    def delivery_ledger_view(self) -> list[dict[str, Any]]:
        """Privileged reception-desk view: who got a usable path and when."""
        rows = self.conn.execute(
            "SELECT * FROM delivery_ledger ORDER BY rowid"
        ).fetchall()
        out = []
        for row in rows:
            person = self.conn.execute(
                "SELECT holder_name FROM migration_persons WHERE person_id=?",
                (row["person_id"],),
            ).fetchone()
            item = dict(row)
            item["receipt"] = json.loads(row["receipt_json"])
            del item["receipt_json"]
            item["holder_name"] = person["holder_name"] if person else ""
            out.append(item)
        return out

    def schedule_view(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM schedule_entries ORDER BY requested_slot, priority, rowid"
        ).fetchall()]

    def public_notice(self) -> dict[str, Any]:
        migrations = [
            dict(r) for r in self.conn.execute(
                "SELECT migration_id, old_counter_id, new_station_id, service_window,"
                " status, effective_at FROM counter_migrations ORDER BY rowid"
            ).fetchall()
        ]
        return {
            "title": "柜台迁移通用说明（适用于所有顾客）",
            "body": "原活动柜台已迁移。如您持有仍有后续服务的有效领取记录，"
                    "可凭本人取得的有效通知至对应新站帮扶续办窗口取一次签到号。"
                    "本说明不登记、不透露任何持券人、活动参与或旧柜记录信息。",
            "stations": migrations,
        }

    def migration_public_state(self) -> dict[str, Any]:
        """PII-free read model for the broad UI/API."""
        cases = []
        for row in self.conn.execute(
            "SELECT * FROM migration_cases ORDER BY rowid"
        ).fetchall():
            cases.append({
                "case_id": row["case_id"],
                "person_ref": mask_person(row["person_id"]),
                "route": row["route"],
                "urgency": row["urgency"],
                "status": row["status"],
                "block_step": row["block_step"],
                "block_code": row["block_code"],
                "slot": row["slot"],
                "guided": bool(row["guided"]),
                "arrangement_accepted": bool(row["accepted_arrangement"]),
            })
        notifications = [
            {
                "tracking_code": r["tracking_code"],
                "channel": r["channel"],
                "status": r["status"],
                "slot": r["slot"],
            }
            for r in self.conn.execute(
                "SELECT tracking_code, channel, status, slot FROM migration_notifications ORDER BY rowid"
            ).fetchall()
        ]
        letters = [
            {
                "tracking_code": r["tracking_code"],
                "status": r["status"],
                "valid_until": r["valid_until"],
                "issued_slot": r["issued_slot"],
            }
            for r in self.conn.execute(
                "SELECT tracking_code, status, valid_until, issued_slot FROM offline_letters ORDER BY rowid"
            ).fetchall()
        ]
        queue_counts = {
            r["status"]: r["n"]
            for r in self.conn.execute(
                "SELECT status, COUNT(*) AS n FROM queue_tickets GROUP BY status"
            ).fetchall()
        }
        signin_counts = {
            r["kind"]: r["n"]
            for r in self.conn.execute(
                "SELECT kind, COUNT(*) AS n FROM signins GROUP BY kind"
            ).fetchall()
        }
        return {
            "public_notice": self.public_notice(),
            "cases": cases,
            "notifications": notifications,
            "letters": letters,
            "queue_counts": queue_counts,
            "signin_counts": signin_counts,
            "schedule": self.schedule_view(),
            "old_cabinet_reachable": self.old_cabinet_reachable,
            "current_slot": self.current_slot or 0,
        }

    def service_desk_view(self) -> dict[str, Any]:
        """Privileged view for the service desk: identities and consents."""
        persons = [dict(r) for r in self.conn.execute(
            "SELECT * FROM migration_persons ORDER BY rowid"
        ).fetchall()]
        for person in persons:
            person["services"] = [
                self.get_person_service(r["service_id"])
                for r in self.conn.execute(
                    "SELECT service_id FROM person_services WHERE person_id=? ORDER BY rowid",
                    (person["person_id"],),
                ).fetchall()
            ]
            person["latest_consent"] = self.current_contact_consent(person["person_id"])
        cases = [
            self.get_case(r["case_id"])
            for r in self.conn.execute(
                "SELECT case_id FROM migration_cases ORDER BY rowid"
            ).fetchall()
        ]
        return {
            "persons": persons,
            "cases": cases,
            "ledger": self.delivery_ledger_view(),
            "schedule": self.schedule_view(),
            "acknowledgments": [dict(r) for r in self.conn.execute(
                "SELECT * FROM acknowledgments ORDER BY rowid"
            ).fetchall()],
            "stop_notices": [dict(r) for r in self.conn.execute(
                "SELECT * FROM stop_notices ORDER BY rowid"
            ).fetchall()],
            "appointments": [dict(r) for r in self.conn.execute(
                "SELECT * FROM appointments ORDER BY rowid"
            ).fetchall()],
            "signins": [dict(r) for r in self.conn.execute(
                "SELECT * FROM signins ORDER BY rowid"
            ).fetchall()],
        }
