"""Explicit factory for a private HTTPS-fronted WSGI deployment.

No startup in Django, Compose, or CI. A deployment must initialize its ledger
and provision a protected enable file before any mutation is possible.
"""
import os
import uuid
from pathlib import Path

from .gateway import Gateway, Ledger, decode
from .provider import DockerProxy
from .stop_client import StopClient


def matching_epoch(local, remote):
    """Both independent controls must agree. Re-read local after remote I/O."""
    try:
        value = local()
        if value is not None and remote() == value and local() == value:
            return value
    except Exception:
        pass
    return None


def create_app():
    token = os.environ["OPSHUB_GATEWAY_SERVER_TOKEN"]
    targets = decode(Path(os.environ["OPSHUB_GATEWAY_TARGETS_FILE"]).read_bytes())
    ledger = Ledger(os.environ["OPSHUB_GATEWAY_LEDGER"])
    provider = DockerProxy(os.environ["OPSHUB_GATEWAY_PROXY_SOCKET"])
    flag = Path(os.environ["OPSHUB_GATEWAY_ENABLE_FILE"])
    if not flag.is_absolute():
        raise ValueError("absolute enable file required")

    def enabled_epoch():
        try:
            with flag.open("rb") as stream:
                data = stream.read(46)
            if len(data) != 45 or not data.startswith(b"enabled:") or not data.endswith(b"\n"):
                return None
            value = data[8:-1].decode("ascii")
            parsed = uuid.UUID(value)
            return value if str(parsed) == value and parsed.version == 4 else None
        except (OSError, ValueError, UnicodeError):
            return None

    read_token = os.environ['OPSHUB_GATEWAY_STOP_READ_TOKEN']
    if read_token == token:
        raise ValueError('Separate stop-state credential required')
    control = StopClient(os.environ['OPSHUB_GATEWAY_STOP_ORIGIN'], read_token,
                         os.environ.get('OPSHUB_GATEWAY_STOP_CA_FILE'))
    return Gateway(token=token, targets=targets, ledger=ledger, provider=provider,
                   enabled_epoch=lambda: matching_epoch(enabled_epoch, control))
