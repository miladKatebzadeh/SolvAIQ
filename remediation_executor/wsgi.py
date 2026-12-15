"""Explicit factory for a private HTTPS-fronted WSGI deployment.

No startup in Django, Compose, or CI. A deployment must initialize its ledger
and provision a protected enable file before any mutation is possible.
"""
import os
from pathlib import Path

from .gateway import Gateway, Ledger, decode
from .provider import DockerProxy


def create_app():
    token = os.environ["OPSHUB_GATEWAY_SERVER_TOKEN"]
    targets = decode(Path(os.environ["OPSHUB_GATEWAY_TARGETS_FILE"]).read_bytes())
    ledger = Ledger(os.environ["OPSHUB_GATEWAY_LEDGER"])
    provider = DockerProxy(os.environ["OPSHUB_GATEWAY_PROXY_SOCKET"])
    flag = Path(os.environ["OPSHUB_GATEWAY_ENABLE_FILE"])
    if not flag.is_absolute():
        raise ValueError("absolute enable file required")

    def enabled():
        try:
            with flag.open("rb") as stream:
                return stream.read(9) == b"enabled\n"
        except OSError:
            return False

    return Gateway(token=token, targets=targets, ledger=ledger, provider=provider,
                   enabled=enabled)
