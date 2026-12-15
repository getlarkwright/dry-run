"""The job queue: one lab, one rehearsal at a time, results kept on disk.

A job belongs to the Forge installation that asked for it. Another installation gets "not found"
for it, the same answer as for an id that never existed.
"""
import hashlib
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
MAX_PER_INSTALLATION_PER_DAY = 30
KEEP_DAYS = 75
MAX_KEPT_JOBS = 3000                 # finished jobs kept on disk and in memory, oldest go first
LAB_FAILED = "the lab failed, not your change; try again in a few minutes"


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
        self.worker_error: str | None = None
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

    def _prune(self) -> None:
        """Drop finished jobs past KEEP_DAYS, then the oldest past MAX_KEPT_JOBS."""
        cutoff = time.time() - KEEP_DAYS * 86400
        with self.lock:
            done = sorted((j for j in self.jobs.values() if j["status"] in ("done", "error")),
                          key=lambda j: j["submitted_at"])
            drop = [j for j in done if j["submitted_at"] < cutoff]
            keep = [j for j in done if j["submitted_at"] >= cutoff]
            drop += keep[:max(0, len(keep) - MAX_KEPT_JOBS)]
            for job in drop:
                self.jobs.pop(job["id"], None)
                self._path(job["id"]).unlink(missing_ok=True)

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
        self._prune()

    def healthy(self) -> bool:
        return self.worker_error is None and (self.worker is None or self.worker.is_alive())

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

    def submit(self, caller, raw: dict, ticket: dict, text: str | None = None) -> dict:
        """Queue a rehearsal. `text` is the plan as typed, when it came as text: its hash goes back
        with the job so the app can check a result belongs to the plan it is showing."""
        text_sha256 = hashlib.sha256(text.encode()).hexdigest() if isinstance(text, str) else None
        self.validate(raw)                       # ChangeError goes back to the caller as a 400
        with self.lock:
            open_jobs = [j for j in self.jobs.values() if j["status"] in ("queued", "running")]
            if len(open_jobs) >= MAX_QUEUE:
                raise Busy("the lab is busy; try again in a few minutes")
            mine = [j for j in open_jobs if j["owner"] == caller.installation_id]
            if len(mine) >= MAX_OPEN_PER_INSTALLATION:
                raise Busy("this site already has rehearsals waiting; wait for them to finish")
            day_ago = time.time() - 86400
            today = sum(1 for j in self.jobs.values()
                        if j["owner"] == caller.installation_id and j["submitted_at"] >= day_ago)
            if today >= MAX_PER_INSTALLATION_PER_DAY:
                raise Busy(f"this site has used its {MAX_PER_INSTALLATION_PER_DAY} rehearsals for "
                           f"the last 24 hours")
            job = {"id": secrets.token_hex(12), "owner": caller.installation_id,
                   "ticket": ticket, "change": raw, "text_sha256": text_sha256,
                   "status": "queued", "step": "Waiting for the lab",
                   "submitted_at": round(time.time(), 3), "result": None, "error": None}
            self._save(job)                      # if this fails, the job never existed
            self.jobs[job["id"]] = job
            reply = self.public(job)
        self.q.put(job["id"])
        log.info("queued %s", job["id"])
        return reply

    def get(self, caller, job_id: str) -> dict | None:
        if not JOB_ID_RE.match(job_id or ""):
            return None
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job["owner"] != caller.installation_id:
                return None
            return self.public(job)

    def public(self, job: dict) -> dict:
        out = {k: job.get(k) for k in ("id", "status", "step", "submitted_at", "ticket", "error",
                                       "text_sha256")}
        out["result"] = job["result"]
        if job["status"] == "queued":
            waiting = sorted((j for j in self.jobs.values() if j["status"] in ("queued", "running")),
                             key=lambda j: j["submitted_at"])
            out["position"] = next((i for i, j in enumerate(waiting) if j["id"] == job["id"]), 0)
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
        except LabError as e:                                # detail to the log, not the user
            log.warning("lab error %s: %s", job_id, e)
            self._set(job_id, status="error", step="Stopped", error=LAB_FAILED)
        except Exception:                                    # never let one job kill the worker
            log.exception("unexpected error in %s", job_id)
            self._set(job_id, status="error", step="Stopped", error="the runner hit an internal error")

    def _work(self) -> None:
        while True:
            job_id = self.q.get()
            try:
                self.run_one(job_id)
                self.worker_error = None
            except Exception as e:      # e.g. the disk is full and even the error could not be saved
                log.exception("worker could not finish %s", job_id)
                self.worker_error = type(e).__name__
                with self.lock:
                    job = self.jobs.get(job_id)
                    if job and job["status"] in ("queued", "running"):
                        job.update(status="error", step="Stopped",
                                   error="the runner could not save this rehearsal; try again later")
            finally:
                self.q.task_done()
            try:
                self._prune()
            except OSError:
                log.exception("prune failed")
