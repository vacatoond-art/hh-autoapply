"""Сопроводительные письма: шаблон, встроенная нейросеть или Claude API.

Если нейросеть недоступна или ответила ошибкой — письмо пишется по шаблону,
чтобы отклик не сорвался.
"""
from __future__ import annotations

import logging
import os
import re

import requests

from parsers import Vacancy

log = logging.getLogger("letters")

CLAUDE_MODELS = [("Claude Haiku — быстро и дёшево", "claude-haiku-5-5"),
                 ("Claude Sonnet — лучше пишет, дороже", "claude-sonnet-5-5")]
MODES = {"template": "шаблон", "local": "встроенная нейросеть", "claude": "Claude"}


class LetterRejected(Exception):
    """Письмо не согласовано в Telegram: отклик не отправляем.

    status: skipped (нажали «Пропустить») | manual (не дождались ответа) | stop (нажали «Стоп»)
    """

    def __init__(self, status: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


class _Safe(dict):
    def __missing__(self, key):
        return ""


def norm_mode(mode: str | None) -> str:
    return {"llm": "claude"}.get(mode or "template", mode or "template")


def _template(v: Vacancy, cfg: dict) -> str:
    desc = v.description.lower()
    skills = [s for s in (cfg.get("my_skills") or []) if s.lower() in desc]
    data = _Safe(
        title=v.title, company=v.company or "вашей компании",
        skills=", ".join(skills[:6]) if skills else ", ".join((cfg.get("my_skills") or [])[:4]),
        name=cfg.get("my_name", ""),
    )
    return (cfg.get("template") or "").format_map(data).strip()


SYSTEM = ("Ты помогаешь соискателю писать короткие сопроводительные письма на русском языке. "
          "Пиши живо и по делу, 60–120 слов, без шаблонных фраз вроде «прошу рассмотреть мою "
          "кандидатуру». Используй только факты из профиля соискателя, ничего не выдумывай. "
          "Свяжи 2–3 навыка соискателя с требованиями вакансии. Начни с «Здравствуйте!», "
          "в конце поставь имя. Верни только текст письма, без заголовков, кавычек и пояснений.")


def _prompt(v: Vacancy, cfg: dict, desc_limit: int) -> str:
    return (f"ПРОФИЛЬ СОИСКАТЕЛЯ:\n{cfg.get('about', '').strip() or '—'}\n"
            f"Навыки: {', '.join(cfg.get('my_skills') or []) or '—'}\n"
            f"Имя: {cfg.get('my_name', '') or '—'}\n\n"
            f"ВАКАНСИЯ: {v.title}\nКомпания: {v.company}\n\n{v.description[:desc_limit]}")


def clean(text: str) -> str:
    t = (text or "").strip()
    t = re.sub(r"^```\w*\s*|\s*```$", "", t)
    t = re.sub(r"<think>.*?</think>", "", t, flags=re.S)
    t = re.sub(r"^(Сопроводительное письмо|Письмо)\s*:\s*\n", "", t, flags=re.I)
    return t.strip().strip('"«»').strip()


def _claude_key(cfg: dict) -> str:
    return (cfg.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY") or "").strip()


def claude_request(key: str, model: str, system: str, user: str, max_tokens: int) -> str:
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": model, "max_tokens": max_tokens, "system": system,
              "messages": [{"role": "user", "content": user}]},
        timeout=60)
    if not r.ok:
        try:
            msg = r.json().get("error", {}).get("message", r.text[:200])
        except ValueError:
            msg = r.text[:200]
        raise RuntimeError(f"Claude API {r.status_code}: {msg}")
    return "".join(b.get("text", "") for b in r.json().get("content", []))


def check_claude_key(key: str, model: str) -> tuple[bool, str]:
    if not key.strip():
        return False, "ключ не указан"
    try:
        claude_request(key.strip(), model, "Ответь одним словом.", "Скажи: ок", 5)
        return True, "ключ работает"
    except requests.RequestException as e:
        return False, f"нет связи с api.anthropic.com: {e}"
    except RuntimeError as e:
        text = str(e)
        if " 401" in text:
            return False, "неверный ключ"
        if " 403" in text:
            return False, "доступ запрещён (возможно, регион не поддерживается)"
        if " 400" in text and "credit" in text.lower():
            return False, "на счёте нет средств — пополни баланс в консоли Anthropic"
        return False, text


def ai_ready(cfg: dict) -> tuple[bool, str]:
    """Можно ли сейчас спросить нейросеть (по настройкам письма)."""
    mode = norm_mode(cfg.get("mode"))
    if mode == "claude":
        return (True, "Claude") if _claude_key(cfg) else (False, "не указан ключ Claude API")
    if mode == "local":
        import local_llm
        if not local_llm.runtime_available():
            return False, "в сборке нет движка встроенной нейросети"
        if not local_llm.is_downloaded():
            return False, "встроенная модель не скачана"
        return True, "встроенная нейросеть"
    return False, "нейросеть выключена"


def ask(system: str, user: str, cfg: dict, max_tokens: int = 600) -> str:
    """Один запрос к выбранной нейросети (Claude или встроенной)."""
    ok, why = ai_ready(cfg)
    if not ok:
        raise RuntimeError(why)
    if norm_mode(cfg.get("mode")) == "claude":
        return claude_request(_claude_key(cfg), cfg.get("model", "claude-haiku-5-5"), system,
                              user, max_tokens)
    import local_llm
    return local_llm.chat([{"role": "system", "content": system},
                           {"role": "user", "content": user}], max_tokens=max_tokens)


def _claude(v: Vacancy, cfg: dict) -> str:
    key = _claude_key(cfg)
    if not key:
        raise RuntimeError("не указан ключ Claude API")
    return claude_request(key, cfg.get("model", "claude-haiku-5-5"), SYSTEM,
                          _prompt(v, cfg, 6000), 600)


def _local(v: Vacancy, cfg: dict) -> str:
    import local_llm
    return local_llm.chat([{"role": "system", "content": SYSTEM},
                           {"role": "user", "content": _prompt(v, cfg, 2500)}])


def make_letter(v: Vacancy, cfg: dict) -> tuple[str, str]:
    """Возвращает (текст, источник)."""
    mode = norm_mode(cfg.get("mode"))
    gen = {"claude": _claude, "local": _local}.get(mode)
    if gen:
        try:
            text = clean(gen(v, cfg))
            if len(text) >= 40:
                return text, MODES[mode]
            log.warning("Нейросеть вернула слишком короткий ответ, беру шаблон")
        except Exception as e:  # noqa: BLE001
            log.warning("Письмо нейросетью не получилось (%s), беру шаблон", e)
            return _template(v, cfg), f"шаблон — {MODES[mode]} недоступна: {e}"[:120]
    return _template(v, cfg), "шаблон"
