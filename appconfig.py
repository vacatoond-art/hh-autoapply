"""Настройки приложения: лежат в %APPDATA%\\HHAutoApply."""
from __future__ import annotations

import copy
import os
import sys
from pathlib import Path

import yaml

APP_NAME = "HHAutoApply"
APP_TITLE = "Автоотклик hh"


def app_dir() -> Path:
    base = os.environ.get("APPDATA") or (Path.home() / ".config")
    d = Path(base) / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


DEFAULTS: dict = {
    "base_url": "https://hh.kz",
    "searches": [],
    "resume": {"title": ""},
    "filters": {
        "salary": {"min_by_currency": {}, "gross_to_net_ratio": 0.9,
                   "if_not_specified": "allow", "monthly_only": True},
        "schedule_by_days": ["5/2"],
        "if_schedule_unknown": "allow",
        "max_hours_per_day": 8,
        "work_time": {"earliest_start": "08:30", "latest_end": "18:00", "if_unknown": "allow"},
        "work_formats_allowed": [],
        "experience_exclude": [],
        "title_must_include_any": [],
        "title_exclude": [],
        "description_must_include_any": [],
        "description_exclude": ["холодные звонки", "сетевой маркетинг", "без оклада"],
    },
    "blacklist": {"companies": [], "employer_ids": [], "vacancy_ids": [],
                  "title_words": [], "description_words": []},
    "letter": {
        "send": "required", "mode": "template", "my_name": "", "my_skills": [],
        "template": ("Здравствуйте!\n"
                     "Меня заинтересовала вакансия «{title}» в {company}. "
                     "У меня есть практический опыт с {skills}.\n"
                     "Буду рад обсудить, чем могу быть полезен команде.\n{name}"),
        "about": "", "model": "claude-haiku-5-5", "anthropic_api_key": "",
    },
    "telegram": {"bot_token": "", "chat_id": "", "notify_skipped": "summary"},
    "limits": {"daily_max": 150, "per_run_max": 30, "interval_minutes": 60,
               "delay_between_applies": [25, 70]},
    "browser": {"headless": False, "channel": "msedge", "delay_seconds": [4, 9],
                "captcha_wait_minutes": 15},
    "selectors": {},
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def config_path() -> Path:
    return app_dir() / "config.yaml"


def load() -> dict:
    p = config_path()
    data = {}
    if p.exists():
        with open(p, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    cfg = _merge(DEFAULTS, data)
    return with_runtime_paths(cfg)


def with_runtime_paths(cfg: dict) -> dict:
    d = app_dir()
    cfg["db_path"] = str(d / "hh.db")
    cfg["screenshots_dir"] = str(d / "screenshots")
    cfg.setdefault("browser", {})["profile_dir"] = str(d / "browser_profile")
    return cfg


def save(cfg: dict):
    data = copy.deepcopy(cfg)
    for k in ("db_path", "screenshots_dir"):
        data.pop(k, None)
    data.get("browser", {}).pop("profile_dir", None)
    tmp = config_path().with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False)
    os.replace(tmp, config_path())


def resource(name: str) -> str:
    """Путь к файлу рядом с exe (PyInstaller) или со скриптом."""
    base = getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)
    return str(Path(base) / name)
