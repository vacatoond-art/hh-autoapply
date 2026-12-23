"""Движок: поиск → проверка → отклик → Telegram. Используется и приложением, и консолью."""
from __future__ import annotations

import json
import logging
import re
import threading
import time

from filters import evaluate
from letters import LetterRejected, make_letter
from parsers import Vacancy, fmt_minutes
from storage import Store
from telegram_bot import TG, esc

log = logging.getLogger("engine")

_CATS = [("ЧС", "чёрный список"), ("уже откликался", "уже откликался"), ("зарплат", "зарплата"),
         ("валют", "зарплата"), ("график", "график"), ("время", "время работы"),
         ("ч в день", "часов в день"), ("назван", "название"), ("описан", "описание"),
         ("формат", "формат работы"), ("опыт", "опыт")]


def category(reason: str) -> str:
    for k, name in _CATS:
        if k in reason:
            return name
    return reason[:30]


def plain(html_text: str) -> str:
    return re.sub(r"</?(b|i|code)>", "", html_text)


def card(v: Vacancy, head: str, ok: list[str], bad: list[str] | None = None,
         letter: str = "", letter_src: str = "", detail: str = "") -> str:
    meta = []
    if v.schedule_days:
        meta.append(", ".join(v.schedule_days))
    if v.hours_per_day:
        meta.append(f"{v.hours_per_day} ч")
    if v.work_time:
        meta.append(f"{fmt_minutes(v.work_time[0])}–{fmt_minutes(v.work_time[1])}")
    lines = [
        f"{head} <b>{esc(v.title)}</b>",
        f"🏢 {esc(v.company)}",
        f"💰 {esc(v.salary.human() if v.salary else 'не указана')}",
    ]
    if meta:
        lines.append(f"🗓 {esc(' · '.join(meta))}")
    if v.work_formats:
        lines.append(f"📍 {esc(', '.join(v.work_formats))}")
    if ok:
        lines.append("\n<b>Почему подошла:</b>\n" + "\n".join(f"• {esc(x)}" for x in ok))
    if bad:
        lines.append("\n<b>Почему нет:</b>\n" + "\n".join(f"• {esc(x)}" for x in bad))
    if detail:
        lines.append(f"\nℹ️ {esc(detail)}")
    if letter:
        short = letter if len(letter) < 600 else letter[:600] + "…"
        lines.append(f"\n✉️ <b>Письмо ({esc(letter_src)}):</b>\n<i>{esc(short)}</i>")
    elif head.startswith("✅"):
        lines.append("\n✉️ Письмо не отправлялось")
    lines.append(f"\n🔗 {v.url}")
    return "\n".join(lines)


def buttons(v: Vacancy):
    return [[("🚫 ЧС компании", f"bc:{v.id}"), ("🚫 ЧС вакансии", f"bv:{v.id}")]]


class Engine:
    def __init__(self, cfg: dict, store: Store, tg: TG,
                 stop: threading.Event | None = None, on_log=None, on_event=None):
        self.cfg = cfg
        self.store = store
        self.tg = tg
        self.stop = stop or threading.Event()
        self.on_log = on_log or (lambda s: log.info(s))
        self.on_event = on_event or (lambda: None)   # «что-то поменялось в истории»
        self.hh = None
        self.login_confirm = threading.Event()   # кнопка «Я вошёл»

    # ---------- вывод ----------
    def say(self, text: str):
        self.on_log(text)

    def notify(self, html_text: str, btns=None):
        """В Telegram + в лог приложения (первая строка)."""
        self.tg.send(html_text, btns)
        self.say(plain(html_text.split("\n")[0]))

    # ---------- согласование письма ----------
    def approve_letter(self, v: Vacancy, letter: str, src: str, why: list[str]) -> tuple[str, str]:
        """Шлёт письмо в Telegram и ждёт решения. Бросает LetterRejected, если отправлять не надо."""
        lc = self.cfg.get("letter") or {}
        if not lc.get("approve"):
            return letter, src
        if not self.tg or not self.tg.enabled:
            self.say("⚠️ Согласование писем включено, но Telegram не настроен — отправляю без согласования")
            return letter, src
        timeout = max(1, int(lc.get("approve_timeout_min", 30))) * 60
        on_timeout = lc.get("approve_on_timeout", "skip")
        head = card(v, "📝 Согласуй письмо:", why)
        key = f"{v.id}_{int(time.time()) % 1000000}"
        ap = self.tg.ask_letter(key, head, letter)
        if ap is None:
            self.say(f"⚠️ Не удалось прислать письмо в Telegram ({self.tg.last_error}) — "
                     "пропускаю вакансию, вернусь к ней в следующий раз")
            raise LetterRejected("stop", "не удалось прислать письмо на согласование")
        self.say(f"📝 Жду согласования письма в Telegram: {v.title}")
        try:
            while True:
                while not ap.event.is_set():
                    if self.stop.is_set() or (self.hh and self.hh._idle(1)):
                        self.tg.close_letter(ap, f"⏹ Остановлено — отклик на «{esc(v.title)}» не отправлен")
                        raise LetterRejected("stop", "остановлено во время согласования письма")
                    if not self.hh:
                        time.sleep(1)
                    if time.time() - ap.touched > timeout:
                        break
                if not ap.event.is_set():   # время вышло
                    mins = timeout // 60
                    if on_timeout == "send":
                        self.tg.close_letter(ap, f"⌛ Ответа не было {mins} мин — отправил письмо как есть: "
                                                 f"<b>{esc(v.title)}</b>")
                        return ap.text, src
                    self.tg.close_letter(ap, f"⌛ Ответа не было {mins} мин — пропустил "
                                             f"<b>{esc(v.title)}</b>. Можно откликнуться вручную: {v.url}")
                    raise LetterRejected("manual", f"письмо не согласовано за {mins} мин")
                if ap.action == "send":
                    self.tg.close_letter(ap)
                    return ap.text, ("отредактировано тобой" if ap.edited else src)
                if ap.action == "skip":
                    self.tg.close_letter(ap, f"⏭ Пропустил <b>{esc(v.title)}</b>")
                    raise LetterRejected("skipped", "письмо отклонено в Telegram")
                if ap.action == "regen":
                    self.say("🔄 Пишу новый вариант письма…")
                    ap.text, src = make_letter(v, lc)
                    ap.edited = False
                    self.tg.repost_letter(ap, "🔄 <b>Новый вариант письма</b> — " + esc(v.title))
                    continue
                if ap.action == "edited":
                    self.tg.repost_letter(ap, "✏️ <b>Письмо обновлено</b> — " + esc(v.title)
                                          + "\nОтправить так?")
                    continue
                ap.event.clear()
        except LetterRejected:
            raise
        except Exception:
            self.tg.close_letter(ap)
            raise

    # ---------- браузер ----------
    def _open(self, headless: bool | None = None):
        from hh_browser import HH
        self.hh = HH(self.cfg, self.notify, self.stop)
        self.hh.say = self.say
        self.hh.start(headless)

    def _close(self):
        if self.hh:
            self.hh.close()
            self.hh = None

    def login(self) -> bool:
        self.say("Открываю браузер — войди в hh. После входа окно закроется само "
                 "(сначала я прочитаю твоё резюме).")
        ok = False
        try:
            self._open(headless=False)
            ok = self.hh.login_wait(confirm=self.login_confirm)
            if ok:
                self._collect_resumes()
        finally:
            self._close()
        self.store.set_state("logged_in", "1" if ok else "0")
        self.say("✅ Вход в hh выполнен" if ok else "Вход не завершён")
        return ok

    def read_resumes(self) -> str:
        """Отдельно перечитать резюме. Возвращает: resumes_ok | need_login | error"""
        try:
            self._open()
            if not self.hh.is_logged_in():
                self.store.set_state("logged_in", "0")
                self.say("🔑 Не выполнен вход в hh")
                return "need_login"
            return "resumes_ok" if self._collect_resumes() else "error"
        except Exception as e:  # noqa: BLE001
            log.exception("read_resumes")
            self.say(f"⚠️ Не удалось прочитать резюме: {e}")
            return "error"
        finally:
            self._close()

    def _collect_resumes(self) -> bool:
        """Читает все резюме и сохраняет готовые предложения для настроек."""
        from profile_from_resume import suggestions
        try:
            self.say("📄 Читаю твои резюме на hh…")
            resumes = self.hh.list_resumes()
            out = []
            for r in resumes[:5]:
                if self.stop.is_set():
                    break
                raw = self.hh.read_resume(r["id"])
                sug = suggestions(raw, r, self.hh.base)
                out.append(sug)
                p = sug["profile"]
                self.say(f"  • {sug['resume_title'] or r['id']}: навыков {len(p['skills'])}"
                         + (f", опыт {p['exp_months']} мес." if p["exp_months"] else ""))
                self.hh.pause(1, 2)
            if not resumes:
                self.say("Резюме на hh не найдено — создай резюме на сайте, тогда настройки заполнятся сами")
            self.store.set_state("resume_suggestions", json.dumps(out, ensure_ascii=False))
            return bool(out)
        except Exception as e:  # noqa: BLE001
            log.exception("resumes")
            self.say(f"⚠️ Не удалось прочитать резюме: {e}")
            return False

    def run(self, dry: bool = False, repeat: bool = True) -> str:
        """Возвращает: done | stopped | need_login | error"""
        from hh_browser import CaptchaError
        try:
            self._open()
            self.say("Проверяю вход в hh…")
            if not self.hh.is_logged_in():
                self.store.set_state("logged_in", "0")
                self.notify("🔑 Не выполнен вход в hh. Нажми «Войти в hh».")
                return "need_login"
            self.store.set_state("logged_in", "1")
            self.notify(f"🚀 Старт{' (ТЕСТ, без откликов)' if dry else ''}")
            interval = int((self.cfg.get("limits") or {}).get("interval_minutes", 60))
            while not self.stop.is_set():
                if self.store.get_state("paused") != "1":
                    try:
                        within = self.cycle(dry)
                    except CaptchaError as e:
                        self.notify(f"🧩 Остановился: {esc(e)}")
                        within = True
                    wait = interval if within else max(interval, 180)
                else:
                    wait = 1
                if not repeat or self.stop.is_set():
                    break
                self.say(f"Следующий проход через {wait} мин")
                self.stop.wait(wait * 60)
            return "stopped" if self.stop.is_set() else "done"
        except Exception as e:  # noqa: BLE001
            log.exception("run failed")
            self.notify(f"⚠️ Ошибка: {esc(e)}")
            return "error"
        finally:
            self._close()
            try:
                import local_llm
                local_llm.unload()   # освобождаем память встроенной модели
            except Exception:  # noqa: BLE001
                pass

    # ---------- один проход ----------
    def cycle(self, dry: bool) -> bool:
        cfg, store, hh = self.cfg, self.store, self.hh
        limits = cfg.get("limits") or {}
        daily = int(limits.get("daily_max", 150))
        per_run = int(limits.get("per_run_max", 30))
        letter_cfg = cfg.get("letter") or {}
        resume_title = (cfg.get("resume") or {}).get("title", "")
        notify_skipped = (cfg.get("telegram") or {}).get("notify_skipped", "summary")

        done_now, skipped, manual = 0, {}, 0
        stopped_reason = ""
        for s in cfg.get("searches") or []:
            if self.stop.is_set() or done_now >= per_run:
                break
            url = s["url"] if isinstance(s, dict) else s
            pages = int(s.get("max_pages", 3)) if isinstance(s, dict) else 3
            self.say(f"🔍 Поиск: {url}")
            items = hh.search(url, pages)
            fresh = [it for it in items if not it["applied"] and not store.seen(it["id"])]
            self.say(f"На выдаче {len(items)}, новых {len(fresh)}")
            for it in fresh:
                if self.stop.is_set():
                    stopped_reason = "остановлено"
                    break
                if store.get_state("paused") == "1":
                    stopped_reason = "пауза"
                    break
                if not dry and store.applied_today() >= daily:
                    self.notify(f"🛑 Дневной лимит из настроек ({daily}) набран")
                    return False
                if done_now >= per_run:
                    break

                bl = store.blacklist(cfg.get("blacklist") or {})
                pre = Vacancy(id=it["id"], url=it["url"], title=it["title"], company=it["company"])
                reason = bl.check(pre)
                if reason:
                    store.save(pre, "skipped", bad=[reason])
                    skipped["чёрный список"] = skipped.get("чёрный список", 0) + 1
                    continue

                try:
                    v = hh.open_vacancy(it["id"])
                except Exception as e:  # noqa: BLE001
                    self.say(f"Не открылась {it['id']}: {e}")
                    continue
                ok, why, why_not = evaluate(v, cfg.get("filters") or {}, bl)
                if not ok:
                    store.save(v, "skipped", why, why_not)
                    k = category(why_not[0])
                    skipped[k] = skipped.get(k, 0) + 1
                    self.say(f"⏭ {v.title} — {why_not[0]}")
                    if notify_skipped == "each":
                        self.tg.send(card(v, "⏭ Пропустил", why, why_not), buttons(v))
                    self.on_event()
                    hh.pause()
                    continue

                if dry:
                    store.save(v, "dry", why)
                    self.notify(card(v, "🧪 Подошла бы:", why), buttons(v))
                    done_now += 1
                    self.on_event()
                    hh.pause()
                    continue

                hh.letter_approver = (lambda vv, lt, src, _why=why:
                                      self.approve_letter(vv, lt, src, _why))
                res = hh.apply(v, letter_cfg, resume_title)
                hh.letter_approver = None
                if res.status == "rejected":
                    if res.letter_src == "stop":
                        self.say(f"⏹ {v.title} — {res.detail}")
                    elif res.letter_src == "manual":
                        store.save(v, "manual", why, [res.detail])
                        manual += 1
                        self.say(f"✋ {v.title} — {res.detail}")
                    else:
                        store.save(v, "skipped", why, [res.detail])
                        skipped["письмо отклонено"] = skipped.get("письмо отклонено", 0) + 1
                        self.say(f"⏭ {v.title} — {res.detail}")
                    self.on_event()
                    hh.pause()
                    continue
                if res.status == "applied":
                    store.save(v, "applied", why, letter=res.letter)
                    done_now += 1
                    self.notify(card(v, "✅ Откликнулся:", why, letter=res.letter,
                                     letter_src=res.letter_src), buttons(v))
                elif res.status == "manual":
                    store.save(v, "manual", why, [res.detail])
                    manual += 1
                    self.notify(card(v, "✋ Откликнись вручную:", why, detail=res.detail), buttons(v))
                elif res.status == "limit":
                    self.notify("🛑 hh: дневной лимит откликов исчерпан, продолжу позже")
                    return False
                else:
                    store.save(v, "failed", why, [res.detail])
                    self.notify(card(v, "⚠️ Не получилось откликнуться:", why, detail=res.detail),
                                buttons(v))
                self.on_event()
                hh.pause(*limits.get("delay_between_applies", [25, 70]))

        if notify_skipped != "none" and (done_now or skipped or manual):
            top = sorted(skipped.items(), key=lambda x: -x[1])[:8]
            msg = (f"📊 <b>Проход завершён</b>{' (' + stopped_reason + ')' if stopped_reason else ''}\n"
                   f"{'Подошло бы' if dry else 'Откликов'}: {done_now}\n"
                   f"Вручную: {manual}\nПропущено: {sum(skipped.values())}")
            if top:
                msg += "\n" + "\n".join(f"  • {esc(k)} — {n}" for k, n in top)
            msg += f"\nЗа 24 ч откликов: {store.applied_today()}"
            self.notify(msg)
        elif not stopped_reason:
            self.say("Новых подходящих вакансий нет")
        return True
