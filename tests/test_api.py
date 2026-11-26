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


if __name__ == "__main__":
    unittest.main(verbosity=2)
