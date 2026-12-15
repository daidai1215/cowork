#!/usr/bin/env python3
"""Zero-dependency stdio MCP Server wrapping Cowork Lite scripts.

Features:
- Single-source-of-truth schema loaded dynamically from registry/models.json
- Process-group isolation + full process-tree cleanup on timeout (no orphan grandchild codex processes)
- Explicit side-effect split with truthful MCP ToolAnnotations:
  * cowork_invoke (read-only): pure single-turn reasoning by default (optional sandboxed read-only repo tools)
  * cowork_invoke_write (write/shell): file writes, office/image presets, out_file, or codex shell
  * cowork_quota_check (read-only): inspect Codex 5h/7d quotas and active GPT tasks
  * cowork_account_switch (stateful, non-destructive): safe Cockpit account switch (drains active tasks first)
  * cowork_batch (read-only): up to 3 parallel read-only Cowork tasks
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
COWORK_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR / "lib") not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR / "lib"))

import common  # noqa: E402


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

    # Explicit 3-state controls for read tools & web search (read-only tool defaults to pure reasoning: off)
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


def _handle_tool_call(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    cwd = str(Path(args.get("work_dir") or COWORK_ROOT).expanduser().resolve())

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


def _send(obj: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        if "id" not in req:
            continue
        req_id = req["id"]
        method = req.get("method", "")
        params = req.get("params") or {}
        try:
            if method == "initialize":
                proto = params.get("protocolVersion") or "2024-11-05"
                result = {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "cowork-mcp", "version": "1.2.0"},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = _handle_tool_call(str(params.get("name", "")), params.get("arguments") or {})
            else:
                _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})
                continue
            _send({"jsonrpc": "2.0", "id": req_id, "result": result})
        except Exception as exc:
            _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}})


if __name__ == "__main__":
    main()
