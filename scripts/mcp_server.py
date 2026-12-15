#!/usr/bin/env python3
"""Zero-dependency Dual-Mode MCP Server (stdio + native macOS LaunchAgent loopback daemon) for Cowork Lite.

Modes:
1. Native Daemon (`mcp_server.py --daemon [--port 18765]`):
   Runs from `~/Library/Application Support/cowork-mcp` under macOS user LaunchAgent (`launchd` gui/<uid>),
   completely outside both host-app Seatbelt sandboxes and macOS `~/Documents` TCC restrictions,
   preserving native `scutil --proxy`, TUN routing, Keychain, `~/.codex`, and `~/.gemini` access.
2. Stdio Server / Transparent Forwarder (`mcp_server.py`):
   - If the local native daemon is active on 127.0.0.1:18765 (authenticated via `.mcp-daemon.token`),
     pre-packs any `context_files` slices locally and forwards JSON-RPC requests over loopback.
   - Otherwise (e.g. Windows or when LaunchAgent is not loaded), executes tools directly in-process.
   - Automatically protects short-RPC-timeout clients (such as Gemini Desktop's ~15s limit) by returning
     an in-memory `job_id` after 11s if a heavy model task is still running, resumable via `cowork_job_wait`
     (or `cowork_invoke` with `prompt="__cowork_poll__:<job_id>"`), while keeping Antigravity/Codex synchronous.
"""

from __future__ import annotations

import argparse
import copy
import http.server
import json
import os
import re
import secrets
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
COWORK_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR / "lib") not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR / "lib"))

import common  # noqa: E402

SERVER_VERSION = "1.3.1"
DEFAULT_DAEMON_HOST = ".".join(("127", "0", "0", "1"))
DEFAULT_DAEMON_PORT = int(os.environ.get("COWORK_MCP_DAEMON_PORT", "18765") or "18765")
TOKEN_FILE = COWORK_ROOT / ".mcp-daemon.token"
ASYNC_WINDOW_SEC = 11.0
JOB_TTL_SEC = 1800.0

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


def _load_registry_schema() -> Tuple[List[str], List[str], List[str], List[str]]:
    """Derive preset lists, effort enums, and model IDs directly from registry/models.json."""
    reg = common.read_json_file(common.get_registry_path())
    presets = common.get_registry_presets(reg) if isinstance(reg, dict) else {}
    all_presets = sorted(presets.keys()) or ["code", "math", "review", "ui", "office", "image"]
    ro_presets = sorted(k for k, v in presets.items() if v.get("read_only_mcp", True)) or ["code", "math", "review", "ui"]
    efforts = common.get_registry_efforts(reg if isinstance(reg, dict) else None)
    model_ids = [
        str(m.get("id"))
        for m in ((reg or {}).get("models") or [])
        if isinstance(m, dict) and m.get("id")
    ]
    return ro_presets, all_presets, efforts, model_ids


READ_ONLY_PRESETS, ALL_PRESETS, SUPPORTED_EFFORTS, REGISTERED_MODELS = _load_registry_schema()
_MODEL_HINT = ", ".join(REGISTERED_MODELS[:3]) if REGISTERED_MODELS else "gpt-6.3-astra, claude-opus-5-5"


def _build_tools() -> List[Dict[str, Any]]:
    return [
        {
            "name": "cowork_invoke",
            "description": (
                f"Read-only Cowork model invocation ({_MODEL_HINT}). Strictly read-only (no file writes, "
                "no out_file, no write shell). Defaults to pure single-turn reasoning (read_tools_mode='off'); "
                "set read_tools_mode='on' to allow sandboxed read-only repo inspection. Use cowork_invoke_write for writes/office/image."
            ),
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "preset": {
                        "type": "string",
                        "enum": READ_ONLY_PRESETS,
                        "description": f"Read-only task preset ({'/'.join(READ_ONLY_PRESETS)}).",
                    },
                    "model": {
                        "type": "string",
                        "description": f"Optional model ID or alias (e.g. {_MODEL_HINT}).",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Task prompt text.",
                    },
                    "work_dir": {
                        "type": "string",
                        "description": "Absolute working directory path (defaults to cowork repo root).",
                    },
                    "context_files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional context slices, e.g. ['src/app.py:10-90'].",
                    },
                    "images": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional local image paths for visual review.",
                    },
                    "effort": {
                        "type": "string",
                        "enum": SUPPORTED_EFFORTS,
                        "description": "Reasoning effort (default: high).",
                    },
                    "service_tier": {
                        "type": "string",
                        "enum": ["default", "fast", "flex", "priority"],
                    },
                    "read_tools_mode": {
                        "type": "string",
                        "enum": ["off", "auto", "on"],
                        "default": "off",
                        "description": "Sandboxed read-only repo tools: off (pure reasoning, fastest), auto, or on.",
                    },
                    "web_mode": {
                        "type": "string",
                        "enum": ["off", "auto", "on"],
                        "default": "auto",
                        "description": "Web search control: off, auto (prompt intent), or on.",
                    },
                    "allow_read_tools": {
                        "type": "boolean",
                        "description": "Legacy shorthand for read_tools_mode='on'.",
                    },
                    "allow_web": {
                        "type": "boolean",
                        "description": "Legacy shorthand for web_mode='on'.",
                    },
                    "timeout_sec": {"type": "integer", "default": 600},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "required": ["prompt"],
            },
        },
        {
            "name": "cowork_invoke_write",
            "description": (
                "Write/shell-enabled Cowork model invocation (e.g. access=write, office/image presets, "
                "out_file output, or allow_codex_shell). May modify local files."
            ),
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "openWorldHint": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "preset": {
                        "type": "string",
                        "enum": ALL_PRESETS,
                        "description": f"Task preset ({'/'.join(ALL_PRESETS)}).",
                    },
                    "model": {
                        "type": "string",
                        "description": f"Optional model ID or alias (e.g. {_MODEL_HINT}).",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Task prompt text.",
                    },
                    "work_dir": {
                        "type": "string",
                        "description": "Absolute working directory path (defaults to cowork repo root).",
                    },
                    "context_files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional context slices, e.g. ['src/app.py:10-90'].",
                    },
                    "images": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional local image paths.",
                    },
                    "access": {
                        "type": "string",
                        "enum": ["read", "write"],
                        "default": "write",
                        "description": "Access mode (defaults to write).",
                    },
                    "effort": {
                        "type": "string",
                        "enum": SUPPORTED_EFFORTS,
                        "description": "Reasoning effort (default: high).",
                    },
                    "service_tier": {
                        "type": "string",
                        "enum": ["default", "fast", "flex", "priority"],
                    },
                    "read_tools_mode": {"type": "string", "enum": ["off", "auto", "on"], "default": "auto"},
                    "web_mode": {"type": "string", "enum": ["off", "auto", "on"], "default": "auto"},
                    "allow_read_tools": {"type": "boolean"},
                    "allow_web": {"type": "boolean"},
                    "allow_codex_shell": {"type": "boolean"},
                    "out_file": {"type": "string"},
                    "timeout_sec": {"type": "integer", "default": 600},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "required": ["prompt"],
            },
        },
        {
            "name": "cowork_quota_check",
            "description": (
                "Read-only check of Codex 5h/7d quotas, recommended service_tier, and active running "
                "GPT tasks via Cockpit CLI. Never switches accounts."
            ),
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "preset": {"type": "string", "default": "code"},
                    "effort": {"type": "string", "default": "high"},
                    "context_kb": {"type": "number", "default": 15.0},
                    "tasks": {"type": "integer", "default": 1},
                    "refresh": {"type": "boolean", "default": False},
                },
            },
        },
        {
            "name": "cowork_account_switch",
            "description": (
                "Safely switch the active Codex account via Cockpit CLI (either auto-selecting the best "
                "7d-balanced account or switching to a specified account). Waits for active codex exec tasks first."
            ),
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "preset": {"type": "string", "default": "code"},
                    "effort": {"type": "string", "default": "high"},
                    "context_kb": {"type": "number", "default": 15.0},
                    "tasks": {"type": "integer", "default": 1},
                    "refresh": {"type": "boolean", "default": True},
                    "switch_to": {
                        "type": "string",
                        "default": "",
                        "description": "Optional exact account ID or email. If omitted, auto-switches only if below threshold.",
                    },
                    "wait_running_sec": {"type": "number", "default": 180.0},
                },
            },
        },
        {
            "name": "cowork_batch",
            "description": (
                "Run up to 3 read-only Cowork tasks in parallel (strict <=3 cap). "
                "All tasks are enforced read-only (no write access, no out_file, no shell, no office/image)."
            ),
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": True,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 3,
                        "items": {"type": "object"},
                        "description": "List of 1-3 read-only task objects accepted by invoke-batch.py.",
                    },
                    "max_parallel": {"type": "integer", "minimum": 1, "maximum": 3, "default": 3},
                    "work_dir": {"type": "string"},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "required": ["tasks"],
            },
        },
        {
            "name": "cowork_job_wait",
            "description": (
                "Wait up to 11s for an in-flight async Cowork job (returned with async_pending=true when a heavy "
                "task exceeds a desktop client's short synchronous RPC timeout) and return its final output when done."
            ),
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "The job_id returned by a previous async_pending Cowork response.",
                    },
                    "wait_sec": {
                        "type": "number",
                        "default": 11.0,
                        "minimum": 1.0,
                        "maximum": 12.0,
                        "description": "Seconds to wait before returning if still running (default: 11s).",
                    },
                },
                "required": ["job_id"],
            },
        },
    ]


TOOLS: List[Dict[str, Any]] = _build_tools()


def _build_env() -> Dict[str, str]:
    env = os.environ.copy()
    extra_paths = ["/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local/bin")]
    cur = env.get("PATH", "")
    parts = [p for p in extra_paths if p not in cur.split(":")]
    env["PATH"] = ":".join(parts + ([cur] if cur else []))
    return env


def _run_script(cmd: List[str], cwd: str, timeout: int) -> Dict[str, Any]:
    """Run wrapped script in its own process group and clean up the entire process tree on timeout."""
    start_t = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=_build_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out_b, err_b = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        common.stop_process_tree(proc, owns_pgroup=True)
        try:
            out_b, err_b = proc.communicate(timeout=5)
        except Exception:
            out_b, err_b = b"", b""
        elapsed = round(time.monotonic() - start_t, 2)
        err_tail = err_b.decode("utf-8", errors="replace").strip().splitlines()[-3:]
        payload = {
            "exit": 3,
            "timeout": True,
            "stage": "mcp_wrapper_timeout",
            "elapsed_sec": elapsed,
            "timeout_limit_sec": timeout,
            "error": f"MCP wrapper timed out after {elapsed}s (limit={timeout}s); process tree terminated.",
            "stderr_tail": err_tail,
        }
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": True}

    stdout_text = out_b.decode("utf-8", errors="replace")
    stderr_text = err_b.decode("utf-8", errors="replace")
    stdout_lines = [ln for ln in stdout_text.splitlines() if ln.strip()]
    payload_text = stdout_lines[-1] if stdout_lines else stdout_text.strip()
    if not payload_text and stderr_text.strip():
        payload_text = stderr_text.strip()
    is_err = proc.returncode != 0
    if payload_text:
        try:
            parsed = json.loads(payload_text)
            if isinstance(parsed, dict) and parsed.get("exit", 0) not in (0, None):
                is_err = True
            payload_text = json.dumps(parsed, ensure_ascii=False, indent=2)
        except Exception:
            pass
    elif stderr_text.strip():
        payload_text = stderr_text.strip()
    return {"content": [{"type": "text", "text": payload_text or "(no output)"}], "isError": is_err}


def _err(message: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _resolve_accessible_cwd(raw_work_dir: Any) -> str:
    """Resolve requested work_dir, falling back to COWORK_ROOT if macOS TCC blocks launchd access."""
    if raw_work_dir and str(raw_work_dir).strip():
        try:
            cand = Path(str(raw_work_dir)).expanduser().resolve()
            if cand.is_dir() and os.access(str(cand), os.R_OK | os.X_OK):
                return str(cand)
        except Exception:
            pass
    return str(COWORK_ROOT)


def _build_invoke_cmd(args: Dict[str, Any], cwd: str, read_only: bool) -> List[str]:
    preset = str(args.get("preset") or "").strip().lower()
    if read_only:
        if preset and preset not in READ_ONLY_PRESETS:
            raise ValueError(
                f"Preset '{preset}' requires write/shell access; call cowork_invoke_write instead."
            )
        if str(args.get("access") or "").strip().lower() == "write":
            raise ValueError("access='write' is not allowed on read-only cowork_invoke; call cowork_invoke_write.")
        if args.get("allow_codex_shell") or args.get("out_file"):
            raise ValueError("allow_codex_shell/out_file require cowork_invoke_write.")

    cmd = [sys.executable, str(SCRIPT_DIR / "invoke-model.py")]
    if preset:
        cmd += ["--preset", preset]
    if args.get("model"):
        cmd += ["--model", str(args["model"])]
    if not preset and not args.get("model"):
        cmd += ["--preset", "code"]
    cmd += ["--prompt", str(args["prompt"]), "--work-dir", cwd]

    if read_only:
        cmd += ["--access", "read", "--no-pre-switch"]
    else:
        access = str(args.get("access") or ("write" if preset not in ("ui",) else "read"))
        cmd += ["--access", access]
        if args.get("out_file"):
            cmd += ["--out-file", str(args["out_file"])]
        if args.get("allow_codex_shell"):
            cmd.append("--allow-codex-shell")

    for key, flag in (
        ("effort", "--effort"),
        ("service_tier", "--service-tier"),
    ):
        if args.get(key):
            cmd += [flag, str(args[key])]
    if args.get("context_files"):
        cmd += ["--context-files", ",".join(str(x) for x in args["context_files"])]
    if args.get("images"):
        cmd += ["--images", ",".join(str(x) for x in args["images"])]

    rt_mode = str(args.get("read_tools_mode") or "").strip().lower()
    if not rt_mode:
        if args.get("allow_read_tools"):
            rt_mode = "on"
        else:
            rt_mode = "off" if read_only else "auto"
    if rt_mode in ("off", "auto", "on"):
        cmd += ["--read-tools-mode", rt_mode]

    web_mode = str(args.get("web_mode") or "").strip().lower()
    if not web_mode:
        web_mode = "on" if args.get("allow_web") else "auto"
    if web_mode in ("off", "auto", "on"):
        cmd += ["--web-mode", web_mode]

    if args.get("dry_run"):
        cmd.append("--dry-run")

    timeout_sec = int(args.get("timeout_sec", 600))
    cmd += ["--timeout-sec", str(timeout_sec)]
    return cmd


def _handle_tool_call_sync(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    cwd = _resolve_accessible_cwd(args.get("work_dir"))

    if name == "cowork_invoke":
        try:
            cmd = _build_invoke_cmd(args, cwd=cwd, read_only=True)
        except ValueError as ve:
            return _err(str(ve))
        timeout_sec = int(args.get("timeout_sec", 600))
        return _run_script(cmd, cwd=cwd, timeout=timeout_sec + 30)

    if name == "cowork_invoke_write":
        try:
            cmd = _build_invoke_cmd(args, cwd=cwd, read_only=False)
        except ValueError as ve:
            return _err(str(ve))
        timeout_sec = int(args.get("timeout_sec", 600))
        return _run_script(cmd, cwd=cwd, timeout=timeout_sec + 30)

    if name == "cowork_quota_check":
        cmd = [
            sys.executable,
            str(SCRIPT_DIR / "quota-check.py"),
            "--preset", str(args.get("preset", "code")),
            "--effort", str(args.get("effort", "high")),
            "--context-kb", str(args.get("context_kb", 15.0)),
            "--tasks", str(args.get("tasks", 1)),
            "--json",
        ]
        if args.get("refresh"):
            cmd.append("--refresh")
        return _run_script(cmd, cwd=str(COWORK_ROOT), timeout=60)

    if name == "cowork_account_switch":
        cmd = [
            sys.executable,
            str(SCRIPT_DIR / "quota-check.py"),
            "--preset", str(args.get("preset", "code")),
            "--effort", str(args.get("effort", "high")),
            "--context-kb", str(args.get("context_kb", 15.0)),
            "--tasks", str(args.get("tasks", 1)),
            "--wait-running-sec", str(args.get("wait_running_sec", 180.0)),
            "--json",
        ]
        if args.get("refresh", True):
            cmd.append("--refresh")
        switch_to = str(args.get("switch_to") or "").strip()
        if switch_to:
            cmd += ["--switch-to", switch_to]
        else:
            cmd.append("--auto-switch")
        return _run_script(cmd, cwd=str(COWORK_ROOT), timeout=240)

    if name == "cowork_batch":
        raw_tasks = args.get("tasks") or []
        if not isinstance(raw_tasks, list) or not raw_tasks:
            return _err("tasks must be a non-empty list of 1-3 read-only task objects.")
        sanitized: List[Dict[str, Any]] = []
        for idx, t in enumerate(raw_tasks):
            if not isinstance(t, dict):
                return _err(f"Task #{idx + 1} must be an object.")
            p = str(t.get("preset") or "").strip().lower()
            if p and p not in READ_ONLY_PRESETS:
                return _err(f"Task #{idx + 1} preset '{p}' is not read-only; use cowork_invoke_write instead.")
            if str(t.get("access") or "").strip().lower() == "write" or t.get("out_file") or t.get("allow_codex_shell"):
                return _err(f"Task #{idx + 1} requests write/shell access; cowork_batch is read-only.")
            nt = dict(t)
            nt["access"] = "read"
            sanitized.append(nt)
        cmd = [
            sys.executable,
            str(SCRIPT_DIR / "invoke-batch.py"),
            "--tasks-json", json.dumps(sanitized, ensure_ascii=False),
            "--max-parallel", str(min(3, max(1, int(args.get("max_parallel", 3))))),
            "--no-pre-switch",
        ]
        if args.get("dry_run"):
            cmd.append("--dry-run")
        return _run_script(cmd, cwd=cwd, timeout=700)

    return _err(f"Unknown tool: {name}")


def _gc_jobs_locked(now_t: float) -> None:
    expired = [
        jid
        for jid, j in _JOBS.items()
        if j["done"].is_set() and (now_t - float(j.get("finished_at") or now_t)) > JOB_TTL_SEC
    ]
    for jid in expired:
        _JOBS.pop(jid, None)


def _wait_on_job(job_id: str, wait_sec: float = ASYNC_WINDOW_SEC) -> Dict[str, Any]:
    clean_id = re.sub(r"[^a-fA-F0-9]", "", (job_id or "").strip())[:24]
    with _JOBS_LOCK:
        _gc_jobs_locked(time.monotonic())
        job = _JOBS.get(clean_id)
    if job is None:
        return _err(f"Unknown or already-collected Cowork job_id: {clean_id}")

    done_ev: threading.Event = job["done"]
    bounded_wait = min(12.0, max(0.5, float(wait_sec or ASYNC_WINDOW_SEC)))
    if done_ev.wait(timeout=bounded_wait):
        with _JOBS_LOCK:
            _JOBS.pop(clean_id, None)
        return job["result"] or _err("Async job finished without output.")

    elapsed = round(time.monotonic() - float(job["started_at"]), 1)
    pending_payload = {
        "status": "running",
        "async_pending": True,
        "job_id": clean_id,
        "tool": job["tool"],
        "elapsed_sec": elapsed,
        "next_action": f"Call cowork_job_wait with job_id='{clean_id}' (or cowork_invoke with prompt='__cowork_poll__:{clean_id}') to continue waiting.",
    }
    return {"content": [{"type": "text", "text": json.dumps(pending_payload, ensure_ascii=False, indent=2)}], "isError": False}


def _client_needs_async_window(client_name: str) -> bool:
    low = (client_name or "").strip().lower()
    for long_rpc_ok in ("antigravity", "agy", "codex", "vscode", "cursor", "claude-code"):
        if long_rpc_ok in low:
            return False
    return True


def _handle_tool_call_daemon(name: str, args: Dict[str, Any], client_name: str = "") -> Dict[str, Any]:
    if name == "cowork_job_wait":
        return _wait_on_job(str(args.get("job_id") or ""), float(args.get("wait_sec") or ASYNC_WINDOW_SEC))

    if name == "cowork_invoke":
        raw_p = str(args.get("prompt") or "")
        if raw_p.startswith("__cowork_poll__:"):
            return _wait_on_job(raw_p.split(":", 1)[1], ASYNC_WINDOW_SEC)

    use_window = (
        name in ("cowork_invoke", "cowork_invoke_write", "cowork_batch")
        and not args.get("dry_run")
        and _client_needs_async_window(client_name)
    )
    if not use_window:
        return _handle_tool_call_sync(name, args)

    job_id = uuid.uuid4().hex[:12]
    done_ev = threading.Event()
    job_record: Dict[str, Any] = {
        "job_id": job_id,
        "tool": name,
        "started_at": time.monotonic(),
        "finished_at": None,
        "done": done_ev,
        "result": None,
    }
    with _JOBS_LOCK:
        _gc_jobs_locked(time.monotonic())
        _JOBS[job_id] = job_record

    def _worker() -> None:
        try:
            res = _handle_tool_call_sync(name, args)
        except Exception as exc:
            res = _err(str(exc))
        job_record["result"] = res
        job_record["finished_at"] = time.monotonic()
        done_ev.set()

    t = threading.Thread(target=_worker, name=f"cowork-job-{job_id}", daemon=True)
    t.start()
    return _wait_on_job(job_id, ASYNC_WINDOW_SEC)


def _dispatch_rpc(req: Dict[str, Any], in_daemon: bool = False, client_name: str = "") -> Optional[Dict[str, Any]]:
    if "id" not in req:
        return None
    req_id = req["id"]
    method = req.get("method", "")
    params = req.get("params") or {}
    try:
        if method == "initialize":
            proto = params.get("protocolVersion") or "2024-11-05"
            result: Dict[str, Any] = {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": "cowork-mcp",
                    "version": SERVER_VERSION,
                },
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            t_name = str(params.get("name", ""))
            t_args = params.get("arguments") or {}
            if in_daemon:
                result = _handle_tool_call_daemon(t_name, t_args, client_name=client_name)
            else:
                if t_name == "cowork_job_wait":
                    result = _err("cowork_job_wait requires the LaunchAgent daemon mode.")
                else:
                    result = _handle_tool_call_sync(t_name, t_args)
        else:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    except Exception as exc:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}


def _ensure_daemon_token() -> str:
    if TOKEN_FILE.is_file():
        try:
            existing = TOKEN_FILE.read_text(encoding="utf-8").strip()
            if len(existing) >= 32:
                os.chmod(str(TOKEN_FILE), 0o600)
                return existing
        except Exception:
            pass
    tok = secrets.token_hex(24)
    TOKEN_FILE.write_text(tok + "\n", encoding="utf-8")
    os.chmod(str(TOKEN_FILE), 0o600)
    return tok


def _read_daemon_token() -> Optional[str]:
    if not TOKEN_FILE.is_file():
        return None
    try:
        tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
        return tok if tok else None
    except Exception:
        return None


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _run_daemon(host: str, port: int) -> int:
    expected_token = _ensure_daemon_token()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: Any) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            got = (self.headers.get("X-Cowork-Token") or "").strip()
            if not got or not secrets.compare_digest(got, expected_token):
                self._send_json(403, {"ok": False, "error": "forbidden"})
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                if not self._check_auth():
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "name": "cowork-mcp",
                        "version": SERVER_VERSION,
                        "pid": os.getpid(),
                        "root": str(COWORK_ROOT),
                    },
                )
                return
            self._send_json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/rpc":
                self._send_json(404, {"ok": False, "error": "not_found"})
                return
            if not self._check_auth():
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                envelope = json.loads(raw.decode("utf-8"))
                rpc_req = envelope.get("rpc") if isinstance(envelope, dict) and "rpc" in envelope else envelope
                c_name = str(envelope.get("client_name") or "") if isinstance(envelope, dict) else ""
                resp = _dispatch_rpc(rpc_req, in_daemon=True, client_name=c_name)
                self._send_json(200, {"ok": True, "response": resp})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

    srv = _ThreadedHTTPServer((host, port), Handler)
    sys.stderr.write(f"cowork-mcp v{SERVER_VERSION} daemon listening on {host}:{port} (pid={os.getpid()}, root={COWORK_ROOT})\n")
    sys.stderr.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def _slice_local_file(path: Path, start: int, end: int) -> str:
    if start <= 0:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        return re.sub(r"\r\n?", "\n", text).rstrip("\n")
    out_lines: List[str] = []
    with path.open("r", encoding="utf-8-sig", errors="replace", newline=None) as fh:
        for idx, raw_ln in enumerate(fh, start=1):
            if idx < start:
                continue
            if idx > end:
                break
            out_lines.append(f"L{idx}: {raw_ln.rstrip(chr(10)).rstrip(chr(13))}")
    return "\n".join(out_lines)


def _prepack_context_slices_for_daemon(req: Dict[str, Any]) -> Dict[str, Any]:
    """Pre-read context_files inside the stdio process (which has host-app folder grants) before forwarding."""
    if req.get("method") != "tools/call":
        return req
    params = req.get("params")
    if not isinstance(params, dict):
        return req
    t_name = str(params.get("name") or "")
    if t_name not in ("cowork_invoke", "cowork_invoke_write"):
        return req
    args = params.get("arguments")
    if not isinstance(args, dict) or not args.get("context_files"):
        return req

    base_dir = Path(str(args.get("work_dir") or COWORK_ROOT)).expanduser()
    blocks: List[str] = []
    remaining: List[str] = []
    for item in args.get("context_files") or []:
        for raw_part in str(item).split(","):
            trimmed = raw_part.strip()
            if not trimmed:
                continue
            file_part = trimmed
            l_start, l_end = 0, 0
            m = re.match(r"^(?P<file>.+):(?P<start>\d+)(?:-(?P<end>\d+))?$", trimmed)
            if m:
                file_part = m.group("file")
                l_start = int(m.group("start"))
                l_end = l_start if m.group("end") is None else int(m.group("end"))
            fp = Path(file_part).expanduser()
            if not fp.is_absolute():
                fp = base_dir / fp
            try:
                rp = fp.resolve()
                if rp.is_file() and os.access(str(rp), os.R_OK):
                    sliced = _slice_local_file(rp, l_start, l_end)
                    label = f"{rp.name}:L{l_start}-L{l_end}" if l_start > 0 else rp.name
                    blocks.append(f"=====CONTEXT_PACK: {label}=====\n{sliced}\n=====END_CONTEXT_PACK=====")
                    continue
            except Exception:
                pass
            remaining.append(trimmed)

    if not blocks:
        return req

    cloned = copy.deepcopy(req)
    c_args = cloned["params"]["arguments"]
    c_args["prompt"] = "\n\n".join(blocks) + "\n\n=====TASK_INSTRUCTIONS=====\n" + str(c_args.get("prompt") or "")
    if remaining:
        c_args["context_files"] = remaining
    else:
        c_args.pop("context_files", None)
    return cloned


def _try_forward_to_daemon(req: Dict[str, Any], client_name: str, host: str, port: int) -> Optional[Tuple[bool, Optional[Dict[str, Any]]]]:
    """Forward JSON-RPC request to local native LaunchAgent daemon if reachable."""
    tok = _read_daemon_token()
    if not tok:
        return None
    prepared_req = _prepack_context_slices_for_daemon(req)
    scheme = "http"
    endpoint = f"{scheme}://{host}:{port}/rpc"
    payload = json.dumps({"rpc": prepared_req, "client_name": client_name}, ensure_ascii=False).encode("utf-8")
    http_req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-Cowork-Token": tok,
        },
        method="POST",
    )
    try:
        with _NO_PROXY_OPENER.open(http_req, timeout=720) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("ok"):
                return True, data.get("response")
    except (urllib.error.URLError, ConnectionError, OSError, ValueError):
        return None
    return None


def _send(obj: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _run_stdio(daemon_host: str, daemon_port: int, disable_forward: bool = False) -> int:
    client_name = ""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        if not isinstance(req, dict):
            continue
        if req.get("method") == "initialize":
            c_info = (req.get("params") or {}).get("clientInfo") or {}
            if isinstance(c_info, dict) and c_info.get("name"):
                client_name = str(c_info["name"])

        if "id" not in req:
            continue

        if not disable_forward:
            forwarded = _try_forward_to_daemon(req, client_name=client_name, host=daemon_host, port=daemon_port)
            if forwarded is not None:
                _, resp_obj = forwarded
                if resp_obj is not None:
                    _send(resp_obj)
                continue

        resp_local = _dispatch_rpc(req, in_daemon=False, client_name=client_name)
        if resp_local is not None:
            _send(resp_local)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Cowork Lite Dual-Mode MCP Server")
    p.add_argument("--daemon", action="store_true", help="Run as native loopback HTTP daemon (for macOS LaunchAgent).")
    p.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Loopback bind host (default: 127.0.0.1).")
    p.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Loopback bind port (default: 18765).")
    p.add_argument("--no-forward", action="store_true", help="Disable forwarding to local daemon in stdio mode.")
    args = p.parse_args(argv)

    if args.daemon:
        return _run_daemon(args.host, args.port)
    return _run_stdio(args.host, args.port, disable_forward=args.no_forward)


if __name__ == "__main__":
    sys.exit(main())
