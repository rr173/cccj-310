"""FastAPI wiring: request models, actor authentication and endpoints.

Authentication is deliberately header-based and local-only:

* ``X-Actor-Team-Id: <team id>`` acts as team *<id>*,
* omitting the header acts as the site administrator.

There is no proxying: ``backend_id`` is an opaque label that this service
only stores and returns when a path is resolved.
"""
from __future__ import annotations

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import services
from .database import connect, init_db, read_tx, write_tx
from .services import Actor, ServiceError

app = FastAPI(
    title="Path Delegation & Route Management Service",
    version="1.3.0",
    description="Segment-aware path delegation tree with exact routes, "
    "non-disruptive handovers, versioned incremental config distribution "
    "to edge replicas, safe backend decommissioning, origin-only "
    "cross-path gray trials with session credentials, and an export-job "
    "slot queue that issues start permits only (SQLite).",
)


@app.on_event("startup")
def _startup() -> None:
    init_db()


@app.exception_handler(ServiceError)
async def service_error_handler(_: Request, exc: ServiceError) -> JSONResponse:
    payload = {"error": exc.code, "message": exc.message}
    if exc.extra:
        payload.update(exc.extra)
    return JSONResponse(status_code=exc.status_code, content=payload)


# ----- auth --------------------------------------------------------------

def actor_dependency(
    x_actor_team_id: int | None = Header(default=None, alias="X-Actor-Team-Id"),
) -> Actor:
    if x_actor_team_id is None:
        return Actor(team_id=None, is_admin=True, label="admin")
    with connect() as conn:
        team = services.get_team(conn, x_actor_team_id)
    return Actor(
        team_id=team["id"],
        is_admin=False,
        label=f"team:{team['id']}({team['name']})",
    )


# ----- request models ----------------------------------------------------

class TeamIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = ""


class DelegationIn(BaseModel):
    prefix: str = Field(min_length=1, examples=["/shop"])
    team_id: int


class RouteIn(BaseModel):
    path: str = Field(min_length=1, examples=["/shop/cart"])
    backend_id: str = Field(min_length=1, max_length=200)


class TransferIn(BaseModel):
    delegation_id: int
    to_team_id: int
    note: str = ""


class ReplicaIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    prefix: str = Field(min_length=1, examples=["/shop"])


class AckIn(BaseModel):
    version: int = Field(ge=0)


class BackendIn(BaseModel):
    backend_id: str = Field(min_length=1, max_length=200)


class TrialEntryIn(BaseModel):
    path: str = Field(min_length=1, examples=["/shop/cart"])
    candidate_backend: str = Field(min_length=1, max_length=200)


class TrialIn(BaseModel):
    delegation_id: int
    entries: list[TrialEntryIn] = Field(min_length=1, max_length=100)
    ratio: int = Field(ge=0, le=100)
    credential_ttl_seconds: int = Field(default=3600, gt=0, le=30 * 24 * 3600)


class RatioIn(BaseModel):
    ratio: int = Field(ge=0, le=100)


class CapacityIn(BaseModel):
    backend_id: str | None = Field(default=None, min_length=1, max_length=200)
    slots: int | None = Field(default=None, ge=0, examples=[4])
    total_slots: int | None = Field(default=None, ge=0)
    capacity: int | None = Field(default=None, ge=0)


class JobPathIn(BaseModel):
    path: str = Field(min_length=1, examples=["/shop/cart"])
    slots: int | None = Field(default=None, examples=[2])
    count: int | None = None
    permits: int | None = None


class JobIn(BaseModel):
    ticket: str | None = Field(default=None, min_length=1, max_length=200,
                               examples=["export-1001"])
    ticket_id: str | None = Field(default=None, min_length=1, max_length=200)
    paths: list[JobPathIn] | None = Field(default=None, max_length=200)
    requirements: list[JobPathIn] | None = Field(default=None, max_length=200)
    entries: list[JobPathIn] | None = Field(default=None, max_length=200)


# ----- health ------------------------------------------------------------

@app.get("/health", tags=["system"])
def health() -> dict:
    return {"status": "ok"}


# ----- teams -------------------------------------------------------------

@app.post("/teams", status_code=201, tags=["teams"])
def create_team(body: TeamIn, actor: Actor = Depends(actor_dependency)) -> dict:
    with write_tx() as conn:
        return services.create_team(conn, actor, body.name, body.description)


@app.get("/teams", tags=["teams"])
def list_teams() -> list[dict]:
    with connect() as conn:
        return services.list_teams(conn)


@app.get("/teams/{team_id}/scope", tags=["teams"])
def team_scope(team_id: int) -> dict:
    with connect() as conn:
        return services.team_scope(conn, team_id)


# ----- delegations -------------------------------------------------------

@app.post("/delegations", status_code=201, tags=["delegations"])
def create_delegation(
    body: DelegationIn, actor: Actor = Depends(actor_dependency)
) -> dict:
    with write_tx() as conn:
        return services.create_delegation(conn, actor, body.prefix, body.team_id)


@app.get("/delegations", tags=["delegations"])
def list_delegations(
    team_id: int | None = None, status: str | None = None
) -> list[dict]:
    with connect() as conn:
        return services.list_delegations(conn, team_id=team_id, status=status)


@app.delete("/delegations/{delegation_id}", tags=["delegations"])
def revoke_delegation(
    delegation_id: int, actor: Actor = Depends(actor_dependency)
) -> dict:
    with write_tx() as conn:
        return services.revoke_delegation(conn, actor, delegation_id)


# ----- routes ------------------------------------------------------------

@app.post("/routes", status_code=201, tags=["routes"])
def publish_route(body: RouteIn, actor: Actor = Depends(actor_dependency)) -> dict:
    with write_tx() as conn:
        return services.publish_route(conn, actor, body.path, body.backend_id)


@app.delete("/routes", tags=["routes"])
def offline_route(
    path: str, actor: Actor = Depends(actor_dependency)
) -> dict:
    with write_tx() as conn:
        return services.offline_route(conn, actor, path)


@app.get("/routes", tags=["routes"])
def list_routes(
    delegation_id: int | None = None, status: str | None = None
) -> list[dict]:
    with connect() as conn:
        return services.list_routes(
            conn, delegation_id=delegation_id, status=status
        )


# ----- resolution --------------------------------------------------------

@app.get("/resolve", tags=["resolution"])
def resolve(path: str, credential: str | None = None) -> dict:
    """Resolve a path, optionally with a session credential.

    Without a credential the formal route set is used.  A presented
    credential never falls back to plain resolution: invalid, expired,
    non-covering or route-lost credentials yield their own statuses.
    """
    with read_tx() as conn:
        return services.resolve(conn, path, credential)


# ----- handovers ---------------------------------------------------------

@app.post("/transfers", status_code=201, tags=["transfers"])
def propose_transfer(
    body: TransferIn, actor: Actor = Depends(actor_dependency)
) -> dict:
    with write_tx() as conn:
        return services.propose_transfer(
            conn, actor, body.delegation_id, body.to_team_id, body.note
        )


@app.get("/transfers", tags=["transfers"])
def list_transfers(
    delegation_id: int | None = None, status: str | None = None
) -> list[dict]:
    with connect() as conn:
        return services.list_proposals(
            conn, delegation_id=delegation_id, status=status
        )


@app.post("/transfers/{proposal_id}/confirm", tags=["transfers"])
def confirm_transfer(
    proposal_id: int, actor: Actor = Depends(actor_dependency)
) -> dict:
    with write_tx() as conn:
        return services.confirm_transfer(conn, actor, proposal_id)


@app.post("/transfers/{proposal_id}/cancel", tags=["transfers"])
def cancel_transfer(
    proposal_id: int, actor: Actor = Depends(actor_dependency)
) -> dict:
    with write_tx() as conn:
        return services.cancel_transfer(conn, actor, proposal_id)


# ----- audit -------------------------------------------------------------

@app.get("/audit", tags=["audit"])
def audit_trail(action: str | None = None, limit: int = 100) -> list[dict]:
    with connect() as conn:
        return services.audit_trail(conn, action=action, limit=limit)


# ----- replicas: registration, incremental distribution, acks -------------

@app.post("/replicas", status_code=201, tags=["replicas"])
def register_replica(
    body: ReplicaIn, actor: Actor = Depends(actor_dependency)
) -> dict:
    with write_tx() as conn:
        return services.register_replica(conn, actor, body.name, body.prefix)


@app.get("/replicas", tags=["replicas"])
def list_replicas() -> list[dict]:
    with read_tx() as conn:
        return services.list_replicas(conn)


@app.get("/replicas/{replica_id}", tags=["replicas"])
def replica_detail(replica_id: int) -> dict:
    with read_tx() as conn:
        return services.replica_detail(conn, replica_id)


@app.get("/replicas/{replica_id}/patch", tags=["replicas"])
def pull_patch(replica_id: int, base_version: int) -> dict:
    """Delta between *base_version* (0 = empty config) and the latest version.

    Pulling is not acknowledging: it never moves the replica's cursor and
    never waits for previous acks.  The response carries ``replica_id`` so
    a recipient can detect a misdelivered patch.
    """
    with read_tx() as conn:
        return services.pull_patch(conn, replica_id, base_version)


@app.post("/replicas/{replica_id}/ack", tags=["replicas"])
def ack_replica(replica_id: int, body: AckIn) -> dict:
    with write_tx() as conn:
        return services.ack_replica(conn, replica_id, body.version)


@app.post("/replicas/{replica_id}/reset", tags=["replicas"])
def reset_replica(replica_id: int, actor: Actor = Depends(actor_dependency)) -> dict:
    with write_tx() as conn:
        return services.reset_replica(conn, actor, replica_id)


# ----- backends: drain and safe decommission ------------------------------

@app.post("/backends/drain", tags=["backends"])
def drain_backend(body: BackendIn, actor: Actor = Depends(actor_dependency)) -> dict:
    with write_tx() as conn:
        return services.drain_backend(conn, actor, body.backend_id)


@app.post("/backends/decommission", tags=["backends"])
def decommission_backend(
    body: BackendIn, actor: Actor = Depends(actor_dependency)
) -> dict:
    with write_tx() as conn:
        return services.decommission_backend(conn, actor, body.backend_id)


@app.get("/backends", tags=["backends"])
def list_backends() -> list[dict]:
    with read_tx() as conn:
        return services.list_backends(conn)


@app.get("/backends/status", tags=["backends"])
def backend_status(backend_id: str) -> dict:
    with read_tx() as conn:
        return services.backend_status(conn, backend_id)


# ----- export jobs: queue submission, permits and capacity ----------------

@app.post("/jobs", status_code=201, tags=["jobs"])
def submit_job(body: JobIn, actor: Actor = Depends(actor_dependency)) -> dict:
    """Submit (or idempotently retry) one team ticket for export-job slots.

    The router only issues start permits; it never runs the job nor calls a
    backend.  A ticket is unique within its team: the same ticket with the
    same content is an idempotent retry, different content is rejected.
    """
    ticket = body.ticket if body.ticket is not None else body.ticket_id
    if not ticket:
        raise ServiceError(422, "invalid_ticket", "ticket is required")
    raw_paths = body.paths or body.requirements or body.entries or []
    requirements = []
    for p in raw_paths:
        slots = p.slots if p.slots is not None else (
            p.count if p.count is not None else p.permits)
        if slots is None:
            raise ServiceError(
                422, "invalid_slots", f"slots for {p.path} is required")
        requirements.append((p.path, slots))
    with write_tx() as conn:
        job = services.submit_job(conn, actor, ticket, requirements)
    return job


@app.get("/jobs", tags=["jobs"])
def list_jobs(
    team_id: int | None = None,
    status: str | None = None,
    actor: Actor = Depends(actor_dependency),
) -> list[dict]:
    """A team lists its own tickets; the admin sees every team's tickets
    (optionally filtered by ``team_id`` and ``status``)."""
    with read_tx() as conn:
        return services.list_jobs(conn, actor, team_id=team_id, status=status)


@app.get("/jobs/{job_id}", tags=["jobs"])
def job_detail(job_id: int, actor: Actor = Depends(actor_dependency)) -> dict:
    with read_tx() as conn:
        return services.job_detail(conn, actor, job_id)


@app.post("/jobs/{job_id}/withdraw", tags=["jobs"])
@app.post("/jobs/{job_id}/cancel", tags=["jobs"])
def withdraw_job(job_id: int, actor: Actor = Depends(actor_dependency)) -> dict:
    """Withdraw a not-yet-started ticket (started jobs must be finished)."""
    with write_tx() as conn:
        return services.withdraw_job(conn, actor, job_id)


@app.post("/jobs/{job_id}/finish", tags=["jobs"])
@app.post("/jobs/{job_id}/complete", tags=["jobs"])
def finish_job(job_id: int, actor: Actor = Depends(actor_dependency)) -> dict:
    """Confirm a started job is over and return its slots exactly once."""
    with write_tx() as conn:
        return services.finish_job(conn, actor, job_id)


@app.get("/jobs/{job_id}/permit", tags=["jobs"])
def job_permit(job_id: int, actor: Actor = Depends(actor_dependency)) -> dict:
    """The fixed permit (paths, backends, slots) of a started job."""
    with read_tx() as conn:
        job = services.job_detail(conn, actor, job_id)
    if job["permit"] is None:
        raise ServiceError(
            409, "job_not_started", "job has no start permit (yet)")
    return job["permit"]


@app.get("/teams/{team_id}/jobs", tags=["jobs"])
def team_jobs(
    team_id: int,
    status: str | None = None,
    actor: Actor = Depends(actor_dependency),
) -> list[dict]:
    """The given team's tickets (the admin, or the team itself)."""
    if not actor.is_admin and actor.team_id != team_id:
        raise ServiceError(404, "team_not_found", f"team {team_id} does not exist")
    with read_tx() as conn:
        return services.list_jobs(conn, actor, team_id=team_id, status=status)


@app.put("/backends/{backend_id}/capacity", tags=["jobs"])
@app.post("/backends/{backend_id}/capacity", tags=["jobs"])
@app.post("/backends/capacity", tags=["jobs"])
@app.put("/capacity", tags=["jobs"])
@app.post("/capacity", tags=["jobs"])
@app.put("/capacities/{backend_id}", tags=["jobs"])
@app.post("/capacities/{backend_id}", tags=["jobs"])
def set_backend_capacity(
    backend_id: str | None = None,
    body: CapacityIn | None = None,
    actor: Actor = Depends(actor_dependency),
) -> dict:
    """Set a backend's processing-slot total (admin only).

    The total can never drop below the slots already held by started,
    unfinished jobs.  A backend without a registered total issues no
    permits at all.
    """
    if body is None:
        raise ServiceError(422, "invalid_capacity", "request body is required")
    target = body.backend_id if backend_id is None else backend_id
    if not target:
        raise ServiceError(422, "invalid_backend", "backend_id is required")
    slots = body.slots
    if slots is None:
        slots = body.total_slots if body.total_slots is not None else body.capacity
    if slots is None:
        raise ServiceError(422, "invalid_capacity", "slots is required")
    with write_tx() as conn:
        return services.set_backend_capacity(conn, actor, target, slots)


@app.get("/backends/capacity", tags=["jobs"])
@app.get("/capacities", tags=["jobs"])
def list_backend_capacities() -> list[dict]:
    with read_tx() as conn:
        return services.list_backend_capacities(conn)


@app.get("/backends/{backend_id}/capacity", tags=["jobs"])
@app.get("/capacities/{backend_id}", tags=["jobs"])
def backend_capacity_detail(backend_id: str) -> dict:
    with read_tx() as conn:
        return services.backend_capacity_detail(conn, backend_id)


# ----- trials: cross-path gray release (origin-only) ----------------------

@app.post("/trials", status_code=201, tags=["trials"])
def create_trial(body: TrialIn, actor: Actor = Depends(actor_dependency)) -> dict:
    """Start a gray trial over a group of the delegation's direct active
    exact routes.  Trials are origin-only: edges keep receiving formal
    routes only."""
    with write_tx() as conn:
        return services.create_trial(
            conn,
            actor,
            body.delegation_id,
            [(e.path, e.candidate_backend) for e in body.entries],
            body.ratio,
            body.credential_ttl_seconds,
        )


@app.get("/trials", tags=["trials"])
def list_trials(
    delegation_id: int | None = None, status: str | None = None
) -> list[dict]:
    with read_tx() as conn:
        return services.list_trials(conn, delegation_id=delegation_id, status=status)


@app.get("/trials/{trial_id}", tags=["trials"])
def trial_detail(trial_id: int) -> dict:
    with read_tx() as conn:
        return services.trial_detail(conn, trial_id)


@app.post("/trials/{trial_id}/ratio", tags=["trials"])
def set_trial_ratio(
    trial_id: int, body: RatioIn, actor: Actor = Depends(actor_dependency)
) -> dict:
    """Adjust the gray ratio for new sessions (issued credentials keep
    their side, targets and validity)."""
    with write_tx() as conn:
        return services.set_trial_ratio(conn, actor, trial_id, body.ratio)


@app.post("/trials/{trial_id}/stop", tags=["trials"])
def stop_trial(trial_id: int, actor: Actor = Depends(actor_dependency)) -> dict:
    """Stop the trial: ends new issuance only; formal routes are untouched."""
    with write_tx() as conn:
        return services.stop_trial(conn, actor, trial_id)


@app.post("/trials/{trial_id}/promote", tags=["trials"])
def promote_trial(trial_id: int, actor: Actor = Depends(actor_dependency)) -> dict:
    """Promote the whole group's candidates to the formal routes as one
    complete config change (one version, in-place retarget)."""
    with write_tx() as conn:
        return services.promote_trial(conn, actor, trial_id)


@app.post("/trials/{trial_id}/credentials", status_code=201, tags=["trials"])
def issue_credential(trial_id: int) -> dict:
    """Visitor-facing: claim a session credential from an active trial.

    No team identity is required.  One issuance picks the formal or the
    candidate side for the whole session according to the current ratio
    and snapshots that side's targets with the trial's fixed validity.
    """
    with write_tx() as conn:
        return services.issue_credential(conn, trial_id)


@app.get("/credentials/{token}", tags=["trials"])
def credential_detail(token: str) -> dict:
    """Inspect a credential: side, fixed expiry, snapshot targets, and which
    paths are still effective vs permanently lost."""
    with read_tx() as conn:
        return services.credential_detail(conn, token)
