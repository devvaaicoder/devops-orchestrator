import fnmatch
import os
import re
import subprocess
from pathlib import Path
from system_guard import redact_secrets


def run_shell(cmd: str, cwd: Path, timeout: int = 600, extra_env: dict | None = None) -> tuple[int, str]:
    env = os.environ.copy()
    env.setdefault("NODE_OPTIONS", "--dns-result-order=ipv4first")
    if extra_env:
        env.update(extra_env)
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, shell=True, text=True, capture_output=True, timeout=timeout, env=env
        )
        out = redact_secrets((proc.stdout + "\n" + proc.stderr).strip())
        return proc.returncode, out
    except subprocess.TimeoutExpired:
        return 124, f"Timeout setelah {timeout} detik pada perintah: {cmd}"


def get_changed_files(repo_path: Path) -> list[str]:
    _, out = run_shell("git diff --name-only main...HEAD", repo_path, timeout=30)
    _, unstaged = run_shell("git status --porcelain", repo_path, timeout=30)
    files = set(line.strip() for line in out.splitlines() if line.strip())
    for line in unstaged.splitlines():
        if len(line) > 3:
            files.add(line[3:].strip())
    return sorted(files)


def check_protected_and_limits(
    repo_path: Path,
    protected_patterns: list[str],
    max_files: int,
    prefix_scope: str | None = None,
    protected_code_patterns: list[str] | None = None,
) -> tuple[bool, str]:
    changed = get_changed_files(repo_path)
    if len(changed) > max_files:
        return False, f"Batas file terlampaui ({len(changed)}/{max_files} file berubah)."

    for f in changed:
        for pat in protected_patterns:
            if fnmatch.fnmatch(f, pat):
                return False, f"File terlarang ikut diubah agen: `{f}`"
        if prefix_scope == "web" and (f.startswith("apps/api") or "migrations/" in f):
            return False, f"Scope `[web]` dilarang menyentuh `{f}`"
        if f.endswith("package.json"):
            _, pkg_diff = run_shell(f'git diff main...HEAD -- "{f}"', repo_path, timeout=30)
            if '"scripts"' in pkg_diff:
                return False, f"Blok `scripts` di `{f}` dilarang diubah agen."

    if protected_code_patterns:
        _, full_diff = run_shell("git diff -U5 main...HEAD", repo_path, timeout=30)
        _, wt_diff = run_shell("git diff -U5", repo_path, timeout=30)
        combined = f"{full_diff}\n{wt_diff}"
        for sym in protected_code_patterns:
            if re.search(re.escape(sym), combined):
                return False, f"Kode kritis (Auth/Session) terkunci — diff menyentuh `{sym}`."

    _, test_diff = run_shell("git diff main...HEAD -- '*test*'", repo_path, timeout=30)
    added_skips = len(re.findall(r"^\+.*\b(it|test|describe)\.skip\b", test_diff, re.MULTILINE))
    removed_tests = len(re.findall(r"^-.*\b(it|test)\(", test_diff, re.MULTILINE))
    added_tests = len(re.findall(r"^\+.*\b(it|test)\(", test_diff, re.MULTILINE))
    if added_skips > 0 or added_tests < removed_tests:
        return False, "Tes terdeteksi melemah (jumlah tes berkurang atau ada `.skip`)."

    code, leak_out = run_shell("gitleaks detect --source . --no-git --redact", repo_path, timeout=60)
    if code not in (0, 127):
        return False, f"Secret scanner menemukan kebocoran:\n{leak_out[-800:]}"

    return True, "OK"


def detect_new_dependencies(repo_path: Path) -> list[str]:
    changed = [f for f in get_changed_files(repo_path) if f.endswith("package.json")]
    pkgs = []
    for f in changed:
        _, diff = run_shell(f'git diff main...HEAD -- "{f}"', repo_path, timeout=30)
        added = re.findall(r'^\+\s*"([^"]+)"\s*:\s*"[^"]+"', diff, re.MULTILINE)
        pkgs.extend(p for p in added if p not in ("name", "version", "description", "main", "type"))
    return sorted(set(pkgs))


def run_quality_gates(repo_path: Path, repo_cfg: dict, timeout: int = 600) -> tuple[bool, str]:
    workspaces = repo_cfg.get("workspaces")
    if not workspaces:
        for cmd in repo_cfg["gate"]:
            code, out = run_shell(cmd, repo_path, timeout=timeout)
            if code != 0:
                return False, f"Gate gagal pada `{cmd}`:\n{out[-1500:]}"
        return True, "Semua quality gate lolos."

    changed = get_changed_files(repo_path)
    shared_dir = workspaces.get("shared", "packages/shared")
    if any(f.startswith(shared_dir) for f in changed):
        for cmd in repo_cfg["gate"]:
            code, out = run_shell(cmd, repo_path, timeout=timeout)
            if code != 0:
                return False, f"Gate penuh (perubahan `shared`) gagal pada `{cmd}`:\n{out[-1500:]}"
        return True, "Gate penuh (perubahan `shared`) lolos."

    touched_ws = [
        ws_dir for ws_name, ws_dir in workspaces.items()
        if ws_name != "shared" and any(f.startswith(ws_dir) for f in changed)
    ]
    for ws_dir in touched_ws:
        for step in ("check", "test"):
            cmd = f"npm run {step} --workspace={ws_dir} --if-present"
            code, out = run_shell(cmd, repo_path, timeout=timeout)
            if code != 0:
                return False, f"Gate workspace `{ws_dir}` gagal pada `{cmd}`:\n{out[-1500:]}"

    build_cmd = repo_cfg["gate"][-1]
    code, out = run_shell(build_cmd, repo_path, timeout=timeout)
    if code != 0:
        return False, f"Build akhir gagal pada `{build_cmd}`:\n{out[-1500:]}"
    return True, "Gate workspace terkait + build akhir lolos."
