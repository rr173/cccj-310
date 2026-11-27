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
import secrets
import sqlite3
from collections import defaultdict
from typing import NamedTuple

from . import paths
from .database import (
    audit_dict,
    backend_dict,
    delegation_dict,
    job_dict,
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

    # Queued jobs built on the revoked subtree's route rows are voided.
    voided_jobs = _void_routes_jobs(
        conn, [r["id"] for r in route_rows], "route_offline"
    )

    # Trials whose original routes vanish with the subtree end immediately.
    ended_trials = _end_active_trials(
        conn, route_ids=[r["id"] for r in route_rows],
        cause="delegation_revoke", actor=actor,
    )
    for d in subtree:
        ended_trials += _end_active_trials(
            conn, delegation_id=d["id"], cause="delegation_revoke", actor=actor
        )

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
            "ended_trials": ended_trials,
            "voided_jobs": voided_jobs,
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
    # A new formal target can satisfy (or unsnarl) jobs that were waiting on
    # it; re-run the release pass before this transaction commits.
    _voidable_waiting_jobs(conn)
    released = _release_jobs(conn, actor)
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
            "released_jobs": [p["job_id"] for p in released],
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
    # An original route going offline ends any trial built on it; issued
    # credentials keep whatever other paths are still served by live routes.
    ended_trials = _end_active_trials(
        conn, route_ids=[row["id"]], cause="route_offline", actor=actor
    )
    # Waiting jobs pinned to this original route row are voided for good;
    # started jobs keep their permit and slots.
    voided_jobs = _void_routes_jobs(conn, [row["id"]], "route_offline")
    released = _release_jobs(conn, actor)
    _audit(
        conn,
        "route.offline",
        actor,
        {
            "route_id": row["id"],
            "path": path,
            "delegation_id": owner["id"],
            "config_version": version,
            "ended_trials": ended_trials,
            "voided_jobs": voided_jobs,
            "released_jobs": [p["job_id"] for p in released],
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

def resolve(conn: sqlite3.Connection, raw_path: str, credential_token: str | None = None) -> dict:
    try:
        path = normalize(raw_path)
    except InvalidPath as exc:
        raise ServiceError(422, "invalid_path", str(exc))

    if credential_token:
        # A presented credential never falls back to plain resolution: the
        # outcome is either the credential's snapshot target or a dedicated
        # non-configured status.
        return _resolve_with_credential(conn, path, credential_token)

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


def _resolve_with_credential(conn: sqlite3.Connection, path: str, token: str) -> dict:
    cred = conn.execute(
        "SELECT * FROM credentials WHERE token = ?", (token,)
    ).fetchone()
    if cred is None:
        return {
            "path": path,
            "status": "credential_invalid",
            "reason": "unknown credential token",
        }
    now = conn.execute("SELECT datetime('now') AS now").fetchone()["now"]
    if not cred["expires_at"] > now:
        return {
            "path": path,
            "status": "credential_expired",
            "credential_id": cred["id"],
            "expired_at": cred["expires_at"],
        }
    targets = json.loads(cred["targets"])
    if path not in targets:
        return {
            "path": path,
            "status": "path_not_covered",
            "credential_id": cred["id"],
            "reason": "the credential's trial group does not cover this path",
        }
    route = conn.execute(
        "SELECT r.status FROM trial_paths tp JOIN routes r ON r.id = tp.route_id "
        "WHERE tp.trial_id = ? AND tp.path = ?",
        (cred["trial_id"], path),
    ).fetchone()
    if route is None or route["status"] != "active":
        # The original route row is gone (offline or revoked with its
        # delegation).  The credential loses this path permanently; a later
        # republication of the same path is a different row and never
        # revives it.
        return {
            "path": path,
            "status": "credential_path_lost",
            "credential_id": cred["id"],
            "reason": "the original route is offline; the credential has "
            "lost this path permanently",
        }
    return {
        "path": path,
        "status": "configured",
        "backend_id": targets[path],
        "source": "credential",
        "credential_id": cred["id"],
        "trial_id": cred["trial_id"],
        "side": cred["side"],
        "expires_at": cred["expires_at"],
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
    # A handover ends any trial on the delegation; issued credentials are
    # unaffected because their routes keep serving under the new team.
    _end_active_trials(
        conn, delegation_id=delegation["id"],
        cause="delegation_handover", actor=actor,
    )
    # Waiting jobs built on the old team's direct route rows are voided and
    # never revived (not by route republication, not by handing back).
    # Started jobs keep their permit, slots and owning team.
    voided_jobs = _void_delegation_jobs(conn, delegation["id"])
    released = _release_jobs(conn, actor)
    _audit(
        conn,
        "transfer.confirm",
        actor,
        {
            "proposal_id": proposal_id,
            "delegation_id": delegation["id"],
            "from_team_id": proposal["from_team_id"],
            "to_team_id": proposal["to_team_id"],
            "voided_jobs": voided_jobs,
            "released_jobs": [p["job_id"] for p in released],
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
    # Draining forbids any new permit on this backend: jobs already waiting
    # on it stay waiting (they never block decommissioning), but a release
    # pass must not pick them up now.
    _release_jobs(conn, actor)
    return backend_dict(_get_backend(conn, backend_id))


def _decommission_blockers(
    conn: sqlite3.Connection, backend_id: str
) -> tuple[list[dict], list[dict], list[str], list[dict]]:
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
    * ``blocking_credential_paths``: paths that issued, unexpired session
      credentials can still resolve to the backend.  Only the affected
      paths are listed, never the credentials themselves.  A trial as
      such never blocks — only live credentials do.
    * ``blocking_jobs``: started, unfinished export jobs still holding
      processing slots on the backend.  Waiting jobs never block
      decommissioning; a drained backend simply issues no new permits.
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
    return (
        blocking_routes,
        blocking_replicas,
        _credential_blocking_paths(conn, backend_id),
        _job_blocking_backends(conn, backend_id),
    )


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

    (blocking_routes, blocking_replicas, blocking_cred_paths,
     blocking_jobs) = _decommission_blockers(conn, backend_id)
    if blocking_routes or blocking_replicas or blocking_cred_paths or blocking_jobs:
        raise ServiceError(
            409,
            "backend_in_use",
            "backend is still reachable: resolve the blocking origin routes, "
            "wait for the blocking replicas to acknowledge a version that no "
            "longer contains it, let the issued session credentials that "
            "still resolve to it expire, and let started export jobs finish",
            extra={
                "blocking_routes": blocking_routes,
                "blocking_replicas": blocking_replicas,
                "blocking_credential_paths": blocking_cred_paths,
                "blocking_jobs": blocking_jobs,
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
    capacities = {
        r["backend_id"]: r["slots"]
        for r in conn.execute("SELECT * FROM backend_capacities").fetchall()
    }
    used = _slots_in_use(conn)
    out = []
    for k in sorted(known):
        row = _capacity_row(conn, k)
        out.append({
            **known[k],
            "slots": capacities.get(k),
            "slots_in_use": used.get(k, 0),
            "capacity_registered": row is not None,
        })
    return out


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
        (blocking_routes, blocking_replicas, blocking_cred_paths,
         blocking_jobs) = _decommission_blockers(conn, backend_id)
        out["blocking_routes"] = blocking_routes
        out["blocking_replicas"] = blocking_replicas
        out["blocking_credential_paths"] = blocking_cred_paths
        out["blocking_jobs"] = blocking_jobs
        out["decommission_ready"] = not (
            blocking_routes or blocking_replicas or blocking_cred_paths
            or blocking_jobs
        )
    return out


# ----- export-job queue and start permits ---------------------------------
#
# Teams submit export jobs against their *own* direct active exact routes,
# asking for a positive number of backend processing slots per path.  The
# router only hands out start permits: it never runs a job and never calls
# a backend.
#
# * A backend's slot total is set by an administrator and is stored in
#   ``backend_capacities``.  A backend without a registered capacity can
#   never be started against (its jobs stay out of the queue and do not
#   affect anyone else).
# * Requirements are evaluated against the *current formal target* of each
#   original route row; several paths pointing at the same backend add up.
#   The pinned route row is what makes an offline route or a direct
#   delegation handover void a waiting job forever (republishing the path
#   or handing it back never revives it).
# * Waiting jobs are released strictly in first-submission order.  A job
#   starts only when *every* target can grant its full demand; while it
#   waits, the slots it needs on the other targets are held back from later
#   jobs, which may still use everything else (including slack above the
#   earlier job's demand on the same backend).
# * Everything (queue order, permits, finishes, voiding) is persisted, and
#   every mutation re-runs the release pass inside the same serialized
#   write transaction, so callers never wait for a new submission to see
#   the effect of their own change.

JOB_STATUSES = ("waiting", "started", "finished", "withdrawn", "voided")

_TERMINAL_JOB_STATUSES = ("finished", "withdrawn", "voided")


def _get_job(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "job_not_found", f"job {job_id} does not exist")
    return row


def _job_find_by_ticket(
    conn: sqlite3.Connection, team_id: int, ticket: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM jobs WHERE team_id = ? AND ticket = ?", (team_id, ticket)
    ).fetchone()


def _job_paths(conn: sqlite3.Connection, job_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM job_paths WHERE job_id = ? ORDER BY path", (job_id,)
    ).fetchall()


def _job_permit(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM permits WHERE job_id = ?", (job_id,)
    ).fetchone()


def _permit_paths(conn: sqlite3.Connection, permit_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM permit_paths WHERE permit_id = ? ORDER BY path",
        (permit_id,),
    ).fetchall()


def _permit_dict(conn: sqlite3.Connection, permit: sqlite3.Row) -> dict:
    paths = _permit_paths(conn, permit["id"])
    demand: dict[str, int] = defaultdict(int)
    for p in paths:
        demand[p["backend_id"]] += p["slots"]
    return {
        "permit_id": permit["id"],
        "job_id": permit["job_id"],
        "team_id": permit["team_id"],
        "created_at": permit["created_at"],
        "paths": [
            {
                "path": p["path"],
                "backend_id": p["backend_id"],
                "slots": p["slots"],
            }
            for p in paths
        ],
        "by_backend": [
            {"backend_id": b, "slots": demand[b]} for b in sorted(demand)
        ],
    }


def _job_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    permit = _job_permit(conn, row["id"])
    requirements = _job_paths(conn, row["id"])
    demand: dict[str, int] = defaultdict(int)
    targets: dict[str, str] = {}
    for p in requirements:
        route = conn.execute(
            "SELECT backend_id FROM routes WHERE id = ?", (p["route_id"],)
        ).fetchone()
        if route is not None:
            targets[p["path"]] = route["backend_id"]
            demand[route["backend_id"]] += p["slots"]
    queue_position = None
    blocked_reason = None
    blocked_backends: list[str] = []
    if row["status"] == "waiting":
        queue_position = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE status = 'waiting' AND id < ?",
            (row["id"],),
        ).fetchone()["n"] + 1
        state, current_demand = _job_release_state(conn, row)
        if state == "ineligible":
            blocked_reason = "target_unavailable"
            blocked_backends = [
                b for b in current_demand if _backend_usable(conn, b) is not None
            ]
        elif state == "over":
            blocked_reason = "demand_exceeds_capacity"
            blocked_backends = [
                b for b in current_demand
                if current_demand[b] > _capacity_row(conn, b)["slots"]
            ]
        elif state == "queued":
            blocked_reason = "waiting_for_slots"
    return {
        **job_dict(row),
        "queue_position": queue_position,
        "blocked_reason": blocked_reason,
        "blocked_backends": sorted(blocked_backends),
        "requirements": [
            {
                "path": p["path"],
                "route_id": p["route_id"],
                "slots": p["slots"],
                "current_backend_id": targets.get(p["path"]),
            }
            for p in requirements
        ],
        # Current formal demand by backend (what the release pass evaluates).
        "demand_by_backend": [
            {"backend_id": b, "slots": demand[b]} for b in sorted(demand)
        ],
        "permit": None if permit is None else _permit_dict(conn, permit),
    }


def _job_requirement_hash(requirements: list[tuple[str, int]]) -> str:
    payload = json.dumps(
        sorted([[path, slots] for path, slots in requirements]),
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _capacity_row(conn: sqlite3.Connection, backend_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM backend_capacities WHERE backend_id = ?", (backend_id,)
    ).fetchone()


def _slots_in_use(conn: sqlite3.Connection) -> dict[str, int]:
    """Slots actually held by started, unfinished jobs, per backend."""
    used: dict[str, int] = defaultdict(int)
    for r in conn.execute(
        "SELECT pp.backend_id, SUM(pp.slots) AS slots FROM permit_paths pp "
        "JOIN permits perm ON perm.id = pp.permit_id "
        "JOIN jobs j ON j.id = perm.job_id "
        "WHERE j.status = 'started' GROUP BY pp.backend_id"
    ).fetchall():
        used[r["backend_id"]] += r["slots"]
    return used


def _backend_usable(conn: sqlite3.Connection, backend_id: str) -> str | None:
    """Why *backend_id* cannot grant a start permit right now, if at all."""
    if _capacity_row(conn, backend_id) is None:
        return "capacity_unknown"
    backend = _get_backend(conn, backend_id)
    if backend is not None:
        return "backend_" + backend["status"]
    return None


def _job_demand(conn: sqlite3.Connection, job: sqlite3.Row) -> dict[str, int] | None:
    """Slot demand grouped by each requirement's current formal target.

    ``None`` means the job's original route or its delegation is gone; such
    a waiting job is voided forever.  A target that is unregistered,
    draining or decommissioned does *not* void the job (it only keeps it
    out of release), so usability is evaluated separately in
    :func:`_job_release_state`.
    """
    demand: dict[str, int] = defaultdict(int)
    for p in _job_paths(conn, job["id"]):
        live = conn.execute(
            "SELECT r.status AS route_status, r.backend_id, d.status AS "
            "delegation_status FROM routes r "
            "JOIN delegations d ON d.id = r.delegation_id WHERE r.id = ?",
            (p["route_id"],),
        ).fetchone()
        if (
            live is None
            or live["route_status"] != "active"
            or live["delegation_status"] != "active"
        ):
            return None
        demand[live["backend_id"]] += p["slots"]
    return dict(demand)


def _job_release_state(
    conn: sqlite3.Connection, job: sqlite3.Row
) -> tuple[str, dict[str, int]]:
    """Classify a waiting job for the release pass.

    ``void``      original route/delegation is gone -> void it for good.
    ``ineligible`` a target is unregistered/draining/decommissioned -> the
                  job takes no part in release and holds nothing back.
    ``over``      total demand on one backend exceeds its limit -> likewise
                  excluded, never blocking later jobs.
    ``queued``    usable and within limits: it competes for slots in order.
    """
    demand = _job_demand(conn, job)
    if demand is None:
        return "void", {}
    for backend_id in demand:
        if _backend_usable(conn, backend_id) is not None:
            return "ineligible", demand
    capacities = {
        b: _capacity_row(conn, b)["slots"] for b in demand
    }
    if any(demand[b] > capacities[b] for b in demand):
        return "over", demand
    return "queued", demand


def _voidable_waiting_jobs(
    conn: sqlite3.Connection, job_ids: list[int] | None = None
) -> list[int]:
    """Waiting jobs whose pinned route row or delegation is gone."""
    sql = "SELECT * FROM jobs WHERE status = 'waiting'"
    params: list = []
    if job_ids:
        sql += f" AND id IN ({','.join('?' for _ in job_ids)})"
        params = list(job_ids)
    ready = [r for r in conn.execute(sql, params).fetchall()
             if _job_demand(conn, r) is None]
    return _void_jobs(conn, [r["id"] for r in ready], "route_or_delegation_gone")


def _void_jobs(conn: sqlite3.Connection, job_ids: list[int], reason: str) -> list[int]:
    voided = []
    for job_id in job_ids:
        cur = conn.execute(
            "UPDATE jobs SET status = 'voided', voided_at = datetime('now'), "
            "void_reason = ? WHERE id = ? AND status = 'waiting'",
            (reason, job_id),
        )
        if cur.rowcount:
            voided.append(job_id)
    return voided


def _void_routes_jobs(
    conn: sqlite3.Connection, route_ids: list[int], reason: str
) -> list[int]:
    """Void *waiting* jobs built on any of the given original route rows."""
    if not route_ids:
        return []
    ids: set[int] = set()
    placeholders = ",".join("?" for _ in route_ids)
    for r in conn.execute(
        f"SELECT DISTINCT job_id FROM job_paths WHERE route_id IN ({placeholders})",
        route_ids,
    ).fetchall():
        ids.add(r["job_id"])
    return _void_jobs(conn, sorted(ids), reason)


def _void_delegation_jobs(conn: sqlite3.Connection, delegation_id: int) -> list[int]:
    """Void *waiting* jobs whose original route belongs to a delegation.

    Used on a confirmed handover: even a handover (or a later handover back)
    must not revive a waiting job built on the old team's route rows.
    """
    ids: set[int] = set()
    for r in conn.execute(
        "SELECT DISTINCT jp.job_id FROM job_paths jp JOIN routes r "
        "ON r.id = jp.route_id JOIN jobs j ON j.id = jp.job_id "
        "WHERE r.delegation_id = ? AND j.status = 'waiting'",
        (delegation_id,),
    ).fetchall():
        ids.add(r["job_id"])
    return _void_jobs(conn, sorted(ids), "delegation_handover")


def _release_jobs(conn: sqlite3.Connection, actor: Actor) -> list[dict]:
    """Run the release pass over all waiting jobs, in first-submit order.

    Returns the permits issued during this pass.  The pass starts from the
    slots actually held by started jobs and walks waiting jobs in ``id``
    order (= first submission order).  Must run in the caller's serialized
    write transaction together with whatever change triggered it.
    """
    used = _slots_in_use(conn)
    capacities = {
        r["backend_id"]: r["slots"]
        for r in conn.execute("SELECT * FROM backend_capacities").fetchall()
    }
    # Slots on each backend already promised (held back) to an earlier job
    # that cannot start yet.  Later jobs may still take the slack above it;
    # actual use and pledges are summed so a release can never oversubscribe.
    pledged: dict[str, int] = defaultdict(int)
    issued: list[dict] = []

    for job in conn.execute(
        "SELECT * FROM jobs WHERE status = 'waiting' ORDER BY id"
    ).fetchall():
        state, demand = _job_release_state(conn, job)
        if state == "void":
            # A target went away between submissions; the job is voided
            # (and never revived) without affecting anyone else.
            _void_jobs(conn, [job["id"]], "route_or_delegation_gone")
            continue
        # A target that cannot be started against right now, or a single
        # backend demand above its limit, keeps the job out of release and
        # holds nothing back, exactly like any other unrelated waiting job.
        if state != "queued":
            continue
        lacking = [
            b for b, need in demand.items()
            if used.get(b, 0) + pledged.get(b, 0) + need > capacities.get(b, 0)
        ]
        if lacking:
            # Hold this job's whole demand on every target (including the
            # ones it could already get) so later jobs cannot steal slots it
            # will need once the lacking target frees up.
            for b, need in demand.items():
                pledged[b] += need
            continue

        _issue_permit(conn, job, actor)
        for b, need in demand.items():
            used[b] = used.get(b, 0) + need
        issued.append(_permit_dict(conn, _job_permit(conn, job["id"])))
    return issued


def _issue_permit(conn: sqlite3.Connection, job: sqlite3.Row, actor: Actor) -> int:
    """Fix the permit's paths, backends and slots and mark the job started.

    The snapshot comes from the same read that decided the release, inside
    one write transaction, so a permit can never be half-issued and held
    slots never exceed the backend's capacity.
    """
    entries: list[tuple[str, int, str, int]] = []
    for p in _job_paths(conn, job["id"]):
        route = conn.execute(
            "SELECT backend_id FROM routes WHERE id = ?", (p["route_id"],)
        ).fetchone()
        entries.append((p["path"], p["route_id"], route["backend_id"], p["slots"]))
    demand: dict[str, int] = defaultdict(int)
    for _, _, backend, slots in entries:
        demand[backend] += slots
    cur = conn.execute(
        "INSERT INTO permits (job_id, team_id) VALUES (?, ?)",
        (job["id"], job["team_id"]),
    )
    permit_id = cur.lastrowid
    for path, route_id, backend_id, slots in entries:
        conn.execute(
            "INSERT INTO permit_paths "
            "(permit_id, path, route_id, backend_id, slots) "
            "VALUES (?, ?, ?, ?, ?)",
            (permit_id, path, route_id, backend_id, slots),
        )
    conn.execute(
        "UPDATE jobs SET status = 'started', started_at = datetime('now') "
        "WHERE id = ? AND status = 'waiting'",
        (job["id"],),
    )
    _audit(
        conn,
        "job.start",
        actor,
        {
            "job_id": job["id"],
            "ticket": job["ticket"],
            "team_id": job["team_id"],
            "permit_id": permit_id,
            "paths": [
                {"path": path, "backend_id": backend, "slots": slots}
                for path, _, backend, slots in entries
            ],
            "slots_by_backend": [
                {"backend_id": b, "slots": demand[b]} for b in sorted(demand)
            ],
        },
    )
    return permit_id


def submit_job(
    conn: sqlite3.Connection,
    actor: Actor,
    ticket: str,
    requirements: list[tuple[str, int]],
) -> dict:
    """Submit (or idempotently retry) one team ticket.

    * ``ticket`` is unique within the team; a retry with identical content
      returns the existing job untouched (it never occupies twice), while
      reusing a ticket with different content is rejected.
    * The paths must be the team's own direct active exact routes (a
      sub-delegation's route is not the team's to queue) and each slot
      count must be a positive integer.
    """
    if actor.is_admin or actor.team_id is None:
        raise ServiceError(
            403, "forbidden", "export jobs may only be submitted by a team"
        )
    ticket = (ticket or "").strip()
    if not ticket or len(ticket) > 200:
        raise ServiceError(
            422, "invalid_ticket",
            "ticket must be a non-empty string (<=200 chars)",
        )
    if not requirements:
        raise ServiceError(
            422, "invalid_requirements", "a job needs at least one path"
        )
    if len(requirements) > 200:
        raise ServiceError(
            422, "invalid_requirements", "a job covers at most 200 paths"
        )

    normalized: list[tuple[str, int]] = []
    seen: set[str] = set()
    for raw_path, raw_slots in requirements:
        try:
            path = normalize(raw_path)
        except InvalidPath as exc:
            raise ServiceError(422, "invalid_path", str(exc))
        if isinstance(raw_slots, bool) or not isinstance(raw_slots, int) or raw_slots <= 0:
            raise ServiceError(
                422, "invalid_slots",
                f"slots for {path} must be a positive integer",
            )
        if path in seen:
            raise ServiceError(
                422, "duplicate_path", f"duplicate path in the job: {path}"
            )
        seen.add(path)
        normalized.append((path, raw_slots))

    requirement_hash = _job_requirement_hash(normalized)
    existing = _job_find_by_ticket(conn, actor.team_id, ticket)
    if existing is not None:
        if existing["request_hash"] != requirement_hash:
            raise ServiceError(
                409,
                "ticket_conflict",
                f"ticket '{ticket}' already exists with different requirements; "
                "use a new ticket for a changed job",
            )
        # Same ticket, same content: idempotent retry, never a second
        # occupancy.  A release pass still runs so the retry reflects any
        # capacity/route change since the first submission.
        _voidable_waiting_jobs(conn)
        _release_jobs(conn, actor)
        return _job_dict(conn, _get_job(conn, existing["id"])) | {
            "deduplicated": True
        }

    # Every path must be an active exact route *directly* managed by the
    # submitting team's own delegation.
    bad: list[str] = []
    route_ids: dict[str, int] = {}
    for path, _slots in normalized:
        route = conn.execute(
            "SELECT r.*, d.team_id AS owner_team_id, d.parent_id AS owner_parent "
            "FROM routes r JOIN delegations d ON d.id = r.delegation_id "
            "WHERE r.path = ? AND r.status = 'active'",
            (path,),
        ).fetchone()
        if route is None or route["owner_team_id"] != actor.team_id:
            bad.append(path)
        else:
            route_ids[path] = route["id"]
    if bad:
        raise ServiceError(
            409,
            "not_direct_active_routes",
            "every job path must be an active exact route directly managed by "
            "the submitting team; offending: " + ", ".join(sorted(bad)),
            extra={"paths": sorted(bad)},
        )

    cur = conn.execute(
        "INSERT INTO jobs (team_id, ticket, request_hash) VALUES (?, ?, ?)",
        (actor.team_id, ticket, requirement_hash),
    )
    job_id = cur.lastrowid
    for path, slots in normalized:
        conn.execute(
            "INSERT INTO job_paths (job_id, path, route_id, slots) "
            "VALUES (?, ?, ?, ?)",
            (job_id, path, route_ids[path], slots),
        )
    _audit(
        conn,
        "job.submit",
        actor,
        {
            "job_id": job_id,
            "ticket": ticket,
            "team_id": actor.team_id,
            "requirements": [
                {"path": path, "slots": slots} for path, slots in normalized
            ],
        },
    )
    _voidable_waiting_jobs(conn)
    _release_jobs(conn, actor)
    return _job_dict(conn, _get_job(conn, job_id)) | {"deduplicated": False}


def list_jobs(
    conn: sqlite3.Connection,
    actor: Actor,
    team_id: int | None = None,
    status: str | None = None,
) -> list[dict]:
    """A team sees its own tickets; the admin sees every ticket."""
    sql = "SELECT * FROM jobs WHERE 1=1"
    params: list = []
    if actor.is_admin:
        if team_id is not None:
            sql += " AND team_id = ?"
            params.append(team_id)
    else:
        sql += " AND team_id = ?"
        params.append(actor.team_id)
    if status is not None:
        if status not in JOB_STATUSES:
            raise ServiceError(422, "invalid_status", "unknown job status")
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY id"
    return [_job_dict(conn, r) for r in conn.execute(sql, params).fetchall()]


def job_detail(conn: sqlite3.Connection, actor: Actor, job_id: int) -> dict:
    job = _get_job(conn, job_id)
    if not actor.is_admin and actor.team_id != job["team_id"]:
        raise ServiceError(404, "job_not_found", f"job {job_id} does not exist")
    return _job_dict(conn, job)


def withdraw_job(conn: sqlite3.Connection, actor: Actor, job_id: int) -> dict:
    """Withdraw a not-yet-started job; a started job must be finished."""
    job = _get_job(conn, job_id)
    if not actor.is_admin and actor.team_id != job["team_id"]:
        raise ServiceError(404, "job_not_found", f"job {job_id} does not exist")
    if job["status"] != "waiting":
        raise ServiceError(
            409,
            "job_not_waiting",
            f"job is {job['status']}; only a waiting job can be withdrawn",
        )
    conn.execute(
        "UPDATE jobs SET status = 'withdrawn', withdrawn_at = datetime('now') "
        "WHERE id = ? AND status = 'waiting'",
        (job_id,),
    )
    _audit(
        conn, "job.withdraw", actor,
        {"job_id": job_id, "ticket": job["ticket"], "team_id": job["team_id"]},
    )
    _voidable_waiting_jobs(conn)
    _release_jobs(conn, actor)
    return _job_dict(conn, _get_job(conn, job_id))


def finish_job(conn: sqlite3.Connection, actor: Actor, job_id: int) -> dict:
    """Confirm a started job is over, returning every slot exactly once.

    The owning team must confirm (even after a handover or route change);
    repeating the confirmation is an idempotent no-op that never returns
    slots twice.  Finishing re-runs the release pass immediately.
    """
    job = _get_job(conn, job_id)
    if not actor.is_admin and actor.team_id != job["team_id"]:
        raise ServiceError(404, "job_not_found", f"job {job_id} does not exist")
    if job["status"] in ("finished", "withdrawn", "voided"):
        # Idempotent: no second return of slots, no extra state change.  The
        # release pass still runs so the caller sees the current queue.
        _voidable_waiting_jobs(conn)
        _release_jobs(conn, actor)
        return _job_dict(conn, job)
    if job["status"] != "started":
        raise ServiceError(
            409,
            "job_not_started",
            f"job is {job['status']}; only a started job can be finished",
        )
    if not actor.is_admin and actor.team_id != job["team_id"]:
        raise ServiceError(
            403,
            "forbidden",
            "only the job's owning team (or a site admin) may finish it",
        )
    cur = conn.execute(
        "UPDATE jobs SET status = 'finished', finished_at = datetime('now') "
        "WHERE id = ? AND status = 'started'",
        (job_id,),
    )
    if cur.rowcount:
        _audit(
            conn, "job.finish", actor,
            {"job_id": job_id, "ticket": job["ticket"], "team_id": job["team_id"]},
        )
    _voidable_waiting_jobs(conn)
    _release_jobs(conn, actor)
    return _job_dict(conn, _get_job(conn, job_id))


def set_backend_capacity(
    conn: sqlite3.Connection, actor: Actor, backend_id: str, slots: int
) -> dict:
    """Set a backend's processing-slot total (admin only).

    The total may never drop below the slots held by started, unfinished
    jobs.  Lowering (or registering) capacity re-runs the release pass at
    once, within the same transaction.
    """
    if not actor.is_admin:
        raise ServiceError(
            403, "forbidden", "only site admins may set backend capacity"
        )
    backend_id = _validate_backend_id(backend_id)
    if isinstance(slots, bool) or not isinstance(slots, int) or slots < 0:
        raise ServiceError(
            422, "invalid_capacity", "slots must be a non-negative integer"
        )
    used = _slots_in_use(conn).get(backend_id, 0)
    if slots < used:
        raise ServiceError(
            409,
            "capacity_below_usage",
            f"backend '{backend_id}' has {used} slot(s) held by started jobs; "
            "the total may not drop below that",
            extra={"backend_id": backend_id, "slots_in_use": used},
        )
    row = _capacity_row(conn, backend_id)
    if row is None:
        conn.execute(
            "INSERT INTO backend_capacities (backend_id, slots) VALUES (?, ?)",
            (backend_id, slots),
        )
    else:
        conn.execute(
            "UPDATE backend_capacities SET slots = ?, updated_at = datetime('now') "
            "WHERE backend_id = ?",
            (slots, backend_id),
        )
    _audit(
        conn, "backend.capacity", actor,
        {"backend_id": backend_id, "slots": slots,
         "previous_slots": None if row is None else row["slots"]},
    )
    _voidable_waiting_jobs(conn)
    _release_jobs(conn, actor)
    return backend_capacity_detail(conn, backend_id)


def backend_capacity_detail(conn: sqlite3.Connection, backend_id: str) -> dict:
    backend_id = _validate_backend_id(backend_id)
    row = _capacity_row(conn, backend_id)
    return {
        "backend_id": backend_id,
        "slots": None if row is None else row["slots"],
        "registered": row is not None,
        "slots_in_use": _slots_in_use(conn).get(backend_id, 0),
        "updated_at": None if row is None else row["updated_at"],
    }


def list_backend_capacities(conn: sqlite3.Connection) -> list[dict]:
    known = {
        r["backend_id"]: r["slots"]
        for r in conn.execute("SELECT * FROM backend_capacities").fetchall()
    }
    for r in conn.execute(
        "SELECT DISTINCT backend_id FROM routes WHERE status = 'active'"
    ).fetchall():
        known.setdefault(r["backend_id"], None)
    for r in conn.execute(
        "SELECT DISTINCT backend_id FROM permit_paths"
    ).fetchall():
        known.setdefault(r["backend_id"], None)
    used = _slots_in_use(conn)
    return [
        {
            "backend_id": b,
            "slots": known[b],
            "registered": known[b] is not None,
            "slots_in_use": used.get(b, 0),
        }
        for b in sorted(known)
    ]


def _job_blocking_backends(conn: sqlite3.Connection, backend_id: str) -> list[dict]:
    """Started, unfinished jobs still holding slots on *backend_id*.

    Only started jobs block decommissioning; a waiting job never does.
    """
    rows = conn.execute(
        "SELECT j.id, j.ticket, j.team_id, p.path, p.slots FROM jobs j "
        "JOIN permits perm ON perm.job_id = j.id "
        "JOIN permit_paths p ON p.permit_id = perm.id "
        "WHERE j.status = 'started' AND p.backend_id = ? "
        "ORDER BY j.id, p.path",
        (backend_id,),
    ).fetchall()
    grouped: dict[int, dict] = {}
    for r in rows:
        job = grouped.setdefault(
            r["id"],
            {"job_id": r["id"], "ticket": r["ticket"],
             "team_id": r["team_id"], "slots": 0, "paths": []},
        )
        job["slots"] += r["slots"]
        job["paths"].append({"path": r["path"], "slots": r["slots"]})
    return [grouped[k] for k in sorted(grouped)]


# ----- cross-path gray trials (origin-only) -------------------------------
#
# A trial binds a group of cooperating exact routes of one delegation to
# candidate backends.  Trials never touch config versions: edge replicas
# only ever receive formal routes.  Visitors claim session credentials from
# an active trial; one issuance picks the formal or the candidate side for
# the whole session and snapshots that side's targets.  An issued credential
# keeps resolving (per its snapshot) until it expires or the *original route
# row* goes offline — ratio changes, stops, promotions and later trials
# never rewrite it.

TRIAL_STATUSES = ("active", "stopped", "promoted", "ended")

_VISITOR = Actor(team_id=None, is_admin=False, label="visitor")


def _get_trial(conn: sqlite3.Connection, trial_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM trials WHERE id = ?", (trial_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "trial_not_found", f"trial {trial_id} does not exist")
    return row


def _trial_entries(conn: sqlite3.Connection, trial_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM trial_paths WHERE trial_id = ? ORDER BY path", (trial_id,)
    ).fetchall()


def _trial_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "delegation_id": row["delegation_id"],
        "team_id": row["team_id"],
        "status": row["status"],
        "ratio": row["ratio"],
        "credential_ttl_seconds": row["credential_ttl_seconds"],
        "entries": [
            {
                "path": e["path"],
                "route_id": e["route_id"],
                "formal_backend": e["formal_backend"],
                "candidate_backend": e["candidate_backend"],
            }
            for e in _trial_entries(conn, row["id"])
        ],
        "created_at": row["created_at"],
        "closed_at": row["closed_at"],
    }


def _assert_trial_operator(actor: Actor, delegation: sqlite3.Row) -> None:
    if actor.is_admin or actor.team_id == delegation["team_id"]:
        return
    raise ServiceError(
        403,
        "forbidden",
        "only the team managing the delegation's direct routes (or a site "
        "admin) may operate trials on it",
    )


def _assert_trial_target_usable(
    conn: sqlite3.Connection, backend_id: str, context: str
) -> None:
    """Trial start, credential issuance and promotion require every involved
    target to be neither draining nor decommissioned."""
    row = _get_backend(conn, backend_id)
    if row is None:
        return
    if row["status"] == "decommissioned":
        raise ServiceError(
            409,
            "backend_decommissioned",
            f"backend '{backend_id}' is decommissioned and cannot be used "
            f"as {context}",
        )
    raise ServiceError(
        409,
        "backend_draining",
        f"backend '{backend_id}' is draining and cannot be used as {context}",
    )


def _end_active_trials(
    conn: sqlite3.Connection,
    *,
    route_ids=(),
    delegation_id: int | None = None,
    cause: str,
    actor: Actor,
) -> list[int]:
    """Auto-end active trials whose original routes disappeared or whose
    delegation changed hands.

    Ending only stops issuance/promotion; issued credentials are untouched
    and keep resolving whichever of their paths are still served by live
    routes.  Runs inside the caller's serialized write transaction, so the
    trial state and the triggering change commit as one.
    """
    trial_ids: set[int] = set()
    route_ids = list(route_ids)
    if route_ids:
        placeholders = ",".join("?" for _ in route_ids)
        for r in conn.execute(
            f"SELECT DISTINCT trial_id FROM trial_paths "
            f"WHERE route_id IN ({placeholders})",
            route_ids,
        ).fetchall():
            trial_ids.add(r["trial_id"])
    if delegation_id is not None:
        for r in conn.execute(
            "SELECT id FROM trials WHERE delegation_id = ? AND status = 'active'",
            (delegation_id,),
        ).fetchall():
            trial_ids.add(r["id"])
    ended: list[int] = []
    for tid in sorted(trial_ids):
        cur = conn.execute(
            "UPDATE trials SET status = 'ended', closed_at = datetime('now') "
            "WHERE id = ? AND status = 'active'",
            (tid,),
        )
        if cur.rowcount:
            ended.append(tid)
            _audit(conn, "trial.end", actor, {"trial_id": tid, "cause": cause})
    return ended


def create_trial(
    conn: sqlite3.Connection,
    actor: Actor,
    delegation_id: int,
    entries: list[tuple[str, str]],
    ratio: int,
    credential_ttl_seconds: int,
) -> dict:
    """Start a gray trial over a group of the delegation's direct routes."""
    delegation = get_delegation(conn, delegation_id)
    if delegation["status"] != "active":
        raise ServiceError(
            409, "delegation_revoked", "cannot start a trial on a revoked delegation"
        )
    _assert_trial_operator(actor, delegation)
    if not 0 <= ratio <= 100:
        raise ServiceError(
            422, "invalid_ratio", "ratio must be an integer between 0 and 100"
        )
    if credential_ttl_seconds <= 0:
        raise ServiceError(
            422, "invalid_ttl", "credential_ttl_seconds must be a positive integer"
        )
    if not entries:
        raise ServiceError(
            422, "invalid_entries", "a trial group needs at least one path"
        )
    if len(entries) > 100:
        raise ServiceError(
            422, "invalid_entries", "a trial group covers at most 100 paths"
        )

    normalized: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_path, raw_candidate in entries:
        try:
            path = normalize(raw_path)
        except InvalidPath as exc:
            raise ServiceError(422, "invalid_path", str(exc))
        candidate = (raw_candidate or "").strip()
        if not candidate or len(candidate) > 200:
            raise ServiceError(
                422, "invalid_backend",
                "candidate_backend must be a non-empty string (<=200 chars)",
            )
        if path in seen:
            raise ServiceError(
                422, "duplicate_path", f"duplicate path in the trial group: {path}"
            )
        seen.add(path)
        normalized.append((path, candidate))

    # Every path must be an active exact route directly managed by *this*
    # delegation (a sub-delegation's route is not the operator's to trial).
    routes: dict[str, sqlite3.Row] = {}
    bad: list[str] = []
    for path, _ in normalized:
        route = conn.execute(
            "SELECT * FROM routes WHERE path = ? AND status = 'active'", (path,)
        ).fetchone()
        if route is None or route["delegation_id"] != delegation["id"]:
            bad.append(path)
        else:
            routes[path] = route
    if bad:
        raise ServiceError(
            409,
            "not_direct_active_routes",
            "every trial path must be an active exact route directly managed "
            "by this delegation; offending: " + ", ".join(sorted(bad)),
            extra={"paths": sorted(bad)},
        )

    # At trial start every target on both sides must be neither drained nor
    # decommissioned.
    for path, candidate in normalized:
        _assert_trial_target_usable(
            conn, routes[path]["backend_id"], "a trial target (formal side)"
        )
        _assert_trial_target_usable(conn, candidate, "a trial target (candidate side)")

    existing = conn.execute(
        "SELECT 1 FROM trials WHERE delegation_id = ? AND status = 'active'",
        (delegation["id"],),
    ).fetchone()
    if existing:
        raise ServiceError(
            409, "trial_active_exists",
            "this delegation already has an active trial; stop, promote or "
            "end it before starting another",
        )

    cur = conn.execute(
        "INSERT INTO trials (delegation_id, team_id, ratio, credential_ttl_seconds) "
        "VALUES (?, ?, ?, ?)",
        (delegation["id"], delegation["team_id"], ratio, credential_ttl_seconds),
    )
    trial_id = cur.lastrowid
    for path, candidate in normalized:
        route = routes[path]
        conn.execute(
            "INSERT INTO trial_paths "
            "(trial_id, path, route_id, formal_backend, candidate_backend) "
            "VALUES (?, ?, ?, ?, ?)",
            (trial_id, path, route["id"], route["backend_id"], candidate),
        )
    _audit(
        conn,
        "trial.create",
        actor,
        {
            "trial_id": trial_id,
            "delegation_id": delegation["id"],
            "ratio": ratio,
            "credential_ttl_seconds": credential_ttl_seconds,
            "entries": [
                {
                    "path": path,
                    "formal_backend": routes[path]["backend_id"],
                    "candidate_backend": candidate,
                }
                for path, candidate in normalized
            ],
        },
    )
    return _trial_dict(conn, _get_trial(conn, trial_id))


def list_trials(
    conn: sqlite3.Connection,
    delegation_id: int | None = None,
    status: str | None = None,
) -> list[dict]:
    sql = "SELECT * FROM trials WHERE 1=1"
    params: list = []
    if delegation_id is not None:
        sql += " AND delegation_id = ?"
        params.append(delegation_id)
    if status is not None:
        if status not in TRIAL_STATUSES:
            raise ServiceError(422, "invalid_status", "unknown trial status")
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY id DESC"
    return [_trial_dict(conn, r) for r in conn.execute(sql, params).fetchall()]


def trial_detail(conn: sqlite3.Connection, trial_id: int) -> dict:
    trial = _get_trial(conn, trial_id)
    out = _trial_dict(conn, trial)
    out["credential_count"] = conn.execute(
        "SELECT COUNT(*) AS n FROM credentials WHERE trial_id = ?", (trial_id,)
    ).fetchone()["n"]
    return out


def _get_operable_trial(
    conn: sqlite3.Connection, actor: Actor, trial_id: int
) -> tuple[sqlite3.Row, sqlite3.Row]:
    trial = _get_trial(conn, trial_id)
    delegation = get_delegation(conn, trial["delegation_id"])
    _assert_trial_operator(actor, delegation)
    if trial["status"] != "active":
        raise ServiceError(
            409, "trial_not_active",
            f"trial is {trial['status']}; only an active trial accepts this "
            "operation",
        )
    return trial, delegation


def set_trial_ratio(
    conn: sqlite3.Connection, actor: Actor, trial_id: int, ratio: int
) -> dict:
    """Adjust the gray ratio for *new* sessions; issued credentials are
    never rewritten."""
    trial, _ = _get_operable_trial(conn, actor, trial_id)
    if not 0 <= ratio <= 100:
        raise ServiceError(
            422, "invalid_ratio", "ratio must be an integer between 0 and 100"
        )
    conn.execute("UPDATE trials SET ratio = ? WHERE id = ?", (ratio, trial_id))
    _audit(conn, "trial.ratio", actor, {"trial_id": trial_id, "ratio": ratio})
    return _trial_dict(conn, _get_trial(conn, trial_id))


def stop_trial(conn: sqlite3.Connection, actor: Actor, trial_id: int) -> dict:
    """Stop the trial: ends new issuance only, formal routes are untouched
    and issued credentials keep their targets and validity."""
    trial, delegation = _get_operable_trial(conn, actor, trial_id)
    conn.execute(
        "UPDATE trials SET status = 'stopped', closed_at = datetime('now') "
        "WHERE id = ?",
        (trial_id,),
    )
    _audit(
        conn, "trial.stop", actor,
        {"trial_id": trial_id, "delegation_id": delegation["id"]},
    )
    return _trial_dict(conn, _get_trial(conn, trial_id))


def promote_trial(conn: sqlite3.Connection, actor: Actor, trial_id: int) -> dict:
    """Promote the whole group's candidates to the formal routes in one go.

    The active routes are re-pointed in place (never offline-then-publish),
    exactly one config version is recorded, and pending handover proposals
    based on the old targets are voided — all inside this one serialized
    transaction, so neither the origin nor any edge can observe half of the
    group updated.
    """
    trial, delegation = _get_operable_trial(conn, actor, trial_id)
    entries = _trial_entries(conn, trial_id)

    # Defensive: the delegation and every original route must still be
    # alive (the offline/revoke hooks normally end the trial already).
    dead: list[str] = []
    if delegation["status"] != "active":
        dead = [e["path"] for e in entries]
    else:
        for e in entries:
            route = conn.execute(
                "SELECT status FROM routes WHERE id = ?", (e["route_id"],)
            ).fetchone()
            if route is None or route["status"] != "active":
                dead.append(e["path"])
    if dead:
        _end_active_trials(
            conn, delegation_id=delegation["id"], cause="route_offline", actor=actor
        )
        raise ServiceError(
            409, "trial_not_active",
            "original route(s) went offline; the trial has ended and cannot "
            "be promoted",
            extra={"paths": sorted(dead)},
        )

    # The whole group's candidates must still be usable.  The formal side is
    # deliberately *not* checked: migrating away from a drained formal
    # backend is exactly what promotion is for.
    for e in entries:
        _assert_trial_target_usable(
            conn, e["candidate_backend"], "a promotion target"
        )

    for e in entries:
        conn.execute(
            "UPDATE routes SET backend_id = ? WHERE id = ? AND status = 'active'",
            (e["candidate_backend"], e["route_id"]),
        )
    version = _record_config_version(conn, "trial.promote")
    # Pending handovers were proposed against the old targets: void them.
    _invalidate_pending(conn, delegation["id"])
    conn.execute(
        "UPDATE trials SET status = 'promoted', closed_at = datetime('now') "
        "WHERE id = ?",
        (trial_id,),
    )
    # A promoted group retargets formal routes, so waiting demand changes
    # (started jobs keep their permits untouched).
    _voidable_waiting_jobs(conn)
    released = _release_jobs(conn, actor)
    _audit(
        conn,
        "trial.promote",
        actor,
        {
            "trial_id": trial_id,
            "delegation_id": delegation["id"],
            "paths": [e["path"] for e in entries],
            "config_version": version,
            "released_jobs": [p["job_id"] for p in released],
        },
    )
    return {
        **_trial_dict(conn, _get_trial(conn, trial_id)),
        "config_version": version,
    }


def issue_credential(conn: sqlite3.Connection, trial_id: int) -> dict:
    """Visitor-facing: claim a session credential from an active trial.

    One issuance picks the formal or the candidate side for the *whole*
    session (ratio 0 always formal, 100 always candidate) and snapshots that
    side's current targets; the credential gets the trial's fixed validity
    counted from the server clock.
    """
    trial = _get_trial(conn, trial_id)
    if trial["status"] != "active":
        raise ServiceError(
            409, "trial_not_active",
            f"trial is {trial['status']}; it no longer issues credentials",
        )
    delegation = get_delegation(conn, trial["delegation_id"])
    entries = _trial_entries(conn, trial_id)

    formal_targets: dict[str, str] = {}
    dead: list[str] = []
    for e in entries:
        route = conn.execute(
            "SELECT status, backend_id FROM routes WHERE id = ?", (e["route_id"],)
        ).fetchone()
        if delegation["status"] != "active" or route is None or route["status"] != "active":
            dead.append(e["path"])
        else:
            formal_targets[e["path"]] = route["backend_id"]
    if dead:
        _end_active_trials(
            conn, delegation_id=delegation["id"],
            cause="route_offline", actor=_VISITOR,
        )
        raise ServiceError(
            409, "trial_not_active",
            "an original route went offline; the trial has ended and no "
            "longer issues credentials",
            extra={"paths": sorted(dead)},
        )

    # At issuance every target on both sides must be neither drained nor
    # decommissioned.
    for e in entries:
        _assert_trial_target_usable(
            conn, formal_targets[e["path"]], "a session target (formal side)"
        )
        _assert_trial_target_usable(
            conn, e["candidate_backend"], "a session target (candidate side)"
        )

    side = "candidate" if secrets.randbelow(100) < trial["ratio"] else "formal"
    targets = {
        e["path"]: e["candidate_backend"] if side == "candidate"
        else formal_targets[e["path"]]
        for e in entries
    }
    token = secrets.token_urlsafe(32)
    cur = conn.execute(
        "INSERT INTO credentials "
        "(token, trial_id, delegation_id, side, targets, issued_at, expires_at) "
        "VALUES (?, ?, ?, ?, ?, datetime('now'), datetime('now', ?))",
        (
            token,
            trial_id,
            delegation["id"],
            side,
            json.dumps(targets, sort_keys=True),
            f"+{trial['credential_ttl_seconds']} seconds",
        ),
    )
    _audit(
        conn, "credential.issue", _VISITOR,
        {"credential_id": cur.lastrowid, "trial_id": trial_id, "side": side},
    )
    row = conn.execute(
        "SELECT * FROM credentials WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return {
        "token": token,
        "credential_id": row["id"],
        "trial_id": trial_id,
        "side": side,
        "targets": targets,
        "issued_at": row["issued_at"],
        "expires_at": row["expires_at"],
    }


def credential_detail(conn: sqlite3.Connection, token: str) -> dict:
    cred = conn.execute(
        "SELECT * FROM credentials WHERE token = ?", (token,)
    ).fetchone()
    if cred is None:
        raise ServiceError(
            404, "credential_not_found", "unknown credential token"
        )
    targets = json.loads(cred["targets"])
    now = conn.execute("SELECT datetime('now') AS now").fetchone()["now"]
    live_rows = {
        r["path"]: r["route_status"]
        for r in conn.execute(
            "SELECT tp.path, r.status AS route_status FROM trial_paths tp "
            "JOIN routes r ON r.id = tp.route_id WHERE tp.trial_id = ?",
            (cred["trial_id"],),
        ).fetchall()
    }
    effective = {
        path: backend
        for path, backend in sorted(targets.items())
        if live_rows.get(path) == "active"
    }
    return {
        "credential_id": cred["id"],
        "trial_id": cred["trial_id"],
        "delegation_id": cred["delegation_id"],
        "side": cred["side"],
        "issued_at": cred["issued_at"],
        "expires_at": cred["expires_at"],
        "expired": not cred["expires_at"] > now,
        "targets": targets,
        "effective_paths": effective,
        "lost_paths": sorted(set(targets) - set(effective)),
    }


def _credential_blocking_paths(conn: sqlite3.Connection, backend_id: str) -> list[str]:
    """Paths that issued, unexpired credentials can still resolve to
    *backend_id*.

    A credential resolves a path only while the original route row stays
    active, so only those paths block decommissioning.  Only paths are
    reported — never the credentials themselves — and a trial without such
    credentials does not block anything.
    """
    rows = conn.execute(
        "SELECT c.targets, tp.path FROM credentials c "
        "JOIN trial_paths tp ON tp.trial_id = c.trial_id "
        "JOIN routes r ON r.id = tp.route_id "
        "WHERE c.expires_at > datetime('now') AND r.status = 'active'"
    ).fetchall()
    paths: set[str] = set()
    for row in rows:
        targets = json.loads(row["targets"])
        if targets.get(row["path"]) == backend_id:
            paths.add(row["path"])
    return sorted(paths)
