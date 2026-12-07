"""Проверка вакансии по фильтрам и чёрному списку.

evaluate() возвращает (подходит, причины_за, причины_против) —
причины потом уходят в Telegram, чтобы было видно «почему».
"""
from __future__ import annotations

from dataclasses import dataclass, field

from parsers import Vacancy, fmt_minutes, to_minutes


@dataclass
class Blacklist:
    companies: set[str] = field(default_factory=set)      # подстроки названия, в нижнем регистре
    employer_ids: set[str] = field(default_factory=set)
    vacancy_ids: set[str] = field(default_factory=set)
    title_words: set[str] = field(default_factory=set)
    description_words: set[str] = field(default_factory=set)

    def check(self, v: Vacancy) -> str | None:
        if v.id in self.vacancy_ids:
            return "вакансия в ЧС"
        if v.employer_id and v.employer_id in self.employer_ids:
            return f"компания «{v.company}» в ЧС"
        comp = v.company.lower()
        for c in self.companies:
            if c and c in comp:
                return f"компания «{v.company}» в ЧС ({c})"
        title = v.title.lower()
        for w in self.title_words:
            if w and w in title:
                return f"в названии стоп-слово «{w}»"
        desc = v.description.lower()
        for w in self.description_words:
            if w and w in desc:
                return f"в описании стоп-слово «{w}»"
        return None


def _lower_list(x) -> list[str]:
    return [str(i).lower().strip() for i in (x or []) if str(i).strip()]


def evaluate(v: Vacancy, f: dict, bl: Blacklist) -> tuple[bool, list[str], list[str]]:
    ok: list[str] = []
    bad: list[str] = []

    if v.already_applied:
        return False, ok, ["уже откликался"]

    reason = bl.check(v)
    if reason:
        return False, ok, [reason]

    # --- название / описание ---
    title = v.title.lower()
    desc = v.description.lower()
    must_title = _lower_list(f.get("title_must_include_any"))
    if must_title:
        hit = [w for w in must_title if w in title]
        (ok if hit else bad).append(
            f"в названии есть «{hit[0]}»" if hit else "в названии нет нужных слов")
    for w in _lower_list(f.get("title_exclude")):
        if w in title:
            bad.append(f"в названии «{w}»")
    must_desc = _lower_list(f.get("description_must_include_any"))
    if must_desc:
        hit = [w for w in must_desc if w in desc]
        (ok if hit else bad).append(
            f"в описании есть: {', '.join(hit[:5])}" if hit else "в описании нет ключевых слов")
    for w in _lower_list(f.get("description_exclude")):
        if w in desc:
            bad.append(f"в описании «{w}»")

    # --- зарплата ---
    sf = f.get("salary") or {}
    mins = {k.upper(): v_ for k, v_ in (sf.get("min_by_currency") or {}).items()}
    s = v.salary
    if mins:
        if not s or not s.best():
            if sf.get("if_not_specified", "allow") == "skip":
                bad.append("зарплата не указана")
            else:
                ok.append("зарплата не указана (разрешено)")
        elif s.period != "month" and sf.get("monthly_only", True):
            bad.append(f"зарплата не помесячная ({s.period})")
        elif s.currency and s.currency not in mins:
            bad.append(f"валюта {s.currency} не настроена")
        else:
            need = mins.get(s.currency or next(iter(mins)))
            offered = s.best()
            ratio = float(sf.get("gross_to_net_ratio", 0.87))
            net = int(offered * ratio) if s.gross else offered
            note = f" (≈{net:,} на руки)".replace(",", " ") if s.gross else ""
            if net >= need:
                ok.append(f"зарплата {s.human()}{note} ≥ {need:,}".replace(",", " "))
            else:
                bad.append(f"зарплата {s.human()}{note} < {need:,}".replace(",", " "))

    # --- график по дням ---
    want_days = [str(x) for x in (f.get("schedule_by_days") or [])]
    if want_days:
        if not v.schedule_days:
            if f.get("if_schedule_unknown", "allow") == "skip":
                bad.append("график не указан")
            else:
                ok.append("график не указан (разрешено)")
        else:
            match = [d for d in v.schedule_days if d in want_days]
            if match:
                ok.append(f"график {', '.join(match)}")
            else:
                bad.append(f"график {', '.join(v.schedule_days)} — не {', '.join(want_days)}")

    # --- часов в день ---
    max_h = f.get("max_hours_per_day")
    if max_h and v.hours_per_day:
        if v.hours_per_day <= int(max_h):
            ok.append(f"{v.hours_per_day} ч в день")
        else:
            bad.append(f"{v.hours_per_day} ч в день > {max_h}")

    # --- время начала/конца ---
    wt = f.get("work_time") or {}
    if wt.get("earliest_start") or wt.get("latest_end"):
        if not v.work_time:
            if wt.get("if_unknown", "allow") == "skip":
                bad.append("время работы не указано")
            else:
                ok.append("время работы не указано (разрешено)")
        else:
            st, en = v.work_time
            span = f"{fmt_minutes(st)}–{fmt_minutes(en)}"
            problems = []
            if wt.get("earliest_start") and st < to_minutes(wt["earliest_start"]):
                problems.append(f"начало раньше {wt['earliest_start']}")
            if wt.get("latest_end") and en > to_minutes(wt["latest_end"]):
                problems.append(f"конец позже {wt['latest_end']}")
            if problems:
                bad.append(f"время {span}: {', '.join(problems)}")
            else:
                ok.append(f"время {span} укладывается")

    # --- формат работы ---
    want_fmt = _lower_list(f.get("work_formats_allowed"))
    if want_fmt and v.work_formats:
        hit = [x for x in v.work_formats if any(w in x for w in want_fmt)]
        if hit:
            ok.append(f"формат: {', '.join(hit)}")
        else:
            bad.append(f"формат {', '.join(v.work_formats)} не подходит")

    # --- опыт ---
    exp_ex = _lower_list(f.get("experience_exclude"))
    if exp_ex and v.experience:
        e = v.experience.lower()
        if any(w in e for w in exp_ex):
            bad.append(f"опыт: {v.experience}")

    return (not bad), ok, bad
