"""Runnable local scenarios: clean happy path and the two-machine incident."""
from __future__ import annotations

from typing import Any

from .service import CouponError, CouponService

SLOT_VALID_UNTIL = "2026-12-03T09:00:00+00:00"


def happy_path(service: CouponService) -> dict[str, Any]:
    """Register material -> independent source -> print -> receipt -> redeem."""
    service.register_material(
        lot_id="LOT-HAPPY", quantity=20, note="新来的防伪刮刮券纸/封包材料"
    )
    source = service.install_independent_source(
        "printer-c", source_id="SRC-HAPPY", seed="happy-independent-demo-seed"
    )
    printed = service.print_packet(
        stack_id="STACK-HAPPY",
        source_id=source["source_id"],
        material_lot_id="LOT-HAPPY",
        count=3,
        ticket_prefix="H",
        title="独立来源演示叠",
        purpose="demo",
        seal_id="SEAL-HAPPY",
    )
    receipt = service.deliver_to_counter(
        "STACK-HAPPY",
        counter_id="COUNTER-1",
        signed_by="柜台签收员小赵",
        receipt_id="RCPT-HAPPY",
    )
    service.claim_coupon(
        "H-001", holder_name="演示顾客", counter_id="COUNTER-1"
    )
    secret = next(
        item["secret"]
        for item in printed["print_manifest_once"]
        if item["ticket_no"] == "H-001"
    )
    redemption = service.redeem_coupon(
        "H-001", secret, counter_id="COUNTER-1", benefit="演示福利：一杯热饮"
    )
    return {
        "material_lot_id": "LOT-HAPPY",
        "source_id": source["source_id"],
        "segment_id": source["segment_id"],
        "stack_id": "STACK-HAPPY",
        "receipt_id": receipt["receipt_id"],
        "redeemed_ticket": "H-001",
        "redemption": redemption,
        "print_manifest_once": printed["print_manifest_once"],
    }


def incident_setup(service: CouponService) -> dict[str, Any]:
    """Create A's interrupted real-name stack and B restored from same backup."""
    service.register_material(
        lot_id="LOT-INCIDENT", quantity=100, note="甲机实名预订券与乙机活动券材料"
    )
    backup = service.create_shared_backup(
        backup_id="BACKUP-1367",
        seed="fixed-demo-backup-secret-state",
        segment_id="SEG-OLD-SHARED",
    )
    source_a = service.restore_source_from_backup(
        "BACKUP-1367", "printer-a", source_id="SRC-A-OLD"
    )
    source_b = service.restore_source_from_backup(
        "BACKUP-1367", "printer-b", source_id="SRC-B-OLD"
    )

    printed_a = service.print_packet(
        stack_id="STACK-A-RESERVED",
        source_id=source_a["source_id"],
        material_lot_id="LOT-INCIDENT",
        count=3,
        planned_count=6,
        ticket_nos=["A-RES-001", "A-RES-002", "A-RES-003"],
        title="甲机昨夜实名预订券（印到一半）",
        purpose="real_name_reservation",
        holder_names=["林预订", "陈已领", "周未领"],
        real_name=True,
        seal_id="SEAL-A-CABINET",
        note="夜间断电，计划六张仅印三张",
    )
    handoff = service.create_handoff(
        "STACK-A-RESERVED",
        handoff_id="HANDOFF-A-OLD",
        from_party="甲机/夜班",
        to_party="旧柜",
        complete=False,
        documents=["印制见证(末段前)"],
        missing=["最后连续使用记录复核", "旧交接单", "柜台收货回执"],
        signed_by="",
        note="回执未全",
    )
    return {
        "backup": backup,
        "source_a": source_a,
        "source_b": source_b,
        "printed_a": printed_a,
        "handoff": handoff,
    }


def build_full_correction_demo(service: CouponService) -> dict[str, Any]:
    """A complete run used by CLI/web seed: both follow-ups and recovery."""
    happy = happy_path(service)
    setup = incident_setup(service)
    a_manifest = setup["printed_a"]["print_manifest_once"]

    cabinet = service.visit_old_cabinet("STACK-A-RESERVED")
    service.complete_handoff(
        "HANDOFF-A-OLD",
        documents=["旧交接单-A01", "连续记录", "封条核验", "柜台回执"],
        signed_by="补签",
        counter_id="COUNTER-2",
    )
    a_receipt_row = service.conn.execute(
        "SELECT receipt_id FROM counter_receipts WHERE stack_id='STACK-A-RESERVED'"
    ).fetchone()
    a_receipt_id = a_receipt_row["receipt_id"]

    service.claim_coupon("A-RES-002", holder_name="陈已领", counter_id="COUNTER-2")
    a1_secret = next(x["secret"] for x in a_manifest if x["ticket_no"] == "A-RES-001")
    a1_redemption = service.redeem_coupon(
        "A-RES-001", a1_secret, counter_id="COUNTER-2", benefit="实名预订福利"
    )

    # B had already used the same restored state before the overlap was known.
    printed_b = service.print_packet(
        stack_id="STACK-B-OLD-REPRINT",
        source_id=setup["source_b"]["source_id"],
        material_lot_id="LOT-INCIDENT",
        count=3,
        ticket_nos=["B-EVT-101", "B-EVT-102", "B-EVT-103"],
        title="乙机临时活动普通券（误用旧段）",
        purpose="temporary_event",
        seal_id="SEAL-B-OLD",
    )

    finding = service.confirm_reprint_from_witnesses("SEG-OLD-SHARED")

    # Recovery: a genuinely new independent source and a clean replacement stack.
    new_source = service.install_independent_source(
        "printer-b",
        source_id="SRC-B-NEW",
        seed="brand-new-b-source-after-incident",
    )
    replacement = service.print_packet(
        stack_id="STACK-B-NEW",
        source_id=new_source["source_id"],
        material_lot_id="LOT-INCIDENT",
        count=3,
        ticket_prefix="N",
        title="乙机新独立来源更正叠",
        purpose="replacement",
        seal_id="SEAL-B-NEW",
    )

    # Only the counter receipt target is corrected to the other stack.
    retarget = service.retarget_counter_receipt(
        a_receipt_id,
        "STACK-B-NEW",
        reason="核查确认 COUNTER-2 实际签收的是新来源另一叠；A 叠留查",
        signed_by="柜台组长",
    )
    # Link the two salvageable real-name corrections to independent-source
    # replacement tickets. The already-honored A-RES-001 intentionally has no
    # replacement order.
    for original_ticket, new_ticket in (
        ("A-RES-002", "N-001"),
        ("A-RES-003", "N-002"),
    ):
        order = service.conn.execute(
            "SELECT replacement_id FROM replacement_orders WHERE original_ticket_no=?",
            (original_ticket,),
        ).fetchone()
        service.complete_replacement_order(
            order["replacement_id"],
            new_stack_id="STACK-B-NEW",
            new_ticket_no=new_ticket,
        )

    # The retarget moved the receipt to the new stack. It can now be claimed.
    service.claim_coupon("N-001", holder_name="陈已领（更正换发）", counter_id="COUNTER-2")
    n1_secret = next(
        x["secret"]
        for x in replacement["print_manifest_once"]
        if x["ticket_no"] == "N-001"
    )
    n1_redemption = service.redeem_coupon(
        "N-001", n1_secret, counter_id="COUNTER-2", benefit="更正后新活动福利"
    )

    return {
        "happy_path": happy,
        "incident": {
            "a_manifest_once": a_manifest,
            "b_manifest_once": printed_b["print_manifest_once"],
            "cabinet": cabinet["stack_id"],
            "a_receipt_id": a_receipt_id,
            "a1_redemption": a1_redemption,
            "finding": finding,
            "new_source_id": new_source["source_id"],
            "replacement_manifest_once": replacement["print_manifest_once"],
            "retargeted_receipt": retarget,
            "n1_redemption": n1_redemption,
        },
    }


# --------------------------------------------------------------------------
# Counter relocation narrative: migration notices, offline letters and the
# new-station continuation intake across three discrete slots (格).
# --------------------------------------------------------------------------


def migration_demo(service: CouponService) -> dict[str, Any]:
    """Build and run the full relocation narrative; returns a traceable report."""
    service.set_slot(1)

    # Clean, provenance-valid coupon base for the relocation exercise.
    service.register_material(
        lot_id="LOT-MIG", quantity=30, note="旧厂馆本地公益券材料"
    )
    source = service.install_independent_source(
        "printer-mig", source_id="SRC-MIG", seed="migration-independent-seed"
    )
    printed = service.print_packet(
        stack_id="STACK-MIG",
        source_id=source["source_id"],
        material_lot_id="LOT-MIG",
        count=5,
        ticket_nos=["MIG-A", "MIG-B", "MIG-R", "MIG-E", "MIG-X"],
        title="旧厂馆公益券叠",
        purpose="relief_activity",
        seal_id="SEAL-MIG",
    )
    service.deliver_to_counter(
        "STACK-MIG",
        counter_id="COUNTER-OLD",
        signed_by="旧柜签收员",
        receipt_id="RCPT-MIG",
    )
    for ticket, name in (
        ("MIG-A", "安同格"),
        ("MIG-B", "白安全"),
        ("MIG-R", "任兑完"),
        ("MIG-E", "鄂引导"),
    ):
        service.claim_coupon(ticket, holder_name=name, counter_id="COUNTER-OLD")
    # MIG-X stays at_counter: only a receipt-book line, never actually issued.

    migration = service.register_counter_migration(
        "MIG-OLD-TO-NEW",
        "COUNTER-OLD",
        "STATION-NEW",
        service_window="帮扶续办窗口W3",
        effective_slot=1,
        note="旧柜迁走，新站接手后续办理",
    )

    persons = [
        ("P-A", "安同格", "MIG-A"),
        ("P-B", "白安全", "MIG-B"),
        ("P-R", "任兑完", "MIG-R"),
        ("P-E", "鄂引导", "MIG-E"),
        ("P-X", "席未领", "MIG-X"),
    ]
    for person_id, name, ticket in persons:
        service.register_person(
            person_id, name, id_reference=f"ID-{person_id}", anchor_ticket_no=ticket
        )

    # Follow-up services. A/B/E still have open work; R is fully redeemed.
    service.register_person_service(
        "SVC-A", "P-A", "帮扶续办甲", progress_step="claimed",
        condition_text="新站续办条件", condition_met=False,
    )
    service.register_person_service(
        "SVC-B", "P-B", "帮扶续办乙", progress_step="claimed",
        condition_text="新站续办条件", condition_met=False,
    )
    service.register_person_service(
        "SVC-R", "P-R", "帮扶续办丙", state="completed",
        progress_step="fully_redeemed", condition_met=True,
    )
    service.register_person_service(
        "SVC-E", "P-E", "帮扶续办丁", condition_met=True,
    )

    # A receipt-book line is not an issuance fact for P-X.
    service.add_historical_note(
        "ticket", "MIG-X", kind="counter_book_line", actually_claimed=False,
        content={"line": "旧柜收货簿一行，未实际发券"},
    )

    # ---------------- slot 1 ----------------
    service.set_slot(1)
    # A formally applies, authorizes same-slot receipt of a named letter valid
    # through slot 2, and takes the urgent migration order.
    service.record_contact_consent(
        "P-A", "offline_letter", destination="旧柜当面领取", allowed=True
    )
    case_a = service.apply_migration_case(
        "P-A", "MIG-OLD-TO-NEW", "offline_letter", urgency="urgent"
    )
    letter_a = service.issue_offline_letter(
        case_a["case_id"], valid_until=SLOT_VALID_UNTIL
    )
    service.schedule_intake_slot(
        "case", case_a["case_id"], 1, priority=10, title="A 的迁移急单"
    )
    service.record_arrangement_accepted(case_a["case_id"])

    # An unrelated routine service also needs its one in-person sign-off in
    # slot 1; the already-accepted urgent migration order wins, so it moves to
    # the slot-3 backup sign-off.
    routine = service.schedule_intake_slot(
        "routine", "ROUTINE-1", 1, priority=100, title="无关例行服务"
    )
    service.record_in_person_ack(
        "routine", "ROUTINE-1", "routine_backup_signoff"
    )

    # B has no contact authorization yet in slot 1.
    case_b_seed = service.apply_migration_case(
        "P-B", "MIG-OLD-TO-NEW", "jit", urgency="normal"
    )

    # ---------------- slot 2 ----------------
    service.set_slot(2)
    # A arrives at the new station with the offline letter; old-cabinet
    # connectivity is irrelevant on this route.
    service.set_old_cabinet_reachable(False)
    letter_check_a = service.verify_letter(
        letter_a["tracking_code"]
    )
    queue_a = service.take_queue_ticket(case_a["case_id"])
    service.check_original_service(case_a["case_id"])
    # A's service condition is not yet in place: appointment must be retained.
    retained = None
    try:
        service.hand_back_appointment(case_a["case_id"])
    except CouponError as exc:
        retained = {"error": exc.code, "details": exc.details}

    # B completes contact details via a chosen secure channel while the old
    # cabinet is briefly offline.
    service.record_contact_consent(
        "P-B", "secure_channel", destination="b@secure.example", allowed=True
    )
    case_b = service.apply_migration_case(
        "P-B", "MIG-OLD-TO-NEW", "jit", urgency="normal"
    )
    b_blocked = None
    try:
        service.generate_jit_notification(case_b["case_id"])
    except CouponError as exc:
        b_blocked = {"error": exc.code, "details": exc.details}

    # ---------------- slot 3 ----------------
    service.set_slot(3)
    service.set_old_cabinet_reachable(True)
    case_b = service.apply_migration_case(
        "P-B", "MIG-OLD-TO-NEW", "jit", urgency="normal"
    )
    notif_b = service.generate_jit_notification(case_b["case_id"])
    service.record_arrangement_accepted(case_b["case_id"])
    queue_b = service.take_queue_ticket(case_b["case_id"])
    service.check_original_service(case_b["case_id"])

    # A's chosen service now meets its condition and must be handled.
    service.mark_service_condition_met("SVC-A", met=True, progress_step="condition_met")
    appointment_a = service.hand_back_appointment(case_a["case_id"])
    completed_a = service.complete_continuation(case_a["case_id"])

    # B completes in slot 3 as well.
    service.mark_service_condition_met("SVC-B", met=True, progress_step="condition_met")
    appointment_b = service.hand_back_appointment(case_b["case_id"])
    completed_b = service.complete_continuation(case_b["case_id"])

    # A fresh migration order is actually notified and guided (E). The JIT
    # route uses the latest contact authorization at send time.
    service.record_contact_consent(
        "P-E", "secure_channel", destination="e@secure.example", allowed=True
    )
    guided = service.accept_and_guide(
        "P-E", "MIG-OLD-TO-NEW", "jit", valid_until=SLOT_VALID_UNTIL
    )

    report = {
        "migration": migration,
        "print_manifest_once": printed["print_manifest_once"],
        "slot1": {
            "case_a": case_a,
            "letter_a_once": letter_a["named_letter_once"],
            "letter_a_tracking_code": letter_a["tracking_code"],
            "notification_a": letter_a["notification"],
            "routine_schedule": routine,
            "case_b_seed_status": case_b_seed["status"],
        },
        "slot2": {
            "old_cabinet_reachable": False,
            "letter_check_a": letter_check_a,
            "queue_a": queue_a,
            "appointment_retained": retained,
            "case_b": case_b,
            "b_notification_blocked": b_blocked,
        },
        "slot3": {
            "old_cabinet_reachable": True,
            "notification_b": notif_b,
            "queue_b": queue_b,
            "appointment_a": appointment_a,
            "completed_a": completed_a,
            "appointment_b": appointment_b,
            "completed_b": completed_b,
            "guided_e": guided,
        },
        "public_state": service.migration_public_state(),
        "service_desk": service.service_desk_view(),
    }
    return report


def migration_stop_probes(service: CouponService) -> dict[str, Any]:
    """Run the two negative probes and report exactly where each one stops.

    Each probe runs on an isolated rebuilt narrative so the two changes cannot
    mask each other: probe 1 swaps the upstream record for a historical note
    saying the coupon was never actually issued; probe 2 changes only the
    service-desk contact consent after a lawful letter was issued.
    """
    first = CouponService(":memory:")
    report = migration_demo(first)
    case_a_id = report["slot1"]["case_a"]["case_id"]

    # ---- probe 1: upstream record replaced by a not-actually-claimed note ----
    first.set_slot(4)
    first.add_historical_note(
        "person", "P-A", kind="upstream_replacement_note", actually_claimed=False,
        supersedes=True, content={"replaces": "upstream_claim_record"},
    )
    evaluation_a = first.evaluate_migration(
        "P-A", "MIG-OLD-TO-NEW", "offline_letter"
    )
    case_a_recheck = first.apply_migration_case(
        "P-A", "MIG-OLD-TO-NEW", "offline_letter", urgency="urgent"
    )

    # The fully-redeemed person R never re-enters the intake scope.
    evaluation_r = first.evaluate_migration(
        "P-R", "MIG-OLD-TO-NEW", "offline_letter"
    )
    # The receipt-book-only person X stops at the very first fact gate.
    evaluation_x = first.evaluate_migration(
        "P-X", "MIG-OLD-TO-NEW", "jit"
    )

    # ---- probe 2 (isolated): change only the contact consent ----------------
    second = CouponService(":memory:")
    report2 = migration_demo(second)
    case_a2_id = report2["slot1"]["case_a"]["case_id"]
    letter_code = report2["slot1"]["letter_a_tracking_code"]
    # Stay within the letter's written validity window and keep A's factual
    # eligibility intact, so the *only* changed variable is contact consent.
    second.set_slot(2)
    second.conn.execute(
        "UPDATE person_services SET state='open', condition_met=0 WHERE service_id='SVC-A'"
    )
    second.conn.execute(
        "UPDATE migration_cases SET status='eligible', block_step='', block_code='' WHERE case_id=?",
        (case_a2_id,),
    )
    second.record_contact_consent(
        "P-A", "offline_letter", destination="已撤回", allowed=False
    )
    readiness_after_withdrawal = second.notification_readiness(case_a2_id)
    # The already-issued, lawfully approved letter is still usable offline.
    letter_after_withdrawal = second.verify_letter(letter_code)
    # A formal stop notice is the only thing that retires the letter early.
    stopped_letter = second.stop_letter(
        letter_after_withdrawal["letter_id"], reference="正式停信函 STOP-001"
    )
    letter_after_stop = second.verify_letter(letter_code)
    # No pre-existing letter commitment exists on a JIT case. Restore B to an
    # open, eligible state so the route guard (not the eligibility gate) fires.
    second.conn.execute(
        "UPDATE person_services SET state='open', condition_met=0 WHERE service_id='SVC-B'"
    )
    case_b2_id = second.conn.execute(
        "SELECT case_id FROM migration_cases WHERE person_id='P-B'"
    ).fetchone()["case_id"]
    second.conn.execute(
        "UPDATE migration_cases SET status='eligible', block_step='', block_code='' WHERE case_id=?",
        (case_b2_id,),
    )
    jit_block = None
    try:
        second.issue_offline_letter(
            case_b2_id, valid_until="2026-12-31T00:00:00+00:00"
        )
    except CouponError as exc:
        jit_block = exc.code

    first.close()
    second.close()
    report["probes"] = {
        "claim_fact_replaced": {
            "eligible": evaluation_a["eligible"],
            "block_step": evaluation_a["block_step"],
            "block_code": evaluation_a["block_code"],
            "case_status": case_a_recheck["status"],
        },
        "fully_redeemed_person": {
            "eligible": evaluation_r["eligible"],
            "block_step": evaluation_r["block_step"],
            "block_code": evaluation_r["block_code"],
        },
        "receipt_book_line_only": {
            "eligible": evaluation_x["eligible"],
            "block_step": evaluation_x["block_step"],
            "block_code": evaluation_x["block_code"],
        },
        "consent_withdrawn_only": {
            "new_notifications_ready": readiness_after_withdrawal["ready"],
            "readiness_block_step": readiness_after_withdrawal["block_step"],
            "readiness_block_code": readiness_after_withdrawal["block_code"],
            "letter_still_valid": letter_after_withdrawal["valid"],
            "letter_status": letter_after_withdrawal["status"],
            "jit_letter_promise_error": jit_block,
        },
        "after_formal_stop_notice": {
            "letter_valid": letter_after_stop["valid"],
            "letter_status": letter_after_stop["status"],
            "reasons": letter_after_stop["reasons"],
            "stop_notice_id": stopped_letter["stop_notice_id"],
        },
    }
    return report
