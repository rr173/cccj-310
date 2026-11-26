"""Business rules for delegations, exact routes, handovers and resolution.

All mutating helpers run inside a serialized ``BEGIN IMMEDIATE``
transaction (see :func:`app.database.write_tx`).  Read-only helpers use
an ordinary connection.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import NamedTuple

from . import paths
from .database import (
    audit_dict,
    delegation_dict,
    proposal_dict,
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

    _audit(
        conn,
        "delegation.revoke",
        actor,
        {
            "delegation_id": delegation_id,
            "prefix": delegation["prefix"],
            "revoked_subtree": subtree_ids,
            "routes_offlined": [r["path"] for r in route_rows],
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
    _invalidate_pending(conn, owner["id"])
    _audit(
        conn,
        "route.offline",
        actor,
        {"route_id": row["id"], "path": path, "delegation_id": owner["id"]},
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
