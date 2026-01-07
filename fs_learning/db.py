
from __future__ import annotations
import sqlite3
from typing import Optional

SCHEMA_VERSION = 2

DDL = [
"""
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
""",
"""
CREATE TABLE IF NOT EXISTS document (
  document_id TEXT PRIMARY KEY,
  pdf_path TEXT NOT NULL,
  issuer_id TEXT,
  form_type TEXT,
  created_at TEXT NOT NULL
);
""",
"""
CREATE TABLE IF NOT EXISTS run (
  run_id TEXT PRIMARY KEY,
  document_id TEXT NOT NULL,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  status TEXT NOT NULL,
  signature_pack_path TEXT,
  signature_pack_version TEXT,
  scoring_profile_version TEXT,
  scan_start INTEGER,
  scan_end INTEGER,
  toc_narrow INTEGER,
  engine TEXT,
  flavor TEXT,
  overall_confidence REAL,
  artifacts_dir TEXT,
  out_csv TEXT,
  error TEXT,
  FOREIGN KEY(document_id) REFERENCES document(document_id)
);
""",
"""
CREATE TABLE IF NOT EXISTS statement_decision (
  run_id TEXT NOT NULL,
  statement_type TEXT NOT NULL,
  chosen_pages TEXT,  -- JSON array
  anchor_page INTEGER,
  confidence REAL,
  score_best INTEGER,
  score_second INTEGER,
  reasons TEXT,       -- JSON array
  evidence_path TEXT,
  PRIMARY KEY (run_id, statement_type),
  FOREIGN KEY(run_id) REFERENCES run(run_id)
);
""",
"""
CREATE TABLE IF NOT EXISTS issuer_profile (
  issuer_id TEXT PRIMARY KEY,
  profile_version INTEGER NOT NULL,
  profile_json TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
""",
"""
CREATE TABLE IF NOT EXISTS signature_proposal (
  proposal_id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  issuer_id TEXT,
  form_type TEXT,
  target_pack TEXT NOT NULL,
  statement_type TEXT,
  proposal_kind TEXT NOT NULL,
  proposed_change TEXT NOT NULL,    -- JSON
  supporting_evidence TEXT NOT NULL, -- JSON
  status TEXT NOT NULL,
  replay_report_id TEXT
);
""",
"""
CREATE TABLE IF NOT EXISTS replay_report (
  replay_report_id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  corpus_id TEXT,
  baseline_ref TEXT,
  candidate_ref TEXT,
  metrics_json TEXT NOT NULL,
  status TEXT NOT NULL,
  notes TEXT
);
"""

,
"""
CREATE TABLE IF NOT EXISTS candidate_config (
  candidate_id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  base_signature_file TEXT NOT NULL,
  candidate_signature_file TEXT NOT NULL,
  proposal_ids TEXT NOT NULL, -- JSON array
  status TEXT NOT NULL,
  replay_baseline_id TEXT,
  replay_candidate_id TEXT,
  gate_result TEXT,
  gate_notes TEXT
);
""",
"""
CREATE TABLE IF NOT EXISTS promotion_event (
  promotion_id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  config_type TEXT NOT NULL,
  old_signature_file TEXT,
  new_signature_file TEXT,
  candidate_id TEXT,
  replay_report_id TEXT,
  approved_by TEXT
);
"""
]

def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn

def migrate(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    for ddl in DDL:
        cur.execute(ddl)
    cur.execute("SELECT value FROM meta WHERE key='schema_version'")
    row = cur.fetchone()
    if row is None:
        cur.execute("INSERT INTO meta(key,value) VALUES('schema_version',?)", (str(SCHEMA_VERSION),))
        # Default active signature pack pointer (relative path is fine)
        cur.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('active_signature_pack',?)", ('signature_packs/statement_signatures_v1.json',))
        cur.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('next_signature_pack_version',?)", ('2',))

    conn.commit()

def get_meta(conn: sqlite3.Connection, key: str) -> Optional[str]:
    cur = conn.cursor()
    cur.execute("SELECT value FROM meta WHERE key=?", (key,))
    r = cur.fetchone()
    return r["value"] if r else None

def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    cur = conn.cursor()
    cur.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    conn.commit()
