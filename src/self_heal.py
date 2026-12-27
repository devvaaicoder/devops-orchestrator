import hashlib
import json
import os
import re
import shlex
import shutil
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from desk_emitter import emit_desk
from gate import (
    check_protected_and_limits,
    get_changed_files,
    run_quality_gates,
    run_shell,
)
from ops import (
    _is_luicy_allowed,
    _load_agent_prompt,
    op_dewa_qc,
    resolve_repo_path,
    resolve_wrangler_path,
)

ISO_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z?$")

LOCKED_AUTH_ENDPOINTS = (
    "/api/auth",
    "/api/verify-auth",
    "/api/session/",
    "/api/talent/login",
    "/api/dev/test-session",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def error_signature(err: dict) -> str:
    msg = re.sub(r"\b[0-9a-f]{6,}\b|\b\d+\b", "#", str(err.get("message") or "").lower())
    raw = "|".join([
        str(err.get("error_code") or ""),
        str(err.get("page") or ""),
        str(err.get("endpoint") or ""),
        msg[:120],
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def classify_error(err: dict) -> tuple[str, str]:
    """Return (category, owner_agent): locked_auth | seo | backend | frontend."""
    page = str(err.get("page") or "").lower()
    endpoint = str(err.get("endpoint") or "").lower()
    code = str(err.get("error_code") or "").upper()
    msg = str(err.get("message") or "").lower()
    http_status = int(err.get("http_status") or 0)

    if (
        "login.html" in page
        or any(endpoint.startswith(p) for p in LOCKED_AUTH_ENDPOINTS)
        or any(k in code for k in ("AUTH", "SESSION", "LOGIN"))
        or any(k in msg for k in ("elixir", "worker_assertion", "session token", "auth_lockout"))
    ):
        return "locked_auth", "saka"

    if (
        "artikel" in page
        or "sitemap" in page
        or "robots.txt" in page
        or "SEO" in code
    ):
        return "seo", "luicy"

    if (
        endpoint.startswith("/api/")
        or http_status >= 500
        or any(k in code for k in ("API", "D1", "WORKER", "BACKEND", "R2", "SERVER"))
    ):
        return "backend", "saka"

    return "frontend", "jamal"


def fetch_new_errors(repo_cfg: dict, os_name: str, since_ts: str) -> tuple[bool, list[dict], str]:
    db_prod = repo_cfg.get("d1_prod", "")
    if not db_prod:
        return False, [], "d1_prod belum dikonfigurasi"

    safe_ts = since_ts if ISO_TS_RE.match(since_ts or "") else "1970-01-01T00:00:00.000Z"
    sql = (
        "SELECT id, ts, page, message, line, error_code, request_id, scope, action, endpoint, http_status "
        f"FROM client_errors WHERE ts > '{safe_ts}' ORDER BY ts ASC LIMIT 20"
    )
    wrangler_path = resolve_wrangler_path(repo_cfg, os_name)
    cf_env = {"CLOUDFLARE_API_TOKEN": os.getenv("CLOUDFLARE_API_TOKEN_PROD", "")}
    code, out = run_shell(
        f'npx wrangler d1 execute {shlex.quote(db_prod)} --remote --json --command="{sql}"',
        wrangler_path,
        timeout=60,
        extra_env=cf_env,
    )
    if code != 0:
        return False, [], out[-400:]

    try:
        start = out.find("[")
        if start == -1:
            return False, [], out[-400:]
        parsed = json.loads(out[start:])
        rows = parsed[0].get("results", []) if isinstance(parsed, list) and parsed else []
        return True, rows, "OK"
    except Exception as e:
        return False, [], f"JSON parse error: {e}"


def check_endpoints_health(repo_cfg: dict) -> list[str]:
    alerts = []
    for label, key in (("Worker", "health_url"), ("Render Elixir", "render_health_url")):
        url = repo_cfg.get(key, "")
        if not url:
            continue
        last_err = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "clubsnight-healthcheck/1.0"})
                with urllib.request.urlopen(req, timeout=18) as r:
                    if r.status == 200:
                        last_err = None
                        break
                    last_err = f"HTTP {r.status}"
            except Exception as e:
                last_err = str(e)
            if attempt < 2:
                time.sleep(4)
        if last_err:
            # Local DNS failure (laptop sleep/wake or hotspot reconnect), not server outage
            if any(k in last_err for k in ("Errno -2", "Errno -3", "Name or service not known", "Temporary failure in name resolution")):
                continue
            alerts.append(f"{label} ({url}) UNREACHABLE: {last_err}")
    return alerts


def _run_hermes_specialist(
    agent_id: str,
    repo_name: str,
    repo_path: Path,
    repo_cfg: dict,
    model_name: str,
    prompt: str,
    timeout: int = 600,
) -> tuple[bool, str]:
    agent_dir = {"saka": "agent-saka", "dewa": "agent-dewa", "luicy": "agent-luicy"}.get(agent_id, "")
    sys_prompt = _load_agent_prompt(agent_dir, f"Kamu adalah {agent_id.upper()}, Senior Engineer.") if agent_dir else (
        "Kamu adalah JAMAL, Fullstack Senior Engineer."
    )
    locked = ", ".join(repo_cfg.get("protected", []))
    full_prompt = (
        f"{sys_prompt}\n\n"
        f"REPO: {repo_name} ({repo_path})\n"
        f"ATURAN KUNCI KRITIS: DILARANG keras mengubah file terkunci ({locked}) atau kode Auth/Session/Elixir.\n"
        f"Buat perbaikan minimal, bersih, dan langsung ke akar masalah.\n\n"
        f"{prompt}"
    )
    hermes_bin = os.getenv("HERMES_BIN") or shutil.which("hermes") or str(Path.home() / ".local/bin/hermes")
    hermes_env = {
        "OPENAI_API_BASE": os.getenv("ROUTER_API_BASE", "http://100.94.17.50:20128/v1"),
        "OPENAI_API_KEY": os.getenv("ROUTER_API_KEY", ""),
        "HERMES_ACCEPT_HOOKS": "1",
    }
    cmd = f"{shlex.quote(hermes_bin)} -m {shlex.quote(model_name)} --accept-hooks -z {shlex.quote(full_prompt)}"
    code, out = run_shell(cmd, repo_path, timeout=timeout, extra_env=hermes_env)
    return code == 0, out[-1500:]


def _revert_disallowed_luicy(repo_path: Path) -> list[str]:
    _, st_out = run_shell("git status --porcelain", repo_path, timeout=30)
    blocked = []
    for line in st_out.splitlines():
        if len(line) < 4:
            continue
        code, fpath = line[:2], line[3:].strip().strip('"')
        if " -> " in fpath:
            fpath = fpath.split(" -> ")[-1].strip()
        if not _is_luicy_allowed(fpath):
            blocked.append(fpath)
            if "?" in code:
                (repo_path / fpath).unlink(missing_ok=True)
            else:
                run_shell(f"git checkout -- {shlex.quote(fpath)}", repo_path, timeout=20)
    return blocked


def self_heal_auto_deploy_allowed(repo_cfg: dict, requested: bool = False) -> bool:
    """Check the current explicit opt-in as well as the approved request."""
    return requested is True and (repo_cfg.get("self_heal") or {}).get("auto_deploy") is True


def heal_error_group(
    repo_name: str,
    repo_cfg: dict,
    limits: dict,
    os_name: str,
    model_name: str,
    category: str,
    owner_agent: str,
    errors: list[dict],
    auto_deploy: bool,
    send_tg_fn,
) -> tuple[bool, str]:
    sample = errors[-1]
    err_summary = (
        f"code={sample.get('error_code')} | count={len(errors)} | scope={sample.get('scope')} | "
        f"page={sample.get('page')} | endpoint={sample.get('endpoint')} | http={sample.get('http_status')} | "
        f"action={sample.get('action')} | line={sample.get('line')}\n"
        f"message={sample.get('message')}"
    )

    if category == "locked_auth":
        send_tg_fn(
            f"🔒 **Self-Heal Dilewati (Auth/Session Terkunci)** [{repo_name}]\n"
            f"Error masuk kategori kritis Auth/Session/Elixir — agen dilarang auto-edit.\n\n"
            f"```\n{err_summary}\n```\n"
            f"📌 Silakan tangani manual atau jalankan audit read-only lewat `/saka` / `/dewa`."
        )
        return False, "locked_auth"

    repo_path = resolve_repo_path(repo_cfg, os_name)
    wrangler_path = resolve_wrangler_path(repo_cfg, os_name)
    if not repo_path.exists():
        return False, f"Repo path tidak ada: {repo_path}"

    _, dirty = run_shell("git status --porcelain", repo_path, timeout=30)
    if dirty.strip():
        send_tg_fn(f"⚠️ **Self-Heal [{repo_name}] ditunda**: working tree kotor.\nError:\n`{err_summary[:400]}`")
        return False, "dirty_worktree"

    emit_desk(agentId="all", status="meeting", project=repo_name, model=model_name, task=f"Self-heal: {sample.get('error_code')}", lastTool="self_heal", log=f"Error baru terdeteksi -> {owner_agent.upper()}")

    run_shell("git checkout main && git pull --ff-only origin main", repo_path, timeout=60)
    slug = re.sub(r"[^a-z0-9]+", "-", str(sample.get("error_code") or "err").lower()).strip("-")[:20] or "err"
    branch = f"agent/heal-{datetime.now().strftime('%Y%m%d-%H%M')}-{slug}"
    bc, bout = run_shell(f"git checkout -b {branch}", repo_path, timeout=30)
    if bc != 0:
        return False, f"Gagal bikin branch {branch}: {bout[:200]}"

    try:
        emit_desk(agentId=owner_agent, status="coding", project=repo_name, model=model_name, task=f"Fix {sample.get('error_code')}", lastTool="hermes", log=f"{owner_agent.upper()} memperbaiki error {category}")
        fix_prompt = (
            f"TUGAS SELF-HEALING ({category.upper()}):\n"
            f"Error telemetry produksi di `{repo_name}`:\n{err_summary}\n\n"
            f"1. Cari akar masalah di codebase.\n"
            f"2. Terapkan fix minimal dan aman.\n"
            f"3. Jangan ubah file/kode Auth, Session, Elixir, atau test yang sudah ada."
        )
        ok_fix, fix_out = _run_hermes_specialist(owner_agent, repo_name, repo_path, repo_cfg, model_name, fix_prompt, timeout=limits.get("job_timeout_sec", 600))

        if owner_agent == "luicy":
            _revert_disallowed_luicy(repo_path)

        run_shell(f'git add -A && (git diff --cached --quiet || git commit -m "fix(self-heal/{owner_agent}): {slug}")', repo_path, timeout=30)
        changed = get_changed_files(repo_path)
        if not ok_fix or not changed:
            run_shell("git checkout main && git branch -D " + shlex.quote(branch), repo_path, timeout=30)
            send_tg_fn(
                f"⚠️ **Self-Heal [{repo_name}] tidak menghasilkan patch** ({owner_agent.upper()})\n"
                f"Error: `{sample.get('error_code')}` — `{str(sample.get('message'))[:200]}`\n"
                f"Output:\n{fix_out[-600:]}"
            )
            return False, "no_changes"

        # 1. Protected files + Auth/Session diff guard + secret scan
        ok_sec, sec_msg = check_protected_and_limits(
            repo_path,
            repo_cfg.get("protected", []),
            limits.get("max_changed_files", 25),
            protected_code_patterns=repo_cfg.get("protected_code_patterns"),
        )
        if not ok_sec:
            run_shell("git checkout main && git branch -D " + shlex.quote(branch), repo_path, timeout=30)
            send_tg_fn(f"🛡️ **Self-Heal [{repo_name}] diblokir Security Gate** ({owner_agent.upper()}):\n{sec_msg}")
            return False, "security_gate_failed"

        # 2. Quality gates (check, tests, build) with 1 retry
        ok_gate, gate_msg = run_quality_gates(repo_path, repo_cfg, timeout=600)
        if not ok_gate:
            retry_prompt = f"Perbaiki error gate berikut tanpa menyentuh file test atau Auth/Session:\n{gate_msg}"
            _run_hermes_specialist(owner_agent, repo_name, repo_path, repo_cfg, model_name, retry_prompt, timeout=300)
            if owner_agent == "luicy":
                _revert_disallowed_luicy(repo_path)
            run_shell('git add -A && (git diff --cached --quiet || git commit -m "fix(self-heal): gate retry")', repo_path, timeout=30)
            ok_sec2, sec_msg2 = check_protected_and_limits(
                repo_path,
                repo_cfg.get("protected", []),
                limits.get("max_changed_files", 25),
                protected_code_patterns=repo_cfg.get("protected_code_patterns"),
            )
            ok_gate, gate_msg = (False, sec_msg2) if not ok_sec2 else run_quality_gates(repo_path, repo_cfg, timeout=600)

        if not ok_gate:
            run_shell(f"git push -u origin {branch}", repo_path, timeout=90)
            run_shell("git checkout main", repo_path, timeout=30)
            send_tg_fn(
                f"❌ **Self-Heal [{repo_name}] gagal Quality Gate** (`{branch}`)\n"
                f"Owner: {owner_agent.upper()} | Error: `{sample.get('error_code')}`\n{gate_msg[-800:]}"
            )
            return False, "quality_gate_failed"

        # 3. DEWA mandatory QC Security & Layout audit
        emit_desk(agentId="dewa", status="thinking", project=repo_name, model=model_name, task=f"QC audit {branch}", lastTool="dewa_qc", log="DEWA mengaudit security & layout")
        ok_dewa, dewa_out = op_dewa_qc(repo_name, repo_cfg, os_name, limits, model_name, context_summary=err_summary)
        if not ok_dewa:
            run_shell(f"git push -u origin {branch}", repo_path, timeout=90)
            run_shell("git checkout main", repo_path, timeout=30)
            send_tg_fn(
                f"🛑 **Self-Heal [{repo_name}] DITOLAK DEWA QC** (`{branch}`)\n"
                f"Owner: {owner_agent.upper()} | Error: `{sample.get('error_code')}`\n"
                f"Catatan DEWA:\n{dewa_out[-900:]}"
            )
            return False, "dewa_qc_failed"

        # A stale Telegram confirmation must not override the current config.
        if not self_heal_auto_deploy_allowed(repo_cfg, auto_deploy):
            run_shell(f"git push -u origin {branch}", repo_path, timeout=90)
            send_tg_fn(
                f"✅ **Self-Heal siap di `{branch}`** (DEWA QC PASS)\n"
                f"Owner: {owner_agent.upper()} | Files: `{', '.join(changed[:8])}`\n"
                f"Jalankan `/merge` lalu `/deploy`."
            )
            return True, "pushed_branch"

        # 4. Auto-merge to main & push (triggers Cloudflare Pages auto-deploy)
        emit_desk(agentId="jamal", status="deploying", project=repo_name, model=model_name, task=f"Auto-merge & deploy {slug}", lastTool="git_deploy", log="JAMAL merge & deploy fix")
        mc, mout = run_shell(f"git checkout main && git pull --ff-only origin main && git merge --no-ff {branch} -m 'fix(self-heal): {slug}'", repo_path, timeout=60)
        if mc != 0:
            run_shell("git merge --abort; git checkout main", repo_path, timeout=30)
            send_tg_fn(f"❌ **Self-Heal merge konflik** (`{branch}`):\n{mout[-600:]}")
            return False, "merge_failed"

        pc, pout = run_shell("git push origin main", repo_path, timeout=120)
        if pc != 0:
            run_shell("git reset --hard origin/main", repo_path, timeout=30)
            send_tg_fn(f"❌ **Self-Heal push `main` gagal**:\n{pout[-600:]}")
            return False, "push_failed"

        _, commit_sha = run_shell("git rev-parse --short HEAD", repo_path, timeout=15)
        deploy_note = "Pages auto-deploy via `main`"

        # 5. If backend/worker.js changed, deploy Cloudflare Worker + smoke test + auto-rollback
        if any(f.startswith("backend/worker.js") for f in changed):
            emit_desk(agentId="saka", status="deploying", project=repo_name, model=model_name, task="Deploy Worker prod", lastTool="wrangler", log="SAKA deploy Worker + smoke test")
            cf_env = {"CLOUDFLARE_API_TOKEN": os.getenv("CLOUDFLARE_API_TOKEN_PROD", "")}
            dc, dout = run_shell("npx wrangler deploy --keep-vars", wrangler_path, timeout=300, extra_env=cf_env)
            if dc != 0:
                send_tg_fn(f"❌ **Self-Heal Worker deploy gagal** (`{commit_sha}`):\n{dout[-800:]}")
                return False, "worker_deploy_failed"

            health_url = repo_cfg.get("health_url", "")
            if health_url:
                try:
                    req = urllib.request.Request(health_url, headers={"User-Agent": "clubsnight-healthcheck/1.0"})
                    with urllib.request.urlopen(req, timeout=15) as r:
                        if r.status != 200:
                            raise RuntimeError(f"HTTP {r.status}")
                except Exception as e:
                    run_shell("npx wrangler rollback", wrangler_path, timeout=180, extra_env=cf_env)
                    send_tg_fn(f"🚨 **Self-Heal smoke test gagal ({e})** — Worker otomatis di-rollback! Commit: `{commit_sha}`")
                    return False, "smoke_test_rollback"
            deploy_note = "Worker deployed (`wrangler`) + smoke test OK + Pages via `main`"

        send_tg_fn(
            f"🩺 **Self-Heal BERHASIL & LIVE** [{repo_name}]\n"
            f"• Error: `{sample.get('error_code')}` ({len(errors)}x) di `{sample.get('page') or sample.get('endpoint')}`\n"
            f"• Divisi: **{owner_agent.upper()}** (fix) + **DEWA** (QC PASS) + **JAMAL** (deploy)\n"
            f"• Commit: `{commit_sha}` | Files: `{', '.join(changed[:6])}`\n"
            f"• Deploy: {deploy_note}"
        )
        return True, "deployed"
    finally:
        emit_desk(agentId="all", status="idle", project=repo_name, task="Standby monitoring...", lastTool="standby", log=f"Self-heal cycle selesai ({repo_name})")


def run_self_heal_cycle(
    repo_name: str,
    cfg: dict,
    state: dict,
    save_state_fn,
    send_tg_fn,
    job_lock,
    os_name: str,
    manual: bool = False,
    request_confirm_fn=None,
) -> str:
    repo_cfg = cfg.get("repos", {}).get(repo_name)
    if not repo_cfg:
        return f"Repo `{repo_name}` tidak ada di config."
    sh_cfg = repo_cfg.get("self_heal") or {}
    if not sh_cfg.get("enabled") and not manual:
        return "Self-heal nonaktif."
    if state.get("heal_paused") and not manual:
        return "Self-heal sedang di-pause."

    # 1. Endpoint health check (Worker + Render)
    health_alerts = check_endpoints_health(repo_cfg)
    last_alert_ts = float(state.get("last_health_alert_ts", 0))
    if health_alerts and (manual or time.time() - last_alert_ts > 1800):
        state["last_health_alert_ts"] = time.time()
        save_state_fn(state)
        send_tg_fn(f"🚨 **Health Alert [{repo_name}]**:\n" + "\n".join(f"• {a}" for a in health_alerts))

    # 2. Initialize watermark on first auto poll so we don't replay ancient logs
    since_ts = state.get("heal_last_ts", "")
    if not since_ts:
        if manual:
            since_ts = datetime.fromtimestamp(time.time() - 86400, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        else:
            state["heal_last_ts"] = utc_now_iso()
            save_state_fn(state)
            return "Watermark initialized."

    ok_q, rows, q_msg = fetch_new_errors(repo_cfg, os_name, since_ts)
    if not ok_q:
        return f"Gagal query D1 `{repo_cfg.get('d1_prod')}`: {q_msg}"
    if not rows:
        return f"✅ Tidak ada error baru di `{repo_name}` sejak `{since_ts}`."

    # Advance watermark to newest fetched ts
    newest_ts = max(str(r.get("ts") or "") for r in rows)
    if newest_ts:
        state["heal_last_ts"] = newest_ts

    # Daily cap & cooldown bookkeeping
    today = datetime.now().strftime("%Y-%m-%d")
    daily = state.get("heal_daily") or {}
    if daily.get("date") != today:
        daily = {"date": today, "count": 0}
    cooldowns: dict = state.get("heal_cooldowns") or {}
    now = time.time()
    cooldown_sec = int(sh_cfg.get("cooldown_sec", 21600))
    max_daily = int(sh_cfg.get("max_daily_heals", 3))
    cooldowns = {k: v for k, v in cooldowns.items() if now - float(v) < cooldown_sec}

    # Group errors by signature
    grouped: dict[str, list[dict]] = {}
    for r in rows:
        sig = error_signature(r)
        if sig in cooldowns and not manual:
            continue
        grouped.setdefault(sig, []).append(r)

    state["heal_cooldowns"] = cooldowns
    state["heal_daily"] = daily
    save_state_fn(state)

    if not grouped:
        return f"ℹ️ {len(rows)} error baru masih dalam masa cooldown."

    if daily["count"] >= max_daily and not manual:
        send_tg_fn(f"⚠️ **Self-Heal [{repo_name}]**: batas harian ({max_daily}/hari) tercapai. {len(grouped)} grup error baru menunggu cek manual (`/heal`).")
        return "Daily cap reached."

    # Pick highest-frequency error group
    target_sig, target_errs = max(grouped.items(), key=lambda kv: len(kv[1]))
    category, owner_agent = classify_error(target_errs[-1])
    sample = target_errs[-1]

    if category == "locked_auth":
        cooldowns[target_sig] = now
        state["heal_cooldowns"] = cooldowns
        save_state_fn(state)
        send_tg_fn(
            f"🔒 **Error Auth/Session Terdeteksi (Terkunci)** [{repo_name}]\n"
            f"• Code: `{sample.get('error_code')}` ({len(target_errs)}x)\n"
            f"• Page/Endpoint: `{sample.get('page') or sample.get('endpoint')}`\n"
            f"• Msg: `{str(sample.get('message') or '')[:250]}`\n"
            f"📌 Kategori kritis — agen tidak boleh auto-edit."
        )
        return f"Locked auth alert sent ({target_sig})."

    if request_confirm_fn is not None:
        cooldowns[target_sig] = now
        daily["count"] += 1
        state["heal_cooldowns"] = cooldowns
        state["heal_daily"] = daily
        save_state_fn(state)
        summary = (
            f"🩺 **Konfirmasi Self-Heal** [{repo_name}]\n"
            f"• Error: `{sample.get('error_code')}` ({len(target_errs)}x)\n"
            f"• Lokasi: `{sample.get('page') or sample.get('endpoint')}` (HTTP `{sample.get('http_status') or 0}`)\n"
            f"• Pesan: `{str(sample.get('message') or '')[:240]}`\n"
            f"• Divisi: **{owner_agent.upper()}** (fix) -> **DEWA** (QC) -> **JAMAL** (merge & deploy)\n\n"
            f"Izinkan tim mengeksekusi perbaikan sekarang?"
        )
        request_confirm_fn(
            summary,
            "self_heal",
            {
                "repo": repo_name,
                "category": category,
                "owner_agent": owner_agent,
                "errors": target_errs[-5:],
                "auto_deploy": self_heal_auto_deploy_allowed(repo_cfg, True),
            },
            expiry_sec=21600,
        )
        return f"Menunggu konfirmasi Telegram untuk `{target_sig}` ({owner_agent}/{category})."

    if not job_lock.acquire(blocking=False):
        return "⏳ Job lain sedang berjalan; self-heal ditunda ke siklus berikutnya."

    try:
        cooldowns[target_sig] = now
        daily["count"] += 1
        state["heal_cooldowns"] = cooldowns
        state["heal_daily"] = daily
        save_state_fn(state)

        model_name = (
            os.getenv("AGENT_MODEL_PAID", "openai/hermes-3")
            if state.get("model_tier") == "paid"
            else os.getenv("AGENT_MODEL_FREE", "openai/free-coder")
        )
        ok, status = heal_error_group(
            repo_name=repo_name,
            repo_cfg=repo_cfg,
            limits=cfg["limits"],
            os_name=os_name,
            model_name=model_name,
            category=category,
            owner_agent=owner_agent,
            errors=target_errs,
            auto_deploy=self_heal_auto_deploy_allowed(repo_cfg, True),
            send_tg_fn=send_tg_fn,
        )
        return f"Self-heal `{target_sig}` ({owner_agent}/{category}): {status} (ok={ok})"
    finally:
        job_lock.release()


def self_heal_loop(cfg: dict, load_state_fn, save_state_fn, send_tg_fn, job_lock, os_name: str, log_fn, request_confirm_fn=None):
    time.sleep(20)
    while True:
        interval = 300
        try:
            for repo_name, repo_cfg in (cfg.get("repos") or {}).items():
                sh_cfg = repo_cfg.get("self_heal") or {}
                if not sh_cfg.get("enabled"):
                    continue
                interval = min(interval, int(sh_cfg.get("poll_interval_sec", 300)))
                state = load_state_fn()
                res = run_self_heal_cycle(
                    repo_name, cfg, state, save_state_fn, send_tg_fn, job_lock, os_name,
                    manual=False, request_confirm_fn=request_confirm_fn,
                )
                if "konfirmasi" in res or "BERHASIL" in res or "gagal" in res or "Self-heal" in res:
                    log_fn(f"[self-heal:{repo_name}] {res}")
        except Exception as e:
            log_fn(f"[self-heal] loop error: {e}")
        time.sleep(max(60, interval))
