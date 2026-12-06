import os
import time
from datetime import datetime, timedelta, timezone

from desk_emitter import emit_desk
from gate import run_quality_gates, run_shell
from ops import (
    discover_repos,
    op_dewa_qc,
    op_health,
    op_luicy_task,
    resolve_repo_path,
)
from self_heal import _run_hermes_specialist
from system_guard import check_disk

WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def local_now(offset_hours: int = 7) -> datetime:
    return datetime.now(timezone(timedelta(hours=offset_hours)))


def is_job_due(job: dict, now: datetime, last_runs: dict) -> bool:
    today_key = now.strftime("%Y-%m-%d")
    if last_runs.get(job["id"]) == today_key:
        return False

    cadence = str(job.get("cadence", "daily")).lower()
    if cadence == "weekly":
        target_wd = WEEKDAYS.get(str(job.get("weekday", "sun")).lower()[:3], 6)
        if now.weekday() != target_wd:
            return False

    hh, mm = (int(x) for x in str(job.get("time", "09:00")).split(":", 1))
    sched_dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    diff_sec = (now - sched_dt).total_seconds()
    return 0 <= diff_sec < 600


def run_scheduled_job(
    repo_name: str,
    repo_cfg: dict,
    cfg: dict,
    job: dict,
    state: dict,
    os_name: str,
    job_lock,
    send_tg_fn,
) -> tuple[bool, str]:
    agent = str(job.get("agent", "jamal")).lower()
    mode = str(job.get("mode", "audit")).lower()
    task = str(job.get("task", ""))
    job_id = str(job.get("id", "job"))

    if not job_lock.acquire(blocking=False):
        return False, f"⏳ Shift `{job_id}` dilewati (ada job lain berjalan)."

    model_name = (
        os.getenv("AGENT_MODEL_PAID", "openai/hermes-3")
        if state.get("model_tier") == "paid"
        else os.getenv("AGENT_MODEL_FREE", "openai/free-coder")
    )
    rp = resolve_repo_path(repo_cfg, os_name)

    try:
        emit_desk(agentId=agent, status="thinking", project=repo_name, model=model_name, task=f"Cron: {job_id}", lastTool="cron", log=f"{agent.upper()} mulai shift {job_id}")

        if mode == "audit":
            health_txt = op_health(repo_name, repo_cfg, os_name)
            prompt = f"MODE READ-ONLY AUDIT (DILARANG edit file). {task}\n\nData health terbaru:\n{health_txt[:1500]}"
            ok, out = _run_hermes_specialist(agent, repo_name, rp, repo_cfg, model_name, prompt, timeout=300)
            run_shell("git checkout -- .", rp, timeout=20)
            msg = f"🗓️ **Shift `{job_id}` ({agent.upper()})** [{repo_name}]\n{health_txt[:700]}\n\n📋 Analisis:\n{out[-1200:]}"
            send_tg_fn(msg)
            return ok, msg

        if mode == "seo_preview":
            all_repos = discover_repos(cfg, os_name)
            ok, msg = op_luicy_task(repo_name, repo_cfg, all_repos, os_name, task, cfg["limits"], model_name)
            send_tg_fn(f"🗓️ **Shift `{job_id}` (LUICY)**\n{msg}")
            return ok, msg

        if mode == "qc":
            ok_gate, gate_msg = run_quality_gates(rp, repo_cfg, timeout=600)
            ok_dewa, dewa_out = op_dewa_qc(repo_name, repo_cfg, os_name, cfg["limits"], model_name, context_summary=f"Scheduled QC: {task}")
            status_icon = "✅" if (ok_gate and ok_dewa) else "🛑"
            msg = (
                f"🗓️ **Shift `{job_id}` (DEWA QC)** [{repo_name}]\n"
                f"• Gate: {'PASS' if ok_gate else 'FAIL'} — {gate_msg[:400]}\n"
                f"• DEWA Audit: {'PASS' if ok_dewa else 'FAIL'}\n{dewa_out[-900:]}"
            )
            send_tg_fn(f"{status_icon} {msg}")
            return (ok_gate and ok_dewa), msg

        # mode == "maint" (JAMAL weekly maintenance)
        _, merged = run_shell("git branch --merged main | grep 'agent/' | xargs -r git branch -d", rp, timeout=30)
        _, free_gb = check_disk(str(rp), 5.0, 1.5)
        health_txt = op_health(repo_name, repo_cfg, os_name)
        msg = (
            f"🗓️ **Shift `{job_id}` (JAMAL Maint)** [{repo_name}]\n"
            f"• Disk bebas: `{free_gb} GB`\n"
            f"• Cleanup branch merged:\n`{merged or '(tidak ada)'}`\n\n"
            f"{health_txt[:1000]}"
        )
        send_tg_fn(msg)
        return True, msg
    finally:
        emit_desk(agentId=agent, status="idle", project=repo_name, task="Standby...", lastTool="standby", log=f"{agent.upper()} selesai shift {job_id}")
        job_lock.release()


def format_schedule_status(cfg: dict, state: dict) -> str:
    paused = state.get("schedule_paused", False)
    last_runs = state.get("schedule_last_run") or {}
    lines = [f"🗓️ **Team Work Schedule** (`{'PAUSED' if paused else 'ACTIVE'}`)"]
    for repo_name, repo_cfg in (cfg.get("repos") or {}).items():
        ts_cfg = repo_cfg.get("team_schedule") or {}
        if not ts_cfg.get("jobs"):
            continue
        tz_h = int(ts_cfg.get("timezone_offset_hours", 7))
        lines.append(f"\n📂 `{repo_name}` (UTC+{tz_h}):")
        sh = repo_cfg.get("self_heal") or {}
        if sh.get("enabled"):
            lines.append(f"• `self_heal` — **JAMAL+TEAM** | tiap `{int(sh.get('poll_interval_sec', 300)) // 60}m`")
        for job in ts_cfg["jobs"]:
            cad = job.get("cadence", "daily")
            when = f"{job.get('weekday', 'sun')} {job.get('time')}" if cad == "weekly" else f"daily {job.get('time')}"
            last = last_runs.get(job["id"], "-")
            lines.append(f"• `{job['id']}` — **{job['agent'].upper()}** | `{when}` | last: `{last}`")
    lines.append("\nPerintah: `/schedule on` | `/schedule off` | `/schedule run <job_id>`")
    return "\n".join(lines)


def team_schedule_loop(cfg: dict, load_state_fn, save_state_fn, send_tg_fn, job_lock, os_name: str, log_fn, request_confirm_fn=None):
    time.sleep(30)
    while True:
        try:
            state = load_state_fn()
            if not state.get("schedule_paused", False):
                last_runs = state.get("schedule_last_run") or {}
                for repo_name, repo_cfg in (cfg.get("repos") or {}).items():
                    ts_cfg = repo_cfg.get("team_schedule") or {}
                    if not ts_cfg.get("enabled"):
                        continue
                    now = local_now(int(ts_cfg.get("timezone_offset_hours", 7)))
                    for job in ts_cfg.get("jobs") or []:
                        if is_job_due(job, now, last_runs):
                            last_runs[job["id"]] = now.strftime("%Y-%m-%d")
                            state["schedule_last_run"] = last_runs
                            save_state_fn(state)
                            if request_confirm_fn is not None:
                                summary = (
                                    f"🗓️ **Konfirmasi Shift Jadwal Tim** [{repo_name}]\n"
                                    f"• Shift: `{job['id']}`\n"
                                    f"• Agen: **{job['agent'].upper()}** (`{job.get('mode', 'audit')}`)\n"
                                    f"• Tugas: {job.get('task', '')}\n\n"
                                    f"Izinkan agen mulai bekerja?"
                                )
                                request_confirm_fn(
                                    summary,
                                    "scheduled_job",
                                    {"repo": repo_name, "job": job},
                                    expiry_sec=21600,
                                )
                                log_fn(f"[schedule:{repo_name}:{job['id']}] awaiting Telegram approval")
                            else:
                                ok, _ = run_scheduled_job(repo_name, repo_cfg, cfg, job, state, os_name, job_lock, send_tg_fn)
                                log_fn(f"[schedule:{repo_name}:{job['id']}] ok={ok}")
        except Exception as e:
            log_fn(f"[schedule] loop error: {e}")
        time.sleep(60)
