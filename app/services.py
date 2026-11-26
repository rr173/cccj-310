"""Business rules for delegations, exact routes, handovers, resolution,
replica config distribution and backend drain/decommission.

All mutating helpers run inside a serialized ``BEGIN IMMEDIATE``
transaction (see :func:`app.database.write_tx`).  Read-only helpers use
an ordinary connection; multi-statement reads that must observe one
complete state (patch computation, decommission previews) run inside
:func:`app.database.read_tx`.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import NamedTuple

from . import paths
from .database import (
    audit_dict,
    backend_dict,
    delegation_dict,
    proposal_dict,
    replica_dict,
    route_dict,
    team_dict,
)
from .paths import InvalidPath, covers, is_equal, is_strict_descendant, normalize


class ServiceError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        extra: dict | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra


class Actor(NamedTuple):
    team_id: int | None
    is_admin: bool
    label: str


# ----- low level helpers -------------------------------------------------

def _audit(conn: sqlite3.Connection, action: str, actor: Actor, details: dict) -> None:
    conn.execute(
        "INSERT INTO audit_log (action, actor, details) VALUES (?, ?, ?)",
        (action, actor.label, json.dumps(details, sort_keys=True)),
    )


def get_team(conn: sqlite3.Connection, team_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "team_not_found", f"team {team_id} does not exist")
    return row


def get_delegation(conn: sqlite3.Connection, delegation_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM delegations WHERE id = ?", (delegation_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(
            404, "delegation_not_found", f"delegation {delegation_id} does not exist"
        )
    return row


def active_delegations(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM delegations WHERE status = 'active' ORDER BY prefix"
    ).fetchall()


def _deepest_covering(
    actives: list[sqlite3.Row], path: str
) -> sqlite3.Row | None:
    deepest = None
    for d in actives:
        if covers(d["prefix"], path):
            if deepest is None or len(paths.segments(d["prefix"])) > len(
                paths.segments(deepest["prefix"])
            ):
                deepest = d
    return deepest


def _active_routes_of(conn: sqlite3.Connection, delegation_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM routes WHERE delegation_id = ? AND status = 'active' "
        "ORDER BY path",
        (delegation_id,),
    ).fetchall()


def _active_children_of(
    conn: sqlite3.Connection, delegation_id: int
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM delegations WHERE parent_id = ? AND status = 'active' "
        "ORDER BY prefix",
        (delegation_id,),
    ).fetchall()


def _invalidate_pending(conn: sqlite3.Connection, delegation_id: int) -> int:
    """Any change to a delegation's direct routes/children voids its proposals."""
    cur = conn.execute(
        "UPDATE transfer_proposals SET status = 'superseded' "
        "WHERE delegation_id = ? AND status = 'pending'",
        (delegation_id,),
    )
    return cur.rowcount


def build_manifest(conn: sqlite3.Connection, delegation_id: int) -> tuple[str, str, str]:
    """Snapshot of the directly managed routes and valid direct children."""
    routes = [
        {"path": r["path"], "backend_id": r["backend_id"]}
        for r in _active_routes_of(conn, delegation_id)
    ]
    children = [
        {"delegation_id": c["id"], "prefix": c["prefix"], "team_id": c["team_id"]}
        for c in _active_children_of(conn, delegation_id)
    ]
    routes_json = json.dumps(routes)
    children_json = json.dumps(children)
    digest = hashlib.sha256(
        json.dumps(
            {"routes": routes, "children": children},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return routes_json, children_json, digest


def _can_manage_children(actor: Actor, parent: sqlite3.Row | None) -> bool:
    if actor.is_admin:
        return True
    if parent is None:
        return False
    return actor.team_id == parent["team_id"]


# ----- teams -------------------------------------------------------------

def create_team(conn: sqlite3.Connection, actor: Actor, name: str, description: str) -> dict:
    if not actor.is_admin:
        raise ServiceError(403, "forbidden", "only site admins may create teams")
    name = name.strip()
    if not name:
        raise ServiceError(422, "invalid_name", "team name must not be empty")
    exists = conn.execute("SELECT 1 FROM teams WHERE name = ?", (name,)).fetchone()
    if exists:
        raise ServiceError(409, "team_exists", f"team '{name}' already exists")
    cur = conn.execute(
        "INSERT INTO teams (name, description) VALUES (?, ?)", (name, description)
    )
    row = get_team(conn, cur.lastrowid)
    _audit(conn, "team.create", actor, {"team_id": row["id"], "name": name})
    return team_dict(row)


def list_teams(conn: sqlite3.Connection) -> list[dict]:
    return [team_dict(r) for r in conn.execute("SELECT * FROM teams ORDER BY id")]


# ----- delegations -------------------------------------------------------

def create_delegation(
    conn: sqlite3.Connection, actor: Actor, raw_prefix: str, team_id: int
) -> dict:
    try:
        prefix = normalize(raw_prefix)
    except InvalidPath as exc:
        raise ServiceError(422, "invalid_path", str(exc))

    team = get_team(conn, team_id)
    actives = active_delegations(conn)

    if any(is_equal(d["prefix"], prefix) for d in actives):
        raise ServiceError(
            409, "prefix_taken", f"an active delegation already covers {prefix}"
        )

    covering = [d for d in actives if covers(d["prefix"], prefix)]
    if not covering:
        # Top-level space can only be handed out by the site administrator.
        if not actor.is_admin:
            raise ServiceError(
                403, "forbidden", "only site admins may create top-level delegations"
            )
        parent = None
    else:
        # The immediate ancestor is the active delegation that strictly
        # contains the new prefix and has the most segments.  A mere string
        # prefix is not enough: /shop does not parent /shop/cart2.
        strict_ancestors = [
            d for d in covering if is_strict_descendant(d["prefix"], prefix)
        ]
        if not strict_ancestors:
            raise ServiceError(
                409,
                "overlapping_delegation",
                "prefix is covered but is not strictly inside any delegation; "
                "segment-level siblings cannot nest",
            )
        parent = max(strict_ancestors, key=lambda d: len(paths.segments(d["prefix"])))
        if not _can_manage_children(actor, parent):
            raise ServiceError(
                403,
                "forbidden",
                "only the parent delegatee (or a site admin) may create sub-delegations",
            )
        # Everything else that covers the new space must be a proper ancestor
        # of the parent (an intermediate delegation or sibling overlap means
        # the space is already taken).
        blockers = [
            d
            for d in covering
            if d["id"] != parent["id"]
            and not is_strict_descendant(d["prefix"], parent["prefix"])
        ]
        if blockers:
            raise ServiceError(
                409,
                "overlapping_delegation",
                "prefix overlaps existing delegation(s): "
                + ", ".join(d["prefix"] for d in blockers),
            )
        # Cannot re-delegate space that already contains a deeper delegation.
        nested = [d for d in actives if is_strict_descendant(prefix, d["prefix"])]
        if nested:
            raise ServiceError(
                409,
                "overlapping_delegation",
                "prefix already contains deeper delegation(s): "
                + ", ".join(d["prefix"] for d in nested),
            )

    # A new delegation must not silently absorb routes already published above
    # it. Every active route inside the new space has to be retired first.
    route_conflicts = [
        route_dict(r)
        for r in conn.execute(
            "SELECT * FROM routes WHERE status = 'active' ORDER BY path"
        ).fetchall()
        if covers(prefix, r["path"])
    ]
    if route_conflicts:
        raise ServiceError(
            409,
            "routes_must_be_offline",
            "take these active routes offline before delegating the space",
            extra={"routes": route_conflicts},
        )

    cur = conn.execute(
        "INSERT INTO delegations (prefix, team_id, parent_id) VALUES (?, ?, ?)",
        (prefix, team["id"], None if parent is None else parent["id"]),
    )
    new_id = cur.lastrowid
    if parent is not None:
        _invalidate_pending(conn, parent["id"])
    _audit(
        conn,
        "delegation.create",
        actor,
        {
            "delegation_id": new_id,
            "prefix": prefix,
            "team_id": team["id"],
            "parent_id": None if parent is None else parent["id"],
        },
    )
    return delegation_dict(get_delegation(conn, new_id))


def list_delegations(
    conn: sqlite3.Connection, team_id: int | None = None, status: str | None = None
) -> list[dict]:
    sql = "SELECT * FROM delegations WHERE 1=1"
    params: list = []
    if team_id is not None:
        sql += " AND team_id = ?"
        params.append(team_id)
    if status is not None:
        if status not in ("active", "revoked"):
            raise ServiceError(422, "invalid_status", "status must be active or revoked")
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY prefix"
    return [delegation_dict(r) for r in conn.execute(sql, params).fetchall()]


def revoke_delegation(
    conn: sqlite3.Connection, actor: Actor, delegation_id: int
) -> dict:
    delegation = get_delegation(conn, delegation_id)
    if delegation["status"] != "active":
        raise ServiceError(409, "already_revoked", "delegation is already revoked")

    parent = (
        conn.execute(
            "SELECT * FROM delegations WHERE id = ?", (delegation["parent_id"],)
        ).fetchone()
        if delegation["parent_id"] is not None
        else None
    )
    if not _can_manage_children(actor, parent):
        raise ServiceError(
            403,
            "forbidden",
            "only the parent delegatee (or a site admin) may revoke a delegation",
        )

    subtree = [
        d
        for d in active_delegations(conn)
        if covers(delegation["prefix"], d["prefix"])
    ]
    subtree_ids = [d["id"] for d in subtree]
    placeholders = ",".join("?" for _ in subtree_ids)

    route_rows = conn.execute(
        f"SELECT * FROM routes WHERE delegation_id IN ({placeholders}) "
        "AND status = 'active' ORDER BY path",
        subtree_ids,
    ).fetchall()
    conn.execute(
        f"UPDATE routes SET status = 'offline', offline_at = datetime('now') "
        f"WHERE delegation_id IN ({placeholders}) AND status = 'active'",
        subtree_ids,
    )
    conn.execute(
        f"UPDATE delegations SET status = 'revoked', revoked_at = datetime('now') "
        f"WHERE id IN ({placeholders})",
        subtree_ids,
    )
    for d in subtree:
        _invalidate_pending(conn, d["id"])
    if parent is not None:
        _invalidate_pending(conn, parent["id"])

    # Revocation-driven offlines are route deletions for replicas too:
    # they must surface as "delete" entries in pulled patches.
    version = _record_config_version(conn, "delegation.revoke") if route_rows else None

    _audit(
        conn,
        "delegation.revoke",
        actor,
        {
            "delegation_id": delegation_id,
            "prefix": delegation["prefix"],
            "revoked_subtree": subtree_ids,
            "routes_offlined": [r["path"] for r in route_rows],
            "config_version": version,
        },
    )
    return {
        "revoked_delegations": subtree_ids,
        "offlined_routes": [route_dict(r) for r in route_rows],
    }


# ----- routes ------------------------------------------------------------

def publish_route(
    conn: sqlite3.Connection,
    actor: Actor,
    raw_path: str,
    backend_id: str,
) -> dict:
    try:
        path = normalize(raw_path)
    except InvalidPath as exc:
        raise ServiceError(422, "invalid_path", str(exc))
    backend_id = (backend_id or "").strip()
    if not backend_id or len(backend_id) > 200:
        raise ServiceError(
            422, "invalid_backend", "backend_id must be a non-empty string (<=200 chars)"
        )

    owner = _deepest_covering(active_delegations(conn), path)
    if owner is None:
        raise ServiceError(
            403, "outside_managed_space", "no active delegation covers this path"
        )
    if not actor.is_admin and actor.team_id != owner["team_id"]:
        raise ServiceError(
            403, "forbidden", "only the deepest delegatee may publish routes here"
        )
    _assert_backend_publishable(conn, backend_id)

    existing = conn.execute(
        "SELECT * FROM routes WHERE path = ? AND status = 'active'", (path,)
    ).fetchone()
    if existing is not None:
        raise ServiceError(
            409,
            "route_exists",
            "an active route already exists on this path; offline it first to retarget",
        )

    cur = conn.execute(
        "INSERT INTO routes (path, backend_id, delegation_id) VALUES (?, ?, ?)",
        (path, backend_id, owner["id"]),
    )
    version = _record_config_version(conn, "route.publish")
    _invalidate_pending(conn, owner["id"])
    _audit(
        conn,
        "route.publish",
        actor,
        {
            "route_id": cur.lastrowid,
            "path": path,
            "backend_id": backend_id,
            "delegation_id": owner["id"],
            "config_version": version,
        },
    )
    return route_dict(
        conn.execute("SELECT * FROM routes WHERE id = ?", (cur.lastrowid,)).fetchone()
    )


def offline_route(conn: sqlite3.Connection, actor: Actor, raw_path: str) -> dict:
    try:
        path = normalize(raw_path)
    except InvalidPath as exc:
        raise ServiceError(422, "invalid_path", str(exc))

    row = conn.execute(
        "SELECT * FROM routes WHERE path = ? AND status = 'active'", (path,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "route_not_found", f"no active route on {path}")

    owner = get_delegation(conn, row["delegation_id"])
    if not actor.is_admin and actor.team_id != owner["team_id"]:
        raise ServiceError(
            403, "forbidden", "only the route's owning team may offline it"
        )

    conn.execute(
        "UPDATE routes SET status = 'offline', offline_at = datetime('now') WHERE id = ?",
        (row["id"],),
    )
    version = _record_config_version(conn, "route.offline")
    _invalidate_pending(conn, owner["id"])
    _audit(
        conn,
        "route.offline",
        actor,
        {
            "route_id": row["id"],
            "path": path,
            "delegation_id": owner["id"],
            "config_version": version,
        },
    )
    return route_dict(
        conn.execute("SELECT * FROM routes WHERE id = ?", (row["id"],)).fetchone()
    )


def list_routes(
    conn: sqlite3.Connection,
    delegation_id: int | None = None,
    status: str | None = None,
) -> list[dict]:
    sql = "SELECT * FROM routes WHERE 1=1"
    params: list = []
    if delegation_id is not None:
        sql += " AND delegation_id = ?"
        params.append(delegation_id)
    if status is not None:
        if status not in ("active", "offline"):
            raise ServiceError(422, "invalid_status", "status must be active or offline")
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY path"
    return [route_dict(r) for r in conn.execute(sql, params).fetchall()]


# ----- resolution --------------------------------------------------------

def resolve(conn: sqlite3.Connection, raw_path: str) -> dict:
    try:
        path = normalize(raw_path)
    except InvalidPath as exc:
        raise ServiceError(422, "invalid_path", str(exc))

    owner = _deepest_covering(active_delegations(conn), path)
    if owner is None:
        return {
            "path": path,
            "status": "unconfigured",
            "reason": "no delegation covers this path",
        }

    route = conn.execute(
        "SELECT * FROM routes WHERE path = ? AND status = 'active'", (path,)
    ).fetchone()
    if route is None:
        # Deliberately no fallback to a parent route.
        return {
            "path": path,
            "status": "unconfigured",
            "reason": "no exact route published by the deepest delegatee",
            "delegation_id": owner["id"],
            "managing_team_id": owner["team_id"],
        }
    return {
        "path": path,
        "status": "configured",
        "backend_id": route["backend_id"],
        "route_id": route["id"],
        "delegation_id": owner["id"],
        "managing_team_id": owner["team_id"],
    }


# ----- handover proposals ------------------------------------------------

def _parent_of(conn: sqlite3.Connection, delegation: sqlite3.Row) -> sqlite3.Row | None:
    if delegation["parent_id"] is None:
        return None
    return get_delegation(conn, delegation["parent_id"])


def propose_transfer(
    conn: sqlite3.Connection,
    actor: Actor,
    delegation_id: int,
    to_team_id: int,
    note: str = "",
) -> dict:
    delegation = get_delegation(conn, delegation_id)
    if delegation["status"] != "active":
        raise ServiceError(409, "delegation_revoked", "cannot hand over a revoked delegation")
    if not _can_manage_children(actor, _parent_of(conn, delegation)):
        raise ServiceError(
            403,
            "forbidden",
            "only the parent delegatee (or a site admin) may propose a handover",
        )

    target = get_team(conn, to_team_id)
    if target["id"] == delegation["team_id"]:
        raise ServiceError(
            409, "same_team", "the successor team must differ from the current team"
        )

    _invalidate_pending(conn, delegation_id)
    routes_json, children_json, digest = build_manifest(conn, delegation_id)
    cur = conn.execute(
        "INSERT INTO transfer_proposals "
        "(delegation_id, from_team_id, to_team_id, proposed_by_team, "
        " routes_snapshot, children_snapshot, manifest_hash, note) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            delegation_id,
            delegation["team_id"],
            target["id"],
            actor.team_id,
            routes_json,
            children_json,
            digest,
            note,
        ),
    )
    _audit(
        conn,
        "transfer.propose",
        actor,
        {
            "proposal_id": cur.lastrowid,
            "delegation_id": delegation_id,
            "from_team_id": delegation["team_id"],
            "to_team_id": target["id"],
            "manifest_hash": digest,
        },
    )
    return proposal_dict(_get_proposal(conn, cur.lastrowid))


def _get_proposal(conn: sqlite3.Connection, proposal_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM transfer_proposals WHERE id = ?", (proposal_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "proposal_not_found", f"proposal {proposal_id} not found")
    return row


def list_proposals(
    conn: sqlite3.Connection,
    delegation_id: int | None = None,
    status: str | None = None,
) -> list[dict]:
    sql = "SELECT * FROM transfer_proposals WHERE 1=1"
    params: list = []
    if delegation_id is not None:
        sql += " AND delegation_id = ?"
        params.append(delegation_id)
    if status is not None:
        if status not in ("pending", "confirmed", "superseded", "cancelled"):
            raise ServiceError(422, "invalid_status", "unknown proposal status")
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY id DESC"
    return [proposal_dict(r) for r in conn.execute(sql, params).fetchall()]


def confirm_transfer(
    conn: sqlite3.Connection, actor: Actor, proposal_id: int
) -> dict:
    proposal = _get_proposal(conn, proposal_id)
    if proposal["status"] != "pending":
        raise ServiceError(
            409, "proposal_not_pending",
            f"proposal is {proposal['status']}; a new proposal is required",
        )
    delegation = get_delegation(conn, proposal["delegation_id"])
    if delegation["status"] != "active":
        _invalidate_pending(conn, delegation["id"])
        raise ServiceError(
            409, "delegation_revoked",
            "the delegation was revoked before confirmation; proposal voided",
        )
    if not actor.is_admin and actor.team_id != proposal["to_team_id"]:
        raise ServiceError(
            403, "forbidden", "only the successor team (or a site admin) may confirm"
        )

    _, _, current_hash = build_manifest(conn, delegation["id"])
    if current_hash != proposal["manifest_hash"]:
        # Abort the confirmation, then persist the voided proposal state in a
        # separate serialized transaction so inspection endpoints show the
        # truth and the proposal cannot be confirmed later.
        conn.execute("ROLLBACK")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE transfer_proposals SET status = 'superseded' WHERE id = ?",
            (proposal_id,),
        )
        _audit(
            conn,
            "transfer.stale",
            actor,
            {
                "proposal_id": proposal_id,
                "delegation_id": delegation["id"],
                "expected_hash": proposal["manifest_hash"],
                "current_hash": current_hash,
            },
        )
        conn.execute("COMMIT")
        raise ServiceError(
            409,
            "proposal_stale",
            "routes or direct sub-delegations changed after the proposal; re-propose",
        )

    # Whole block switches atomically; descendants and route targets are
    # untouched, so visitors keep resolving to the same backends.
    conn.execute(
        "UPDATE delegations SET team_id = ? WHERE id = ?",
        (proposal["to_team_id"], delegation["id"]),
    )
    conn.execute(
        "UPDATE transfer_proposals SET status = 'confirmed', "
        "confirmed_at = datetime('now') WHERE id = ?",
        (proposal_id,),
    )
    _invalidate_pending(conn, delegation["id"])
    _audit(
        conn,
        "transfer.confirm",
        actor,
        {
            "proposal_id": proposal_id,
            "delegation_id": delegation["id"],
            "from_team_id": proposal["from_team_id"],
            "to_team_id": proposal["to_team_id"],
        },
    )
    return proposal_dict(_get_proposal(conn, proposal_id))


def cancel_transfer(
    conn: sqlite3.Connection, actor: Actor, proposal_id: int
) -> dict:
    proposal = _get_proposal(conn, proposal_id)
    if proposal["status"] != "pending":
        raise ServiceError(409, "proposal_not_pending", "proposal is not pending")
    if not actor.is_admin and actor.team_id != proposal["proposed_by_team"]:
        raise ServiceError(
            403, "forbidden", "only the proposer (or a site admin) may cancel"
        )
    conn.execute(
        "UPDATE transfer_proposals SET status = 'cancelled' WHERE id = ?",
        (proposal_id,),
    )
    _audit(
        conn,
        "transfer.cancel",
        actor,
        {"proposal_id": proposal_id, "delegation_id": proposal["delegation_id"]},
    )
    return proposal_dict(_get_proposal(conn, proposal_id))


# ----- inspection --------------------------------------------------------

def team_scope(conn: sqlite3.Connection, team_id: int) -> dict:
    team = get_team(conn, team_id)
    rows = conn.execute(
        "SELECT * FROM delegations WHERE team_id = ? ORDER BY prefix", (team_id,)
    ).fetchall()
    active = [delegation_dict(r) for r in rows if r["status"] == "active"]
    return {
        "team": team_dict(team),
        "active_delegations": active,
        "active_prefixes": [r["prefix"] for r in active],
    }


def audit_trail(
    conn: sqlite3.Connection, action: str | None = None, limit: int = 100
) -> list[dict]:
    limit = max(1, min(limit, 1000))
    if action:
        rows = conn.execute(
            "SELECT * FROM audit_log WHERE action = ? ORDER BY id DESC LIMIT ?",
            (action, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [audit_dict(r) for r in rows]


# ----- config versions ---------------------------------------------------

def _route_snapshot(conn: sqlite3.Connection) -> dict:
    """The complete effective route set: {path: backend_id}, sorted by path."""
    rows = conn.execute(
        "SELECT path, backend_id FROM routes WHERE status = 'active' ORDER BY path"
    ).fetchall()
    return {r["path"]: r["backend_id"] for r in rows}


def _latest_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT MAX(version) AS v FROM config_versions").fetchone()
    return row["v"] or 0


def _record_config_version(conn: sqlite3.Connection, cause: str) -> int:
    """Append the post-mutation route set as the next global config version.

    Must run inside the same serialized write transaction as the mutation
    itself, so each version maps to exactly one complete committed state.
    Only route-set changes create versions; a handover that keeps every
    target, or a delegation create/revoke that touches no route, does not.
    """
    version = _latest_version(conn) + 1
    conn.execute(
        "INSERT INTO config_versions (version, snapshot, cause) VALUES (?, ?, ?)",
        (version, json.dumps(_route_snapshot(conn), sort_keys=True), cause),
    )
    return version


def _snapshot_at(conn: sqlite3.Connection, version: int) -> dict | None:
    """Full route set at *version*; version 0 is the empty config."""
    if version == 0:
        return {}
    row = conn.execute(
        "SELECT snapshot FROM config_versions WHERE version = ?", (version,)
    ).fetchone()
    return None if row is None else json.loads(row["snapshot"])


# ----- replicas: registration, incremental pull, acknowledgement ---------

def get_replica(conn: sqlite3.Connection, replica_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM replicas WHERE id = ?", (replica_id,)).fetchone()
    if row is None:
        raise ServiceError(
            404, "replica_not_found", f"replica {replica_id} does not exist"
        )
    return row


def register_replica(
    conn: sqlite3.Connection, actor: Actor, name: str, raw_prefix: str
) -> dict:
    if not actor.is_admin:
        raise ServiceError(403, "forbidden", "only site admins may register replicas")
    name = (name or "").strip()
    if not name or len(name) > 100:
        raise ServiceError(
            422, "invalid_name", "replica name must be a non-empty string (<=100 chars)"
        )
    try:
        prefix = normalize(raw_prefix)
    except InvalidPath as exc:
        raise ServiceError(422, "invalid_path", str(exc))
    exists = conn.execute(
        "SELECT 1 FROM replicas WHERE name = ?", (name,)
    ).fetchone()
    if exists:
        raise ServiceError(409, "replica_exists", f"replica '{name}' already exists")
    cur = conn.execute(
        "INSERT INTO replicas (name, prefix) VALUES (?, ?)", (name, prefix)
    )
    row = get_replica(conn, cur.lastrowid)
    _audit(
        conn,
        "replica.register",
        actor,
        {"replica_id": row["id"], "name": name, "prefix": prefix},
    )
    return replica_dict(row)


def list_replicas(conn: sqlite3.Connection) -> list[dict]:
    latest = _latest_version(conn)
    return [
        {**replica_dict(r), "latest_version": latest}
        for r in conn.execute("SELECT * FROM replicas ORDER BY id").fetchall()
    ]


def replica_detail(conn: sqlite3.Connection, replica_id: int) -> dict:
    return {**replica_dict(get_replica(conn, replica_id)),
            "latest_version": _latest_version(conn)}


def pull_patch(
    conn: sqlite3.Connection, replica_id: int, base_version: int
) -> dict:
    """Incremental patch from *base_version* to the current latest version.

    The change list is scoped to the replica's prefix and contains only the
    paths added, re-pointed or deleted between the two versions; applying
    it to the base config yields exactly the target config.  Pulling never
    acknowledges anything and never waits for previous acks, but a base
    older than the replica's acknowledged position is refused.
    """
    replica = get_replica(conn, replica_id)
    latest = _latest_version(conn)
    if base_version < 0:
        raise ServiceError(
            422, "invalid_version", "base_version must be >= 0 (0 is the empty config)"
        )
    if base_version > latest:
        raise ServiceError(
            409,
            "unknown_version",
            f"version {base_version} does not exist yet (latest is {latest})",
            extra={"latest_version": latest},
        )
    if base_version < replica["acked_version"]:
        raise ServiceError(
            409,
            "base_version_stale",
            "replica already acknowledged version "
            f"{replica['acked_version']}; pulls based on older versions are refused",
            extra={
                "acked_version": replica["acked_version"],
                "latest_version": latest,
            },
        )

    base_snap = _snapshot_at(conn, base_version)
    target_snap = _snapshot_at(conn, latest)
    assert base_snap is not None and target_snap is not None  # contiguous history
    prefix = replica["prefix"]

    changes: list[dict] = []
    for path in sorted(set(base_snap) | set(target_snap)):
        if not covers(prefix, path):
            continue
        old, new = base_snap.get(path), target_snap.get(path)
        if old == new:
            continue
        if old is None:
            changes.append({"op": "add", "path": path, "backend_id": new})
        elif new is None:
            changes.append({"op": "delete", "path": path})
        else:
            changes.append({"op": "update", "path": path, "backend_id": new})

    return {
        "replica_id": replica["id"],
        "replica_name": replica["name"],
        "prefix": prefix,
        "base_version": base_version,
        "target_version": latest,
        "changes": changes,
        "change_count": len(changes),
    }


def ack_replica(conn: sqlite3.Connection, replica_id: int, version: int) -> dict:
    """Record that the replica persistently installed *version*.

    The cursor only moves forward: duplicate or out-of-order acks are
    idempotent no-ops and can never roll the position back.  Acks are
    strictly per replica, so a version misdelivered to another replica
    cannot advance this one's state.
    """
    replica = get_replica(conn, replica_id)
    latest = _latest_version(conn)
    if version < 0:
        raise ServiceError(422, "invalid_version", "version must be >= 0")
    if version > latest:
        raise ServiceError(
            409,
            "unknown_version",
            f"version {version} does not exist yet (latest is {latest})",
            extra={"latest_version": latest},
        )
    if version > replica["acked_version"]:
        conn.execute(
            "UPDATE replicas SET acked_version = ?, acked_at = datetime('now') "
            "WHERE id = ?",
            (version, replica_id),
        )
        _audit(
            conn,
            "replica.ack",
            Actor(
                team_id=None,
                is_admin=False,
                label=f"replica:{replica_id}({replica['name']})",
            ),
            {
                "replica_id": replica_id,
                "acked_version": version,
                "previous_acked_version": replica["acked_version"],
            },
        )
    current = conn.execute(
        "SELECT acked_version FROM replicas WHERE id = ?", (replica_id,)
    ).fetchone()["acked_version"]
    return {
        "replica_id": replica_id,
        "acked_version": current,
        "latest_version": latest,
    }


def reset_replica(conn: sqlite3.Connection, actor: Actor, replica_id: int) -> dict:
    """Re-provision a wiped replica: allow bootstrapping from the empty config.

    Afterwards the replica's possible-install range again starts at 0, so
    decommission checks conservatively treat every published version as
    installable by it until it acks past them.
    """
    if not actor.is_admin:
        raise ServiceError(403, "forbidden", "only site admins may reset replicas")
    replica = get_replica(conn, replica_id)
    conn.execute(
        "UPDATE replicas SET acked_version = 0, acked_at = NULL WHERE id = ?",
        (replica_id,),
    )
    _audit(
        conn,
        "replica.reset",
        actor,
        {"replica_id": replica_id,
         "previous_acked_version": replica["acked_version"]},
    )
    return replica_detail(conn, replica_id)


# ----- backends: drain and safe decommission ------------------------------

def _validate_backend_id(backend_id: str) -> str:
    backend_id = (backend_id or "").strip()
    if not backend_id or len(backend_id) > 200:
        raise ServiceError(
            422, "invalid_backend", "backend_id must be a non-empty string (<=200 chars)"
        )
    return backend_id


def _get_backend(conn: sqlite3.Connection, backend_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM backends WHERE backend_id = ?", (backend_id,)
    ).fetchone()


def _assert_backend_publishable(conn: sqlite3.Connection, backend_id: str) -> None:
    row = _get_backend(conn, backend_id)
    if row is None:
        return
    if row["status"] == "decommissioned":
        raise ServiceError(
            409,
            "backend_decommissioned",
            f"backend '{backend_id}' has been decommissioned and must never "
            "be published again",
        )
    raise ServiceError(
        409,
        "backend_draining",
        f"backend '{backend_id}' is draining; publishing new routes to it is "
        "forbidden (existing routes are not interrupted)",
    )


def drain_backend(conn: sqlite3.Connection, actor: Actor, backend_id: str) -> dict:
    if not actor.is_admin:
        raise ServiceError(403, "forbidden", "only site admins may drain backends")
    backend_id = _validate_backend_id(backend_id)
    row = _get_backend(conn, backend_id)
    if row is not None:
        if row["status"] == "decommissioned":
            raise ServiceError(
                409, "backend_decommissioned",
                f"backend '{backend_id}' is already decommissioned",
            )
        raise ServiceError(
            409, "already_draining", f"backend '{backend_id}' is already draining"
        )
    conn.execute(
        "INSERT INTO backends (backend_id, status) VALUES (?, 'draining')",
        (backend_id,),
    )
    _audit(conn, "backend.drain", actor, {"backend_id": backend_id})
    return backend_dict(_get_backend(conn, backend_id))


def _decommission_blockers(
    conn: sqlite3.Connection, backend_id: str
) -> tuple[list[dict], list[dict]]:
    """What still prevents decommissioning *backend_id* right now.

    * ``blocking_routes``: active origin routes pointing at the backend.
    * ``blocking_replicas``: every replica that could still have installed,
      or could still install, a published version containing the backend
      under its prefix.  A replica acknowledged version ``a``; it may
      currently run any version in ``[a, latest]`` (pulled but unacked
      installs are invisible to us) and may still install any version in
      that range, so the backend must be absent from *all* of them — not
      just from the latest one.  Replicas that never reported (``a = 0``)
      are checked from the very first version and never skipped.
    """
    blocking_routes = [
        route_dict(r)
        for r in conn.execute(
            "SELECT * FROM routes WHERE backend_id = ? AND status = 'active' "
            "ORDER BY path",
            (backend_id,),
        ).fetchall()
    ]

    blocking_replicas: list[dict] = []
    replicas = conn.execute("SELECT * FROM replicas ORDER BY id").fetchall()
    latest = _latest_version(conn)
    if replicas and latest >= 1:
        first_needed = max(1, min(r["acked_version"] for r in replicas))
        # version -> paths pointing at the backend in that version
        hits: dict[int, list[str]] = {}
        for v in range(first_needed, latest + 1):
            snap = _snapshot_at(conn, v) or {}
            hits[v] = sorted(p for p, b in snap.items() if b == backend_id)
        for r in replicas:
            bad_versions: list[int] = []
            bad_paths: set[str] = set()
            for v in range(max(1, r["acked_version"]), latest + 1):
                covered = [p for p in hits[v] if covers(r["prefix"], p)]
                if covered:
                    bad_versions.append(v)
                    bad_paths.update(covered)
            if bad_versions:
                blocking_replicas.append(
                    {
                        "replica_id": r["id"],
                        "name": r["name"],
                        "prefix": r["prefix"],
                        "acked_version": r["acked_version"],
                        "blocking_versions": bad_versions,
                        "blocked_paths": sorted(bad_paths),
                    }
                )
    return blocking_routes, blocking_replicas


def decommission_backend(
    conn: sqlite3.Connection, actor: Actor, backend_id: str
) -> dict:
    """Atomically verify and mark a draining backend as decommissioned.

    Runs inside a serialized write transaction, so the verdict and the
    mark always correspond to one complete state even with concurrent
    pulls, acks, publishes and revocations.  On any blocker nothing is
    marked: the backend stays 'draining'.
    """
    if not actor.is_admin:
        raise ServiceError(
            403, "forbidden", "only site admins may decommission backends"
        )
    backend_id = _validate_backend_id(backend_id)
    row = _get_backend(conn, backend_id)
    if row is None:
        raise ServiceError(
            409, "backend_not_draining",
            f"backend '{backend_id}' is not draining; drain it first",
        )
    if row["status"] == "decommissioned":
        raise ServiceError(
            409, "already_decommissioned",
            f"backend '{backend_id}' is already decommissioned",
        )

    blocking_routes, blocking_replicas = _decommission_blockers(conn, backend_id)
    if blocking_routes or blocking_replicas:
        raise ServiceError(
            409,
            "backend_in_use",
            "backend is still reachable: resolve the blocking origin routes "
            "and wait for the blocking replicas to acknowledge a version "
            "that no longer contains it",
            extra={
                "blocking_routes": blocking_routes,
                "blocking_replicas": blocking_replicas,
            },
        )

    conn.execute(
        "UPDATE backends SET status = 'decommissioned', "
        "decommissioned_at = datetime('now') WHERE backend_id = ?",
        (backend_id,),
    )
    _audit(conn, "backend.decommission", actor, {"backend_id": backend_id})
    return backend_dict(_get_backend(conn, backend_id))


def list_backends(conn: sqlite3.Connection) -> list[dict]:
    known = {
        r["backend_id"]: backend_dict(r)
        for r in conn.execute("SELECT * FROM backends ORDER BY backend_id").fetchall()
    }
    for r in conn.execute(
        "SELECT DISTINCT backend_id FROM routes WHERE status = 'active' "
        "ORDER BY backend_id"
    ).fetchall():
        known.setdefault(
            r["backend_id"],
            {
                "backend_id": r["backend_id"],
                "status": "active",
                "draining_since": None,
                "decommissioned_at": None,
            },
        )
    return [known[k] for k in sorted(known)]


def backend_status(conn: sqlite3.Connection, backend_id: str) -> dict:
    backend_id = _validate_backend_id(backend_id)
    row = _get_backend(conn, backend_id)
    active_routes = [
        route_dict(r)
        for r in conn.execute(
            "SELECT * FROM routes WHERE backend_id = ? AND status = 'active' "
            "ORDER BY path",
            (backend_id,),
        ).fetchall()
    ]
    out = {
        "backend_id": backend_id,
        "status": row["status"] if row else "active",
        "draining_since": row["draining_since"] if row else None,
        "decommissioned_at": row["decommissioned_at"] if row else None,
        "active_routes": active_routes,
    }
    if row is not None and row["status"] == "draining":
        blocking_routes, blocking_replicas = _decommission_blockers(conn, backend_id)
        out["blocking_routes"] = blocking_routes
        out["blocking_replicas"] = blocking_replicas
        out["decommission_ready"] = not (blocking_routes or blocking_replicas)
    return out
