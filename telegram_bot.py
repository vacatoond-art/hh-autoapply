"""Telegram: уведомления + кнопки/команды для чёрного списка, паузы и запуска.

chat_id может быть id личного чата, id группы или канала (-100…) или @имя_канала
(бот должен быть админом канала).
"""
from __future__ import annotations

import html
import logging
import threading
import time

import requests

from storage import Store

log = logging.getLogger("tg")

HELP = (
    "<b>Команды</b>\n"
    "/run — поиск и отклик · /stop — стоп\n"
    "/stats — статистика\n"
    "/pause, /resume — пауза / продолжить\n"
    "/ban_company Название — компания в ЧС\n"
    "/ban_title слово — стоп-слово в названии\n"
    "/ban_word слово — стоп-слово в описании\n"
    "/ban_vacancy 123456 — вакансия в ЧС\n"
    "/unban значение — убрать из ЧС\n"
    "/bl — показать ЧС\n\n"
    "<b>Письма на согласование</b>\n"
    "Под письмом кнопки ✅ Отправить, ✏️ Изменить, 🔄 Переписать, ⏭ Пропустить. "
    "Чтобы поправить письмо, можно просто ответить на него (Reply) новым текстом."
)


class LetterApproval:
    """Письмо, которое ждёт решения в Telegram."""

    def __init__(self, key: str, text: str):
        self.key = key
        self.text = text
        self.action = ""          # send | skip | regen
        self.edited = False
        self.event = threading.Event()
        self.msg_ids: list[int] = []
        self.touched = time.time()  # любое действие продлевает ожидание


def esc(s) -> str:
    return html.escape(str(s or ""), quote=False)


def get_me(token: str) -> dict | None:
    try:
        r = requests.get(f"https://api.telegram.org/bot{token.strip()}/getMe", timeout=10)
        return r.json().get("result") if r.ok else None
    except requests.RequestException:
        return None


class TG:
    def __init__(self, token: str, chat_id: str | int, store: Store,
                 commands: dict | None = None, on_change=None):
        self.token = (token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self.store = store
        self.commands = commands or {}          # {"/run": fn, "/stop": fn}
        self.on_change = on_change or (lambda: None)
        self.enabled = bool(self.token and self.chat_id)
        self.api = f"https://api.telegram.org/bot{self.token}"
        self._offset = 0
        self._stop = threading.Event()
        self._thread = None
        self.seen_chats: dict[str, str] = {}    # id -> название (для кнопки «Найти мой id»)
        self.approvals: dict[str, LetterApproval] = {}
        self._editing: str | None = None        # ключ письма, для которого ждём новый текст
        self._alock = threading.Lock()
        self.last_message_id: int | None = None

    # ---------- отправка ----------
    def send(self, text: str, buttons: list[list[tuple[str, str]]] | None = None,
             chat_id: str | None = None) -> bool:
        target = chat_id or self.chat_id
        if not (self.token and target):
            log.info("TG(off): %s", text.split("\n")[0])
            return False
        payload = {"chat_id": target, "text": text[:4000], "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": [
                [{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
        for _ in range(3):
            try:
                r = requests.post(f"{self.api}/sendMessage", json=payload, timeout=20)
                if r.status_code == 429:
                    time.sleep(r.json().get("parameters", {}).get("retry_after", 5))
                    continue
                if not r.ok:
                    log.warning("TG send error: %s", r.text[:300])
                    self.last_error = r.json().get("description", r.text[:200])
                    return False
                try:
                    self.last_message_id = r.json()["result"]["message_id"]
                except (ValueError, KeyError, TypeError):
                    self.last_message_id = None
                return True
            except requests.RequestException as e:
                log.warning("TG send failed: %s", e)
                self.last_error = str(e)
                time.sleep(3)
        return False

    last_error = ""

    def _call(self, method: str, payload: dict):
        if not self.token:
            return
        try:
            requests.post(f"{self.api}/{method}", json=payload, timeout=15)
        except requests.RequestException as e:
            log.warning("TG %s: %s", method, e)

    # ---------- согласование писем ----------
    @staticmethod
    def _letter_buttons(key: str):
        return [[("✅ Отправить", f"la:{key}"), ("✏️ Изменить", f"le:{key}")],
                [("🔄 Переписать", f"lr:{key}"), ("⏭ Пропустить", f"ls:{key}")]]

    def _post_letter(self, ap: LetterApproval, head_html: str) -> bool:
        text = f"{head_html}\n\n✉️ <b>Письмо:</b>\n{esc(ap.text)}"
        if len(text) > 4000:   # длинное описание вакансии не должно съесть письмо
            text = f"{head_html[:max(200, 3900 - len(esc(ap.text)))]}…\n\n✉️ <b>Письмо:</b>\n{esc(ap.text)}"
        ok = self.send(text, self._letter_buttons(ap.key))
        if ok and self.last_message_id:
            ap.msg_ids.append(self.last_message_id)
        return ok

    def ask_letter(self, key: str, head_html: str, letter: str) -> LetterApproval | None:
        """Присылает письмо с кнопками. None — отправить в Telegram не удалось."""
        ap = LetterApproval(key, letter)
        with self._alock:
            self.approvals[key] = ap
        if not self._post_letter(ap, head_html):
            with self._alock:
                self.approvals.pop(key, None)
            return None
        return ap

    def repost_letter(self, ap: LetterApproval, head_html: str):
        """Показать письмо заново (после правки или нового варианта)."""
        self._clear_buttons(ap)
        ap.action, ap.touched = "", time.time()
        ap.event.clear()
        self._post_letter(ap, head_html)

    def _clear_buttons(self, ap: LetterApproval):
        for mid in ap.msg_ids:
            self._call("editMessageReplyMarkup", {"chat_id": self.chat_id, "message_id": mid,
                                                  "reply_markup": {"inline_keyboard": []}})
        ap.msg_ids.clear()

    def close_letter(self, ap: LetterApproval, note: str = ""):
        """Решение принято (или время вышло) — убираем кнопки, пишем итог."""
        with self._alock:
            self.approvals.pop(ap.key, None)
            if self._editing == ap.key:
                self._editing = None
        self._clear_buttons(ap)
        if note:
            self.send(note)

    def _letter_callback(self, cb: dict, kind: str, key: str):
        with self._alock:
            ap = self.approvals.get(key)
        if not ap:
            self._answer_cb(cb["id"], "Это письмо уже неактуально")
            return
        ap.touched = time.time()
        if kind == "le":
            with self._alock:
                self._editing = key
            self._answer_cb(cb["id"], "Пришли новый текст письма")
            payload = {"chat_id": self.chat_id, "parse_mode": "HTML",
                       "text": "✏️ Пришли новый текст письма одним сообщением — можно скопировать "
                               "письмо выше, поправить и отправить. /cancel — отмена.",
                       "reply_markup": {"force_reply": True, "input_field_placeholder": "Текст письма"}}
            self._call("sendMessage", payload)
            return
        ap.action = {"la": "send", "ls": "skip", "lr": "regen"}[kind]
        self._answer_cb(cb["id"], {"send": "Отправляю отклик", "skip": "Пропускаю",
                                   "regen": "Пишу новый вариант…"}[ap.action])
        self._clear_buttons(ap)
        ap.event.set()

    def _letter_text(self, msg: dict, text: str) -> bool:
        """Новый текст письма: после «Изменить» или ответом (Reply) на письмо."""
        reply_to = (msg.get("reply_to_message") or {}).get("message_id")
        with self._alock:
            ap = None
            if reply_to:
                ap = next((a for a in self.approvals.values() if reply_to in a.msg_ids), None)
            if ap is None and self._editing:
                ap = self.approvals.get(self._editing)
            if ap is None:
                return False
            self._editing = None
        ap.text, ap.edited, ap.action = text.strip(), True, "edited"
        ap.touched = time.time()
        ap.event.set()
        return True

    # ---------- приём ----------
    def start_polling(self):
        if self.token and not self._thread:
            self._thread = threading.Thread(target=self._poll, daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _poll(self):
        while not self._stop.is_set():
            try:
                r = requests.get(f"{self.api}/getUpdates",
                                 params={"offset": self._offset, "timeout": 20}, timeout=30)
                if r.status_code == 409:      # другой опрос ещё не закончился
                    self._stop.wait(3)
                    continue
                for upd in r.json().get("result", []):
                    self._offset = upd["update_id"] + 1
                    if self._stop.is_set():
                        break
                    try:
                        self._handle(upd)
                    except Exception:  # noqa: BLE001
                        log.exception("TG handler error")
            except Exception as e:  # noqa: BLE001
                log.warning("TG poll: %s", e)
                self._stop.wait(5)

    def _mine(self, chat: dict) -> bool:
        cid = str(chat.get("id"))
        title = chat.get("title") or " ".join(
            x for x in (chat.get("first_name"), chat.get("last_name")) if x) or chat.get("username") or cid
        kind = {"private": "личка", "channel": "канал", "group": "группа",
                "supergroup": "группа"}.get(chat.get("type"), chat.get("type", ""))
        self.seen_chats[cid] = f"{title} ({kind})"
        if not self.chat_id:
            return False
        uname = ("@" + chat["username"]).lower() if chat.get("username") else None
        return cid == self.chat_id or (uname is not None and uname == self.chat_id.lower())

    def _answer_cb(self, cb_id: str, text: str):
        try:
            requests.post(f"{self.api}/answerCallbackQuery",
                          json={"callback_query_id": cb_id, "text": text}, timeout=10)
        except requests.RequestException:
            pass

    def _handle(self, upd: dict):
        if "callback_query" in upd:
            cb = upd["callback_query"]
            if not self._mine(cb.get("message", {}).get("chat", {})):
                return
            kind, _, vid = cb.get("data", "").partition(":")
            if kind in ("la", "le", "lr", "ls"):
                self._letter_callback(cb, kind, vid)
                return
            v = self.store.get(vid) or {"id": vid, "company": "", "employer_id": ""}
            if kind == "bc":
                if v.get("employer_id"):
                    self.store.bl_add("employer_ids", v["employer_id"])
                if v.get("company"):
                    self.store.bl_add("companies", v["company"])
                self._answer_cb(cb["id"], f"Компания в ЧС: {v.get('company') or vid}")
                self.send(f"🚫 Компания <b>{esc(v.get('company'))}</b> добавлена в ЧС")
            elif kind == "bv":
                self.store.bl_add("vacancy_ids", vid)
                self._answer_cb(cb["id"], "Вакансия в ЧС")
            self.on_change()
            return

        msg = upd.get("message") or upd.get("channel_post") or {}
        if not msg or not self._mine(msg.get("chat", {})):
            return
        text = (msg.get("text") or "").strip()
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()
        if text and not text.startswith("/") and self._letter_text(msg, text):
            return
        if cmd == "/cancel":
            with self._alock:
                was = self._editing
                self._editing = None
            self.send("Ок, письмо не меняю" if was else "Нечего отменять")
            return
        mapping = {"/ban_company": "companies", "/ban_title": "title_words",
                   "/ban_word": "description_words", "/ban_vacancy": "vacancy_ids"}
        if cmd in self.commands:
            self.commands[cmd]()
        elif cmd in mapping:
            if not arg:
                self.send("Укажи значение после команды")
                return
            self.store.bl_add(mapping[cmd], arg)
            self.send(f"🚫 Добавил в ЧС ({mapping[cmd]}): <b>{esc(arg)}</b>")
            self.on_change()
        elif cmd == "/unban":
            n = self.store.bl_remove(arg)
            self.send(f"Убрал записей: {n}" if n else "Такого в ЧС нет")
            self.on_change()
        elif cmd == "/bl":
            rows = self.store.bl_list()
            self.send("<b>Чёрный список:</b>\n" + "\n".join(
                f"• {k}: {esc(v)}" for k, v in rows) if rows else "Чёрный список пуст")
        elif cmd == "/pause":
            self.store.set_state("paused", "1")
            self.send("⏸ Пауза. /resume — продолжить")
            self.on_change()
        elif cmd == "/resume":
            self.store.set_state("paused", "0")
            self.send("▶️ Продолжаю")
            self.on_change()
        elif cmd == "/stats":
            s = self.store.stats()
            self.send("<b>Статистика</b>\n"
                      f"Откликов за 24 ч: {self.store.applied_today()}\n"
                      f"Всего откликов: {s.get('applied', 0)}\n"
                      f"Пропущено: {s.get('skipped', 0)}\n"
                      f"Нужно вручную: {s.get('manual', 0)}\n"
                      f"Ошибок: {s.get('failed', 0)}")
        elif cmd in ("/start", "/help"):
            self.send(HELP)
