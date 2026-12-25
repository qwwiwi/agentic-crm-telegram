"""Print every route the application serves as JSON: [[method, path], ...].

Runs with the interpreter and the environment of the API under check, from crm/api.
A route without methods (a mount, a websocket) is listed under the name of its class.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))  # crm/api: python -I leaves it out

from fastapi import routing  # noqa: E402

from app.main import app  # noqa: E402


def main() -> None:
    """Write the list to stdout."""
    # Newer FastAPI keeps an included router as one lazy entry; older ones copy its routes.
    walk = getattr(routing, "iter_route_contexts", None)
    found: list[tuple[str, str]] = []
    for route in walk(app.routes) if walk else app.routes:
        path = getattr(route, "path", None)
        if path is None:
            raise SystemExit(f"a route without a path: {route!r}; teach list_routes.py to read it")
        methods = getattr(route, "methods", None)
        kind = type(getattr(route, "original_route", route)).__name__.upper()
        found += [(method, path) for method in methods or (kind,)]
    sys.stdout.write(json.dumps(sorted(found)) + "\n")


if __name__ == "__main__":
    main()
