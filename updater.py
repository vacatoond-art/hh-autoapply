"""Обновление программы из GitHub Releases.

Проверка: последний релиз репозитория через публичный API GitHub (ключ не нужен).
Скачивание: HHAutoApply-Setup.exe в папку данных, с проверкой SHA-256, если GitHub её отдаёт.
Установка: установщик запускается в тихом режиме после выхода программы и сам
запускает её снова (параметр /autoupdate=1, см. installer.iss).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import requests

import appconfig

log = logging.getLogger("updater")

REPO = "vacatoond-art/hh-autoapply"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
ASSET = "HHAutoApply-Setup.exe"


class Cancelled(Exception):
    pass


def parse_version(text: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", text or "")
    return tuple(int(n) for n in nums[:4]) or (0,)


def is_newer(remote: str, local: str) -> bool:
    if not local or local == "dev":
        return False
    return parse_version(remote) > parse_version(local)


def check(timeout: int = 15) -> dict | None:
    """Последний релиз: {version, url, size, sha256, page} или None, если установщика в нём нет."""
    r = requests.get(API_LATEST, timeout=timeout,
                     headers={"Accept": "application/vnd.github+json",
                              "User-Agent": f"HHAutoApply/{appconfig.app_version()}"})
    r.raise_for_status()
    data = r.json()
    asset = next((a for a in data.get("assets", []) if a.get("name") == ASSET), None)
    if not asset:
        return None
    digest = asset.get("digest") or ""
    return {"version": (data.get("tag_name") or "").lstrip("vV"),
            "url": asset["browser_download_url"], "size": int(asset.get("size") or 0),
            "sha256": digest.split(":", 1)[1].lower() if digest.startswith("sha256:") else "",
            "page": data.get("html_url") or RELEASES_PAGE}


def updates_dir() -> Path:
    d = appconfig.app_dir() / "updates"
    d.mkdir(parents=True, exist_ok=True)
    return d


def setup_path(version: str) -> Path:
    return updates_dir() / f"HHAutoApply-Setup-{version}.exe"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def is_downloaded(info: dict) -> bool:
    p = setup_path(info["version"])
    if not p.exists() or (info["size"] and p.stat().st_size != info["size"]):
        return False
    return not info["sha256"] or _sha256(p) == info["sha256"]


def download(info: dict, progress=None, stop: threading.Event | None = None) -> Path:
    """Скачивает установщик. Старые скачанные версии удаляет."""
    target = setup_path(info["version"])
    if is_downloaded(info):
        return target
    part = target.with_suffix(".part")
    with requests.get(info["url"], stream=True, timeout=60,
                      headers={"User-Agent": f"HHAutoApply/{appconfig.app_version()}"}) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or info["size"] or 0)
        done = 0
        with open(part, "wb") as f:
            for chunk in r.iter_content(1 << 16):
                if stop is not None and stop.is_set():
                    raise Cancelled()
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    if info["sha256"] and _sha256(part) != info["sha256"]:
        part.unlink(missing_ok=True)
        raise RuntimeError("файл обновления повреждён (не совпала контрольная сумма) — попробуй ещё раз")
    os.replace(part, target)
    for old in updates_dir().glob("HHAutoApply-Setup-*"):
        if old != target:
            old.unlink(missing_ok=True)
    return target


def can_self_install() -> bool:
    """Программа установлена установщиком (а не распакована из portable-архива)."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return False
    return any(Path(sys.executable).parent.glob("unins*.exe"))


def launch_installer(path: Path):
    """Запускает тихую установку, когда эта копия программы закроется.

    PowerShell ждёт выхода текущего процесса (иначе установщик упрётся в запущенную программу),
    потом запускает Setup. Путь передаётся через переменную окружения — так не ломаются
    пробелы и русские буквы в имени папки.
    """
    env = dict(os.environ, HHAA_SETUP=str(path), HHAA_PID=str(os.getpid()))
    script = ("Wait-Process -Id ([int]$env:HHAA_PID) -Timeout 120 -ErrorAction SilentlyContinue; "
              "Start-Process -FilePath $env:HHAA_SETUP -ArgumentList "
              "'/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART','/SP-','/CLOSEAPPLICATIONS','/autoupdate=1'")
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | 0x08000000
    subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                      "-ExecutionPolicy", "Bypass", "-Command", script],
                     env=env, creationflags=flags, close_fds=True)
    log.info("Запущена установка обновления: %s", path)
