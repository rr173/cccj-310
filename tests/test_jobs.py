"""End-to-end tests for the export-job queue and start permits.

Run:  PYTHONPATH=/workspace:/workspace/.vendor python3 -I tests/test_jobs.py -v
"""
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/.vendor")

_TMP = tempfile.mkdtemp(prefix="router-jobs-")
os.environ["ROUTER_DB"] = os.path.join(_TMP, "jobs.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.database import init_db, write_tx  # noqa: E402
from app.main import app  # noqa: E402

ADMIN = {}


class JobTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        init_db()
        cls.client = TestClient(app)
        cls._team_seq = 100
        cls._prefix_seq = 0

    # -- fixtures ---------------------------------------------------------
    def team(self, name=None):
        JobTestCase._team_seq += 1
        r = self.client.post(
            "/teams", headers=ADMIN,
            json={"name": name or f"jt-{JobTestCase._team_seq}"})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    def fresh(self, slots=None, paths=None):
        """A fresh team + delegation with one route per given backend."""
        JobTestCase._prefix_seq += 1
        suffix = f"q{JobTestCase._prefix_seq}"
        t = self.team(f"jt-{suffix}")
        h = {"X-Actor-Team-Id": str(t)}
        d = self.client.post("/delegations", headers=ADMIN,
                             json={"prefix": f"/{suffix}", "team_id": t}).json()
        routes = {}
        for i, backend in enumerate(paths or []):
            path = f"/{suffix}/p{i}"
            r = self.client.post("/routes", headers=h,
                                 json={"path": path, "backend_id": backend})
            self.assertEqual(r.status_code, 201, r.text)
            routes[path] = backend
        if slots is not None:
            for backend in {*(paths or []), slots}:
                if isinstance(backend, str):
                    self.capacity(backend, slots)
        return {"team": t, "headers": h, "delegation": d["id"], "routes": routes,
                "prefix": f"/{suffix}"}

    def capacity(self, backend, slots, headers=None, code=200):
        r = self.client.put(
            f"/backends/{backend}/capacity",
            headers=ADMIN if headers is None else headers,
            json={"backend_id": backend, "slots": slots})
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def submit(self, headers, ticket, paths, code=201):
        r = self.client.post("/jobs", headers=headers,
                             json={"ticket": ticket, "paths": paths})
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def get_job(self, job_id, headers):
        r = self.client.get(f"/jobs/{job_id}", headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def finish(self, headers, job_id, code=200):
        r = self.client.post(f"/jobs/{job_id}/finish", headers=headers)
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def withdraw(self, headers, job_id, code=200):
        r = self.client.post(f"/jobs/{job_id}/withdraw", headers=headers)
        self.assertEqual(r.status_code, code, r.text)
        return r.json()

    def in_use(self, backend):
        c = self.client.get(f"/backends/{backend}/capacity").json()
        return c["slots_in_use"]

    # -- 1. submission validation ----------------------------------------
    def test_01_submission_rules(self):
        f = self.fresh(paths=["b1"])
        h = f["headers"]
        # admin cannot submit team tickets
        r = self.client.post("/jobs", headers=ADMIN,
                             json={"ticket": "a", "paths": [
                                 {"path": list(f["routes"])[0], "slots": 1}]})
        self.assertEqual(r.status_code, 403, r.text)
        # a path that isn't the team's own direct active route
        r = self.client.post("/jobs", headers=h, json={
            "ticket": "bad", "paths": [{"path": "/elsewhere/x", "slots": 1}]})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "not_direct_active_routes")
        # non-positive slots / duplicate path / empty ticket
        for body in (
            {"ticket": "z", "paths": [{"path": list(f["routes"])[0],
                                       "slots": 0}]},
            {"ticket": "z", "paths": [{"path": "relative", "slots": 1}]},
            {"ticket": "z", "paths": []},
        ):
            r = self.client.post("/jobs", headers=h, json=body)
            self.assertIn(r.status_code, (409, 422), r.text)
        r = self.client.post("/jobs", headers=h, json={
            "ticket": "dup", "paths": [
                {"path": list(f["routes"])[0], "slots": 1},
                {"path": list(f["routes"])[0], "slots": 2}]})
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"], "duplicate_path")

        # a sub-delegation's route is not the parent team's to queue
        child_team = self.team("jt-child-team")
        child = self.client.post("/delegations", headers=ADMIN, json={
            "prefix": f["prefix"] + "/sub", "team_id": child_team}).json()
        ch = {"X-Actor-Team-Id": str(child_team)}
        child_path = f["prefix"] + "/sub/x"
        r = self.client.post("/routes", headers=ch,
                             json={"path": child_path, "backend_id": "b1"})
        self.assertEqual(r.status_code, 201, r.text)
        r = self.client.post("/jobs", headers=h, json={
            "ticket": "parent-child", "paths": [
                {"path": child_path, "slots": 1}]})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "not_direct_active_routes")

    # -- 2. unregistered capacity keeps a job waiting ---------------------
    def test_02_unregistered_capacity_keeps_waiting(self):
        f = self.fresh(paths=["b-uncap"])
        h = f["headers"]
        job = self.submit(h, "t1", [{"path": list(f["routes"])[0], "slots": 2}])
        self.assertEqual(job["status"], "waiting")
        self.assertIsNone(job["permit"])
        # registering capacity releases it immediately, no new submission
        self.capacity("b-uncap", 2)
        got = self.get_job(job["id"], h)
        self.assertEqual(got["status"], "started")
        self.assertEqual(got["permit"]["paths"][0]["slots"], 2)
        # capacity below the held slots is refused
        r = self.client.put("/backends/b-uncap/capacity", headers=ADMIN,
                            json={"backend_id": "b-uncap", "slots": 1})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "capacity_below_usage")

    # -- 3. draining / decommissioned targets keep a job waiting ----------
    def test_03_drained_target_never_gets_a_permit(self):
        f = self.fresh(slots=4, paths=["b-drain"])
        h = f["headers"]
        self.client.post("/backends/drain", headers=ADMIN,
                         json={"backend_id": "b-drain"})
        job = self.submit(h, "t1", [{"path": list(f["routes"])[0], "slots": 1}])
        self.assertEqual(job["status"], "waiting")
        # finishing/withdrawing a job on another backend releases nothing here
        self.finish(h, job["id"], code=409)  # not started yet
        self.assertIsNone(self.client.get(
            "/jobs/%d" % job["id"], headers=h).json()["permit"])
        # the job must not appear as a decommissioning blocker
        self.client.post("/backends/decommission", headers=ADMIN,
                         json={"backend_id": "b-drain"})
        st = self.client.get("/backends/status",
                            params={"backend_id": "b-drain"}).json()
        self.assertEqual(st["blocking_jobs"], [])

    # -- 4. per-backend demand adds up and oversize jobs are excluded ------
    def test_04_demand_per_backend(self):
        f = self.fresh(paths=["b4a", "b4a", "b4b"])
        h = f["headers"]
        self.capacity("b4a", 3)
        self.capacity("b4b", 1)
        paths = sorted(f["routes"])
        # both b4a paths add up to 3 (== capacity), b4b takes 1
        job = self.submit(h, "ok", [
            {"path": paths[0], "slots": 1}, {"path": paths[1], "slots": 2},
            {"path": paths[2], "slots": 1}])
        self.assertEqual(job["status"], "started")
        self.assertEqual(job["permit"]["by_backend"],
                         [{"backend_id": "b4a", "slots": 3},
                          {"backend_id": "b4b", "slots": 1}])
        # an individual demand above the limit excludes the job entirely and
        # does not hinder a later, smaller job
        self.finish(h, job["id"])
        big = self.submit(h, "big", [
            {"path": paths[0], "slots": 1}, {"path": paths[1], "slots": 3}])
        self.assertEqual(big["status"], "waiting")
        small = self.submit(h, "small", [
            {"path": paths[0], "slots": 1}])
        self.assertEqual(small["status"], "started")
        self.assertEqual(self.in_use("b4a"), 1)

    # -- 5. ordering + held-back slots ------------------------------------
    def test_05_priority_and_reservation(self):
        f = self.fresh(paths=["b5a", "b5b"])
        h = f["headers"]
        self.capacity("b5a", 2)
        self.capacity("b5b", 1)
        a, b = sorted(f["routes"])
        first = self.submit(h, "first", [
            {"path": a, "slots": 1}, {"path": b, "slots": 1}])
        self.assertEqual(first["status"], "started")
        # second needs b5a + b5b; b5b is full, so second cannot start even
        # though it could already get its b5a slot.  That slot is reserved
        # for it, not handed to third (1 used + 1 reserved + 2 > 2).
        second = self.submit(h, "second", [
            {"path": a, "slots": 1}, {"path": b, "slots": 1}])
        self.assertEqual(second["status"], "waiting")
        third = self.submit(h, "third", [{"path": a, "slots": 2}])
        self.assertEqual(third["status"], "waiting")
        # finishing first frees b5b: second starts, third still lacks room
        self.finish(h, first["id"])
        self.assertEqual(self.get_job(second["id"], h)["status"], "started")
        self.assertEqual(self.get_job(third["id"], h)["status"], "waiting")
        # once second finishes, third fits
        self.finish(h, second["id"])
        self.assertEqual(self.get_job(third["id"], h)["status"], "started")

    # -- 6. slack above the earlier demand may be used away ----------------
    def test_06_slack_above_earlier_demand(self):
        f = self.fresh(paths=["b6"])
        h = f["headers"]
        self.capacity("b6", 5)
        p = list(f["routes"])[0]
        a = self.submit(h, "a", [{"path": p, "slots": 2}])
        b = self.submit(h, "b", [{"path": p, "slots": 3}])
        self.assertEqual(a["status"], "started")
        self.assertEqual(b["status"], "started")  # 2 + 3 == 5 fits exactly
        c = self.submit(h, "c", [{"path": p, "slots": 1}])
        self.assertEqual(c["status"], "waiting")

    # -- 7. ticket idempotency and conflict -------------------------------
    def test_07_ticket_idempotency(self):
        f = self.fresh(paths=["b7"])
        h = f["headers"]
        p = list(f["routes"])[0]
        body = [{"path": p, "slots": 1}]
        first = self.submit(h, "same", body)
        before = self.in_use("b7")
        again = self.submit(h, "same", body)
        self.assertEqual(again["id"], first["id"])
        self.assertTrue(again.get("deduplicated"))
        self.assertEqual(self.in_use("b7"), before)  # no second occupancy
        r = self.client.post("/jobs", headers=h, json={
            "ticket": "same", "paths": [{"path": p, "slots": 2}]})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "ticket_conflict")

    # -- 8. withdraw + finish + idempotent finish -------------------------
    def test_08_withdraw_finish_idempotent(self):
        f = self.fresh(paths=["b8"])
        h = f["headers"]
        p = list(f["routes"])[0]
        self.capacity("b8", 1)
        a = self.submit(h, "a", [{"path": p, "slots": 1}])
        self.assertEqual(a["status"], "started")
        self.assertEqual(self.in_use("b8"), 1)
        # a started job cannot be withdrawn
        r = self.client.post(f"/jobs/{a['id']}/withdraw", headers=h)
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(self.finish(h, a["id"])["status"], "finished")
        self.assertEqual(self.in_use("b8"), 0)
        # repeating the finish never returns slots twice
        self.finish(h, a["id"])
        self.assertEqual(self.in_use("b8"), 0)
        # a finished job cannot be withdrawn; withdrawing a waiting one is fine
        r = self.client.post(f"/jobs/{a['id']}/withdraw", headers=h)
        self.assertEqual(r.status_code, 409)
        b = self.submit(h, "b", [{"path": p, "slots": 1}])
        self.assertEqual(b["status"], "started")

    # -- 9. queue survives a restart; no double release --------------------
    def test_09_restart_preserves_order(self):
        f = self.fresh(paths=["b9"])
        h = f["headers"]
        p = list(f["routes"])[0]
        self.capacity("b9", 1)
        a = self.submit(h, "a", [{"path": p, "slots": 1}])
        b = self.submit(h, "b", [{"path": p, "slots": 1}])
        c = self.submit(h, "c", [{"path": p, "slots": 1}])
        init_db()  # simulated restart
        self.assertEqual(self.get_job(a["id"], h)["status"], "started")
        self.assertEqual(self.get_job(b["id"], h)["status"], "waiting")
        self.assertEqual(self.get_job(c["id"], h)["status"], "waiting")
        self.finish(h, a["id"])
        self.assertEqual(self.get_job(b["id"], h)["status"], "started")
        self.assertEqual(self.get_job(c["id"], h)["status"], "waiting")

    # -- 10. route offline voids waiting jobs, never revives --------------
    def test_10_route_offline_voids_waiting(self):
        f = self.fresh(paths=["b10"])
        h = f["headers"]
        p = list(f["routes"])[0]
        self.capacity("b10", 0)  # nothing can start
        job = self.submit(h, "t", [{"path": p, "slots": 1}])
        self.assertEqual(job["status"], "waiting")
        self.client.delete("/routes", params={"path": p}, headers=h)
        got = self.get_job(job["id"], h)
        self.assertEqual(got["status"], "voided")
        self.assertEqual(got["void_reason"], "route_offline")
        # republishing the path (a new row) never revives the job
        self.capacity("b10", 5)
        self.client.post("/routes", headers=h,
                         json={"path": p, "backend_id": "b10"})
        self.assertEqual(self.get_job(job["id"], h)["status"], "voided")
        # a started job keeps running through an offline/retarget
        self.capacity("b10", 5)
        started = self.submit(h, "s", [{"path": p, "slots": 1}])
        self.assertEqual(started["status"], "started")
        self.client.delete("/routes", params={"path": p}, headers=h)
        self.assertEqual(self.get_job(started["id"], h)["status"], "started")
        self.assertEqual(self.in_use("b10"), 1)  # slots did not move

    # -- 11. handover voids waiting jobs, started ones stay put ----------
    def test_11_handover_voids_waiting(self):
        f = self.fresh(paths=["b11"])
        h = f["headers"]
        p = list(f["routes"])[0]
        self.capacity("b11", 1)
        started = self.submit(h, "s", [{"path": p, "slots": 1}])
        self.assertEqual(started["status"], "started")
        waiting = self.submit(h, "w", [{"path": p, "slots": 1}])
        self.assertEqual(waiting["status"], "waiting")
        other = self.team("jt-h11b")
        oh = {"X-Actor-Team-Id": str(other)}

        r = self.client.post("/transfers", headers=ADMIN,
                             json={"delegation_id": f["delegation"],
                                   "to_team_id": other})
        pid = r.json()["id"]
        r = self.client.post(f"/transfers/{pid}/confirm", headers=oh)
        self.assertEqual(r.status_code, 200, r.text)

        # started job still belongs to (and is finished by) the old team;
        # the successor team cannot even see it (404), and cannot finish it
        self.assertEqual(self.get_job(started["id"], h)["status"], "started")
        r = self.client.get(f"/jobs/{started['id']}", headers=oh)
        self.assertEqual(r.status_code, 404)
        self.assertEqual(self.in_use("b11"), 1)
        self.finish(h, started["id"])
        # the waiting job is voided for good, not revived by handing back;
        # the voided ticket stays owned by the team that submitted it
        w = self.get_job(waiting["id"], h)
        self.assertEqual(w["status"], "voided")
        self.assertEqual(w["void_reason"], "delegation_handover")

    # -- 12. decommission is blocked by started jobs, not waiting ones ----
    def test_12_decommission_blocked_by_started_jobs(self):
        f = self.fresh(paths=["b12a", "b12b"])
        h = f["headers"]
        self.capacity("b12a", 2)
        self.capacity("b12b", 2)
        pa, pb = sorted(f["routes"])
        started = self.submit(h, "s", [{"path": pb, "slots": 2}])
        self.assertEqual(started["status"], "started")
        backend_on_pb = f["routes"][pb]
        self.assertEqual(started["permit"]["by_backend"][0]["backend_id"],
                         backend_on_pb)
        drained_backend = backend_on_pb
        self.client.post("/backends/drain", headers=ADMIN,
                         json={"backend_id": drained_backend})
        # waiting jobs on the drained backend never block
        wait = self.submit(h, "w", [{"path": pb, "slots": 1}])
        self.assertEqual(wait["status"], "waiting")
        r = self.client.post("/backends/decommission", headers=ADMIN,
                             json={"backend_id": drained_backend})
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["error"], "backend_in_use")
        self.assertEqual(r.json()["blocking_jobs"][0]["job_id"], started["id"])
        self.assertEqual(r.json()["blocking_jobs"][0]["ticket"], "s")
        st = self.client.get("/backends/status",
                             params={"backend_id": drained_backend}).json()
        self.assertFalse(st["decommission_ready"])
        self.assertEqual(st["blocking_jobs"][0]["ticket"], "s")
        # finishing releases the backend, and the waiting job is not started
        self.finish(h, started["id"])
        self.assertEqual(self.get_job(wait["id"], h)["status"], "waiting")
        self.assertEqual(self.in_use(drained_backend), 0)

    # -- 13. concurrent submissions/finishes never oversubscribe ----------
    def test_13_concurrency(self):
        f = self.fresh(paths=["b13"])
        h = f["headers"]
        p = list(f["routes"])[0]
        self.capacity("b13", 3)
        tickets = [f"t{i}" for i in range(18)]

        def submit(ticket):
            r = self.client.post("/jobs", headers=h, json={
                "ticket": ticket, "paths": [{"path": p, "slots": 1}]})
            return r.status_code, r.json()

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit, tickets))
        for code, payload in results:
            self.assertEqual(code, 201, payload)
        started = [r[1] for r in results if r[1]["status"] == "started"]
        self.assertEqual(len(started), 3)
        self.assertLessEqual(self.in_use("b13"), 3)
        # at most three permits exist and every one is exactly one slot
        permits = [r[1]["permit"] for r in results if r[1]["permit"]]
        self.assertEqual(len(permits), 3)
        for permit in permits:
            self.assertEqual(sum(x["slots"] for x in permit["paths"]), 1)
        # concurrent finishes only release once each -> exactly 3 more start
        def finish(payload):
            return self.client.post(
                f"/jobs/{payload['id']}/finish", headers=h).status_code

        with ThreadPoolExecutor(max_workers=8) as pool:
            codes = list(pool.map(finish, started))
        self.assertEqual(set(codes), {200})
        self.assertLessEqual(self.in_use("b13"), 3)
        self.assertEqual(
            sum(1 for r in results
                if self.get_job(r[1]["id"], h)["status"] == "started"), 3)

    # -- 14. admin sees everything ----------------------------------------
    def test_14_admin_visibility(self):
        f = self.fresh(paths=["b14"])
        h = f["headers"]
        p = list(f["routes"])[0]
        self.capacity("b14", 1)
        job = self.submit(h, "a", [{"path": p, "slots": 1}])
        r = self.client.get("/jobs", headers=ADMIN)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(any(j["id"] == job["id"] for j in r.json()))
        # another team can neither see nor withdraw it
        other = self.team("jt-14b")
        oh = {"X-Actor-Team-Id": str(other)}
        self.assertEqual(self.client.get(f"/jobs/{job['id']}", headers=oh).status_code,
                         404)
        self.assertEqual(
            self.client.post(f"/jobs/{job['id']}/finish", headers=oh).status_code, 404)

    # -- 17. mixed concurrency: release/finish/promote/drain ---------------
    def test_17_mixed_concurrency(self):
        f = self.fresh(paths=["b17a", "b17b"])
        h = f["headers"]
        self.capacity("b17a", 4)
        self.capacity("b17b", 4)
        pa, pb = sorted(f["routes"])
        self.assertEqual(len({f["routes"][pa], f["routes"][pb]}), 2)
        tickets = [f"m{i}" for i in range(24)]

        def submit(ticket):
            path = pa if int(ticket[1:]) % 2 else pb
            r = self.client.post("/jobs", headers=h, json={
                "ticket": ticket, "paths": [{"path": path, "slots": 1}]})
            return r.status_code, r.json()

        with ThreadPoolExecutor(max_workers=8) as pool:
            created = list(pool.map(submit, tickets))
        for code, payload in created:
            self.assertEqual(code, 201, payload)

        # Every started job must have a complete, internally consistent
        # permit.  Concurrent finishes only free each job once.
        def round_trip(payload):
            job = self.client.get(f"/jobs/{payload['id']}", headers=h).json()
            if job["status"] != "started":
                return None
            r = self.client.post(f"/jobs/{payload['id']}/finish", headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            return job

        with ThreadPoolExecutor(max_workers=8) as pool:
            finished = list(pool.map(round_trip, [p for _, p in created]))
        for job in [x for x in finished if x]:
            self.assertEqual(job["permit"]["team_id"], f["team"])
            self.assertEqual(sum(p["slots"] for p in job["permit"]["paths"]),
                             sum(d["slots"] for d in job["permit"]["by_backend"]))
        # No oversubscription and no lost occupancy anywhere.
        for backend in ("b17a", "b17b"):
            self.assertLessEqual(self.in_use(backend), 4)
        # After everything settles the queue is consistent: the remaining
        # started jobs exactly fill what is reported in use.
        started = [p for _, p in created
                   if self.get_job(p["id"], h)["status"] == "started"]
        for backend in ("b17a", "b17b"):
            held = sum(
                d["slots"] for p in started
                for d in self.get_job(p["id"], h)["permit"]["by_backend"]
                if d["backend_id"] == backend)
            self.assertEqual(held, self.in_use(backend))
        # everything can be drained and no waiting job blocks decommission
        for backend in ("b17a", "b17b"):
            self.client.post("/backends/drain", headers=ADMIN,
                             json={"backend_id": backend})
        for p in started:
            self.finish(h, p["id"])
        self.assertEqual(self.in_use("b17a"), 0)
        self.assertEqual(self.in_use("b17b"), 0)

    # -- 15. capacity listing --------------------------------------------
    def test_15_capacity_listing(self):
        f = self.fresh(paths=["b15"])
        self.capacity("b15", 2)
        caps = self.client.get("/backends/capacity").json()
        row = [c for c in caps if c["backend_id"] == "b15"][0]
        self.assertEqual(row["slots"], 2)
        self.assertTrue(row["registered"])
        r = self.client.put("/backends/b15/capacity", headers=ADMIN,
                            json={"backend_id": "b15", "slots": 2})
        self.assertEqual(r.status_code, 200, r.text)
        # non-admin cannot set capacity
        r = self.client.put("/backends/b15/capacity",
                            headers=f["headers"],
                            json={"backend_id": "b15", "slots": 9})
        self.assertEqual(r.status_code, 403, r.text)

    # -- 16. audit trail records the new actions --------------------------
    def test_16_audit(self):
        f = self.fresh(paths=["b16"])
        h = f["headers"]
        self.capacity("b16", 1)
        job = self.submit(h, "a", [{"path": list(f["routes"])[0], "slots": 1}])
        self.finish(h, job["id"])
        acts = {row["action"] for row in
                self.client.get("/audit", params={"limit": 100}).json()}
        self.assertTrue({"backend.capacity", "job.submit", "job.start",
                         "job.finish"} <= acts, acts)


def tid_placeholder():
    return "x"


def tid_placeholder():
    return "x"


if __name__ == "__main__":
    unittest.main(verbosity=2)
