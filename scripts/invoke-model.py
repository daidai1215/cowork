#!/usr/bin/env python3
"""Lightweight, stateless one-shot cross-platform model invocation (Codex CLI / AGY CLI).

Optimized for maximum output quality + fast wall-clock execution:
- Keeps flagship reasoning effort (high/xhigh) intact while stripping non-reasoning overhead:
  * Direct Mach-O CodexCLI binary & noise-feature slimming (browser/computer-use/multi-agent/shell-snapshot/notify)
  * Controlled single-turn web_search="disabled" default (opt-in via --allow-web; repo inspection via --allow-read-tools)
  * AGY stream-json stdin transport (zero temporary .cowork-prompt-*.md files, saves 1 full tool-call turn) + --sandbox
  * Native --images attachment support (-i on Codex, verified view_file directives on AGY)
  * Zero implicit --add-dir write-scope expansion for read-only context/prompt inputs
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR / "lib") not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR / "lib"))

import common  # noqa: E402


PRESETS: Dict[str, Dict[str, Any]] = {
    "code": {
        "name": "code",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "access_default": "read",
        "prefix": (
            "Output complete, production-ready code/unified diff and critical edge/concurrency invariants directly. "
            "Omit greetings, prompt restatements, or filler prose."
        ),
        "shell": False,
        "full_cfg": False,
        "tag": None,
    },
    "math": {
        "name": "math",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "access_default": "read",
        "prefix": (
            "Provide rigorous derivation, boundary/stability verification, and exact final closed-form or algorithmic conclusion. "
            "Omit greetings or filler prose."
        ),
        "shell": False,
        "full_cfg": False,
        "tag": None,
    },
    "review": {
        "name": "review",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "access_default": "read",
        "prefix": (
            "Return ONLY concrete defects in `[P0|P1|P2] file:line - root cause -> exact 1-sentence fix` format (<=500 words). "
            "Omit praise, recaps, or style nitpicks. If none, reply `NO_BLOCKERS`."
        ),
        "shell": False,
        "full_cfg": False,
        "tag": None,
    },
    "ui": {
        "name": "ui",
        "model": "claude-opus-5-5",
        "effort": "high",
        "access_default": "read",
        "prefix": (
            "Review the final UI strictly for visual craft (layout, hierarchy, spacing, typography, color contrast). "
            "Output at most Top 5 concrete, high-impact visual fixes (<=500 words). Omit filler."
        ),
        "shell": False,
        "full_cfg": False,
        "tag": None,
    },
    "office": {
        "name": "office",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "access_default": "write",
        "prefix": "Use native Office plugins/tools directly to produce or repair the document cleanly. Never hand-roll raw OOXML.",
        "shell": True,
        "full_cfg": True,
        "tag": "office",
    },
    "image": {
        "name": "image",
        "model": "gpt-6.3-astra",
        "effort": "high",
        "access_default": "write",
        "prefix": "Use native image generation to produce the requested asset cleanly.",
        "shell": True,
        "full_cfg": True,
        "tag": "image_gen",
    },
}

# Desktop/unrelated Codex features disabled on lean headless invocations
CODEX_NOISE_FEATURES = (
    "plugins",
    "apps",
    "browser_use",
    "computer_use",
    "multi_agent",
    "shell_snapshot",
    "sleep_tool",
    "skill_search",
    "goals",
    "hooks",
)


# Automatic intent detectors (zero-config UX: no manual flags required)
_PROMPT_IMAGE_PATH_RE = re.compile(
    r"(?:@|(?<![A-Za-z0-9_.-]))((?:~|/|\.{1,2}/|[A-Za-z0-9_./\\-]+/)?[A-Za-z0-9_.-]+\.(?:png|jpe?g|webp|gif))(?![A-Za-z0-9_])",
    re.I,
)
_WEB_INTENT_RE = re.compile(
    r"https?://|\b(?:rfc\s*\d+|cve-\d{4}-\d+|changelog|release\s+notes|official\s+docs?|api\s+docs?|web\s+search|latest\s+(?:version|release|spec|benchmark))\b|"
    r"(?:最新(?:版本|文档|标准|规范|榜单|发布)|官方文档|联网|查(?:一下|一查)?外网|实时(?:资料|行情|搜索))",
    re.I,
)
_CROSS_REPO_INTENT_RE = re.compile(
    r"\b(?:across\s+the\s+(?:repo|codebase|project)|repo-wide|whole\s+(?:repo|codebase)|find\s+all\s+(?:callers|references|usages)|trace\s+callers)\b|"
    r"(?:跨文件|跨模块|全仓|整个(?:仓库|项目|代码库)|所有(?:调用方|引用))",
    re.I,
)


def _auto_extract_prompt_images(prompt_text: str, work_dir_path: Path) -> List[Path]:
    """Auto-detect existing local image file paths mentioned directly in prompt text."""
    found: List[Path] = []
    for m in _PROMPT_IMAGE_PATH_RE.finditer(prompt_text or ""):
        raw_cand = m.group(1).strip()
        if not raw_cand:
            continue
        norm_cand = raw_cand.replace("\\", "/") if not os.path.isabs(raw_cand) else raw_cand
        p = Path(norm_cand).expanduser()
        if not p.is_absolute():
            p = work_dir_path / p
        try:
            rp = p.resolve()
            if rp.is_file() and _is_image_file(rp):
                found.append(rp)
        except Exception:
            continue
    return found


def _is_code_workspace(work_dir_path: Path) -> bool:
    """Fast (<1ms) check whether work_dir looks like a source repo."""
    for marker in (".git", "pyproject.toml", "package.json", "Cargo.toml", "go.mod", "CMakeLists.txt", "Makefile"):
        if (work_dir_path / marker).exists():
            return True
    return False


def new_capture() -> Dict[str, Any]:
    return {
        "quota": False,
        "model_error": False,
        "failed": False,
        "saw_completion": False,
        "agy_response": None,
        "codex_messages": [],
        "codex_last_message": None,
        "timeout": False,
        "startup_timeout": False,
        "truncated": False,
        "reconnect_count": 0,
        "reconnect_aborted": False,
        "events_count": 0,
        "first_event_ms": None,
        "first_tool_ms": None,
        "last_progress_ms": None,
        "last_event_type": None,
        "tool_calls_count": 0,
        "auth_interrupted": False,
        "agy_not_logged_in": False,
        "input_tokens": None,
        "output_tokens": None,
        "thinking_tokens": None,
        "cached_tokens": None,
        "total_tokens": None,
        "diagnostics": [],
    }


def to_nullable_int(val: Any) -> Optional[int]:
    if val is None:
        return None
    if isinstance(val, str) and not val.strip():
        return None
    try:
        return int(val)
    except Exception:
        return None


def _is_image_file(path: Path) -> bool:
    if path.suffix.lower() in common.IMAGE_EXTENSIONS:
        return True
    try:
        with path.open("rb") as f:
            head = f.read(12)
        if head.startswith(b"\x89PNG\r\n\x1a\n") or head.startswith(b"\xff\xd8\xff") or head.startswith((b"GIF87a", b"GIF89a")):
            return True
        if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            return True
    except Exception:
        pass
    return False


def set_child_proxy_env(env: Dict[str, Optional[str]], for_agy: bool = False) -> Dict[str, Optional[str]]:
    proxy_info = common.get_system_proxy()
    source = proxy_info.get("source")
    if source == "disabled":
        for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            env[k] = None
        return {"raw": None, "redacted": None}

    raw_proxy = proxy_info.get("proxy")
    redacted = None
    if raw_proxy:
        redacted = common.redact_proxy_url(raw_proxy)
        is_override = source == "override"
        for upper, lower, val in (
            ("HTTP_PROXY", "http_proxy", raw_proxy),
            ("HTTPS_PROXY", "https_proxy", raw_proxy),
            ("ALL_PROXY", "all_proxy", raw_proxy),
            ("NO_PROXY", "no_proxy", "localhost,127.0.0.1,::1"),
        ):
            if is_override and upper != "NO_PROXY":
                env[upper] = val
                env[lower] = val
            else:
                has_existing = bool(os.environ.get(upper, "").strip() or os.environ.get(lower, "").strip())
                if not has_existing:
                    env[upper] = val
                    env[lower] = val
    else:
        raw_proxy = None

    if for_agy:
        has_any = bool(
            raw_proxy
            or env.get("HTTP_PROXY")
            or env.get("HTTPS_PROXY")
            or env.get("ALL_PROXY")
            or os.environ.get("HTTP_PROXY", "").strip()
            or os.environ.get("http_proxy", "").strip()
            or os.environ.get("HTTPS_PROXY", "").strip()
            or os.environ.get("https_proxy", "").strip()
        )
        if has_any and not os.environ.get("NODE_USE_ENV_PROXY", "").strip():
            env["NODE_USE_ENV_PROXY"] = "1"
    return {"raw": raw_proxy, "redacted": redacted}


def set_invocation_error(capture: Dict[str, Any], err_obj: Any, codex: bool = False) -> None:
    kind = common.get_error_kind(err_obj)
    if kind == "quota":
        capture["quota"] = True
    if kind == "model":
        capture["model_error"] = True
    if codex and common.get_codex_auth_interrupted(err_obj):
        capture["auth_interrupted"] = True


def _slice_file_lines(path: Path, start: int, end: int) -> str:
    """Stream requested 1-based inclusive line range without splitting the entire file if large."""
    if start <= 0:
        text = path.read_text(encoding="utf-8-sig")
        return re.sub(r"\r\n?", "\n", text).rstrip("\n")

    sliced: List[str] = []
    total_lines = 0
    with path.open("r", encoding="utf-8-sig", errors="replace", newline=None) as f:
        for idx, raw_line in enumerate(f, start=1):
            total_lines = idx
            if idx < start:
                continue
            if idx > end:
                break
            sliced.append(f"L{idx}: {raw_line.rstrip(chr(10)).rstrip(chr(13))}")
    if total_lines == 0 or start > total_lines:
        raise RuntimeError(f"ORCHESTRA_ARGS: Start line {start} exceeds line count ({total_lines}) of {path}.")
    return "\n".join(sliced)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Cowork Lite one-shot model runner")
    p.add_argument("--model", default="")
    p.add_argument("--preset", default="")
    p.add_argument("--prompt", default=None)
    p.add_argument("--prompt-file", default=None)
    p.add_argument("--access", default=None)
    p.add_argument("--work-dir", default=os.getcwd())
    p.add_argument("--effort", default="")
    p.add_argument("--service-tier", default="")
    p.add_argument("--no-fast", action="store_true")
    p.add_argument("--out-file", default="")
    p.add_argument("--json-schema", default="")
    p.add_argument("--context-files", action="append", default=[])
    p.add_argument("--images", action="append", default=[])
    p.add_argument("--tags", action="append", default=[])
    p.add_argument("--stream-stdout", action="store_true")
    p.add_argument("--timeout-sec", type=int, default=600)
    p.add_argument("--connect-timeout-sec", type=int, default=0)
    p.add_argument("--allow-codex-shell", action="store_true")
    p.add_argument("--allow-read-tools", action="store_true")
    p.add_argument("--no-read-tools", action="store_true")
    p.add_argument("--read-tools-mode", choices=["auto", "on", "off"], default="auto")
    p.add_argument("--allow-web", action="store_true")
    p.add_argument("--no-web", action="store_true")
    p.add_argument("--web-mode", choices=["auto", "on", "off"], default="auto")
    p.add_argument("--full-codex-config", action="store_true")
    p.add_argument("--keep-session", action="store_true")
    p.add_argument("--enable-agy-slash-commands", action="store_true")
    p.add_argument("--agy-settings", default="")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--registry-path", default="")
    p.add_argument("--min-quota-pct", type=int, default=-1)
    p.add_argument("--no-pre-switch", action="store_true")
    p.add_argument("--wait-running-sec", type=float, default=180.0)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    start_t = time.monotonic()
    invocation_id = uuid.uuid4().hex[:12]
    codex_temp_out: Optional[Path] = None

    exit_code = 0
    error_message: Optional[str] = None
    provider_exit: Optional[int] = None
    output_path: Optional[str] = None
    has_explicit_out_file = False
    dry_data: Dict[str, Any] = {}
    capture = new_capture()

    model_id: Optional[str] = None
    channel: Optional[str] = None
    preset_name: Optional[str] = None
    effort = ""
    effective_service_tier: Optional[str] = None
    attempts = 1
    account_switched = False
    codex_shell_enabled = False
    codex_fast_config = False
    codex_slim_features = False
    codex_model_catalog_cached = False
    codex_ephemeral = False
    agy_direct_exe = False
    agy_slash_commands_disabled = False
    agy_sandbox = False
    effective_connect_timeout = 0
    reconnect_abort_limit = 2
    proxy_url: Optional[str] = None
    reported_proxy_url: Optional[str] = None
    inline_response: Optional[str] = None
    response_truncated = False
    spawn_to_first_event_ms: Optional[float] = None
    first_event_to_done_ms: Optional[float] = None
    quota_check_ms: Optional[float] = None
    context_entries: List[Dict[str, Any]] = []
    image_paths: List[Path] = []
    auto_detected: Dict[str, Any] = {"images": 0, "read_tools": False, "web_search": False}
    cockpit_quota_info: Optional[Dict[str, Any]] = None

    try:
        parser = build_parser()
        raw_argv = sys.argv[1:] if argv is None else list(argv)
        args = parser.parse_args(common.normalize_cli_args(raw_argv))

        model = args.model or ""
        effort = args.effort or ""
        allow_codex_shell = bool(args.allow_codex_shell)
        allow_read_tools = bool(args.allow_read_tools or args.read_tools_mode == "on")
        no_read_tools = bool(args.no_read_tools or args.read_tools_mode == "off")
        allow_web = bool(args.allow_web or args.web_mode == "on")
        no_web = bool(args.no_web or args.web_mode == "off")
        full_codex_config = bool(args.full_codex_config)
        tags_raw = list(args.tags or [])

        reg_path = common.get_registry_path(args.registry_path)
        registry = common.read_json_file(reg_path)
        if not isinstance(registry, dict):
            raise RuntimeError(f"ORCHESTRA_EXTERNAL: Missing registry file: {reg_path}")
        active_presets = common.get_registry_presets(registry) or PRESETS

        preset_spec = None
        if args.preset and args.preset.strip():
            key = args.preset.strip().lower()
            if key not in active_presets:
                allowed = ", ".join(sorted(active_presets.keys()))
                raise RuntimeError(
                    f"ORCHESTRA_ARGS: Unsupported -Preset '{args.preset}'. Use {allowed}."
                )
            preset_spec = active_presets[key]
            preset_name = preset_spec["name"]
            if not model.strip():
                model = preset_spec["model"]
            if not effort.strip():
                effort = preset_spec["effort"]
            if preset_spec["shell"]:
                allow_codex_shell = True
            if preset_spec["full_cfg"]:
                full_codex_config = True
            if preset_spec["tag"]:
                tags_raw.append(preset_spec["tag"])

        if not model.strip():
            raise RuntimeError("ORCHESTRA_ARGS: Specify -Model or -Preset.")

        has_prompt = args.prompt is not None
        has_prompt_file = args.prompt_file is not None
        if has_prompt == has_prompt_file:
            raise RuntimeError("ORCHESTRA_ARGS: Specify exactly one of -Prompt or -PromptFile.")

        access = args.access if args.access is not None else (preset_spec["access_default"] if preset_spec else "read")
        if access not in ("read", "write") or args.timeout_sec < 0 or args.connect_timeout_sec < 0:
            raise RuntimeError("ORCHESTRA_ARGS: Invalid -Access or timeout.")

        work_dir_path = Path(args.work_dir).expanduser().resolve()
        if not work_dir_path.is_dir():
            raise RuntimeError("ORCHESTRA_ARGS: WorkDir does not exist.")
        work_dir = str(work_dir_path)

        if has_prompt_file:
            pf = Path(args.prompt_file).expanduser()
            if not pf.is_absolute():
                pf = work_dir_path / pf
            if not pf.is_file():
                raise RuntimeError("ORCHESTRA_ARGS: PromptFile does not exist.")
            prompt = pf.read_text(encoding="utf-8-sig")
        else:
            prompt = args.prompt or ""

        if not prompt.strip():
            raise RuntimeError("ORCHESTRA_ARGS: Prompt cannot be empty.")

        raw_user_prompt = prompt
        if preset_spec and preset_spec.get("prefix"):
            prompt = f"[Output Contract] {preset_spec['prefix']}\n\n{prompt}"

        # Parse --images + auto-detect local image paths mentioned in prompt
        seen_imgs = set()

        def _register_image(img_path: Path, is_auto: bool = False) -> None:
            rp = img_path.resolve()
            if not rp.is_file():
                raise RuntimeError(f"ORCHESTRA_ARGS: Image file does not exist: {rp}")
            if not _is_image_file(rp):
                raise RuntimeError(f"ORCHESTRA_ARGS: Unsupported image format (use png/jpg/webp/gif): {rp}")
            key = str(rp)
            if key not in seen_imgs:
                seen_imgs.add(key)
                image_paths.append(rp)
                if is_auto:
                    auto_detected["images"] += 1

        for raw_img in args.images or []:
            if raw_img is None:
                continue
            for part in str(raw_img).split(","):
                trimmed = part.strip()
                if not trimmed:
                    continue
                norm_img = trimmed.replace("\\", "/") if not os.path.isabs(trimmed) else trimmed
                ip = Path(norm_img).expanduser()
                if not ip.is_absolute():
                    ip = work_dir_path / ip
                _register_image(ip, is_auto=False)

        for auto_img in _auto_extract_prompt_images(raw_user_prompt, work_dir_path):
            _register_image(auto_img, is_auto=True)

        # Parse --context-files with optional :start-end (1-based inclusive)
        seen_ctx = set()
        for raw_ctx in args.context_files or []:
            if raw_ctx is None:
                continue
            for part in str(raw_ctx).split(","):
                trimmed = part.strip()
                if not trimmed:
                    continue
                file_part = trimmed
                line_start = 0
                line_end = 0
                m = re.match(r"^(?P<file>.+):(?P<start>\d+)(?:-(?P<end>\d+))?$", trimmed)
                if m:
                    file_part = m.group("file")
                    line_start = int(m.group("start"))
                    line_end = line_start if m.group("end") is None else int(m.group("end"))
                    if line_start < 1 or line_end < line_start:
                        raise RuntimeError(f"ORCHESTRA_ARGS: Invalid line range in ContextFile: {trimmed}")
                norm_file = file_part.replace("\\", "/") if not os.path.isabs(file_part) else file_part
                fp = Path(norm_file).expanduser()
                if not fp.is_absolute():
                    fp = work_dir_path / fp
                resolved_ctx = fp.resolve()
                if not resolved_ctx.is_file():
                    raise RuntimeError(f"ORCHESTRA_ARGS: ContextFile does not exist: {resolved_ctx}")
                # Guard against binary images accidentally passed in --context-files
                if line_start == 0 and _is_image_file(resolved_ctx):
                    _register_image(resolved_ctx, is_auto=True)
                    continue
                ctx_key = f"{resolved_ctx}|{line_start}|{line_end}"
                if ctx_key not in seen_ctx:
                    seen_ctx.add(ctx_key)
                    context_entries.append({"path": resolved_ctx, "start": line_start, "end": line_end})

        if context_entries:
            ctx_blocks: List[str] = []
            total_ctx_bytes = 0
            for entry in context_entries:
                p: Path = entry["path"]
                ctx_text = _slice_file_lines(p, entry["start"], entry["end"])
                try:
                    rel_label = str(p.relative_to(work_dir_path))
                except ValueError:
                    rel_label = p.name
                if entry["start"] > 0:
                    last_ln = entry["start"] + ctx_text.count("\n")
                    ctx_label = f"{rel_label}:L{entry['start']}-L{last_ln}"
                else:
                    ctx_label = rel_label
                total_ctx_bytes += len(ctx_text.encode("utf-8"))
                ctx_blocks.append(f"=====CONTEXT_PACK: {ctx_label}=====\n{ctx_text}\n=====END_CONTEXT_PACK=====")
            if total_ctx_bytes > 40960:
                kb = round(total_ctx_bytes / 1024.0, 1)
                sys.stderr.write(f"Note: Context pack is {kb}KB (>40KB); consider slicing with path:start-end.\n")
            prompt = "\n\n".join(ctx_blocks) + "\n\n=====TASK_INSTRUCTIONS=====\n" + prompt

        model_obj, suffix_effort = common.resolve_model_with_suffix(registry, model)
        if not model_obj:
            raise RuntimeError(f"ORCHESTRA_ARGS: Unknown model or alias: {model}")
        if not effort.strip() and suffix_effort:
            effort = suffix_effort

        model_id = str(model_obj.get("id", ""))
        channel = str(model_obj.get("channel", ""))
        is_read_only = bool(model_obj.get("read_only", False))
        invoke = model_obj.get("invoke") or {}

        if is_read_only and access != "read":
            raise RuntimeError(f"ORCHESTRA_ARGS: Model {model_id} is read-only; use -Access read.")
        if args.agy_settings.strip() and channel != "agy":
            raise RuntimeError("ORCHESTRA_ARGS: -AgySettings is only supported on the agy channel.")

        tags: List[str] = []
        for raw_t in tags_raw:
            for part in str(raw_t).split(","):
                t = part.strip()
                if t:
                    tags.append(t)

        supported_efforts = [str(e) for e in (invoke.get("efforts") or [])]
        if not effort.strip():
            effort = str(invoke.get("default_effort", "high") or "high")
        if effort not in ("low", "medium", "high", "xhigh", "max", "ultra", "persistent") or effort not in supported_efforts:
            raise RuntimeError(
                f"ORCHESTRA_ARGS: Unsupported effort '{effort}' for {model_id} (supported: {', '.join(supported_efforts)})."
            )

        flag = str(invoke.get("model_flag", "") or "")
        if not flag.strip():
            raise RuntimeError("ORCHESTRA_EXTERNAL: Missing invoke.model_flag.")
        flag = flag.replace("{effort}", effort)

        if channel == "codex":
            if args.no_fast:
                effective_service_tier = "default"
            elif args.service_tier.strip():
                effective_service_tier = args.service_tier.strip().lower()
            else:
                effective_service_tier = str(invoke.get("service_tier", "") or "") or None
            if effective_service_tier and effective_service_tier not in ("default", "fast", "flex", "priority"):
                raise RuntimeError(f"ORCHESTRA_ARGS: Unsupported -ServiceTier '{effective_service_tier}'.")

        rotation_setting = invoke.get("account_rotation", False)
        rotation_enabled = bool(channel == "codex" and isinstance(rotation_setting, bool) and rotation_setting and not args.dry_run)
        codex_home_path = common.get_codex_home()
        rotation_wait_ms = 0
        max_retries = 0
        if rotation_enabled:
            rotation_wait_ms = common.get_rotation_wait_ms(invoke)
            max_retries = max(0, int(invoke.get("rotation_max_retries", 2) or 0))

        if args.out_file.strip():
            op = Path(args.out_file).expanduser()
            if not op.is_absolute():
                op = work_dir_path / op
            output_path = str(op.resolve())
            has_explicit_out_file = True

        schema_path: Optional[str] = None
        if args.json_schema.strip():
            sp = Path(args.json_schema).expanduser()
            if not sp.is_absolute():
                sp = work_dir_path / sp
            sp = sp.resolve()
            if not sp.is_file():
                raise RuntimeError("ORCHESTRA_ARGS: JsonSchema does not exist.")
            schema_path = str(sp)

        child_env: Dict[str, Optional[str]] = {}
        if os.environ.get("MODEL_ORCHESTRA_CODEX_HOME", "").strip():
            child_env["CODEX_HOME"] = str(codex_home_path)

        if args.connect_timeout_sec > 0:
            effective_connect_timeout = args.connect_timeout_sec
        elif channel == "codex":
            effective_connect_timeout = int(invoke.get("connect_timeout_sec", 25) or 25)
        if args.timeout_sec > 0 and effective_connect_timeout > args.timeout_sec:
            effective_connect_timeout = args.timeout_sec
        reconnect_abort_limit = int(invoke.get("reconnect_abort_count", 2) or 2)

        arguments: List[str] = []
        stdin_text: Optional[str] = None
        prompt_in_file = False

        if channel == "codex":
            # Zero-config auto-activation for web search and read-only repo tools
            if no_web:
                allow_web = False
            elif not allow_web and _WEB_INTENT_RE.search(raw_user_prompt):
                allow_web = True
                auto_detected["web_search"] = True

            if no_read_tools:
                allow_read_tools = False
            elif not allow_read_tools and access == "read":
                if _CROSS_REPO_INTENT_RE.search(raw_user_prompt):
                    allow_read_tools = True
                    auto_detected["read_tools"] = True
                elif (
                    preset_name in ("code", "review")
                    and len(context_entries) == 0
                    and len(image_paths) == 0
                    and len(raw_user_prompt.strip()) > 12
                    and _is_code_workspace(work_dir_path)
                ):
                    allow_read_tools = True
                    auto_detected["read_tools"] = True

            proxy_set = set_child_proxy_env(child_env, for_agy=False)
            proxy_url = proxy_set["raw"]
            reported_proxy_url = proxy_set["redacted"]

            needs_plugin_tools = any(t in ("image_gen", "office", "ppt") for t in tags)
            direct_workspace_write = access == "write" and output_path is None
            codex_shell_enabled = bool(
                allow_codex_shell or allow_read_tools or needs_plugin_tools or direct_workspace_write
            )
            codex_ephemeral = not bool(args.keep_session)

            if args.dry_run:
                executable = common.get_codex_executable_hint(codex_home_path)
            else:
                executable = common.resolve_codex_exe(codex_home_path)
                if proxy_url and os.environ.get("MODEL_ORCHESTRA_SKIP_PROXY_PRECHECK") != "1":
                    pcheck = common.test_local_proxy(proxy_url, timeout_ms=1200)
                    if not pcheck["reachable"]:
                        raise RuntimeError("ORCHESTRA_EXTERNAL: " + str(pcheck["detail"]))

            # Keep fast_config active even for write/read-tools unless plugins/full-config are requested
            codex_cfg_overrides = None
            if not full_codex_config and not needs_plugin_tools:
                codex_cfg_overrides = common.get_codex_essential_config_overrides(codex_home_path)
                if codex_cfg_overrides["fast_config_supported"]:
                    codex_fast_config = True

            arguments.extend(
                [
                    "exec",
                    "--json",
                    "-s",
                    "read-only" if access == "read" else "workspace-write",
                    "-c",
                    'approval_policy="never"',
                    "--disable",
                    "unbounded_connection_retries",
                    "--skip-git-repo-check",
                    "-c",
                    "notify=[]",
                ]
            )
            if codex_fast_config and codex_cfg_overrides:
                arguments.extend(["--ignore-user-config", "--ignore-rules"])
                arguments.extend(codex_cfg_overrides["config_args"])

            # Strip unrelated desktop/multi-agent/snapshot tool bloat while preserving model intelligence
            if not full_codex_config:
                codex_slim_features = True
                for feat in CODEX_NOISE_FEATURES:
                    arguments.extend(["--disable", feat])
                if "image_gen" not in tags:
                    arguments.extend(["--disable", "image_generation"])

            if not allow_web and not needs_plugin_tools:
                arguments.extend(["-c", 'web_search="disabled"'])

            if effective_service_tier:
                arguments.extend(["-c", f'service_tier="{effective_service_tier}"'])
            if not full_codex_config:
                cat_override = common.get_codex_model_catalog_override(codex_home_path, model_slug=flag)
                if cat_override["applied"]:
                    arguments.extend(cat_override["config_args"])
                    codex_model_catalog_cached = True
            if codex_ephemeral:
                arguments.append("--ephemeral")

            arguments.extend(["-C", work_dir, "-m", flag, "-c", f'model_reasoning_effort="{effort}"'])
            if not codex_shell_enabled:
                arguments.extend(["--disable", "shell_tool", "--disable", "unified_exec"])

            for img_p in image_paths:
                arguments.extend(["-i", str(img_p)])

            # Never pass --add-dir for input context/prompt files or external --out-file:
            # write Codex -o to a temp file and publish atomically in wrapper after success.
            if output_path:
                norm_work = work_dir.rstrip("/") + "/"
                if output_path.startswith(norm_work):
                    arguments.extend(["-o", output_path])
                elif args.dry_run:
                    arguments.extend(["-o", output_path])
                else:
                    codex_temp_out = Path(tempfile.gettempdir()) / f"cowork-out-{invocation_id}.tmp"
                    arguments.extend(["-o", str(codex_temp_out)])

            if schema_path:
                arguments.extend(["--output-schema", schema_path])
            arguments.append("-")
            stdin_text = prompt

        elif channel == "agy":
            proxy_set = set_child_proxy_env(child_env, for_agy=True)
            proxy_url = proxy_set["raw"]
            reported_proxy_url = proxy_set["redacted"]

            executable = common.get_agy_executable_path() if args.dry_run else common.resolve_agy_executable()
            agy_direct_exe = True

            # Use stream-json stdin + output: eliminates .cowork-prompt-*.md temp files & saves 1 tool round-trip
            arguments.extend(["--model", flag, "--input-format", "stream-json", "--output-format", "stream-json"])
            if not args.enable_agy_slash_commands:
                agy_slash_commands_disabled = True
                arguments.append("--disable-slash-commands")
            if args.agy_settings.strip():
                arguments.extend(["--settings", args.agy_settings.strip()])
            arguments.extend(["--print-timeout", f"{args.timeout_sec}s"])
            if access == "read":
                agy_sandbox = True
                arguments.append("--sandbox")
            else:
                arguments.append("--dangerously-skip-permissions")
            if schema_path:
                arguments.extend(["--json-schema", schema_path])

            if image_paths:
                norm_work = work_dir.rstrip("/") + "/"
                added_img_dirs = set()
                img_lines: List[str] = []
                for img_p in image_paths:
                    img_str = str(img_p)
                    img_lines.append(f"- {img_str}")
                    parent_str = str(img_p.parent)
                    if not (parent_str.rstrip("/") + "/").startswith(norm_work) and parent_str not in added_img_dirs:
                        added_img_dirs.add(parent_str)
                        arguments.extend(["--add-dir", parent_str])
                prompt = (
                    "[Attached Image Files — call `view_file` on each image path first to inspect actual pixels before answering]:\n"
                    + "\n".join(img_lines)
                    + "\n\n"
                    + prompt
                )

            stdin_text = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False)
        else:
            raise RuntimeError(f"ORCHESTRA_EXTERNAL: Unsupported channel: {channel}")

        if args.dry_run:
            dry_data = {
                "dry_run": True,
                "executable": executable,
                "arguments": arguments,
                "stdin": stdin_text,
                "prompt_in_file": prompt_in_file,
                "access": access,
                "work_dir": work_dir,
                "connect_timeout_sec": effective_connect_timeout,
            }
        else:
            if output_path:
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)

            previous_auth_after: Optional[str] = None
            previous_auth_known = False
            tried_account_ids: List[str] = []
            in_batch_pgroup = os.environ.get("COWORK_IN_BATCH_PGROUP") == "1"
            deadline = (start_t + args.timeout_sec) if args.timeout_sec > 0 else None

            # Proactive Cockpit quota check & pre-switch before Codex invocation
            if rotation_enabled and not args.no_pre_switch:
                ctx_bytes = len(prompt.encode("utf-8"))
                min_q_override = args.min_quota_pct if args.min_quota_pct >= 0 else None
                try:
                    cockpit_quota_info = common.ensure_codex_quota_or_switch(
                        preset=preset_name,
                        effort=effort,
                        context_bytes=ctx_bytes,
                        min_hourly_override=min_q_override,
                        invoke=invoke,
                        refresh=False,
                        auto_switch=True,
                        codex_home=codex_home_path,
                        rotation_wait_ms=rotation_wait_ms,
                        wait_running_sec=max(0.0, float(args.wait_running_sec)),
                    )
                    quota_check_ms = cockpit_quota_info.get("quota_check_ms")
                    if cockpit_quota_info.get("switched"):
                        account_switched = True
                        fr = cockpit_quota_info.get("from_account") or {}
                        ac = cockpit_quota_info.get("active_account") or {}
                        sys.stderr.write(
                            f"Cockpit pre-switch: {fr.get('email') or fr.get('id')} (5h={fr.get('hourly_pct')}%) "
                            f"-> {ac.get('email') or ac.get('id')} (5h={ac.get('hourly_pct')}%, 7d={ac.get('weekly_pct')}%)\n"
                        )
                    elif cockpit_quota_info.get("deferred"):
                        rt = cockpit_quota_info.get("running_tasks") or []
                        sys.stderr.write(
                            f"Note: Deferred Cockpit switch because {len(rt)} active codex exec task(s) are still running.\n"
                        )
                    elif cockpit_quota_info.get("available") and cockpit_quota_info.get("sufficient") is False:
                        ac = cockpit_quota_info.get("active_account") or {}
                        th = cockpit_quota_info.get("threshold") or {}
                        sys.stderr.write(
                            f"Note: Codex quota low ({ac.get('email') or ac.get('id')}: 5h={ac.get('hourly_pct')}%, "
                            f"threshold>={th.get('min_hourly_pct')}%) and no higher candidate available.\n"
                        )
                    # Adaptive tier step-down when quota is tight (keep high reasoning, trade speed for ~2x runway)
                    if (
                        not args.service_tier.strip()
                        and not args.no_fast
                        and effective_service_tier == "fast"
                        and cockpit_quota_info.get("recommended_service_tier") == "default"
                    ):
                        effective_service_tier = "default"
                        arguments = ['service_tier="default"' if a == 'service_tier="fast"' else a for a in arguments]
                        sys.stderr.write("Note: Tight Codex quota across accounts -> stepped service_tier down to default (keeping effort intact).\n")
                    cur_active_id = (cockpit_quota_info.get("active_account") or {}).get("id")
                    if cur_active_id:
                        tried_account_ids.append(str(cur_active_id))
                except Exception as exc:
                    cockpit_quota_info = {"available": False, "error": str(exc)}

            for attempt in range(1, 2 + max_retries):
                if deadline is not None:
                    rem_sec = deadline - time.monotonic()
                    if rem_sec <= 1.0:
                        capture["timeout"] = True
                        error_message = "Invocation timed out across retry budget."
                        exit_code = 3
                        break
                else:
                    rem_sec = 0.0

                attempts = attempt
                capture = new_capture()
                spawn_to_first_event_ms = None
                first_event_to_done_ms = None
                provider_exit = None
                exit_code = 3
                error_message = None
                attempt_switched = False
                auth_before: Optional[str] = None
                auth_after: Optional[str] = None
                auth_before_known = False
                auth_after_known = False

                if rotation_enabled:
                    # Wait briefly if a sibling process is actively executing a Cockpit switch
                    with common.codex_switch_lock(timeout_sec=10.0):
                        pass
                    common.wait_cockpit_quiet(codex_home_path, rotation_wait_ms)
                    try:
                        auth_before = common.get_codex_auth_fingerprint(codex_home_path)
                        auth_before_known = True
                    except Exception:
                        pass
                    if previous_auth_known and auth_before_known and previous_auth_after != auth_before:
                        attempt_switched = True
                        account_switched = True

                attempt_start = time.monotonic()

                def _check_reconnect(text_line: str) -> None:
                    if channel != "codex" or not text_line.strip():
                        return
                    if re.search(r"(?:\breconnecting\s*\.\.\.|\bstream disconnected\b|\berror sending request for url\b)", text_line, re.I):
                        capture["reconnect_count"] += 1
                        if reconnect_abort_limit > 0 and capture["reconnect_count"] >= reconnect_abort_limit:
                            capture["reconnect_aborted"] = True
                            capture["failed"] = True

                def _on_stderr(err_line: str) -> None:
                    _check_reconnect(err_line)

                def _should_abort() -> bool:
                    return bool(capture["reconnect_aborted"])

                def _is_handshake_ready() -> bool:
                    return capture["events_count"] > 0

                def _on_stdout(line: str) -> None:
                    try:
                        ev = json.loads(line)
                    except Exception:
                        capture["diagnostics"].append(line)
                        sys.stderr.write(line + "\n")
                        _check_reconnect(line)
                        return
                    if not isinstance(ev, dict):
                        capture["diagnostics"].append(line)
                        sys.stderr.write(line + "\n")
                        _check_reconnect(line)
                        return
                    capture["events_count"] += 1
                    now_ev_ms = round((time.monotonic() - attempt_start) * 1000.0, 1)
                    if capture["first_event_ms"] is None:
                        capture["first_event_ms"] = now_ev_ms
                    capture["last_progress_ms"] = now_ev_ms
                    if args.stream_stdout:
                        sys.stdout.write(line + "\n")
                        sys.stdout.flush()

                    if channel == "codex":
                        ev_type = str(ev.get("type", ""))
                        if ev_type:
                            capture["last_event_type"] = ev_type
                        item_obj = ev.get("item") if isinstance(ev.get("item"), dict) else None
                        item_type = str(item_obj.get("type", "")) if item_obj else ""
                        if item_type and any(tok in item_type for tok in ("command", "tool", "mcp", "web_search", "function")):
                            if ev_type in ("item.started", "item.created"):
                                capture["tool_calls_count"] += 1
                            if capture["first_tool_ms"] is None:
                                capture["first_tool_ms"] = now_ev_ms
                        if ev_type == "item.completed":
                            if item_obj is not None and item_type == "agent_message":
                                msg_text = str(item_obj.get("text", "") or "")
                                if msg_text.strip():
                                    capture["codex_messages"].append(msg_text)
                                    capture["codex_last_message"] = msg_text
                        elif ev_type == "turn.completed":
                            usage = ev.get("usage")
                            if isinstance(usage, dict):
                                capture["input_tokens"] = to_nullable_int(usage.get("input_tokens"))
                                capture["output_tokens"] = to_nullable_int(usage.get("output_tokens"))
                                think = to_nullable_int(usage.get("reasoning_output_tokens"))
                                if think is None:
                                    think = to_nullable_int(usage.get("thinking_tokens"))
                                capture["thinking_tokens"] = think
                                cached = to_nullable_int(usage.get("cached_input_tokens"))
                                if cached is None:
                                    cached = to_nullable_int(usage.get("cached_tokens"))
                                capture["cached_tokens"] = cached
                                tot = to_nullable_int(usage.get("total_tokens"))
                                if tot is None and capture["input_tokens"] is not None and capture["output_tokens"] is not None:
                                    tot = capture["input_tokens"] + capture["output_tokens"]
                                capture["total_tokens"] = tot
                            capture["saw_completion"] = True
                        elif ev_type in ("error", "turn.failed"):
                            _check_reconnect(json.dumps(ev, ensure_ascii=False))
                            if ev_type == "turn.failed" or not capture["reconnect_aborted"]:
                                capture["failed"] = True
                                set_invocation_error(capture, ev, codex=True)
                    else:
                        if str(ev.get("event", "")) == "result":
                            res_obj = ev.get("result") if isinstance(ev.get("result"), dict) else {}
                            usage = res_obj.get("usage") if isinstance(res_obj.get("usage"), dict) else ev.get("usage")
                            if isinstance(usage, dict):
                                capture["input_tokens"] = to_nullable_int(usage.get("input_tokens"))
                                capture["output_tokens"] = to_nullable_int(usage.get("output_tokens"))
                                capture["thinking_tokens"] = to_nullable_int(usage.get("thinking_tokens"))
                                cached = to_nullable_int(usage.get("cache_read_tokens"))
                                if cached is None:
                                    cached = to_nullable_int(usage.get("cached_tokens"))
                                if cached is None:
                                    cached = to_nullable_int(usage.get("cached_input_tokens"))
                                capture["cached_tokens"] = cached
                                tot = to_nullable_int(usage.get("total_tokens"))
                                if tot is None and capture["input_tokens"] is not None and capture["output_tokens"] is not None:
                                    tot = capture["input_tokens"] + capture["output_tokens"]
                                capture["total_tokens"] = tot
                            if str(res_obj.get("status", "")) == "SUCCESS":
                                capture["saw_completion"] = True
                                capture["agy_response"] = res_obj.get("response")
                            else:
                                capture["failed"] = True
                                set_invocation_error(capture, res_obj, codex=False)
                                set_invocation_error(capture, res_obj.get("response"), codex=False)

                process_exception: Optional[str] = None
                proc_result: Optional[Dict[str, Any]] = None
                attempt_timeout = rem_sec if deadline is not None else float(args.timeout_sec)
                attempt_conn_timeout = (
                    min(float(effective_connect_timeout), attempt_timeout)
                    if (effective_connect_timeout > 0 and attempt_timeout > 0)
                    else float(effective_connect_timeout)
                )
                try:
                    proc_result = common.run_process(
                        file_path=executable,
                        arguments=arguments,
                        input_text=stdin_text,
                        work_dir=work_dir,
                        timeout_sec=attempt_timeout,
                        startup_timeout_sec=attempt_conn_timeout,
                        environment=child_env,
                        on_stdout=_on_stdout,
                        on_stderr=_on_stderr,
                        should_abort=_should_abort,
                        is_handshake_ready=_is_handshake_ready,
                        forward_stderr=True,
                        new_session=(not in_batch_pgroup),
                    )
                except Exception as exc:
                    process_exception = str(exc)
                    capture["failed"] = True
                    capture["diagnostics"].append(process_exception)
                finally:
                    attempt_done_ms = round((time.monotonic() - attempt_start) * 1000.0, 1)
                    if capture["first_event_ms"] is not None:
                        spawn_to_first_event_ms = round(float(capture["first_event_ms"]), 1)
                        first_event_to_done_ms = round(max(0.0, attempt_done_ms - float(capture["first_event_ms"])), 1)
                    if rotation_enabled:
                        try:
                            auth_after = common.get_codex_auth_fingerprint(codex_home_path)
                            auth_after_known = True
                        except Exception:
                            pass
                        if auth_before_known and auth_after_known and auth_before != auth_after:
                            attempt_switched = True
                            account_switched = True
                        previous_auth_after = auth_after
                        previous_auth_known = auth_after_known

                stderr_text = ""
                if proc_result is not None:
                    provider_exit = proc_result["exit_code"]
                    capture["timeout"] = bool(proc_result["timeout"])
                    capture["startup_timeout"] = bool(proc_result["startup_timeout"])
                    capture["truncated"] = bool(proc_result["truncated"])
                    if proc_result["aborted"]:
                        capture["failed"] = True
                    stderr_text = "\n".join(proc_result["stderr"])

                if channel == "agy" and re.search(r"not logged into Antigravity|Please sign in", stderr_text, re.I):
                    capture["agy_not_logged_in"] = True
                    capture["failed"] = True
                if capture["timeout"] or capture["truncated"]:
                    capture["failed"] = True

                attempt_failed = provider_exit is None or provider_exit != 0 or capture["failed"] or not capture["saw_completion"]
                if attempt_failed:
                    if stderr_text.strip():
                        set_invocation_error(capture, stderr_text, codex=(channel == "codex"))
                    for diag in capture["diagnostics"]:
                        set_invocation_error(capture, diag, codex=(channel == "codex"))

                if provider_exit == 0 and not capture["failed"] and capture["saw_completion"]:
                    capture["quota"] = False
                    exit_code = 0
                    error_message = None
                    break
                if capture["startup_timeout"]:
                    error_message = f"Startup handshake timed out after {effective_connect_timeout}s (check proxy/network)."
                    break
                if capture["timeout"]:
                    stage = (
                        f"startup_timeout (no events within {effective_connect_timeout}s)"
                        if capture["startup_timeout"]
                        else f"total_timeout (last_event={capture['last_event_type']}, tool_calls={capture['tool_calls_count']}, last_progress_ms={capture['last_progress_ms']})"
                    )
                    error_message = f"Invocation timed out [{stage}]; process tree terminated."
                    break
                if capture["reconnect_aborted"] and not attempt_switched:
                    error_message = f"Connection aborted after {capture['reconnect_count']} repeated disconnect failures."
                    break
                if capture["model_error"]:
                    error_message = "Model is unsupported by the selected executable/account."
                    break
                if capture["agy_not_logged_in"]:
                    error_message = "Antigravity CLI credentials unavailable. Run `agy` once in terminal to sign in."
                    break

                # Replay safety: only auto-retry read-only calls or calls that failed before executing tools
                side_effect_safe = access == "read" or capture["events_count"] <= 2
                retryable = (
                    rotation_enabled
                    and side_effect_safe
                    and attempt <= max_retries
                    and (capture["quota"] or capture["auth_interrupted"])
                )
                if retryable:
                    if capture["quota"] and not args.no_pre_switch:
                        try:
                            sw_res = common.ensure_codex_quota_or_switch(
                                preset=preset_name,
                                effort=effort,
                                context_bytes=len(prompt.encode("utf-8")),
                                min_hourly_override=args.min_quota_pct if args.min_quota_pct >= 0 else None,
                                invoke=invoke,
                                refresh=True,
                                force_switch=True,
                                exclude_ids=tried_account_ids,
                                auto_switch=True,
                                codex_home=codex_home_path,
                                rotation_wait_ms=rotation_wait_ms,
                                wait_running_sec=max(0.0, float(args.wait_running_sec)),
                            )
                            cockpit_quota_info = sw_res
                            if sw_res.get("switched"):
                                account_switched = True
                                new_id = (sw_res.get("active_account") or {}).get("id")
                                if new_id and new_id not in tried_account_ids:
                                    tried_account_ids.append(str(new_id))
                                ac = sw_res.get("active_account") or {}
                                sys.stderr.write(
                                    f"Cockpit quota-retry switch -> {ac.get('email') or ac.get('id')} "
                                    f"(5h={ac.get('hourly_pct')}%, 7d={ac.get('weekly_pct')}%)\n"
                                )
                                continue
                        except Exception:
                            pass
                    if rotation_wait_ms > 0:
                        time.sleep(rotation_wait_ms / 1000.0)
                    continue

                if capture["quota"]:
                    exit_code = 4
                    error_message = "Provider quota exhausted."
                elif capture["truncated"]:
                    error_message = "Provider output was truncated."
                elif process_exception is not None:
                    exit_code = common.get_exit_code(process_exception)
                    error_message = process_exception
                else:
                    tail_diag = ""
                    if capture["diagnostics"]:
                        tail_diag = f" ({capture['diagnostics'][-1][:200]})"
                    elif stderr_text.strip():
                        tail_diag = f" ({stderr_text.strip().splitlines()[-1][:200]})"
                    error_message = f"Provider failed or returned no completion event.{tail_diag}"
                break

            if exit_code == 0 and codex_temp_out is not None and output_path is not None:
                if codex_temp_out.is_file():
                    Path(output_path).write_bytes(codex_temp_out.read_bytes())
                elif capture["codex_last_message"] is not None:
                    Path(output_path).write_text(str(capture["codex_last_message"]), encoding="utf-8")

            if exit_code == 0 and channel == "agy" and output_path is not None:
                if capture["agy_response"] is None:
                    raise RuntimeError("ORCHESTRA_EXTERNAL: Successful agy result has no response.")
                resp_text = (
                    capture["agy_response"]
                    if isinstance(capture["agy_response"], str)
                    else json.dumps(capture["agy_response"], ensure_ascii=False)
                )
                Path(output_path).write_text(resp_text, encoding="utf-8")

            if exit_code == 0 and not has_explicit_out_file:
                inspect_text = ""
                if channel == "agy" and capture["agy_response"] is not None:
                    inspect_text = (
                        capture["agy_response"]
                        if isinstance(capture["agy_response"], str)
                        else json.dumps(capture["agy_response"], ensure_ascii=False)
                    )
                elif channel == "codex" and capture["codex_last_message"] is not None:
                    inspect_text = str(capture["codex_last_message"])
                if len(inspect_text) > 64000:
                    spill = Path(tempfile.gettempdir()) / f"cowork-response-{invocation_id}.md"
                    spill.write_text(inspect_text, encoding="utf-8")
                    output_path = str(spill)
                    inline_response = inspect_text[:64000]
                    response_truncated = True
                else:
                    inline_response = inspect_text

    except SystemExit as se:
        code = se.code if isinstance(se.code, int) else 2
        if code != 0:
            exit_code = 2
            error_message = "ORCHESTRA_ARGS: Invalid CLI arguments."
    except Exception as exc:
        error_message = str(exc)
        exit_code = common.get_exit_code(error_message)
        sys.stderr.write(error_message + "\n")
    finally:
        if codex_temp_out is not None and codex_temp_out.is_file():
            try:
                codex_temp_out.unlink()
            except Exception:
                pass

    elapsed = time.monotonic() - start_t
    final_result: Dict[str, Any] = {
        "model": model_id,
        "preset": preset_name,
        "channel": channel,
        "effort": effort,
        "service_tier": effective_service_tier,
        "exit": exit_code,
        "duration_sec": round(elapsed, 3),
        "response": inline_response,
        "response_truncated": response_truncated,
        "out_file": output_path,
        "proxy": reported_proxy_url,
        "quota_error": bool(capture["quota"]),
        "timeout": bool(capture["timeout"]),
        "startup_timeout": bool(capture["startup_timeout"]),
        "attempts": attempts,
        "account_switched": account_switched,
        "cockpit_quota": cockpit_quota_info,
        "codex_fast_config": codex_fast_config,
        "codex_slim_features": codex_slim_features,
        "codex_model_catalog_cached": codex_model_catalog_cached,
        "codex_ephemeral": codex_ephemeral,
        "agy_direct_exe": agy_direct_exe,
        "agy_slash_commands_disabled": agy_slash_commands_disabled,
        "agy_sandbox": agy_sandbox,
        "context_files_count": len(context_entries),
        "images_count": len(image_paths),
        "auto_detected": auto_detected,
        "provider_exit": provider_exit,
        "last_event_type": capture["last_event_type"],
        "tool_calls_count": capture["tool_calls_count"],
        "error": error_message,
        "usage": {
            "input_tokens": capture["input_tokens"],
            "output_tokens": capture["output_tokens"],
            "thinking_tokens": capture["thinking_tokens"],
            "cached_tokens": capture["cached_tokens"],
            "total_tokens": capture["total_tokens"],
        },
        "timings_ms": {
            "quota_check_ms": quota_check_ms,
            "spawn_to_first_event_ms": spawn_to_first_event_ms,
            "first_tool_ms": capture["first_tool_ms"],
            "last_progress_ms": capture["last_progress_ms"],
            "first_event_to_done_ms": first_event_to_done_ms,
            "total_ms": round(elapsed * 1000.0, 1),
        },
    }
    final_result.update(dry_data)
    common.write_orchestra_result(final_result)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
