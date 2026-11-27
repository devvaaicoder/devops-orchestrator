import os
import platform
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

SECRET_PATTERNS = [
    re.compile(r"(sk-[A-Za-z0-9\-_]{16,})"),
    re.compile(r"(Bearer\s+[A-Za-z0-9\-_\.]+)", re.IGNORECASE),
    re.compile(r"([0-9]{8,10}:[A-Za-z0-9_-]{30,})"),
    re.compile(r"(age1[0-9a-z]{50,})"),
    re.compile(r"([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)"),
]


def redact_secrets(text: str) -> str:
    if not text:
        return ""
    cleaned = text
    for pat in SECRET_PATTERNS:
        cleaned = pat.sub("[REDACTED]", cleaned)
    for key, val in os.environ.items():
        if any(tag in key.upper() for tag in ("TOKEN", "KEY", "SECRET", "HOOK", "PASS")):
            if val and len(val) > 6:
                cleaned = cleaned.replace(val, "[REDACTED]")
    return cleaned


def current_os() -> str:
    return "windows" if platform.system().lower().startswith("win") else "linux"


def check_disk(path_str: str, warn_gb: float, reject_gb: float) -> tuple[str, float]:
    target = Path(os.path.expanduser(path_str))
    while not target.exists() and target != target.parent:
        target = target.parent
    usage = shutil.disk_usage(target)
    free_gb = round(usage.free / (1024**3), 2)
    if free_gb < reject_gb:
        return "reject", free_gb
    if free_gb < warn_gb:
        return "warn", free_gb
    return "ok", free_gb


def get_disk_report(path_str: str) -> str:
    status, free_gb = check_disk(path_str, 5.0, 3.0)
    root = Path(os.path.expanduser(path_str))
    sizes = []
    if root.exists():
        for child in root.iterdir():
            try:
                if child.is_dir():
                    total = sum(f.stat().st_size for f in child.rglob("*") if f.is_file())
                else:
                    total = child.stat().st_size
                sizes.append((total, child.name))
            except OSError:
                continue
    sizes.sort(reverse=True)
    top5 = "\n".join(f"• {name}: {round(sz / (1024**2), 1)} MB" for sz, name in sizes[:5])
    return f"💾 Sisa disk: {free_gb} GB ({status.upper()})\n\nTop 5 folder di {root}:\n{top5 or '-'}"


def weekly_cleanup(repo_paths: list[str], backup_dir: str, log_file: Path) -> str:
    notes = []
    for rp in repo_paths:
        p = Path(os.path.expanduser(rp))
        if not p.exists():
            continue
        merged = subprocess.run(["git", "branch", "--merged", "main"], cwd=p, text=True, capture_output=True)
        for line in merged.stdout.splitlines():
            b = line.strip().lstrip("* ")
            if b.startswith("agent/"):
                subprocess.run(["git", "branch", "-d", b], cwd=p, capture_output=True)
        subprocess.run(["git", "gc", "--auto"], cwd=p, capture_output=True)
        for junk in (".aider.chat.history.md", ".aider.input.history", ".aider.tags.cache.v3"):
            jp = p / junk
            if jp.exists():
                if jp.is_dir():
                    shutil.rmtree(jp, ignore_errors=True)
                else:
                    jp.unlink(missing_ok=True)
        notes.append(f"• Cleaned repo {p.name}")

    bdir = Path(os.path.expanduser(backup_dir))
    if bdir.exists():
        backups = sorted(bdir.glob("*.sql.age"), key=lambda f: f.stat().st_mtime, reverse=True)
        for old_b in backups[3:]:
            old_b.unlink(missing_ok=True)
        notes.append(f"• Backup D1 lokal disisakan {min(len(backups), 3)} file")

    if log_file.exists() and log_file.stat().st_size > 50 * 1024 * 1024:
        log_file.write_text("", encoding="utf-8")
        notes.append("• Log utama dirotasi (>50MB)")

    subprocess.run("npm cache clean --force", shell=True, capture_output=True)
    return "🧹 Pembersihan mingguan selesai:\n" + "\n".join(notes)


def heartbeat_loop(ping_url: str, interval_sec: int = 300):
    if not ping_url:
        return
    while True:
        try:
            urllib.request.urlopen(ping_url, timeout=10)
        except Exception:
            pass
        time.sleep(interval_sec)


def trigger_os_reboot(target_os: str) -> tuple[bool, str]:
    os_now = current_os()
    if target_os == os_now:
        return False, f"Laptop udah jalan di {os_now.upper()}."
    if os_now == "linux" and target_os == "windows":
        res = subprocess.run("sudo grub-reboot Windows && sudo reboot", shell=True, text=True, capture_output=True)
        return res.returncode == 0, res.stderr or "Rebooting ke Windows..."
    if os_now == "windows" and target_os == "linux":
        res = subprocess.run("shutdown /r /t 5", shell=True, text=True, capture_output=True)
        return res.returncode == 0, res.stderr or "Rebooting ke Linux (GRUB default)..."
    return False, "Target OS nggak valid."
