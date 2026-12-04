"""Synthetic, network-disabled adapter for the two preview images."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.staticfiles import StaticFiles
import uvicorn


class SiteFiles(StaticFiles):
    async def get_response(self, path, scope):
        try:
            return await super().get_response(path, scope)
        except HTTPException as error:
            if error.status_code != 404 or "." in Path(path).name or path.split("/")[0] == "api":
                raise
            return await super().get_response("index.html", scope)


def preview():
    lane = os.environ["PREVIEW_APP"]
    if lane == "iagt":
        from app.main import app, database

        @app.on_event("startup")
        def seed_synthetic_library():
            database.upsert_novel("homelab-fixture", "Synthetic Preview Library")
            database.upsert_chapter("homelab-fixture", 1, "Synthetic chapter",
                                    "Fixture original.", None, "Fixture edition.")

        db, table = "/tmp/preview.sqlite", "novels"
    elif lane == "mil":
        db, table = "/tmp/preview.sqlite", "alembic_version"
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True, timeout=60)
        subprocess.run([sys.executable, "scripts/seed.py"], check=True, timeout=60)
        from apps.api.main import app
        app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != "/"]
        app.mount("/", SiteFiles(directory="/app/preview-web", html=True))
    else:
        raise RuntimeError("unknown preview application")

    async def with_health(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/__preview_ready":
            try:
                with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1) as connection:
                    connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchall()
                response = JSONResponse({"ready": True})
            except sqlite3.Error:
                response = JSONResponse({"ready": False}, status_code=503)
            await response(scope, receive, send)
        else:
            await app(scope, receive, send)

    if os.environ.get("PREVIEW_CI_LOOPBACK") == "1":
        # CI smoke uses a loopback listener inside --network none.
        uvicorn.run(with_health, host="127.0.0.1", port=8080, proxy_headers=False, access_log=False)
    else:
        uvicorn.run(with_health, fd=int(os.environ["PREVIEW_LISTEN_FD"]), proxy_headers=False, access_log=False)


if __name__ == "__main__":
    preview()
