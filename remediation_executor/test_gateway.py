import copy
import io
import json
import sqlite3
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from .gateway import Gateway, Ledger
from .provider import DockerProxy

CID = "a" * 64
TOKEN = "x" * 48
TARGET = {"source": "docker", "kind": "restart_container", "resource": "worker",
          "environment": "staging", "container_id": CID}
STAMP = "2026-01-01T00:00:00.123456789Z"
OBS = {"status": "running", "running": True, "restart_count": 1,
       "health": "unhealthy", "started_at": STAMP, "identity_matched": True,
       "environment_label_matched": True, "opt_in_label_matched": True,
       "execution_authorized": False}
INSPECT = {"Id": CID, "Name": "/worker", "RestartCount": 1,
           "Config": {"Labels": {"com.opshub.environment": "staging",
                                "com.opshub.remediation": "enabled"}},
           "State": {"Status": "running", "Running": True, "Paused": False,
                     "Restarting": False, "StartedAt": STAMP,
                     "Health": {"Status": "unhealthy"}}}


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "ledger.db"
        Ledger.initialize(self.path)
        self.clock = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.enabled = True
        self.epoch = str(uuid.uuid4())
        self.provider = Mock()
        self.provider.inspect.return_value = copy.deepcopy(INSPECT)
        self.app = self.new_app()
        self.payload = {"version": 2, "stop_epoch": self.epoch, "request_id": str(uuid.uuid4()),
                        "target": copy.deepcopy(TARGET), "expected_observation": copy.deepcopy(OBS),
                        "expires_at": (self.clock + timedelta(seconds=20)).isoformat()}

    def new_app(self):
        return Gateway(token=TOKEN, targets=[TARGET], ledger=Ledger(self.path),
                       provider=self.provider, enabled=lambda: self.enabled,
                       clock=lambda: self.clock, stop_epoch=lambda: self.epoch)

    def call(self, payload=None, app=None, raw=None, **changes):
        payload = self.payload if payload is None else payload
        raw = json.dumps(payload).encode() if raw is None else raw
        env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/v1/restart", "QUERY_STRING": "",
               "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(raw)),
               "HTTP_AUTHORIZATION": "Bearer " + TOKEN,
               "HTTP_IDEMPOTENCY_KEY": payload["request_id"], "wsgi.input": io.BytesIO(raw)}
        env.update(changes)
        status = []
        reply = b"".join((app or self.app)(env, lambda s, h: status.append(int(s.split()[0]))))
        return status[0], json.loads(reply)

    def state(self):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT status FROM attempts").fetchall()

    def test_success_and_persistent_replay_fence(self):
        self.assertEqual(self.call(), (202, {"request_id": self.payload["request_id"],
                                             "status": "accepted"}))
        self.assertEqual(self.state(), [("submitted",)])
        self.assertEqual(self.call(app=self.new_app())[0], 409)
        new = copy.deepcopy(self.payload)
        new["request_id"] = str(uuid.uuid4())
        self.assertEqual(self.call(new)[0], 409)
        self.provider.restart.assert_called_once()

    def test_auth_method_route_and_payload(self):
        for changes, status in [
            ({"HTTP_AUTHORIZATION": "Bearer wrong"}, 401),
            ({"PATH_INFO": "/other"}, 404), ({"QUERY_STRING": "t=10"}, 404),
            ({"REQUEST_METHOD": "GET"}, 405), ({"CONTENT_LENGTH": "8193"}, 413),
            ({"HTTP_IDEMPOTENCY_KEY": "wrong"}, 400),
            ({"HTTP_CONTENT_ENCODING": "gzip"}, 415),
        ]:
            with self.subTest(changes=changes):
                self.assertEqual(self.call(**changes)[0], status)
        self.assertEqual(self.call(raw=b'{"version":1,"version":1}')[0], 400)
        self.assertEqual(self.state(), [])
        self.provider.inspect.assert_not_called()

    def test_production_wrong_target_and_expired(self):
        for key, value, expected in [("environment", "production", 400),
                                     ("container_id", "b"*64, 403),
                                     ("resource", "other", 403)]:
            data = copy.deepcopy(self.payload)
            data["target"][key] = value
            self.assertEqual(self.call(data)[0], expected)
        self.clock += timedelta(seconds=21)
        self.assertEqual(self.call()[0], 400)
        self.provider.inspect.assert_not_called()

    def test_stop_before_claim_and_after_inspection(self):
        self.enabled = False
        self.assertEqual(self.call()[0], 503)
        self.assertEqual(self.state(), [])
        self.enabled = True

        def inspect(_):
            self.enabled = False
            return copy.deepcopy(INSPECT)

        self.provider.inspect.side_effect = inspect
        self.assertEqual(self.call()[0], 409)
        self.provider.restart.assert_not_called()
        self.assertEqual(self.state(), [("rejected",)])

    def test_state_drift(self):
        self.provider.inspect.return_value["State"]["StartedAt"] = "2026-01-01T00:00:01Z"
        self.assertEqual(self.call()[0], 409)
        self.provider.restart.assert_not_called()

    def test_healthy_target(self):
        self.provider.inspect.return_value["State"]["Health"]["Status"] = "healthy"
        self.assertEqual(self.call()[0], 409)
        self.provider.restart.assert_not_called()

    def test_deadline_after_inspect(self):
        def inspect(_):
            self.clock += timedelta(seconds=21)
            return copy.deepcopy(INSPECT)
        self.provider.inspect.side_effect = inspect
        self.assertEqual(self.call()[0], 409)
        self.provider.restart.assert_not_called()

    def test_unknown_and_no_retry(self):
        self.provider.restart.side_effect = TimeoutError
        self.assertEqual(self.call()[0], 503)
        self.assertEqual(self.state(), [("unknown",)])
        self.assertEqual(self.call(app=self.new_app())[0], 409)
        self.provider.restart.assert_called_once()

    def test_crash_claim_remains_fenced(self):
        self.assertTrue(Ledger(self.path).claim(self.payload, self.clock))
        self.assertEqual(self.call(app=self.new_app())[0], 409)
        self.assertEqual(self.state(), [("claimed",)])
        self.provider.restart.assert_not_called()

    def test_concurrent_requests(self):
        second = copy.deepcopy(self.payload)
        second["request_id"] = str(uuid.uuid4())
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(lambda p: self.call(p)[0], [self.payload, second]))
        self.assertEqual(sorted(statuses), [202, 409])
        self.provider.restart.assert_called_once()

    def test_missing_ledger_fails_closed(self):
        self.path.unlink()
        self.assertEqual(self.call()[0], 503)
        self.provider.inspect.assert_not_called()

    def test_finish_failure_does_not_ack_or_retry(self):
        with patch.object(self.app.ledger, "finish", side_effect=sqlite3.OperationalError):
            self.assertEqual(self.call()[0], 503)
        self.assertEqual(self.state(), [("claimed",)])
        self.assertEqual(self.call()[0], 409)
        self.provider.restart.assert_called_once()

    def test_adapter_fixed_paths(self):
        proxy = DockerProxy(str(Path(self.tmp.name) / "restricted.sock"))
        with patch.object(proxy, "_request") as request:
            proxy.inspect(CID)
            request.assert_called_once_with("GET", CID, "/json", 200, 2)
            request.reset_mock()
            proxy.restart(CID, datetime.now(timezone.utc) + timedelta(seconds=20))
            request.assert_called_once_with("POST", CID, "/restart", 204, 2)
        with self.assertRaises(ValueError):
            proxy.inspect("../bad")
        with self.assertRaises(ValueError):
            DockerProxy("/var/run/docker.sock")


    def test_stale_stop_epoch_and_legacy_envelope_are_denied(self):
        self.epoch = str(uuid.uuid4())
        self.assertEqual(self.call()[0], 503)
        legacy = copy.deepcopy(self.payload)
        legacy['version'] = 1
        del legacy['stop_epoch']
        self.assertEqual(self.call(legacy)[0], 400)
        self.provider.inspect.assert_not_called()
        self.provider.restart.assert_not_called()

    def test_stop_epoch_changes_during_inspection(self):
        def inspect(_):
            self.epoch = None
            return copy.deepcopy(INSPECT)
        self.provider.inspect.side_effect = inspect
        self.assertEqual(self.call()[0], 409)
        self.provider.restart.assert_not_called()
        self.assertEqual(self.state(), [('rejected',)])
