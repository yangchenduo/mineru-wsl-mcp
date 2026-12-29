"""Local MinerU stdio MCP server (WSL2 + zero idle VRAM + async Submit/Poll).

Features:
- Cold-start on demand (0 GB VRAM used when idle).
- Dynamic path lookup via env vars (no hardcoded username).
- Smart tier routing: 'auto' chooses 'flash' for native Office/text files and 'basic' for PDFs/images.
- Sync tool (`parse_document`) for fast tiers within MCP client timeouts (e.g., 3-minute limits).
- Async Submit+Poll tools (`submit_parse_job` / `get_parse_job` / `cancel_parse_job`) for heavy
  'standard' / 'advanced' runs (vLLM cold start) or large directories.
- Automatic Windows -> WSL path conversion and strict stdout isolation for clean JSON-RPC.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer


def _resolve_mineru_kit() -> str:
    env_val = os.environ.get("MINERU_KIT", "").strip()
    if env_val:
        return env_val
    # Prefer the sibling venv binary (works for any user/venv location)
    sibling = Path(sys.executable).resolve().parent / "mineru-kit"
    if sibling.is_file():
        return str(sibling)
    default_venv = Path.home() / "mineru_env" / "bin" / "mineru-kit"
    if default_venv.is_file():
        return str(default_venv)
    return shutil.which("mineru-kit") or str(default_venv)


MINERU_KIT = _resolve_mineru_kit()
MODELS_DIR = Path(os.environ.get("MINERU_MODELS_DIR", str(Path.home() / ".mineru" / "models")))
DEFAULT_OUTPUT_DIR = Path(os.environ.get("MINERU_OUTPUT_DIR", str(Path.home() / "mineru_outputs")))
JOBS_DIR = DEFAULT_OUTPUT_DIR / ".jobs"
JOB_TTL_SECONDS = int(os.environ.get("MINERU_JOB_TTL_SECONDS", str(24 * 3600)))

VALID_SYNC_TIERS = ("auto", "flash", "basic", "standard", "advanced")
VALID_RUN_TIERS = ("flash", "basic", "standard", "advanced")
VALID_FORMATS = ("markdown", "middle_json", "zip")
VALID_OCR_MODES = ("auto", "txt", "ocr")

NATIVE_FLASH_EXTS = {
    ".ppt", ".pptx", ".doc", ".docx", ".xls", ".xlsx",
    ".odt", ".odp", ".ods", ".epub", ".html", ".htm",
    ".csv", ".txt", ".md", ".rtf",
}

_WIN_DRIVE_RE = re.compile(r"^([a-zA-Z]):[\\/](.*)$")
_WSL_UNC_RE = re.compile(r"^\\\\(?:wsl\.localhost|wsl\$)\\[^\\]+\\(.*)$", re.IGNORECASE)
_JOB_ID_RE = re.compile(r"^[a-f0-9]{16}$")

mcp = MCPServer(
    name="mineru-local",
    instructions=(
        "Local MinerU 4.5 document parser running on demand in WSL2 (NVIDIA GPU). "
        "Zero VRAM is used when idle. "
        "1) For fast synchronous parsing, call `parse_document` with tier='auto' (picks 'flash' for "
        "native Office/text files and 'basic' PyTorch small models for PDFs/images, avoiding vLLM cold start "
        "and MCP client 3-minute timeouts). "
        "2) For heavy 'standard'/'advanced' parsing (vLLM ~2-3 min cold start), scanned multi-page PDFs, "
        "or large directories, call `submit_parse_job` and poll `get_parse_job` until status is 'completed'. "
        "Windows paths like D:\\docs\\file.pdf are converted automatically to /mnt/d/docs/file.pdf."
    ),
    log_level="WARNING",
)


def _to_wsl_path(raw_path: str) -> Path:
    """Convert Windows drive paths, WSL UNC paths, or ~ paths into a WSL Path."""
    p = raw_path.strip().strip('"').strip("'")
    if not p:
        raise ValueError("Path must not be empty.")

    unc_match = _WSL_UNC_RE.match(p)
    if unc_match:
        linux_rel = unc_match.group(1).replace("\\", "/")
        return Path("/" + linux_rel.lstrip("/"))

    drive_match = _WIN_DRIVE_RE.match(p)
    if drive_match:
        drive = drive_match.group(1).lower()
        rest = drive_match.group(2).replace("\\", "/")
        return Path(f"/mnt/{drive}/{rest}")

    if len(p) == 2 and p[1] == ":" and p[0].isalpha():
        return Path(f"/mnt/{p[0].lower()}")

    return Path(os.path.expanduser(p))


def _tail(text: str, max_chars: int = 2000) -> str:
    text = (text or "").strip()
    if len(text) <= max_chars:
        return text
    return "...(truncated)...\n" + text[-max_chars:]


def _format_ext(output_format: str) -> str:
    if output_format == "markdown":
        return ".md"
    if output_format == "middle_json":
        return ".json"
    return ".zip"


def _resolve_tier(src: Path, tier: str) -> str:
    if tier != "auto":
        return tier
    if src.is_file() and src.suffix.lower() in NATIVE_FLASH_EXTS:
        return "flash"
    return "basic"


def _build_cmd(
    src: Path,
    dst: Path,
    tier: str,
    output_format: str,
    pages: str,
    ocr_mode: str,
    disable_image_analysis: bool,
) -> list[str]:
    cmd = [
        MINERU_KIT,
        "parse",
        str(src),
        "-o",
        str(dst),
        "--tier",
        tier,
        "--format",
        output_format,
        "--pages",
        pages,
        "--ocr-mode",
        ocr_mode,
    ]
    if disable_image_analysis:
        cmd.append("--disable-image-analysis")
    return cmd


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _cleanup_old_jobs() -> None:
    if not JOBS_DIR.is_dir():
        return
    now = time.time()
    for entry in JOBS_DIR.iterdir():
        if not entry.is_dir():
            continue
        meta_path = entry / "meta.json"
        try:
            mtime = meta_path.stat().st_mtime if meta_path.exists() else entry.stat().st_mtime
            if now - mtime <= JOB_TTL_SECONDS:
                continue
            if meta_path.exists():
                meta = _read_json(meta_path)
                if meta.get("status") == "running" and _pid_alive(meta.get("runner_pid")):
                    continue
            shutil.rmtree(entry, ignore_errors=True)
        except Exception:
            continue


def _idempotency_key(
    src: Path,
    tier: str,
    output_format: str,
    pages: str,
    ocr_mode: str,
    disable_image_analysis: bool,
) -> str:
    payload = json.dumps(
        [str(src), tier, output_format, pages, ocr_mode, bool(disable_image_analysis)],
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _format_output_result(
    dst: Path,
    output_format: str,
    max_inline_chars: int,
    *,
    temp_dir: str | None = None,
    explicit_output: bool = True,
    fallback_dir: Path | None = None,
    stem: str = "output",
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if dst.is_dir():
        files = sorted(str(p.relative_to(dst)) for p in dst.rglob("*") if p.is_file())
        out["output_path"] = str(dst)
        out["file_count"] = len(files)
        out["files"] = files[:100]
        return out

    if output_format == "zip":
        out["output_path"] = str(dst)
        out["size_bytes"] = dst.stat().st_size if dst.exists() else 0
        return out

    if not dst.exists():
        ext = _format_ext(output_format)
        candidates = list(dst.parent.glob(f"*{ext}")) if dst.parent.is_dir() else []
        if candidates:
            dst = candidates[0]
        else:
            return {
                "status": "error",
                "error": f"mineru-kit finished cleanly, but expected output was not found: {dst}",
            }

    text = dst.read_text(encoding="utf-8", errors="replace")
    out["total_chars"] = len(text)

    if len(text) <= max_inline_chars:
        out["truncated"] = False
        out["content"] = text
        if explicit_output:
            out["output_path"] = str(dst)
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
    else:
        if temp_dir:
            target_dir = fallback_dir or DEFAULT_OUTPUT_DIR
            target_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            saved = target_dir / f"{stem}_{stamp}{_format_ext(output_format)}"
            shutil.copy2(dst, saved)
            shutil.rmtree(temp_dir, ignore_errors=True)
            out["output_path"] = str(saved)
        else:
            out["output_path"] = str(dst)
        out["truncated"] = True
        out["content"] = text[:max_inline_chars] + "\n...(truncated; read output_path for full content)..."

    return out


def _run_job_worker(job_id: str) -> int:
    """Detached background runner: executes mineru-kit and atomically updates meta.json."""
    job_dir = JOBS_DIR / job_id
    meta_path = job_dir / "meta.json"
    stdout_path = job_dir / "stdout.log"
    stderr_path = job_dir / "stderr.log"

    meta = _read_json(meta_path)
    cmd = meta["cmd"]
    start_ts = time.time()
    meta["status"] = "running"
    meta["started_at"] = start_ts
    meta["runner_pid"] = os.getpid()
    _write_json_atomic(meta_path, meta)

    child: subprocess.Popen[str] | None = None

    def _handle_term(signum: int, _frame: Any) -> None:
        if child is not None and child.poll() is None:
            try:
                child.terminate()
                child.wait(timeout=5)
            except Exception:
                try:
                    child.kill()
                except Exception:
                    pass
        cur = _read_json(meta_path)
        cur["status"] = "cancelled"
        cur["finished_at"] = time.time()
        cur["elapsed_seconds"] = round(time.time() - start_ts, 2)
        cur["error"] = f"Cancelled by signal {signum}."
        _write_json_atomic(meta_path, cur)
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, _handle_term)

    try:
        with stdout_path.open("w", encoding="utf-8") as fout, stderr_path.open("w", encoding="utf-8") as ferr:
            child = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=fout,
                stderr=ferr,
                text=True,
            )
            meta = _read_json(meta_path)
            meta["child_pid"] = child.pid
            _write_json_atomic(meta_path, meta)
            rc = child.wait()

        cur = _read_json(meta_path)
        if cur.get("status") != "cancelled":
            cur["returncode"] = rc
            cur["finished_at"] = time.time()
            cur["elapsed_seconds"] = round(time.time() - start_ts, 2)
            cur["status"] = "completed" if rc == 0 else "failed"
            _write_json_atomic(meta_path, cur)
        return rc
    except SystemExit:
        raise
    except Exception as exc:
        cur = _read_json(meta_path)
        cur["status"] = "failed"
        cur["finished_at"] = time.time()
        cur["elapsed_seconds"] = round(time.time() - start_ts, 2)
        cur["error"] = str(exc)
        _write_json_atomic(meta_path, cur)
        return 1


@mcp.tool()
def mineru_status() -> dict[str, Any]:
    """Check local MinerU installation, version, and downloaded models without allocating GPU memory."""
    kit_exists = Path(MINERU_KIT).is_file()
    version = None
    error = None

    if kit_exists:
        try:
            proc = subprocess.run(
                [MINERU_KIT, "--version"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0:
                version = proc.stdout.strip()
            else:
                error = _tail(proc.stderr or proc.stdout, 500)
        except Exception as exc:
            error = str(exc)
    else:
        error = f"mineru-kit not found at {MINERU_KIT}"

    models = []
    if MODELS_DIR.is_dir():
        models = sorted(
            p.name for p in MODELS_DIR.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        )

    return {
        "status": "ok" if kit_exists and not error else "error",
        "mineru_kit": MINERU_KIT,
        "version": version,
        "models_dir": str(MODELS_DIR),
        "downloaded_models": models,
        "default_output_dir": str(DEFAULT_OUTPUT_DIR),
        "mode": "cold_start_stdio_zero_idle_vram_with_async_jobs",
        "error": error,
    }


@mcp.tool()
def parse_document(
    input_path: str,
    output_path: str = "",
    tier: str = "auto",
    output_format: str = "markdown",
    pages: str = "all",
    ocr_mode: str = "auto",
    disable_image_analysis: bool = False,
    max_inline_chars: int = 30000,
    timeout_seconds: int = 160,
) -> dict[str, Any]:
    """Synchronously parse a document with local MinerU (best for fast 'flash' and 'basic' tiers).

    For heavy 'standard' / 'advanced' tiers (vLLM cold start ~2-3 min) or large directories,
    prefer `submit_parse_job` + `get_parse_job` so MCP client timeouts (often 3m) are never hit.

    Args:
        input_path: File or directory path (supports Windows paths like D:\\a\\b.pdf or WSL paths).
        output_path: Optional output file or directory path. When omitted, short text results are
            returned inline and large/zip/directory outputs are saved under ~/mineru_outputs.
        tier: 'auto' (default: 'flash' for Office/text, 'basic' for PDF/images), 'flash', 'basic',
            'standard', or 'advanced'.
        output_format: 'markdown', 'middle_json' (LLM-friendly structured JSON with bboxes), or 'zip'.
        pages: PDF page range such as '1-5,8', 'r3-r1', or 'all'.
        ocr_mode: 'auto', 'txt', or 'ocr'.
        disable_image_analysis: Set True to skip image analysis for faster parsing.
        max_inline_chars: Max characters to inline directly in the tool response.
        timeout_seconds: Subprocess timeout in seconds (kept below 180s MCP deadline by default).
    """
    if tier not in VALID_SYNC_TIERS:
        return {"status": "error", "error": f"Invalid tier '{tier}'. Choose one of {VALID_SYNC_TIERS}."}
    if output_format not in VALID_FORMATS:
        return {"status": "error", "error": f"Invalid output_format '{output_format}'. Choose one of {VALID_FORMATS}."}
    if ocr_mode not in VALID_OCR_MODES:
        return {"status": "error", "error": f"Invalid ocr_mode '{ocr_mode}'. Choose one of {VALID_OCR_MODES}."}

    try:
        src = _to_wsl_path(input_path)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    if not src.exists():
        return {"status": "error", "error": f"Input path does not exist in WSL: {src}"}

    resolved_tier = _resolve_tier(src, tier)
    is_dir_input = src.is_dir()
    temp_dir: str | None = None
    explicit_output = bool(output_path.strip())

    if explicit_output:
        try:
            dst = _to_wsl_path(output_path)
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}
        if is_dir_input:
            dst.mkdir(parents=True, exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
    else:
        if is_dir_input or output_format == "zip":
            DEFAULT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            if is_dir_input:
                dst = DEFAULT_OUTPUT_DIR / f"{src.name}_{stamp}"
                dst.mkdir(parents=True, exist_ok=True)
            else:
                dst = DEFAULT_OUTPUT_DIR / f"{src.stem}_{stamp}.zip"
        else:
            temp_dir = tempfile.mkdtemp(prefix="mineru_mcp_")
            dst = Path(temp_dir) / f"{src.stem}{_format_ext(output_format)}"

    cmd = _build_cmd(src, dst, resolved_tier, output_format, pages, ocr_mode, disable_image_analysis)

    start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
        return {
            "status": "error",
            "error": (
                f"mineru-kit timed out after {timeout_seconds}s (tier='{resolved_tier}'). "
                "Use `submit_parse_job` + `get_parse_job` for heavy tiers or large documents."
            ),
            "input_path": str(src),
            "tier": resolved_tier,
        }
    except Exception as exc:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
        return {"status": "error", "error": str(exc), "input_path": str(src)}

    elapsed = round(time.monotonic() - start, 2)

    if proc.returncode != 0:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
        return {
            "status": "error",
            "returncode": proc.returncode,
            "elapsed_seconds": elapsed,
            "input_path": str(src),
            "tier": resolved_tier,
            "output_format": output_format,
            "error": _tail(proc.stderr or proc.stdout),
        }

    result: dict[str, Any] = {
        "status": "ok",
        "elapsed_seconds": elapsed,
        "input_path": str(src),
        "requested_tier": tier,
        "tier": resolved_tier,
        "output_format": output_format,
    }
    formatted = _format_output_result(
        dst,
        output_format,
        max_inline_chars,
        temp_dir=temp_dir,
        explicit_output=explicit_output,
        fallback_dir=DEFAULT_OUTPUT_DIR,
        stem=src.stem,
    )
    result.update(formatted)
    return result


@mcp.tool()
def submit_parse_job(
    input_path: str,
    output_path: str = "",
    tier: str = "standard",
    output_format: str = "markdown",
    pages: str = "all",
    ocr_mode: str = "auto",
    disable_image_analysis: bool = False,
) -> dict[str, Any]:
    """Submit an asynchronous MinerU parse job and return a job_id immediately.

    Ideal for 'standard' / 'advanced' tiers (vLLM cold start), heavy scanned PDFs, or directories,
    avoiding MCP client 3-minute timeouts. Poll progress and retrieve results via `get_parse_job`.
    Duplicate active submissions with identical parameters reuse the running job_id (idempotent).
    """
    _cleanup_old_jobs()

    if tier not in VALID_RUN_TIERS and tier != "auto":
        return {"status": "error", "error": f"Invalid tier '{tier}'. Choose one of {('auto',) + VALID_RUN_TIERS}."}
    if output_format not in VALID_FORMATS:
        return {"status": "error", "error": f"Invalid output_format '{output_format}'. Choose one of {VALID_FORMATS}."}
    if ocr_mode not in VALID_OCR_MODES:
        return {"status": "error", "error": f"Invalid ocr_mode '{ocr_mode}'. Choose one of {VALID_OCR_MODES}."}

    try:
        src = _to_wsl_path(input_path)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    if not src.exists():
        return {"status": "error", "error": f"Input path does not exist in WSL: {src}"}

    resolved_tier = _resolve_tier(src, tier)
    idem_key = _idempotency_key(src, resolved_tier, output_format, pages, ocr_mode, disable_image_analysis)

    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    for entry in JOBS_DIR.iterdir():
        meta_path = entry / "meta.json"
        if not meta_path.is_file():
            continue
        try:
            existing = _read_json(meta_path)
            if (
                existing.get("idempotency_key") == idem_key
                and existing.get("status") == "running"
                and _pid_alive(existing.get("runner_pid"))
            ):
                return {
                    "status": "running",
                    "reused": True,
                    "job_id": existing["job_id"],
                    "tier": resolved_tier,
                    "output_format": output_format,
                    "output_path": existing["output_path"],
                    "message": "Identical job is already running. Poll with get_parse_job(job_id).",
                }
        except Exception:
            continue

    job_id = secrets.token_hex(8)
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    is_dir_input = src.is_dir()
    if output_path.strip():
        try:
            dst = _to_wsl_path(output_path)
        except ValueError as exc:
            shutil.rmtree(job_dir, ignore_errors=True)
            return {"status": "error", "error": str(exc)}
        if is_dir_input:
            dst.mkdir(parents=True, exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
    else:
        DEFAULT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        if is_dir_input:
            dst = DEFAULT_OUTPUT_DIR / f"{src.name}_{stamp}_{job_id[:6]}"
            dst.mkdir(parents=True, exist_ok=True)
        else:
            dst = DEFAULT_OUTPUT_DIR / f"{src.stem}_{stamp}_{job_id[:6]}{_format_ext(output_format)}"

    cmd = _build_cmd(src, dst, resolved_tier, output_format, pages, ocr_mode, disable_image_analysis)
    meta = {
        "job_id": job_id,
        "idempotency_key": idem_key,
        "status": "queued",
        "created_at": time.time(),
        "input_path": str(src),
        "output_path": str(dst),
        "tier": resolved_tier,
        "output_format": output_format,
        "pages": pages,
        "ocr_mode": ocr_mode,
        "cmd": cmd,
    }
    meta_path = job_dir / "meta.json"
    _write_json_atomic(meta_path, meta)

    runner = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--run-job", job_id],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    meta["runner_pid"] = runner.pid
    meta["status"] = "running"
    _write_json_atomic(meta_path, meta)

    return {
        "status": "running",
        "reused": False,
        "job_id": job_id,
        "tier": resolved_tier,
        "output_format": output_format,
        "input_path": str(src),
        "output_path": str(dst),
        "message": (
            f"Job submitted (tier='{resolved_tier}'). Poll with get_parse_job(job_id='{job_id}'). "
            "Note: 'standard'/'advanced' typically need ~2-3 min for initial vLLM cold start."
        ),
    }


@mcp.tool()
def get_parse_job(job_id: str, max_inline_chars: int = 30000) -> dict[str, Any]:
    """Check the status of an async MinerU job and return parsed content once completed."""
    jid = job_id.strip().lower()
    if not _JOB_ID_RE.match(jid):
        return {"status": "error", "error": "Invalid job_id format."}

    job_dir = JOBS_DIR / jid
    meta_path = job_dir / "meta.json"
    if not meta_path.is_file():
        return {"status": "not_found", "job_id": jid}

    meta = _read_json(meta_path)
    status = meta.get("status", "unknown")
    started = meta.get("started_at") or meta.get("created_at") or time.time()
    elapsed = meta.get("elapsed_seconds")
    if status in ("queued", "running"):
        elapsed = round(time.time() - started, 2)
        if not _pid_alive(meta.get("runner_pid")):
            status = "failed"
            meta["status"] = status
            meta["error"] = "Job runner process exited unexpectedly."
            _write_json_atomic(meta_path, meta)

    stderr_log = job_dir / "stderr.log"
    stdout_log = job_dir / "stdout.log"
    progress_tail = ""
    if stderr_log.is_file():
        progress_tail = _tail(stderr_log.read_text(encoding="utf-8", errors="replace"), 1200)
    elif stdout_log.is_file():
        progress_tail = _tail(stdout_log.read_text(encoding="utf-8", errors="replace"), 1200)

    resp: dict[str, Any] = {
        "job_id": jid,
        "status": status,
        "tier": meta.get("tier"),
        "output_format": meta.get("output_format"),
        "input_path": meta.get("input_path"),
        "output_path": meta.get("output_path"),
        "elapsed_seconds": elapsed,
    }

    if status in ("running", "queued"):
        resp["progress_tail"] = progress_tail
        return resp

    if status == "completed":
        dst = Path(meta["output_path"])
        formatted = _format_output_result(
            dst,
            meta.get("output_format", "markdown"),
            max_inline_chars,
            temp_dir=None,
            explicit_output=True,
        )
        resp.update(formatted)
        return resp

    resp["error"] = meta.get("error") or progress_tail
    resp["returncode"] = meta.get("returncode")
    return resp


@mcp.tool()
def cancel_parse_job(job_id: str) -> dict[str, Any]:
    """Cancel a running async MinerU job and free its GPU memory."""
    jid = job_id.strip().lower()
    if not _JOB_ID_RE.match(jid):
        return {"status": "error", "error": "Invalid job_id format."}

    job_dir = JOBS_DIR / jid
    meta_path = job_dir / "meta.json"
    if not meta_path.is_file():
        return {"status": "not_found", "job_id": jid}

    meta = _read_json(meta_path)
    if meta.get("status") not in ("queued", "running"):
        return {"status": meta.get("status"), "job_id": jid, "message": "Job is not running."}

    runner_pid = meta.get("runner_pid")
    if _pid_alive(runner_pid):
        try:
            os.killpg(os.getpgid(runner_pid), signal.SIGTERM)
        except Exception:
            try:
                os.kill(runner_pid, signal.SIGTERM)
            except Exception as exc:
                return {"status": "error", "job_id": jid, "error": str(exc)}

    meta["status"] = "cancelled"
    meta["finished_at"] = time.time()
    _write_json_atomic(meta_path, meta)
    return {"status": "cancelled", "job_id": jid}


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--run-job":
        raise SystemExit(_run_job_worker(sys.argv[2]))
    mcp.run(transport="stdio")
