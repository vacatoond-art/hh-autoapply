"""Сопроводительные письма: шаблон или нейросеть (Claude API) с откатом на шаблон."""
from __future__ import annotations

import logging
import os

import requests

from parsers import Vacancy

log = logging.getLogger("letters")


class _Safe(dict):
    def __missing__(self, key):
        return ""


def _template(v: Vacancy, cfg: dict) -> str:
    desc = v.description.lower()
    skills = [s for s in (cfg.get("my_skills") or []) if s.lower() in desc]
    data = _Safe(
        title=v.title, company=v.company or "вашей компании",
        skills=", ".join(skills[:6]) if skills else ", ".join((cfg.get("my_skills") or [])[:4]),
        name=cfg.get("my_name", ""),
    )
    return (cfg.get("template") or "").format_map(data).strip()


def _llm(v: Vacancy, cfg: dict) -> str | None:
    key = os.environ.get("ANTHROPIC_API_KEY") or cfg.get("anthropic_api_key")
    if not key:
        return None
    prompt = (
        "Напиши короткое сопроводительное письмо на русском (60–120 слов) на вакансию. "
        "Без шаблонных фраз вроде «прошу рассмотреть мою кандидатуру», без выдуманных фактов — "
        "используй только то, что есть в моём профиле. Свяжи 2–3 моих навыка с требованиями вакансии. "
        "Обращение «Здравствуйте!», в конце имя. Верни только текст письма.\n\n"
        f"МОЙ ПРОФИЛЬ:\n{cfg.get('about', '')}\nНавыки: {', '.join(cfg.get('my_skills') or [])}\n"
        f"Имя: {cfg.get('my_name', '')}\n\n"
        f"ВАКАНСИЯ: {v.title}\nКомпания: {v.company}\n\n{v.description[:6000]}"
    )
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": cfg.get("model", "claude-haiku-5-5"), "max_tokens": 600,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=60)
        r.raise_for_status()
        return "".join(b.get("text", "") for b in r.json().get("content", [])).strip() or None
    except Exception as e:  # noqa: BLE001
        log.warning("LLM letter failed, fallback to template: %s", e)
        return None


def make_letter(v: Vacancy, cfg: dict) -> tuple[str, str]:
    """Возвращает (текст, источник: 'llm' | 'шаблон')."""
    if cfg.get("mode") == "llm":
        text = _llm(v, cfg)
        if text:
            return text, "llm"
    return _template(v, cfg), "шаблон"
