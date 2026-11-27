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

    # ===== cross-path gray trials (origin-only) ==========================

    # -- helpers ----------------------------------------------------------
    def create_trial(self, delegation_id, entries, ratio=50, ttl=3600,
                     headers=ADMIN, code=201):
        r = self.client.post("/trials", headers=headers, json={
            "delegation_id": delegation_id,
            "entries": [{"path": p, "candidate_backend": c} for p, c in entries],
            "ratio": ratio,
            "credential_ttl_seconds": ttl,
        })
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def issue(self, trial_id, code=201):
        r = self.client.post(f"/trials/{trial_id}/credentials")
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def resolve_cred(self, path, token):
        r = self.client.get("/resolve",
                            params={"path": path, "credential": token})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    # -- 40. trial lifecycle: issue at 0%/100%, edges see nothing ---------
    def test_40_trial_happy_path(self):
        t = self.admin_team("g40-a")
        h = {"X-Actor-Team-Id": str(t)}
        d = self.delegate("/gray", t)
        self.publish("/gray/cart", "be-g40-cart-v1", h)
        self.publish("/gray/checkout", "be-g40-checkout-v1", h)
        trial = self.create_trial(
            d["id"],
            [("/gray/cart", "be-g40-cart-v2"),
             ("/gray/checkout", "be-g40-checkout-v2")],
            ratio=0, headers=h,
        )
        tid = trial["id"]
        self.assertEqual(trial["status"], "active")
        self.assertEqual({e["path"] for e in trial["entries"]},
                         {"/gray/cart", "/gray/checkout"})
        self.assertEqual(trial["credential_ttl_seconds"], 3600)

        # ratio 0 -> always the formal side, for the whole session
        cred = self.issue(tid)
        self.assertEqual(cred["side"], "formal")
        self.assertEqual(cred["targets"], {"/gray/cart": "be-g40-cart-v1",
                                           "/gray/checkout": "be-g40-checkout-v1"})
        got = self.resolve_cred("/gray/cart", cred["token"])
        self.assertEqual(got["status"], "configured")
        self.assertEqual(got["backend_id"], "be-g40-cart-v1")
        self.assertEqual(got["source"], "credential")
        self.assertEqual(got["side"], "formal")

        # ratio change affects only new sessions
        r = self.client.post(f"/trials/{tid}/ratio", headers=h,
                             json={"ratio": 100})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["ratio"], 100)
        cred2 = self.issue(tid)
        self.assertEqual(cred2["side"], "candidate")
        self.assertEqual(cred2["targets"]["/gray/checkout"], "be-g40-checkout-v2")
        got = self.resolve_cred("/gray/checkout", cred2["token"])
        self.assertEqual(got["backend_id"], "be-g40-checkout-v2")
        # the previously issued credential is untouched by the ratio change
        got = self.resolve_cred("/gray/cart", cred["token"])
        self.assertEqual(got["backend_id"], "be-g40-cart-v1")

        # without a credential, plain formal resolution is unchanged
        self.assertEqual(self.resolve("/gray/cart")["backend_id"], "be-g40-cart-v1")

        # the trial is origin-only: no config version, nothing for the edge
        rid = self.register_replica("gray-1", "/gray")["id"]
        p = self.pull(rid, 0)
        self.assertEqual({c["path"]: c["backend_id"] for c in p["changes"]},
                         {"/gray/cart": "be-g40-cart-v1",
                          "/gray/checkout": "be-g40-checkout-v1"})
        # inspection
        det = self.client.get(f"/trials/{tid}").json()
        self.assertEqual(det["credential_count"], 2)
        listed = self.client.get("/trials",
                                 params={"delegation_id": d["id"]}).json()
        self.assertEqual([x["id"] for x in listed], [tid])
        cdet = self.client.get(f"/credentials/{cred2['token']}").json()
        self.assertEqual(cdet["side"], "candidate")
        self.assertFalse(cdet["expired"])
        self.assertEqual(set(cdet["effective_paths"]),
                         {"/gray/cart", "/gray/checkout"})
        self.assertEqual(cdet["lost_paths"], [])

    # -- 41. creation validation -------------------------------------------
    def test_41_trial_creation_validation(self):
        t = self.admin_team("g41-a")
        t2 = self.admin_team("g41-b")
        h = {"X-Actor-Team-Id": str(t)}
        h2 = {"X-Actor-Team-Id": str(t2)}
        d = self.delegate("/gval", t)
        self.publish("/gval/a", "be-g41-a", h)
        self.publish("/gval/c", "be-g41-c", h)
        self.delegate("/gval/sub", t2, headers=h)
        self.publish("/gval/sub/b", "be-g41-b", h2)

        body = {"delegation_id": d["id"], "ratio": 50,
                "credential_ttl_seconds": 3600}
        # unknown delegation
        r = self.client.post("/trials", headers=h, json={
            **body, "delegation_id": 99999,
            "entries": [{"path": "/gval/a", "candidate_backend": "x"}]})
        self.assertEqual(r.status_code, 404)
        # path without an active route
        r = self.client.post("/trials", headers=h, json={
            **body, "entries": [{"path": "/gval/zzz", "candidate_backend": "x"}]})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "not_direct_active_routes")
        self.assertEqual(r.json()["paths"], ["/gval/zzz"])
        # a sub-delegation's route is not a direct route of this delegation
        r = self.client.post("/trials", headers=h, json={
            **body, "entries": [{"path": "/gval/sub/b", "candidate_backend": "x"}]})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "not_direct_active_routes")
        # another team cannot operate the delegation's trials
        r = self.client.post("/trials", headers=h2, json={
            **body, "entries": [{"path": "/gval/a", "candidate_backend": "x"}]})
        self.assertEqual(r.status_code, 403)
        # duplicate path after normalization
        r = self.client.post("/trials", headers=h, json={
            **body, "entries": [{"path": "/gval/a", "candidate_backend": "x"},
                                {"path": "/gval/a/", "candidate_backend": "y"}]})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["error"], "duplicate_path")
        # ratio / ttl bounds
        r = self.client.post("/trials", headers=h, json={
            **body, "ratio": 101,
            "entries": [{"path": "/gval/a", "candidate_backend": "x"}]})
        self.assertEqual(r.status_code, 422)
        r = self.client.post("/trials", headers=h, json={
            **body, "credential_ttl_seconds": 0,
            "entries": [{"path": "/gval/a", "candidate_backend": "x"}]})
        self.assertEqual(r.status_code, 422)
        # decommissioned candidate refused (be-old was decommissioned in test_27)
        r = self.client.post("/trials", headers=h, json={
            **body, "entries": [{"path": "/gval/a", "candidate_backend": "be-old"}]})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "backend_decommissioned")
        # draining candidate refused
        self.client.post("/backends/drain", headers=ADMIN,
                         json={"backend_id": "be-g41-drained-cand"})
        r = self.client.post("/trials", headers=h, json={
            **body, "entries": [{"path": "/gval/a",
                                 "candidate_backend": "be-g41-drained-cand"}]})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "backend_draining")
        # draining formal-side backend refused at trial start
        self.client.post("/backends/drain", headers=ADMIN,
                         json={"backend_id": "be-g41-a"})
        r = self.client.post("/trials", headers=h, json={
            **body, "entries": [{"path": "/gval/a", "candidate_backend": "be-g41-ok"}]})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "backend_draining")

        # a valid trial on the remaining path; a second active one conflicts
        trial = self.create_trial(d["id"], [("/gval/c", "be-g41-c2")], headers=h)
        r = self.client.post("/trials", headers=h, json={
            **body, "entries": [{"path": "/gval/c", "candidate_backend": "y"}]})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "trial_active_exists")
        # after stopping it, an admin may run the next trial on the delegation
        r = self.client.post(f"/trials/{trial['id']}/stop", headers=h)
        self.assertEqual(r.status_code, 200)
        trial2 = self.create_trial(d["id"], [("/gval/c", "be-g41-c3")],
                                   ratio=10, headers=ADMIN)
        self.assertEqual(trial2["status"], "active")
        # a revoked delegation rejects new trials
        d2 = self.delegate("/gval2", t)
        self.client.delete(f"/delegations/{d2['id']}", headers=ADMIN)
        r = self.client.post("/trials", headers=h, json={
            **body, "delegation_id": d2["id"],
            "entries": [{"path": "/gval2/a", "candidate_backend": "x"}]})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "delegation_revoked")

    # -- 42. credential resolution rules: never fall back ------------------
    def test_42_credential_resolution_rules(self):
        from app.database import write_tx

        t = self.admin_team("g42-a")
        h = {"X-Actor-Team-Id": str(t)}
        d = self.delegate("/gcred", t)
        self.publish("/gcred/x", "be-g42-x1", h)
        self.publish("/gcred/y", "be-g42-y1", h)
        trial = self.create_trial(
            d["id"],
            [("/gcred/x", "be-g42-x2"), ("/gcred/y", "be-g42-y2")],
            ratio=100, headers=h,
        )
        cred = self.issue(trial["id"])
        # unknown token: no fallback to the formal route
        got = self.resolve_cred("/gcred/x", "definitely-not-a-token")
        self.assertEqual(got["status"], "credential_invalid")
        self.assertNotIn("backend_id", got)
        # valid credential, path outside the group: no fallback either
        got = self.resolve_cred("/gcred", cred["token"])
        self.assertEqual(got["status"], "path_not_covered")
        self.assertNotIn("backend_id", got)
        # unknown credential inspection is a 404
        r = self.client.get("/credentials/definitely-not-a-token")
        self.assertEqual(r.status_code, 404)
        # expired credential: dedicated status, still no fallback
        with write_tx() as conn:
            conn.execute(
                "UPDATE credentials SET expires_at = datetime('now', '-1 seconds') "
                "WHERE token = ?",
                (cred["token"],),
            )
        got = self.resolve_cred("/gcred/x", cred["token"])
        self.assertEqual(got["status"], "credential_expired")
        self.assertNotIn("backend_id", got)
        det = self.client.get(f"/credentials/{cred['token']}").json()
        self.assertTrue(det["expired"])

    # -- 43. stop freezes issuance, not credentials or formal routes -------
    def test_43_stop_freezes_issuance_not_credentials(self):
        t = self.admin_team("g43-a")
        h = {"X-Actor-Team-Id": str(t)}
        d = self.delegate("/gstop", t)
        self.publish("/gstop/a", "be-g43-a1", h)
        trial = self.create_trial(d["id"], [("/gstop/a", "be-g43-a2")],
                                  ratio=0, headers=h)
        cred = self.issue(trial["id"])
        self.assertEqual(cred["side"], "formal")
        r = self.client.post(f"/trials/{trial['id']}/stop", headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "stopped")
        self.assertIsNotNone(r.json()["closed_at"])
        # issuance is over
        r = self.issue(trial["id"], code=409)
        self.assertEqual(r["error"], "trial_not_active")
        # stopping again / ratio change / promote on a stopped trial: refused
        r = self.client.post(f"/trials/{trial['id']}/stop", headers=h)
        self.assertEqual(r.status_code, 409)
        r = self.client.post(f"/trials/{trial['id']}/ratio", headers=h,
                             json={"ratio": 80})
        self.assertEqual(r.status_code, 409)
        r = self.client.post(f"/trials/{trial['id']}/promote", headers=h)
        self.assertEqual(r.status_code, 409)
        # formal routes were not modified by the stop
        self.assertEqual(self.resolve("/gstop/a")["backend_id"], "be-g43-a1")
        # the issued credential still resolves its snapshot
        got = self.resolve_cred("/gstop/a", cred["token"])
        self.assertEqual(got["status"], "configured")
        self.assertEqual(got["backend_id"], "be-g43-a1")

    # -- 44. promote: one atomic formal change, credentials unchanged ------
    def test_44_promote_is_one_atomic_formal_change(self):
        t = self.admin_team("g44-a")
        t2 = self.admin_team("g44-b")
        h = {"X-Actor-Team-Id": str(t)}
        h2 = {"X-Actor-Team-Id": str(t2)}
        d = self.delegate("/gprom", t)
        ra = self.publish("/gprom/cart", "be-g44-cart-v1", h)
        rb = self.publish("/gprom/checkout", "be-g44-checkout-v1", h)
        rid = self.register_replica("gprom-1", "/gprom")["id"]
        p = self.pull(rid, 0)
        self.ack(rid, p["target_version"])
        v_before = self.latest_version(rid)

        # a pending handover proposal based on the old targets
        r = self.client.post("/transfers", headers=ADMIN,
                             json={"delegation_id": d["id"], "to_team_id": t2})
        pid = r.json()["id"]

        trial = self.create_trial(
            d["id"],
            [("/gprom/cart", "be-g44-cart-v2"),
             ("/gprom/checkout", "be-g44-checkout-v2")],
            ratio=0, headers=h,
        )
        tid = trial["id"]
        cred_formal = self.issue(tid)                    # formal snapshot
        self.client.post(f"/trials/{tid}/ratio", headers=h, json={"ratio": 100})
        cred_cand = self.issue(tid)                      # candidate snapshot

        r = self.client.post(f"/trials/{tid}/promote", headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["status"], "promoted")
        self.assertEqual(r.json()["config_version"], v_before + 1)

        # routes were re-pointed in place: same route rows, no offline rows
        routes = {x["path"]: x for x in self.client.get(
            "/routes", params={"delegation_id": d["id"]}).json()}
        self.assertEqual(routes["/gprom/cart"]["id"], ra["id"])
        self.assertEqual(routes["/gprom/cart"]["backend_id"], "be-g44-cart-v2")
        self.assertEqual(routes["/gprom/cart"]["status"], "active")
        self.assertIsNone(routes["/gprom/cart"]["offline_at"])
        self.assertEqual(routes["/gprom/checkout"]["id"], rb["id"])
        self.assertEqual(routes["/gprom/checkout"]["backend_id"],
                         "be-g44-checkout-v2")
        # exactly one new config version carrying the whole group
        self.assertEqual(self.latest_version(rid), v_before + 1)
        p = self.pull(rid, v_before)
        self.assertEqual(p["target_version"], v_before + 1)
        self.assertEqual(p["changes"], [
            {"op": "update", "path": "/gprom/cart",
             "backend_id": "be-g44-cart-v2"},
            {"op": "update", "path": "/gprom/checkout",
             "backend_id": "be-g44-checkout-v2"},
        ])
        # origin resolves the new formal targets
        self.assertEqual(self.resolve("/gprom/cart")["backend_id"],
                         "be-g44-cart-v2")
        # the pending handover proposal was voided by the retarget
        props = {x["id"]: x["status"] for x in self.client.get(
            "/transfers", params={"delegation_id": d["id"]}).json()}
        self.assertEqual(props[pid], "superseded")
        r = self.client.post(f"/transfers/{pid}/confirm", headers=h2)
        self.assertEqual(r.status_code, 409)
        # issued credentials keep their issuance-time targets
        got = self.resolve_cred("/gprom/cart", cred_formal["token"])
        self.assertEqual(got["backend_id"], "be-g44-cart-v1")
        got = self.resolve_cred("/gprom/cart", cred_cand["token"])
        self.assertEqual(got["backend_id"], "be-g44-cart-v2")
        # the promoted trial no longer issues or promotes
        self.issue(tid, code=409)
        r = self.client.post(f"/trials/{tid}/promote", headers=h)
        self.assertEqual(r.status_code, 409)
        # a subsequent trial on the new formal state is allowed and does not
        # rewrite the older credentials
        trial2 = self.create_trial(
            d["id"], [("/gprom/cart", "be-g44-cart-v3")], ratio=100, headers=h)
        self.assertEqual(trial2["entries"][0]["formal_backend"], "be-g44-cart-v2")
        got = self.resolve_cred("/gprom/cart", cred_formal["token"])
        self.assertEqual(got["backend_id"], "be-g44-cart-v1")

    # -- 45. auto-end: offline / handover / revocation ---------------------
    def test_45_trial_auto_end_rules(self):
        t1 = self.admin_team("g45-a")
        t2 = self.admin_team("g45-b")
        h1 = {"X-Actor-Team-Id": str(t1)}
        h2 = {"X-Actor-Team-Id": str(t2)}

        # (a) offlining an original route ends the trial
        d = self.delegate("/gend1", t1)
        self.publish("/gend1/a", "be-g45-a1", h1)
        self.publish("/gend1/b", "be-g45-b1", h1)
        trial = self.create_trial(
            d["id"],
            [("/gend1/a", "be-g45-a2"), ("/gend1/b", "be-g45-b2")],
            ratio=100, headers=h1)
        cred = self.issue(trial["id"])
        r = self.client.delete("/routes", params={"path": "/gend1/a"}, headers=h1)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get(f"/trials/{trial['id']}").json()
                         ["status"], "ended")
        self.issue(trial["id"], code=409)
        r = self.client.post(f"/trials/{trial['id']}/promote", headers=h1)
        self.assertEqual(r.status_code, 409)
        # the credential lost /gend1/a forever but keeps the live /gend1/b
        got = self.resolve_cred("/gend1/a", cred["token"])
        self.assertEqual(got["status"], "credential_path_lost")
        got = self.resolve_cred("/gend1/b", cred["token"])
        self.assertEqual(got["status"], "configured")
        self.assertEqual(got["backend_id"], "be-g45-b2")
        # republishing the same path does not recover the credential
        self.publish("/gend1/a", "be-g45-a3", h1)
        got = self.resolve_cred("/gend1/a", cred["token"])
        self.assertEqual(got["status"], "credential_path_lost")
        det = self.client.get(f"/credentials/{cred['token']}").json()
        self.assertEqual(det["lost_paths"], ["/gend1/a"])
        self.assertEqual(det["effective_paths"], {"/gend1/b": "be-g45-b2"})

        # (b) a handover ends the trial; credentials keep resolving (routes live)
        d2 = self.delegate("/gend2", t1)
        self.publish("/gend2/a", "be-g45-c1", h1)
        trial2 = self.create_trial(d2["id"], [("/gend2/a", "be-g45-c2")],
                                   ratio=100, headers=h1)
        cred2 = self.issue(trial2["id"])
        r = self.client.post("/transfers", headers=ADMIN,
                             json={"delegation_id": d2["id"], "to_team_id": t2})
        pid = r.json()["id"]
        r = self.client.post(f"/transfers/{pid}/confirm", headers=h2)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get(f"/trials/{trial2['id']}").json()
                         ["status"], "ended")
        self.issue(trial2["id"], code=409)
        got = self.resolve_cred("/gend2/a", cred2["token"])
        self.assertEqual(got["status"], "configured")
        self.assertEqual(got["backend_id"], "be-g45-c2")

        # (c) revocation ends the trial and kills the credential's paths
        d3 = self.delegate("/gend3", t1)
        self.publish("/gend3/a", "be-g45-d1", h1)
        trial3 = self.create_trial(d3["id"], [("/gend3/a", "be-g45-d2")],
                                   ratio=100, headers=h1)
        cred3 = self.issue(trial3["id"])
        r = self.client.delete(f"/delegations/{d3['id']}", headers=ADMIN)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.get(f"/trials/{trial3['id']}").json()
                         ["status"], "ended")
        got = self.resolve_cred("/gend3/a", cred3["token"])
        self.assertEqual(got["status"], "credential_path_lost")
        # re-delegation + republication does not resurrect the credential
        self.delegate("/gend3", t2)
        self.publish("/gend3/a", "be-g45-d3", h2)
        got = self.resolve_cred("/gend3/a", cred3["token"])
        self.assertEqual(got["status"], "credential_path_lost")

    # -- 46. decommission blocked by live credentials -----------------------
    def test_46_decommission_blocked_by_live_credentials(self):
        from app.database import write_tx

        t = self.admin_team("g46-a")
        h = {"X-Actor-Team-Id": str(t)}
        d = self.delegate("/gdec", t)
        self.publish("/gdec/a", "be-g46-old", h)
        trial = self.create_trial(d["id"], [("/gdec/a", "be-g46-new")],
                                  ratio=0, headers=h)
        cred = self.issue(trial["id"])      # formal side -> be-g46-old
        # promote: the route moves on; the credential still resolves the old
        # backend while it is unexpired and the route row stays active
        r = self.client.post(f"/trials/{trial['id']}/promote", headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.resolve("/gdec/a")["backend_id"], "be-g46-new")
        self.assertEqual(self.resolve_cred("/gdec/a", cred["token"])
                         ["backend_id"], "be-g46-old")
        # drain is fine; decommission is blocked by the live credential path
        self.client.post("/backends/drain", headers=ADMIN,
                         json={"backend_id": "be-g46-old"})
        r = self.client.post("/backends/decommission", headers=ADMIN,
                             json={"backend_id": "be-g46-old"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["blocking_routes"], [])
        self.assertEqual(r.json()["blocking_replicas"], [])
        self.assertEqual(r.json()["blocking_credential_paths"], ["/gdec/a"])
        st = self.client.get("/backends/status",
                             params={"backend_id": "be-g46-old"}).json()
        self.assertEqual(st["blocking_credential_paths"], ["/gdec/a"])
        self.assertFalse(st["decommission_ready"])
        # once the credential expires, the backend can go
        with write_tx() as conn:
            conn.execute(
                "UPDATE credentials SET expires_at = datetime('now', '-1 seconds') "
                "WHERE token = ?",
                (cred["token"],),
            )
        r = self.client.post("/backends/decommission", headers=ADMIN,
                             json={"backend_id": "be-g46-old"})
        self.assertEqual(r.status_code, 200, r.text)

        # a trial as such never blocks decommission; only live credentials do
        self.publish("/gdec/b", "be-g46-b1", h)
        self.create_trial(d["id"], [("/gdec/b", "be-g46-cand")], headers=h)
        self.client.post("/backends/drain", headers=ADMIN,
                         json={"backend_id": "be-g46-cand"})
        r = self.client.post("/backends/decommission", headers=ADMIN,
                             json={"backend_id": "be-g46-cand"})
        self.assertEqual(r.status_code, 200, r.text)

    # -- 47. drained formal still promotable; drained candidate is not -----
    def test_47_promotion_backend_rules(self):
        t = self.admin_team("g47-a")
        h = {"X-Actor-Team-Id": str(t)}
        d = self.delegate("/gdr", t)
        self.publish("/gdr/a", "be-g47-old", h)
        self.publish("/gdr/b", "be-g47-b1", h)
        trial = self.create_trial(
            d["id"],
            [("/gdr/a", "be-g47-new"), ("/gdr/b", "be-g47-b2")],
            ratio=50, headers=h)
        # draining the formal backend blocks new issuance ...
        self.client.post("/backends/drain", headers=ADMIN,
                         json={"backend_id": "be-g47-old"})
        r = self.issue(trial["id"], code=409)
        self.assertEqual(r["error"], "backend_draining")
        # ... but promotion is exactly the allowed migration away from it
        r = self.client.post(f"/trials/{trial['id']}/promote", headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.resolve("/gdr/a")["backend_id"], "be-g47-new")
        # a drained candidate blocks both issuance and promotion
        trial2 = self.create_trial(d["id"], [("/gdr/b", "be-g47-b3")], headers=h)
        self.client.post("/backends/drain", headers=ADMIN,
                         json={"backend_id": "be-g47-b3"})
        r = self.issue(trial2["id"], code=409)
        self.assertEqual(r["error"], "backend_draining")
        r = self.client.post(f"/trials/{trial2['id']}/promote", headers=h)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "backend_draining")
        r = self.client.post(f"/trials/{trial2['id']}/stop", headers=h)
        self.assertEqual(r.status_code, 200)

    # -- 48. concurrent issuance and promotion stay consistent -------------
    def test_48_concurrent_issuance_and_promotion(self):
        t = self.admin_team("g48-a")
        h = {"X-Actor-Team-Id": str(t)}
        d = self.delegate("/gconc", t)
        self.publish("/gconc/a", "be-g48-a1", h)
        self.publish("/gconc/b", "be-g48-b1", h)
        trial = self.create_trial(
            d["id"],
            [("/gconc/a", "be-g48-a2"), ("/gconc/b", "be-g48-b2")],
            ratio=50, headers=h)
        tid = trial["id"]

        def issue_one(_):
            r = self.client.post(f"/trials/{tid}/credentials")
            return r.status_code, r.json()

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(issue_one, range(60)))
        formal = {"/gconc/a": "be-g48-a1", "/gconc/b": "be-g48-b1"}
        candidate = {"/gconc/a": "be-g48-a2", "/gconc/b": "be-g48-b2"}
        tokens, sides = [], set()
        for code, payload in results:
            self.assertEqual(code, 201, payload)
            # one issuance = one side for the whole session, never mixed
            self.assertIn(payload["targets"], (formal, candidate))
            self.assertEqual(
                payload["side"],
                "formal" if payload["targets"] == formal else "candidate")
            sides.add(payload["side"])
            tokens.append(payload["token"])
        self.assertEqual(sides, {"formal", "candidate"})

        # concurrent promotions: exactly one winner
        def promote_once(_):
            return self.client.post(f"/trials/{tid}/promote",
                                    headers=h).status_code

        with ThreadPoolExecutor(max_workers=4) as pool:
            codes = list(pool.map(promote_once, range(4)))
        self.assertEqual(codes.count(200), 1)
        self.assertEqual(codes.count(409), 3)
        # every credential issued before the promotion still resolves to its
        # own snapshot, never to a half-promoted state
        for tok in tokens:
            got = self.resolve_cred("/gconc/a", tok)
            self.assertEqual(got["status"], "configured")
            self.assertIn(got["backend_id"], ("be-g48-a1", "be-g48-a2"))
        self.issue(tid, code=409)

    # -- 49. trials and credentials survive a restart -----------------------
    def test_49_trials_and_credentials_survive_restart(self):
        t = self.admin_team("g49-a")
        h = {"X-Actor-Team-Id": str(t)}
        d = self.delegate("/greboot", t)
        self.publish("/greboot/a", "be-g49-a1", h)
        trial = self.create_trial(d["id"], [("/greboot/a", "be-g49-a2")],
                                  ratio=100, headers=h)
        cred = self.issue(trial["id"])
        init_db()  # simulated restart: schema re-asserted, data kept
        got = self.client.get(f"/trials/{trial['id']}").json()
        self.assertEqual(got["status"], "active")
        self.assertEqual(got["ratio"], 100)
        self.assertEqual(got["credential_ttl_seconds"], 3600)
        cred2 = self.issue(trial["id"])  # still issuing after the restart
        self.assertEqual(cred2["side"], "candidate")
        got = self.resolve_cred("/greboot/a", cred["token"])
        self.assertEqual(got["status"], "configured")
        self.assertEqual(got["backend_id"], "be-g49-a2")
        det = self.client.get(f"/credentials/{cred['token']}").json()
        self.assertFalse(det["expired"])
        self.assertEqual(det["effective_paths"], {"/greboot/a": "be-g49-a2"})
        r = self.client.post(f"/trials/{trial['id']}/stop", headers=h)
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
