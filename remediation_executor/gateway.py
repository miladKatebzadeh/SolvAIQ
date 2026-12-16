"""Single-host gateway. No retry, shell, arbitrary path or automatic recovery."""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import uuid
from threading import BoundedSemaphore
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import contextmanager, closing

from .filesystem import private_ledger_identity, protected_parent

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


def _reject_constant(value):
    raise ValueError("non-finite JSON constant")


def decode(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=_reject_constant)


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
            or set(envelope) != {"version", "epoch", "request_id", "target", "expected_observation", "expires_at"}
            or type(envelope["version"]) is not int or envelope["version"] != 2):
        raise ValueError("invalid envelope")
    epoch = envelope["epoch"]
    if (not isinstance(epoch, str) or len(epoch) != 36 or str(uuid.UUID(epoch)) != epoch
            or uuid.UUID(epoch).version != 4):
        raise ValueError("invalid interlock epoch")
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
    if (state["Paused"] is not False or state["Restarting"] is not False
            or state["OOMKilled"] is not False):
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
        self.path = str(protected_parent(path))
        # Pin the actual file, not just its pathname, for this process lifetime.
        self.identity = private_ledger_identity(self.path)
        with self.connect() as db:
            self._schema(db)

    def assert_current(self):
        try:
            current = private_ledger_identity(self.path)
        except (ValueError, OSError):
            raise RuntimeError("ledger unavailable or unsafe") from None
        if current != self.identity:
            raise RuntimeError("ledger replaced; manual reconciliation required")

    @staticmethod
    def _schema(db):
        columns = db.execute("PRAGMA table_info(attempts)").fetchall()
        if [column[1] for column in columns] != [
                "request_id", "resource", "container_id", "envelope_digest",
                "claimed_at", "status", "finished_at"]:
            raise RuntimeError("unexpected ledger schema")
        unique_columns = set()
        for index in db.execute("PRAGMA index_list(attempts)"):
            if index[2] and not index[4]:
                # Bound the name as data rather than interpolating SQL.
                fields = db.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno",
                                    (index[1],)).fetchall()
                if len(fields) == 1:
                    unique_columns.add(fields[0][0])
        if not {"request_id", "resource", "container_id"}.issubset(unique_columns):
            raise RuntimeError("ledger uniqueness fences missing")

    @staticmethod
    def initialize(path):
        path = protected_parent(path)
        # Never overwrite an existing ledger, including a symlink.
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(str(path))) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""CREATE TABLE attempts (
                request_id TEXT PRIMARY KEY, resource TEXT NOT NULL UNIQUE,
                container_id TEXT NOT NULL UNIQUE, envelope_digest TEXT NOT NULL,
                claimed_at TEXT NOT NULL, status TEXT NOT NULL,
                finished_at TEXT)""")

    @contextmanager
    def connect(self):
        # mode=rw: a missing ledger is never silently recreated.
        self.assert_current()
        with closing(sqlite3.connect(Path(self.path).as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
            self.assert_current()
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
                self.assert_current()
            self.assert_current()

    def claim(self, envelope, current):
        target = envelope["target"]
        digest = hashlib.sha256(json.dumps(envelope, sort_keys=True, separators=(",", ":"),
                                           allow_nan=False).encode()).hexdigest()
        try:
            with self.connect() as db:
                self._schema(db)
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
    def __init__(self, *, token, targets, ledger, provider, enabled_epoch=lambda: None, clock=now):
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
        self.ledger, self.provider, self.enabled_epoch, self.clock = ledger, provider, enabled_epoch, clock
        self._slots = BoundedSemaphore(4)

    def handle(self, envelope, key):
        deadline = validate(envelope, key, self.clock())
        target = envelope["target"]
        if self.targets.get(target["resource"]) != target:
            return 403, {}
        if self.enabled_epoch() != envelope["epoch"]:
            return 503, {}
        current = self.clock()
        if current >= deadline:
            return 503, {}
        if not self.ledger.claim(envelope, current):
            return 409, {}
        rid = envelope["request_id"]
        status = "rejected"
        try:
            observed = project(self.provider.inspect(target["container_id"]), target)
            if (observed == envelope["expected_observation"]
                    and self.enabled_epoch() == envelope["epoch"] and self.clock() < deadline):
                # No automatic retry even if the provider response is lost.
                self.ledger.assert_current()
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
                    if not self._slots.acquire(blocking=False):
                        status = 503
                    else:
                        try:
                            status, reply = self.handle(decode(raw), environ.get("HTTP_IDEMPOTENCY_KEY"))
                        finally:
                            self._slots.release()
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
