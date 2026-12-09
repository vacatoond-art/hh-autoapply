import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from filters import Blacklist, evaluate  # noqa: E402
from parsers import Vacancy, parse_salary, parse_schedule_days, parse_work_time  # noqa: E402

F = {
    "salary": {"min_by_currency": {"KZT": 700000, "RUR": 150000}, "gross_to_net_ratio": 0.9},
    "schedule_by_days": ["5/2"],
    "max_hours_per_day": 8,
    "work_time": {"earliest_start": "08:30", "latest_end": "18:00"},
    "title_exclude": ["senior"],
    "description_exclude": ["холодные звонки"],
}


def make(**kw):
    base = dict(id="1", url="u", title="Python разработчик", company="ТОО Ромашка",
                salary_text="от 800 000 до 1 000 000 ₸ на руки",
                info_text="График: 5/2\nРабочие часы: 8\nФормат работы: гибрид",
                description="Работа с 9:00 до 18:00. Python, Django.")
    base.update(kw)
    return Vacancy(**base).enrich()


def test_salary():
    s = parse_salary("от 300 000 до 400 000 ₽ за месяц, до вычета налогов")
    assert (s.frm, s.to, s.currency, s.gross) == (300000, 400000, "RUR", True)
    s = parse_salary("до 500 000 ₸ на руки")
    assert (s.frm, s.to, s.currency, s.gross) == (None, 500000, "KZT", False)
    assert parse_salary("Уровень дохода не указан") is None
    assert parse_salary("от 500 ₽ за час").period == "hour"


def test_time():
    assert parse_work_time("с 9 до 18") == (540, 1080)
    assert parse_work_time("график 09:00–18:00") == (540, 1080)
    assert parse_work_time("Режим работы: 8-17, пн-пт") == (480, 1020)
    assert parse_work_time("опыт с 1 до 3 лет") is None
    assert parse_schedule_days("График: 2/2, сменный") == ["2/2"]
    assert parse_schedule_days("", "Пятидневка, офис") == ["5/2"]


def test_pass():
    ok, why, bad = evaluate(make(), F, Blacklist())
    assert ok, bad
    assert any("график 5/2" in x for x in why)


def test_rejects():
    assert not evaluate(make(description="с 10 до 19"), F, Blacklist())[0]
    assert not evaluate(make(info_text="График: 2/2"), F, Blacklist())[0]
    assert not evaluate(make(salary_text="от 500 000 ₸"), F, Blacklist())[0]
    # 750к до вычета × 0.9 = 675к < 700к
    assert not evaluate(make(salary_text="750 000 ₸ до вычета налогов"), F, Blacklist())[0]
    assert not evaluate(make(title="Senior Python"), F, Blacklist())[0]
    assert not evaluate(make(description="холодные звонки с 9 до 18"), F, Blacklist())[0]
    bl = Blacklist(companies={"ромашка"})
    ok, _, bad = evaluate(make(), F, bl)
    assert not ok and "ЧС" in bad[0]


def test_letters_fallback_and_clean():
    import letters
    v = make()
    cfg = {"mode": "claude", "template": "Здравствуйте! {title} в {company}. {name}", "my_name": "Иван",
           "anthropic_api_key": ""}
    text, src = letters.make_letter(v, cfg)
    assert text.startswith("Здравствуйте! Python разработчик") and src.startswith("шаблон")
    assert letters.norm_mode("llm") == "claude"
    assert letters.clean("```\n«Здравствуйте!»\n```") == "Здравствуйте!"


def test_resume_profile():
    import json
    import profile_from_resume as pfr

    # 1) данные из JSON состояния страницы
    state = json.dumps({"resume": {"firstName": {"value": "Айдар"}, "lastName": {"value": "Сериков"},
                        "title": {"value": "Python-разработчик"},
                        "keySkills": {"value": [{"string": "Python"}, {"string": "Django"}, {"string": "python"}]},
                        "skills": {"value": "<p>Делаю API.</p><p>Люблю тесты.</p>"},
                        "salary": {"value": {"amount": 600000, "currency": "KZT"}},
                        "totalExperience": {"value": {"months": 38}}}})
    sg = pfr.suggestions({"id": "abc", "state": state}, {"id": "abc" * 8, "title": "Python-разработчик"},
                         "https://hh.kz")
    p = sg["profile"]
    assert sg["my_name"] == "Айдар Сериков"
    assert p["skills"] == ["Python", "Django"]
    assert "Делаю API." in p["about"] and "Люблю тесты." in p["about"]
    assert sg["salary_min"] == {"KZT": 600000}
    assert p["exp_months"] == 38 and pfr.human_exp(38) == "3 года 2 месяца"
    assert sg["search_url"].startswith("https://hh.kz/search/vacancy?resume=")
    tpl = sg["template"]
    assert "{title}" in tpl and "{name}" in tpl and "3 года 2 месяца" in tpl
    assert tpl.format(title="T", company="C", skills="S", name="N")

    # 2) только data-qa
    raw = {"id": "x", "name": "Иванова Анна Сергеевна", "title": "Бухгалтер",
           "salary": "150 000 ₽ на руки", "skills": ["1С", "Excel"],
           "experience": "Опыт работы 5 лет 1 месяц", "about": "Внимательна к деталям"}
    p = pfr.parse_resume(raw)
    assert p["first_name"] == "Анна" and p["full_name"] == "Анна Иванова"
    assert p["salary"] == (150000, "RUR") and p["exp_months"] == 61
    # 3) только видимый текст
    text = "Менеджер\nОпыт работы 1 год\nООО Ромашка\nКлючевые навыки\nПродажи\nCRM\nОбо мне\nОбщительный\nОбразование\nВуз"
    p = pfr.parse_resume({"full_text": text})
    assert p["skills"] == ["Продажи", "CRM"] and p["about"] == "Общительный" and p["exp_months"] == 12

    # шаблон от нейросети чистится
    assert pfr.safe_template("Привет {title} {oops} {") == "Привет {title} oops"
