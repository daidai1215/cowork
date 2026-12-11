#!/usr/bin/env python3
"""Inspect Codex account quotas via official Cockpit CLI, estimate task sufficiency, and optionally pre-switch."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR / "lib") not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR / "lib"))

import common  # noqa: E402


def _fmt_reset(reset_at: Optional[Any]) -> str:
    if not isinstance(reset_at, (int, float)) or reset_at <= 0:
        return "-"
    rem = int(reset_at - time.time())
    ts_str = datetime.fromtimestamp(reset_at).strftime("%m-%d %H:%M")
    if rem <= 0:
        return f"{ts_str} (due)"
    hours, mins = divmod(rem // 60, 60)
    if hours >= 24:
        days, rem_h = divmod(hours, 24)
        return f"{ts_str} ({days}d{rem_h}h)"
    return f"{ts_str} ({hours}h{mins:02d}m)"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Cowork Codex quota inspector & pre-switch helper (official Cockpit CLI)")
    p.add_argument("--preset", default="code", help="Preset to estimate for: code|math|review|office|image")
    p.add_argument("--effort", default="high", help="Reasoning effort: high|xhigh|max|ultra")
    p.add_argument("--context-kb", type=float, default=15.0, help="Estimated context payload in KB (default: 15)")
    p.add_argument("--tasks", type=int, default=1, help="Number of turns/batch tasks to budget for (default: 1)")
    p.add_argument("--min-hourly", type=int, default=-1, help="Override minimum 5h remaining percent threshold")
    p.add_argument("--min-weekly", type=int, default=-1, help="Override minimum 7d remaining percent threshold")
    p.add_argument("--refresh", action="store_true", help="Refresh live quota from Cockpit (current account)")
    p.add_argument("--refresh-all", action="store_true", help="Refresh live quota for ALL saved Codex accounts")
    p.add_argument("--auto-switch", action="store_true", help="Automatically switch via Cockpit CLI if current account is below threshold")
    p.add_argument("--switch-to", default="", help="Explicitly switch to a specific account ID or email via Cockpit CLI")
    p.add_argument("--wait-running-sec", type=float, default=180.0, help="Seconds to wait for active codex exec tasks before switching (default: 180; 0=defer immediately)")
    p.add_argument("--force-while-running", action="store_true", help="Switch even if active codex exec tasks are running (not recommended)")
    p.add_argument("--json", action="store_true", help="Emit machine-readable JSON only")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(sys.argv[1:] if argv is None else list(argv))

    min_h = args.min_hourly if args.min_hourly >= 0 else None
    min_w = args.min_weekly if args.min_weekly >= 0 else None
    ctx_bytes = int(max(0.0, args.context_kb) * 1024)

    if args.switch_to.strip():
        target_raw = args.switch_to.strip()
        snap = common.get_codex_quota_snapshot(refresh_current=False, refresh_all=False)
        if not snap.get("available"):
            out = {"ok": False, "error": snap.get("error")}
            if args.json:
                common.write_orchestra_result(out)
            else:
                sys.stderr.write(f"ERROR: {snap.get('error')}\n")
            return 3
        matched = [
            a for a in (snap.get("accounts") or [])
            if str(a.get("id", "")).lower() == target_raw.lower()
            or str(a.get("email", "")).lower() == target_raw.lower()
        ]
        if len(matched) != 1:
            msg = f"Expected exactly 1 account matching '{target_raw}', found {len(matched)}."
            if args.json:
                common.write_orchestra_result({"ok": False, "error": msg})
            else:
                sys.stderr.write(f"ERROR: {msg}\n")
            return 2
        target_acc = matched[0]
        sw = common.switch_codex_account_via_cockpit(
            target_acc["id"],
            wait_running_sec=max(0.0, float(args.wait_running_sec)),
            force_while_running=bool(args.force_while_running),
        )
        out = {"ok": bool(sw.get("ok")), "target": target_acc, "switch": sw}
        if args.json:
            common.write_orchestra_result(out)
        else:
            if sw.get("ok"):
                print(
                    f"Switched Codex account -> {target_acc.get('email')} ({target_acc.get('id')}) "
                    f"[verified={sw.get('verified')}]"
                )
            elif sw.get("deferred"):
                rt = sw.get("running_tasks") or []
                sys.stderr.write(
                    f"Deferred switch: {len(rt)} active codex exec task(s) still running after waiting {sw.get('waited_sec', 0)}s.\n"
                )
            else:
                sys.stderr.write(f"Switch failed: {sw.get('error')}\n")
        return 0 if sw.get("ok") else (4 if sw.get("deferred") else 3)

    running_tasks = common.find_running_codex_exec_tasks()
    check_res: Optional[Dict[str, Any]] = None
    if args.auto_switch:
        check_res = common.ensure_codex_quota_or_switch(
            preset=args.preset,
            effort=args.effort,
            context_bytes=ctx_bytes,
            min_hourly_override=min_h,
            min_weekly_override=min_w,
            refresh=args.refresh,
            auto_switch=True,
            task_count=max(1, args.tasks),
            wait_running_sec=max(0.0, float(args.wait_running_sec)),
            force_while_running=bool(args.force_while_running),
        )
        running_tasks = common.find_running_codex_exec_tasks()
        snap = common.get_codex_quota_snapshot(refresh_current=False, refresh_all=args.refresh_all)
    else:
        snap = common.get_codex_quota_snapshot(refresh_current=args.refresh, refresh_all=args.refresh_all)
        threshold = common.estimate_codex_quota_threshold(
            preset=args.preset,
            effort=args.effort,
            context_bytes=ctx_bytes,
            min_hourly_override=min_h,
            min_weekly_override=min_w,
            task_count=max(1, args.tasks),
        )
        cur = snap.get("current") or {}
        hp = cur.get("hourly_pct")
        wp = cur.get("weekly_pct")
        sufficient = (
            bool(snap.get("available"))
            and cur.get("status") == "available"
            and isinstance(hp, (int, float))
            and isinstance(wp, (int, float))
            and hp >= threshold["min_hourly_pct"]
            and wp >= threshold["min_weekly_pct"]
        )
        active_obj = {
            "id": cur.get("id"),
            "email": cur.get("email"),
            "hourly_pct": hp,
            "weekly_pct": wp,
            "status": cur.get("status"),
        } if cur else None
        check_res = {
            "available": bool(snap.get("available")),
            "switched": False,
            "deferred": False,
            "sufficient": sufficient if snap.get("available") else None,
            "threshold": threshold,
            "active_account": active_obj,
            "recommended_service_tier": common.recommend_codex_service_tier(active_obj, task_count=max(1, args.tasks)),
            "error": snap.get("error"),
        }

    payload = {
        "available": snap.get("available"),
        "codex_running": snap.get("codex_running"),
        "active_codex_exec_tasks": running_tasks,
        "bound_account_id": snap.get("bound_account_id"),
        "assessment": check_res,
        "accounts": snap.get("accounts") or [],
    }

    if args.json:
        common.write_orchestra_result(payload)
        return 0 if snap.get("available") else 3

    if not snap.get("available"):
        sys.stderr.write(f"Cockpit unavailable: {snap.get('error')}\n")
        return 3

    th = (check_res or {}).get("threshold") or {}
    rec_tier = (check_res or {}).get("recommended_service_tier") or "fast"
    print(
        f"Estimate ({args.preset}/{args.effort}, ~{args.context_kb:.0f}KB, tasks={max(1, args.tasks)}): "
        f"need 5h >= {th.get('min_hourly_pct')}%, 7d >= {th.get('min_weekly_pct')}% ({th.get('reason')}) | rec_tier={rec_tier}"
    )
    if running_tasks:
        desc = ", ".join(f"pid={t['pid']}({Path(t['work_dir']).name if t.get('work_dir') else 'codex'})" for t in running_tasks)
        print(f"Active GPT tasks: {len(running_tasks)} running [{desc}] (switch will wait for completion)")
    else:
        print("Active GPT tasks: 0 running (safe to switch immediately)")
    if (check_res or {}).get("switched"):
        fr = (check_res or {}).get("from_account") or {}
        ac = (check_res or {}).get("active_account") or {}
        print(
            f"AUTO-SWITCHED: {fr.get('email')} (5h={fr.get('hourly_pct')}%) "
            f"-> {ac.get('email')} (5h={ac.get('hourly_pct')}%, 7d={ac.get('weekly_pct')}%)"
        )
    elif (check_res or {}).get("deferred"):
        print("DEFERRED: active codex exec task(s) did not finish within wait timeout; account unchanged.")
    else:
        status_label = "SUFFICIENT" if (check_res or {}).get("sufficient") else "LOW (recommend --auto-switch)"
        ac = (check_res or {}).get("active_account") or {}
        print(
            f"Current: {ac.get('email')} | 5h={ac.get('hourly_pct')}% | 7d={ac.get('weekly_pct')}% -> {status_label}"
        )

    print("")
    print(f"{'Cur':3} {'Email / Label':28} {'5h%':>5} {'5h Reset':20} {'7d%':>5} {'7d Reset':20} {'Plan':15}")
    print("-" * 102)
    for acc in snap.get("accounts") or []:
        mark = "*" if acc.get("current") else ""
        email = str(acc.get("email") or acc.get("id") or "")[:28]
        hp_s = f"{acc.get('hourly_pct')}%" if acc.get("hourly_pct") is not None else "-"
        wp_s = f"{acc.get('weekly_pct')}%" if acc.get("weekly_pct") is not None else "-"
        print(
            f"{mark:3} {email:28} {hp_s:>5} {_fmt_reset(acc.get('hourly_reset_at')):20} "
            f"{wp_s:>5} {_fmt_reset(acc.get('weekly_reset_at')):20} {str(acc.get('plan') or ''):15}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
