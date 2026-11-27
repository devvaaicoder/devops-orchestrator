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


def load_state() -> dict:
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
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def tg_call(method: str, payload: dict) -> dict:
    url = f"{TG_API}/{method}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_tg(text: str, buttons: list[list[dict]] | None = None):
    payload: dict = {"chat_id": ALLOWED_CHAT_ID, "text": redact_secrets(text)[:4000]}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    try:
        tg_call("sendMessage", payload)
    except Exception as e:
        log_msg(f"TG send error: {e}")


def request_confirmation(summary: str, action_type: str, payload: dict):
    token = uuid.uuid4().hex[:8]
    PENDING_CONFIRMS[token] = {
        "action": action_type,
        "payload": payload,
        "expires_at": time.time() + CFG["limits"]["confirm_expiry_sec"],
    }
    buttons = [[
        {"text": "✅ Ya, Jalankan", "callback_data": f"ok:{token}"},
        {"text": "❌ Batal", "callback_data": f"no:{token}"},
    ]]
    send_tg(f"{summary}\n\n⏳ Konfirmasi berlaku 2 menit.", buttons=buttons)


def execute_action(action: str, payload: dict, state: dict):
    global CURRENT_JOB
    os_name = current_os()
    repo_name = payload.get("repo", state["active_repo"])
    repo_cfg = CFG["repos"][repo_name]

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
            )
            if res.get("need_dep_confirm"):
                payload["skip_dep_check"] = True
                request_confirmation(res["msg"], action, payload)
            else:
                send_tg(res["msg"])

        elif action == "merge":
            _, msg = op_merge(repo_name, repo_cfg, os_name)
            send_tg(msg)
        elif action == "deploy":
            _, msg = op_deploy(repo_name, repo_cfg, os_name)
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
    finally:
        CURRENT_JOB = None
        state["interrupted_job"] = None
        save_state(state)
        JOB_LOCK.release()


def handle_command(text: str, msg_ts: int, state: dict):
    os_name = current_os()
    repo_name = state["active_repo"]
    repo_cfg = CFG["repos"][repo_name]

    age = time.time() - msg_ts
    if age > CFG["limits"]["message_expiry_sec"]:
        mins = int(age // 60)
        request_confirmation(f"⏰ Pesan dikirim {mins} menit lalu:\n`{text}`\nTetap jalankan?", "replay", {"raw": text})
        return

    parts = text.split(" ", 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd == "/repo":
        if arg in CFG.get("tools", {}):
            send_tg(f"🚫 `{arg}` adalah tool read-only, bukan repo kelolaan.")
            return
        if arg not in CFG["repos"]:
            send_tg(f"Repo tersedia: {', '.join(CFG['repos'].keys())}\nAktif sekarang: `{repo_name}`")
            return
        state["active_repo"] = arg
        save_state(state)
        send_tg(f"📂 Repo aktif pindah ke `{arg}` (mode: `{CFG['repos'][arg]['mode']}`).")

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
        threading.Thread(
            target=execute_action,
            args=(cmd[1:], {"repo": repo_name, "instruction": arg, "scope": scope, "include_shared": include_shared}, state),
            daemon=True,
        ).start()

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
                            send_tg("⌛ Konfirmasi sudah kedaluwarsa (> 2 menit).")
                            continue
                        if decision == "no":
                            send_tg("❌ Dibatalkan.")
                            continue
                        if item["action"] == "replay":
                            handle_command(item["payload"]["raw"], int(time.time()), state)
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
