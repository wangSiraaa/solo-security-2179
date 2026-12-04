"""SQLite persistence.

Persistence matters here: restarting the local process must not forget a
redemption and thereby permit a welfare benefit to be issued twice.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS materials (
  lot_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  quantity INTEGER NOT NULL CHECK(quantity >= 0),
  consumed INTEGER NOT NULL DEFAULT 0 CHECK(consumed >= 0),
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS backups (
  backup_id TEXT PRIMARY KEY,
  segment_id TEXT NOT NULL,
  state_secret TEXT NOT NULL,
  envelope_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS segments (
  segment_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  backup_id TEXT,
  status TEXT NOT NULL,
  witness_scope TEXT NOT NULL DEFAULT 'unresolved',
  observed_machines_json TEXT NOT NULL DEFAULT '[]',
  reprint_confirmed INTEGER NOT NULL DEFAULT 0,
  print_frozen INTEGER NOT NULL DEFAULT 0,
  witness_note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
  source_id TEXT PRIMARY KEY,
  machine_id TEXT NOT NULL,
  segment_id TEXT NOT NULL REFERENCES segments(segment_id),
  backup_id TEXT,
  kind TEXT NOT NULL,
  state_secret TEXT NOT NULL,
  epoch INTEGER NOT NULL DEFAULT 1,
  next_seq INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'active',
  checkout_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS witnesses (
  witness_id TEXT PRIMARY KEY,
  segment_id TEXT NOT NULL REFERENCES segments(segment_id),
  source_id TEXT NOT NULL,
  machine_id TEXT NOT NULL,
  from_seq INTEGER NOT NULL,
  to_seq INTEGER NOT NULL,
  chain_hash TEXT NOT NULL,
  envelope_json TEXT NOT NULL,
  valid_signature INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stacks (
  stack_id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  purpose TEXT NOT NULL DEFAULT 'ordinary',
  machine_id TEXT NOT NULL,
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  segment_id TEXT NOT NULL REFERENCES segments(segment_id),
  material_lot_id TEXT REFERENCES materials(lot_id),
  planned_count INTEGER NOT NULL DEFAULT 0,
  print_count INTEGER NOT NULL DEFAULT 0,
  seal_id TEXT,
  seal_status TEXT NOT NULL DEFAULT 'none',
  provenance_status TEXT NOT NULL,
  custody_status TEXT NOT NULL,
  active_receipt_id TEXT,
  details_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS coupons (
  ticket_no TEXT PRIMARY KEY,
  stack_id TEXT NOT NULL REFERENCES stacks(stack_id),
  seq INTEGER NOT NULL,
  secret_hash TEXT NOT NULL,
  holder_name TEXT NOT NULL DEFAULT '',
  real_name INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,
  correction_state TEXT NOT NULL DEFAULT 'none',
  correction_note TEXT NOT NULL DEFAULT '',
  replacement_ticket_no TEXT,
  claim_id TEXT,
  claimed_at TEXT,
  redeemed_at TEXT,
  redemption_id TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(stack_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_coupons_secret_hash ON coupons(secret_hash);
CREATE INDEX IF NOT EXISTS idx_coupons_stack ON coupons(stack_id);
CREATE INDEX IF NOT EXISTS idx_coupons_status ON coupons(status);

CREATE TABLE IF NOT EXISTS handoffs (
  handoff_id TEXT PRIMARY KEY,
  stack_id TEXT NOT NULL REFERENCES stacks(stack_id),
  from_party TEXT NOT NULL,
  to_party TEXT NOT NULL,
  complete INTEGER NOT NULL DEFAULT 0,
  documents_json TEXT NOT NULL DEFAULT '[]',
  missing_json TEXT NOT NULL DEFAULT '[]',
  signed_by TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  completed_at TEXT
);

CREATE TABLE IF NOT EXISTS counter_receipts (
  receipt_id TEXT PRIMARY KEY,
  counter_id TEXT NOT NULL,
  stack_id TEXT NOT NULL REFERENCES stacks(stack_id),
  signed_by TEXT NOT NULL,
  received_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  original_stack_id TEXT,
  retarget_reason TEXT NOT NULL DEFAULT '',
  correction_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_receipts_stack_status
  ON counter_receipts(stack_id, status);

CREATE TABLE IF NOT EXISTS claims (
  claim_id TEXT PRIMARY KEY,
  ticket_no TEXT NOT NULL REFERENCES coupons(ticket_no),
  holder_name TEXT NOT NULL,
  id_reference TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS redemptions (
  redemption_id TEXT PRIMARY KEY,
  ticket_no TEXT NOT NULL REFERENCES coupons(ticket_no),
  counter_id TEXT NOT NULL,
  secret_hash TEXT NOT NULL UNIQUE,
  benefit TEXT NOT NULL DEFAULT '虚构福利一份',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS corrections (
  correction_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  aggregate_type TEXT NOT NULL,
  aggregate_id TEXT NOT NULL,
  summary TEXT NOT NULL,
  before_json TEXT NOT NULL DEFAULT '{}',
  after_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS replacement_orders (
  replacement_id TEXT PRIMARY KEY,
  original_ticket_no TEXT NOT NULL REFERENCES coupons(ticket_no),
  correction_id TEXT NOT NULL REFERENCES corrections(correction_id),
  reason TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending_independent_source',
  new_stack_id TEXT,
  new_ticket_no TEXT,
  created_at TEXT NOT NULL,
  completed_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_events (
  event_id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_type TEXT NOT NULL,
  aggregate_type TEXT NOT NULL DEFAULT '',
  aggregate_id TEXT NOT NULL DEFAULT '',
  detail_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);

-- ---------- counter relocation / migration continuation domain ----------

CREATE TABLE IF NOT EXISTS migration_persons (
  person_id TEXT PRIMARY KEY,
  holder_name TEXT NOT NULL,
  id_reference TEXT NOT NULL DEFAULT '',
  anchor_ticket_no TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS counter_migrations (
  migration_id TEXT PRIMARY KEY,
  old_counter_id TEXT NOT NULL,
  new_station_id TEXT NOT NULL,
  service_window TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'approved',
  effective_at TEXT NOT NULL,
  correction_ref TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS person_services (
  service_id TEXT PRIMARY KEY,
  person_id TEXT NOT NULL,
  service_name TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'open',
  progress_step TEXT NOT NULL DEFAULT 'claimed',
  condition_text TEXT NOT NULL DEFAULT '',
  condition_met INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS migration_cases (
  case_id TEXT PRIMARY KEY,
  person_id TEXT NOT NULL,
  migration_id TEXT NOT NULL,
  anchor_ticket_no TEXT NOT NULL,
  route TEXT NOT NULL,
  urgency TEXT NOT NULL DEFAULT 'normal',
  status TEXT NOT NULL DEFAULT 'applied',
  block_step TEXT NOT NULL DEFAULT '',
  block_code TEXT NOT NULL DEFAULT '',
  gates_json TEXT NOT NULL DEFAULT '[]',
  guided INTEGER NOT NULL DEFAULT 0,
  accepted_arrangement INTEGER NOT NULL DEFAULT 0,
  slot INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(person_id, migration_id)
);

CREATE TABLE IF NOT EXISTS contact_consents (
  consent_id TEXT PRIMARY KEY,
  person_id TEXT NOT NULL,
  channel TEXT NOT NULL,
  destination TEXT NOT NULL DEFAULT '',
  allowed INTEGER NOT NULL DEFAULT 1,
  slot INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_consents_person
  ON contact_consents(person_id);

CREATE TABLE IF NOT EXISTS acknowledgments (
  ack_id TEXT PRIMARY KEY,
  person_id TEXT NOT NULL DEFAULT '',
  ref_type TEXT NOT NULL,
  ref_id TEXT NOT NULL,
  purpose TEXT NOT NULL,
  slot INTEGER NOT NULL DEFAULT 0,
  signed_at TEXT NOT NULL,
  UNIQUE(ref_type, ref_id, purpose)
);

CREATE TABLE IF NOT EXISTS offline_letters (
  letter_id TEXT PRIMARY KEY,
  case_id TEXT NOT NULL UNIQUE,
  person_id TEXT NOT NULL,
  tracking_code TEXT NOT NULL UNIQUE,
  envelope_json TEXT NOT NULL,
  issued_slot INTEGER NOT NULL DEFAULT 0,
  issued_at TEXT NOT NULL,
  valid_until TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  stop_notice_id TEXT,
  used_at TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stop_notices (
  notice_id TEXT PRIMARY KEY,
  letter_id TEXT NOT NULL,
  reference TEXT NOT NULL DEFAULT '',
  received_slot INTEGER NOT NULL DEFAULT 0,
  received_at TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS migration_notifications (
  notification_id TEXT PRIMARY KEY,
  case_id TEXT NOT NULL UNIQUE,
  person_id TEXT NOT NULL,
  channel TEXT NOT NULL,
  tracking_code TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'generated',
  letter_id TEXT,
  slot INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  delivered_at TEXT
);

CREATE TABLE IF NOT EXISTS delivery_ledger (
  ledger_id TEXT PRIMARY KEY,
  notification_id TEXT NOT NULL,
  person_id TEXT NOT NULL,
  case_id TEXT NOT NULL,
  channel TEXT NOT NULL,
  tracking_code TEXT NOT NULL,
  result TEXT NOT NULL,
  slot INTEGER NOT NULL DEFAULT 0,
  receipt_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS queue_tickets (
  queue_id TEXT PRIMARY KEY,
  case_id TEXT NOT NULL UNIQUE,
  tracking_code TEXT NOT NULL,
  window_id TEXT NOT NULL DEFAULT '',
  slot INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'issued',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS signins (
  signin_id TEXT PRIMARY KEY,
  case_id TEXT NOT NULL,
  queue_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  slot INTEGER NOT NULL DEFAULT 0,
  signed_at TEXT NOT NULL,
  UNIQUE(case_id, kind)
);

CREATE TABLE IF NOT EXISTS appointments (
  appointment_id TEXT PRIMARY KEY,
  case_id TEXT NOT NULL UNIQUE,
  queue_id TEXT NOT NULL,
  service_id TEXT NOT NULL DEFAULT '',
  progress_snapshot_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'held',
  slot INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  returned_at TEXT
);

CREATE TABLE IF NOT EXISTS schedule_entries (
  schedule_id TEXT PRIMARY KEY,
  ref_type TEXT NOT NULL,
  ref_id TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  requested_slot INTEGER NOT NULL,
  priority INTEGER NOT NULL DEFAULT 100,
  status TEXT NOT NULL DEFAULT 'accepted',
  scheduled_slot INTEGER NOT NULL,
  rescheduled_reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE(ref_type, ref_id)
);

CREATE TABLE IF NOT EXISTS historical_notes (
  note_id TEXT PRIMARY KEY,
  ref_type TEXT NOT NULL,
  ref_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  actually_claimed INTEGER NOT NULL DEFAULT 1,
  supersedes INTEGER NOT NULL DEFAULT 0,
  content_json TEXT NOT NULL DEFAULT '{}',
  slot INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: str = ":memory:") -> None:
        if path != ":memory:":
            db_path = Path(path)
            db_path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
