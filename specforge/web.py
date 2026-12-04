import asyncio
import contextvars
import json
import logging
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from . import __version__
from .config import LLM_MODES, Settings
from .ingest import SUPPORTED, is_hidden
from .llm import Cancelled, LLMError
from .pipeline import STAGES, build_frd, open_checkpoints
from .store import RunBusy

log = logging.getLogger(__name__)
# Job progress is streamed from INFO records, whichever way the server was started.
logging.getLogger("specforge").setLevel(logging.INFO)

RUNS = Path(__file__).resolve().parent.parent / "runs"
STATIC = Path(__file__).parent / "static"
MAX_FILES = 200
MAX_FILE_MB = 25
MAX_TOTAL_MB = 200
DOWNLOADS = {
    "docx": ("FRD.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "md": ("FRD.md", "text/markdown; charset=utf-8"),
    "json": ("frd.json", "application/json"),
    "full": ("FRD_full.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
}


@dataclass
class Job:
    id: str
    title: str
    files: list[str]
    prepared_by: str = ""
    llm_mode: str = "normal"
    status: str = "queued"  # queued | running | done | error | cancelled
    stage: int = 0
    error: str | None = None
    created: float = field(default_factory=time.time)
    events: list[dict] = field(default_factory=list)
    cancel: threading.Event = field(default_factory=threading.Event)
    run_id: str | None = None

    @property
    def out_dir(self) -> Path:
        return RUNS / self.id / "output"

    def emit(self, **event) -> None:
        self.events.append({**event, "t": time.time()})


# The job whose code is running; the pipeline copies it into the threads that send model requests.
current_job: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_job", default=None)


class JobLogHandler(logging.Handler):
    """Copies log records from one job, whichever of its threads logged them, into that job's event stream."""

    def __init__(self, job: Job):
        super().__init__(logging.INFO)
        self.job = job

    def emit(self, record: logging.LogRecord) -> None:
        if current_job.get() != self.job.id or self.job.cancel.is_set():
            return
        if stage := getattr(record, "stage", None):
            self.job.stage = stage
            _persist(self.job)
        self.job.emit(type="log", level=record.levelname.lower(), message=record.getMessage(), stage=self.job.stage,
                       source=record.name)


jobs: dict[str, Job] = {}
# One job at a time: free-tier models are rate-limited per account, so parallel runs only slow each other down.
executor = ThreadPoolExecutor(max_workers=1)
INTERRUPTED = ("The server stopped while this job was running. Resume continues from the last completed step; "
               "nothing that finished is repeated.")


def _store():
    return open_checkpoints(Settings())


def _persist(job: Job) -> None:
    """Saves the job's state so the job list, results and Resume survive a server restart."""
    store = _store()
    if store is None:
        return
    try:
        store.save_job(job.id, run_id=job.run_id, title=job.title, prepared_by=job.prepared_by,
                       llm_mode=job.llm_mode, files=job.files, status=job.status, stage=job.stage, error=job.error,
                       created=job.created)
    except Exception as e:  # the job itself must not fail because its record could not be saved
        log.warning("Could not save job %s: %s", job.id, e)


def _restore_jobs() -> None:
    """Reloads jobs saved by earlier server processes. Jobs that were queued or running when the server stopped are
    marked as failed; their checkpointed run is resumed with Resume or by uploading the same documents."""
    store = _store()
    if store is None:
        return
    recovered = store.recover_interrupted()
    if recovered:
        log.info("Marked %d interrupted run(s) as resumable", recovered)
    for record in store.jobs():
        if record.id in jobs:
            continue
        job = Job(id=record.id, title=record.title, files=list(record.files or []), prepared_by=record.prepared_by,
                  llm_mode=record.llm_mode, status=record.status, stage=record.stage, error=record.error,
                  created=record.created, run_id=record.run_id)
        if job.status in ("queued", "running"):
            job.status, job.error = "error", INTERRUPTED
            _persist(job)
        jobs[job.id] = job


@asynccontextmanager
async def lifespan(_: FastAPI):
    await asyncio.to_thread(_restore_jobs)
    yield


app = FastAPI(title="SpecForge", version=__version__, lifespan=lifespan)


TERMINAL = ("done", "error", "cancelled")


def _run(job: Job) -> None:
    if job.cancel.is_set():
        return
    current_job.set(job.id)
    handler = JobLogHandler(job)
    logging.getLogger("specforge").addHandler(handler)
    job.status = "running"
    job.emit(type="status", status="running")
    _persist(job)

    def linked(run_id: str) -> None:
        job.run_id = run_id
        _persist(job)

    try:
        # Top-level uploads are passed one by one so a dropped folder keeps its own name in file paths.
        inputs = sorted((RUNS / job.id / "inputs").iterdir())
        build_frd(inputs, job.out_dir, Settings(llm_mode=job.llm_mode), job.title or None, job.cancel,
                  job.prepared_by or None, on_run=linked)
        job.status = "done"
    except Cancelled:
        log.info("Job %s stopped by the user", job.id)
    except RunBusy as e:
        job.status, job.error = "error", f"Not started: {e}."
    except ValueError as e:
        job.status, job.error = "error", str(e)
    except LLMError as e:
        log.error("Job %s failed: %s", job.id, e)
        job.status, job.error = "error", _friendly(e)
    except Exception:
        log.exception("Job %s failed", job.id)
        job.status, job.error = "error", "Something went wrong while generating the document. Please try again."
    finally:
        logging.getLogger("specforge").removeHandler(handler)
        if job.cancel.is_set():
            job.status, job.error = "cancelled", None
        else:
            job.emit(type="status", status=job.status, error=job.error)
        _persist(job)


def _friendly(error: LLMError) -> str:
    text = str(error)
    if "rejected the request" in text:
        return "The analysis service rejected the request. Check the service credentials in the server configuration."
    if "valid" in text and "JSON" in text:
        return "The analysis returned an incomplete result. Please try again."
    if "tokens of context" in text:
        return ("A request was too large for the local model's context window. Completed steps are saved; raise "
                "OLLAMA_NUM_CTX in .env (if the GPU has room) or report this, then Resume.")
    if "not reachable" in text or "Ollama" in text:
        return ("The local model (Ollama) did not respond. Check that Ollama is running, then Resume: completed "
                "steps are saved and are not repeated.")
    return ("The analysis service is at capacity right now. Completed steps are saved, "
            "so Resume in a few minutes continues where this run stopped.")


# Names Windows cannot use for files or folders, whatever the extension.
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def _safe_part(text: str, limit: int, default: str) -> str:
    part = re.sub(r"[^\w\- ]+", "_", text).strip(" ._")[:limit] or default
    return f"_{part}" if part.upper() in _RESERVED else part


def _safe_name(name: str | None) -> str:
    base = Path(name or "").name
    return _safe_part(Path(base).stem, 100, "document") + Path(base).suffix.lower()


def _safe_rel_path(name: str) -> Path | None:
    """Turns a browser-supplied relative path into one that stays inside the job folder.
    Returns None for hidden or temporary files, which are ignored like they are for folders on disk."""
    parts = [p for p in re.split(r"[\\/]+", name) if p not in ("", ".", "..")]
    if not parts or any(is_hidden(p) for p in parts):
        return None
    folders = [_safe_part(p, 80, "folder") for p in parts[:-1][-8:]]
    return Path(*folders, _safe_name(parts[-1]))


def _get(job_id: str) -> Job:
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "Job not found.")
    return job


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/api/config")
def config() -> dict:
    return {"accept": sorted(SUPPORTED), "max_files": MAX_FILES, "max_file_mb": MAX_FILE_MB, "max_total_mb": MAX_TOTAL_MB,
            "ollama_only": Settings().ollama_only,
            "stages": [{"name": name, "description": desc} for name, desc in STAGES]}


@app.post("/api/jobs", status_code=201)
async def create_job(files: list[UploadFile] = File(...), paths: list[str] = Form([]),
                     title: str = Form(""), prepared_by: str = Form(""), llm_mode: str = Form("normal")) -> dict:
    """Accepts individual files and whole folders. `paths` carries each file's relative path
    (for example "Specs/Billing/rules.pdf"), in the same order as `files`."""
    if llm_mode not in LLM_MODES:
        raise HTTPException(400, "Choose the normal or Ollama-only LLM mode.")
    if len(files) > MAX_FILES:
        raise HTTPException(400, f"Upload at most {MAX_FILES} files.")
    if paths and len(paths) != len(files):
        raise HTTPException(400, "Each uploaded file needs exactly one path.")
    job_id = uuid.uuid4().hex[:12]
    inputs = RUNS / job_id / "inputs"
    inputs.mkdir(parents=True)
    names: list[str] = []
    total = 0
    try:
        for i, upload in enumerate(files):
            # Unsupported types are stored too: the shared pipeline records them as skipped, as it does for the CLI.
            rel = _safe_rel_path(paths[i] if paths else upload.filename or "")
            if rel is None:
                continue
            data = await upload.read(MAX_FILE_MB * 1024 * 1024 + 1)
            if len(data) > MAX_FILE_MB * 1024 * 1024:
                raise HTTPException(413, f"{rel.as_posix()} is larger than {MAX_FILE_MB} MB.")
            total += len(data)
            if total > MAX_TOTAL_MB * 1024 * 1024:
                raise HTTPException(413, f"The upload is larger than {MAX_TOTAL_MB} MB in total.")
            dest, n = inputs / rel, 2
            while dest.exists():
                dest, n = inputs / rel.parent / f"{rel.stem} ({n}){rel.suffix}", n + 1
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            names.append(dest.relative_to(inputs).as_posix())
        if not names:
            raise HTTPException(400, "No files to process.")
    except HTTPException:
        shutil.rmtree(RUNS / job_id, ignore_errors=True)
        raise

    job = Job(id=job_id, title=title.strip()[:120], files=names, prepared_by=prepared_by.strip()[:120],
              llm_mode=llm_mode)
    jobs[job_id] = job
    _enqueue(job)
    return {"id": job_id}


def _enqueue(job: Job) -> None:
    ahead = sum(j.status in ("queued", "running") for j in jobs.values() if j is not job)
    job.emit(type="status", status="queued", ahead=ahead)
    _persist(job)
    executor.submit(_run, job)


@app.post("/api/jobs/{job_id}/resume")
def resume_job(job_id: str) -> dict:
    """Runs a failed, stopped or interrupted job again from its saved inputs. Completed stages and model requests
    are restored from the checkpoints, so only the unfinished work runs."""
    job = _get(job_id)
    if job.status not in ("error", "cancelled"):
        raise HTTPException(409, "Only a failed or stopped job can be resumed.")
    if not (RUNS / job.id / "inputs").is_dir():
        raise HTTPException(410, "This job's uploaded files are no longer on the server; upload them again.")
    job.status, job.error, job.stage = "queued", None, 0
    job.cancel = threading.Event()
    job.events = []
    _enqueue(job)
    return {"id": job.id}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    job = _get(job_id)
    result = {"id": job.id, "title": job.title, "files": job.files, "status": job.status, "stage": job.stage,
              "error": job.error, "created": job.created,
              "resumable": job.status in ("error", "cancelled") and (RUNS / job.id / "inputs").is_dir()}
    if job.status == "done":
        result["frd"] = json.loads((job.out_dir / "frd.json").read_text(encoding="utf-8"))
        result["preview"] = (job.out_dir / "preview.html").read_text(encoding="utf-8")
        result["full"] = (job.out_dir / "FRD_full.docx").exists()
    return result


@app.get("/api/jobs/{job_id}/events")
async def job_events(job_id: str, request: Request) -> StreamingResponse:
    job = _get(job_id)
    try:
        start = int(request.headers.get("last-event-id", "-1")) + 1
    except ValueError:
        start = 0

    async def stream():
        i = start
        while not await request.is_disconnected():
            while i < len(job.events):
                yield f"id: {i}\ndata: {json.dumps(job.events[i])}\n\n"
                i += 1
            if job.status in TERMINAL:
                # The job may have ended before this connection, or before a server restart (which leaves its event
                # list empty): always end with its final status, so the page leaves its progress view instead of
                # reconnecting forever. No id, so a reconnect does not skip events.
                yield f"data: {json.dumps({'type': 'status', 'status': job.status, 'error': job.error})}\n\n"
                break
            await asyncio.sleep(0.4)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict:
    job = _get(job_id)
    if job.status not in TERMINAL:
        # The worker stops at its next checkpoint; the user sees the run as stopped straight away.
        job.cancel.set()
        job.status = "cancelled"
        job.emit(type="status", status="cancelled")
        _persist(job)
    # A job that already ended (finished, failed, or interrupted by a server restart) is reported as it is.
    return {"status": job.status, "error": job.error}


@app.get("/api/jobs/{job_id}/download/{fmt}")
def download(job_id: str, fmt: str) -> FileResponse:
    job = _get(job_id)
    if fmt not in DOWNLOADS:
        raise HTTPException(404, "Unknown format.")
    if job.status != "done":
        raise HTTPException(409, "The FRD is not ready yet.")
    filename, media_type = DOWNLOADS[fmt]
    if not (job.out_dir / filename).exists():
        raise HTTPException(404, "This run has no such file.")
    stem = re.sub(r"[^\w\-]+", "-", job.title or "FRD").strip("-") or "FRD"
    download_name = filename if stem == "FRD" else f"{stem}-{filename}"
    return FileResponse(job.out_dir / filename, media_type=media_type, filename=download_name)


def main() -> None:
    import argparse

    import uvicorn
    from rich.console import Console
    from rich.logging import RichHandler

    p = argparse.ArgumentParser(prog="specforge.web", description="Run the SpecForge web UI.")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s", datefmt="[%X]",
                        handlers=[RichHandler(console=Console(emoji=False), show_path=False, markup=False)])
    for name in ("httpx", "httpx2"):
        logging.getLogger(name).setLevel(logging.WARNING)
    print(f"SpecForge UI: http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
