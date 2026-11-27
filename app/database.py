"""SQLite schema, connection management and row (de)serialization.

Every request opens its own short-lived connection.  Write transactions
use ``BEGIN IMMEDIATE`` so that competing edits/confirms/revokes are
serialized and access plus write authority always reflect one complete
version.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

DB_PATH = os.environ.get(
    "ROUTER_DB", os.path.join(os.path.dirname(os.path.dirname(__file__)), "router.db")
)

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS teams (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS delegations (
    id          INTEGER PRIMARY KEY,
    prefix      TEXT NOT NULL,
    team_id     INTEGER NOT NULL REFERENCES teams(id),
    parent_id   INTEGER REFERENCES delegations(id),
    status      TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'revoked')),
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    revoked_at  TEXT
);

-- At most one active delegation per exact prefix (a revoked subtree may
-- later be re-delegated, but it starts as a brand new delegation).
CREATE UNIQUE INDEX IF NOT EXISTS ux_active_delegation
    ON delegations(prefix) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS ix_delegation_parent ON delegations(parent_id);
CREATE INDEX IF NOT EXISTS ix_delegation_team ON delegations(team_id);

CREATE TABLE IF NOT EXISTS routes (
    id             INTEGER PRIMARY KEY,
    path           TEXT NOT NULL,
    backend_id     TEXT NOT NULL,
    delegation_id  INTEGER NOT NULL REFERENCES delegations(id),
    status         TEXT NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active', 'offline')),
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    offline_at     TEXT
);

-- At most one active route on an exact path; revoked/retired routes stay
-- in the table as history and never come back to life.
CREATE UNIQUE INDEX IF NOT EXISTS ux_active_route
    ON routes(path) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS ix_route_delegation ON routes(delegation_id);

CREATE TABLE IF NOT EXISTS transfer_proposals (
    id                 INTEGER PRIMARY KEY,
    delegation_id      INTEGER NOT NULL REFERENCES delegations(id),
    from_team_id       INTEGER NOT NULL REFERENCES teams(id),
    to_team_id         INTEGER NOT NULL REFERENCES teams(id),
    proposed_by_team   INTEGER REFERENCES teams(id),
    routes_snapshot    TEXT NOT NULL,   -- JSON manifest
    children_snapshot  TEXT NOT NULL,   -- JSON manifest
    manifest_hash      TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending', 'confirmed',
                                         'superseded', 'cancelled')),
    note               TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL DEFAULT (datetime('now')),
    confirmed_at       TEXT
);
CREATE INDEX IF NOT EXISTS ix_proposal_delegation
    ON transfer_proposals(delegation_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY,
    action      TEXT NOT NULL,
    actor       TEXT NOT NULL,
    details     TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One row per committed change of the effective route set (publish /
-- offline / revocation-driven offline).  ``snapshot`` is the complete
-- active {path: backend_id} map *after* the mutation, written inside the
-- same serialized transaction, so every version corresponds to exactly
-- one complete committed state.  Version 0 is the implicit empty config.
CREATE TABLE IF NOT EXISTS config_versions (
    version     INTEGER PRIMARY KEY,
    snapshot    TEXT NOT NULL,
    cause       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Edge replicas registered by the site admin.  Each replica subscribes to
-- the exact routes under one fixed prefix (whole-segment rules, all
-- teams).  ``acked_version`` is the replica's confirmation cursor: the
-- newest config version it reports as persistently installed.  It only
-- ever moves forward (duplicate / out-of-order acks are no-ops).
CREATE TABLE IF NOT EXISTS replicas (
    id             INTEGER PRIMARY KEY,
    name           TEXT NOT NULL UNIQUE,
    prefix         TEXT NOT NULL,
    acked_version  INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    acked_at       TEXT
);

-- Backend lifecycle.  A backend without a row is implicitly 'active'.
-- draining       -> existing routes keep resolving, new publishes refused
-- decommissioned -> verified unreachable everywhere; can never be
--                   published again.
CREATE TABLE IF NOT EXISTS backends (
    backend_id        TEXT PRIMARY KEY,
    status            TEXT NOT NULL CHECK (status IN ('draining', 'decommissioned')),
    draining_since    TEXT NOT NULL DEFAULT (datetime('now')),
    decommissioned_at TEXT
);

-- Cross-path gray trials (origin-only; never part of config versions).
-- A trial binds a group of the delegation's direct active exact routes to
-- candidate backends.  ``ratio`` is the percentage of *new* sessions that
-- are issued the candidate side; ``credential_ttl_seconds`` is the fixed
-- validity every credential of this trial gets.  Closed trials
-- (stopped/promoted/ended) stay as history and never come back.
CREATE TABLE IF NOT EXISTS trials (
    id                     INTEGER PRIMARY KEY,
    delegation_id          INTEGER NOT NULL REFERENCES delegations(id),
    team_id                INTEGER NOT NULL REFERENCES teams(id),
    ratio                  INTEGER NOT NULL
                           CHECK (ratio BETWEEN 0 AND 100),
    credential_ttl_seconds INTEGER NOT NULL
                           CHECK (credential_ttl_seconds > 0),
    status                 TEXT NOT NULL DEFAULT 'active'
                           CHECK (status IN ('active', 'stopped',
                                             'promoted', 'ended')),
    created_at             TEXT NOT NULL DEFAULT (datetime('now')),
    closed_at              TEXT
);

-- At most one active trial per delegation.
CREATE UNIQUE INDEX IF NOT EXISTS ux_active_trial
    ON trials(delegation_id) WHERE status = 'active';

-- One row per trial path.  ``route_id`` pins the *original route row*:
-- credentials resolve a path only while that exact row stays active, so an
-- offline/revoked route is lost forever even if the path is republished.
CREATE TABLE IF NOT EXISTS trial_paths (
    id                INTEGER PRIMARY KEY,
    trial_id          INTEGER NOT NULL REFERENCES trials(id),
    path              TEXT NOT NULL,
    route_id          INTEGER NOT NULL REFERENCES routes(id),
    formal_backend    TEXT NOT NULL,
    candidate_backend TEXT NOT NULL,
    UNIQUE (trial_id, path)
);
CREATE INDEX IF NOT EXISTS ix_trial_path_route ON trial_paths(route_id);

-- Issued session credentials.  ``targets`` is the immutable per-session
-- snapshot {path: backend_id} of the side chosen at issuance; nothing that
-- happens to the trial afterwards (ratio change, stop, promote, later
-- trials) rewrites it.  ``expires_at`` is computed with the server clock.
CREATE TABLE IF NOT EXISTS credentials (
    id            INTEGER PRIMARY KEY,
    token         TEXT NOT NULL UNIQUE,
    trial_id      INTEGER NOT NULL REFERENCES trials(id),
    delegation_id INTEGER NOT NULL,
    side          TEXT NOT NULL CHECK (side IN ('formal', 'candidate')),
    targets       TEXT NOT NULL,
    issued_at     TEXT NOT NULL,
    expires_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_credential_trial ON credentials(trial_id);
CREATE INDEX IF NOT EXISTS ix_credential_expiry ON credentials(expires_at);

-- Export-job queue and processing slots.  This feature only issues start
-- permits: the router never runs a job nor calls a backend.
--
-- Admins set a per-backend slot total; it may never drop below the slots
-- actually held by started, unfinished jobs.  A backend without a row has
-- no registered capacity, so every job targeting it waits.
CREATE TABLE IF NOT EXISTS backend_capacities (
    backend_id  TEXT PRIMARY KEY,
    slots       INTEGER NOT NULL CHECK (slots >= 0),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One row per team ticket.  ``ticket`` is unique inside its team; a retry
-- with byte-identical requirements is idempotent, reusing the ticket with
-- different requirements is rejected.  Requirements pin the *original
-- route row* (``job_paths.route_id``): an offline route or a direct
-- delegation handover voids any waiting job built on it for good.
CREATE TABLE IF NOT EXISTS jobs (
    id            INTEGER PRIMARY KEY,
    team_id       INTEGER NOT NULL REFERENCES teams(id),
    ticket        TEXT NOT NULL,
    request_hash  TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'waiting'
                  CHECK (status IN ('waiting', 'started', 'finished',
                                    'withdrawn', 'voided')),
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    started_at    TEXT,
    finished_at   TEXT,
    withdrawn_at  TEXT,
    voided_at     TEXT,
    void_reason   TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_job_team_ticket
    ON jobs(team_id, ticket);
CREATE INDEX IF NOT EXISTS ix_job_status ON jobs(status);

CREATE TABLE IF NOT EXISTS job_paths (
    id        INTEGER PRIMARY KEY,
    job_id    INTEGER NOT NULL REFERENCES jobs(id),
    path      TEXT NOT NULL,
    route_id  INTEGER NOT NULL REFERENCES routes(id),
    slots     INTEGER NOT NULL CHECK (slots > 0),
    UNIQUE (job_id, path)
);
CREATE INDEX IF NOT EXISTS ix_job_path_route ON job_paths(route_id);

-- The start permit is immutable: the paths, backends and slot counts are
-- snapshotted at release time.  Later route retargeting/offline/handover
-- never moves held slots; only the owning team finishing the job returns
-- them, and only once (the job row makes completion idempotent).
CREATE TABLE IF NOT EXISTS permits (
    id          INTEGER PRIMARY KEY,
    job_id      INTEGER NOT NULL UNIQUE REFERENCES jobs(id),
    team_id     INTEGER NOT NULL REFERENCES teams(id),
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_permit_team ON permits(team_id);

CREATE TABLE IF NOT EXISTS permit_paths (
    id          INTEGER PRIMARY KEY,
    permit_id   INTEGER NOT NULL REFERENCES permits(id),
    path        TEXT NOT NULL,
    route_id    INTEGER NOT NULL REFERENCES routes(id),
    backend_id  TEXT NOT NULL,
    slots       INTEGER NOT NULL CHECK (slots > 0),
    UNIQUE (permit_id, path)
);
CREATE INDEX IF NOT EXISTS ix_permit_path_backend
    ON permit_paths(backend_id);
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute("PRAGMA busy_timeout = 10000")
    # autocommit mode: transactions are always opened explicitly with
    # BEGIN IMMEDIATE, so we never rely on statement-level implicit ones.
    conn.isolation_level = None
    return conn


def init_db(db_path: str | None = None) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def write_tx(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """Serialize writers: the BEGIN IMMEDIATE lock is held until commit.

    The yielded connection may be reused after a service-level rollback via
    :meth:`sqlite3.Connection.execute` ``ROLLBACK``; subsequent statements
    simply open a fresh autocommit/transaction context on the same connection.
    """
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        if conn.in_transaction:
            conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


@contextmanager
def read_tx(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """Consistent read snapshot for multi-statement reads.

    Patch computation and decommission previews issue several SELECTs; in
    WAL mode a surrounding transaction pins them to one committed version,
    so the result always corresponds to a complete state even while
    writers commit concurrently.
    """
    conn = connect(db_path)
    try:
        conn.execute("BEGIN")
        yield conn
        if conn.in_transaction:
            conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


# ----- row serializers ---------------------------------------------------

def team_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "created_at": row["created_at"],
    }


def delegation_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "prefix": row["prefix"],
        "team_id": row["team_id"],
        "parent_id": row["parent_id"],
        "status": row["status"],
        "created_at": row["created_at"],
        "revoked_at": row["revoked_at"],
    }


def route_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "path": row["path"],
        "backend_id": row["backend_id"],
        "delegation_id": row["delegation_id"],
        "status": row["status"],
        "created_at": row["created_at"],
        "offline_at": row["offline_at"],
    }


def proposal_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "delegation_id": row["delegation_id"],
        "from_team_id": row["from_team_id"],
        "to_team_id": row["to_team_id"],
        "proposed_by_team": row["proposed_by_team"],
        "routes_snapshot": row["routes_snapshot"],
        "children_snapshot": row["children_snapshot"],
        "manifest_hash": row["manifest_hash"],
        "status": row["status"],
        "note": row["note"],
        "created_at": row["created_at"],
        "confirmed_at": row["confirmed_at"],
    }


def audit_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "action": row["action"],
        "actor": row["actor"],
        "details": row["details"],
        "created_at": row["created_at"],
    }


def replica_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "prefix": row["prefix"],
        "acked_version": row["acked_version"],
        "created_at": row["created_at"],
        "acked_at": row["acked_at"],
    }


def backend_dict(row: sqlite3.Row) -> dict:
    return {
        "backend_id": row["backend_id"],
        "status": row["status"],
        "draining_since": row["draining_since"],
        "decommissioned_at": row["decommissioned_at"],
    }


def job_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "team_id": row["team_id"],
        "ticket": row["ticket"],
        "status": row["status"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "withdrawn_at": row["withdrawn_at"],
        "voided_at": row["voided_at"],
        "void_reason": row["void_reason"],
    }
