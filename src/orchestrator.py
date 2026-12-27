from desk_emitter import emit_desk
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import yaml

from ops import (
    discover_repos,
    get_repo_cfg,
    op_newrepo,
    op_commit,
    op_push,
    op_saka_task,
    op_luicy_task,
    op_dewa_qc,
    get_confirm_summary,
    get_latest_migration_sql,
    op_deploy,
    op_health,
    op_merge,
    op_migrate,
    op_release,
    op_rollback,
    resolve_repo_path,
    run_aider_task,
)
from system_guard import (
    check_disk,
    current_os,
    get_disk_report,
    heartbeat_loop,
    redact_secrets,
    trigger_os_reboot,
    weekly_cleanup,
)
from self_heal import heal_error_group, run_self_heal_cycle, self_heal_loop, self_heal_auto_deploy_allowed
from team_scheduler import format_schedule_status, run_scheduled_job, team_schedule_loop

BASE_DIR = Path(__file__).resolve().parent.parent
STATE_FILE = BASE_DIR / "state.json"
LOCK_FILE = BASE_DIR / "daemon.lock"
LOG_FILE = BASE_DIR / "orchestrator.log"


def load_env_file():
    env_candidates = [
        Path.home() / ".config" / "orchestrator" / "secrets.env",
        Path.home() / ".orchestrator" / "secrets.env",
    ]
    for p in env_candidates:
        if p.exists():
            for line in p.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())


load_env_file()
CFG = yaml.safe_load((BASE_DIR / "config.yaml").read_text(encoding="utf-8-sig"))

BOT_TOKEN = os.environ["TG_BOT_TOKEN"]
ALLOWED_USER_ID = int(os.environ["TG_ALLOWED_USER_ID"])
ALLOWED_CHAT_ID = int(os.environ["TG_ALLOWED_CHAT_ID"])
TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

PENDING_CONFIRMS: dict[str, dict] = {}
JOB_LOCK = threading.Lock()
CURRENT_JOB: str | None = None


def log_msg(text: str):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {redact_secrets(text)}\n"
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line)


STATE_LOCK = threading.Lock()


def load_state() -> dict:
    with STATE_LOCK:
        if STATE_FILE.exists():
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {
            "offset": 0,
            "active_repo": CFG["default_repo"],
            "model_tier": "free",
            "interrupted_job": None,
            "last_cleanup": 0,
        }


def save_state(state: dict):
    with STATE_LOCK:
        disk = {}
        if STATE_FILE.exists():
            try:
                disk = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            except Exception:
                disk = {}
        merged = dict(disk)
        merged.update(state)
        # Preserve monotonic/background fields so stale callers never roll back state
        merged["offset"] = max(int(disk.get("offset") or 0), int(state.get("offset") or 0))
        merged["last_health_alert_ts"] = max(float(disk.get("last_health_alert_ts") or 0), float(state.get("last_health_alert_ts") or 0))
        merged["heal_last_ts"] = max(str(disk.get("heal_last_ts") or ""), str(state.get("heal_last_ts") or ""))
        cd = dict(disk.get("heal_cooldowns") or {})
        for k, v in (state.get("heal_cooldowns") or {}).items():
            cd[k] = max(float(cd.get(k) or 0), float(v or 0))
        if cd:
            merged["heal_cooldowns"] = cd
        sr = dict(disk.get("schedule_last_run") or {})
        for k, v in (state.get("schedule_last_run") or {}).items():
            sr[k] = max(str(sr.get(k) or ""), str(v or ""))
        if sr:
            merged["schedule_last_run"] = sr
        d_daily = disk.get("heal_daily") or {}
        s_daily = state.get("heal_daily") or {}
        if d_daily.get("date") and d_daily.get("date") == s_daily.get("date"):
            merged["heal_daily"] = {"date": d_daily["date"], "count": max(int(d_daily.get("count") or 0), int(s_daily.get("count") or 0))}
        elif str(d_daily.get("date") or "") > str(s_daily.get("date") or ""):
            merged["heal_daily"] = d_daily
        tmp = STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(merged, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)


def tg_call(method: str, payload: dict) -> dict:
    url = f"{TG_API}/{method}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_tg(text: str, buttons: list[list[dict]] | None = None) -> dict:
    payload: dict = {"chat_id": ALLOWED_CHAT_ID, "text": redact_secrets(text)[:4000]}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    try:
        return tg_call("sendMessage", payload)
    except Exception as e:
        log_msg(f"TG send error: {e}")
        return {}


def make_tg_logger(title: str):
    res = send_tg(f"📡 **{title}**\n```\nMemulai Hermes...\n```")
    msg_id = (res or {}).get("result", {}).get("message_id")
    def _on_log(chunk: str):
        if not msg_id:
            return
        tail = (chunk or "").strip()[-2400:]
        if not tail:
            return
        try:
            tg_call("editMessageText", {
                "chat_id": ALLOWED_CHAT_ID,
                "message_id": msg_id,
                "text": f"📡 {title} (Live Logs)\n\n{tail}",
            })
        except Exception:
            pass
    return _on_log

def request_confirmation(summary: str, action_type: str, payload: dict, expiry_sec: int | None = None):
    ttl = int(expiry_sec or CFG["limits"]["confirm_expiry_sec"])
    token = uuid.uuid4().hex[:8]
    PENDING_CONFIRMS[token] = {
        "action": action_type,
        "payload": payload,
        "expires_at": time.time() + ttl,
    }
    buttons = [[
        {"text": "✅ Ya, Jalankan", "callback_data": f"ok:{token}"},
        {"text": "❌ Batal", "callback_data": f"no:{token}"},
    ]]
    ttl_label = f"{ttl // 3600} jam" if ttl >= 3600 and ttl % 3600 == 0 else f"{max(1, ttl // 60)} menit"
    send_tg(f"{summary}\n\n⏳ Konfirmasi berlaku {ttl_label}.", buttons=buttons)


def execute_action(action: str, payload: dict, state: dict):
    global CURRENT_JOB
    os_name = current_os()
    repo_name = payload.get("repo", state["active_repo"])
    repo_cfg = get_repo_cfg(repo_name, CFG, os_name) or CFG["repos"][CFG["default_repo"]]

    if not JOB_LOCK.acquire(blocking=False):
        send_tg(f"⏳ Masih ada job jalan: `{CURRENT_JOB}`. Tunggu selesai atau `/cancel`.")
        return

    try:
        CURRENT_JOB = f"{action} ({repo_name})"
        state["interrupted_job"] = {"action": action, "payload": payload}
        save_state(state)

        if action in ("fix", "rebuild"):
            rp = str(resolve_repo_path(repo_cfg, os_name))
            d_status, free_gb = check_disk(rp, CFG["limits"]["disk_warn_gb"], CFG["limits"]["disk_reject_gb"])
            if d_status == "reject":
                send_tg(f"🛑 Job ditolak! Sisa disk tinggal {free_gb} GB (batas minimum 3 GB).")
                return
            if d_status == "warn":
                send_tg(f"⚠️ Peringatan disk: sisa {free_gb} GB (< 5 GB).")

            model_name = (
                os.getenv("AGENT_MODEL_PAID", "openai/hermes-3")
                if state.get("model_tier") == "paid"
                else os.getenv("AGENT_MODEL_FREE", "openai/free-coder")
            )
            tier = "PAID" if state.get("model_tier") == "paid" else "FREE"
            emit_desk(agentId="all", status="meeting", project=repo_name, tier=tier, model=model_name, task=f"Briefing /{action}: {payload['instruction'][:40]}", lastTool="meeting", log=f"Briefing tim untuk /{action}")
            import time; time.sleep(3)
            emit_desk(agentId="jamal", status="coding", project=repo_name, tier=tier, model=model_name, task=payload["instruction"][:64], lastTool="hermes", log=f"JAMAL mulai coding /{action}")
            emit_desk(agentId="saka", status="thinking", project=repo_name, tier=tier, model=model_name, task=f"Cek arsitektur & API {repo_name}", lastTool="arch_check", log="SAKA mengecek dampak backend")
            emit_desk(agentId="dewa", status="thinking", project=repo_name, tier=tier, model=model_name, task="Siap audit security & layout", lastTool="qc_standby", log="DEWA menyiapkan quality gate")
            res = run_aider_task(
                repo_name=repo_name,
                repo_cfg=repo_cfg,
                os_name=os_name,
                instruction=payload["instruction"],
                limits=CFG["limits"],
                model_name=model_name,
                prefix_scope=payload.get("scope"),
                include_shared=payload.get("include_shared", False),
                skip_dep_check=payload.get("skip_dep_check", False),
                on_log=make_tg_logger(f"Hermes /{action} · {repo_name}"),
            )
            if res.get("need_dep_confirm"):
                payload["skip_dep_check"] = True
                request_confirmation(res["msg"], action, payload)
            else:
                send_tg(res["msg"])

        elif action == "saka":
            model_name = os.getenv("AGENT_MODEL_PAID", "openai/hermes-3") if state.get("model_tier") == "paid" else os.getenv("AGENT_MODEL_FREE", "openai/free-coder")
            emit_desk(agentId="saka", status="coding", project=repo_name, model=model_name, task=payload["instruction"][:64], lastTool="hermes", log=f"SAKA mengerjakan: {payload['instruction'][:40]}")
            _, msg = op_saka_task(repo_name, repo_cfg, os_name, payload["instruction"], CFG["limits"], model_name, on_log=make_tg_logger(f"SAKA · {repo_name}"))
            send_tg(msg)
        elif action == "luicy":
            model_name = os.getenv("AGENT_MODEL_PAID", "openai/hermes-3") if state.get("model_tier") == "paid" else os.getenv("AGENT_MODEL_FREE", "openai/free-coder")
            all_repos = discover_repos(CFG, os_name)
            emit_desk(agentId="luicy", status="coding", project=repo_name, model=model_name, task=payload["instruction"][:64], lastTool="claude-seo", log=f"LUICY optimasi SEO {repo_name}")
            _, msg = op_luicy_task(repo_name, repo_cfg, all_repos, os_name, payload["instruction"], CFG["limits"], model_name, on_log=make_tg_logger(f"LUICY SEO · {repo_name}"))
            send_tg(msg)
        elif action == "newrepo":
            _, msg = op_newrepo(payload["name"], payload.get("desc", ""), os_name, on_log=make_tg_logger(f"NewRepo · {payload['name']}"))
            send_tg(msg)
        elif action == "commit":
            _, msg = op_commit(repo_name, repo_cfg, os_name, payload.get("message", ""))
            send_tg(msg)
        elif action == "push":
            _, msg = op_push(repo_name, repo_cfg, os_name)
            send_tg(msg)
        elif action == "merge":
            _, msg = op_merge(repo_name, repo_cfg, os_name)
            send_tg(msg)
        elif action == "deploy":
            emit_desk(agentId="saka", status="deploying", project=repo_name, task=f"Deploy {repo_name}", lastTool="wrangler", log=f"Deploying {repo_name} ke Cloudflare...")
            ok, msg = op_deploy(repo_name, repo_cfg, os_name)
            if not ok:
                emit_desk(status="error", project=repo_name, task="Deploy gagal!", lastTool="wrangler", log=f"Error deploy {repo_name}")
            send_tg(msg)
        elif action == "migrate":
            _, msg = op_migrate(repo_name, repo_cfg, os_name)
            send_tg(msg)
        elif action == "release":
            _, msg = op_release(repo_name, repo_cfg, os_name)
            send_tg(msg)
        elif action == "rollback":
            _, msg = op_rollback(repo_name, repo_cfg, os_name)
            send_tg(msg)
        elif action == "boot":
            _, msg = trigger_os_reboot(payload["target_os"])
            send_tg(msg)
        elif action == "qc":
            model_name = os.getenv("AGENT_MODEL_PAID", "openai/hermes-3") if state.get("model_tier") == "paid" else os.getenv("AGENT_MODEL_FREE", "openai/free-coder")
            ok_q, q_out = op_dewa_qc(repo_name, repo_cfg, os_name, CFG["limits"], model_name, context_summary="Manual /qc audit")
            send_tg(f"{'✅ DEWA QC PASS' if ok_q else '🛑 DEWA QC FAIL'} [{repo_name}]:\n{q_out}")
        elif action == "self_heal":
            model_name = os.getenv("AGENT_MODEL_PAID", "openai/hermes-3") if state.get("model_tier") == "paid" else os.getenv("AGENT_MODEL_FREE", "openai/free-coder")
            heal_error_group(
                repo_name=repo_name,
                repo_cfg=repo_cfg,
                limits=CFG["limits"],
                os_name=os_name,
                model_name=model_name,
                category=payload["category"],
                owner_agent=payload["owner_agent"],
                errors=payload["errors"],
                auto_deploy=self_heal_auto_deploy_allowed(repo_cfg, payload.get("auto_deploy", False)),
                send_tg_fn=send_tg,
            )
    except Exception as e:
        emit_desk(status="error", project=repo_name, task=str(e)[:60], lastTool=action, log=f"Exception: {e}")
        raise
    finally:
        emit_desk(agentId="all", status="idle", project=repo_name, task="Menunggu perintah dari Telegram...", lastTool="standby", log=f"Selesai /{action} ({repo_name})")
        CURRENT_JOB = None
        state["interrupted_job"] = None
        save_state(state)
        JOB_LOCK.release()


def handle_command(text: str, msg_ts: int, state: dict):
    os_name = current_os()
    repo_name = state["active_repo"]
    repo_cfg = get_repo_cfg(repo_name, CFG, os_name) or CFG["repos"][CFG["default_repo"]]

    age = time.time() - msg_ts
    if age > CFG["limits"]["message_expiry_sec"]:
        mins = int(age // 60)
        request_confirmation(f"⏰ Pesan dikirim {mins} menit lalu:\n`{text}`\nTetap jalankan?", "replay", {"raw": text})
        return

    parts = text.split(" ", 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd == "/repos":
        all_repos = discover_repos(CFG, os_name)
        lines = ["📂 **Daftar Repo Workspace (`~/dev`):**"]
        for rname, rcfg in all_repos.items():
            mark = "✅ " if rname == repo_name else "• "
            tag = "dynamic" if rcfg.get("dynamic") else rcfg.get("mode", "full")
            lines.append(f"{mark}`{rname}` ({tag})")
        lines.append("\nPindah repo: `/use <nama_repo>`\nBuat repo baru: `/newrepo <nama_repo> [deskripsi]`")
        send_tg("\n".join(lines))
        return

    if cmd in ("/repo", "/use"):
        all_repos = discover_repos(CFG, os_name)
        if arg in CFG.get("tools", {}):
            send_tg(f"🚫 `{arg}` adalah tool read-only, bukan repo kelolaan.")
            return
        if not arg or arg not in all_repos:
            send_tg(f"Repo tersedia: {', '.join(all_repos.keys())}\nAktif sekarang: `{repo_name}`\nGunakan `/use <nama>` atau `/repos`.")
            return
        state["active_repo"] = arg
        save_state(state)
        send_tg(f"📂 Repo aktif pindah ke `{arg}` (mode: `{all_repos[arg]['mode']}`).")

    elif cmd == "/saka":
        if not arg:
            send_tg("Format: `/saka <instruksi backend/arsitektur>`")
            return
        request_confirmation(
            f"🏗️ **Approval SAKA (Backend Specialist)**\nRepo: `{repo_name}`\nInstruksi:\n`{arg}`",
            "saka",
            {"repo": repo_name, "instruction": arg},
        )

    elif cmd == "/jamal_seo_disabled":
        if not arg:
            send_tg("Format: `/luicy <instruksi SEO/sitemap/robots/artikel>` (atau `/seo ...`)")
            return
        request_confirmation(
            f"🔎 **Approval LUICY (SEO & Content · Plugin: claude-seo)**\nRepo: `{repo_name}`\nGuard: Hanya file SEO/konten (core repo terkunci)\nInstruksi:\n`{arg}`",
            "luicy",
            {"repo": repo_name, "instruction": arg},
        )

    elif cmd == "/newrepo":
        if not arg:
            send_tg("Format: `/newrepo nama-website [deskripsi singkat]`")
            return
        p_new = arg.split(" ", 1)
        new_name = p_new[0].strip()
        new_desc = p_new[1].strip() if len(p_new) > 1 else ""
        request_confirmation(
            f"🆕 **Approval Buat Repo Baru**\nNama: `{new_name}`\nLokasi: `~/dev/{new_name}`\nDeskripsi: {new_desc or '-'}\nAksi: `git init`, scaffold website starter, & buat GitHub repo (jika `gh` aktif).",
            "newrepo",
            {"repo": repo_name, "name": new_name, "desc": new_desc},
        )

    elif cmd == "/commit":
        if not arg:
            send_tg("Format: `/commit pesan commit`")
            return
        request_confirmation(
            f"📝 **Approval Commit**\nRepo: `{repo_name}`\nPesan: `{arg}`",
            "commit",
            {"repo": repo_name, "message": arg},
        )

    elif cmd == "/push":
        request_confirmation(
            f"🚀 **Approval Push ke Remote**\nRepo: `{repo_name}`\nPerintah: `git push -u origin HEAD`",
            "push",
            {"repo": repo_name},
        )

    elif cmd == "/model":
        tier = arg.lower()
        if tier not in ("free", "paid"):
            send_tg(f"Tier aktif: `{state.get('model_tier', 'free')}`. Gunakan `/model free` atau `/model paid`.")
            return
        state["model_tier"] = tier
        save_state(state)
        send_tg(f"🧠 Model routing 9router diset ke tier **{tier.upper()}**.")

    elif cmd in ("/fix", "/rebuild"):
        if cmd == "/rebuild" and repo_cfg["mode"] == "maintenance":
            send_tg(f"🚫 `{repo_name}` dalam mode `maintenance`. `/rebuild` ditolak, gunakan `/fix`.")
            return
        if not arg:
            send_tg(f"Format: `{cmd} [web|api|web,shared] deskripsi perintah`")
            return
        scope = None
        include_shared = False
        m = re.match(r"^\[(web|api)(?:,(shared))?\]\s*(.+)$", arg, re.IGNORECASE)
        if m:
            scope = m.group(1).lower()
            include_shared = bool(m.group(2))
            arg = m.group(3).strip()
        request_confirmation(
            f"🛠️ **Approval JAMAL `{cmd}`**\nRepo: `{repo_name}`\nScope: `{scope or 'all'}`\nInstruksi:\n`{arg}`",
            cmd[1:],
            {"repo": repo_name, "instruction": arg, "scope": scope, "include_shared": include_shared},
        )

    elif cmd in ("/merge", "/deploy", "/release", "/rollback"):
        summary = get_confirm_summary(repo_name, repo_cfg, os_name, cmd)
        request_confirmation(summary, cmd[1:], {"repo": repo_name})

    elif cmd == "/migrate":
        fname, sql_preview = get_latest_migration_sql(repo_cfg, os_name)
        if not fname:
            send_tg(sql_preview)
            return
        summary = get_confirm_summary(repo_name, repo_cfg, os_name, f"/migrate ({fname})")
        request_confirmation(f"{summary}\n\n```sql\n{sql_preview}\n```", "migrate", {"repo": repo_name})

    elif cmd == "/health":
        send_tg(op_health(repo_name, repo_cfg, os_name))

    elif cmd == "/heal":
        target = arg if arg in CFG.get("repos", {}) else ("clubsnight-fullstack" if "clubsnight-fullstack" in CFG.get("repos", {}) else repo_name)
        send_tg(f"🩺 Memeriksa error telemetry `{target}` (akan minta konfirmasi sebelum eksekusi)...")
        def _run_heal():
            res_msg = run_self_heal_cycle(
                target, CFG, load_state(), save_state, send_tg, JOB_LOCK, os_name,
                manual=True, request_confirm_fn=request_confirmation,
            )
            if "Menunggu konfirmasi" not in res_msg:
                send_tg(res_msg)
        threading.Thread(target=_run_heal, daemon=True).start()

    elif cmd == "/watch":
        sub = arg.lower()
        if sub == "off":
            state["heal_paused"] = True
            save_state(state)
            send_tg("⏸️ Auto self-heal watcher di-pause.")
        elif sub == "on":
            state["heal_paused"] = False
            save_state(state)
            send_tg("▶️ Auto self-heal watcher aktif kembali (poll tiap 5 menit).")
        else:
            paused = state.get("heal_paused", False)
            daily = state.get("heal_daily") or {}
            send_tg(
                f"👁️ **Self-Heal Watcher Status**\n"
                f"• Status: `{'PAUSED' if paused else 'ACTIVE (5m poll)'}`\n"
                f"• Watermark: `{state.get('heal_last_ts') or 'belum init'}`\n"
                f"• Heal hari ini: `{daily.get('count', 0)}` ({daily.get('date', '-')})\n"
                f"• Perintah: `/watch on` | `/watch off` | `/heal`"
            )

    elif cmd == "/qc":
        request_confirmation(
            f"🛡️ **Approval DEWA QC Audit**\nRepo: `{repo_name}`\nAksi: Audit security & layout (read-only)",
            "qc",
            {"repo": repo_name},
        )

    elif cmd == "/schedule":
        sub_parts = arg.split(" ", 1)
        sub = sub_parts[0].lower() if arg else ""
        if sub == "off":
            state["schedule_paused"] = True
            save_state(state)
            send_tg("⏸️ Team work schedule di-pause.")
        elif sub == "on":
            state["schedule_paused"] = False
            save_state(state)
            send_tg("▶️ Team work schedule aktif kembali.")
        elif sub == "run" and len(sub_parts) > 1:
            target_id = sub_parts[1].strip()
            found = None
            for rname, rcfg in (CFG.get("repos") or {}).items():
                for j in (rcfg.get("team_schedule") or {}).get("jobs") or []:
                    if j.get("id") == target_id:
                        found = (rname, rcfg, j)
                        break
            if not found:
                send_tg(f"❌ Job `{target_id}` tidak ditemukan.\n{format_schedule_status(CFG, state)}")
                return
            rname, _, job = found
            request_confirmation(
                f"🗓️ **Konfirmasi Shift `{target_id}`**\n• Repo: `{rname}`\n• Agen: **{job['agent'].upper()}**\n• Tugas: {job.get('task', '')}",
                "scheduled_job",
                {"repo": rname, "job": job},
            )
        else:
            send_tg(format_schedule_status(CFG, state))

    elif cmd == "/status":
        rp = str(resolve_repo_path(repo_cfg, os_name))
        _, free_gb = check_disk(rp, 5.0, 3.0)
        send_tg(
            f"📊 Node: `{os_name.upper()}`\n"
            f"📂 Repo aktif: `{repo_name}` ({repo_cfg['mode']})\n"
            f"🧠 Model tier: `{state.get('model_tier', 'free')}`\n"
            f"⚙️ Job berjalan: `{CURRENT_JOB or 'Idle'}`\n"
            f"💾 Sisa disk: `{free_gb} GB`"
        )

    elif cmd == "/disk":
        rp = str(resolve_repo_path(repo_cfg, os_name))
        send_tg(get_disk_report(rp))

    elif cmd == "/logs":
        tail = LOG_FILE.read_text(encoding="utf-8")[-2500:] if LOG_FILE.exists() else "Log kosong."
        send_tg(f"📜 Log terbaru:\n{tail}")

    elif cmd == "/cancel":
        kill_cmd = "taskkill /IM aider.exe /F" if os_name == "windows" else "pkill -f aider"
        subprocess.run(kill_cmd, shell=True, capture_output=True)
        send_tg("🛑 Sinyal stop dikirim ke proses aktif.")

    elif cmd == "/boot":
        target = arg.lower()
        if target not in ("windows", "linux"):
            send_tg("Gunakan `/boot windows` atau `/boot linux`.")
            return
        request_confirmation(f"🔄 Restart laptop dan masuk ke **{target.upper()}**?", "boot", {"target_os": target})

    elif cmd == "/reload":
        send_tg("♻️ Me-restart daemon orkestrator...")
        LOCK_FILE.unlink(missing_ok=True)
        os.execv(sys.executable, [sys.executable] + sys.argv)


def main():
    if LOCK_FILE.exists():
        print("Daemon sudah berjalan (lock aktif).")
        sys.exit(1)
    LOCK_FILE.write_text(str(os.getpid()), encoding="utf-8")

    try:
        state = load_state()
        os_name = current_os()
        threading.Thread(
            target=heartbeat_loop, args=(os.getenv("HEALTHCHECK_PING_URL", ""), 300), daemon=True
        ).start()
        threading.Thread(
            target=self_heal_loop,
            args=(CFG, load_state, save_state, send_tg, JOB_LOCK, os_name, log_msg, request_confirmation),
            daemon=True,
        ).start()
        threading.Thread(
            target=team_schedule_loop,
            args=(CFG, load_state, save_state, send_tg, JOB_LOCK, os_name, log_msg, request_confirmation),
            daemon=True,
        ).start()

        send_tg(f"🟢 Node Online [{os_name.upper()}] | Repo aktif: `{state['active_repo']}`")
        if state.get("interrupted_job"):
            ij = state["interrupted_job"]
            request_confirmation(
                f"⚠️ Ada job terputus sebelum laptop mati:\n`{ij['action']}` ({ij['payload']})\nUlangi?",
                ij["action"],
                ij["payload"],
            )
            state["interrupted_job"] = None
            save_state(state)

        while True:
            if time.time() - state.get("last_cleanup", 0) > 7 * 86400:
                paths = [r["path"][os_name] for r in CFG["repos"].values() if os_name in r["path"]]
                msg = weekly_cleanup(paths, os.getenv("BACKUP_REPO_DIR", "~/dev/db-backups-private"), LOG_FILE)
                send_tg(msg)
                state["last_cleanup"] = time.time()
                save_state(state)

            try:
                res = tg_call("getUpdates", {"timeout": 30, "offset": state["offset"]})
                for upd in res.get("result", []):
                    state["offset"] = upd["update_id"] + 1
                    save_state(state)

                    if "callback_query" in upd:
                        cb = upd["callback_query"]
                        if cb["from"]["id"] != ALLOWED_USER_ID or cb["message"]["chat"]["id"] != ALLOWED_CHAT_ID:
                            continue
                        tg_call("answerCallbackQuery", {"callback_query_id": cb["id"]})
                        decision, token = cb["data"].split(":", 1)
                        item = PENDING_CONFIRMS.pop(token, None)
                        if not item or time.time() > item["expires_at"]:
                            send_tg("⌛ Konfirmasi sudah kedaluwarsa. Kirim ulang perintah (mis. `/heal` atau `/schedule`) jika masih dibutuhkan.")
                            continue
                        if decision == "no":
                            send_tg("❌ Dibatalkan.")
                            continue
                        if item["action"] == "replay":
                            handle_command(item["payload"]["raw"], int(time.time()), state)
                        elif item["action"] == "scheduled_job":
                            rname = item["payload"]["repo"]
                            rcfg = get_repo_cfg(rname, CFG, os_name) or CFG["repos"][CFG["default_repo"]]
                            threading.Thread(
                                target=run_scheduled_job,
                                args=(rname, rcfg, CFG, item["payload"]["job"], load_state(), os_name, JOB_LOCK, send_tg),
                                daemon=True,
                            ).start()
                        else:
                            threading.Thread(
                                target=execute_action, args=(item["action"], item["payload"], state), daemon=True
                            ).start()

                    elif "message" in upd:
                        msg = upd["message"]
                        if msg.get("from", {}).get("id") != ALLOWED_USER_ID or msg.get("chat", {}).get("id") != ALLOWED_CHAT_ID:
                            continue
                        text = (msg.get("text") or "").strip()
                        if text.startswith("/"):
                            handle_command(text, msg.get("date", int(time.time())), state)
            except Exception as e:
                log_msg(f"Polling retry: {e}")
                time.sleep(5)
    finally:
        LOCK_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
