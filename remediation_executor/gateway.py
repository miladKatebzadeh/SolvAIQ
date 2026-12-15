"""Single-host gateway. No retry, shell, arbitrary path or automatic recovery."""
import hashlib
import hmac
import json
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_BODY = 8192
HEX = re.compile(r"[a-f0-9]{64}\Z")
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,254}\Z")
STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z\Z")
TARGET_KEYS = {"source", "resource", "kind", "environment", "container_id"}
OBS_KEYS = {"status", "running", "restart_count", "health", "started_at",
            "identity_matched", "environment_label_matched", "opt_in_label_matched",
            "execution_authorized"}


def now():
    return datetime.now(timezone.utc)


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def decode(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)


def valid_target(t):
    return (isinstance(t, dict) and set(t) == TARGET_KEYS
            and t["source"] == "docker" and t["kind"] == "restart_container"
            and t["environment"] in ("development", "staging")
            and isinstance(t["resource"], str) and NAME.fullmatch(t["resource"])
            and isinstance(t["container_id"], str) and HEX.fullmatch(t["container_id"]))


def valid_observation(o):
    if not isinstance(o, dict) or set(o) != OBS_KEYS:
        return False
    if not (o["status"] in ("running", "exited")
            and type(o["running"]) is bool and o["running"] == (o["status"] == "running")
            and (o["status"] == "exited" or o["health"] == "unhealthy")
            and o["health"] in (None, "starting", "healthy", "unhealthy")
            and type(o["restart_count"]) is int and 0 <= o["restart_count"] < 2**31
            and isinstance(o["started_at"], str) and STAMP.fullmatch(o["started_at"])
            and all(o[k] is True for k in ("identity_matched", "environment_label_matched",
                                          "opt_in_label_matched"))
            and o["execution_authorized"] is False):
        return False
    try:
        datetime.fromisoformat(o["started_at"].replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def validate(envelope, key, current):
    if (not isinstance(envelope, dict)
            or set(envelope) != {"version", "stop_epoch", "request_id", "target", "expected_observation", "expires_at"}
            or type(envelope["version"]) is not int or envelope["version"] != 2):
        raise ValueError("invalid envelope")
    epoch = envelope["stop_epoch"]
    if (not isinstance(epoch, str) or len(epoch) != 36 or str(uuid.UUID(epoch)) != epoch
            or uuid.UUID(epoch).version != 4):
        raise ValueError("invalid stop epoch")
    rid = envelope["request_id"]
    if (not isinstance(rid, str) or len(rid) != 36
            or str(uuid.UUID(rid)) != rid or uuid.UUID(rid).version != 4 or key != rid):
        raise ValueError("invalid request ID")
    if not valid_target(envelope["target"]) or not valid_observation(envelope["expected_observation"]):
        raise ValueError("invalid scope")
    expires = envelope["expires_at"]
    if not isinstance(expires, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\+00:00", expires):
        raise ValueError("invalid expiry")
    deadline = datetime.fromisoformat(expires)
    if not current < deadline <= current + timedelta(seconds=30):
        raise ValueError("expired or excessive lifetime")
    return deadline


def project(data, target):
    """Independently parse Docker inspect; never trust client identity flags."""
    if data["Id"] != target["container_id"] or data["Name"] != "/" + target["resource"]:
        raise ValueError("identity drift")
    labels = data["Config"]["Labels"]
    if (labels["com.opshub.environment"] != target["environment"]
            or labels["com.opshub.remediation"] != "enabled"):
        raise ValueError("label drift")
    state = data["State"]
    if state["Paused"] is not False or state["Restarting"] is not False:
        raise ValueError("ineligible state")
    health = state.get("Health")
    result = {"status": state["Status"], "running": state["Running"],
              "restart_count": data["RestartCount"],
              "health": None if health is None else health["Status"],
              "started_at": state["StartedAt"], "identity_matched": True,
              "environment_label_matched": True, "opt_in_label_matched": True,
              "execution_authorized": False}
    if not valid_observation(result):
        raise ValueError("ineligible state")
    return result


class Ledger:
    """Permanent request and target fences, with durable claim before provider I/O.

    Use one persistent local database on one gateway host; never reset it to retry.
    A claimed row after a crash is an unknown outcome and remains fenced.
    """
    def __init__(self, path):
        if not Path(path).is_absolute() or str(path) == "/":
            raise ValueError("absolute persistent ledger path required")
        self.path = str(path)
        # Do not silently recreate a missing database on a request.
        if not Path(path).is_file():
            raise ValueError("initialize ledger explicitly")
        with self.connect() as db:
            db.execute("SELECT request_id FROM attempts LIMIT 1").fetchall()

    @staticmethod
    def initialize(path):
        path = Path(path)
        if not path.is_absolute():
            raise ValueError("absolute ledger path required")
        # Exclusive creation; a reset must never be an accidental retry mechanism.
        with path.open("xb"):
            pass
        with sqlite3.connect(str(path)) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""CREATE TABLE attempts (
                request_id TEXT PRIMARY KEY, resource TEXT NOT NULL UNIQUE,
                container_id TEXT NOT NULL UNIQUE, envelope_digest TEXT NOT NULL,
                claimed_at TEXT NOT NULL, status TEXT NOT NULL,
                finished_at TEXT)""")

    def connect(self):
        # mode=rw: if the persistent file disappears, fail closed.
        db = sqlite3.connect(Path(self.path).as_uri() + "?mode=rw", uri=True, timeout=2)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def claim(self, envelope, current):
        target = envelope["target"]
        digest = hashlib.sha256(json.dumps(envelope, sort_keys=True, separators=(",", ":"),
                                           allow_nan=False).encode()).hexdigest()
        try:
            with self.connect() as db:
                db.execute("INSERT INTO attempts VALUES (?, ?, ?, ?, ?, 'claimed', NULL)",
                           (envelope["request_id"], target["resource"], target["container_id"],
                            digest, current.isoformat()))
            return True
        except sqlite3.IntegrityError:
            return False

    def finish(self, rid, status, current):
        with self.connect() as db:
            cursor = db.execute("UPDATE attempts SET status=?, finished_at=? "
                                "WHERE request_id=? AND status='claimed'",
                                (status, current.isoformat(), rid))
            if cursor.rowcount != 1:
                raise RuntimeError("missing claim")


class Gateway:
    def __init__(self, *, token, targets, ledger, provider, enabled=lambda: False, clock=now, stop_epoch=lambda: None):
        if (not isinstance(token, str) or not 32 <= len(token) <= 4096
                or not all(33 <= ord(c) <= 126 for c in token)):
            raise ValueError("dedicated high-entropy token required")
        if (not isinstance(targets, list) or not 1 <= len(targets) <= 100
                or not all(valid_target(t) for t in targets)
                or len({t["resource"] for t in targets}) != len(targets)
                or len({t["container_id"] for t in targets}) != len(targets)):
            raise ValueError("invalid deployment allowlist")
        self.token = ("Bearer " + token).encode("ascii")
        self.targets = {t["resource"]: dict(t) for t in targets}
        self.ledger, self.provider, self.enabled, self.clock = ledger, provider, enabled, clock
        self.stop_epoch = stop_epoch

    def handle(self, envelope, key):
        deadline = validate(envelope, key, self.clock())
        target = envelope["target"]
        if self.targets.get(target["resource"]) != target:
            return 403, {}
        if self.enabled() is not True or self.stop_epoch() != envelope["stop_epoch"]:
            return 503, {}
        if self.clock() >= deadline:
            return 409, {}
        if not self.ledger.claim(envelope, self.clock()):
            return 409, {}
        rid = envelope["request_id"]
        status = "rejected"
        try:
            observed = project(self.provider.inspect(target["container_id"]), target)
            if (observed == envelope["expected_observation"]
                    and self.enabled() is True and self.stop_epoch() == envelope["stop_epoch"]
                    and self.enabled() is True and self.clock() < deadline):
                # No automatic retry even if the provider response is lost.
                status = "unknown"
                self.provider.restart(target["container_id"], deadline)
                status = "submitted"
        except Exception:
            # Any failure after mutation begins is ambiguous; no details to client.
            pass
        self.ledger.finish(rid, status, self.clock())
        if status == "submitted":
            return 202, {"request_id": rid, "status": "accepted"}
        return (409 if status == "rejected" else 503), {}

    def __call__(self, environ, start_response):
        status, reply = 400, {}
        try:
            auth = environ.get("HTTP_AUTHORIZATION", "")
            if (not isinstance(auth, str) or len(auth) > 4103
                    or not hmac.compare_digest(auth.encode("utf-8"), self.token)):
                status = 401
            elif environ.get("PATH_INFO") != "/v1/restart" or environ.get("QUERY_STRING"):
                status = 404
            elif environ.get("REQUEST_METHOD") != "POST":
                status = 405
            elif (environ.get("CONTENT_TYPE") != "application/json"
                  or environ.get("HTTP_CONTENT_ENCODING", "identity").lower() != "identity"
                  or environ.get("HTTP_TRANSFER_ENCODING")):
                status = 415
            else:
                length = int(environ.get("CONTENT_LENGTH", "0"))
                if not 0 < length <= MAX_BODY:
                    status = 413
                else:
                    raw = environ["wsgi.input"].read(length)
                    if len(raw) != length:
                        raise ValueError("incomplete body")
                    status, reply = self.handle(decode(raw), environ.get("HTTP_IDEMPOTENCY_KEY"))
        except (ValueError, TypeError, UnicodeError, RecursionError):
            status = 400
        except Exception:
            status = 503
        body = json.dumps(reply, separators=(",", ":")).encode()
        phrase = {202: "Accepted", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
                  404: "Not Found", 405: "Method Not Allowed", 409: "Conflict",
                  413: "Payload Too Large", 415: "Unsupported Media Type", 503: "Service Unavailable"}
        start_response(f"{status} {phrase[status]}", [("Content-Type", "application/json"),
                       ("Content-Length", str(len(body))), ("Cache-Control", "no-store")])
        return [body]
