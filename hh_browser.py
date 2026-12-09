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

from letters import make_letter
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
    # служебное
    "captcha": '[data-qa="account-captcha-input"], img[src*="captcha"]',
}

LIMIT_PATTERNS = re.compile(r"лимит откликов|не более \d+ откликов|исчерпали лимит", re.I)
DONE_PATTERNS = re.compile(r"Вы откликнулись|Отклик отправлен|Резюме доставлено", re.I)
LETTER_REQUIRED = re.compile(r"письм\w*[^.]{0,40}обязател|обязател\w*[^.]{0,40}письм", re.I)


@dataclass
class ApplyResult:
    status: str            # applied | manual | failed | limit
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
        self.S = {**SELECTORS, **(cfg.get("selectors") or {})}
        b = cfg.get("browser") or {}
        self.headless = bool(b.get("headless", False))
        self.profile = str(Path(b.get("profile_dir", "browser_profile")).resolve())
        self.delay = b.get("delay_seconds", [4, 9])
        self.captcha_wait = int(b.get("captcha_wait_minutes", 15))
        self.channel = b.get("channel", "msedge")  # msedge | chrome | chromium
        self.shots_dir = Path(cfg.get("screenshots_dir", "screenshots"))
        self._pw = self.ctx = self.page = None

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
    def login_wait(self, timeout_min: int = 15) -> bool:
        """Открывает страницу входа и ждёт, пока пользователь войдёт (или закроет окно / нажмёт Стоп)."""
        self.login_mode = True
        try:
            self.goto(f"{self.base}/account/login")
            deadline = time.time() + timeout_min * 60
            while time.time() < deadline:
                if self.page is None or self.page.is_closed():
                    return False
                url = self.page.url
                if "/account/" not in url and "captcha" not in url and "oauth" not in url:
                    return self.is_logged_in()
                if self.stop.wait(2):
                    return False
            return False
        finally:
            self.login_mode = False

    def login_interactive(self):
        """Вход из консоли (main.py login)."""
        print("Войди в hh в открывшемся окне — скрипт сам заметит вход (до 15 минут).")
        ok = self.login_wait()
        print("Вход выполнен и сохранён в профиле" if ok else "Вход не выполнен")

    def is_logged_in(self) -> bool:
        self.goto(f"{self.base}/applicant/resumes")
        return "/account/login" not in self.page.url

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
            if self.stop.wait(5):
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

    def apply(self, v: Vacancy, letter_cfg: dict, resume_title: str = "") -> ApplyResult:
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
        if "vacancy_response" in self.page.url or self._visible("questions"):
            return ApplyResult("manual", "работодатель просит ответить на вопросы / пройти тест")

        letter, src = "", ""
        popup = self._visible("popup")
        if popup:
            if resume_title:
                opt = popup.locator(self.S["resume_option"], has_text=resume_title)
                if opt.count():
                    opt.first.click()
                    self._sleep(1, 2)
            required = bool(LETTER_REQUIRED.search(popup.inner_text()))
            if required and policy == "never":
                close = self._visible("popup_close")
                if close:
                    close.click()
                return ApplyResult("manual", "обязательно письмо, а письма отключены (letter.send: never)")
            if policy == "always" or required:
                letter, src = make_letter(v, letter_cfg)
                inp = self._visible("letter_input")
                if not inp:
                    tog = self._visible("letter_toggle")
                    if tog:
                        tog.click()
                        self._sleep(1, 2)
                    inp = self._visible("letter_input")
                if inp:
                    inp.fill(letter)
                elif required:
                    return ApplyResult("failed", "не нашёл поле для письма", letter, src)
            submit = self._visible("popup_submit")
            if not submit:
                return ApplyResult("failed", "не нашёл кнопку отправки в окне отклика",
                                   letter, src)
            submit.click()
            self._sleep(3, 5)
        elif policy == "always":
            # быстрый отклик уже ушёл — hh предлагает дописать письмо
            inp = self._visible("after_letter_input")
            if inp:
                letter, src = make_letter(v, letter_cfg)
                inp.fill(letter)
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
        return ApplyResult("failed", f"не увидел подтверждения отклика (скрин: {shot})", letter, src)
