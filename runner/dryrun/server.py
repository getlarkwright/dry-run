"""The HTTP API that Forge Remote calls. Every /v1 route needs a valid Forge Invocation Token.

Forge Remote reserves 401 for token failures, and any other non-2xx answer must carry a JSON body,
so every error here is JSON and 401 means only "bad token".
"""
import json
import logging
import os
import pathlib

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .auth import AuthError, FitVerifier
from .change import ChangeError, parse_text
from .service import Busy, Service

log = logging.getLogger("dryrun")
MAX_BODY = 64 * 1024
TICKET_KEYS = {"key": 32, "summary": 255, "url": 300}


def _err(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _ticket(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    return {k: str(raw[k])[:n] for k, n in TICKET_KEYS.items() if isinstance(raw.get(k), (str, int))}


def _plan(data: dict) -> dict:
    """The plan from a request: {"text": "..."} (what people type) or {"change": {...}} (JSON)."""
    if "text" in data:
        return parse_text(data["text"])
    return data.get("change")


def create_app(service: Service, verifier: FitVerifier) -> Starlette:
    async def caller_of(request: Request):
        return await run_in_threadpool(verifier.verify, request.headers.get("authorization"))

    async def body_of(request: Request) -> dict:
        length = request.headers.get("content-length")
        if length and (not length.isdigit() or int(length) > MAX_BODY):
            raise ValueError("request body is too large")
        body = bytearray()
        async for chunk in request.stream():          # stop reading as soon as it is too big
            body += chunk
            if len(body) > MAX_BODY:
                raise ValueError("request body is too large")
        data = json.loads(bytes(body) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("request body must be a JSON object")
        return data

    def guarded(handler):
        async def wrapped(request: Request):
            try:
                caller = await caller_of(request)
            except AuthError as e:
                log.info("refused call: %s", e)
                return _err(401, "invalid Forge invocation token")
            try:
                return await handler(request, caller)
            except ChangeError as e:                      # before ValueError: it is one
                return _err(400, f"the change plan is not valid: {e}")
            except json.JSONDecodeError:                  # also a ValueError
                return _err(400, "request body is not valid JSON")
            except ValueError as e:
                return _err(400, str(e))
            except RecursionError:
                return _err(400, "request body is nested too deeply")
            except Busy as e:
                return _err(429, str(e))
            except Exception:                             # Forge wants JSON on every error
                log.exception("unexpected error")
                return _err(500, "internal error")
        return wrapped

    async def health(request: Request):
        ok = service.healthy()
        return JSONResponse({"ok": ok}, status_code=200 if ok else 503)

    async def lab(request: Request, caller):
        return JSONResponse(service.lab_info())

    async def validate(request: Request, caller):
        data = await body_of(request)
        return JSONResponse(service.validate(_plan(data)))

    async def submit(request: Request, caller):
        data = await body_of(request)
        text = data.get("text") if isinstance(data.get("text"), str) else None
        job = await run_in_threadpool(service.submit, caller, _plan(data), _ticket(data.get("ticket")),
                                      text)
        return JSONResponse(job, status_code=202)

    async def status(request: Request, caller):
        job = service.get(caller, request.path_params["job_id"])
        if job is None:
            return _err(404, "no such rehearsal")
        return JSONResponse(job)

    async def not_found(request: Request, exc):
        return _err(404, "not found")

    async def not_allowed(request: Request, exc):
        return _err(405, "method not allowed")

    return Starlette(routes=[
        Route("/healthz", health, methods=["GET"]),
        Route("/v1/lab", guarded(lab), methods=["GET"]),
        Route("/v1/validate", guarded(validate), methods=["POST"]),
        Route("/v1/rehearsals", guarded(submit), methods=["POST"]),
        Route("/v1/rehearsals/{job_id}", guarded(status), methods=["GET"]),
    ], exception_handlers={404: not_found, 405: not_allowed})


def main() -> None:
    import uvicorn
    from .lab import ContainerLab
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    app_id = os.environ["DRYRUN_APP_ID"]
    data_dir = pathlib.Path(os.environ.get("DRYRUN_DATA", "/var/lib/dryrun"))
    lab = ContainerLab(sudo=os.environ.get("DRYRUN_SUDO") == "1")   # clab_admins members need no sudo
    app = create_app(Service(data_dir, lab), FitVerifier(app_id))
    uvicorn.run(app, host=os.environ.get("DRYRUN_BIND", "127.0.0.1"),
                port=int(os.environ.get("DRYRUN_PORT", "8787")), proxy_headers=True,
                forwarded_allow_ips=os.environ.get("DRYRUN_PROXY_IPS", "127.0.0.1"),
                server_header=False, log_level="info")


if __name__ == "__main__":
    main()
