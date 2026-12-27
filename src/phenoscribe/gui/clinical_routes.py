"""Same-origin endpoints for the desktop and browser review page."""

import re
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.routing import Mount

from phenoscribe import clinical
from phenoscribe.config import load_config
from phenoscribe.gui import handlers


class Decision(BaseModel):
    revision: int
    index: int
    action: str
    code: str = ""
    note: str = Field("", max_length=1000)


def launch_options():
    folder = handlers.OUTPUT_DIR / "clinical"
    api = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    config = load_config(handlers.CONFIG_PATH)

    @api.middleware("http")
    async def local_only(request: Request, call_next):
        origin = request.headers.get("origin")
        if (request.url.hostname not in {"localhost", "127.0.0.1", "::1", "testserver"}
                or request.headers.get("sec-fetch-site") == "cross-site"
                or (origin and origin != f"{request.url.scheme}://{request.url.netloc}")):
            return JSONResponse({"detail": "Open the review on this computer."}, status_code=403)
        if request.method == "POST" and request.headers.get("x-phenoscribe") != "review":
            return JSONResponse({"detail": "Invalid request."}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        return response

    @api.exception_handler(ValueError)
    def invalid(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @api.get("/")
    def page():
        return FileResponse(Path(__file__).with_name("clinical.html"), media_type="text/html")

    @api.get("/cases")
    def interviews():
        return clinical.cases(folder)

    @api.get("/terms")
    def search(q: str):
        return clinical.lookup(config, q[:120])

    @api.get("/cases/{key}")
    def interview(key: str):
        with clinical.database(folder) as db:
            return clinical.read_case(db, key)

    @api.get("/cases/{key}/audio")
    def audio(key: str):
        name = interview(key)["audio"]
        if not name or not re.fullmatch(r"[a-f0-9]{64}\.wav", name) or not (folder / name).is_file():
            raise HTTPException(404, "Recording unavailable.")
        return FileResponse(folder / name, media_type="audio/wav")

    @api.post("/cases/{key}")
    def save(key: str, decision: Decision):
        return clinical.decide(folder, config, key, **decision.model_dump())

    @api.post("/cases/{key}/export")
    def export(key: str, revision: int):
        data = interview(key)
        if revision != data["revision"]:
            raise ValueError("Reload this interview before exporting.")
        try:
            path = clinical.export_case(data, config, handlers.OUTPUT_DIR)
        except PermissionError as exc:
            raise ValueError("Close the workbook in Excel and try again.") from exc
        return {"name": path.name}

    return {"app_kwargs": {"routes": [Mount("/clinical", app=api)]}, "blocked_paths": [str(folder.resolve())]}
