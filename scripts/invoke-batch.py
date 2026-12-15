#!/usr/bin/env python3
"""Bounded parallel batch runner for Cowork Lite (strict hard cap: <= 3 tasks).

Features:
- Up-front schema/type/collision validation before spawning any worker
- Single-pass CLI binary discovery in parent passed via env to workers
- Shared POSIX process group per worker (COWORK_IN_BATCH_PGROUP=1) so timeouts kill provider descendants cleanly
- Per-task fault isolation (completed sibling results are never lost)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR / "lib") not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR / "lib"))

import common  # noqa: E402


def _parse_strict_bool(val: Any, field_name: str) -> bool:
    if val is None:
        return False
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1"):
            return True
        if low in ("false", "0", ""):
            return False
    raise RuntimeError(f"ORCHESTRA_ARGS: Task field '{field_name}' must be a boolean.")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Cowork Lite bounded parallel batch runner (<=3 tasks)")
    p.add_argument("--batch-file", default="")
    p.add_argument("--tasks-json", default="")
    p.add_argument("--max-parallel", type=int, default=3)
    p.add_argument("--stagger-ms", type=int, default=300)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--registry-path", default="")
    p.add_argument("--min-quota-pct", type=int, default=-1)
    p.add_argument("--no-pre-switch", action="store_true")
    p.add_argument("--wait-running-sec", type=float, default=180.0)
    return p


def _validate_and_prepare_tasks(raw_tasks: List[Any], default_cwd: Path) -> List[Dict[str, Any]]:
    prepared: List[Dict[str, Any]] = []
    seen_out_files = set()

    for idx, task in enumerate(raw_tasks):
        if not isinstance(task, dict):
            raise RuntimeError(f"ORCHESTRA_ARGS: Task #{idx + 1} must be a JSON object.")

        task_id = str(task.get("id") or f"task-{idx + 1}")
        work_dir_raw = task.get("work_dir")
        task_cwd = Path(str(work_dir_raw)).expanduser().resolve() if (work_dir_raw and str(work_dir_raw).strip()) else default_cwd

        out_raw = task.get("out_file")
        if out_raw is not None and str(out_raw).strip():
            op = Path(str(out_raw)).expanduser()
            if not op.is_absolute():
                op = task_cwd / op
            resolved_out = str(op.resolve())
            if resolved_out in seen_out_files:
                raise RuntimeError(f"ORCHESTRA_ARGS: Duplicate out_file collision across batch tasks: {resolved_out}")
            seen_out_files.add(resolved_out)

        timeout_raw = task.get("timeout_sec")
        if timeout_raw is None:
            timeout_sec = 600
        else:
            try:
                timeout_sec = int(timeout_raw)
            except Exception:
                raise RuntimeError(f"ORCHESTRA_ARGS: Invalid timeout_sec in task '{task_id}'.")
            if timeout_sec < 0:
                raise RuntimeError(f"ORCHESTRA_ARGS: Negative timeout_sec in task '{task_id}'.")

        switches = {}
        for sw in ("no_fast", "allow_codex_shell", "allow_read_tools", "allow_web", "full_codex_config", "keep_session"):
            switches[sw] = _parse_strict_bool(task.get(sw), sw)

        prepared.append({"id": task_id, "raw": task, "timeout_sec": timeout_sec, "switches": switches})

    return prepared


def _run_one_task(
    task_idx: int,
    item: Dict[str, Any],
    invoke_script: Path,
    dry_run: bool,
    registry_path: str,
    stagger_ms: int,
    shared_env: Dict[str, str],
    disable_worker_pre_switch: bool = False,
    force_default_tier: bool = False,
) -> Dict[str, Any]:
    task_id = item["id"]
    task = item["raw"]
    task_timeout_sec = item["timeout_sec"]
    switches = item["switches"]

    try:
        if not dry_run and task_idx > 0 and stagger_ms > 0:
            time.sleep((stagger_ms * task_idx) / 1000.0)

        child_args: List[str] = [sys.executable, str(invoke_script)]
        for key, flag in (
            ("model", "--model"),
            ("preset", "--preset"),
            ("prompt", "--prompt"),
            ("prompt_file", "--prompt-file"),
            ("access", "--access"),
            ("work_dir", "--work-dir"),
            ("effort", "--effort"),
            ("service_tier", "--service-tier"),
            ("out_file", "--out-file"),
            ("json_schema", "--json-schema"),
            ("agy_settings", "--agy-settings"),
        ):
            val = task.get(key)
            if val is not None and str(val).strip():
                child_args.extend([flag, str(val)])

        for list_key, flag in (
            ("context_files", "--context-files"),
            ("images", "--images"),
            ("tags", "--tags"),
        ):
            lval = task.get(list_key)
            if lval is not None:
                joined = ",".join(str(x) for x in lval) if isinstance(lval, list) else str(lval)
                if joined.strip():
                    child_args.extend([flag, joined])

        child_args.extend(["--timeout-sec", str(task_timeout_sec)])

        for key, flag in (
            ("no_fast", "--no-fast"),
            ("allow_codex_shell", "--allow-codex-shell"),
            ("allow_read_tools", "--allow-read-tools"),
            ("allow_web", "--allow-web"),
            ("full_codex_config", "--full-codex-config"),
            ("keep_session", "--keep-session"),
        ):
            if switches.get(key):
                child_args.append(flag)

        if registry_path.strip():
            child_args.extend(["--registry-path", registry_path])
        if disable_worker_pre_switch:
            child_args.append("--no-pre-switch")
        if force_default_tier and not switches.get("no_fast") and not str(task.get("service_tier") or "").strip():
            child_args.append("--no-fast")
        if dry_run:
            child_args.append("--dry-run")

        proc = subprocess.Popen(
            child_args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=os.getcwd(),
            env=shared_env,
            start_new_session=True,
        )
        comm_timeout = (task_timeout_sec + 25) if task_timeout_sec > 0 else None
        try:
            out_b, err_b = proc.communicate(timeout=comm_timeout)
        except subprocess.TimeoutExpired:
            common.stop_process_tree(proc, owns_pgroup=True)
            out_b, err_b = proc.communicate()

        stdout_lines = [ln for ln in out_b.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        stderr_text = err_b.decode("utf-8", errors="replace").strip()

        parsed = None
        if stdout_lines:
            try:
                parsed = json.loads(stdout_lines[-1])
            except Exception:
                parsed = None

        if isinstance(parsed, dict):
            parsed["id"] = task_id
            return parsed
        return {
            "id": task_id,
            "exit": proc.returncode if proc.returncode not in (None, 0) else 3,
            "error": stderr_text or "Batch worker produced no JSON output.",
        }
    except Exception as exc:
        return {"id": task_id, "exit": 3, "error": str(exc)}


def main(argv: Optional[List[str]] = None) -> int:
    start_t = time.monotonic()
    try:
        parser = build_parser()
        raw_argv = sys.argv[1:] if argv is None else list(argv)
        args = parser.parse_args(common.normalize_cli_args(raw_argv))

        has_file = bool(args.batch_file.strip())
        has_json = bool(args.tasks_json.strip())
        if has_file == has_json:
            raise RuntimeError("ORCHESTRA_ARGS: Specify exactly one of -BatchFile or -TasksJson.")
        if args.max_parallel < 1 or args.max_parallel > 3:
            raise RuntimeError("ORCHESTRA_ARGS: -MaxParallel must be between 1 and 3.")

        if has_file:
            bf = Path(args.batch_file).expanduser().resolve()
            if not bf.is_file():
                raise RuntimeError(f"ORCHESTRA_ARGS: BatchFile not found: {bf}")
            raw_doc = common.read_json_file(bf)
        else:
            raw_doc = json.loads(args.tasks_json)

        if isinstance(raw_doc, list):
            raw_tasks = raw_doc
        elif isinstance(raw_doc, dict) and isinstance(raw_doc.get("tasks"), list):
            raw_tasks = raw_doc["tasks"]
        else:
            raw_tasks = [raw_doc]

        if len(raw_tasks) < 1:
            raise RuntimeError("ORCHESTRA_ARGS: Batch must contain at least 1 task.")
        if len(raw_tasks) > 3:
            raise RuntimeError(f"ORCHESTRA_ARGS: Batch size is hard-capped at 3 concurrent tasks (got {len(raw_tasks)}).")

        prepared_tasks = _validate_and_prepare_tasks(raw_tasks, Path(os.getcwd()).resolve())

        # Resolve CLI binaries once in parent so parallel workers avoid redundant discovery
        shared_env = os.environ.copy()
        shared_env["COWORK_IN_BATCH_PGROUP"] = "1"
        if not args.dry_run:
            if not shared_env.get("MODEL_ORCHESTRA_CODEX", "").strip():
                try:
                    shared_env["MODEL_ORCHESTRA_CODEX"] = common.resolve_codex_exe()
                except Exception:
                    pass
            if not shared_env.get("MODEL_ORCHESTRA_AGY_EXE", "").strip():
                try:
                    shared_env["MODEL_ORCHESTRA_AGY_EXE"] = common.resolve_agy_executable()
                except Exception:
                    pass

        # Single batch-level Cockpit quota check & pre-switch (resolves actual models/efforts/context bytes from registry)
        batch_quota_info: Optional[Dict[str, Any]] = None
        force_default_tier = False
        reg_obj = common.read_json_file(common.get_registry_path(args.registry_path))
        reg_presets = common.get_registry_presets(reg_obj) if isinstance(reg_obj, dict) else {}
        codex_task_count = 0
        has_heavy_codex = False
        batch_context_bytes = 0
        for item in prepared_tasks:
            t = item["raw"]
            p_name = str(t.get("preset") or "").strip().lower()
            p_spec = reg_presets.get(p_name) or {}
            m_name = str(t.get("model") or p_spec.get("model") or "").strip()
            eff_name = str(t.get("effort") or p_spec.get("effort") or "high").strip().lower()
            m_entry, suf_eff = common.resolve_model_with_suffix(reg_obj, m_name) if (isinstance(reg_obj, dict) and m_name) else (None, None)
            if suf_eff and not str(t.get("effort") or "").strip():
                eff_name = suf_eff
            is_codex = bool(m_entry and str(m_entry.get("channel") or "") == "codex")
            if is_codex:
                codex_task_count += 1
                if p_name == "math" or eff_name in ("xhigh", "max", "ultra", "persistent"):
                    has_heavy_codex = True
                # Estimate prompt + context_files payload size
                batch_context_bytes += len(str(t.get("prompt") or "").encode("utf-8"))
                ctx_raw = t.get("context_files")
                ctx_list = ctx_raw if isinstance(ctx_raw, list) else ([ctx_raw] if ctx_raw else [])
                t_cwd = Path(str(t.get("work_dir") or os.getcwd())).expanduser().resolve()
                for c_item in ctx_list:
                    for part in str(c_item).split(","):
                        fp = part.strip().split(":")[0].strip()
                        if not fp:
                            continue
                        cp = Path(fp).expanduser()
                        if not cp.is_absolute():
                            cp = t_cwd / cp
                        try:
                            if cp.is_file():
                                batch_context_bytes += min(cp.stat().st_size, 65536)
                        except Exception:
                            pass

        if not args.dry_run and not args.no_pre_switch and codex_task_count > 0:
            try:
                batch_quota_info = common.ensure_codex_quota_or_switch(
                    preset="math" if has_heavy_codex else "code",
                    effort="xhigh" if has_heavy_codex else "high",
                    context_bytes=batch_context_bytes,
                    min_hourly_override=args.min_quota_pct if args.min_quota_pct >= 0 else None,
                    refresh=False,
                    auto_switch=True,
                    task_count=codex_task_count,
                    wait_running_sec=max(0.0, float(args.wait_running_sec)),
                )
                if batch_quota_info.get("switched"):
                    fr = batch_quota_info.get("from_account") or {}
                    ac = batch_quota_info.get("active_account") or {}
                    sys.stderr.write(
                        f"Batch Cockpit pre-switch ({codex_task_count} Codex tasks): "
                        f"{fr.get('email') or fr.get('id')} (5h={fr.get('hourly_pct')}%) -> "
                        f"{ac.get('email') or ac.get('id')} (5h={ac.get('hourly_pct')}%, 7d={ac.get('weekly_pct')}%)\n"
                    )
                elif batch_quota_info.get("deferred"):
                    rt = batch_quota_info.get("running_tasks") or []
                    sys.stderr.write(
                        f"Note: Batch Cockpit switch deferred because {len(rt)} active codex exec task(s) are running.\n"
                    )
                if batch_quota_info.get("recommended_service_tier") == "default":
                    force_default_tier = True
                    sys.stderr.write("Note: Tight Codex quota for batch -> stepping Codex workers to service_tier=default (keeping effort intact).\n")
            except Exception as exc:
                batch_quota_info = {"available": False, "error": str(exc)}

        invoke_script = SCRIPT_DIR / "invoke-model.py"
        results: List[Optional[Dict[str, Any]]] = [None] * len(prepared_tasks)

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(args.max_parallel, len(prepared_tasks))) as pool:
            futs = {
                pool.submit(
                    _run_one_task,
                    idx,
                    item,
                    invoke_script,
                    bool(args.dry_run),
                    args.registry_path,
                    args.stagger_ms,
                    shared_env,
                    True,
                    force_default_tier,
                ): idx
                for idx, item in enumerate(prepared_tasks)
            }
            for fut in concurrent.futures.as_completed(futs):
                idx = futs[fut]
                try:
                    results[idx] = fut.result()
                except Exception as exc:
                    results[idx] = {"id": prepared_tasks[idx]["id"], "exit": 3, "error": str(exc)}

        succeeded = sum(1 for r in results if isinstance(r, dict) and int(r.get("exit", 3)) == 0)
        failed = len(results) - succeeded
        common.write_orchestra_result(
            {
                "total": len(prepared_tasks),
                "succeeded": succeeded,
                "failed": failed,
                "duration_sec": round(time.monotonic() - start_t, 3),
                "dry_run": bool(args.dry_run),
                "cockpit_quota": batch_quota_info,
                "results": results,
            }
        )
        return 1 if failed > 0 else 0
    except Exception as exc:
        msg = str(exc)
        code = common.get_exit_code(msg)
        sys.stderr.write(msg + "\n")
        common.write_orchestra_result(
            {
                "total": 0,
                "succeeded": 0,
                "failed": 1,
                "duration_sec": round(time.monotonic() - start_t, 3),
                "error": msg,
                "exit": code,
            }
        )
        return code


if __name__ == "__main__":
    sys.exit(main())
