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


def test_letter_approval_flow(tmp_path, monkeypatch):
    """Письмо на согласование: кнопки, правка ответом, отправка."""
    import threading
    import time
    import telegram_bot
    from engine import Engine
    from letters import LetterRejected
    from parsers import Vacancy
    from storage import Store

    sent = []

    class R:
        ok, status_code, text = True, 200, ""

        def __init__(self, mid):
            self.mid = mid

        def json(self):
            return {"result": {"message_id": self.mid}}

    def fake_post(url, json=None, timeout=None):
        sent.append((url.rsplit("/", 1)[-1], json))
        return R(100 + len(sent))

    monkeypatch.setattr(telegram_bot.requests, "post", fake_post)
    store = Store(str(tmp_path / "t.db"))
    tg = telegram_bot.TG("1:x", "42", store)
    cfg = {"letter": {"approve": True, "approve_timeout_min": 1, "mode": "template",
                      "template": "Шаблон {title}"}}
    eng = Engine(cfg, store, tg)
    v = Vacancy(id="7", url="https://hh.kz/vacancy/7", title="Python", company="ACME", description="")
    chat = {"id": 42, "type": "private"}

    def press(data):
        tg._handle({"callback_query": {"id": "c", "data": data, "message": {"chat": chat}}})

    # 1) правка ответом на письмо, потом «Отправить»
    out = {}
    t = threading.Thread(target=lambda: out.update(r=eng.approve_letter(v, "Черновик", "шаблон", ["ok"])))
    t.start()
    for _ in range(50):
        if tg.approvals:
            break
        time.sleep(0.05)
    ap = next(iter(tg.approvals.values()))
    assert "Черновик" in sent[-1][1]["text"]
    tg._handle({"message": {"chat": chat, "text": "Мой текст",
                            "reply_to_message": {"message_id": ap.msg_ids[0]}}})
    for _ in range(50):
        if ap.msg_ids and "Мой текст" in sent[-1][1].get("text", ""):
            break
        time.sleep(0.05)
    press(f"la:{ap.key}")
    t.join(5)
    assert out["r"] == ("Мой текст", "отредактировано тобой")
    assert not tg.approvals

    # 2) «Пропустить» -> LetterRejected
    err = {}

    def run2():
        try:
            eng.approve_letter(v, "Черновик", "шаблон", ["ok"])
        except LetterRejected as e:
            err["e"] = e
    t = threading.Thread(target=run2)
    t.start()
    for _ in range(50):
        if tg.approvals:
            break
        time.sleep(0.05)
    press(f"ls:{next(iter(tg.approvals))}")
    t.join(5)
    assert err["e"].status == "skipped"

    # 3) согласование выключено — письмо уходит без вопросов
    cfg["letter"]["approve"] = False
    n = len(sent)
    assert eng.approve_letter(v, "X", "шаблон", []) == ("X", "шаблон")
    assert len(sent) == n
