"""Live-server smoke test for a full multi-team lifecycle.

Usage: python3 smoke_live.py http://127.0.0.1:8077
"""
import sys

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8077"
ADMIN = {}
failures = []


def check(label, cond, detail=""):
    print(("PASS" if cond else "FAIL"), "-", label, detail)
    if not cond:
        failures.append(label)


class ReplicaClient:
    """Minimal edge-replica simulator.

    Pulls the patch based on its *local* version, applies it whole only
    because the base matches, "persists" it, and only then acknowledges.
    """

    def __init__(self, client, replica_id):
        self.c = client
        self.rid = replica_id
        self.local_version = 0      # starts from the empty config
        self.config = {}

    def sync(self):
        r = self.c.get(f"/replicas/{self.rid}/patch",
                       params={"base_version": self.local_version})
        assert r.status_code == 200, r.text
        p = r.json()
        assert p["replica_id"] == self.rid, "misdelivered patch: discard"
        assert p["base_version"] == self.local_version, "base mismatch: discard"
        for ch in p["changes"]:
            if ch["op"] == "delete":
                self.config.pop(ch["path"], None)
            else:
                self.config[ch["path"]] = ch["backend_id"]
        self.local_version = p["target_version"]
        # ... config persisted durably ... then report the ack
        r = self.c.post(f"/replicas/{self.rid}/ack",
                        json={"version": self.local_version})
        assert r.status_code == 200, r.text
        return p


def main() -> int:
    c = httpx.Client(base_url=BASE, timeout=10)

    # teams
    shop = c.post("/teams", json={"name": "shop"}).json()["id"]
    pay = c.post("/teams", json={"name": "payments"}).json()["id"]
    plat = c.post("/teams", json={"name": "platform"}).json()["id"]
    H_SHOP = {"X-Actor-Team-Id": str(shop)}
    H_PAY = {"X-Actor-Team-Id": str(pay)}
    H_PLAT = {"X-Actor-Team-Id": str(plat)}

    # top-level delegation /shop
    r = c.post("/delegations", json={"prefix": "/shop", "team_id": shop})
    check("admin delegates /shop to shop", r.status_code == 201, r.text)
    d_shop = r.json()["id"]

    # segment boundary
    r = c.post("/delegations", json={"prefix": "/shopping", "team_id": plat})
    check("/shopping coexists with /shop", r.status_code == 201, r.text)

    # routes
    r = c.post("/routes", headers=H_SHOP,
               json={"path": "/shop/home", "backend_id": "be-shop-home"})
    check("shop publishes exact route", r.status_code == 201, r.text)
    r = c.post("/routes", headers=H_PAY,
               json={"path": "/shop/pay", "backend_id": "be-pay"})
    check("payments cannot write in /shop", r.status_code == 403, r.text)

    # sub-delegation blocked while an active route sits inside the new space
    r = c.post("/routes", headers=H_SHOP,
               json={"path": "/shop/pay", "backend_id": "be-shop-pay"})
    check("shop pre-publishes /shop/pay", r.status_code == 201, r.text)
    r = c.post("/delegations", headers=H_SHOP,
               json={"prefix": "/shop/pay", "team_id": pay})
    check("sub-delegation rejected, route inside not offlined",
          r.status_code == 409 and r.json()["error"] == "routes_must_be_offline",
          r.text)
    r = c.request("DELETE", "/routes", params={"path": "/shop/pay"}, headers=H_SHOP)
    check("shop offlines /shop/pay", r.status_code == 200, r.text)
    r = c.post("/delegations", headers=H_SHOP,
               json={"prefix": "/shop/pay", "team_id": pay})
    check("sub-delegation /shop/pay to payments", r.status_code == 201, r.text)
    d_pay = r.json()["id"]
    r = c.post("/routes", headers=H_PAY,
               json={"path": "/shop/pay/checkout", "backend_id": "be-checkout"})
    check("payments publishes in its own space", r.status_code == 201, r.text)

    # resolution: exact only, no fallback
    check("resolve /shop/home", c.get("/resolve", params={"path": "/shop/home"}).json()
          ["backend_id"] == "be-shop-home")
    check("resolve /shop/pay/checkout", c.get("/resolve",
          params={"path": "/shop/pay/checkout"}).json()["backend_id"] == "be-checkout")
    check("unconfigured has no parent fallback",
          c.get("/resolve", params={"path": "/shop/pay"}).json()["status"] == "unconfigured")
    check("/shopping not covered by /shop",
          c.get("/resolve", params={"path": "/shopping/x"}).json()["status"]
          == "unconfigured")

    # nested sub-delegation
    r = c.post("/delegations", headers=H_PAY,
               json={"prefix": "/shop/pay/intl", "team_id": plat})
    check("payments sub-delegates /shop/pay/intl", r.status_code == 201, r.text)
    r = c.post("/routes", headers=H_PLAT,
               json={"path": "/shop/pay/intl/eu", "backend_id": "be-eu"})
    check("platform publishes nested route", r.status_code == 201, r.text)

    # handover /shop: shop -> platform, with manifest
    r = c.post("/transfers",
               json={"delegation_id": d_shop, "to_team_id": plat, "note": "reorg"})
    check("admin proposes handover", r.status_code == 201, r.text)
    pid = r.json()["id"]
    import json
    check("manifest lists direct child /shop/pay",
          {x["prefix"] for x in json.loads(r.json()["children_snapshot"])}
          == {"/shop/pay"})
    r = c.post(f"/transfers/{pid}/confirm", headers=H_PLAT)
    check("successor confirms handover", r.status_code == 200, r.text)

    # uninterrupted visitors, preserved descendants, switched write rights
    check("visitor traffic uninterrupted",
          c.get("/resolve", params={"path": "/shop/home"}).json()["backend_id"]
          == "be-shop-home")
    check("descendant route untouched",
          c.get("/resolve", params={"path": "/shop/pay/intl/eu"}).json()
          ["backend_id"] == "be-eu")
    r = c.post("/routes", headers=H_SHOP,
               json={"path": "/shop/new", "backend_id": "x"})
    check("old team lost write rights", r.status_code == 403)
    r = c.post("/routes", headers=H_PLAT,
               json={"path": "/shop/new", "backend_id": "be-new"})
    check("new team has write rights", r.status_code == 201, r.text)
    pay_del = [d for d in c.get("/delegations").json()
               if d["prefix"] == "/shop/pay"][0]
    check("payments kept its sub-delegation",
          pay_del["team_id"] == pay and pay_del["status"] == "active")

    # stale proposal: propose then change a route
    r = c.post("/transfers",
               json={"delegation_id": d_pay, "to_team_id": plat})
    check("propose payments handover", r.status_code == 201, r.text)
    pid2 = r.json()["id"]
    c.request("DELETE", "/routes",
              params={"path": "/shop/pay/checkout"}, headers=H_PAY)
    r = c.post(f"/transfers/{pid2}/confirm", headers=H_PLAT)
    check("stale proposal rejected", r.status_code == 409, r.text)

    # revoke /shop/pay: whole subtree down, no resurrection on re-delegation
    r = c.delete(f"/delegations/{d_pay}")
    check("admin revokes payments subtree", r.status_code == 200, r.text)
    offlined = {x["path"] for x in r.json()["offlined_routes"]}
    check("subtree routes offlined immediately",
          offlined == {"/shop/pay/intl/eu"}, str(offlined))
    check("revoked path unconfigured",
          c.get("/resolve", params={"path": "/shop/pay/intl/eu"}).json()
          ["status"] == "unconfigured")
    r = c.post("/delegations", headers=H_PLAT,
               json={"prefix": "/shop/pay", "team_id": pay})
    check("re-delegation allowed", r.status_code == 201, r.text)
    check("old routes not resurrected",
          c.get("/resolve", params={"path": "/shop/pay/intl/eu"}).json()
          ["status"] == "unconfigured")

    # ---- incremental distribution & safe backend decommission ----
    r = c.post("/replicas", json={"name": "edge-1", "prefix": "/shop"})
    check("admin registers replica edge-1", r.status_code == 201, r.text)
    rid = r.json()["id"]
    replica = ReplicaClient(c, rid)
    p = replica.sync()
    check("first pull starts from the empty version",
          p["base_version"] == 0 and all(ch["op"] == "add" for ch in p["changes"]),
          str(p["changes"]))
    check("replica converged to the origin state",
          replica.config == {"/shop/home": "be-shop-home",
                             "/shop/new": "be-new"}, str(replica.config))

    r = c.post("/routes", headers=H_PLAT,
               json={"path": "/shop/promo", "backend_id": "be-promo"})
    check("platform publishes /shop/promo", r.status_code == 201, r.text)
    p = replica.sync()
    check("incremental add delivered",
          p["changes"] == [{"op": "add", "path": "/shop/promo",
                            "backend_id": "be-promo"}], str(p["changes"]))
    c.request("DELETE", "/routes", params={"path": "/shop/promo"}, headers=H_PLAT)
    p = replica.sync()
    check("offline delivered as delete",
          p["changes"] == [{"op": "delete", "path": "/shop/promo"}],
          str(p["changes"]))
    r = c.get(f"/replicas/{rid}/patch",
              params={"base_version": replica.local_version - 1})
    check("pull behind the acked position refused",
          r.status_code == 409 and r.json()["error"] == "base_version_stale",
          r.text)

    # drain be-shop-home: existing route keeps resolving, new ones refused
    r = c.post("/backends/drain", json={"backend_id": "be-shop-home"})
    check("admin drains backend", r.status_code == 200
          and r.json()["status"] == "draining", r.text)
    check("existing route not interrupted",
          c.get("/resolve", params={"path": "/shop/home"}).json()["backend_id"]
          == "be-shop-home")
    r = c.post("/routes", headers=H_PLAT,
               json={"path": "/shop/home2", "backend_id": "be-shop-home"})
    check("no new routes to a draining backend",
          r.status_code == 409 and r.json()["error"] == "backend_draining", r.text)
    r = c.post("/backends/decommission", json={"backend_id": "be-shop-home"})
    check("decommission blocked by the active route",
          r.status_code == 409
          and [x["path"] for x in r.json()["blocking_routes"]] == ["/shop/home"],
          r.text)
    c.request("DELETE", "/routes", params={"path": "/shop/home"}, headers=H_PLAT)
    r = c.post("/backends/decommission", json={"backend_id": "be-shop-home"})
    check("decommission blocked until the replica catches up",
          r.status_code == 409
          and any(b["replica_id"] == rid for b in r.json()["blocking_replicas"]),
          r.text)
    check("not marked decommissioned early",
          c.get("/backends/status", params={"backend_id": "be-shop-home"})
          .json()["status"] == "draining")
    replica.sync()  # installs the delete, then acks
    r = c.post("/backends/decommission", json={"backend_id": "be-shop-home"})
    check("decommission completes once replicas caught up",
          r.status_code == 200 and r.json()["status"] == "decommissioned", r.text)
    r = c.post("/routes", headers=H_PLAT,
               json={"path": "/shop/home", "backend_id": "be-shop-home"})
    check("decommissioned backend can never be republished",
          r.status_code == 409 and r.json()["error"] == "backend_decommissioned",
          r.text)

    # ---- cross-path gray release (origin-only trials) ----
    r = c.post("/routes", headers=H_PLAT,
               json={"path": "/shop/cart", "backend_id": "cart-v1"})
    check("platform publishes /shop/cart", r.status_code == 201, r.text)
    r = c.post("/routes", headers=H_PLAT,
               json={"path": "/shop/checkout", "backend_id": "checkout-v1"})
    check("platform publishes /shop/checkout", r.status_code == 201, r.text)
    replica.sync()  # edge installs the two formal routes

    r = c.post("/trials", headers=H_PLAT, json={
        "delegation_id": d_shop,
        "entries": [{"path": "/shop/cart", "candidate_backend": "cart-v2"},
                    {"path": "/shop/checkout", "candidate_backend": "checkout-v2"}],
        "ratio": 0, "credential_ttl_seconds": 3600})
    check("trial created over the /shop group", r.status_code == 201, r.text)
    tid = r.json()["id"]
    r = c.post("/trials", headers=H_PLAT, json={
        "delegation_id": d_shop,
        "entries": [{"path": "/shop/cart", "candidate_backend": "cart-v3"}],
        "ratio": 10, "credential_ttl_seconds": 60})
    check("second active trial on the same delegation refused",
          r.status_code == 409 and r.json()["error"] == "trial_active_exists",
          r.text)
    cred_formal = c.post(f"/trials/{tid}/credentials").json()
    check("ratio 0 issues the formal side",
          cred_formal["side"] == "formal"
          and cred_formal["targets"]["/shop/cart"] == "cart-v1",
          str(cred_formal))
    r = c.post(f"/trials/{tid}/ratio", headers=H_PLAT, json={"ratio": 100})
    check("ratio adjusted to 100", r.status_code == 200, r.text)
    cred_cand = c.post(f"/trials/{tid}/credentials").json()
    check("ratio 100 issues the candidate side",
          cred_cand["side"] == "candidate"
          and cred_cand["targets"]["/shop/checkout"] == "checkout-v2",
          str(cred_cand))
    check("credential resolves the candidate target",
          c.get("/resolve", params={"path": "/shop/cart",
                                    "credential": cred_cand["token"]}).json()
          ["backend_id"] == "cart-v2")
    check("earlier credential keeps its snapshot after the ratio change",
          c.get("/resolve", params={"path": "/shop/cart",
                                    "credential": cred_formal["token"]}).json()
          ["backend_id"] == "cart-v1")
    check("no credential -> formal route",
          c.get("/resolve", params={"path": "/shop/cart"}).json()["backend_id"]
          == "cart-v1")
    r = c.get("/resolve", params={"path": "/shop/cart", "credential": "bogus"})
    check("invalid credential does not fall back to plain resolution",
          r.json()["status"] == "credential_invalid"
          and "backend_id" not in r.json(), r.text)
    r = c.get("/resolve", params={"path": "/shop/home",
                                  "credential": cred_cand["token"]})
    check("credential not covering the path does not fall back",
          r.json()["status"] == "path_not_covered", r.text)
    p = replica.sync()
    check("trial invisible to the edge (candidates never distributed)",
          all(ch.get("backend_id") not in ("cart-v2", "checkout-v2")
              for ch in p["changes"]), str(p["changes"]))
    r = c.post(f"/trials/{tid}/promote", headers=H_PLAT)
    check("promote succeeds as one formal change",
          r.status_code == 200 and r.json()["status"] == "promoted", r.text)
    p = replica.sync()
    check("edge receives the whole group in a single version",
          p["changes"] == [
              {"op": "update", "path": "/shop/cart", "backend_id": "cart-v2"},
              {"op": "update", "path": "/shop/checkout",
               "backend_id": "checkout-v2"}], str(p["changes"]))
    check("formal credential still resolves the pre-promotion target",
          c.get("/resolve", params={"path": "/shop/cart",
                                    "credential": cred_formal["token"]}).json()
          ["backend_id"] == "cart-v1")
    r = c.post("/backends/drain", json={"backend_id": "cart-v1"})
    check("drain the old cart backend", r.status_code == 200, r.text)
    r = c.post("/backends/decommission", json={"backend_id": "cart-v1"})
    check("decommission blocked by the live credential (paths listed)",
          r.status_code == 409
          and r.json()["blocking_credential_paths"] == ["/shop/cart"], r.text)

    # ---- export-job queue and start permits ----
    job_team = c.post("/teams", json={"name": "exports"}).json()["id"]
    H_JOB = {"X-Actor-Team-Id": str(job_team)}
    r = c.post("/delegations",
               json={"prefix": "/exports", "team_id": job_team})
    check("exports team gets its own space", r.status_code == 201, r.text)
    r = c.post("/routes", headers=H_JOB,
               json={"path": "/exports/a", "backend_id": "be-job-a"})
    check("exports publishes /exports/a", r.status_code == 201, r.text)
    r = c.post("/routes", headers=H_JOB,
               json={"path": "/exports/b", "backend_id": "be-job-b"})
    check("exports publishes /exports/b", r.status_code == 201, r.text)
    # no capacity registered -> a job waits
    r = c.post("/jobs", headers=H_JOB, json={
        "ticket": "smoke-1",
        "paths": [{"path": "/exports/a", "slots": 1},
                  {"path": "/exports/b", "slots": 1}]})
    check("job waits without registered capacity",
          r.status_code == 201 and r.json()["status"] == "waiting"
          and r.json()["blocked_reason"] == "target_unavailable", r.text)
    # register a=2, b=1 -> the waiting ticket starts immediately
    for be, slots in (("be-job-a", 2), ("be-job-b", 1)):
        r = c.put(f"/backends/{be}/capacity", json={"backend_id": be,
                                                    "slots": slots})
        check(f"capacity set for {be}", r.status_code == 200, r.text)
    job = [j for j in c.get("/jobs", headers=H_JOB).json()
           if j["ticket"] == "smoke-1"][0]
    check("waiting ticket is released without a new submission",
          job["status"] == "started" and job["permit"] is not None, str(job))
    check("permit pins paths, backends and slot counts",
          sorted((p["path"], p["backend_id"], p["slots"])
                 for p in job["permit"]["paths"])
          == [("/exports/a", "be-job-a", 1), ("/exports/b", "be-job-b", 1)],
          str(job["permit"]))
    # idempotent retry does not double-occupy; changed content is refused
    r = c.post("/jobs", headers=H_JOB, json={
        "ticket": "smoke-1",
        "paths": [{"path": "/exports/a", "slots": 1},
                  {"path": "/exports/b", "slots": 1}]})
    check("same ticket + same content is an idempotent retry",
          r.status_code == 201 and r.json()["id"] == job["id"]
          and r.json().get("deduplicated") is True, r.text)
    r = c.post("/jobs", headers=H_JOB, json={
        "ticket": "smoke-1", "paths": [{"path": "/exports/a", "slots": 3}]})
    check("same ticket + changed content is rejected",
          r.status_code == 409 and r.json()["error"] == "ticket_conflict", r.text)
    # capacity may drop to the held slots but never below them
    r = c.put("/backends/be-job-a/capacity", json={"backend_id": "be-job-a",
                                                   "slots": 1})
    check("capacity may drop to exactly the held slots",
          r.status_code == 200 and r.json()["slots"] == 1, r.text)
    r = c.put("/backends/be-job-a/capacity", json={"backend_id": "be-job-a",
                                                   "slots": 0})
    check("capacity below held slots is refused",
          r.status_code == 409 and r.json()["error"] == "capacity_below_usage",
          r.text)
    # a second ticket waits on b, then starts the moment smoke-1 finishes
    r = c.post("/jobs", headers=H_JOB, json={
        "ticket": "smoke-2", "paths": [{"path": "/exports/b", "slots": 1}]})
    check("second ticket waits for the held slot",
          r.status_code == 201 and r.json()["status"] == "waiting"
          and r.json()["blocked_reason"] == "waiting_for_slots", r.text)
    r = c.post(f"/jobs/{job['id']}/finish", headers=H_JOB)
    check("started ticket can be finished", r.status_code == 200
          and r.json()["status"] == "finished", r.text)
    r = c.post(f"/jobs/{job['id']}/finish", headers=H_JOB)
    check("repeated finish never returns slots twice", r.status_code == 200
          and c.get("/backends/be-job-b/capacity").json()["slots_in_use"] == 1,
          r.text)
    job2 = [j for j in c.get("/jobs", headers=H_JOB).json()
            if j["ticket"] == "smoke-2"][0]
    check("finishing releases the next waiter immediately",
          job2["status"] == "started", str(job2))
    # draining b issues no new permit and never blocks decommission, while
    # the started job on b does block it and is named.
    c.post("/backends/drain", json={"backend_id": "be-job-b"})
    r = c.post("/jobs", headers=H_JOB, json={
        "ticket": "smoke-3", "paths": [{"path": "/exports/b", "slots": 1}]})
    check("drained backend gets no start permit",
          r.status_code == 201 and r.json()["status"] == "waiting"
          and r.json()["blocked_reason"] == "target_unavailable", r.text)
    r = c.post("/backends/decommission", json={"backend_id": "be-job-b"})
    check("started job blocks decommission and is named",
          r.status_code == 409
          and [b["ticket"] for b in r.json()["blocking_jobs"]] == ["smoke-2"],
          r.text)
    r = c.post(f"/jobs/{job2['id']}/finish", headers=H_JOB)
    check("finishing the last started job frees it",
          r.status_code == 200, r.text)
    st = c.get("/backends/status", params={"backend_id": "be-job-b"}).json()
    check("waiting jobs never block decommission",
          st["blocking_jobs"] == [], str(st))

    # inspection endpoints
    scope = c.get(f"/teams/{plat}/scope").json()
    check("scope endpoint shows platform prefixes",
          set(scope["active_prefixes"]) >= {"/shop", "/shopping"}, str(scope))
    actions = {row["action"] for row in c.get("/audit", params={"limit": 100}).json()}
    check("audit trail covers all mutation types",
          {"team.create", "delegation.create", "delegation.revoke",
           "route.publish", "route.offline", "transfer.propose",
           "transfer.confirm", "replica.register", "replica.ack",
           "backend.drain", "backend.decommission",
           "trial.create", "trial.ratio", "trial.promote",
           "credential.issue"} <= actions,
          str(sorted(actions)))

    print()
    if failures:
        print(f"{len(failures)} FAILURE(S): {failures}")
        return 1
    print("ALL SMOKE CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
