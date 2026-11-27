import os
import re
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from gate import (
    check_protected_and_limits,
    detect_new_dependencies,
    run_quality_gates,
    run_shell,
)
from system_guard import redact_secrets


def resolve_repo_path(repo_cfg: dict, os_name: str) -> Path:
    return Path(os.path.expanduser(repo_cfg["path"][os_name]))


def resolve_wrangler_path(repo_cfg: dict, os_name: str) -> Path:
    base = resolve_repo_path(repo_cfg, os_name)
    sub = repo_cfg.get("wrangler_dir", ".")
    return (base / sub).resolve()


def get_confirm_summary(repo_name: str, repo_cfg: dict, os_name: str, cmd_label: str) -> str:
    repo_path = resolve_repo_path(repo_cfg, os_name)
    _, branch = run_shell("git rev-parse --abbrev-ref HEAD", repo_path, timeout=20)
    _, commit_hash = run_shell("git rev-parse --short HEAD", repo_path, timeout=20)
    _, diff_stat = run_shell("git diff --stat origin/main...HEAD", repo_path, timeout=20)
    return (
        f"⚠️ Konfirmasi `{cmd_label}`\n"
        f"• Repo: **{repo_name}** (`{repo_cfg['mode']}`)\n"
        f"• Node: `{os_name.upper()}`\n"
        f"• Branch: `{branch}` (`{commit_hash}`)\n"
        f"• Diff:\n{diff_stat or '(tidak ada diff)'}"
    )


def run_aider_task(
    repo_name: str,
    repo_cfg: dict,
    os_name: str,
    instruction: str,
    limits: dict,
    model_name: str,
    prefix_scope: str | None = None,
    include_shared: bool = False,
    skip_dep_check: bool = False,
) -> dict:
    repo_path = resolve_repo_path(repo_cfg, os_name)
    wrangler_path = resolve_wrangler_path(repo_cfg, os_name)
    if not repo_path.exists():
        return {"ok": False, "msg": f"Folder repo nggak ditemukan: {repo_path}"}

    _, status = run_shell("git status --porcelain", repo_path, timeout=30)
    if status.strip():
        return {"ok": False, "msg": "Working tree kotor. Bersihkan atau commit perubahan manual dulu."}

    run_shell("git checkout main && git pull --ff-only origin main", repo_path, timeout=60)

    slug = re.sub(r"[^a-z0-9]+", "-", instruction.lower())[:24].strip("-") or "task"
    branch = f"agent/{datetime.now().strftime('%Y%m%d-%H%M')}-{slug}"
    code, out = run_shell(f"git checkout -b {branch}", repo_path, timeout=30)
    if code != 0:
        return {"ok": False, "msg": f"Gagal bikin branch `{branch}`:\n{out}"}

    scope_files = ""
    if prefix_scope and "workspaces" in repo_cfg:
        ws_dir = repo_cfg["workspaces"].get(prefix_scope, "")
        shared_dir = repo_cfg["workspaces"].get("shared", "") if include_shared else ""
        scope_files = f" {ws_dir} {shared_dir}".strip()

    aider_env = {
        "OPENAI_API_BASE": os.getenv("ROUTER_API_BASE", "http://127.0.0.1:8000/v1"),
        "OPENAI_API_KEY": os.getenv("ROUTER_API_KEY", ""),
    }
    safe_prompt = instruction.replace('"', '\\"')
    aider_cmd = f'aider --model "{model_name}" --yes --auto-commits --message "{safe_prompt}" {scope_files}'
    code, out = run_shell(aider_cmd, repo_path, timeout=limits["job_timeout_sec"], extra_env=aider_env)
    if code != 0:
        return {"ok": False, "msg": f"Aider gagal:\n{out[-1200:]}"}

    new_deps = detect_new_dependencies(repo_path)
    if new_deps and not skip_dep_check:
        return {
            "ok": False,
            "need_dep_confirm": True,
            "deps": new_deps,
            "branch": branch,
            "msg": f"[{repo_name}] Agen nambah dependency baru: `{', '.join(new_deps)}`. Jalankan `npm install --ignore-scripts`?",
        }
    if new_deps and skip_dep_check:
        ic, iout = run_shell("npm install --ignore-scripts", repo_path, timeout=300)
        if ic != 0:
            return {"ok": False, "msg": f"npm install gagal:\n{iout[-1000:]}"}

    max_retries = limits.get("max_aider_retries", 2)
    for attempt in range(max_retries + 1):
        ok_sec, sec_msg = check_protected_and_limits(
            repo_path, repo_cfg.get("protected", []), limits["max_changed_files"], prefix_scope
        )
        if not ok_sec:
            return {"ok": False, "msg": f"🚫 Ditolak Gate Keamanan:\n{sec_msg}"}

        ok_gate, gate_msg = run_quality_gates(repo_path, repo_cfg, timeout=600)
        if ok_gate:
            break
        if attempt == max_retries:
            return {"ok": False, "msg": f"❌ Gate tetap gagal setelah {max_retries}x retry:\n{gate_msg}"}

        fix_prompt = f"Perbaiki error berikut tanpa mengubah file test atau config gate:\n{gate_msg}".replace('"', '\\"')
        run_shell(
            f'aider --model "{model_name}" --yes --auto-commits --message "{fix_prompt}" {scope_files}',
            repo_path,
            timeout=600,
            extra_env=aider_env,
        )

    staging_env = repo_cfg.get("staging_env", "staging")
    cf_env = {"CLOUDFLARE_API_TOKEN": os.getenv("CLOUDFLARE_API_TOKEN_STAGING", "")}
    _, cf_out = run_shell(f"npx wrangler versions upload --env {staging_env}", wrangler_path, timeout=300, extra_env=cf_env)
    _, push_out = run_shell(f"git push -u origin {branch}", repo_path, timeout=120)
    _, stat_out = run_shell("git diff --stat main...HEAD", repo_path, timeout=30)

    return {
        "ok": True,
        "branch": branch,
        "msg": (
            f"✅ [{repo_name}] Selesai di `{branch}`\n\n"
            f"📄 Diff:\n{stat_out[-800:]}\n\n"
            f"🧪 Staging Preview:\n{cf_out[-600:]}\n\n"
            f"📦 Git Push: {push_out[-200:]}"
        ),
    }


def op_merge(repo_name: str, repo_cfg: dict, os_name: str) -> tuple[bool, str]:
    repo_path = resolve_repo_path(repo_cfg, os_name)
    _, branch = run_shell("git rev-parse --abbrev-ref HEAD", repo_path, timeout=20)
    if not branch.startswith("agent/"):
        return False, f"Branch aktif `{branch}` bukan branch `agent/*`."

    code, out = run_shell(
        f"git checkout main && git pull --ff-only origin main && git merge --no-ff {branch}",
        repo_path,
        timeout=60,
    )
    if code != 0:
        return False, f"Merge konflik/gagal:\n{out[-1000:]}"

    ok_gate, gate_msg = run_quality_gates(repo_path, repo_cfg, timeout=600)
    if not ok_gate:
        run_shell("git reset --hard origin/main", repo_path, timeout=30)
        return False, f"❌ Gate ulang di `main` gagal, merge dibatalkan:\n{gate_msg}"

    pcode, pout = run_shell("git push origin main", repo_path, timeout=120)
    if pcode != 0:
        return False, f"Push `main` gagal:\n{pout[-800:]}"
    return True, f"✅ [{repo_name}] `{branch}` merged ke `main` & gate ulang lolos."


def op_deploy(repo_name: str, repo_cfg: dict, os_name: str) -> tuple[bool, str]:
    repo_path = resolve_repo_path(repo_cfg, os_name)
    wrangler_path = resolve_wrangler_path(repo_cfg, os_name)
    _, branch = run_shell("git rev-parse --abbrev-ref HEAD", repo_path, timeout=20)
    if branch != "main":
        return False, f"🚫 `/deploy` ditolak: posisi di `{branch}`, wajib dari `main`."

    cf_env = {"CLOUDFLARE_API_TOKEN": os.getenv("CLOUDFLARE_API_TOKEN_PROD", "")}
    code, out = run_shell("npx wrangler deploy --keep-vars", wrangler_path, timeout=300, extra_env=cf_env)
    return code == 0, f"🚀 [{repo_name}] Deploy Worker:\n{out[-1200:]}"


def get_latest_migration_sql(repo_cfg: dict, os_name: str) -> tuple[str | None, str]:
    wrangler_path = resolve_wrangler_path(repo_cfg, os_name)
    mig_dir = wrangler_path / "migrations"
    if not mig_dir.exists():
        return None, "Folder `migrations/` nggak ada."
    files = sorted(mig_dir.glob("*.sql"))
    if not files:
        return None, "Belum ada file migrasi `.sql`."
    latest = files[-1]
    return latest.name, latest.read_text(encoding="utf-8")[:2500]


def op_migrate(repo_name: str, repo_cfg: dict, os_name: str) -> tuple[bool, str]:
    repo_path = resolve_repo_path(repo_cfg, os_name)
    wrangler_path = resolve_wrangler_path(repo_cfg, os_name)
    _, branch = run_shell("git rev-parse --abbrev-ref HEAD", repo_path, timeout=20)
    if branch != "main":
        return False, "Migrasi wajib dijalankan dari `main`."

    db_staging = repo_cfg["d1_staging"]
    db_prod = repo_cfg["d1_prod"]
    cf_stg = {"CLOUDFLARE_API_TOKEN": os.getenv("CLOUDFLARE_API_TOKEN_STAGING", "")}
    cf_prd = {"CLOUDFLARE_API_TOKEN": os.getenv("CLOUDFLARE_API_TOKEN_PROD", "")}

    c1, o1 = run_shell(f"npx wrangler d1 migrations apply {db_staging} --remote", wrangler_path, timeout=180, extra_env=cf_stg)
    if c1 != 0:
        return False, f"❌ Migrasi staging gagal:\n{o1[-1000:]}"

    _, tt_out = run_shell(f"npx wrangler d1 time-travel info {db_prod}", wrangler_path, timeout=60, extra_env=cf_prd)

    backup_dir = Path(os.path.expanduser(os.getenv("BACKUP_REPO_DIR", "~/dev/db-backups-private")))
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    raw_sql = backup_dir / f"{db_prod}-{ts}.sql"
    enc_sql = backup_dir / f"{db_prod}-{ts}.sql.age"
    age_pub = os.getenv("AGE_PUBLIC_KEY", "")

    run_shell(f'npx wrangler d1 export {db_prod} --remote --output="{raw_sql}"', wrangler_path, timeout=300, extra_env=cf_prd)
    if raw_sql.exists() and age_pub:
        run_shell(f'age -r "{age_pub}" -o "{enc_sql}" "{raw_sql}"', backup_dir, timeout=120)
        raw_sql.unlink(missing_ok=True)
        run_shell(f'git add "{enc_sql.name}" && git commit -m "backup: {db_prod} {ts}" && git push', backup_dir, timeout=120)

    c2, o2 = run_shell(f"npx wrangler d1 migrations apply {db_prod} --remote", wrangler_path, timeout=180, extra_env=cf_prd)
    return c2 == 0, f"🗄️ [{repo_name}] Migrasi D1:\n{o2[-900:]}\n\n⏱️ Time Travel:\n{tt_out[-400:]}"


def op_release(repo_name: str, repo_cfg: dict, os_name: str) -> tuple[bool, str]:
    repo_path = resolve_repo_path(repo_cfg, os_name)
    wrangler_path = resolve_wrangler_path(repo_cfg, os_name)
    _, branch = run_shell("git rev-parse --abbrev-ref HEAD", repo_path, timeout=20)
    if branch != "main":
        return False, "🚫 `/release` wajib dijalankan dari `main`."

    ok_gate, gate_msg = run_quality_gates(repo_path, repo_cfg, timeout=600)
    if not ok_gate:
        return False, f"❌ Gate gagal:\n{gate_msg}"

    ok_mig, mig_msg = op_migrate(repo_name, repo_cfg, os_name)
    if not ok_mig:
        return False, mig_msg

    hook_env = repo_cfg.get("render_hook_env", "")
    hook_url = os.getenv(hook_env, "") if hook_env else ""
    if hook_url:
        try:
            urllib.request.urlopen(urllib.request.Request(hook_url, method="POST"), timeout=20)
            render_health = repo_cfg.get("render_health_url", "")
            if render_health:
                healthy = False
                for _ in range(18):
                    time.sleep(10)
                    try:
                        with urllib.request.urlopen(render_health, timeout=10) as r:
                            if r.status == 200:
                                healthy = True
                                break
                    except Exception:
                        continue
                if not healthy:
                    return False, "❌ Render deploy timeout / belum sehat setelah 3 menit."
        except Exception as e:
            return False, f"❌ Gagal memicu Render hook: {redact_secrets(str(e))}"

    ok_dep, dep_msg = op_deploy(repo_name, repo_cfg, os_name)
    if not ok_dep:
        return False, dep_msg

    health_url = repo_cfg.get("health_url", "")
    if health_url:
        try:
            with urllib.request.urlopen(health_url, timeout=15) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
        except Exception as e:
            cf_env = {"CLOUDFLARE_API_TOKEN": os.getenv("CLOUDFLARE_API_TOKEN_PROD", "")}
            run_shell("npx wrangler rollback", wrangler_path, timeout=180, extra_env=cf_env)
            return False, f"🚨 Smoke test gagal ({e})! Worker otomatis di-rollback."

    return True, f"🎉 [{repo_name}] Release penuh selesai & smoke test lolos!\n{dep_msg[-500:]}"


def op_rollback(repo_name: str, repo_cfg: dict, os_name: str) -> tuple[bool, str]:
    wrangler_path = resolve_wrangler_path(repo_cfg, os_name)
    cf_env = {"CLOUDFLARE_API_TOKEN": os.getenv("CLOUDFLARE_API_TOKEN_PROD", "")}
    code, out = run_shell("npx wrangler rollback", wrangler_path, timeout=180, extra_env=cf_env)
    return code == 0, f"⏪ [{repo_name}] Rollback Worker:\n{out[-1000:]}"


def op_health(repo_name: str, repo_cfg: dict, os_name: str) -> str:
    wrangler_path = resolve_wrangler_path(repo_cfg, os_name)
    health_url = repo_cfg.get("health_url", "")
    api_status = "N/A"
    if health_url:
        try:
            with urllib.request.urlopen(health_url, timeout=15) as resp:
                api_status = f"HTTP {resp.status} — {resp.read().decode('utf-8')[:400]}"
        except Exception as e:
            api_status = f"ERROR: {e}"

    db_prod = repo_cfg.get("d1_prod", "")
    cf_env = {"CLOUDFLARE_API_TOKEN": os.getenv("CLOUDFLARE_API_TOKEN_PROD", "")}
    sql = "SELECT id, error_code, endpoint, created_at FROM client_errors ORDER BY id DESC LIMIT 5"
    _, d1_out = run_shell(
        f'npx wrangler d1 execute {db_prod} --remote --command="{sql}"',
        wrangler_path,
        timeout=60,
        extra_env=cf_env,
    )
    return f"🩺 Health [{repo_name}]:\n{api_status}\n\n📋 5 Client Errors Terbaru:\n{d1_out[-1200:]}"
