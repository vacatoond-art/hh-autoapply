"""Работа с hh.ru / hh.kz через браузер (Playwright).

API для соискателей hh закрыл в декабре 2025, поэтому скрипт делает всё
через сайт, как человек: открывает поиск, вакансию, жмёт «Откликнуться».

Селекторы лежат в SELECTORS. Если hh поменяет вёрстку — поправь нужный
селектор в config.yaml в разделе `selectors:`, код трогать не нужно.
"""
from __future__ import annotations

import logging
import random
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

from letters import LetterRejected, make_letter
from parsers import Vacancy

log = logging.getLogger("hh")

SELECTORS = {
    # поиск
    "serp_card": '[data-qa="vacancy-serp__vacancy"]',
    "serp_title": '[data-qa="serp-item__title"]',
    "serp_company": '[data-qa="vacancy-serp__vacancy-employer"]',
    # страница вакансии
    "title": '[data-qa="vacancy-title"]',
    "company": '[data-qa="vacancy-company-name"]',
    "salary": '[data-qa="vacancy-salary"]',
    "experience": '[data-qa="vacancy-experience"]',
    "description": '[data-qa="vacancy-description"]',
    "info": "main",
    "responded": '[data-qa="vacancy-response-link-view-topic"]',
    # отклик
    "respond_btn": '[data-qa="vacancy-response-link-top"]',
    "relocation_confirm": '[data-qa="relocation-warning-confirm"]',
    "popup": '[data-qa="vacancy-response-popup"]',
    "resume_option": '[data-qa="resume-title"]',
    "letter_toggle": '[data-qa="vacancy-response-letter-toggle"]',
    "letter_input": '[data-qa="vacancy-response-popup-form-letter-input"]',
    "popup_submit": '[data-qa="vacancy-response-submit-popup"]',
    "popup_close": '[data-qa="response-popup-close"]',
    "after_letter_input": '[data-qa="vacancy-response-letter-informer"] textarea',
    "after_letter_submit": '[data-qa="vacancy-response-letter-submit"]',
    "questions": '[data-qa="task-body"], [data-qa="employer-asking-for-test"]',
    # резюме
    "resume_link": 'a[href*="/resume/"]',
    "r_name": '[data-qa="resume-personal-name"]',
    "r_title": '[data-qa="resume-block-title-position"]',
    "r_salary": '[data-qa="resume-block-salary"]',
    "r_skills": '[data-qa="skills-table"] [data-qa="bloko-tag__text"], [data-qa="skills-element"]',
    "r_about": '[data-qa="resume-block-skills-content"]',
    "r_experience": '[data-qa="resume-block-experience"]',
    "r_position": '[data-qa="resume-block-experience-position"]',
    # признаки входа (шапка сайта у вошедшего соискателя)
    "logged_in": ('a[href*="/applicant/negotiations"], [data-qa="mainmenu_applicantProfile"], '
                  '[data-qa="mainmenu_myResumes"], [data-qa="mainmenu_vacancyResponses"]'),
    # служебное
    "captcha": '[data-qa="account-captcha-input"], img[src*="captcha"]',
}

LIMIT_PATTERNS = re.compile(r"лимит откликов|не более \d+ откликов|исчерпали лимит", re.I)
DONE_PATTERNS = re.compile(r"Вы откликнулись|Отклик отправлен|Резюме доставлено", re.I)
LETTER_ERROR = re.compile(r"(напиши|добавь|заполни|укажи)\w*[^.]{0,30}письм|письм\w*[^.]{0,30}(не заполн|пуст|нужн)|"
                          r"обязательное поле", re.I)
LETTER_REQUIRED = re.compile(r"письм\w*[^.]{0,40}обязател|обязател\w*[^.]{0,40}письм", re.I)


@dataclass
class ApplyResult:
    status: str            # applied | manual | failed | limit | rejected
    detail: str = ""
    letter: str = ""
    letter_src: str = ""


class CaptchaError(RuntimeError):
    pass


def with_page(url: str, n: int) -> str:
    u = urlparse(url)
    q = dict(parse_qsl(u.query, keep_blank_values=True))
    q["page"] = str(n)
    return urlunparse(u._replace(query=urlencode(q, doseq=True)))


class HH:
    def __init__(self, cfg: dict, notify, stop: threading.Event | None = None):
        self.cfg = cfg
        self.stop = stop or threading.Event()
        self.login_mode = False
        self.base = cfg.get("base_url", "https://hh.ru").rstrip("/")
        self.notify = notify
        self.say = lambda text: None      # строка в журнал приложения (движок подменяет)
        self.S = {**SELECTORS, **(cfg.get("selectors") or {})}
        b = cfg.get("browser") or {}
        self.headless = bool(b.get("headless", False))
        self.profile = str(Path(b.get("profile_dir", "browser_profile")).resolve())
        self.delay = b.get("delay_seconds", [4, 9])
        self.captcha_wait = int(b.get("captcha_wait_minutes", 15))
        self.channel = b.get("channel", "msedge")  # msedge | chrome | chromium
        self.shots_dir = Path(cfg.get("screenshots_dir", "screenshots"))
        self._pw = self.ctx = self.page = None
        # (v, письмо, источник) -> (письмо, источник); может бросить LetterRejected
        self.letter_approver = None

    # ---------- жизненный цикл ----------
    def start(self, headless: bool | None = None):
        self._pw = sync_playwright().start()
        order = [self.channel] + [c for c in ("msedge", "chrome", "chromium") if c != self.channel]
        errors = []
        for ch in order:
            kw = dict(headless=self.headless if headless is None else headless,
                      locale="ru-RU", viewport={"width": 1280, "height": 860},
                      args=["--disable-blink-features=AutomationControlled"])
            if ch != "chromium":
                kw["channel"] = ch
                # без этого Playwright добавляет --no-sandbox, и Edge показывает жёлтую плашку
                kw["chromium_sandbox"] = True
            try:
                self.ctx = self._pw.chromium.launch_persistent_context(self.profile, **kw)
                log.info("Браузер: %s", ch)
                break
            except Exception as e:  # noqa: BLE001
                errors.append(f"{ch}: {str(e).splitlines()[0]}")
        else:
            self._pw.stop()
            raise RuntimeError("Не удалось запустить браузер. Нужен Microsoft Edge или Google Chrome.\n"
                               + "\n".join(errors))
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.page.set_default_timeout(20000)

    def close(self):
        try:
            if self.ctx:
                self.ctx.close()
        except Exception:  # noqa: BLE001
            pass
        finally:
            if self._pw:
                try:
                    self._pw.stop()
                except Exception:  # noqa: BLE001
                    pass
            self._pw = self.ctx = self.page = None

    def pause(self, a: float | None = None, b: float | None = None):
        """Пауза между действиями; прерывается кнопкой «Стоп»."""
        lo, hi = (a, b) if a is not None else self.delay
        self.stop.wait(random.uniform(lo, hi))

    @staticmethod
    def _sleep(a: float, b: float):
        """Короткая пауза внутри отклика — не прерывается, чтобы не оборвать отклик на середине."""
        time.sleep(random.uniform(a, b))

    def goto(self, url: str):
        self.page.goto(url, wait_until="domcontentloaded")
        try:
            self.page.wait_for_load_state("networkidle", timeout=8000)
        except PWTimeout:
            pass
        if not self.login_mode:
            self.check_captcha()

    # ---------- логин / капча ----------
    def _page_logged_in(self, page) -> bool:
        """На странице видна шапка вошедшего соискателя."""
        try:
            if page.is_closed() or "/account/" in page.url or not page.url.startswith("http"):
                return False
            return page.locator(self.S["logged_in"]).count() > 0
        except Exception:  # noqa: BLE001
            return False

    def login_wait(self, timeout_min: int = 15, confirm: threading.Event | None = None) -> bool:
        """Открывает страницу входа и ждёт, пока пользователь войдёт (или закроет окно / нажмёт Стоп).

        Вход замечается по любой вкладке: по ссылкам «Отклики» / «Резюме» в шапке сайта
        или по кнопке «Я вошёл» в приложении (confirm).
        """
        self.login_mode = True
        try:
            self.goto(f"{self.base}/account/login")
            deadline = time.time() + timeout_min * 60
            last_note = time.time()
            while time.time() < deadline:
                pages = [p for p in (self.ctx.pages if self.ctx else []) if not p.is_closed()]
                if not pages:
                    self.say("Окно браузера закрыто — вход не завершён")
                    return False
                hit = next((p for p in pages if self._page_logged_in(p)), None)
                asked = bool(confirm and confirm.is_set())
                if hit or asked:
                    self.page = hit or pages[-1]
                    self.say("Вижу вход в hh, проверяю…" if hit else "Проверяю вход…")
                    if self.is_logged_in():
                        return True
                    if confirm:
                        confirm.clear()
                    self.say("Похоже, вход ещё не выполнен — войди в окне браузера")
                    self.goto(f"{self.base}/account/login")
                if time.time() - last_note > 15:
                    last_note = time.time()
                    urls = ", ".join(p.url.split("?")[0] for p in pages)[:200]
                    log.info("Жду входа, открыто: %s", urls)
                    self.say(f"Жду входа… (в браузере: {urls}). Если уже вошёл — нажми «✅ Я вошёл»")
                if self._idle(2):
                    return False
            return False
        finally:
            self.login_mode = False

    def _idle(self, seconds: float) -> bool:
        """Ждёт, давая Playwright принимать события браузера (адрес, новые вкладки).

        Обычный sleep здесь не подходит: пока поток спит, page.url не обновляется.
        Возвращает True, если нажали «Стоп».
        """
        end = time.time() + seconds
        while time.time() < end:
            if self.stop.is_set():
                return True
            pages = [p for p in (self.ctx.pages if self.ctx else []) if not p.is_closed()]
            try:
                if pages:
                    pages[-1].wait_for_timeout(300)
                else:
                    time.sleep(0.3)
            except Exception:  # noqa: BLE001
                time.sleep(0.3)
        return self.stop.is_set()

    def login_interactive(self):
        """Вход из консоли (main.py login)."""
        print("Войди в hh в открывшемся окне — скрипт сам заметит вход (до 15 минут).")
        ok = self.login_wait()
        print("Вход выполнен и сохранён в профиле" if ok else "Вход не выполнен")

    def is_logged_in(self) -> bool:
        try:
            self.goto(f"{self.base}/applicant/resumes")
        except PWTimeout:
            log.warning("страница резюме грузится слишком долго, проверяю как есть")
        url = self.page.url
        if "/account/login" in url:
            return False
        return "/applicant/resumes" in url or self._page_logged_in(self.page)

    def _captcha_visible(self) -> bool:
        if "captcha" in self.page.url:
            return True
        loc = self.page.locator(self.S["captcha"])
        return loc.count() > 0 and loc.first.is_visible()

    def check_captcha(self):
        if not self._captcha_visible():
            return
        if self.headless:
            raise CaptchaError("hh показал капчу, а браузер запущен без окна (headless)")
        self.notify("🧩 <b>hh показал капчу.</b> Реши её в окне браузера — "
                    f"жду до {self.captcha_wait} мин.")
        deadline = time.time() + self.captcha_wait * 60
        while time.time() < deadline:
            if self._idle(5):
                raise CaptchaError("остановлено во время ожидания капчи")
            if not self._captcha_visible():
                self.notify("✅ Капча пройдена, продолжаю")
                return
        raise CaptchaError("капчу не решили вовремя")

    # ---------- резюме ----------
    def list_resumes(self) -> list[dict]:
        """Резюме пользователя: [{id, title, url, match_url}]."""
        self.goto(f"{self.base}/applicant/resumes")
        out: dict[str, dict] = {}
        links = self.page.locator(self.S["resume_link"])
        for i in range(min(links.count(), 200)):
            a = links.nth(i)
            href = a.get_attribute("href") or ""
            m = re.search(r"/resume/([0-9a-f]{16,})", href)
            if not m or "/edit" in href:
                continue
            rid = m.group(1)
            text = re.sub(r"\s+", " ", a.inner_text()).strip()
            r = out.setdefault(rid, {"id": rid, "title": "", "url": f"{self.base}/resume/{rid}",
                                     "match_url": ""})
            if text and not r["title"] and len(text) < 150:
                r["title"] = text
        # ссылки «подходящие вакансии» на странице резюме
        sl = self.page.locator('a[href*="/search/vacancy"][href*="resume="]')
        for i in range(min(sl.count(), 50)):
            href = sl.nth(i).get_attribute("href") or ""
            m = re.search(r"resume=([0-9a-f]{16,})", href)
            if m and m.group(1) in out and not out[m.group(1)]["match_url"]:
                out[m.group(1)]["match_url"] = href if href.startswith("http") else self.base + href
        return list(out.values())

    def read_resume(self, rid: str) -> dict:
        """Сырые данные резюме: что нашлось на странице. Разбор — в profile_from_resume.py."""
        self.goto(f"{self.base}/resume/{rid}")
        d = {"id": rid, "url": self.page.url}
        for key in ("r_name", "r_title", "r_salary", "r_about", "r_experience"):
            d[key[2:]] = self._text(key)
        d["skills"] = [t.strip() for t in self.page.locator(self.S["r_skills"]).all_inner_texts()
                       if t.strip()]
        d["positions"] = [t.strip() for t in self.page.locator(self.S["r_position"]).all_inner_texts()
                          if t.strip()][:6]
        d["full_text"] = self._text("info")[:20000]
        try:
            d["state"] = self.page.evaluate(
                "() => { const t = document.querySelector('#HH-Lux-InitialState');"
                " return t ? t.textContent || t.innerHTML : ''; }")[:3_000_000]
        except Exception:  # noqa: BLE001
            d["state"] = ""
        return d

    # ---------- поиск ----------
    def search(self, url: str, max_pages: int) -> list[dict]:
        out: list[dict] = []
        for n in range(max_pages):
            self.goto(with_page(url, n))
            cards = self.page.locator(self.S["serp_card"])
            try:
                cards.first.wait_for(timeout=10000)
            except PWTimeout:
                break
            count = cards.count()
            for i in range(count):
                c = cards.nth(i)
                a = c.locator(self.S["serp_title"]).first
                href = a.get_attribute("href") or ""
                m = re.search(r"/vacancy/(\d+)", href)
                if not m:
                    continue
                comp = c.locator(self.S["serp_company"])
                text = c.inner_text()
                out.append({
                    "id": m.group(1),
                    "url": f"{self.base}/vacancy/{m.group(1)}",
                    "title": a.inner_text().strip(),
                    "company": comp.first.inner_text().strip() if comp.count() else "",
                    "applied": bool(DONE_PATTERNS.search(text)),
                })
            if count < 20:
                break
            self.pause(2, 4)
        return out

    # ---------- вакансия ----------
    def _text(self, key: str) -> str:
        loc = self.page.locator(self.S[key])
        return loc.first.inner_text().strip() if loc.count() else ""

    def open_vacancy(self, vid: str) -> Vacancy:
        url = f"{self.base}/vacancy/{vid}"
        self.goto(url)
        v = Vacancy(id=vid, url=url)
        v.title = self._text("title")
        v.salary_text = self._text("salary")
        v.experience = self._text("experience")
        v.description = self._text("description")
        v.info_text = self._text("info")
        comp = self.page.locator(self.S["company"])
        if comp.count():
            v.company = re.sub(r"\s+", " ", comp.first.inner_text()).strip()
            href = comp.first.get_attribute("href") or ""
            if not href:
                link = comp.first.locator("xpath=ancestor-or-self::a[1]")
                href = link.get_attribute("href") if link.count() else ""
            m = re.search(r"/employer/(\d+)", href or "")
            v.employer_id = m.group(1) if m else ""
        responded = self.page.locator(self.S["responded"])
        v.already_applied = responded.count() > 0 or bool(
            DONE_PATTERNS.search(v.info_text[:3000]))
        return v.enrich()

    # ---------- отклик ----------
    def _visible(self, key: str, scope=None):
        loc = (scope or self.page).locator(self.S[key])
        for i in range(loc.count()):
            if loc.nth(i).is_visible():
                return loc.nth(i)
        return None

    def _page_text(self) -> str:
        try:
            return self.page.locator("body").inner_text(timeout=5000)
        except PWTimeout:
            return ""

    def _screenshot(self, vid: str) -> str:
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        p = str(self.shots_dir / f"{vid}_{int(time.time())}.png")
        try:
            self.page.screenshot(path=p, full_page=False)
        except Exception:  # noqa: BLE001
            return ""
        return p

    # поле письма и кнопка отправки: сначала точные data-qa, потом всё, что похоже
    LETTER_FIELDS = ('[data-qa*="letter"] textarea', 'textarea[data-qa*="letter"]',
                     'textarea[name*="letter" i]', 'textarea')
    SUBMIT_BUTTONS = ('[data-qa="vacancy-response-letter-submit"]', 'button[type="submit"]')

    def _first_visible(self, scope, selectors):
        for sel in selectors:
            loc = scope.locator(sel)
            for i in range(min(loc.count(), 10)):
                el = loc.nth(i)
                try:
                    if el.is_visible():
                        return el
                except Exception:  # noqa: BLE001
                    continue
        return None

    def _letter_field(self, scope):
        return self._first_visible(scope, (self.S["letter_input"],) + self.LETTER_FIELDS)

    def _submit_button(self, scope):
        btn = self._first_visible(scope, (self.S["popup_submit"],) + self.SUBMIT_BUTTONS)
        if btn:
            return btn
        loc = scope.get_by_role("button", name=re.compile(r"^(Откликнуться|Отправить)", re.I))
        for i in range(min(loc.count(), 10)):
            if loc.nth(i).is_visible():
                return loc.nth(i)
        return None

    def _type_letter(self, field, text: str):
        field.click()
        field.fill(text)
        try:
            if field.input_value().strip() != text.strip():
                field.fill("")
                field.press_sequentially(text, delay=5)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _field_required(field) -> bool:
        try:
            return bool(field.get_attribute("required") is not None
                        or field.get_attribute("aria-required") == "true")
        except Exception:  # noqa: BLE001
            return False

    def _make_letter(self, v: Vacancy, letter_cfg: dict) -> tuple[str, str]:
        letter, src = make_letter(v, letter_cfg)
        if self.letter_approver:
            letter, src = self.letter_approver(v, letter, src)
        return letter, src

    def apply(self, v: Vacancy, letter_cfg: dict, resume_title: str = "") -> ApplyResult:
        try:
            return self._apply(v, letter_cfg, resume_title)
        except LetterRejected as e:
            close = self._visible("popup_close")
            try:
                if close:
                    close.click()
            except Exception:  # noqa: BLE001
                pass
            return ApplyResult("rejected", e.detail, letter_src=e.status)

    def _apply(self, v: Vacancy, letter_cfg: dict, resume_title: str = "") -> ApplyResult:
        policy = letter_cfg.get("send", "required")  # always | required | never
        if f"/vacancy/{v.id}" not in self.page.url:
            self.goto(v.url)

        btn = self._visible("respond_btn")
        if not btn:
            return ApplyResult("manual", "нет кнопки отклика (возможно, отклик на сайте работодателя)")
        btn.click()
        self._sleep(2, 4)
        self.check_captcha()

        reloc = self._visible("relocation_confirm")
        if reloc:
            reloc.click()
            self._sleep(2, 3)

        body = self._page_text()
        if LIMIT_PATTERNS.search(body):
            return ApplyResult("limit", "hh сообщает о дневном лимите откликов")
        if self._visible("questions"):
            return ApplyResult("manual", "работодатель просит ответить на вопросы / пройти тест")

        # где форма отклика: всплывающее окно или отдельная страница отклика
        form = self._visible("popup")
        if not form:
            form = self._first_visible(self.page, ('[role="dialog"]',))
        on_page = form is None and "vacancy_response" in self.page.url
        if on_page:
            form = self.page.locator("main").first if self.page.locator("main").count() else self.page

        letter, src = "", ""
        if form is not None:
            if resume_title:
                opt = form.locator(self.S["resume_option"], has_text=resume_title)
                if opt.count():
                    opt.first.click()
                    self._sleep(1, 2)
            field = self._letter_field(form)
            if not field and policy != "never":
                tog = self._visible("letter_toggle") or self._first_visible(
                    form, ('button:has-text("Сопроводительное")', 'button:has-text("письмо")'))
                if tog and (policy == "always" or LETTER_REQUIRED.search(form.inner_text())):
                    tog.click()
                    self._sleep(1, 2)
                    field = self._letter_field(form)
            required = bool(LETTER_REQUIRED.search(form.inner_text())) or (
                field is not None and self._field_required(field))
            if required and policy == "never":
                close = self._visible("popup_close")
                if close:
                    close.click()
                return ApplyResult("manual", "обязательно письмо, а письма отключены (letter.send: never)")
            if field is not None and (policy == "always" or required):
                letter, src = self._make_letter(v, letter_cfg)
                self._type_letter(field, letter)
            elif required:
                return ApplyResult("failed", "hh просит письмо, но поле для него не нашлось", letter, src)
            submit = self._submit_button(form)
            if not submit:
                shot = self._screenshot(v.id)
                return ApplyResult("failed", f"не нашёл кнопку отправки отклика (скрин: {shot})",
                                   letter, src)
            submit.click()
            self._sleep(3, 5)

            # hh отклонил отправку и просит письмо — пишем и отправляем ещё раз
            after = self._page_text()
            if not letter and policy != "never" and not DONE_PATTERNS.search(after) \
                    and (LETTER_REQUIRED.search(after) or LETTER_ERROR.search(after)):
                field = self._letter_field(form) or self._letter_field(self.page)
                if field is None:
                    tog = self._visible("letter_toggle")
                    if tog:
                        tog.click()
                        self._sleep(1, 2)
                        field = self._letter_field(self.page)
                if field is not None:
                    letter, src = self._make_letter(v, letter_cfg)
                    self._type_letter(field, letter)
                    submit = self._submit_button(form) or self._submit_button(self.page)
                    if submit:
                        submit.click()
                        self._sleep(3, 5)
        elif policy == "always":
            # быстрый отклик уже ушёл — hh предлагает дописать письмо
            inp = self._visible("after_letter_input")
            if inp:
                try:
                    letter, src = self._make_letter(v, letter_cfg)
                except LetterRejected as e:
                    if e.status == "stop":
                        raise
                    letter = ""   # отклик уже ушёл, просто без письма
                if letter:
                    self._type_letter(inp, letter)
                    sub = self._visible("after_letter_submit")
                    if sub:
                        sub.click()
                        self._sleep(2, 3)

        self.check_captcha()
        body = self._page_text()
        if LIMIT_PATTERNS.search(body):
            return ApplyResult("limit", "hh сообщает о дневном лимите откликов", letter, src)
        if self._visible("responded") or DONE_PATTERNS.search(body):
            return ApplyResult("applied", "", letter, src)
        shot = self._screenshot(v.id)
        why = "hh не принял отклик без письма" if (not letter and LETTER_ERROR.search(body)) \
            else "не увидел подтверждения отклика"
        return ApplyResult("failed", f"{why} (скрин: {shot})", letter, src)
