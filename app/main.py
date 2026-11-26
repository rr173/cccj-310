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
    version="1.1.0",
    description="Segment-aware path delegation tree with exact routes, "
    "non-disruptive handovers, versioned incremental config distribution "
    "to edge replicas and safe backend decommissioning (SQLite).",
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
def resolve(path: str) -> dict:
    with connect() as conn:
        return services.resolve(conn, path)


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
