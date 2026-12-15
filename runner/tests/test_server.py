import json
import tempfile
import time
import types
import unittest

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

from dryrun import server
from dryrun.auth import FitVerifier
from dryrun.lab import LabError
from dryrun.service import Service
from tests.fakelab import FakeLab

APP = "ari:cloud:ecosystem::app/11111111-2222-3333-4444-555555555555"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeJwks:
    def get_signing_key_from_jwt(self, token):
        return types.SimpleNamespace(key=KEY.public_key())


def fit(installation="inst-A", key=KEY, alg="RS256", **over):
    now = int(time.time())
    claims = {"iss": "forge/invocation-token", "aud": APP, "iat": now, "nbf": now, "exp": now + 60,
              "app": {"id": APP, "installationId": installation, "environment": {"type": "DEVELOPMENT"}},
              "context": {"cloudId": "cloud-1"}, "principal": "acc-1"}
    claims.update(over)
    return "Bearer " + jwt.encode(claims, key, algorithm=alg)


PLAN = {"apply": {"leaf3": {"vtysh": ["router bgp 65103", " neighbor 10.255.1.4 shutdown"]}},
        "backout": {"leaf3": {"vtysh": ["router bgp 65103", " no neighbor 10.255.1.4 shutdown"]}}}


def fake_rehearse(raw, lab, progress):
    progress("Applying the change")
    return {"verdict": {"status": "GO"}, "receipt": "ab" * 32}


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.service = Service(self.tmp.name, FakeLab(), rehearse_fn=fake_rehearse, start_worker=False)
        app = server.create_app(self.service, FitVerifier(APP, jwks_client=FakeJwks()))
        self.client = TestClient(app)

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, path, body, auth=None):
        return self.client.post(path, content=json.dumps(body), headers={"authorization": auth or fit()})

    def test_health_needs_no_token(self):
        self.assertEqual(self.client.get("/healthz").json(), {"ok": True})

    def test_token_failures_are_401(self):
        now = int(time.time())
        bad = {
            "none": None,
            "not bearer": "Basic abc",
            "garbage": "Bearer not.a.jwt",
            "wrong key": fit(key=OTHER_KEY),
            "wrong audience": fit(aud="ari:cloud:ecosystem::app/other"),
            "wrong issuer": fit(iss="someone-else"),
            "expired": fit(exp=now - 120, iat=now - 180, nbf=now - 180),
            "other app id claim": fit(app={"id": "ari:cloud:ecosystem::app/evil", "installationId": "x"}),
            "no installation": fit(app={"id": APP}),
            "alg none": "Bearer " + jwt.encode({"iss": "forge/invocation-token", "aud": APP, "exp": now + 60,
                                                "iat": now, "app": {"id": APP, "installationId": "x"}},
                                               None, algorithm="none"),
            "hs256 with public key": "Bearer " + jwt.encode(
                {"iss": "forge/invocation-token", "aud": APP, "exp": now + 60, "iat": now,
                 "app": {"id": APP, "installationId": "x"}}, "secret", algorithm="HS256"),
            "too long": "Bearer " + "a" * 9000,
        }
        for name, auth in bad.items():
            with self.subTest(name=name):
                headers = {"authorization": auth} if auth else {}
                r = self.client.get("/v1/lab", headers=headers)
                self.assertEqual(r.status_code, 401, r.text)
                self.assertEqual(r.json(), {"error": "invalid Forge invocation token"})

    def test_lab_info(self):
        r = self.client.get("/v1/lab", headers={"authorization": fit()})
        self.assertEqual(r.status_code, 200)
        self.assertIn("leaf3", r.json()["routers"])

    def test_validate(self):
        self.assertEqual(self.post("/v1/validate", {"change": PLAN}).json()["devices"], ["leaf3"])
        r = self.post("/v1/validate", {"change": {"apply": {"leaf1": {"vtysh": ["start-shell"]}}}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("the change plan is not valid", r.json()["error"])
        self.assertEqual(self.post("/v1/validate", {}).status_code, 400)

    def test_text_plan(self):
        r = self.post("/v1/validate", {"text": "APPLY leaf3\nrouter bgp 65103\n neighbor 10.255.1.4 shutdown\n"})
        self.assertEqual((r.status_code, r.json()["has_backout"]), (200, False))
        r = self.post("/v1/validate", {"text": "router bgp 1\n"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("line 1", r.json()["error"])
        r = self.post("/v1/rehearsals", {"text": "APPLY leaf3\nrouter bgp 65103\n"})
        self.assertEqual(r.status_code, 202)

    def test_bad_bodies(self):
        r = self.client.post("/v1/validate", content=b"{nope", headers={"authorization": fit()})
        self.assertEqual((r.status_code, r.json()["error"]), (400, "request body is not valid JSON"))
        r = self.client.post("/v1/validate", content=b"[1]", headers={"authorization": fit()})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/v1/validate", content=b"x" * (70 * 1024), headers={"authorization": fit()})
        self.assertEqual((r.status_code, r.json()["error"]), (400, "request body is too large"))

    def test_submit_run_and_read_back(self):
        r = self.post("/v1/rehearsals", {"change": PLAN, "ticket": {"key": "CHG-7", "summary": "x" * 999,
                                                                    "evil": "<script>"}})
        self.assertEqual(r.status_code, 202, r.text)
        job = r.json()
        self.assertEqual((job["status"], job["position"]), ("queued", 0))
        self.assertEqual(set(job["ticket"]), {"key", "summary"})
        self.assertEqual(len(job["ticket"]["summary"]), 255)
        self.service.run_one(job["id"])
        got = self.client.get(f"/v1/rehearsals/{job['id']}", headers={"authorization": fit()}).json()
        self.assertEqual((got["status"], got["result"]["verdict"]["status"]), ("done", "GO"))
        self.assertNotIn("owner", got)

    def test_other_installation_cannot_read(self):
        job = self.post("/v1/rehearsals", {"change": PLAN}).json()
        r = self.client.get(f"/v1/rehearsals/{job['id']}", headers={"authorization": fit("inst-B")})
        self.assertEqual(r.status_code, 404)
        for bad_id in ["../../etc/passwd", "x", "A" * 24]:
            r = self.client.get(f"/v1/rehearsals/{bad_id}", headers={"authorization": fit()})
            self.assertEqual(r.status_code, 404)

    def test_per_site_limit_is_429(self):
        for _ in range(2):
            self.assertEqual(self.post("/v1/rehearsals", {"change": PLAN}).status_code, 202)
        r = self.post("/v1/rehearsals", {"change": PLAN})
        self.assertEqual(r.status_code, 429)
        self.assertEqual(self.post("/v1/rehearsals", {"change": PLAN}, auth=fit("inst-B")).status_code, 202)

    def test_unknown_route_and_method_are_json(self):
        self.assertEqual(self.client.get("/nope").json(), {"error": "not found"})
        self.assertEqual(self.client.delete("/v1/lab").status_code, 405)


class ServiceTests(unittest.TestCase):
    def test_restart_requeues_waiting_and_fails_running(self):
        with tempfile.TemporaryDirectory() as d:
            s = Service(d, FakeLab(), rehearse_fn=fake_rehearse, start_worker=False)
            caller = types.SimpleNamespace(installation_id="inst-A")
            a = s.submit(caller, PLAN, {})
            b = s.submit(caller, PLAN, {})
            s._set(a["id"], status="running")
            s2 = Service(d, FakeLab(), rehearse_fn=fake_rehearse, start_worker=False)
            self.assertEqual(s2.jobs[a["id"]]["status"], "error")
            self.assertEqual(s2.q.get_nowait(), b["id"])

    def test_lab_error_is_reported_as_lab_not_change(self):
        def boom(raw, lab, progress):
            raise LabError("deploy failed")
        with tempfile.TemporaryDirectory() as d:
            s = Service(d, FakeLab(), rehearse_fn=boom, start_worker=False)
            job = s.submit(types.SimpleNamespace(installation_id="i"), PLAN, {})
            s.run_one(job["id"])
            self.assertEqual(s.jobs[job["id"]]["status"], "error")
            self.assertIn("not your change", s.jobs[job["id"]]["error"])

    def test_crash_does_not_leak_details(self):
        def boom(raw, lab, progress):
            raise RuntimeError("/secret/path exploded")
        with tempfile.TemporaryDirectory() as d:
            s = Service(d, FakeLab(), rehearse_fn=boom, start_worker=False)
            job = s.submit(types.SimpleNamespace(installation_id="i"), PLAN, {})
            with self.assertLogs("dryrun", level="ERROR"):
                s.run_one(job["id"])
            self.assertEqual(s.jobs[job["id"]]["error"], "the runner hit an internal error")


if __name__ == "__main__":
    unittest.main()
