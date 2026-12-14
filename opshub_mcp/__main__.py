"""Launch via python -m opshub_mcp from a trusted local MCP host."""
import logging
import sys

from .config import Config
from .live_config import LiveConfig
from .connectors import LiveConnectors
from .server import create_server
from .store import Store


def main():
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    try:
        config = Config.from_env()
        store = Store(config)
        live_config = LiveConfig.from_env(config.incident_ids)
        live = LiveConnectors(store, live_config) if live_config.bindings else None
        # Fail before serving tools if reader access is not usable.
        with store.cursor() as cursor:
            cursor.execute('SELECT id FROM public.incidents_incident LIMIT 0')
    except (ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    create_server(store, live).run(transport='stdio')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
