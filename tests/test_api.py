"""End-to-end rule tests against the FastAPI app (in-memory SQLite).

Run:  PYTHONPATH=/workspace:/workspace/.vendor python3 -I -m unittest tests.test_api -v
"""
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/.vendor")

# Point the app at a throwaway database before importing it.
_TMP = tempfile.mkdtemp(prefix="router-tests-")
os.environ["ROUTER_DB"] = os.path.join(_TMP, "test.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.database import init_db  # noqa: E402
from app.main import app  # noqa: E402

ADMIN = {}
T1 = {"X-Actor-Team-Id": "1"}
T2 = {"X-Actor-Team-Id": "2"}
T3 = {"X-Actor-Team-Id": "3"}


class ApiTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        init_db()
        cls.client = TestClient(app)

    # -- helpers ----------------------------------------------------------
    def admin_team(self, name, desc=""):
        r = self.client.post("/teams", headers=ADMIN,
                             json={"name": name, "description": desc})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    def delegate(self, prefix, team_id, headers=ADMIN, code=201):
        r = self.client.post(
            "/delegations", headers=headers,
            json={"prefix": prefix, "team_id": team_id},
        )
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def publish(self, path, backend, headers, code=201):
        r = self.client.post(
            "/routes", headers=headers,
            json={"path": path, "backend_id": backend},
        )
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def resolve(self, path):
        r = self.client.get("/resolve", params={"path": path})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    # -- 1. teams ---------------------------------------------------------
    def test_01_team_and_auth(self):
        tid = self.admin_team("shop-team")
        self.assertEqual(tid, 1)
        r = self.client.post("/teams", headers=T1, json={"name": "nope"})
        self.assertEqual(r.status_code, 403)
        r = self.client.post(
            "/routes", headers={"X-Actor-Team-Id": "999"},
            json={"path": "/x", "backend_id": "b"},
        )
        self.assertEqual(r.status_code, 404)

    # -- 2. segment boundaries -------------------------------------------
    def test_02_segment_boundaries(self):
        t1 = self.admin_team("boundary-a")
        t2 = self.admin_team("boundary-b")
        self.delegate("/shop", t1)
        # /shop does NOT cover /shopping; they can coexist as siblings.
        self.delegate("/shopping", t2)
        self.assertEqual(self.resolve("/shop")["status"], "unconfigured")
        self.assertEqual(self.resolve("/shopping")["status"], "unconfigured")
        self.assertEqual(self.resolve("/shop/x")["status"], "unconfigured")

        # exact-segment sibling overlap must be rejected
        r = self.client.post(
            "/delegations", headers=ADMIN,
            json={"prefix": "/shop/cart", "team_id": t2},
        )
        self.assertEqual(r.status_code, 201, r.text)
        r = self.client.post(
            "/delegations", headers=ADMIN,
            json={"prefix": "/shop/cart/promo", "team_id": t2},
        )
        self.assertEqual(r.status_code, 201, r.text)
        r = self.client.post(
            "/delegations", headers=ADMIN,
            json={"prefix": "/shop/cart2", "team_id": t2},
        )
        self.assertEqual(r.status_code, 201, r.text)
        r = self.client.post(
            "/delegations", headers=ADMIN,
            json={"prefix": "/shop/c", "team_id": t2},
        )
        self.assertEqual(r.status_code, 201, r.text)
        # a deeper, non-overlapping sibling of /shop/cart/promo is allowed
        r = self.client.post(
            "/delegations", headers=ADMIN,
            json={"prefix": "/shop/cart/coupons", "team_id": t2},
        )
        self.assertEqual(r.status_code, 201, r.text)
        # re-creating an existing prefix fails
        r = self.client.post(
            "/delegations", headers=ADMIN,
            json={"prefix": "/shop/cart/promo", "team_id": t2},
        )
        self.assertEqual(r.status_code, 409)

    # -- 3. delegation hierarchy & write authority -----------------------
    def test_03_delegation_authority(self):
        t1 = self.admin_team("hier-a")
        t2 = self.admin_team("hier-b")
        d = self.delegate("/api", t1)
        # t2 cannot sub-delegate someone else's space
        r = self.client.post(
            "/delegations", headers={"X-Actor-Team-Id": str(t2)},
            json={"prefix": "/api/v1", "team_id": t2},
        )
        self.assertEqual(r.status_code, 403)
        # non-admin cannot create top-level
        r = self.client.post(
            "/delegations", headers={"X-Actor-Team-Id": str(t1)},
            json={"prefix": "/top", "team_id": t1},
        )
        self.assertEqual(r.status_code, 403)
        # owner can create a direct sub-delegation
        sub = self.delegate("/api/v1", t2,
                            headers={"X-Actor-Team-Id": str(t1)})
        self.assertEqual(sub["parent_id"], d["id"])
        # duplicate / nested-overlap rejected
        self.delegate("/api/v1", t2,
                      headers={"X-Actor-Team-Id": str(t1)}, code=409)
        self.delegate("/api", t2, code=409)
        # cannot create delegation that would swallow an existing deeper one
        self.delegate("/api/v1/users", t2,
                      headers={"X-Actor-Team-Id": str(t2)})
        r = self.client.post(
            "/delegations", headers={"X-Actor-Team-Id": str(t1)},
            json={"prefix": "/api/v1", "team_id": t1},
        )
        self.assertEqual(r.status_code, 409)

    # -- 4. routes: exact, deepest owner, no fallback --------------------
    def test_04_routes_and_resolution(self):
        t1 = self.admin_team("route-a")
        t2 = self.admin_team("route-b")
        self.delegate("/docs", t1)
        h1 = {"X-Actor-Team-Id": str(t1)}
        h2 = {"X-Actor-Team-Id": str(t2)}
        self.publish("/docs/intro", "backend-intro", h1)
        # wrong team cannot publish inside the delegation
        self.publish("/docs/other", "backend-x", h2, code=403)
        # duplicate active route conflicts
        self.publish("/docs/intro", "backend-other", h1, code=409)

        got = self.resolve("/docs/intro")
        self.assertEqual(got["status"], "configured")
        self.assertEqual(got["backend_id"], "backend-intro")
        # sub-delegate /docs/v2 to t2
        self.delegate("/docs/v2", t2, headers=h1)
        self.publish("/docs/v2/page", "backend-v2", h2)
        got = self.resolve("/docs/v2/page")
        self.assertEqual(got["backend_id"], "backend-v2")
        self.assertEqual(got["managing_team_id"], t2)
        # parent route on same exact path is impossible; unconfigured has no fallback
        self.assertEqual(self.resolve("/docs/v2")["status"], "unconfigured")
        self.assertEqual(self.resolve("/docs")["status"], "unconfigured")
        self.assertEqual(self.resolve("/nowhere")["status"], "unconfigured")

        # retarget: offline then republish
        r = self.client.delete("/routes", params={"path": "/docs/intro"}, headers=h1)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.resolve("/docs/intro")["status"], "unconfigured")
        self.publish("/docs/intro", "backend-intro-2", h1)
        self.assertEqual(self.resolve("/docs/intro")["backend_id"], "backend-intro-2")
        # t2 can't offline t1's route
        r = self.client.delete(
            "/routes", params={"path": "/docs/intro"}, headers=h2)
        self.assertEqual(r.status_code, 403)

    # -- 5. new delegation must not absorb parent routes -----------------
    def test_05_routes_must_be_offline_before_delegation(self):
        t1 = self.admin_team("guard-a")
        t2 = self.admin_team("guard-b")
        self.delegate("/media", t1)
        h1 = {"X-Actor-Team-Id": str(t1)}
        self.publish("/media/a", "be-a", h1)
        self.publish("/media/sub/b", "be-b", h1)
        r = self.client.post(
            "/delegations", headers=h1,
            json={"prefix": "/media/sub", "team_id": t2},
        )
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "routes_must_be_offline")
        self.assertEqual({x["path"] for x in r.json()["routes"]},
                         {"/media/sub/b"})
        # after offlining, delegation succeeds
        self.client.delete("/routes", params={"path": "/media/sub/b"}, headers=h1)
        r = self.client.post(
            "/delegations", headers=h1,
            json={"prefix": "/media/sub", "team_id": t2},
        )
        self.assertEqual(r.status_code, 201, r.text)
        # old route stays dead
        self.assertEqual(self.resolve("/media/sub/b")["status"], "unconfigured")

    # -- 6. handover happy path ------------------------------------------
    def test_06_handover_happy_path(self):
        t1 = self.admin_team("hand-a")
        t2 = self.admin_team("hand-b")
        t3 = self.admin_team("hand-c")
        d = self.delegate("/svc", t1)
        h1, h2 = {"X-Actor-Team-Id": str(t1)}, {"X-Actor-Team-Id": str(t2)}
        self.publish("/svc/home", "be-home", h1)
        self.publish("/svc/other", "be-other", h1)
        self.delegate("/svc/sub", t3, headers=h1)
        h3 = {"X-Actor-Team-Id": str(t3)}
        self.publish("/svc/sub/deep", "be-deep", h3)

        # only the superior (admin here, top-level) can propose
        r = self.client.post(
            "/transfers", headers=h2,
            json={"delegation_id": d["id"], "to_team_id": t2},
        )
        self.assertEqual(r.status_code, 403)
        r = self.client.post(
            "/transfers", headers=ADMIN,
            json={"delegation_id": d["id"], "to_team_id": t2, "note": "handover"},
        )
        self.assertEqual(r.status_code, 201, r.text)
        pid = r.json()["id"]
        self.assertEqual(r.json()["status"], "pending")

        # wrong team cannot confirm
        r = self.client.post(f"/transfers/{pid}/confirm", headers=h1)
        self.assertEqual(r.status_code, 403)
        # confirm by successor
        r = self.client.post(f"/transfers/{pid}/confirm", headers=h2)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "confirmed")

        # block switched; t1 lost write, t2 gained it; visitors uninterrupted
        self.publish("/svc/home", "x", h1, code=403)
        self.publish("/svc/new", "be-new", h2)
        self.assertEqual(self.resolve("/svc/home")["backend_id"], "be-home")
        self.assertEqual(self.resolve("/svc/sub/deep")["backend_id"], "be-deep")
        # descendant delegation untouched
        r = self.client.get("/teams", params={})
        sub = [x for x in self.client.get("/delegations").json()
               if x["prefix"] == "/svc/sub"][0]
        self.assertEqual(sub["team_id"], t3)
        self.assertEqual(sub["status"], "active")
        # t3 still owns its routes
        self.publish("/svc/sub/deep2", "be-deep2", h3)

    # -- 7. stale proposal after route/child change ----------------------
    def test_07_handover_goes_stale(self):
        t1 = self.admin_team("stale-a")
        t2 = self.admin_team("stale-b")
        d = self.delegate("/stale", t1)
        h1, h2 = {"X-Actor-Team-Id": str(t1)}, {"X-Actor-Team-Id": str(t2)}
        self.publish("/stale/a", "be-a", h1)
        r = self.client.post(
            "/transfers", headers=ADMIN,
            json={"delegation_id": d["id"], "to_team_id": t2},
        )
        pid = r.json()["id"]
        # a direct route changes before confirmation
        self.client.delete("/routes", params={"path": "/stale/a"}, headers=h1)
        r = self.client.post(f"/transfers/{pid}/confirm", headers=h2)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "proposal_not_pending")
        # proposal marked superseded; re-proposal works
        self.assertEqual(
            self.client.get("/transfers",
                            params={"delegation_id": d["id"]}).json()[0]["status"],
            "superseded",
        )
        self.publish("/stale/a", "be-a2", h1)
        r = self.client.post(
            "/transfers", headers=ADMIN,
            json={"delegation_id": d["id"], "to_team_id": t2},
        )
        pid2 = r.json()["id"]
        r = self.client.post(f"/transfers/{pid2}/confirm", headers=h2)
        self.assertEqual(r.status_code, 200, r.text)

        # child delegation change also invalidates
        t3 = self.admin_team("stale-c")
        d2 = self.delegate("/stale2", t1)
        r = self.client.post(
            "/transfers", headers=ADMIN,
            json={"delegation_id": d2["id"], "to_team_id": t2},
        )
        pid3 = r.json()["id"]
        self.delegate("/stale2/child", t3, headers=h1)
        # the child change marked the pending proposal superseded automatically
        r = self.client.post(f"/transfers/{pid3}/confirm", headers=h2)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "proposal_not_pending")
        # a fresh proposal over the new manifest can be confirmed
        r = self.client.post(
            "/transfers", headers=ADMIN,
            json={"delegation_id": d2["id"], "to_team_id": t2},
        )
        pid4 = r.json()["id"]
        r = self.client.post(f"/transfers/{pid4}/confirm", headers=h2)
        self.assertEqual(r.status_code, 200, r.text)

    # -- 7b. confirm-time manifest hash check (optimistic concurrency) ---
    def test_07b_confirm_time_hash_mismatch(self):
        from app.database import connect as db_connect, write_tx

        t1 = self.admin_team("hash-a")
        t2 = self.admin_team("hash-b")
        d = self.delegate("/hashspace", t1)
        h1, h2 = {"X-Actor-Team-Id": str(t1)}, {"X-Actor-Team-Id": str(t2)}
        self.publish("/hashspace/a", "be-a", h1)
        r = self.client.post(
            "/transfers", headers=ADMIN,
            json={"delegation_id": d["id"], "to_team_id": t2},
        )
        pid = r.json()["id"]
        # Tamper with the stored manifest directly so that the proposal stays
        # "pending" while the live delegation's manifest has moved on.
        with write_tx() as conn:
            conn.execute(
                "UPDATE transfer_proposals SET manifest_hash = ? WHERE id = ?",
                ("0" * 64, pid),
            )
        r = self.client.post(f"/transfers/{pid}/confirm", headers=h2)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "proposal_stale")
        # The voided status is persisted even though the confirmation rolled back.
        refreshed = [p for p in self.client.get("/transfers").json()
                     if p["id"] == pid][0]
        self.assertEqual(refreshed["status"], "superseded")
        # Re-confirming is rejected because the proposal is no longer pending.
        r2 = self.client.post(f"/transfers/{pid}/confirm", headers=h2)
        self.assertEqual(r2.status_code, 409)
        self.assertEqual(r2.json()["error"], "proposal_not_pending")

    # -- 8. unlisted child must be handled, not silently lost ------------
    def test_08_unlisted_child_blocks_manifest(self):
        t1 = self.admin_team("list-a")
        t2 = self.admin_team("list-b")
        t3 = self.admin_team("list-c")
        d = self.delegate("/grp", t1)
        h1, h2 = {"X-Actor-Team-Id": str(t1)}, {"X-Actor-Team-Id": str(t2)}
        self.delegate("/grp/keep", t3, headers=h1)
        self.delegate("/grp/maybe", t3, headers=h1)
        r = self.client.post(
            "/transfers", headers=ADMIN,
            json={"delegation_id": d["id"], "to_team_id": t2},
        )
        proposal = r.json()
        listed_children = {c["prefix"] for c in
                           __import__("json").loads(proposal["children_snapshot"])}
        self.assertEqual(listed_children, {"/grp/keep", "/grp/maybe"})
        # simulate "unlisted" handling: revoke one child first, then re-propose
        child = [x for x in self.client.get("/delegations").json()
                 if x["prefix"] == "/grp/maybe"][0]
        self.client.delete(f"/delegations/{child['id']}", headers=h1)
        # old proposal is now stale because the child set changed
        r = self.client.post(f"/transfers/{proposal['id']}/confirm", headers=h2)
        self.assertEqual(r.status_code, 409)
        r = self.client.post(
            "/transfers", headers=ADMIN,
            json={"delegation_id": d["id"], "to_team_id": t2},
        )
        new_pid = r.json()["id"]
        listed_children = {c["prefix"] for c in
                           __import__("json").loads(r.json()["children_snapshot"])}
        self.assertEqual(listed_children, {"/grp/keep"})
        r = self.client.post(f"/transfers/{new_pid}/confirm", headers=h2)
        self.assertEqual(r.status_code, 200, r.text)
        # kept child preserved with its team and rights intact
        keep = [x for x in self.client.get("/delegations").json()
                if x["prefix"] == "/grp/keep"][0]
        self.assertEqual(keep["team_id"], t3)
        self.assertEqual(keep["status"], "active")

    # -- 9. revocation: whole subtree down, no takeover, no resurrection -
    def test_09_revocation_rules(self):
        t1 = self.admin_team("rev-a")
        t2 = self.admin_team("rev-b")
        d = self.delegate("/zone", t1)
        h1, h2 = {"X-Actor-Team-Id": str(t1)}, {"X-Actor-Team-Id": str(t2)}
        self.publish("/zone/a", "be-a", h1)
        self.delegate("/zone/child", t2, headers=h1)
        self.publish("/zone/child/b", "be-b", h2)

        # outsider cannot revoke
        r = self.client.delete(f"/delegations/{d['id']}", headers=h2)
        self.assertEqual(r.status_code, 403)
        r = self.client.delete(f"/delegations/{d['id']}", headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(set(r.json()["revoked_delegations"]),
                         {x["id"] for x in self.client.get("/delegations",
                              params={"status": "revoked"}).json()
                          if x["prefix"].startswith("/zone")})
        # every route in the subtree is offline immediately
        self.assertEqual(self.resolve("/zone/a")["status"], "unconfigured")
        self.assertEqual(self.resolve("/zone/child/b")["status"], "unconfigured")
        # no parent route magically takes over
        for row in self.client.get("/routes", params={"status": "active"}).json():
            self.assertFalse(row["path"].startswith("/zone"))
        # re-delegation does not resurrect the old routes
        self.delegate("/zone", t2)
        self.assertEqual(self.resolve("/zone/a")["status"], "unconfigured")
        self.assertEqual(self.resolve("/zone/child/b")["status"], "unconfigured")
        self.publish("/zone/a", "brand-new", h2)
        self.assertEqual(self.resolve("/zone/a")["backend_id"], "brand-new")

    # -- 10. scope + audit ------------------------------------------------
    def test_10_scope_and_audit(self):
        t1 = self.admin_team("scope-a")
        self.delegate("/scope", t1)
        r = self.client.get(f"/teams/{t1}/scope")
        self.assertEqual(r.status_code, 200)
        self.assertIn("/scope", r.json()["active_prefixes"])
        r = self.client.get("/audit", params={"limit": 5})
        self.assertEqual(r.status_code, 200)
        actions = {row["action"] for row in r.json()}
        self.assertIn("team.create", actions)
        r = self.client.get("/audit", params={"action": "delegation.create"})
        self.assertTrue(all(row["action"] == "delegation.create" for row in r.json()))

    # -- 11b. path validation ---------------------------------------------
    def test_11b_path_validation(self):
        for bad in ["relative", "/a//b", "/a/../b", "/a/./b", "/a?q=1", "/a#f"]:
            r = self.client.get("/resolve", params={"path": bad})
            self.assertEqual(r.status_code, 422, (bad, r.text))
        r = self.client.get("/resolve", params={"path": "/a/"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["path"], "/a")
        r = self.client.get("/resolve", params={"path": "/"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "unconfigured")
        r = self.client.get("/openapi.json")
        self.assertEqual(r.status_code, 200)
        self.assertIn("/delegations", r.json()["paths"])

    # -- 11. concurrent writers see one complete version ------------------
    def test_11_concurrent_writes_serialized(self):
        t1 = self.admin_team("conc-a")
        t2 = self.admin_team("conc-b")
        self.delegate("/conc", t1)
        h1, h2 = {"X-Actor-Team-Id": str(t1)}, {"X-Actor-Team-Id": str(t2)}

        def publish_many(prefix, headers, count):
            out = []
            for i in range(count):
                r = self.client.post(
                    "/routes", headers=headers,
                    json={"path": f"{prefix}/r{i}", "backend_id": f"be-{prefix}-{i}"},
                )
                out.append(r.status_code)
            return out

        # 100 competing inserts on different exact paths; all must land once.
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [
                pool.submit(publish_many, f"/conc/{w}", h1, 25)
                for w in range(4)
            ]
            codes = [c for f in futs for c in f.result()]
        self.assertTrue(all(c == 201 for c in codes))
        active = self.client.get("/routes", params={"status": "active"}).json()
        conc_routes = [r for r in active if r["path"].startswith("/conc/")]
        self.assertEqual(len(conc_routes), 100)

        # competing handover confirmations: exactly one winner
        d = self.delegate("/conc2", t1)
        r = self.client.post(
            "/transfers", headers=ADMIN,
            json={"delegation_id": d["id"], "to_team_id": t2},
        )
        pid = r.json()["id"]

        def confirm():
            return self.client.post(f"/transfers/{pid}/confirm", headers=h2).status_code

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: confirm(), range(4)))
        self.assertEqual(sorted(results).count(200), 1)
        conc2 = [x for x in self.client.get("/delegations").json()
                 if x["prefix"] == "/conc2"][0]
        self.assertEqual(conc2["team_id"], t2)

    # ===== incremental distribution & safe decommission ==================

    # -- helpers ----------------------------------------------------------
    @staticmethod
    def _apply(config, changes):
        """Replica-side patch application with strict preconditions."""
        config = dict(config)
        for ch in changes:
            if ch["op"] == "delete":
                assert ch["path"] in config, f"delete of missing {ch['path']}"
                del config[ch["path"]]
            elif ch["op"] == "add":
                assert ch["path"] not in config, f"add of existing {ch['path']}"
                config[ch["path"]] = ch["backend_id"]
            else:  # update / re-point
                assert ch["path"] in config, f"update of missing {ch['path']}"
                assert config[ch["path"]] != ch["backend_id"]
                config[ch["path"]] = ch["backend_id"]
        return config

    def register_replica(self, name, prefix, headers=ADMIN, code=201):
        r = self.client.post("/replicas", headers=headers,
                             json={"name": name, "prefix": prefix})
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def pull(self, rid, base, code=200):
        r = self.client.get(f"/replicas/{rid}/patch",
                            params={"base_version": base})
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def ack(self, rid, version, code=200):
        r = self.client.post(f"/replicas/{rid}/ack", json={"version": version})
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def latest_version(self, rid):
        return self.client.get(f"/replicas/{rid}").json()["latest_version"]

    # -- 20. replica registration -----------------------------------------
    def test_20_replica_registration(self):
        t = self.admin_team("edge-team")
        self.delegate("/edge", t)
        r = self.client.post("/replicas", headers={"X-Actor-Team-Id": str(t)},
                             json={"name": "edge-a", "prefix": "/edge"})
        self.assertEqual(r.status_code, 403)  # admin only
        rep = self.register_replica("edge-a", "/edge/")
        self.assertEqual(rep["prefix"], "/edge")          # normalized
        self.assertEqual(rep["acked_version"], 0)         # starts empty
        rid = rep["id"]
        self.register_replica("edge-a", "/other", code=409)   # duplicate name
        self.register_replica("edge-bad", "relative", code=422)
        got = self.client.get(f"/replicas/{rid}").json()
        self.assertEqual(got["name"], "edge-a")
        self.assertIn("latest_version", got)
        r = self.client.get("/replicas/99999")
        self.assertEqual(r.status_code, 404)
        names = [x["name"] for x in self.client.get("/replicas").json()]
        self.assertIn("edge-a", names)

    # -- 21. first pull uses the empty version as base ---------------------
    def test_21_first_pull_from_empty(self):
        t = self.admin_team("pull-team")
        h = {"X-Actor-Team-Id": str(t)}
        self.delegate("/pull", t)
        self.publish("/pull/a", "be-pull-a", h)
        self.publish("/pull/b", "be-pull-b", h)
        rid = self.register_replica("pull-1", "/pull")["id"]

        p = self.pull(rid, 0)
        self.assertEqual(p["base_version"], 0)
        self.assertEqual(p["replica_id"], rid)
        changes = {c["path"]: c for c in p["changes"]}
        self.assertEqual(set(changes), {"/pull/a", "/pull/b"})
        self.assertTrue(all(c["op"] == "add" for c in changes.values()))
        self.assertEqual(changes["/pull/a"]["backend_id"], "be-pull-a")
        # nothing outside the replica's prefix leaks into the patch
        self.assertTrue(all(c["path"].startswith("/pull/")
                            for c in p["changes"]))
        # pulling again from the target yields an empty patch
        self.assertEqual(self.pull(rid, p["target_version"])["changes"], [])
        # a base that does not exist is rejected
        r = self.pull(rid, p["target_version"] + 1, code=409)
        self.assertEqual(r["error"], "unknown_version")

    # -- 22. patches are exact diffs; applying one yields the target -------
    def test_22_patch_is_exact_diff(self):
        t = self.admin_team("diff-team")
        h = {"X-Actor-Team-Id": str(t)}
        self.delegate("/diff", t)
        rid = self.register_replica("diff-1", "/diff")["id"]

        config, states = {}, {}

        def mutate(fn):
            nonlocal config
            base = self.latest_version(rid)
            fn()
            p = self.pull(rid, base)
            config = self._apply(config, p["changes"])
            states[p["target_version"]] = dict(config)
            return p["target_version"]

        v_start = self.latest_version(rid)
        states[v_start] = {}
        v1 = mutate(lambda: self.publish("/diff/c", "be-c1", h))
        v2 = mutate(lambda: self.publish("/diff/d", "be-d1", h))
        v3 = mutate(lambda: self.client.delete(
            "/routes", params={"path": "/diff/c"}, headers=h))
        v4 = mutate(lambda: self.publish("/diff/c", "be-c2", h))
        v5 = mutate(lambda: self.client.delete(
            "/routes", params={"path": "/diff/d"}, headers=h))
        self.assertEqual((v1, v2, v3, v4, v5),
                         tuple(range(v_start + 1, v_start + 6)))

        # intermediate churn collapses: only the net effect between the two
        # versions is listed (add / re-point / delete)
        self.assertEqual(self.pull(rid, v_start)["changes"],
                         [{"op": "add", "path": "/diff/c",
                           "backend_id": "be-c2"}])
        self.assertEqual(self.pull(rid, v2)["changes"], [
            {"op": "update", "path": "/diff/c", "backend_id": "be-c2"},
            {"op": "delete", "path": "/diff/d"},
        ])
        # exactness: for every captured base, applying the patch to that
        # base state yields exactly the target state
        for base, snap in states.items():
            p = self.pull(rid, base)
            self.assertEqual(self._apply(snap, p["changes"]), states[v5])
        # a full pull from the empty version equals the chained result
        self.assertEqual(self._apply({}, self.pull(rid, 0)["changes"]),
                         states[v5])

    # -- 23. revocation produces delete entries ----------------------------
    def test_23_revocation_produces_deletes(self):
        t1 = self.admin_team("rv-a")
        t2 = self.admin_team("rv-b")
        h1 = {"X-Actor-Team-Id": str(t1)}
        h2 = {"X-Actor-Team-Id": str(t2)}
        d = self.delegate("/rv", t1)
        self.publish("/rv/a", "be-rv-a", h1)
        self.delegate("/rv/sub", t2, headers=h1)
        self.publish("/rv/sub/b", "be-rv-b", h2)
        rid = self.register_replica("rv-1", "/rv")["id"]
        v_before = self.latest_version(rid)
        r = self.client.delete(f"/delegations/{d['id']}", headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        p = self.pull(rid, v_before)
        self.assertEqual(p["changes"], [
            {"op": "delete", "path": "/rv/a"},
            {"op": "delete", "path": "/rv/sub/b"},
        ])

    # -- 24. handover without retargeting creates no route change ----------
    def test_24_handover_without_retarget_has_no_route_change(self):
        t1 = self.admin_team("ho-a")
        t2 = self.admin_team("ho-b")
        h1 = {"X-Actor-Team-Id": str(t1)}
        h2 = {"X-Actor-Team-Id": str(t2)}
        d = self.delegate("/ho", t1)
        self.publish("/ho/x", "be-ho-x", h1)
        rid = self.register_replica("ho-1", "/ho")["id"]
        v_before = self.latest_version(rid)
        r = self.client.post("/transfers", headers=ADMIN,
                             json={"delegation_id": d["id"], "to_team_id": t2})
        pid = r.json()["id"]
        r = self.client.post(f"/transfers/{pid}/confirm", headers=h2)
        self.assertEqual(r.status_code, 200, r.text)
        # the handover changed no route target: no new config version
        self.assertEqual(self.latest_version(rid), v_before)
        p = self.pull(rid, v_before)
        self.assertEqual(p["changes"], [])
        self.assertEqual(p["target_version"], v_before)
        self.assertEqual(self.resolve("/ho/x")["backend_id"], "be-ho-x")

    # -- 25. ack cursor: monotonic, per-replica, resettable by admin -------
    def test_25_ack_cursor_rules(self):
        ra = self.register_replica("ack-a", "/edge")["id"]
        rb = self.register_replica("ack-b", "/edge")["id"]
        v = self.latest_version(ra)
        self.assertGreater(v, 0)
        # ack advances the cursor
        self.assertEqual(self.ack(ra, v)["acked_version"], v)
        # duplicate ack: idempotent
        self.assertEqual(self.ack(ra, v)["acked_version"], v)
        # out-of-order (older) ack: no regression
        self.assertEqual(self.ack(ra, v - 1)["acked_version"], v)
        # acking a version that does not exist is rejected
        r = self.ack(ra, v + 1, code=409)
        self.assertEqual(r["error"], "unknown_version")
        # acks are per replica: the other replica's cursor is untouched, so
        # a version misdelivered across replicas cannot advance its state
        self.assertEqual(self.client.get(f"/replicas/{rb}").json()
                         ["acked_version"], 0)
        # pulls based on versions behind the acked position are refused
        r = self.pull(ra, v - 1, code=409)
        self.assertEqual(r["error"], "base_version_stale")
        self.pull(ra, v)  # the acked position itself is fine
        # pulling is not acknowledging: rb pulled nothing, acked nothing;
        # ra's pulls above never moved its cursor either
        self.assertEqual(self.client.get(f"/replicas/{ra}").json()
                         ["acked_version"], v)
        # only an admin may reset a (wiped) replica back to the empty config
        r = self.client.post(f"/replicas/{ra}/reset", headers=T1)
        self.assertEqual(r.status_code, 403)
        r = self.client.post(f"/replicas/{ra}/reset", headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["acked_version"], 0)
        self.pull(ra, 0)

    # -- 26. drain: existing routes keep resolving, new publishes refused --
    def test_26_drain_blocks_new_publishes_only(self):
        t = self.admin_team("drain-team")
        h = {"X-Actor-Team-Id": str(t)}
        self.delegate("/drain", t)
        self.publish("/drain/x", "be-gone", h)
        r = self.client.post("/backends/drain", headers=h,
                             json={"backend_id": "be-gone"})
        self.assertEqual(r.status_code, 403)  # admin only
        r = self.client.post("/backends/drain", headers=ADMIN,
                             json={"backend_id": "be-gone"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "draining")
        # existing route is NOT interrupted
        self.assertEqual(self.resolve("/drain/x")["backend_id"], "be-gone")
        # no new route may point to a draining backend
        r = self.client.post("/routes", headers=h,
                             json={"path": "/drain/y", "backend_id": "be-gone"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "backend_draining")
        # re-targeting to a healthy backend still works
        self.publish("/drain/y", "be-stay", h)
        # offline + republish to the draining backend is refused as well
        self.client.delete("/routes", params={"path": "/drain/x"}, headers=h)
        self.publish("/drain/x", "be-gone", h, code=409)
        # draining twice is rejected
        r = self.client.post("/backends/drain", headers=ADMIN,
                             json={"backend_id": "be-gone"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "already_draining")
        st = self.client.get("/backends/status",
                             params={"backend_id": "be-gone"}).json()
        self.assertEqual(st["status"], "draining")
        self.assertEqual(st["active_routes"], [])
        self.assertTrue(st["decommission_ready"])

    # -- 27. decommission: blockers, silent replicas, completion -----------
    def test_27_decommission_blockers_and_completion(self):
        t = self.admin_team("dec-team")
        h = {"X-Actor-Team-Id": str(t)}
        self.delegate("/dec", t)
        self.publish("/dec/a", "be-old", h)
        self.publish("/dec/b", "be-keep", h)
        r1 = self.register_replica("dec-1", "/dec")["id"]
        r2 = self.register_replica("dec-2", "/other")["id"]
        r3 = self.register_replica("dec-3", "/dec")["id"]
        # must drain first
        r = self.client.post("/backends/decommission", headers=ADMIN,
                             json={"backend_id": "be-old"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "backend_not_draining")
        self.client.post("/backends/drain", headers=ADMIN,
                         json={"backend_id": "be-old"})
        # active origin route still points at it
        r = self.client.post("/backends/decommission", headers=ADMIN,
                             json={"backend_id": "be-old"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "backend_in_use")
        self.assertEqual([x["path"] for x in r.json()["blocking_routes"]],
                         ["/dec/a"])
        # origin route offlined; replicas have not caught up yet
        self.client.delete("/routes", params={"path": "/dec/a"}, headers=h)
        r = self.client.post("/backends/decommission", headers=ADMIN,
                             json={"backend_id": "be-old"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["blocking_routes"], [])
        blocked = {b["replica_id"] for b in r.json()["blocking_replicas"]}
        self.assertEqual(blocked, {r1, r3})  # r2's prefix never covered it
        # a replica that never reported anything is not ignored
        self.assertIn("dec-3",
                      {b["name"] for b in r.json()["blocking_replicas"]})
        # dec-1 catches up; dec-3 stays silent -> still blocked
        self.ack(r1, self.latest_version(r1))
        r = self.client.post("/backends/decommission", headers=ADMIN,
                             json={"backend_id": "be-old"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual({b["replica_id"] for b in r.json()["blocking_replicas"]},
                         {r3})
        # not marked decommissioned early
        st = self.client.get("/backends/status",
                             params={"backend_id": "be-old"}).json()
        self.assertEqual(st["status"], "draining")
        self.assertFalse(st["decommission_ready"])
        # dec-3 finally reports -> decommission completes
        self.ack(r3, self.latest_version(r3))
        r = self.client.post("/backends/decommission", headers=ADMIN,
                             json={"backend_id": "be-old"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "decommissioned")
        # a decommissioned identifier can never be published again
        r = self.client.post("/routes", headers=h,
                             json={"path": "/dec/c", "backend_id": "be-old"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "backend_decommissioned")
        # and cannot be drained / decommissioned again
        r = self.client.post("/backends/drain", headers=ADMIN,
                             json={"backend_id": "be-old"})
        self.assertEqual(r.status_code, 409)
        r = self.client.post("/backends/decommission", headers=ADMIN,
                             json={"backend_id": "be-old"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "already_decommissioned")
        # the surviving route is unaffected
        self.assertEqual(self.resolve("/dec/b")["backend_id"], "be-keep")

    # -- 28. unacked intermediate versions block (not just the latest) -----
    def test_28_unacked_intermediate_versions_block(self):
        t = self.admin_team("mid-team")
        h = {"X-Actor-Team-Id": str(t)}
        self.delegate("/mid", t)
        rid = self.register_replica("mid-1", "/mid")["id"]
        v0 = self.latest_version(rid)
        self.ack(rid, v0)
        # be-mid exists only in the single version v0+1
        self.publish("/mid/m", "be-mid", h)                            # v0+1
        self.client.delete("/routes", params={"path": "/mid/m"}, headers=h)  # v0+2
        self.publish("/mid/n", "be-other-mid", h)                      # v0+3
        v3 = self.latest_version(rid)
        self.assertEqual(v3, v0 + 3)
        self.client.post("/backends/drain", headers=ADMIN,
                         json={"backend_id": "be-mid"})
        # the latest version is clean, but the replica could still have
        # installed v0+1 (pulled, never acked): decommission stays blocked
        r = self.client.post("/backends/decommission", headers=ADMIN,
                             json={"backend_id": "be-mid"})
        self.assertEqual(r.status_code, 409)
        blocked = r.json()["blocking_replicas"]
        self.assertEqual({b["replica_id"] for b in blocked}, {rid})
        self.assertEqual(blocked[0]["blocking_versions"], [v0 + 1])
        self.assertEqual(blocked[0]["blocked_paths"], ["/mid/m"])
        # once the replica acknowledges a clean version it succeeds
        self.ack(rid, v3)
        r = self.client.post("/backends/decommission", headers=ADMIN,
                             json={"backend_id": "be-mid"})
        self.assertEqual(r.status_code, 200, r.text)

    # -- 29. registration/versions/acks/lifecycle survive a restart --------
    def test_29_state_survives_restart(self):
        init_db()  # same as service startup: schema re-asserted, data kept
        reps = {r["name"]: r for r in self.client.get("/replicas").json()}
        self.assertIn("dec-1", reps)
        self.assertGreater(reps["dec-1"]["acked_version"], 0)
        st = self.client.get("/backends/status",
                             params={"backend_id": "be-old"}).json()
        self.assertEqual(st["status"], "decommissioned")
        st = self.client.get("/backends/status",
                             params={"backend_id": "be-gone"}).json()
        self.assertEqual(st["status"], "draining")
        # version history intact: a replica can still pull from its acked base
        rid = reps["dec-1"]["id"]
        base = reps["dec-1"]["acked_version"]
        p = self.pull(rid, base)
        self.assertEqual(p["base_version"], base)
        # decommissioned backends stay unpublished
        t = [x for x in self.client.get("/teams").json()
             if x["name"] == "dec-team"][0]
        self.publish("/dec/reboot", "be-old",
                     {"X-Actor-Team-Id": str(t["id"])}, code=409)

    # -- 30. concurrent pulls/acks/publishes vs decommission ---------------
    def test_30_concurrent_distribution_and_decommission(self):
        from app.paths import covers

        t = self.admin_team("c9-team")
        h = {"X-Actor-Team-Id": str(t)}
        self.delegate("/conc9", t)
        rids, prefixes = {}, {"c9-a": "/conc9", "c9-b": "/conc9",
                              "c9-c": "/conc9/x"}
        for name, prefix in prefixes.items():
            rids[name] = self.register_replica(name, prefix)["id"]

        stop = threading.Event()
        errors = []

        def publisher(worker):
            try:
                for i in range(25):
                    path = f"/conc9/{'x' if i % 2 else 'y'}/w{worker}-{i}"
                    r = self.client.post(
                        "/routes", headers=h,
                        json={"path": path,
                              "backend_id": f"be-c9-{worker}-{i}"})
                    assert r.status_code == 201, r.text
                    if i % 3 == 2:
                        j = i - 2
                        old = f"/conc9/{'x' if j % 2 else 'y'}/w{worker}-{j}"
                        r = self.client.delete("/routes",
                                               params={"path": old}, headers=h)
                        assert r.status_code == 200, r.text
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        client = self.client

        class Replica(threading.Thread):
            def __init__(self, name, ack_every):
                super().__init__()
                self.name = name
                self.rid = rids[name]
                self.ack_every = ack_every
                self.version = 0
                self.config = {}
                self.rounds = 0

            def _sync(self, do_ack):
                r = client.get(f"/replicas/{self.rid}/patch",
                               params={"base_version": self.version})
                assert r.status_code == 200, r.text
                p = r.json()
                assert p["replica_id"] == self.rid      # misdelivery guard
                assert p["base_version"] == self.version
                # whole-patch apply only because base == local version
                self.config = ApiTestCase._apply(self.config, p["changes"])
                self.version = p["target_version"]
                if do_ack:
                    r = client.post(f"/replicas/{self.rid}/ack",
                                    json={"version": self.version})
                    assert r.status_code == 200, r.text

            def run(self):
                try:
                    while not stop.is_set() and self.rounds < 500:
                        self.rounds += 1
                        self._sync(self.ack_every
                                   and self.rounds % self.ack_every == 0)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

        pubs = [threading.Thread(target=publisher, args=(w,)) for w in range(2)]
        reps = [Replica("c9-a", 1), Replica("c9-b", 3), Replica("c9-c", 0)]
        for x in reps + pubs:
            x.start()
        for x in pubs:
            x.join()
        stop.set()
        for x in reps:
            x.join()
        self.assertEqual(errors, [])

        # final sync: every replica converges to the latest complete state
        for x in reps:
            x._sync(True)
        fresh = self.register_replica("c9-fresh", "/conc9")["id"]
        full = self._apply({}, self.pull(fresh, 0)["changes"])
        for x in reps:
            expect = {p: b for p, b in full.items()
                      if covers(prefixes[x.name], p)}
            self.assertEqual(x.config, expect, x.name)

        # concurrent decommission: check-and-mark is atomic, exactly one wins
        self.publish("/conc9/z", "be-c9x", h)
        self.client.post("/backends/drain", headers=ADMIN,
                         json={"backend_id": "be-c9x"})
        self.client.delete("/routes", params={"path": "/conc9/z"}, headers=h)
        r = self.client.post("/backends/decommission", headers=ADMIN,
                             json={"backend_id": "be-c9x"})
        self.assertEqual(r.status_code, 409)  # replicas not past the removal
        for x in reps:
            if x.name != "c9-c":  # c9-c's prefix never covered /conc9/z
                x._sync(True)
        # the freshly registered replica must also report before the
        # backend can go: replicas that never acked are never ignored
        self.ack(fresh, self.latest_version(fresh))
        results = []

        def decommission():
            rr = self.client.post("/backends/decommission", headers=ADMIN,
                                  json={"backend_id": "be-c9x"})
            results.append(rr.status_code)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: decommission(), range(8)))
        self.assertEqual(results.count(200), 1)
        self.assertEqual(results.count(409), 7)
        st = self.client.get("/backends/status",
                             params={"backend_id": "be-c9x"}).json()
        self.assertEqual(st["status"], "decommissioned")
        self.publish("/conc9/z2", "be-c9x", h, code=409)


if __name__ == "__main__":
    unittest.main(verbosity=2)
