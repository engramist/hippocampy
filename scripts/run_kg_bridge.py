#!/usr/bin/env python3
"""
scripts/run_kg_bridge.py — Standalone read-only launcher for Campy's HTTP + MCP + KGview bridge.

Opens `~/.campy/brain.db` (or any `--db <path>` Oxigraph store) in read-only mode
and serves `web/server.py` (including `/mcp` and `/kg/*`) on `127.0.0.1:7799`.

Usage:
    .venv/bin/python scripts/run_kg_bridge.py
    .venv/bin/python scripts/run_kg_bridge.py --db ~/campy-lead/scratch/capture_pilot_v2/store_conv26 --port 7799
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# Ensure repo root is on sys.path
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import uvicorn
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from web.server import create_app

_DEFAULT_KGVIEW_DIST = (
    Path(os.environ["CAMPY_WORKBENCH_DIST"])
    if os.environ.get("CAMPY_WORKBENCH_DIST")
    else None
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Campy HTTP/MCP + KG Workbench read-only bridge")
    parser.add_argument(
        "--db",
        type=Path,
        default=Path.home() / ".campy" / "brain.db",
        help="Path to the Oxigraph store directory (default: ~/.campy/brain.db)",
    )
    parser.add_argument(
        "--kgview-dist",
        type=Path,
        default=_DEFAULT_KGVIEW_DIST,
        help="Optional path to KG Workbench frontend dist/ directory (or set CAMPY_WORKBENCH_DIST) to serve at /workbench/",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=7799, help="Bind port (default: 7799)")
    args = parser.parse_args()

    db_path = args.db.expanduser().resolve()
    if not db_path.exists():
        print(f"ERROR: Oxigraph store not found at {db_path}", file=sys.stderr)
        sys.exit(1)

    db = OxigraphClient(db_path, read_only=True)
    app = create_app(db, config={"server": {"auth": "none"}})
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Rewrite relative ./__data/mcp/* calls from /workbench/ straight to /kg/*
    @app.middleware("http")
    async def _rewrite_workbench_mcp(request, call_next):
        path = request.scope.get("path", "")
        if path.startswith("/workbench/__data/mcp"):
            request.scope["path"] = "/kg" + path[len("/workbench/__data/mcp") :]
        elif path.startswith("/__data/mcp"):
            request.scope["path"] = "/kg" + path[len("/__data/mcp") :]
        return await call_next(request)

    if args.kgview_dist is not None:
        kgview_dist = args.kgview_dist.expanduser().resolve()
        if kgview_dist.is_dir():
            app.mount("/workbench", StaticFiles(directory=str(kgview_dist), html=True), name="kgview")
            print(f"KG Workbench UI available at http://{args.host}:{args.port}/workbench/")
    print(f"Campy KG Workbench bridge serving {db_path} (read-only) at http://{args.host}:{args.port}/kg")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
