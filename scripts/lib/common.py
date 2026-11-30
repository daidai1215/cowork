#!/usr/bin/env python3
"""Shared helpers for Cowork Lite (macOS / cross-platform Python 3 runtime)."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

ORCHESTRA_ROOT = Path(__file__).resolve().parent.parent.parent

# Mapping from PowerShell-style PascalCase flags to Python argparse flags
PS_FLAG_MAP = {
    "-model": "--model",
    "-preset": "--preset",
    "-prompt": "--prompt",
    "-promptfile": "--prompt-file",
    "-access": "--access",
    "-workdir": "--work-dir",
    "-effort": "--effort",
    "-servicetier": "--service-tier",
    "-nofast": "--no-fast",
    "-outfile": "--out-file",
    "-jsonschema": "--json-schema",
    "-contextfiles": "--context-files",
    "-images": "--images",
    "-image": "--images",
    "-tags": "--tags",
    "-streamstdout": "--stream-stdout",
    "-timeoutsec": "--timeout-sec",
    "-connecttimeoutsec": "--connect-timeout-sec",
    "-allowcodexshell": "--allow-codex-shell",
    "-allowreadtools": "--allow-read-tools",
    "-noreadtools": "--no-read-tools",
    "-allowweb": "--allow-web",
    "-noweb": "--no-web",
    "-fullcodexconfig": "--full-codex-config",
    "-keepsession": "--keep-session",
    "-enableagyslashcommands": "--enable-agy-slash-commands",
    "-agysettings": "--agy-settings",
    "-dryrun": "--dry-run",
    "-registrypath": "--registry-path",
    "-batchfile": "--batch-file",
    "-tasksjson": "--tasks-json",
    "-maxparallel": "--max-parallel",
    "-staggerms": "--stagger-ms",
}

IMAGE_EXTENSIONS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def normalize_cli_args(argv: List[str]) -> List[str]:
    """Allow both standard --kebab-case and PowerShell -PascalCase flags."""
    out: List[str] = []
    for arg in argv:
        low = arg.lower()
        if low in PS_FLAG_MAP:
            out.append(PS_FLAG_MAP[low])
        else:
            out.append(arg)
    return out


def resolve_root() -> Path:
    return ORCHESTRA_ROOT


def get_registry_path(registry_path: str = "") -> Path:
    if not registry_path or not registry_path.strip():
        return (ORCHESTRA_ROOT / "registry" / "models.json").resolve()
    return Path(registry_path).expanduser().resolve()


def read_json_file(path: Path) -> Optional[Any]:
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8-sig")
    if not text.strip():
        raise RuntimeError(f"ORCHESTRA_EXTERNAL: Empty JSON file: {path}")
    return json.loads(text)


def resolve_model_with_suffix(
    registry: Dict[str, Any], name: str
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Resolve model entry and optional trailing effort suffix (e.g. gpt-6.2-astra-xhigh)."""
    candidate = (name or "").strip()
    if not candidate:
        return None, None

    aliases = registry.get("aliases") or {}
    if isinstance(aliases, dict):
        aliased = aliases.get(candidate)
        if isinstance(aliased, str) and aliased.strip():
            candidate = aliased.strip()

    models = registry.get("models") or []
    for m in models:
        if isinstance(m, dict) and str(m.get("id", "")).lower() == candidate.lower():
            return m, None

    m_suf = re.match(r"^(.+)-(low|medium|high|xhigh|max|ultra)$", candidate, flags=re.IGNORECASE)
    if m_suf:
        base_slug = m_suf.group(1)
        inferred_effort = m_suf.group(2).lower()
        for m in models:
            if isinstance(m, dict) and str(m.get("id", "")).lower() == base_slug.lower():
                return m, inferred_effort
    return None, None


def resolve_model_entry(registry: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    entry, _ = resolve_model_with_suffix(registry, name)
    return entry


def redact_proxy_url(url: Optional[str]) -> Optional[str]:
    if not url or not url.strip():
        return None
    return re.sub(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@]+@", r"\1***@", url)


def _parse_proxy_uri(raw: str, source: str) -> Dict[str, Any]:
    clean = raw.strip()
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", clean):
        clean = "http://" + clean
    parsed = urlparse(clean)
    return {
        "proxy": clean,
        "host": parsed.hostname,
        "port": parsed.port or 0,
        "source": source,
    }


def _get_macos_scutil_proxy() -> Optional[Dict[str, Any]]:
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(
            ["/usr/sbin/scutil", "--proxy"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None
        kv: Dict[str, str] = {}
        for line in proc.stdout.splitlines():
            m = re.match(r"^\s*([A-Za-z0-9_]+)\s*:\s*(.+?)\s*$", line)
            if m:
                kv[m.group(1)] = m.group(2)

        if kv.get("HTTPSEnable") == "1" and kv.get("HTTPSProxy") and kv.get("HTTPSPort"):
            return _parse_proxy_uri(f"http://{kv['HTTPSProxy']}:{kv['HTTPSPort']}", "scutil")
        if kv.get("HTTPEnable") == "1" and kv.get("HTTPProxy") and kv.get("HTTPPort"):
            return _parse_proxy_uri(f"http://{kv['HTTPProxy']}:{kv['HTTPPort']}", "scutil")
        if kv.get("SOCKSEnable") == "1" and kv.get("SOCKSProxy") and kv.get("SOCKSPort"):
            return _parse_proxy_uri(f"socks5://{kv['SOCKSProxy']}:{kv['SOCKSPort']}", "scutil")
    except Exception:
        return None
    return None


def get_system_proxy() -> Dict[str, Any]:
    override = os.environ.get("MODEL_ORCHESTRA_PROXY", "").strip()
    if override:
        if override.lower() == "none":
            return {"proxy": None, "host": None, "port": 0, "source": "disabled"}
        return _parse_proxy_uri(override, "override")

    for env_name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return _parse_proxy_uri(val, "env")

    scutil_proxy = _get_macos_scutil_proxy()
    if scutil_proxy is not None:
        return scutil_proxy

    return {"proxy": None, "host": None, "port": 0, "source": "none"}


def test_local_proxy(proxy_url: Optional[str], timeout_ms: int = 1200) -> Dict[str, Any]:
    if not proxy_url or not proxy_url.strip():
        return {"checked": False, "reachable": True, "detail": "No proxy configured."}
    safe_url = redact_proxy_url(proxy_url)
    parsed = urlparse(proxy_url)
    if not parsed.hostname or not parsed.port or parsed.port <= 0:
        return {"checked": False, "reachable": True, "detail": safe_url}
    host_lower = parsed.hostname.strip("[]").lower()
    if host_lower not in ("127.0.0.1", "localhost", "::1"):
        return {"checked": False, "reachable": True, "detail": safe_url}
    connect_host = "127.0.0.1" if host_lower == "localhost" else host_lower
    try:
        with socket.create_connection((connect_host, parsed.port), timeout=timeout_ms / 1000.0):
            return {"checked": True, "reachable": True, "detail": safe_url}
    except Exception as exc:
        return {
            "checked": True,
            "reachable": False,
            "detail": f"Local proxy {safe_url} is unreachable ({exc}).",
        }


def stop_process_tree(proc: subprocess.Popen, owns_pgroup: bool = True) -> None:
    pgid: Optional[int] = None
    if owns_pgroup:
        try:
            pgid = os.getpgid(proc.pid)
        except Exception:
            pgid = None

    if pgid is not None and pgid != os.getpgrp():
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except Exception:
            pass
        try:
            proc.wait(timeout=1.2)
        except subprocess.TimeoutExpired:
            pass
        # Always send SIGKILL to the process group to reap any surviving descendants
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:
            pass
    elif proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=1.2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def run_process(
    file_path: str,
    arguments: List[str],
    input_text: Optional[str] = None,
    work_dir: Optional[str] = None,
    timeout_sec: float = 600,
    startup_timeout_sec: float = 0,
    environment: Optional[Dict[str, Optional[str]]] = None,
    on_stdout: Optional[Callable[[str], None]] = None,
    on_stderr: Optional[Callable[[str], None]] = None,
    should_abort: Optional[Callable[[], bool]] = None,
    is_handshake_ready: Optional[Callable[[], bool]] = None,
    forward_stderr: bool = False,
    capture_stdout: bool = False,
    new_session: bool = True,
) -> Dict[str, Any]:
    env = os.environ.copy()
    if environment:
        for k, v in environment.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = str(v)

    cmd = [file_path] + list(arguments)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=work_dir or None,
        env=env,
        start_new_session=new_session,
        bufsize=0,
    )

    ev_q: "queue.Queue[Tuple[str, Optional[str]]]" = queue.Queue()

    def _reader(stream, tag: str) -> None:
        try:
            assert stream is not None
            while True:
                raw = stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                ev_q.put((tag, line))
        finally:
            ev_q.put((tag, None))

    t_out = threading.Thread(target=_reader, args=(proc.stdout, "out"), daemon=True)
    t_err = threading.Thread(target=_reader, args=(proc.stderr, "err"), daemon=True)
    t_out.start()
    t_err.start()

    def _writer() -> None:
        try:
            assert proc.stdin is not None
            if input_text is not None:
                data = (input_text + "\n").encode("utf-8")
                proc.stdin.write(data)
                proc.stdin.flush()
        except Exception:
            pass
        finally:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass

    t_in = threading.Thread(target=_writer, daemon=True)
    t_in.start()

    stdout_lines: List[str] = []
    stderr_lines: List[str] = []
    start_t = time.monotonic()
    out_done = False
    err_done = False
    first_stdout_seen = False
    timed_out = False
    startup_timed_out = False
    aborted = False
    truncated = False
    exit_seen_at: Optional[float] = None

    def _consume(tag: str, line: Optional[str]) -> None:
        nonlocal out_done, err_done, first_stdout_seen
        if tag == "out":
            if line is None:
                out_done = True
            else:
                if line.strip():
                    first_stdout_seen = True
                if capture_stdout:
                    stdout_lines.append(line)
                if on_stdout is not None:
                    on_stdout(line)
        else:
            if line is None:
                err_done = True
            else:
                stderr_lines.append(line)
                if forward_stderr:
                    sys.stderr.write(line + "\n")
                    sys.stderr.flush()
                if on_stderr is not None:
                    on_stderr(line)

    try:
        while True:
            elapsed = time.monotonic() - start_t

            if not timed_out and not aborted and timeout_sec > 0 and elapsed >= timeout_sec:
                timed_out = True
                stop_process_tree(proc, owns_pgroup=new_session)

            handshake_ok = is_handshake_ready() if is_handshake_ready is not None else first_stdout_seen
            if (
                not timed_out
                and not aborted
                and not handshake_ok
                and startup_timeout_sec > 0
                and elapsed >= startup_timeout_sec
            ):
                startup_timed_out = True
                timed_out = True
                stop_process_tree(proc, owns_pgroup=new_session)

            if proc.poll() is not None and exit_seen_at is None:
                exit_seen_at = elapsed

            drained = 0
            while drained < 256:
                try:
                    tag, line = ev_q.get_nowait()
                except queue.Empty:
                    break
                drained += 1
                _consume(tag, line)

            if proc.poll() is None and not timed_out and not aborted and should_abort is not None:
                if should_abort():
                    aborted = True
                    stop_process_tree(proc, owns_pgroup=new_session)

            if proc.poll() is not None:
                if exit_seen_at is None:
                    exit_seen_at = time.monotonic() - start_t
                if out_done and err_done:
                    break
                if (time.monotonic() - start_t - exit_seen_at) >= 10.0:
                    truncated = True
                    break

            if drained == 0:
                try:
                    tag, line = ev_q.get(timeout=0.025)
                    _consume(tag, line)
                except queue.Empty:
                    pass

        exit_code = proc.returncode if proc.poll() is not None else 3
        return {
            "exit_code": exit_code,
            "timeout": timed_out,
            "startup_timeout": startup_timed_out,
            "aborted": aborted,
            "truncated": truncated,
            "stdout": stdout_lines,
            "stderr": stderr_lines,
        }
    finally:
        if proc.poll() is None:
            stop_process_tree(proc, owns_pgroup=new_session)
        for s in (proc.stdout, proc.stderr, proc.stdin):
            try:
                if s is not None:
                    s.close()
            except Exception:
                pass


_QUOTA_RE = re.compile(
    r"rate[ _-]?limit|insufficient[ _-]?quota|quota[ _-]?exceeded|usage[ _-]?limit|(?<!\d)429(?!\d)|too many requests|billing[ _-]?hard[ _-]?limit",
    re.I,
)
_NON_QUOTA_EXCEEDED_RE = re.compile(
    r"(?:context|token|max_output_tokens|length|window|deadline|time)[ _-]*exceeded",
    re.I,
)


def get_error_kind(error_obj: Any, depth: int = 0) -> str:
    if error_obj is None or depth > 12:
        return "external"
    if isinstance(error_obj, str):
        try:
            decoded = json.loads(error_obj)
            if decoded is not None and not isinstance(decoded, str):
                return get_error_kind(decoded, depth + 1)
        except Exception:
            pass
        if re.search(r"model_not_found|model.{0,120}not supported|not supported.{0,120}model", error_obj, re.I):
            return "model"
        cleaned = _NON_QUOTA_EXCEEDED_RE.sub("", error_obj)
        if _QUOTA_RE.search(cleaned):
            return "quota"
        return "external"
    if isinstance(error_obj, list):
        found = "external"
        for item in error_obj:
            k = get_error_kind(item, depth + 1)
            if k == "model":
                return "model"
            if k == "quota":
                found = "quota"
        return found
    if isinstance(error_obj, dict):
        status = str(error_obj.get("status", ""))
        code = str(error_obj.get("code", ""))
        typ = str(error_obj.get("type", ""))
        if re.search(r"model_not_found", code, re.I) or re.search(r"model_not_found", typ, re.I):
            return "model"
        if re.search(r"context_length_exceeded|max_tokens", f"{code} {typ}", re.I):
            return "external"
        if status == "429" or _QUOTA_RE.search(f"{code} {typ}"):
            return "quota"
        found = "external"
        for key in ("error", "errors", "message", "error_message", "detail"):
            val = error_obj.get(key)
            if val is None:
                continue
            k = get_error_kind(val, depth + 1)
            if k == "model":
                return "model"
            if k == "quota":
                found = "quota"
        return found
    return "external"


def get_codex_auth_interrupted(error_obj: Any, depth: int = 0) -> bool:
    if error_obj is None or depth > 12:
        return False
    if isinstance(error_obj, (str, int, float, bool)):
        text = str(error_obj)
        if isinstance(error_obj, str):
            try:
                decoded = json.loads(text)
                if decoded is not None and not isinstance(decoded, str):
                    if get_codex_auth_interrupted(decoded, depth + 1):
                        return True
            except Exception:
                pass
        return bool(
            re.search(
                r"\bunauthorized\b|invalid[ _-]?api[ _-]?key|token.{0,30}(expired|invalid|revoked)|authentication.{0,30}failed|(?<!\d)(401|403)(?!\d)",
                text,
                re.I,
            )
        )
    if isinstance(error_obj, list):
        return any(get_codex_auth_interrupted(p, depth + 1) for p in error_obj)
    if isinstance(error_obj, dict):
        for key in ("status", "status_code", "code", "type", "error", "errors", "message", "error_message", "detail", "response"):
            val = error_obj.get(key)
            if val is not None and get_codex_auth_interrupted(val, depth + 1):
                return True
    return False


def get_codex_home() -> Path:
    val = os.environ.get("MODEL_ORCHESTRA_CODEX_HOME", "").strip()
    if not val:
        val = os.environ.get("CODEX_HOME", "").strip()
    if not val:
        val = str(Path.home() / ".codex")
    return Path(val).expanduser().resolve()


def get_rotation_wait_ms(invoke: Dict[str, Any]) -> int:
    override = os.environ.get("MODEL_ORCHESTRA_ROTATION_WAIT_MS", "").strip()
    if override:
        if not re.match(r"^\d+$", override):
            raise RuntimeError("ORCHESTRA_ARGS: MODEL_ORCHESTRA_ROTATION_WAIT_MS must be a nonnegative integer.")
        return int(override)
    seconds = float(invoke.get("rotation_wait_sec", 10) or 10)
    return int(max(0.0, seconds) * 1000.0)


def get_codex_auth_fingerprint(codex_home: Optional[Path] = None) -> Optional[str]:
    home = codex_home or get_codex_home()
    path = home / "auth.json"
    if not path.is_file():
        return None
    try:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except FileNotFoundError:
        return None
    except Exception:
        raise RuntimeError("ORCHESTRA_EXTERNAL: Codex authentication fingerprint is temporarily unavailable.")


def wait_cockpit_quiet(codex_home: Optional[Path] = None, rotation_wait_ms: int = 10000) -> None:
    home = codex_home or get_codex_home()
    limit_sec = min(5.0, max(0.2, rotation_wait_ms / 1000.0))
    start_t = time.monotonic()
    while (time.monotonic() - start_t) < limit_sec:
        active = False
        cutoff = time.time() - 10.0
        for name in (".cockpit-profile-mutation-locks", ".cockpit-token-locks"):
            d = home / name
            if not d.is_dir():
                continue
            try:
                for entry in d.rglob("*"):
                    if entry.stat().st_mtime >= cutoff:
                        active = True
                        break
            except Exception:
                active = True
            if active:
                break
        if not active:
            return
        rem = limit_sec - (time.monotonic() - start_t)
        if rem > 0:
            time.sleep(min(0.15, rem))


def get_codex_config_cli_path(codex_home: Optional[Path] = None) -> Optional[str]:
    home = codex_home or get_codex_home()
    cfg = home / "config.toml"
    if not cfg.is_file():
        return None
    try:
        top_hit: Optional[str] = None
        fallback_hit: Optional[str] = None
        section = ""
        for raw_line in cfg.read_text(encoding="utf-8-sig").splitlines():
            trimmed = raw_line.strip()
            if not trimmed or trimmed.startswith("#"):
                continue
            m_sec = re.match(r"^\[+([^\[\]]+)\]+\s*(?:#.*)?$", trimmed)
            if m_sec:
                section = m_sec.group(1).strip().lower()
                continue
            m = re.match(r"^CODEX_CLI_PATH\s*=\s*(.+)$", trimmed)
            if not m:
                continue
            rhs = m.group(1).strip()
            decoded = None
            m1 = re.match(r"^'([^']*)'\s*(?:#.*)?$", rhs)
            m2 = re.match(r'^"((?:[^"\\]|\\.)*)"\s*(?:#.*)?$', rhs)
            if m1:
                decoded = m1.group(1)
            elif m2:
                decoded = m2.group(1).replace("\\\\", "\\").replace('\\"', '"')
            if decoded and os.path.isabs(decoded):
                p = Path(decoded).resolve()
                if p.name.lower() in ("codex", "codex.exe") and p.is_file() and os.access(str(p), os.X_OK):
                    if section == "":
                        top_hit = str(p)
                        break
                    elif fallback_hit is None:
                        fallback_hit = str(p)
        return top_hit or fallback_hit
    except Exception:
        return None


def get_codex_model_catalog_override(
    codex_home: Optional[Path] = None, model_slug: str = "", max_age_hours: float = 24.0
) -> Dict[str, Any]:
    home = codex_home or get_codex_home()
    if max_age_hours <= 0:
        return {"applied": False, "path": None, "config_args": []}
    cache_path = home / "models_cache.json"
    if not cache_path.is_file():
        return {"applied": False, "path": None, "config_args": []}
    full_path = str(cache_path.resolve())
    try:
        doc = read_json_file(cache_path)
        models_arr = (doc or {}).get("models") if isinstance(doc, dict) else []
        if not isinstance(models_arr, list) or not models_arr:
            return {"applied": False, "path": full_path, "config_args": []}
        if model_slug:
            if not any(isinstance(e, dict) and str(e.get("slug", "")) == model_slug for e in models_arr):
                return {"applied": False, "path": full_path, "config_args": []}
        stamp_utc = datetime.fromtimestamp(cache_path.stat().st_mtime, tz=timezone.utc)
        fetched_text = str((doc or {}).get("fetched_at", "") or "")
        if fetched_text:
            try:
                iso = fetched_text.replace("Z", "+00:00")
                dt = datetime.fromisoformat(iso)
                stamp_utc = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except Exception:
                pass
        age_hours = (datetime.now(timezone.utc) - stamp_utc).total_seconds() / 3600.0
        if age_hours > max_age_hours or age_hours < -1.0:
            return {"applied": False, "path": full_path, "config_args": []}
        escaped = full_path.replace("\\", "\\\\").replace('"', '\\"')
        return {
            "applied": True,
            "path": full_path,
            "config_args": ["-c", f'model_catalog_json="{escaped}"'],
        }
    except Exception:
        return {"applied": False, "path": full_path, "config_args": []}


def _parse_semver(text: str) -> Optional[Tuple[int, int, int]]:
    m = re.search(r"(?<!\d)(\d+)\.(\d+)\.(\d+)(?:[-+][^\s]+)?", text)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _discover_codex_candidates() -> List[Path]:
    seen = set()
    out: List[Path] = []

    def _add(p: Path) -> None:
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        key = str(rp)
        if key not in seen and rp.is_file() and os.access(str(rp), os.X_OK):
            seen.add(key)
            out.append(rp)

    # Prefer direct Mach-O binary inside CodexCLI.app BEFORE /bin/sh wrapper script
    for app_root in (Path("/Applications"), Path.home() / "Applications"):
        for rel in (
            "ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
            "Codex.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
            "Codex.app/Contents/Resources/codex",
            "ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
            "Codex.app/Contents/Resources/codex-cli/bin/codex",
        ):
            _add(app_root / rel)

    for ext_root in (Path.home() / ".vscode" / "extensions", Path.home() / ".antigravity" / "extensions"):
        if ext_root.is_dir():
            for ext_dir in ext_root.glob("openai.chatgpt-*"):
                for sub in ("bin/macos-aarch64/codex", "bin/macos-x86_64/codex", "bin/darwin-arm64/codex", "bin/darwin-x64/codex"):
                    _add(ext_dir / sub)

    which_hit = shutil.which("codex")
    if which_hit:
        _add(Path(which_hit))
    for std in (
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
        Path.home() / ".local" / "bin" / "codex",
    ):
        _add(std)
    return out


def get_codex_executable_hint(codex_home: Optional[Path] = None) -> str:
    override = os.environ.get("MODEL_ORCHESTRA_CODEX", "").strip()
    if override:
        return str(Path(override).expanduser().resolve())
    cfg_cli = get_codex_config_cli_path(codex_home)
    if cfg_cli:
        return cfg_cli
    cands = _discover_codex_candidates()
    if cands:
        return str(cands[0])
    return "codex"


def resolve_codex_exe(codex_home: Optional[Path] = None) -> str:
    override = os.environ.get("MODEL_ORCHESTRA_CODEX", "").strip()
    if override:
        full = Path(override).expanduser().resolve()
        if not full.is_file():
            raise RuntimeError(f"ORCHESTRA_EXTERNAL: MODEL_ORCHESTRA_CODEX not found: {full}")
        return str(full)

    # Fast path: CODEX_CLI_PATH in config.toml (zero --version subprocess overhead)
    cfg_cli = get_codex_config_cli_path(codex_home)
    if cfg_cli and Path(cfg_cli).is_file():
        return cfg_cli

    # Fast path 2: Direct macOS CodexCLI.app Mach-O binary from ChatGPT.app >= modern bundle
    for app_root in (Path("/Applications"), Path.home() / "Applications"):
        macho = app_root / "ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
        pkg = app_root / "ChatGPT.app/Contents/Resources/codex-cli/codex-package.json"
        if macho.is_file() and os.access(str(macho), os.X_OK) and pkg.is_file():
            try:
                ver = _parse_semver(pkg.read_text(encoding="utf-8-sig"))
                if ver and ver >= (0, 153, 0):
                    return str(macho.resolve())
            except Exception:
                pass

    valid: List[Tuple[Tuple[int, int, int], float, str]] = []
    for cand in _discover_codex_candidates():
        try:
            probe = subprocess.run(
                [str(cand), "--version"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if probe.returncode != 0:
                continue
            ver = _parse_semver(probe.stdout or "")
            if ver is None or ver < (0, 153, 0):
                continue
            valid.append((ver, cand.stat().st_mtime, str(cand)))
        except Exception:
            continue

    if not valid:
        raise RuntimeError("ORCHESTRA_EXTERNAL: No usable Codex >= 0.153.0 found.")
    valid.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return valid[0][2]


def get_codex_essential_config_overrides(codex_home: Optional[Path] = None) -> Dict[str, Any]:
    home = codex_home or get_codex_home()
    model_provider = "openai"
    forced_login_method = ""
    fast_config_supported = True

    cfg_file = home / "config.toml"
    if cfg_file.is_file():
        section = ""
        for raw_line in cfg_file.read_text(encoding="utf-8-sig").splitlines():
            trimmed = raw_line.strip()
            if not trimmed or trimmed.startswith("#"):
                continue
            m_sec = re.match(r"^\[+([^\[\]]+)\]+\s*(?:#.*)?$", trimmed)
            if m_sec:
                section = m_sec.group(1).strip().replace('"', "").replace("'", "").lower()
                if section in ("model_providers", "profiles") or section.startswith(("model_providers.", "profiles.")):
                    fast_config_supported = False
                    break
                continue
            m_kv = re.match(r"^([A-Za-z0-9_.-]+)\s*=\s*(.+)$", trimmed)
            if m_kv:
                key_lower = m_kv.group(1).strip().lower()
                rhs = m_kv.group(2).strip()
                if section == "" and (
                    key_lower
                    in (
                        "openai_base_url",
                        "forced_chatgpt_workspace_id",
                        "cli_auth_credentials_store",
                        "chatgpt_base_url",
                        "profile",
                        "model_providers",
                        "profiles",
                    )
                    or key_lower.startswith(("model_providers.", "profiles."))
                ):
                    fast_config_supported = False
                    break
                is_essential = section == "" and key_lower in ("model_provider", "forced_login_method")
                if not is_essential:
                    continue
                decoded = None
                m1 = re.match(r"^'([^']*)'\s*(?:#.*)?$", rhs)
                m2 = re.match(r'^"((?:[^"\\]|\\.)*)"\s*(?:#.*)?$', rhs)
                if m1:
                    decoded = m1.group(1)
                elif m2:
                    decoded = m2.group(1).replace("\\\\", "\\").replace('\\"', '"')
                if decoded is None:
                    fast_config_supported = False
                    break
                val = decoded.strip()
                if key_lower == "model_provider" and val:
                    model_provider = val
                elif key_lower == "forced_login_method":
                    forced_login_method = val

    config_args: List[str] = []
    if fast_config_supported:
        mp_esc = model_provider.replace("\\", "\\\\").replace('"', '\\"')
        config_args.extend(["-c", f'model_provider="{mp_esc}"'])
        if forced_login_method:
            flm_esc = forced_login_method.replace("\\", "\\\\").replace('"', '\\"')
            config_args.extend(["-c", f'forced_login_method="{flm_esc}"'])
    return {"fast_config_supported": fast_config_supported, "config_args": config_args}


def get_agy_executable_path() -> str:
    for env_name in ("MODEL_ORCHESTRA_AGY_WRAPPER", "MODEL_ORCHESTRA_AGY_EXE", "AGY_EXEC_BIN"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return str(Path(val).expanduser().resolve())

    candidates = [
        Path("/Applications/Gemini.app/Contents/Helpers/agy"),
        Path("/Applications/Antigravity.app/Contents/Helpers/agy"),
        Path.home() / "Applications" / "Gemini.app" / "Contents" / "Helpers" / "agy",
        Path.home() / ".gemini" / "bin" / "agy",
        Path.home() / ".gemini" / "antigravity" / "bin" / "agy",
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/local/bin/agy"),
        Path.home() / ".local" / "bin" / "agy",
    ]
    for p in candidates:
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p.resolve())

    which_hit = shutil.which("agy")
    if which_hit:
        return str(Path(which_hit).resolve())
    return "/Applications/Gemini.app/Contents/Helpers/agy"


def resolve_agy_executable() -> str:
    path = get_agy_executable_path()
    if not Path(path).is_file():
        raise RuntimeError(f"ORCHESTRA_EXTERNAL: Agy executable not found: {path}")
    return path


def write_orchestra_result(obj: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def get_exit_code(message: str) -> int:
    if re.match(r"^ORCHESTRA_ARGS:", message or ""):
        return 2
    if re.match(r"^ORCHESTRA_QUOTA:", message or ""):
        return 4
    return 3
