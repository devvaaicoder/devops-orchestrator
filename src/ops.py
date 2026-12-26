import shlex
import shutil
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
    on_log=None,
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

    hermes_bin = os.getenv("HERMES_BIN") or shutil.which("hermes") or str(Path.home() / ".local/bin/hermes")
    hermes_env = {
        "OPENAI_API_BASE": os.getenv("ROUTER_API_BASE", "http://100.94.17.50:20128/v1"),
        "OPENAI_API_KEY": os.getenv("ROUTER_API_KEY", ""),
        "HERMES_ACCEPT_HOOKS": "1",
    }
    scope_note = f"\nBatasi perubahan hanya pada: {scope_files}." if scope_files else ""
    lock_note = ""
    if repo_cfg.get("protected") or repo_cfg.get("protected_code_patterns"):
        locked_files = ", ".join(repo_cfg.get("protected", []))
        lock_note = (
            f"\nATURAN KUNCI KRITIS: Dilarang keras mengubah file terkunci ({locked_files}) "
            f"atau kode Auth/Session/Elixir login API."
        )
    full_prompt = f"{instruction}{scope_note}{lock_note}"
    hermes_cmd = f'{shlex.quote(hermes_bin)} -m {shlex.quote(model_name)} --accept-hooks -z {shlex.quote(full_prompt)}'
    code, out = run_shell_stream(hermes_cmd, repo_path, timeout=limits["job_timeout_sec"], extra_env=hermes_env, on_log=on_log)
    if code != 0:
        return {"ok": False, "msg": f"Hermes gagal:\n{out[-1200:]}"}
    run_shell('git add -A && (git diff --cached --quiet || git commit -m "chore(agent): hermes changes")', repo_path, timeout=30)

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
            repo_path,
            repo_cfg.get("protected", []),
            limits["max_changed_files"],
            prefix_scope,
            protected_code_patterns=repo_cfg.get("protected_code_patterns"),
        )
        if not ok_sec:
            return {"ok": False, "msg": f"🚫 Ditolak Gate Keamanan:\n{sec_msg}"}

        ok_gate, gate_msg = run_quality_gates(repo_path, repo_cfg, timeout=600)
        if ok_gate:
            break
        if attempt == max_retries:
            return {"ok": False, "msg": f"❌ Gate tetap gagal setelah {max_retries}x retry:\n{gate_msg}"}

        fix_prompt = f"Perbaiki error berikut tanpa mengubah file test atau config gate:{scope_note}\n{gate_msg}"
        run_shell(
            f'{shlex.quote(hermes_bin)} -m {shlex.quote(model_name)} --accept-hooks -z {shlex.quote(fix_prompt)}',
            repo_path,
            timeout=600,
            extra_env=hermes_env,
        )
        run_shell('git add -A && (git diff --cached --quiet || git commit -m "fix(agent): hermes gate retry")', repo_path, timeout=30)

    staging_env = (repo_cfg.get("staging_env") or "").strip()
    if staging_env:
        cf_env = {"CLOUDFLARE_API_TOKEN": os.getenv("CLOUDFLARE_API_TOKEN_STAGING", "")}
        _, cf_out = run_shell(f"npx wrangler versions upload --env {staging_env}", wrangler_path, timeout=300, extra_env=cf_env)
    else:
        cf_out = "(staging env dilewati — tidak dikonfigurasi)"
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
    hook_env = repo_cfg.get("render_hook_env", "")
    hook_url = os.getenv(hook_env, "") if hook_env else ""
    if hook_env and not hook_url:
        return False, f"❌ Render deploy hook `{hook_env}` belum dikonfigurasi. Migrasi dan deploy tidak dijalankan."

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
            req = urllib.request.Request(health_url, headers={"User-Agent": "clubsnight-healthcheck/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                api_status = f"HTTP {resp.status} — {resp.read().decode('utf-8')[:400]}"
        except Exception as e:
            api_status = f"ERROR: {e}"

    db_prod = repo_cfg.get("d1_prod", "")
    cf_env = {"CLOUDFLARE_API_TOKEN": os.getenv("CLOUDFLARE_API_TOKEN_PROD", "")}
    sql = "SELECT id, ts, error_code, scope, endpoint, http_status, substr(message, 1, 100) AS msg FROM client_errors ORDER BY ts DESC LIMIT 5"
    _, d1_out = run_shell(
        f'npx wrangler d1 execute {db_prod} --remote --command="{sql}"',
        wrangler_path,
        timeout=60,
        extra_env=cf_env,
    )
    return f"🩺 Health [{repo_name}]:\n{api_status}\n\n📋 5 Client Errors Terbaru:\n{d1_out[-1200:]}"


# === MULTI-REPO, STREAMING & GIT OPS ===
import subprocess as _sp
import time as _time

DEV_ROOT = Path.home() / "dev"
EXCLUDE_DIRS = {"tools", "devops-orchestrator"}

def discover_repos(cfg: dict, os_name: str) -> dict:
    repos = dict(cfg.get("repos", {}))
    if DEV_ROOT.exists():
        for d in sorted(DEV_ROOT.iterdir()):
            if d.is_dir() and d.name not in EXCLUDE_DIRS and d.name not in repos:
                if (d / ".git").exists():
                    repos[d.name] = {
                        "mode": "full",
                        "path": {"linux": str(d), "windows": str(d)},
                        "wrangler_dir": ".",
                        "gate": [],
                        "protected": [".github/**"],
                        "dynamic": True,
                    }
    return repos

def get_repo_cfg(repo_name: str, cfg: dict, os_name: str) -> dict | None:
    return discover_repos(cfg, os_name).get(repo_name)

def run_shell_stream(cmd: str, cwd: Path, timeout: int = 1200, extra_env: dict | None = None, on_log=None) -> tuple[int, str]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    proc = _sp.Popen(
        cmd,
        cwd=str(cwd),
        shell=True,
        stdout=_sp.PIPE,
        stderr=_sp.STDOUT,
        text=True,
        bufsize=1,
        env=env,
    )
    lines = []
    last_emit = 0.0
    start = _time.time()
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.append(line)
            now = _time.time()
            if on_log and (now - last_emit >= 2.5):
                on_log("".join(lines[-40:]))
                last_emit = now
            if now - start > timeout:
                proc.kill()
                lines.append("\n[TIMEOUT]\n")
                break
        proc.wait(timeout=10)
    except Exception as e:
        proc.kill()
        lines.append(f"\n[STREAM ERROR: {e}]\n")
    full = "".join(lines)
    if on_log:
        on_log(full[-3000:])
    return proc.returncode or 0, full

def op_newrepo(repo_name: str, desc: str, os_name: str, on_log=None) -> tuple[bool, str]:
    safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", repo_name).strip("-")
    if not safe_name:
        return False, "Nama repo tidak valid."
    target = DEV_ROOT / safe_name
    if target.exists():
        return False, f"Folder `{target}` sudah ada."
    target.mkdir(parents=True, exist_ok=True)
    (target / "README.md").write_text(f"# {safe_name}\n\n{desc or 'Website project scaffolded by JAMAL.'}\n", encoding="utf-8")
    (target / "index.html").write_text(
        f"""<!doctype html>
<html lang="id">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{safe_name}</title></head>
<body style="margin:0;background:#0b0d12;color:#f2efe9;font-family:sans-serif;display:grid;place-items:center;min-height:100vh">
  <main style="text-align:center"><h1>{safe_name}</h1><p>{desc or 'Ready for Hermes build.'}</p></main>
</body>
</html>
""",
        encoding="utf-8",
    )
    cmds = [
        "git init -b main",
        "git add -A",
        'git commit -m "chore: initial website scaffold by JAMAL"',
    ]
    out_all = []
    for c in cmds:
        code, out = run_shell_stream(c, target, timeout=60, on_log=on_log)
        out_all.append(out)
        if code != 0:
            return False, f"Gagal di `{c}`:\n{out[-800:]}"
    gh_msg = "Repo lokal siap (gh CLI tidak ditemukan, skip remote)."
    if shutil.which("gh"):
        code, out = run_shell_stream(f"gh repo create {shlex.quote(safe_name)} --private --source=. --remote=origin --push", target, timeout=90, on_log=on_log)
        gh_msg = f"GitHub remote dibuat & dipush!" if code == 0 else f"Lokal OK, tapi `gh repo create` gagal: {out[-300:]}"
    return True, f"✅ Repo baru `{safe_name}` berhasil dibuat di `{target}`.\n{gh_msg}\nGunakan `/use {safe_name}` untuk mulai coding."

def op_commit(repo_name: str, repo_cfg: dict, os_name: str, message: str) -> tuple[bool, str]:
    rp = resolve_repo_path(repo_cfg, os_name)
    msg = message.strip() or "chore: update via JAMAL"
    code, out = run_shell(f'git add -A && (git diff --cached --quiet && echo "NOTHING_TO_COMMIT" || git commit -m {shlex.quote(msg)})', rp, timeout=60)
    if code != 0:
        return False, f"❌ Commit gagal di `{repo_name}`:\n{out[-800:]}"
    return True, f"✅ Commit sukses di `{repo_name}`:\n```\n{out[-600:]}\n```"

def op_push(repo_name: str, repo_cfg: dict, os_name: str) -> tuple[bool, str]:
    rp = resolve_repo_path(repo_cfg, os_name)
    code, out = run_shell("git push -u origin HEAD", rp, timeout=120)
    if code != 0:
        return False, f"❌ Push gagal di `{repo_name}`:\n{out[-800:]}"
    return True, f"🚀 Push sukses di `{repo_name}`:\n```\n{out[-600:]}\n```"


# === SAKA & LUICY TEAM AGENTS ===
import fnmatch as _fnmatch
import yaml as _yaml

LUICY_ALLOWED_PATTERNS = [
    "sitemap*.xml", "*/sitemap*.xml", "*/*/sitemap*.xml",
    "robots.txt", "*/robots.txt", "*/*/robots.txt",
    "llms.txt", "*/llms.txt", "*/*/llms.txt",
    "artikel.html",
    "*.md", "content/*", "content/**/*",
    "articles/*", "articles/**/*",
    "blog/*", "blog/**/*",
    "public/*.xml", "public/*.txt",
    "apps/web/public/*.xml", "apps/web/public/*.txt",
]

def _is_luicy_allowed(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    return any(_fnmatch.fnmatch(norm, pat) for pat in LUICY_ALLOWED_PATTERNS)

def _load_agent_prompt(agent_dir: str, fallback: str) -> str:
    cfg_file = Path.home() / "dev" / agent_dir / "config.yaml"
    if cfg_file.exists():
        try:
            data = _yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
            return data.get("agent", {}).get("system_prompt", fallback)
        except Exception:
            pass
    return fallback

def _load_luicy_plugin_context() -> str:
    pdir = Path.home() / "dev/agent-luicy/plugins/claude-seo"
    if not pdir.exists():
        return ""
    snippets = []
    for f in sorted(pdir.rglob("*.md"))[:4]:
        try:
            snippets.append(f"[{f.name}]\n" + f.read_text(encoding="utf-8")[:1200])
        except Exception:
            pass
    return "\n\n".join(snippets)

def op_saka_task(repo_name: str, repo_cfg: dict, os_name: str, instruction: str, limits: dict, model_name: str, on_log=None) -> tuple[bool, str]:
    rp = resolve_repo_path(repo_cfg, os_name)
    if not rp.exists():
        return False, f"Folder repo tidak ditemukan: {rp}"
    sys_prompt = _load_agent_prompt("agent-saka", "Kamu adalah SAKA, Backend Architecture Specialist.")
    hermes_bin = os.getenv("HERMES_BIN") or shutil.which("hermes") or str(Path.home() / ".local/bin/hermes")
    hermes_env = {
        "OPENAI_API_BASE": os.getenv("ROUTER_API_BASE", "http://100.94.17.50:20128/v1"),
        "OPENAI_API_KEY": os.getenv("ROUTER_API_KEY", ""),
        "HERMES_ACCEPT_HOOKS": "1",
    }
    locked = ", ".join(repo_cfg.get("protected", []))
    lock_note = f"\nATURAN KUNCI KRITIS: Dilarang menyentuh file terkunci ({locked}) atau kode Auth/Session/Elixir." if locked else ""
    full_prompt = f"{sys_prompt}{lock_note}\n\nRepo target: {repo_name} ({rp})\nTugas:\n{instruction}"
    cmd = f"{shlex.quote(hermes_bin)} -m {shlex.quote(model_name)} --accept-hooks -z {shlex.quote(full_prompt)}"
    code, out = run_shell_stream(cmd, rp, timeout=limits.get("job_timeout_sec", 600), extra_env=hermes_env, on_log=on_log)
    ok_sec, sec_msg = check_protected_and_limits(
        rp,
        repo_cfg.get("protected", []),
        limits.get("max_changed_files", 25),
        protected_code_patterns=repo_cfg.get("protected_code_patterns"),
    )
    if not ok_sec:
        run_shell("git checkout -- .", rp, timeout=30)
        return False, f"🛡️ SAKA diblokir Gate Keamanan (perubahan di-revert):\n{sec_msg}"
    if code != 0:
        return False, f"❌ SAKA gagal di `{repo_name}`:\n```\n{out[-1000:]}\n```"
    return True, f"✅ **SAKA selesai** di `{repo_name}`:\n```\n{out[-1200:]}\n```"


def op_dewa_qc(repo_name: str, repo_cfg: dict, os_name: str, limits: dict, model_name: str, context_summary: str = "") -> tuple[bool, str]:
    """Run DEWA (QC Security & Layout Head Director) read-only audit on current branch diff."""
    rp = resolve_repo_path(repo_cfg, os_name)
    if not rp.exists():
        return False, f"Folder repo tidak ditemukan: {rp}"
    _, diff_text = run_shell("git diff main...HEAD", rp, timeout=30)
    if not diff_text.strip():
        _, diff_text = run_shell("git diff", rp, timeout=30)
    if not diff_text.strip():
        return True, "QC_VERDICT: PASS (tidak ada diff kode)"

    sys_prompt = _load_agent_prompt("agent-dewa", "Kamu adalah DEWA, Head Director QC (Security & Layout).")
    hermes_bin = os.getenv("HERMES_BIN") or shutil.which("hermes") or str(Path.home() / ".local/bin/hermes")
    hermes_env = {
        "OPENAI_API_BASE": os.getenv("ROUTER_API_BASE", "http://100.94.17.50:20128/v1"),
        "OPENAI_API_KEY": os.getenv("ROUTER_API_KEY", ""),
        "HERMES_ACCEPT_HOOKS": "1",
    }
    audit_prompt = (
        f"{sys_prompt}\n\n"
        f"MODE: READ-ONLY QC AUDIT (DILARANG mengedit file apapun).\n"
        f"Repo: {repo_name}\n"
        f"Konteks: {context_summary or 'Pre-deploy self-heal audit'}\n\n"
        f"Periksa diff berikut terhadap: XSS, auth/session bypass, kebocoran secret, regresi layout/responsive, dan bug fatal.\n"
        f"Akhiri jawaban WAJIB dengan tepat satu baris: `QC_VERDICT: PASS` atau `QC_VERDICT: FAIL - <alasan singkat>`.\n\n"
        f"```diff\n{diff_text[:12000]}\n```"
    )
    cmd = f"{shlex.quote(hermes_bin)} -m {shlex.quote(model_name)} --accept-hooks -z {shlex.quote(audit_prompt)}"
    code, out = run_shell(cmd, rp, timeout=min(limits.get("job_timeout_sec", 300), 300), extra_env=hermes_env)
    passed = (code == 0) and bool(re.search(r"QC_VERDICT:\s*PASS\b", out, re.IGNORECASE))
    return passed, out[-1200:]

def op_luicy_task(repo_name: str, repo_cfg: dict, all_repos: dict, os_name: str, instruction: str, limits: dict, model_name: str, on_log=None) -> tuple[bool, str]:
    rp = resolve_repo_path(repo_cfg, os_name)
    if not rp.exists():
        return False, f"Folder repo tidak ditemukan: {rp}"
    sys_prompt = _load_agent_prompt("agent-luicy", "Kamu adalah LUICY, SEO & Content Specialist.")
    plugin_ctx = _load_luicy_plugin_context()
    repo_list_str = ", ".join(all_repos.keys())

    hermes_bin = os.getenv("HERMES_BIN") or shutil.which("hermes") or str(Path.home() / ".local/bin/hermes")
    hermes_env = {
        "OPENAI_API_BASE": os.getenv("ROUTER_API_BASE", "http://100.94.17.50:20128/v1"),
        "OPENAI_API_KEY": os.getenv("ROUTER_API_KEY", ""),
        "HERMES_ACCEPT_HOOKS": "1",
    }
    full_prompt = (
        f"{sys_prompt}\n\n"
        f"Plugin aktif: claude-seo@agricdaniel-claude-seo\n{plugin_ctx}\n\n"
        f"Daftar semua repo tersedia di workspace: {repo_list_str}\n"
        f"Repo target saat ini: {repo_name} ({rp})\n"
        f"INGAT: Jangan sentuh file kode core! Hanya buat/edit sitemap, robots.txt, llms.txt, atau artikel/konten SEO.\n\n"
        f"Tugas:\n{instruction}"
    )
    cmd = f"{shlex.quote(hermes_bin)} -m {shlex.quote(model_name)} --accept-hooks -z {shlex.quote(full_prompt)}"
    code, out = run_shell_stream(cmd, rp, timeout=limits.get("job_timeout_sec", 600), extra_env=hermes_env, on_log=on_log)

    # STRICT CORE GUARD: cek git status, revert/hapus file di luar allowlist
    _, st_out = run_shell("git status --porcelain", rp, timeout=30)
    allowed_files, blocked_files = [], []
    for line in st_out.splitlines():
        if len(line) < 4:
            continue
        status_code = line[:2]
        fpath = line[3:].strip().strip('"')
        if " -> " in fpath:
            fpath = fpath.split(" -> ")[-1].strip()
        if _is_luicy_allowed(fpath):
            allowed_files.append(fpath)
        else:
            blocked_files.append(fpath)
            if "?" in status_code:
                try:
                    (rp / fpath).unlink(missing_ok=True)
                except Exception:
                    pass
            else:
                run_shell(f"git checkout -- {shlex.quote(fpath)}", rp, timeout=20)

    # Bangun Preview untuk Telegram (GSC tetap manual)
    preview_parts = [f"✨ **LUICY SEO Preview — Repo `{repo_name}`**"]
    if blocked_files:
        preview_parts.append(f"🛡️ **Core Guard Aktif (di-revert otomatis):** `{'`, `'.join(blocked_files)}`")
    if not allowed_files:
        preview_parts.append("ℹ️ Tidak ada file SEO/konten baru yang dibuat atau diubah.")
    else:
        preview_parts.append(f"📄 **File dibuat/diubah ({len(allowed_files)}):**")
        for f in allowed_files[:5]:
            fp = rp / f
            snippet = ""
            if fp.exists() and fp.is_file():
                try:
                    snippet = fp.read_text(encoding="utf-8", errors="ignore")[:500].strip()
                except Exception:
                    snippet = "(binary/unreadable)"
            preview_parts.append(f"• `{f}`\n```\n{snippet}\n```")
    preview_parts.append("📌 _GSC tetap manual. Jika preview sudah oke, jalankan `/commit` & `/push`._")
    return (code == 0), "\n".join(preview_parts)
