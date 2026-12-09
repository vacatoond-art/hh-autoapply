"""Резюме hh → готовые настройки: имя, навыки, «о себе», шаблон письма, поиск, зарплата.

Данные со страницы резюме читаются в три слоя: JSON состояния страницы,
элементы с data-qa и, если ничего не нашлось, видимый текст по заголовкам.
Без нейросети всё собирается по правилам; с нейросетью «о себе» и шаблон
получаются живее.
"""
from __future__ import annotations

import html
import json
import logging
import re

from parsers import norm, parse_salary

log = logging.getLogger("profile")

CUR_CODES = {"RUR": "RUR", "RUB": "RUR", "KZT": "KZT", "USD": "USD", "EUR": "EUR"}
HEADINGS = ["Опыт работы", "Ключевые навыки", "Навыки", "Обо мне", "О себе", "Образование",
            "Знание языков", "Повышение квалификации", "Гражданство", "Тесты, экзамены",
            "Электронные сертификаты", "Рекомендации", "Портфолио", "Желаемая должность",
            "Специализации", "Занятость", "График работы", "Высшее образование"]
PLACEHOLDERS = ("title", "company", "skills", "name")


# ─────────────── разбор сырых данных ───────────────
def _unwrap(x):
    while isinstance(x, dict) and "value" in x and len(x) <= 3:
        x = x["value"]
    if isinstance(x, list) and len(x) == 1 and isinstance(x[0], dict) and "string" in x[0]:
        x = x[0]["string"]
    return x


def _strip_html(text: str) -> str:
    t = re.sub(r"<br\s*/?>|</p>|</li>", "\n", text or "", flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    return html.unescape(t).strip()


def _find_resume_obj(node, depth: int = 0):
    if depth > 12:
        return None
    if isinstance(node, dict):
        keys = set(node)
        if "keySkills" in keys or {"firstName", "lastName"} <= keys:
            return node
        for v in node.values():
            r = _find_resume_obj(v, depth + 1)
            if r is not None:
                return r
    elif isinstance(node, list):
        for v in node[:200]:
            r = _find_resume_obj(v, depth + 1)
            if r is not None:
                return r
    return None


def _from_state(state: str) -> dict:
    if not state:
        return {}
    try:
        obj = _find_resume_obj(json.loads(state))
    except (ValueError, RecursionError):
        return {}
    if not obj:
        return {}
    out: dict = {}
    first, last = _unwrap(obj.get("firstName")), _unwrap(obj.get("lastName"))
    if isinstance(first, str) and first:
        out["first_name"] = first
        out["last_name"] = last if isinstance(last, str) else ""
    title = _unwrap(obj.get("title"))
    if isinstance(title, str):
        out["title"] = title
    ks = _unwrap(obj.get("keySkills"))
    if isinstance(ks, list):
        skills = []
        for s in ks:
            s = _unwrap(s)
            if isinstance(s, dict):
                s = s.get("string") or s.get("name") or s.get("text")
            if isinstance(s, str) and s.strip():
                skills.append(s.strip())
        out["skills"] = skills
    about = _unwrap(obj.get("skills"))
    if isinstance(about, str):
        out["about"] = _strip_html(about)
    sal = _unwrap(obj.get("salary"))
    if isinstance(sal, dict) and sal.get("amount"):
        out["salary"] = (int(sal["amount"]), CUR_CODES.get(str(sal.get("currency", "")).upper(), ""))
    exp = _unwrap(obj.get("totalExperience"))
    if isinstance(exp, dict) and isinstance(exp.get("months"), int):
        out["exp_months"] = exp["months"]
    elif isinstance(exp, int):
        out["exp_months"] = exp
    return out


def _sections(text: str) -> dict[str, str]:
    """Видимый текст страницы → {заголовок: текст под ним}."""
    out: dict[str, list[str]] = {}
    cur = None
    for line in norm(text).splitlines():
        s = line.strip()
        if not s:
            continue
        head = next((h for h in HEADINGS if s == h or s.startswith(h + " ")), None)
        if head and len(s) < 60:
            cur = head
            out.setdefault(cur, [s[len(head):].strip()])
            continue
        if cur:
            out[cur].append(s)
    return {k: "\n".join(x for x in v if x) for k, v in out.items()}


def exp_months_from_text(text: str) -> int | None:
    m = re.search(r"Опыт работы\s*[—:-]?\s*(?:(\d+)\s*(?:год\w*|лет))?\s*(?:(\d+)\s*месяц\w*)?",
                  norm(text))
    if not m or not (m.group(1) or m.group(2)):
        return None
    return int(m.group(1) or 0) * 12 + int(m.group(2) or 0)


def human_exp(months: int | None) -> str:
    if not months:
        return ""
    y, m = divmod(months, 12)

    def plural(n, one, few, many):
        n10, n100 = n % 10, n % 100
        if n10 == 1 and n100 != 11:
            return one
        if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
            return few
        return many
    parts = []
    if y:
        parts.append(f"{y} {plural(y, 'год', 'года', 'лет')}")
    if m:
        parts.append(f"{m} {plural(m, 'месяц', 'месяца', 'месяцев')}")
    return " ".join(parts)


def parse_resume(raw: dict) -> dict:
    """Сырые данные со страницы → {first_name, full_name, title, skills, about, salary, exp_months, positions}."""
    st = _from_state(raw.get("state", ""))
    sec = _sections(raw.get("full_text", ""))
    full = norm(raw.get("name") or "").strip()
    first = st.get("first_name", "")
    if not first and full:
        words = full.split()
        # на hh имя показывается как «Фамилия Имя Отчество»
        first = words[1] if len(words) >= 2 else words[0]
    if st.get("first_name"):
        full = f"{st['first_name']} {st.get('last_name', '')}".strip()
    elif full:
        w = full.split()
        full = f"{w[1]} {w[0]}" if len(w) >= 2 else full

    skills = st.get("skills") or raw.get("skills") or []
    if not skills:
        block = sec.get("Ключевые навыки") or sec.get("Навыки") or ""
        skills = [s.strip(" •·-") for s in re.split(r"[\n,;]", block) if 1 < len(s.strip()) < 40]
    seen, uniq = set(), []
    for s in skills:
        k = s.lower()
        if k not in seen:
            seen.add(k)
            uniq.append(s)

    about = st.get("about") or norm(raw.get("about") or "").strip() or sec.get("Обо мне", "") \
        or sec.get("О себе", "")
    title = st.get("title") or norm(raw.get("title") or "").strip()
    salary = st.get("salary")
    if not salary:
        s = parse_salary(raw.get("salary"))
        if s and s.frm and s.currency:
            salary = (s.frm, s.currency)
    exp = st.get("exp_months") or exp_months_from_text(raw.get("experience") or "") \
        or exp_months_from_text(raw.get("full_text") or "")
    positions = raw.get("positions") or []
    return {"first_name": first, "full_name": full, "title": title, "skills": uniq[:25],
            "about": about[:3000], "salary": salary, "exp_months": exp, "positions": positions,
            "experience_text": (raw.get("experience") or sec.get("Опыт работы", ""))[:4000]}


# ─────────────── готовые настройки ───────────────
def rule_about(p: dict) -> str:
    lines = []
    if p["title"]:
        lines.append(f"Ищу работу: {p['title']}.")
    if p["exp_months"]:
        lines.append(f"Опыт работы: {human_exp(p['exp_months'])}.")
    if p["positions"]:
        lines.append("Должности: " + "; ".join(p["positions"][:4]) + ".")
    if p["skills"]:
        lines.append("Навыки: " + ", ".join(p["skills"][:15]) + ".")
    if p["about"]:
        lines.append(p["about"])
    return "\n".join(lines)


def rule_template(p: dict) -> str:
    exp = human_exp(p["exp_months"])
    who = (p["title"] or "").replace("{", "").replace("}", "")
    mid = ""
    if who:
        mid = f"Моя специализация — {who}" + (f", опыт работы {exp}" if exp else "") + ". "
    elif exp:
        mid = f"У меня {exp} опыта работы. "
    return ("Здравствуйте!\n"
            "Меня заинтересовала вакансия «{title}» в {company}. " + mid
            + "В работе использую {skills}.\n"
            "Буду рад рассказать подробнее о своём опыте и обсудить, чем могу быть полезен.\n"
            "{name}")


def safe_template(t: str) -> str:
    """Оставляет только наши подстановки, остальные фигурные скобки убирает."""
    t = re.sub(r"\{(\w+)\}", lambda m: f"\x00{m.group(1)}\x01" if m.group(1) in PLACEHOLDERS
               else m.group(1), t or "")
    t = t.replace("{", "").replace("}", "")
    return t.replace("\x00", "{").replace("\x01", "}").strip()


def suggestions(raw: dict, resume: dict, base_url: str) -> dict:
    """Что подставить в настройки (без нейросети)."""
    p = parse_resume(raw)
    rid = resume.get("id") or raw.get("id", "")
    match = resume.get("match_url") or f"{base_url.rstrip('/')}/search/vacancy?resume={rid}&from=resumelist"
    salary_min = {}
    if p["salary"] and p["salary"][1]:
        salary_min = {p["salary"][1]: int(p["salary"][0])}
    return {"profile": p, "resume_title": resume.get("title") or p["title"],
            "my_name": p["full_name"] or p["first_name"], "my_skills": p["skills"][:15],
            "about": rule_about(p), "template": rule_template(p),
            "search_url": match, "salary_min": salary_min, "source": "по правилам"}


AI_SYSTEM = ("Ты помогаешь соискателю. По данным резюме сделай две вещи и верни строго JSON "
             "без пояснений: {\"about\": \"...\", \"template\": \"...\"}.\n"
             "about — 3–6 предложений о соискателе от первого лица: опыт, сильные стороны, "
             "ключевые навыки, достижения. Только факты из резюме, ничего не выдумывай.\n"
             "template — универсальное сопроводительное письмо 50–90 слов. В нём обязательно "
             "должны быть подстановки {title} (название вакансии), {company} (компания), "
             "{skills} (навыки, подходящие вакансии) и в конце {name}. Начни с «Здравствуйте!». "
             "Без шаблонных фраз вроде «прошу рассмотреть мою кандидатуру».")


def ai_improve(sug: dict, letter_cfg: dict) -> dict:
    """Переписывает «о себе» и шаблон нейросетью. Бросает исключение, если не вышло."""
    import letters
    p = sug["profile"]
    user = (f"Желаемая должность: {p['title'] or '—'}\n"
            f"Опыт: {human_exp(p['exp_months']) or '—'}\n"
            f"Навыки: {', '.join(p['skills']) or '—'}\n"
            f"Обо мне: {p['about'] or '—'}\n\nОпыт работы:\n{p['experience_text'][:2500] or '—'}")
    text = letters.ask(AI_SYSTEM, user, letter_cfg, max_tokens=900)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise RuntimeError("нейросеть не вернула JSON")
    data = json.loads(m.group(0))
    about = str(data.get("about", "")).strip()
    tpl = safe_template(str(data.get("template", "")))
    if "{title}" not in tpl or len(tpl) < 60:
        raise RuntimeError("шаблон от нейросети без {title}")
    if "{name}" not in tpl:
        tpl += "\n{name}"
    out = dict(sug)
    if len(about) > 40:
        out["about"] = about
    out["template"] = tpl
    out["source"] = "нейросеть"
    return out
