#!/usr/bin/env python3
"""Fast (<5s) offline smoke check for Cowork Lite (Python 3 / macOS runtime)."""

from __future__ import annotations

import argparse
import ast
import json
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR / "lib") not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR / "lib"))

import common  # noqa: E402


def _make_tiny_png(path: Path) -> None:
    raw = b"\x00\xff\x00\x00"

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    path.write_bytes(png)


def _run_py(script: Path, args: List[str], work_dir: Path) -> Tuple[int, Optional[Any], str]:
    proc = subprocess.run(
        [sys.executable, str(script)] + args,
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    parsed = None
    if lines:
        try:
            parsed = json.loads(lines[-1])
        except Exception:
            parsed = None
    return proc.returncode, parsed, proc.stderr


def main(argv: Optional[List[str]] = None) -> int:
    start_t = time.monotonic()
    p = argparse.ArgumentParser(description="Cowork Lite offline smoke check")
    p.add_argument("--registry-path", default="")
    args = p.parse_args(common.normalize_cli_args(sys.argv[1:] if argv is None else list(argv)))

    passed = 0
    failed = 0
    failures: List[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal passed, failed
        if cond:
            passed += 1
        else:
            failed += 1
            msg = name if not detail else f"{name} ({detail})"
            failures.append(msg)
            sys.stderr.write(f"FAIL: {msg}\n")

    try:
        root = common.resolve_root()
        scripts_dir = root / "scripts"
        py_files = sorted(scripts_dir.rglob("*.py"))
        check("python scripts exist", len(py_files) >= 4, f"count={len(py_files)}")

        for pf in py_files:
            try:
                ast.parse(pf.read_text(encoding="utf-8-sig"), filename=str(pf))
                check(f"AST parse: {pf.name}", True)
            except SyntaxError as se:
                check(f"AST parse: {pf.name}", False, str(se))

        reg_path = common.get_registry_path(args.registry_path)
        reg = common.read_json_file(reg_path)
        check("models.json parses", isinstance(reg, dict), str(reg_path))

        sub_tiers = (reg or {}).get("subagent_tiers") if isinstance(reg, dict) else None
        tiers_obj = sub_tiers.get("tiers") if isinstance(sub_tiers, dict) else None
        rec_research = str((sub_tiers or {}).get("recommended_research_tier", ""))
        flash_model = str(((tiers_obj or {}).get("flash") or {}).get("resolved_model", ""))
        check(
            "subagent_tiers calibrated",
            isinstance(sub_tiers, dict)
            and isinstance(tiers_obj, dict)
            and rec_research in ("flash", "inherit", "pro")
            and bool(flash_model.strip()),
        )
        check("preferences.md exists", (root / "registry" / "preferences.md").is_file())

        models = (reg or {}).get("models") if isinstance(reg, dict) else []
        check("models non-empty", isinstance(models, list) and len(models) > 0)
        ids = set()
        for m in models or []:
            mid = str(m.get("id", ""))
            ch = str(m.get("channel", ""))
            inv = m.get("invoke") or {}
            def_eff = str(inv.get("default_effort", ""))
            effs = [str(e) for e in (inv.get("efforts") or [])]
            flag = str(inv.get("model_flag", ""))
            check(
                f"model valid: {mid}",
                bool(mid) and mid not in ids and ch in ("codex", "agy") and bool(flag) and def_eff in effs,
            )
            if mid:
                ids.add(mid)

        astra63 = common.resolve_model_entry(reg, "gpt-6.3-astra") or {}
        opus = common.resolve_model_entry(reg, "claude-opus-5-5") or {}
        codex_ids = [str(m.get("id", "")) for m in (models or []) if str(m.get("channel", "")) == "codex"]
        check("sole codex model is gpt-6.3-astra", codex_ids == ["gpt-6.3-astra"], str(codex_ids))
        expected_tier = str((astra63.get("invoke") or {}).get("service_tier", ""))
        check(
            "gpt-6.3-astra valid service_tier & rotation",
            expected_tier in ("default", "fast")
            and bool((astra63.get("invoke") or {}).get("account_rotation", False)),
        )
        check("opus read_only enforced in registry", bool(opus.get("read_only", False)))
        check("quota classifier ignores context_length_exceeded", common.get_error_kind("context length exceeded") == "external")
        check("quota classifier catches 429 rate limit", common.get_error_kind("HTTP 429 rate_limit_exceeded") == "quota")
        th_std = common.estimate_codex_quota_threshold(preset="code", effort="high", context_bytes=12000)
        th_heavy = common.estimate_codex_quota_threshold(preset="math", effort="xhigh", context_bytes=35000, task_count=2)
        check(
            "quota threshold estimator scales by effort/context/batch",
            th_std["min_hourly_pct"] == 15
            and th_heavy["min_hourly_pct"] >= 35
            and th_heavy["min_weekly_pct"] >= 8,
        )
        check(
            "active codex exec detector ignores exec-server and desktop GUI",
            common._is_active_codex_exec_command("/Applications/ChatGPT.app/.../codex exec --json -m gpt-6.3-astra -")
            and not common._is_active_codex_exec_command("/Applications/ChatGPT.app/.../codex -c forced_login_method=chatgpt exec-server --remote https://x")
            and not common._is_active_codex_exec_command("/Applications/ChatGPT.app/.../Codex (Aperitif) --type=renderer"),
        )
        ranked = common.rank_codex_candidates(
            [
                {"id": "a", "status": "available", "hourly_pct": 100, "weekly_pct": 70},
                {"id": "b", "status": "available", "hourly_pct": 100, "weekly_pct": 95},
                {"id": "c", "status": "available", "hourly_pct": 40, "weekly_pct": 100},
            ],
            min_hourly_pct=15,
            min_weekly_pct=5,
        )
        check(
            "candidate ranker balances abundant 5h accounts by highest 7d reserve",
            [x["id"] for x in ranked] == ["b", "a", "c"],
        )
        ranked_strict = common.rank_codex_candidates(
            [
                {"id": "low", "status": "available", "hourly_pct": 10, "weekly_pct": 99},
                {"id": "stale", "status": "available", "hourly_pct": 100, "weekly_pct": 95, "age_sec": 900},
                {"id": "fresh", "status": "available", "hourly_pct": 100, "weekly_pct": 90, "age_sec": 30},
                {"id": "unavail", "status": "unavailable", "hourly_pct": 100, "weekly_pct": 100},
            ],
            min_hourly_pct=15,
            min_weekly_pct=5,
        )
        check(
            "candidate ranker filters unavailable/below-threshold & prefers fresh over stale",
            [x["id"] for x in ranked_strict] == ["fresh", "stale"],
            str([x["id"] for x in ranked_strict]),
        )
        reg_presets = common.get_registry_presets(reg)
        check(
            "models.json defines unified presets",
            set(reg_presets.keys()) >= {"code", "math", "review", "ui", "office", "image"}
            and reg_presets["code"]["model"] == "gpt-6.3-astra",
        )
        check(
            "adaptive service_tier steps down to default on low quota without lowering effort",
            common.recommend_codex_service_tier({"hourly_pct": 25, "weekly_pct": 80}, task_count=1) == "default"
            and common.recommend_codex_service_tier({"hourly_pct": 35, "weekly_pct": 80}, task_count=2) == "default"
            and common.recommend_codex_service_tier({"hourly_pct": 90, "weekly_pct": 80}, task_count=1) == "fast",
        )

        for k, v in ((reg or {}).get("aliases") or {}).items():
            check(f"alias resolves: {k}->{v}", str(v) in ids)

        invoke_script = scripts_dir / "invoke-model.py"
        batch_script = scripts_dir / "invoke-batch.py"

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            ext_ctx = tmp_path / "ext_ctx.py"
            ext_ctx.write_text("x = 1\ny = 2\n", encoding="utf-8")
            shot_png = tmp_path / "shot.png"
            _make_tiny_png(shot_png)

            # 1. Preset code -> GPT-6.3 Astra high + fast + slim features + web_search="disabled" + zero --add-dir on external context
            rc1, j1, _ = _run_py(
                invoke_script,
                [
                    "-Preset", "code",
                    "-Prompt", "OK",
                    "-ContextFiles", f"registry/models.json:1-5,{ext_ctx}:1-2",
                    "-Images", str(shot_png),
                    "-DryRun",
                    "-RegistryPath", str(reg_path),
                ],
                root,
            )
            args1 = (j1 or {}).get("arguments") or []
            check(
                "dry-run preset code + slim + image + zero add-dir leak",
                rc1 == 0
                and isinstance(j1, dict)
                and j1.get("model") == "gpt-6.3-astra"
                and j1.get("effort") == "high"
                and j1.get("service_tier") == expected_tier
                and bool(j1.get("codex_ephemeral"))
                and bool(j1.get("codex_slim_features"))
                and j1.get("images_count") == 1
                and f'service_tier="{expected_tier}"' in args1
                and 'approval_policy="never"' in args1
                and 'web_search="disabled"' in args1
                and "notify=[]" in args1
                and "--add-dir" not in args1
                and "-i" in args1
                and "registry/models.json:L1-L5" in str(j1.get("stdin", "")),
            )

            # 2. Model effort suffix extraction + --allow-read-tools + --allow-web + --no-fast
            rc2, j2, _ = _run_py(
                invoke_script,
                [
                    "--model", "gpt-6.3-astra-xhigh",
                    "--allow-read-tools",
                    "--allow-web",
                    "--no-fast",
                    "--prompt", "OK",
                    "--dry-run",
                    "--registry-path", str(reg_path),
                ],
                root,
            )
            args2 = (j2 or {}).get("arguments") or []
            check(
                "dry-run suffix xhigh + allow-read-tools + allow-web + NoFast",
                rc2 == 0
                and isinstance(j2, dict)
                and j2.get("model") == "gpt-6.3-astra"
                and j2.get("effort") == "xhigh"
                and j2.get("service_tier") == "default"
                and bool(j2.get("codex_fast_config"))
                and 'web_search="disabled"' not in args2
                and "shell_tool" not in args2,
            )

            # 3. Preset office -> auto-elevates default access to write
            rc_off, j_off, _ = _run_py(
                invoke_script,
                ["--preset", "office", "--prompt", "OK", "--dry-run", "--registry-path", str(reg_path)],
                root,
            )
            check(
                "dry-run preset office defaults to write access",
                rc_off == 0 and isinstance(j_off, dict) and j_off.get("access") == "write",
            )

            # 4. Preset ui -> Opus high read-only --sandbox + stream-json stdin + image attachment; reject write access
            rc3, j3, _ = _run_py(
                invoke_script,
                ["--preset", "ui", "--images", str(shot_png), "--prompt", "OK", "--dry-run", "--registry-path", str(reg_path)],
                root,
            )
            args3 = (j3 or {}).get("arguments") or []
            check(
                "dry-run preset ui (opus sandbox + stream-json stdin + image)",
                rc3 == 0
                and isinstance(j3, dict)
                and j3.get("model") == "claude-opus-5-5"
                and j3.get("effort") == "high"
                and j3.get("access") == "read"
                and bool(j3.get("agy_sandbox"))
                and not bool(j3.get("prompt_in_file"))
                and "--sandbox" in args3
                and "--mode" not in args3
                and "--input-format" in args3
                and j3.get("images_count") == 1,
            )
            rc4, _, _ = _run_py(
                invoke_script,
                ["--model", "claude-opus-5-5", "--access", "write", "--prompt", "OK", "--dry-run", "--registry-path", str(reg_path)],
                root,
            )
            check("reject opus write access", rc4 == 2, f"exit={rc4}")

            # 5. Reject reversed line range
            rc5, _, _ = _run_py(
                invoke_script,
                ["--model", "gpt-6.3-astra", "--context-files", "registry/models.json:5-1", "--prompt", "OK", "--dry-run", "--registry-path", str(reg_path)],
                root,
            )
            check("reject reversed line range", rc5 == 2, f"exit={rc5}")

            # 5b. Zero-config auto-detection: prompt image path + repo-wide read tools + live web intent
            rc_auto, j_auto, _ = _run_py(
                invoke_script,
                [
                    "--preset", "review",
                    "--prompt", f"跨模块检查整个项目与 {shot_png} 并对照官方文档 https://example.com 最新规范",
                    "--dry-run",
                    "--registry-path", str(reg_path),
                ],
                root,
            )
            auto_args = (j_auto or {}).get("arguments") or []
            auto_det = (j_auto or {}).get("auto_detected") or {}
            check(
                "zero-config auto-detects image + read_tools + web_search",
                rc_auto == 0
                and isinstance(j_auto, dict)
                and j_auto.get("images_count") == 1
                and auto_det.get("images") == 1
                and bool(auto_det.get("read_tools"))
                and bool(auto_det.get("web_search"))
                and "-i" in auto_args
                and 'web_search="disabled"' not in auto_args
                and "shell_tool" not in auto_args,
            )

            # 5c. Explicit --read-tools-mode off & --web-mode off override auto-detect
            rc_off_rt, j_off_rt, _ = _run_py(
                invoke_script,
                [
                    "--preset", "review",
                    "--read-tools-mode", "off",
                    "--web-mode", "off",
                    "--prompt", "跨模块检查整个项目 https://example.com",
                    "--dry-run",
                    "--registry-path", str(reg_path),
                ],
                root,
            )
            off_args = (j_off_rt or {}).get("arguments") or []
            check(
                "3-state read-tools-mode=off & web-mode=off override auto-detect",
                rc_off_rt == 0
                and isinstance(j_off_rt, dict)
                and "shell_tool" in off_args
                and 'web_search="disabled"' in off_args,
            )

            # 6. Batch runner: 2 tasks pass (with string "false" switch), >3 tasks rejected, duplicate out_file rejected
            batch_ok = json.dumps(
                [
                    {"id": "a", "preset": "code", "prompt": "OK", "no_fast": "false"},
                    {"id": "b", "preset": "ui", "prompt": "OK"},
                ]
            )
            rc6, j6, _ = _run_py(
                batch_script,
                ["--tasks-json", batch_ok, "--dry-run", "--registry-path", str(reg_path)],
                root,
            )
            check(
                "batch dry-run 2 tasks + strict string bool",
                rc6 == 0
                and isinstance(j6, dict)
                and j6.get("total") == 2
                and j6.get("succeeded") == 2
                and j6.get("failed") == 0
                and j6["results"][0].get("service_tier") == expected_tier,
            )

            batch_dup = json.dumps(
                [
                    {"id": "a", "preset": "code", "prompt": "OK", "out_file": str(tmp_path / "same.md")},
                    {"id": "b", "preset": "code", "prompt": "OK", "out_file": str(tmp_path / "same.md")},
                ]
            )
            rc_dup, _, _ = _run_py(
                batch_script,
                ["--tasks-json", batch_dup, "--dry-run", "--registry-path", str(reg_path)],
                root,
            )
            check("batch rejects duplicate out_file collision", rc_dup == 2, f"exit={rc_dup}")

            batch_many = json.dumps([{"preset": "code", "prompt": str(i)} for i in range(1, 5)])
            rc7, _, _ = _run_py(
                batch_script,
                ["--tasks-json", batch_many, "--dry-run", "--registry-path", str(reg_path)],
                root,
            )
            check("batch hard-caps >3 tasks", rc7 == 2, f"exit={rc7}")

        # 7. CLI binary discovery check (macOS direct Mach-O CodexCLI + agy)
        codex_bin = common.resolve_codex_exe()
        agy_bin = common.resolve_agy_executable()
        check("codex binary discovered", Path(codex_bin).is_file(), codex_bin)
        check("agy binary discovered", Path(agy_bin).is_file(), agy_bin)

    except Exception as exc:
        failed += 1
        failures.append(str(exc))
        sys.stderr.write(f"Smoke runner error: {exc}\n")

    sec = round(time.monotonic() - start_t, 2)
    sys.stderr.write(f"Smoke: {passed} passed, {failed} failed in {sec}s.\n")
    common.write_orchestra_result(
        {
            "passed": passed,
            "failed": failed,
            "duration_sec": sec,
            "failures": failures,
        }
    )
    return 1 if failed > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
