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
    "/bl — показать ЧС"
)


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
                return True
            except requests.RequestException as e:
                log.warning("TG send failed: %s", e)
                self.last_error = str(e)
                time.sleep(3)
        return False

    last_error = ""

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
