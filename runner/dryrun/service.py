"""The job queue: one lab, one rehearsal at a time, results kept on disk.

A job belongs to the Forge installation that asked for it. Another installation gets "not found"
for it, the same answer as for an id that never existed.
"""
import json
import logging
import os
import pathlib
import queue
import re
import secrets
import threading
import time

from . import rehearse as rh
from .change import ChangeError, parse
from .lab import LabError

log = logging.getLogger("dryrun")
JOB_ID_RE = re.compile(r"^[a-f0-9]{24}$")
MAX_QUEUE = 25
MAX_OPEN_PER_INSTALLATION = 2
KEEP_DAYS = 75


class Busy(Exception):
    """Too many runs waiting. The message is safe to return."""


class Service:
    def __init__(self, data_dir: pathlib.Path, lab, rehearse_fn=rh.rehearse, start_worker=True):
        self.dir = pathlib.Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lab = lab
        self.rehearse_fn = rehearse_fn
        self.q: queue.Queue[str] = queue.Queue()
        self.lock = threading.Lock()
        self.jobs: dict[str, dict] = {}
        self._load()
        self.worker = None
        if start_worker:
            self.worker = threading.Thread(target=self._work, name="rehearsal-worker", daemon=True)
            self.worker.start()

    # ---- storage
    def _path(self, job_id: str) -> pathlib.Path:
        return self.dir / f"{job_id}.json"

    def _save(self, job: dict) -> None:
        tmp = self._path(job["id"]).with_suffix(".tmp")
        tmp.write_text(json.dumps(job, sort_keys=True))
        os.replace(tmp, self._path(job["id"]))

    def _load(self) -> None:
        cutoff = time.time() - KEEP_DAYS * 86400
        for p in sorted(self.dir.glob("*.json")):
            try:
                job = json.loads(p.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if job.get("submitted_at", 0) < cutoff:
                p.unlink(missing_ok=True)
                continue
            if job.get("status") == "running":
                job.update(status="error", error="the runner restarted during this rehearsal; run it again")
                self._save(job)
            self.jobs[job["id"]] = job
        for job in sorted(self.jobs.values(), key=lambda j: j["submitted_at"]):
            if job["status"] == "queued":
                self.q.put(job["id"])

    # ---- public API
    def lab_info(self) -> dict:
        inv = self.lab.inventory
        configs = {}
        for router in inv["routers"]:
            p = self.lab.lab_dir / f"{router}.frr.conf" if hasattr(self.lab, "lab_dir") else None
            configs[router] = p.read_text() if p and p.exists() else ""
        return {"name": self.lab.name, "routers": inv["routers"], "hosts": inv["hosts"],
                "loopbacks": inv["loopbacks"], "mgmt_host": inv["mgmt_host"], "configs": configs}

    def validate(self, raw: dict) -> dict:
        change, missing = parse(raw, set(self.lab.inventory["routers"]))
        return {"ok": True, "devices": sorted(change.devices()), "untestable": missing,
                "has_backout": bool(change.backout)}

    def submit(self, caller, raw: dict, ticket: dict) -> dict:
        self.validate(raw)                       # ChangeError goes back to the caller as a 400
        with self.lock:
            open_jobs = [j for j in self.jobs.values() if j["status"] in ("queued", "running")]
            if len(open_jobs) >= MAX_QUEUE:
                raise Busy("the lab is busy; try again in a few minutes")
            mine = [j for j in open_jobs if j["owner"] == caller.installation_id]
            if len(mine) >= MAX_OPEN_PER_INSTALLATION:
                raise Busy("this site already has rehearsals waiting; wait for them to finish")
            job = {"id": secrets.token_hex(12), "owner": caller.installation_id,
                   "ticket": ticket, "change": raw, "status": "queued", "step": "Waiting for the lab",
                   "submitted_at": round(time.time(), 3), "result": None, "error": None}
            self.jobs[job["id"]] = job
            self._save(job)
        self.q.put(job["id"])
        log.info("queued %s", job["id"])
        return self.public(job)

    def get(self, caller, job_id: str) -> dict | None:
        if not JOB_ID_RE.match(job_id or ""):
            return None
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job["owner"] != caller.installation_id:
                return None
            return self.public(job)

    def public(self, job: dict) -> dict:
        out = {k: job[k] for k in ("id", "status", "step", "submitted_at", "ticket", "error")}
        out["result"] = job["result"]
        if job["status"] == "queued":
            waiting = sorted((j for j in self.jobs.values() if j["status"] in ("queued", "running")),
                             key=lambda j: j["submitted_at"])
            out["position"] = next(i for i, j in enumerate(waiting) if j["id"] == job["id"])
        return out

    # ---- worker
    def _set(self, job_id: str, **fields) -> None:
        with self.lock:
            job = self.jobs[job_id]
            job.update(fields)
            self._save(job)

    def run_one(self, job_id: str) -> None:
        job = self.jobs[job_id]
        if job["status"] != "queued":
            return
        self._set(job_id, status="running", started_at=round(time.time(), 3))
        try:
            result = self.rehearse_fn(job["change"], self.lab,
                                      progress=lambda step: self._set(job_id, step=step))
            self._set(job_id, status="done", step="Finished", result=result)
            log.info("done %s %s", job_id, result["verdict"]["status"])
        except ChangeError as e:
            self._set(job_id, status="error", step="Stopped", error=f"the change plan is not valid: {e}")
        except LabError as e:
            self._set(job_id, status="error", step="Stopped", error=f"the lab failed, not your change: {e}")
            log.warning("lab error %s: %s", job_id, e)
        except Exception:                                    # never let one job kill the worker
            log.exception("unexpected error in %s", job_id)
            self._set(job_id, status="error", step="Stopped", error="the runner hit an internal error")

    def _work(self) -> None:
        while True:
            job_id = self.q.get()
            try:
                self.run_one(job_id)
            finally:
                self.q.task_done()
