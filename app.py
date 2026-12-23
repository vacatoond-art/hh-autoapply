"""Автоотклик hh — Windows-приложение (PySide6).

Крестик сворачивает в трей, полностью закрыть: трей → «Выход».
"""
from __future__ import annotations

import json
import logging
import logging.handlers
import os
import shutil
import sys
import threading
from datetime import datetime
from pathlib import Path

# в собранном exe без консоли stdout/stderr = None — любой print упал бы
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

from PySide6.QtCore import QObject, QThread, QTime, QTimer, QUrl, Qt, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtGui import (QAction, QColor, QDesktopServices, QFont, QIcon, QPainter, QPixmap)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QListWidget, QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QRadioButton,
    QScrollArea, QSpinBox, QSystemTrayIcon, QTableWidget, QTableWidgetItem, QTabWidget,
    QTimeEdit, QVBoxLayout, QWidget,
)

import appconfig
import letters
import local_llm
import profile_from_resume as pfr
import updater
from engine import Engine
from storage import Store
from telegram_bot import TG, get_me

log = logging.getLogger("app")
IPC_NAME = "HHAutoApply-ipc"
MUTEX_NAME = "HHAutoApplyMutex"   # по нему установщик понимает, что программа запущена

STATUS_RU = {"applied": "✅ Откликнулся", "manual": "✋ Вручную", "skipped": "⏭ Пропущено",
             "failed": "⚠️ Ошибка", "dry": "🧪 Тест"}
BL_KINDS = [("Компания", "companies"), ("Слово в названии", "title_words"),
            ("Слово в описании", "description_words"), ("ID вакансии", "vacancy_ids"),
            ("ID работодателя", "employer_ids")]
BL_RU = {v: k for k, v in BL_KINDS}
SCHEDULES = ["5/2", "2/2", "6/1", "4/3", "3/3", "1/3"]
FORMATS = ["удалённо", "гибрид", "на месте работодателя", "разъездной"]
EXPERIENCE = ["не требуется", "1–3 года", "3–6 лет", "более 6 лет"]
ALLOW_SKIP = [("Всё равно откликаться", "allow"), ("Пропускать", "skip")]


# ───────────────────────── мелкие помощники ─────────────────────────
def split_csv(text: str) -> list[str]:
    return [x.strip() for x in text.replace(";", ",").split(",") if x.strip()]


def join_csv(items) -> str:
    return ", ".join(str(x) for x in (items or []))


def combo(items: list[tuple[str, str]]) -> QComboBox:
    c = QComboBox()
    for label, val in items:
        c.addItem(label, val)
    return c


def set_combo(c: QComboBox, value):
    i = c.findData(value)
    c.setCurrentIndex(i if i >= 0 else 0)


def spin(lo: int, hi: int, step: int = 1, suffix: str = "") -> QSpinBox:
    s = QSpinBox()
    s.setRange(lo, hi)
    s.setSingleStep(step)
    s.setGroupSeparatorShown(True)
    if suffix:
        s.setSuffix(suffix)
    return s


def hint(text: str) -> QLabel:
    lb = QLabel(text)
    lb.setWordWrap(True)
    lb.setOpenExternalLinks(True)
    lb.setStyleSheet("color: palette(placeholder-text);")
    return lb


def make_icon() -> QIcon:
    ico = appconfig.resource("icon.ico")
    if os.path.exists(ico):
        return QIcon(ico)
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor("#3b5bdb"))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(2, 2, 60, 60, 14, 14)
    p.setPen(QColor("white"))
    f = QFont("Segoe UI", 22)
    f.setBold(True)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "АО")
    p.end()
    return QIcon(pm)


class Bridge(QObject):
    """Сигналы из фоновых потоков (браузер, Telegram) в окно."""
    log = Signal(str)
    changed = Signal()
    run_req = Signal()
    stop_req = Signal()


class Worker(QThread):
    result = Signal(str)

    def __init__(self, fn):
        super().__init__()
        self.fn = fn

    def run(self):
        try:
            self.result.emit(str(self.fn()))
        except Exception as e:  # noqa: BLE001
            log.exception("worker")
            self.result.emit(f"error: {e}")


# ───────────────────────── мастер Telegram ─────────────────────────
class TelegramWizard(QDialog):
    def __init__(self, parent, store: Store, token: str = "", chat_id: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Подключение Telegram")
        self.setMinimumWidth(560)
        self.store = store
        self.tg: TG | None = None

        lay = QVBoxLayout(self)

        def label(html: str) -> QLabel:
            lb = QLabel(html)
            lb.setWordWrap(True)
            lb.setOpenExternalLinks(True)
            lay.addWidget(lb)
            return lb
        label("<h3>Куда присылать отчёты об откликах</h3>")

        label("<b>1.</b> Открой <a href='https://t.me/BotFather'>@BotFather</a>, "
              "отправь <code>/newbot</code> и вставь сюда токен бота:")
        row = QHBoxLayout()
        self.token = QLineEdit(token)
        self.token.setPlaceholderText("123456789:AA…")
        self.btn_connect = QPushButton("Подключить")
        row.addWidget(self.token)
        row.addWidget(self.btn_connect)
        lay.addLayout(row)
        self.bot_status = label("")

        label("<b>2.</b> Напиши своему боту <code>/start</code>. "
              "Для канала: добавь бота админом и опубликуй любой пост. "
              "Потом нажми «Найти» (или подожди — найдётся само).")
        row2 = QHBoxLayout()
        self.chat = QComboBox()
        self.chat.setEditable(True)
        self.chat.lineEdit().setPlaceholderText("id чата, -100… или @имя_канала")
        if chat_id:
            self.chat.setEditText(chat_id)
        self.btn_find = QPushButton("Найти")
        row2.addWidget(self.chat, 1)
        row2.addWidget(self.btn_find)
        lay.addLayout(row2)
        self.find_status = label("")

        label("<b>3.</b> Проверь:")
        self.btn_test = QPushButton("Отправить тестовое сообщение")
        lay.addWidget(self.btn_test)
        self.test_status = label("")

        bb = QDialogButtonBox()
        self.btn_ok = bb.addButton("Готово", QDialogButtonBox.ButtonRole.AcceptRole)
        bb.addButton("Позже", QDialogButtonBox.ButtonRole.RejectRole)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        self.btn_connect.clicked.connect(self.connect_bot)
        self.btn_find.clicked.connect(self.find_chats)
        self.btn_test.clicked.connect(self.send_test)
        self.find_timer = QTimer(self)
        self.find_timer.timeout.connect(lambda: self.find_chats(silent=True))
        if token:
            QTimer.singleShot(100, self.connect_bot)

    def connect_bot(self):
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        me = get_me(self.token.text())
        QApplication.restoreOverrideCursor()
        if not me:
            self.bot_status.setText("❌ Токен не подошёл (или нет интернета)")
            return
        self.bot_status.setText(f"✅ Бот <b>@{me.get('username')}</b> подключён. "
                                f"<a href='https://t.me/{me.get('username')}'>Открыть бота</a>")
        self.bot_status.setOpenExternalLinks(True)
        if self.tg:
            self.tg.stop()
        self.tg = TG(self.token.text(), "", self.store)
        self.tg.start_polling()
        self.find_timer.start(3000)

    def find_chats(self, silent: bool = False):
        if not self.tg:
            if not silent:
                self.find_status.setText("Сначала подключи бота (шаг 1)")
            return
        typed = self.chat.currentText()
        known = {self.chat.itemData(i) for i in range(self.chat.count())}
        for cid, title in self.tg.seen_chats.items():
            if cid not in known:
                self.chat.addItem(f"{title} — {cid}", cid)
        if self.chat.count():
            if not typed or (silent and self.chat.count() == 1):
                self.chat.setCurrentIndex(self.chat.count() - 1)
            self.find_status.setText(f"Найдено чатов: {self.chat.count()} — выбери нужный")
        elif not silent:
            self.find_status.setText("Пока никто не писал боту. Отправь ему /start и нажми снова.")

    def chat_id(self) -> str:
        t = self.chat.currentText().strip()
        return t.split("—")[-1].strip() if "—" in t else t

    def send_test(self):
        t = TG(self.token.text(), self.chat_id(), self.store)
        ok = t.send("👋 Автоотклик hh подключён. Сюда будут приходить отклики.\n/help — команды")
        self.test_status.setText("✅ Отправлено — проверь Telegram" if ok
                                 else f"❌ Не отправилось: {t.last_error}")

    def done(self, r):
        self.find_timer.stop()
        if self.tg:
            self.tg.stop()
        super().done(r)


# ───────────────────────── окно «Нейросеть» ─────────────────────────
class DownloadWorker(QThread):
    progress = Signal(object, object)
    done = Signal(str)

    def __init__(self):
        super().__init__()
        self.stop = threading.Event()

    def run(self):
        try:
            local_llm.download(lambda d, t: self.progress.emit(d, t), self.stop)
            self.done.emit("ok")
        except local_llm.Cancelled:
            self.done.emit("cancel")
        except Exception as e:  # noqa: BLE001
            log.exception("download")
            self.done.emit(f"Ошибка: {e}")


class UpdateWorker(QThread):
    """Проверка обновления и, если есть новая версия, скачивание установщика."""
    progress = Signal(object, object)
    done = Signal(object)

    def run(self):
        try:
            info = updater.check()
            cur = appconfig.app_version()
            if not info:
                self.done.emit({"state": "error", "msg": "в последнем релизе нет установщика"})
                return
            if not updater.is_newer(info["version"], cur):
                self.done.emit({"state": "latest", "info": info})
                return
            if not updater.can_self_install():
                self.done.emit({"state": "portable", "info": info})
                return
            path = updater.download(info, lambda d, t: self.progress.emit(d, t))
            self.done.emit({"state": "ready", "info": info, "path": str(path)})
        except Exception as e:  # noqa: BLE001
            log.warning("update check: %s", e)
            self.done.emit({"state": "error", "msg": str(e)[:200]})


class AIDialog(QDialog):
    """Выбор: шаблон / встроенная модель / Claude API. Скачивание модели, ввод и проверка ключа."""

    def __init__(self, parent, letter_cfg: dict):
        super().__init__(parent)
        self.setWindowTitle("Нейросеть для сопроводительных писем")
        self.setMinimumSize(660, 780)
        self.cfg = dict(letter_cfg)
        self.dl: DownloadWorker | None = None
        self.test_worker: Worker | None = None
        lay = QVBoxLayout(self)

        self.rb_tpl = QRadioButton("Без нейросети — по шаблону")
        self.rb_local = QRadioButton("Встроенная нейросеть — бесплатно, работает на этом компьютере")
        self.rb_claude = QRadioButton("Claude API — пишет лучше, нужен свой ключ (платно, доли цента за письмо)")
        grp = QButtonGroup(self)
        for rb in (self.rb_tpl, self.rb_local, self.rb_claude):
            grp.addButton(rb)
            lay.addWidget(rb)

        # --- встроенная ---
        self.g_local = QGroupBox(f"Встроенная модель: {local_llm.MODEL_NAME}")
        gl = QVBoxLayout(self.g_local)
        gl.addWidget(hint(f"Скачивается один раз ({local_llm.MODEL_SIZE_HUMAN}), потом работает без интернета "
                          "и без ключей. Нужно ~4 ГБ свободной памяти. Одно письмо пишется 20–60 секунд, "
                          "качество проще, чем у Claude, но для сопроводительных писем хватает."))
        self.lbl_local = QLabel()
        gl.addWidget(self.lbl_local)
        self.pb = QProgressBar()
        self.pb.setVisible(False)
        gl.addWidget(self.pb)
        row = QHBoxLayout()
        self.b_dl = QPushButton("Скачать модель")
        self.b_del = QPushButton("Удалить модель")
        row.addWidget(self.b_dl)
        row.addWidget(self.b_del)
        row.addStretch()
        gl.addLayout(row)
        lay.addWidget(self.g_local)

        # --- Claude ---
        self.g_claude = QGroupBox("Claude API")
        cl = QVBoxLayout(self.g_claude)
        fl = QFormLayout()
        cl.addWidget(hint("Ключ создаётся в консоли Anthropic: "
                       "<a href='https://console.anthropic.com/settings/keys'>console.anthropic.com → API keys</a>. "
                       "Баланс пополняется там же (Billing). API работает из Казахстана, "
                       "из России — нет. Ключ хранится только на этом компьютере."))
        cl.addLayout(fl)
        krow = QHBoxLayout()
        self.ed_key = QLineEdit(self.cfg.get("anthropic_api_key", ""))
        self.ed_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_key.setPlaceholderText("sk-ant-…")
        self.chk_show = QCheckBox("показать")
        self.chk_show.toggled.connect(lambda on: self.ed_key.setEchoMode(
            QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password))
        krow.addWidget(self.ed_key, 1)
        krow.addWidget(self.chk_show)
        fl.addRow("Ключ:", krow)
        self.cb_model = combo(letters.CLAUDE_MODELS)
        set_combo(self.cb_model, self.cfg.get("model", "claude-haiku-5-5"))
        fl.addRow("Модель:", self.cb_model)
        crow = QHBoxLayout()
        self.b_check = QPushButton("Проверить ключ")
        self.lbl_check = QLabel()
        crow.addWidget(self.b_check)
        crow.addWidget(self.lbl_check, 1)
        fl.addRow("", crow)
        lay.addWidget(self.g_claude)

        # --- пробное письмо ---
        trow = QHBoxLayout()
        self.b_test = QPushButton("✉️ Написать пробное письмо")
        self.lbl_test = QLabel()
        trow.addWidget(self.b_test)
        trow.addWidget(self.lbl_test, 1)
        lay.addLayout(trow)
        self.out = QPlainTextEdit()
        self.out.setReadOnly(True)
        self.out.setPlaceholderText("Здесь появится пример письма на тестовую вакансию «Python-разработчик»")
        self.out.setMinimumHeight(140)
        lay.addWidget(self.out)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Save).setText("Сохранить")
        bb.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        mode = letters.norm_mode(self.cfg.get("mode"))
        {"local": self.rb_local, "claude": self.rb_claude}.get(mode, self.rb_tpl).setChecked(True)
        for rb in (self.rb_tpl, self.rb_local, self.rb_claude):
            rb.toggled.connect(self._sync)
        self.b_dl.clicked.connect(self._download)
        self.b_del.clicked.connect(self._delete)
        self.b_check.clicked.connect(self._check)
        self.b_test.clicked.connect(self._test)
        self._refresh_local()
        self._sync()

    def mode(self) -> str:
        return "local" if self.rb_local.isChecked() else "claude" if self.rb_claude.isChecked() else "template"

    def result_cfg(self) -> dict:
        return {"mode": self.mode(), "anthropic_api_key": self.ed_key.text().strip(),
                "model": self.cb_model.currentData()}

    def _sync(self):
        self.g_local.setEnabled(self.rb_local.isChecked())
        self.g_claude.setEnabled(self.rb_claude.isChecked())

    def _refresh_local(self):
        busy = bool(self.dl and self.dl.isRunning())
        if not local_llm.runtime_available():
            self.lbl_local.setText("⚠️ В этой сборке нет движка llama.cpp — встроенная модель недоступна.")
            self.b_dl.setEnabled(False)
            self.b_del.setEnabled(local_llm.is_downloaded())
            return
        if busy:
            return
        if local_llm.is_downloaded():
            self.lbl_local.setText("✅ Модель скачана и готова к работе")
            self.b_dl.setEnabled(False)
            self.b_dl.setText("Скачать модель")
            self.b_del.setEnabled(True)
        else:
            part = local_llm.model_path().with_suffix(".part")
            self.lbl_local.setText("Модель не скачана" + (" (есть недокачанный файл — продолжу с места остановки)"
                                                          if part.exists() else ""))
            self.b_dl.setEnabled(True)
            self.b_del.setEnabled(part.exists())

    def _download(self):
        if self.dl and self.dl.isRunning():
            self.dl.stop.set()
            return
        self.dl = DownloadWorker()
        self.dl.progress.connect(self._on_progress)
        self.dl.done.connect(self._on_done)
        self.pb.setVisible(True)
        self.pb.setRange(0, 0)
        self.b_dl.setText("Остановить")
        self.b_del.setEnabled(False)
        self.lbl_local.setText("Скачиваю…")
        self.dl.start()

    def _on_progress(self, done, total):
        if total:
            self.pb.setRange(0, 1000)
            self.pb.setValue(int(done * 1000 / total))
            self.lbl_local.setText(f"Скачиваю… {done / 1e9:.2f} из {total / 1e9:.2f} ГБ")

    def _on_done(self, res: str):
        self.pb.setVisible(False)
        self.b_dl.setText("Скачать модель")
        if res.startswith("Ошибка"):
            QMessageBox.warning(self, "Скачивание", res + "\n\nМожно нажать «Скачать» ещё раз — "
                                "загрузка продолжится с места остановки.")
        self._refresh_local()

    def _delete(self):
        if QMessageBox.question(self, "Удалить модель", "Удалить скачанную модель (освободит ~2,5 ГБ)?") \
                == QMessageBox.StandardButton.Yes:
            local_llm.delete_model()
            self._refresh_local()

    def _check(self):
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        ok, msg = letters.check_claude_key(self.ed_key.text(), self.cb_model.currentData())
        QApplication.restoreOverrideCursor()
        self.lbl_check.setText(("✅ " if ok else "❌ ") + msg)

    def _test(self):
        if self.test_worker and self.test_worker.isRunning():
            return
        from parsers import Vacancy
        parent_cfg = self.parent().cfg["letter"] if self.parent() else {}
        cfg = {**parent_cfg, **self.result_cfg()}
        v = Vacancy(id="0", url="", title="Python-разработчик (backend)", company="ТОО «Пример»",
                    description=("Ищем backend-разработчика. Требования: Python 3, Django или FastAPI, "
                                 "PostgreSQL, Docker, опыт от 2 лет. Будет плюсом: Redis, Celery. "
                                 "Задачи: разработка API для мобильного приложения, оптимизация запросов. "
                                 "График 5/2 с 9:00 до 18:00, гибрид."))
        self.lbl_test.setText("Пишу… (встроенной модели нужно до минуты)" if cfg["mode"] == "local" else "Пишу…")
        self.b_test.setEnabled(False)
        self.test_worker = Worker(lambda: "\n".join(reversed(letters.make_letter(v, cfg))))
        self.test_worker.result.connect(self._on_test)
        self.test_worker.start()

    def _on_test(self, res: str):
        src, _, text = res.partition("\n")
        self.out.setPlainText(text)
        self.lbl_test.setText(f"Написано: {src}")
        self.b_test.setEnabled(True)

    def done(self, r):
        if self.dl and self.dl.isRunning():
            if QMessageBox.question(self, "Скачивание", "Модель ещё качается. Остановить загрузку?") \
                    != QMessageBox.StandardButton.Yes:
                return
            self.dl.stop.set()
            self.dl.wait(5000)
        if self.test_worker and self.test_worker.isRunning():
            self.test_worker.wait(120000)
        super().done(r)


class ResumeDialog(QDialog):
    """Резюме с hh → имя, навыки, «о себе», шаблон, поиск, зарплата. Одна кнопка «Применить»."""

    def __init__(self, parent, sugs: list[dict], letter_cfg: dict, cur_salary: dict):
        super().__init__(parent)
        self.setWindowTitle("Настройка по резюме с hh")
        self.setMinimumSize(700, 760)
        self.sugs = sugs
        self.letter_cfg = letter_cfg
        self.cur_salary = cur_salary
        self.ai: Worker | None = None
        self.improved: dict[int, dict] = {}
        lay = QVBoxLayout(self)
        lay.addWidget(hint("<b>Я прочитал твоё резюме на hh</b> и заполнил всё сам. "
                           "Проверь, при желании поправь, и нажми «Применить»."))
        fl = QFormLayout()
        self.cb = QComboBox()
        for i, sg in enumerate(sugs):
            self.cb.addItem(sg.get("resume_title") or f"Резюме {i + 1}", i)
        if len(sugs) > 1:
            fl.addRow("Резюме для откликов:", self.cb)
        else:
            self.cb.setVisible(False)
        self.ed_name = QLineEdit()
        self.ed_skills = QLineEdit()
        self.ed_about = QPlainTextEdit()
        self.ed_about.setMinimumHeight(110)
        self.ed_tpl = QPlainTextEdit()
        self.ed_tpl.setMinimumHeight(130)
        fl.addRow("Имя (подпись):", self.ed_name)
        fl.addRow("Навыки:", self.ed_skills)
        fl.addRow("О себе:", self.ed_about)
        fl.addRow("Шаблон письма:", self.ed_tpl)
        lay.addLayout(fl)
        arow = QHBoxLayout()
        self.lbl_ai = QLabel()
        self.lbl_ai.setWordWrap(True)
        self.b_ai = QPushButton("✨ Переписать нейросетью")
        arow.addWidget(self.lbl_ai, 1)
        arow.addWidget(self.b_ai)
        lay.addLayout(arow)
        self.chk_search = QCheckBox("Искать вакансии, которые hh сам подбирает под это резюме")
        self.chk_search.setChecked(True)
        self.chk_salary = QCheckBox()
        lay.addWidget(self.chk_search)
        lay.addWidget(self.chk_salary)
        bb = QDialogButtonBox()
        bb.addButton("Применить", QDialogButtonBox.ButtonRole.AcceptRole)
        bb.addButton("Не сейчас", QDialogButtonBox.ButtonRole.RejectRole)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.cb.currentIndexChanged.connect(self._fill)
        self.b_ai.clicked.connect(self._improve)
        self._fill()
        ok, _ = letters.ai_ready(letter_cfg)
        if ok:
            QTimer.singleShot(200, self._improve)

    def cur(self) -> dict:
        i = self.cb.currentData() or 0
        return self.improved.get(i) or self.sugs[i]

    def _fill(self):
        sg = self.cur()
        self.ed_name.setText(sg.get("my_name", ""))
        self.ed_skills.setText(join_csv(sg.get("my_skills")))
        self.ed_about.setPlainText(sg.get("about", ""))
        self.ed_tpl.setPlainText(sg.get("template", ""))
        mins = sg.get("salary_min") or {}
        if mins:
            cur, amount = next(iter(mins.items()))
            sym = {"KZT": "₸", "RUR": "₽", "USD": "$"}.get(cur, cur)
            amount_s = f"{int(amount):,}".replace(",", " ")
            self.chk_salary.setText(f"Не откликаться, если зарплата ниже желаемой из резюме: {amount_s} {sym}")
            self.chk_salary.setChecked(not self.cur_salary.get(cur))
            self.chk_salary.setVisible(cur in ("KZT", "RUR", "USD"))
        else:
            self.chk_salary.setVisible(False)
            self.chk_salary.setChecked(False)
        ok, why = letters.ai_ready(self.letter_cfg)
        if self.ai and self.ai.isRunning():
            return
        if sg.get("source") == "нейросеть":
            self.lbl_ai.setText("✅ «О себе» и шаблон написаны нейросетью")
        elif ok:
            self.lbl_ai.setText("Собрано по правилам. Нейросеть может написать живее.")
        else:
            self.lbl_ai.setText(f"Собрано по правилам ({why}). Включить нейросеть: вкладка «Письмо» → "
                                "«🤖 Нейросеть…».")
        self.b_ai.setEnabled(ok)

    def _improve(self):
        if self.ai and self.ai.isRunning():
            return
        i = self.cb.currentData() or 0
        base = dict(self.sugs[i])
        base["my_name"], base["my_skills"] = self.ed_name.text(), split_csv(self.ed_skills.text())
        self.b_ai.setEnabled(False)
        self.lbl_ai.setText("✨ Нейросеть пишет «О себе» и шаблон… (встроенной — до пары минут)")

        def job():
            try:
                return json.dumps({"ok": True, "i": i, "res": pfr.ai_improve(base, self.letter_cfg)},
                                  ensure_ascii=False)
            except Exception as e:  # noqa: BLE001
                log.warning("ai_improve: %s", e)
                return json.dumps({"ok": False, "err": str(e)}, ensure_ascii=False)
        self.ai = Worker(job)
        self.ai.result.connect(self._on_ai)
        self.ai.start()

    def _on_ai(self, res: str):
        try:
            d = json.loads(res)
        except ValueError:
            d = {"ok": False, "err": res}
        if d.get("ok"):
            self.improved[d["i"]] = d["res"]
            if (self.cb.currentData() or 0) == d["i"]:
                self.ed_about.setPlainText(d["res"]["about"])
                self.ed_tpl.setPlainText(d["res"]["template"])
            self.lbl_ai.setText("✅ «О себе» и шаблон написаны нейросетью")
        else:
            self.lbl_ai.setText(f"Нейросеть не справилась ({d.get('err', '')[:120]}) — оставил вариант по правилам")
        self.b_ai.setEnabled(True)

    def result_data(self) -> dict:
        sg = self.cur()
        return {"resume_title": sg.get("resume_title", ""), "my_name": self.ed_name.text().strip(),
                "my_skills": split_csv(self.ed_skills.text()),
                "about": self.ed_about.toPlainText().strip(),
                "template": pfr.safe_template(self.ed_tpl.toPlainText()),
                "search_url": sg.get("search_url") if self.chk_search.isChecked() else "",
                "salary_min": (sg.get("salary_min") or {}) if self.chk_salary.isChecked() else {}}

    def done(self, r):
        if self.ai and self.ai.isRunning():
            self.lbl_ai.setText("Жду, пока нейросеть допишет…")
            QApplication.processEvents()
            self.ai.wait(180000)
        super().done(r)


# ───────────────────────── главное окно ─────────────────────────
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.cfg = appconfig.load()
        self.store = Store(self.cfg["db_path"])
        self._migrate_blacklist()
        self.bridge = Bridge()
        self.bridge.log.connect(self.log)
        self.bridge.changed.connect(self.refresh_live)
        self.bridge.run_req.connect(self.start_run)
        self.bridge.stop_req.connect(self.stop)
        self.tg: TG | None = None
        self.worker: Worker | None = None
        self.engine: Engine | None = None
        self.stop_event = threading.Event()
        self.quitting = False
        self.tray_hint_shown = False
        self.job = ""
        self.upd_worker: UpdateWorker | None = None
        self.upd_ready: dict | None = None
        self.upd_manual = False
        self.upd_postponed: set[str] = set()
        self.install_after_run = False

        self.setWindowTitle(f"{appconfig.APP_TITLE} {appconfig.app_version()}")
        self.setWindowIcon(make_icon())
        self.resize(980, 720)
        self._build()
        self._build_tray()
        self.load_form()
        self.restart_tg()
        self.refresh_live()
        self.set_busy(None)

        t = QTimer(self)
        t.timeout.connect(self.refresh_live)
        t.start(30000)

        # обновления: первая проверка вскоре после запуска, дальше раз в 6 часов
        cur = appconfig.app_version()
        prev = self.store.get_state("app_version")
        if prev and prev != cur:
            self.log(f"✅ Программа обновлена до версии {cur}")
            QTimer.singleShot(1500, lambda: self.tray.showMessage(
                appconfig.APP_TITLE, f"Программа обновлена до версии {cur}",
                QSystemTrayIcon.MessageIcon.Information, 5000))
        self.store.set_state("app_version", cur)
        QTimer.singleShot(8000, lambda: self.check_updates(manual=False))
        ut = QTimer(self)
        ut.timeout.connect(lambda: self.check_updates(manual=False))
        ut.start(6 * 3600 * 1000)

    # ---------- построение UI ----------
    def _build(self):
        central = QWidget()
        root = QVBoxLayout(central)

        top = QHBoxLayout()
        self.status = QLabel()
        f = self.status.font()
        f.setPointSize(f.pointSize() + 3)
        f.setBold(True)
        self.status.setFont(f)
        self.stats = QLabel()
        top.addWidget(self.status, 1)
        top.addWidget(self.stats)
        root.addLayout(top)

        btns = QHBoxLayout()
        self.btn_login = QPushButton("🔑 Войти в hh")
        self.btn_run = QPushButton("🔍 Поиск и отклик")
        self.btn_stop = QPushButton("⏹ Стоп")
        self.btn_login_done = QPushButton("✅ Я вошёл")
        self.btn_login_done.setMinimumHeight(40)
        self.btn_login_done.setVisible(False)
        self.btn_login_done.setToolTip("Нажми, если уже вошёл в hh, а окно браузера не закрылось")
        for b in (self.btn_login, self.btn_run, self.btn_stop):
            b.setMinimumHeight(40)
        self.btn_run.setStyleSheet("QPushButton{font-weight:bold;}")
        self.chk_dry = QCheckBox("Тест (без откликов)")
        self.chk_repeat = QCheckBox("Повторять каждые")
        self.sp_interval = spin(5, 1440, 5, " мин")
        self.btn_save = QPushButton("💾 Сохранить")
        btns.addWidget(self.btn_login)
        btns.addWidget(self.btn_run, 2)
        btns.addWidget(self.btn_login_done)
        btns.addWidget(self.btn_stop)
        btns.addSpacing(12)
        btns.addWidget(self.chk_dry)
        btns.addWidget(self.chk_repeat)
        btns.addWidget(self.sp_interval)
        btns.addStretch()
        btns.addWidget(self.btn_save)
        root.addLayout(btns)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._tab_log(), "Журнал")
        self.tabs.addTab(self._scroll(self._tab_searches()), "Поиски")
        self.tabs.addTab(self._scroll(self._tab_filters()), "Фильтры")
        self.tabs.addTab(self._scroll(self._tab_letter()), "Письмо")
        self.tabs.addTab(self._tab_blacklist(), "Чёрный список")
        self.tabs.addTab(self._tab_history(), "История")
        self.tabs.addTab(self._scroll(self._tab_telegram()), "Telegram")
        self.tabs.addTab(self._scroll(self._tab_more()), "Ещё")
        self.tabs.currentChanged.connect(lambda _: self.refresh_live())
        root.addWidget(self.tabs, 1)
        self.setCentralWidget(central)

        self.btn_login.clicked.connect(self.start_login)
        self.btn_run.clicked.connect(self.start_run)
        self.btn_stop.clicked.connect(self.stop)
        self.btn_login_done.clicked.connect(self.confirm_login)
        self.btn_save.clicked.connect(lambda: self.save_form(notify=True))

    @staticmethod
    def _scroll(w: QWidget) -> QScrollArea:
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setWidget(w)
        return sa

    def _tab_log(self):
        self.logview = QPlainTextEdit()
        self.logview.setReadOnly(True)
        self.logview.setMaximumBlockCount(3000)
        return self.logview

    def _tab_searches(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        form = QFormLayout()
        self.cb_site = combo([("hh.kz (Казахстан)", "https://hh.kz"), ("hh.ru (Россия)", "https://hh.ru")])
        form.addRow("Сайт:", self.cb_site)
        self.ed_resume = QLineEdit()
        self.ed_resume.setPlaceholderText("часть названия резюме; пусто — резюме по умолчанию")
        form.addRow("Резюме для откликов:", self.ed_resume)
        self.sp_pages = spin(1, 20, 1, " стр.")
        form.addRow("Страниц выдачи на поиск:", self.sp_pages)
        lay.addLayout(form)

        b_res = QPushButton("📄 Подобрать поиск по моему резюме на hh")
        b_res.setMinimumHeight(34)
        b_res.clicked.connect(self.start_read_resumes)
        lay.addWidget(b_res)
        lay.addWidget(hint("Самый простой вариант: hh сам подбирает вакансии под твоё резюме. "
                           "Или настрой поиск вручную:"))
        lay.addWidget(hint("Настрой поиск прямо на сайте hh со всеми его фильтрами "
                           "(город, опыт, «только с зарплатой», удалёнка…), скопируй адрес из "
                           "строки браузера и добавь сюда. Можно несколько поисков."))
        b_open = QPushButton("Открыть расширенный поиск на сайте")
        b_open.clicked.connect(lambda: QDesktopServices.openUrl(
            QUrl(f"{self.cb_site.currentData()}/search/vacancy/advanced")))
        lay.addWidget(b_open)
        row = QHBoxLayout()
        self.ed_url = QLineEdit()
        self.ed_url.setPlaceholderText("https://hh.kz/search/vacancy?text=…")
        b_add = QPushButton("Добавить")
        row.addWidget(self.ed_url, 1)
        row.addWidget(b_add)
        lay.addLayout(row)
        self.lst_searches = QListWidget()
        lay.addWidget(self.lst_searches, 1)
        b_del = QPushButton("Удалить выбранный")
        lay.addWidget(b_del)

        def add():
            u = self.ed_url.text().strip()
            if "/search/vacancy" not in u:
                QMessageBox.warning(self, "Поиск", "Нужна ссылка на страницу поиска вакансий "
                                    "(в адресе есть /search/vacancy).")
                return
            if not self.lst_searches.findItems(u, Qt.MatchFlag.MatchExactly):
                self.lst_searches.addItem(u)
            self.ed_url.clear()
        b_add.clicked.connect(add)
        self.ed_url.returnPressed.connect(add)
        b_del.clicked.connect(lambda: [self.lst_searches.takeItem(self.lst_searches.row(i))
                                       for i in self.lst_searches.selectedItems()])
        return w

    def _tab_filters(self):
        w = QWidget()
        lay = QVBoxLayout(w)

        g = QGroupBox("Зарплата на руки (0 — не важно)")
        fl = QFormLayout(g)
        self.sp_kzt = spin(0, 100_000_000, 50_000, " ₸")
        self.sp_rur = spin(0, 100_000_000, 10_000, " ₽")
        self.sp_usd = spin(0, 1_000_000, 100, " $")
        self.sp_ratio = QDoubleSpinBox()
        self.sp_ratio.setRange(0.5, 1.0)
        self.sp_ratio.setSingleStep(0.01)
        self.cb_sal_unknown = combo(ALLOW_SKIP)
        self.chk_monthly = QCheckBox("Пропускать оплату за час / смену")
        fl.addRow("Минимум в тенге:", self.sp_kzt)
        fl.addRow("Минимум в рублях:", self.sp_rur)
        fl.addRow("Минимум в долларах:", self.sp_usd)
        fl.addRow("«До вычета» × коэффициент:", self.sp_ratio)
        fl.addRow("Если зарплата не указана:", self.cb_sal_unknown)
        fl.addRow("", self.chk_monthly)
        fl.addRow(hint("Если указаны все три минимума как 0, зарплата не проверяется. "
                       "Вакансии в валюте с минимумом 0 отсеиваются, когда хотя бы один минимум задан."))
        lay.addWidget(g)

        g = QGroupBox("График")
        gl = QGridLayout(g)
        self.chk_sched = {}
        for i, s in enumerate(SCHEDULES):
            cb = QCheckBox(s)
            self.chk_sched[s] = cb
            gl.addWidget(cb, 0, i)
        self.ed_sched_other = QLineEdit()
        self.ed_sched_other.setPlaceholderText("другие через запятую")
        gl.addWidget(self.ed_sched_other, 0, len(SCHEDULES))
        fl2 = QFormLayout()
        self.cb_sched_unknown = combo(ALLOW_SKIP)
        self.sp_hours = spin(0, 24, 1, " ч")
        self.sp_hours.setSpecialValueText("не важно")
        fl2.addRow("Если график не указан:", self.cb_sched_unknown)
        fl2.addRow("Максимум часов в день:", self.sp_hours)
        gl.addLayout(fl2, 1, 0, 1, len(SCHEDULES) + 1)
        gl.addWidget(hint("Ничего не отмечено — подходит любой график."), 2, 0, 1, len(SCHEDULES) + 1)
        lay.addWidget(g)

        g = QGroupBox("Время работы (ищется в тексте: «с 9 до 18», «09:00–18:00»)")
        fl = QFormLayout(g)
        self.chk_start = QCheckBox("Начало не раньше")
        self.te_start = QTimeEdit()
        self.te_start.setDisplayFormat("HH:mm")
        self.chk_end = QCheckBox("Конец не позже")
        self.te_end = QTimeEdit()
        self.te_end.setDisplayFormat("HH:mm")
        self.cb_time_unknown = combo(ALLOW_SKIP)
        fl.addRow(self.chk_start, self.te_start)
        fl.addRow(self.chk_end, self.te_end)
        fl.addRow("Если время не указано:", self.cb_time_unknown)
        lay.addWidget(g)

        g = QGroupBox("Формат работы (ничего не отмечено — любой)")
        hl = QHBoxLayout(g)
        self.chk_fmt = {}
        for s in FORMATS:
            cb = QCheckBox(s)
            self.chk_fmt[s] = cb
            hl.addWidget(cb)
        hl.addStretch()
        lay.addWidget(g)

        g = QGroupBox("Не откликаться, если требуемый опыт")
        hl = QHBoxLayout(g)
        self.chk_exp = {}
        for s in EXPERIENCE:
            cb = QCheckBox(s)
            self.chk_exp[s] = cb
            hl.addWidget(cb)
        hl.addStretch()
        lay.addWidget(g)

        g = QGroupBox("Слова (через запятую, регистр не важен)")
        fl = QFormLayout(g)
        self.ed_title_must = QLineEdit()
        self.ed_title_must.setPlaceholderText("python, backend — хотя бы одно должно быть")
        self.ed_title_ex = QLineEdit()
        self.ed_title_ex.setPlaceholderText("senior, lead, стажёр")
        self.ed_desc_must = QLineEdit()
        self.ed_desc_ex = QLineEdit()
        self.ed_desc_ex.setPlaceholderText("холодные звонки, без оклада")
        fl.addRow("В названии должно быть:", self.ed_title_must)
        fl.addRow("В названии не должно быть:", self.ed_title_ex)
        fl.addRow("В описании должно быть:", self.ed_desc_must)
        fl.addRow("В описании не должно быть:", self.ed_desc_ex)
        lay.addWidget(g)
        lay.addStretch()
        return w

    def _tab_letter(self):
        w = QWidget()
        fl = QFormLayout(w)
        self.cb_letter_send = combo([("Только если работодатель требует", "required"),
                                     ("Всегда", "always"), ("Никогда", "never")])
        ai_row = QHBoxLayout()
        self.lbl_ai = QLabel()
        b_ai = QPushButton("🤖 Нейросеть…")
        b_ai.clicked.connect(self.open_ai_dialog)
        ai_row.addWidget(self.lbl_ai, 1)
        ai_row.addWidget(b_ai)
        self.ed_name = QLineEdit()
        self.ed_skills = QLineEdit()
        self.ed_skills.setPlaceholderText("Python, Django, SQL, Docker")
        self.ed_template = QPlainTextEdit()
        self.ed_template.setMinimumHeight(140)
        self.ed_about = QPlainTextEdit()
        self.ed_about.setMinimumHeight(90)
        self.ed_about.setPlaceholderText("Коротко о себе: опыт, стек, достижения. Нейросеть берёт факты только отсюда")
        b_prev = QPushButton("Предпросмотр шаблона")
        b_res = QPushButton("📄 Заполнить из моего резюме на hh")
        b_res.setMinimumHeight(34)
        b_res.clicked.connect(self.start_read_resumes)
        fl.addRow("", b_res)
        fl.addRow("", hint("Прочитаю резюме и сам заполню имя, навыки, «о себе» и шаблон письма."))
        fl.addRow("Когда писать письмо:", self.cb_letter_send)
        self.chk_approve = QCheckBox("Присылать письмо в Telegram на согласование перед отправкой")
        fl.addRow("", self.chk_approve)
        ap_row = QHBoxLayout()
        self.sp_approve_wait = spin(1, 1440, 5, " мин")
        self.cb_approve_timeout = combo([("пропустить вакансию", "skip"), ("отправить письмо как есть", "send")])
        ap_row.addWidget(QLabel("Ждать ответа до"))
        ap_row.addWidget(self.sp_approve_wait)
        ap_row.addWidget(QLabel("потом"))
        ap_row.addWidget(self.cb_approve_timeout)
        ap_row.addStretch()
        self.w_approve = QWidget()
        self.w_approve.setLayout(ap_row)
        ap_row.setContentsMargins(0, 0, 0, 0)
        fl.addRow("", self.w_approve)
        fl.addRow("", hint("В Telegram придёт вакансия и письмо с кнопками: ✅ Отправить, ✏️ Изменить, "
                           "🔄 Переписать, ⏭ Пропустить. Поправить письмо можно и просто ответом (Reply) "
                           "на него. Пока ждём ответа, программа стоит на этой вакансии. "
                           "Пропущенные по времени попадают в «Историю» как «Вручную»."))
        self.chk_approve.toggled.connect(self.w_approve.setEnabled)
        fl.addRow("Кто пишет письмо:", ai_row)
        fl.addRow("Имя (подпись):", self.ed_name)
        fl.addRow("Мои навыки:", self.ed_skills)
        fl.addRow("Шаблон:", self.ed_template)
        fl.addRow("", hint("Подстановки: {title} — вакансия, {company} — компания, "
                           "{skills} — твои навыки, которые есть в описании вакансии, {name} — имя."))
        fl.addRow("", b_prev)
        fl.addRow("О себе (для нейросети):", self.ed_about)
        fl.addRow("", hint("«О себе» и «Мои навыки» нейросеть использует, чтобы писать письмо под каждую "
                           "вакансию. Шаблон ниже нужен, когда нейросеть выключена или недоступна."))

        def preview():
            from letters import make_letter
            from parsers import Vacancy
            skills = split_csv(self.ed_skills.text())
            v = Vacancy(id="0", url="", title="Python-разработчик", company="ТОО «Пример»",
                        description=" ".join(skills[:2]))
            text, _ = make_letter(v, {"mode": "template", "template": self.ed_template.toPlainText(),
                                      "my_name": self.ed_name.text(), "my_skills": skills})
            QMessageBox.information(self, "Предпросмотр", text)
        b_prev.clicked.connect(preview)
        return w

    def _tab_blacklist(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.addWidget(hint("Сюда же попадает всё, что ты добавил кнопками «🚫 ЧС» в Telegram."))
        row = QHBoxLayout()
        self.cb_bl_kind = combo(BL_KINDS)
        self.ed_bl = QLineEdit()
        self.ed_bl.setPlaceholderText("например: Рога и копыта")
        b_add = QPushButton("Добавить")
        row.addWidget(self.cb_bl_kind)
        row.addWidget(self.ed_bl, 1)
        row.addWidget(b_add)
        lay.addLayout(row)
        self.tbl_bl = QTableWidget(0, 2)
        self.tbl_bl.setHorizontalHeaderLabels(["Тип", "Значение"])
        self.tbl_bl.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.tbl_bl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_bl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        lay.addWidget(self.tbl_bl, 1)
        b_del = QPushButton("Убрать выбранное из ЧС")
        lay.addWidget(b_del)

        def add():
            v = self.ed_bl.text().strip()
            if v:
                self.store.bl_add(self.cb_bl_kind.currentData(), v)
                self.ed_bl.clear()
                self.refresh_blacklist()
        b_add.clicked.connect(add)
        self.ed_bl.returnPressed.connect(add)

        def delete():
            rows = {i.row() for i in self.tbl_bl.selectedItems()}
            for r in rows:
                it = self.tbl_bl.item(r, 0)
                self.store.bl_remove_exact(it.data(Qt.ItemDataRole.UserRole),
                                           self.tbl_bl.item(r, 1).text())
            self.refresh_blacklist()
        b_del.clicked.connect(delete)
        return w

    def _tab_history(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        row = QHBoxLayout()
        self.cb_hist = combo([("Все", ""), ("Откликнулся", "applied"), ("Вручную", "manual"),
                              ("Пропущено", "skipped"), ("Ошибки", "failed"), ("Тест", "dry")])
        b_open = QPushButton("Открыть вакансию")
        b_ban = QPushButton("🚫 Компанию в ЧС")
        b_forget = QPushButton("Проверить заново")
        row.addWidget(QLabel("Показать:"))
        row.addWidget(self.cb_hist)
        row.addStretch()
        row.addWidget(b_open)
        row.addWidget(b_ban)
        row.addWidget(b_forget)
        lay.addLayout(row)
        self.tbl_hist = QTableWidget(0, 6)
        self.tbl_hist.setHorizontalHeaderLabels(["Время", "Статус", "Вакансия", "Компания",
                                                 "Зарплата", "Почему"])
        h = self.tbl_hist.horizontalHeader()
        h.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        h.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.tbl_hist.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_hist.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_hist.verticalHeader().setVisible(False)
        lay.addWidget(self.tbl_hist, 1)
        lay.addWidget(hint("Двойной клик — открыть вакансию. «Проверить заново» — убрать из истории, "
                           "чтобы вакансия прошла фильтры ещё раз (например, после их изменения)."))

        def selected() -> list[dict]:
            return [self.tbl_hist.item(r, 0).data(Qt.ItemDataRole.UserRole)
                    for r in sorted({i.row() for i in self.tbl_hist.selectedItems()})]

        def open_sel():
            for d in selected():
                QDesktopServices.openUrl(QUrl(d["url"]))

        def ban_sel():
            for d in selected():
                if d["company"]:
                    self.store.bl_add("companies", d["company"])
            self.refresh_live()

        def forget_sel():
            for d in selected():
                self.store.forget(d["id"])
            self.refresh_history()

        self.cb_hist.currentIndexChanged.connect(self.refresh_history)
        b_open.clicked.connect(open_sel)
        b_ban.clicked.connect(ban_sel)
        b_forget.clicked.connect(forget_sel)
        self.tbl_hist.doubleClicked.connect(open_sel)
        return w

    def _tab_telegram(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        fl = QFormLayout()
        self.ed_token = QLineEdit()
        self.ed_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_chat = QLineEdit()
        self.ed_chat.setPlaceholderText("id чата, -100… для канала или @имя_канала")
        self.cb_notify = combo([("Сводка после каждого прохода", "summary"),
                                ("Про каждую пропущенную вакансию", "each"),
                                ("Только отклики", "none")])
        fl.addRow("Токен бота:", self.ed_token)
        fl.addRow("Куда слать (chat id):", self.ed_chat)
        fl.addRow("Пропущенные вакансии:", self.cb_notify)
        lay.addLayout(fl)
        row = QHBoxLayout()
        b_wiz = QPushButton("Мастер подключения…")
        b_test = QPushButton("Отправить тест")
        row.addWidget(b_wiz)
        row.addWidget(b_test)
        row.addStretch()
        lay.addLayout(row)
        self.tg_state = QLabel()
        lay.addWidget(self.tg_state)
        lay.addWidget(hint(
            "В Telegram работают команды: /run — поиск и отклик, /stop — стоп, /pause, /resume, "
            "/stats, /ban_company, /ban_title, /ban_word, /unban, /bl, /help. "
            "Под каждым откликом есть кнопки «🚫 ЧС компании» и «🚫 ЧС вакансии»."))
        lay.addStretch()

        def test():
            self.save_form()
            ok = self.tg.send("👋 Проверка связи из приложения «Автоотклик hh»")
            self.tg_state.setText("✅ Отправлено" if ok else f"❌ {self.tg.last_error or 'не настроено'}")
        b_wiz.clicked.connect(self.open_wizard)
        b_test.clicked.connect(test)
        return w

    def _tab_more(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        g = QGroupBox("Лимиты")
        fl = QFormLayout(g)
        self.sp_daily = spin(1, 200, 10)
        self.sp_per_run = spin(1, 200, 5)
        self.sp_delay_lo = spin(5, 600, 5, " с")
        self.sp_delay_hi = spin(5, 900, 5, " с")
        fl.addRow("Откликов за сутки, не больше:", self.sp_daily)
        fl.addRow("Откликов за один проход:", self.sp_per_run)
        d = QHBoxLayout()
        d.addWidget(self.sp_delay_lo)
        d.addWidget(QLabel("—"))
        d.addWidget(self.sp_delay_hi)
        d.addStretch()
        fl.addRow("Пауза между откликами:", d)
        fl.addRow(hint("У hh свой лимит — около 200 откликов в сутки. Чем спокойнее темп, "
                       "тем меньше риск, что аккаунт ограничат."))
        lay.addWidget(g)

        g = QGroupBox("Браузер")
        fl = QFormLayout(g)
        self.cb_channel = combo([("Microsoft Edge", "msedge"), ("Google Chrome", "chrome"),
                                 ("Chromium (нужно установить отдельно)", "chromium")])
        self.chk_show_browser = QCheckBox("Показывать окно браузера во время работы")
        self.sp_captcha = spin(1, 120, 1, " мин")
        fl.addRow("Какой браузер:", self.cb_channel)
        fl.addRow("", self.chk_show_browser)
        fl.addRow(hint("Если окно скрыто и hh покажет капчу, проход остановится — "
                       "капчу программа не обходит."))
        fl.addRow("Ждать решения капчи:", self.sp_captcha)
        lay.addWidget(g)

        g = QGroupBox("Запуск")
        gl = QVBoxLayout(g)
        self.chk_autostart = QCheckBox("Запускать вместе с Windows (свёрнуто в трей)")
        gl.addWidget(self.chk_autostart)
        if appconfig.autostart_supported():
            self.chk_autostart.setChecked(appconfig.autostart_enabled())
            self.chk_autostart.toggled.connect(self._toggle_autostart)
        else:
            self.chk_autostart.setEnabled(False)
            gl.addWidget(hint("Доступно в установленной программе (HHAutoApply.exe)."))
        lay.addWidget(g)

        g = QGroupBox("Обновления")
        gl = QVBoxLayout(g)
        urow = QHBoxLayout()
        urow.addWidget(QLabel(f"Установлена версия <b>{appconfig.app_version()}</b>"))
        self.b_upd = QPushButton("🔄 Проверить обновления")
        self.b_upd.clicked.connect(lambda: self.check_updates(manual=True))
        urow.addWidget(self.b_upd)
        urow.addStretch()
        gl.addLayout(urow)
        self.lbl_upd = QLabel()
        self.lbl_upd.setWordWrap(True)
        gl.addWidget(self.lbl_upd)
        self.chk_upd_auto = QCheckBox("Проверять обновления автоматически (при запуске и раз в 6 часов)")
        self.chk_upd_silent = QCheckBox("Устанавливать обновления без вопросов, когда программа не занята")
        gl.addWidget(self.chk_upd_auto)
        gl.addWidget(self.chk_upd_silent)
        gl.addWidget(hint("Новая версия скачивается с GitHub и ставится поверх старой: настройки, "
                          "история и вход в hh сохраняются. Программа перезапустится сама."))
        lay.addWidget(g)

        row = QHBoxLayout()
        b_dir = QPushButton("Открыть папку с данными")
        b_logout = QPushButton("Выйти из hh (сбросить вход)")
        row.addWidget(b_dir)
        row.addWidget(b_logout)
        row.addStretch()
        lay.addLayout(row)
        lay.addStretch()
        b_dir.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(appconfig.app_dir()))))
        b_logout.clicked.connect(self.logout)
        return w

    def _toggle_autostart(self, on: bool):
        try:
            appconfig.set_autostart(on)
            self.statusBar().showMessage("Автозапуск включён" if on else "Автозапуск выключен", 3000)
        except OSError as e:
            QMessageBox.warning(self, "Автозапуск", f"Не удалось изменить автозапуск: {e}")

    # ---------- трей ----------
    def _build_tray(self):
        self.tray = QSystemTrayIcon(make_icon(), self)
        m = QMenu()
        a_show = QAction("Открыть", self)
        self.a_run = QAction("🔍 Поиск и отклик", self)
        self.a_stop = QAction("⏹ Стоп", self)
        a_quit = QAction("Выход", self)
        a_show.triggered.connect(self.show_window)
        self.a_run.triggered.connect(self.start_run)
        self.a_stop.triggered.connect(self.stop)
        a_quit.triggered.connect(self.quit_app)
        m.addAction(a_show)
        m.addSeparator()
        m.addAction(self.a_run)
        m.addAction(self.a_stop)
        m.addSeparator()
        m.addAction(a_quit)
        self.tray.setContextMenu(m)
        self.tray.activated.connect(self._tray_click)
        self.tray.show()

    def _tray_click(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_window()

    def show_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, e):
        if self.quitting or not QSystemTrayIcon.isSystemTrayAvailable():
            self.save_form()
            e.accept()
            if not self.quitting:
                self.quit_app()
            return
        e.ignore()
        self.hide()
        if not self.tray_hint_shown:
            self.tray.showMessage(appconfig.APP_TITLE,
                                  "Программа работает в трее. Закрыть полностью: правый клик → Выход.",
                                  QSystemTrayIcon.MessageIcon.Information, 4000)
            self.tray_hint_shown = True

    def quit_app(self):
        self.quitting = True
        self.save_form()
        if self.worker and self.worker.isRunning():
            self.status.setText("Завершаю работу…")
            self.stop_event.set()
            QApplication.processEvents()
            self.worker.wait(30000)
        if self.tg:
            self.tg.stop()
        self.tray.hide()
        QApplication.quit()

    # ---------- настройки ⇄ форма ----------
    def load_form(self):
        c = self.cfg
        f, s = c["filters"], c["filters"]["salary"]
        set_combo(self.cb_site, c.get("base_url", "https://hh.kz").rstrip("/"))
        self.ed_resume.setText((c.get("resume") or {}).get("title", ""))
        self.lst_searches.clear()
        pages = 3
        for item in c.get("searches") or []:
            url = item["url"] if isinstance(item, dict) else item
            pages = int(item.get("max_pages", pages)) if isinstance(item, dict) else pages
            self.lst_searches.addItem(url)
        self.sp_pages.setValue(pages)

        mins = {k.upper(): v for k, v in (s.get("min_by_currency") or {}).items()}
        self.sp_kzt.setValue(int(mins.get("KZT", 0)))
        self.sp_rur.setValue(int(mins.get("RUR", 0)))
        self.sp_usd.setValue(int(mins.get("USD", 0)))
        self.sp_ratio.setValue(float(s.get("gross_to_net_ratio", 0.9)))
        set_combo(self.cb_sal_unknown, s.get("if_not_specified", "allow"))
        self.chk_monthly.setChecked(bool(s.get("monthly_only", True)))

        sched = [str(x) for x in f.get("schedule_by_days") or []]
        for k, cb in self.chk_sched.items():
            cb.setChecked(k in sched)
        self.ed_sched_other.setText(join_csv([x for x in sched if x not in SCHEDULES]))
        set_combo(self.cb_sched_unknown, f.get("if_schedule_unknown", "allow"))
        self.sp_hours.setValue(int(f.get("max_hours_per_day") or 0))

        wt = f.get("work_time") or {}
        self.chk_start.setChecked(bool(wt.get("earliest_start")))
        self.te_start.setTime(QTime.fromString(wt.get("earliest_start") or "08:30", "HH:mm"))
        self.chk_end.setChecked(bool(wt.get("latest_end")))
        self.te_end.setTime(QTime.fromString(wt.get("latest_end") or "18:00", "HH:mm"))
        set_combo(self.cb_time_unknown, wt.get("if_unknown", "allow"))

        fmts = [x.lower() for x in f.get("work_formats_allowed") or []]
        for k, cb in self.chk_fmt.items():
            cb.setChecked(k in fmts)
        exps = [x.lower() for x in f.get("experience_exclude") or []]
        for k, cb in self.chk_exp.items():
            cb.setChecked(k in exps)
        self.ed_title_must.setText(join_csv(f.get("title_must_include_any")))
        self.ed_title_ex.setText(join_csv(f.get("title_exclude")))
        self.ed_desc_must.setText(join_csv(f.get("description_must_include_any")))
        self.ed_desc_ex.setText(join_csv(f.get("description_exclude")))

        L = c["letter"]
        set_combo(self.cb_letter_send, L.get("send", "required"))
        self.chk_approve.setChecked(bool(L.get("approve", False)))
        self.sp_approve_wait.setValue(int(L.get("approve_timeout_min", 30)))
        set_combo(self.cb_approve_timeout, L.get("approve_on_timeout", "skip"))
        self.w_approve.setEnabled(self.chk_approve.isChecked())
        self.ed_name.setText(L.get("my_name", ""))
        self.ed_skills.setText(join_csv(L.get("my_skills")))
        self.ed_template.setPlainText(L.get("template", ""))
        self.ed_about.setPlainText(L.get("about", ""))
        self.update_ai_label()

        T = c["telegram"]
        self.ed_token.setText(T.get("bot_token", ""))
        self.ed_chat.setText(str(T.get("chat_id", "")))
        set_combo(self.cb_notify, T.get("notify_skipped", "summary"))

        lim, br = c["limits"], c["browser"]
        self.sp_daily.setValue(int(lim.get("daily_max", 150)))
        self.sp_per_run.setValue(int(lim.get("per_run_max", 30)))
        self.sp_interval.setValue(int(lim.get("interval_minutes", 60)))
        dl = lim.get("delay_between_applies", [25, 70])
        self.sp_delay_lo.setValue(int(dl[0]))
        self.sp_delay_hi.setValue(int(dl[1]))
        self.chk_repeat.setChecked(self.store.get_state("repeat", "1") == "1")
        set_combo(self.cb_channel, br.get("channel", "msedge"))
        self.chk_show_browser.setChecked(not br.get("headless", False))
        self.sp_captcha.setValue(int(br.get("captcha_wait_minutes", 15)))
        up = c.get("updates") or {}
        self.chk_upd_auto.setChecked(bool(up.get("auto_check", True)))
        self.chk_upd_silent.setChecked(bool(up.get("auto_install", False)))

    def collect_form(self) -> dict:
        c = self.cfg
        c["base_url"] = self.cb_site.currentData()
        c["resume"] = {"title": self.ed_resume.text().strip()}
        c["searches"] = [{"url": self.lst_searches.item(i).text(), "max_pages": self.sp_pages.value()}
                         for i in range(self.lst_searches.count())]
        f = c["filters"]
        mins = {k: sp.value() for k, sp in (("KZT", self.sp_kzt), ("RUR", self.sp_rur),
                                             ("USD", self.sp_usd)) if sp.value() > 0}
        f["salary"] = {"min_by_currency": mins, "gross_to_net_ratio": round(self.sp_ratio.value(), 2),
                       "if_not_specified": self.cb_sal_unknown.currentData(),
                       "monthly_only": self.chk_monthly.isChecked()}
        f["schedule_by_days"] = ([k for k, cb in self.chk_sched.items() if cb.isChecked()]
                                 + split_csv(self.ed_sched_other.text()))
        f["if_schedule_unknown"] = self.cb_sched_unknown.currentData()
        f["max_hours_per_day"] = self.sp_hours.value() or None
        f["work_time"] = {
            "earliest_start": self.te_start.time().toString("HH:mm") if self.chk_start.isChecked() else None,
            "latest_end": self.te_end.time().toString("HH:mm") if self.chk_end.isChecked() else None,
            "if_unknown": self.cb_time_unknown.currentData()}
        f["work_formats_allowed"] = [k for k, cb in self.chk_fmt.items() if cb.isChecked()]
        f["experience_exclude"] = [k for k, cb in self.chk_exp.items() if cb.isChecked()]
        f["title_must_include_any"] = split_csv(self.ed_title_must.text())
        f["title_exclude"] = split_csv(self.ed_title_ex.text())
        f["description_must_include_any"] = split_csv(self.ed_desc_must.text())
        f["description_exclude"] = split_csv(self.ed_desc_ex.text())
        c["letter"].update({
            "send": self.cb_letter_send.currentData(),
            "approve": self.chk_approve.isChecked(),
            "approve_timeout_min": self.sp_approve_wait.value(),
            "approve_on_timeout": self.cb_approve_timeout.currentData(),
            "my_name": self.ed_name.text().strip(), "my_skills": split_csv(self.ed_skills.text()),
            "template": self.ed_template.toPlainText(), "about": self.ed_about.toPlainText()})
        c["telegram"] = {"bot_token": self.ed_token.text().strip(), "chat_id": self.ed_chat.text().strip(),
                         "notify_skipped": self.cb_notify.currentData()}
        lo, hi = sorted((self.sp_delay_lo.value(), self.sp_delay_hi.value()))
        c["limits"].update({"daily_max": self.sp_daily.value(), "per_run_max": self.sp_per_run.value(),
                            "interval_minutes": self.sp_interval.value(),
                            "delay_between_applies": [lo, hi]})
        c["browser"].update({"channel": self.cb_channel.currentData(),
                             "headless": not self.chk_show_browser.isChecked(),
                             "captcha_wait_minutes": self.sp_captcha.value()})
        c["updates"] = {"auto_check": self.chk_upd_auto.isChecked(),
                        "auto_install": self.chk_upd_silent.isChecked()}
        return c

    def save_form(self, notify: bool = False):
        tg_before = (self.cfg["telegram"].get("bot_token"), str(self.cfg["telegram"].get("chat_id")))
        self.collect_form()
        self.store.set_state("repeat", "1" if self.chk_repeat.isChecked() else "0")
        try:
            appconfig.save(self.cfg)
        except OSError as e:
            QMessageBox.critical(self, "Сохранение", f"Не удалось сохранить настройки: {e}")
            return
        if (self.cfg["telegram"]["bot_token"], self.cfg["telegram"]["chat_id"]) != tg_before:
            self.restart_tg()
        if notify:
            self.statusBar().showMessage("Настройки сохранены", 3000)

    def _migrate_blacklist(self):
        """ЧС из config.yaml переносим в базу — дальше им управляет вкладка «Чёрный список»."""
        bl = self.cfg.get("blacklist") or {}
        moved = False
        for kind, vals in bl.items():
            for v in vals or []:
                self.store.bl_add(kind, str(v))
                moved = True
        if moved:
            self.cfg["blacklist"] = {k: [] for k in bl}
            appconfig.save(self.cfg)

    # ---------- нейросеть ----------
    def update_ai_label(self):
        L = self.cfg["letter"]
        mode = letters.norm_mode(L.get("mode"))
        if mode == "local":
            text = ("Встроенная нейросеть ✓" if local_llm.is_downloaded()
                    else "Встроенная нейросеть — модель не скачана, пока пишет шаблон")
        elif mode == "claude":
            text = "Claude API ✓" if L.get("anthropic_api_key") else "Claude API — ключ не указан, пока пишет шаблон"
        else:
            text = "Шаблон (без нейросети)"
        self.lbl_ai.setText(text)

    def open_ai_dialog(self):
        self.collect_form()
        dlg = AIDialog(self, self.cfg["letter"])
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.cfg["letter"].update(dlg.result_cfg())
            self.save_form()
        self.update_ai_label()

    # ---------- обновления ----------
    def check_updates(self, manual: bool):
        if self.quitting or (self.upd_worker and self.upd_worker.isRunning()):
            return
        if not manual and not (self.cfg.get("updates") or {}).get("auto_check", True):
            return
        if self.upd_ready and updater.setup_path(self.upd_ready["info"]["version"]).exists():
            self.upd_manual = manual
            self._update_ready(self.upd_ready)
            return
        self.upd_manual = manual
        self.lbl_upd.setText("Проверяю обновления…")
        self.b_upd.setEnabled(False)
        self.upd_worker = UpdateWorker()
        self.upd_worker.progress.connect(lambda d, t: self.lbl_upd.setText(
            f"Скачиваю обновление… {d / 1e6:.0f} из {t / 1e6:.0f} МБ" if t else "Скачиваю обновление…"))
        self.upd_worker.done.connect(self._on_update)
        self.upd_worker.start()

    def _on_update(self, res: dict):
        self.b_upd.setEnabled(True)
        state, manual = res["state"], self.upd_manual
        info = res.get("info") or {}
        if state == "latest":
            self.lbl_upd.setText(f"✅ У тебя последняя версия ({appconfig.app_version()})")
            if manual:
                QMessageBox.information(self, "Обновления", "У тебя уже последняя версия.")
        elif state == "error":
            self.lbl_upd.setText(f"⚠️ Не удалось проверить обновления: {res['msg']}")
            if manual:
                QMessageBox.warning(self, "Обновления", f"Не удалось проверить обновления:\n{res['msg']}")
        elif state == "portable":
            self.lbl_upd.setText(f"Доступна версия {info['version']}. Эта копия без установщика — "
                                 f"скачай новую версию со страницы релизов.")
            if manual or info["version"] not in self.upd_postponed:
                self.upd_postponed.add(info["version"])
                if QMessageBox.question(self, "Обновление", f"Вышла версия {info['version']}. "
                                        "Открыть страницу загрузки?") == QMessageBox.StandardButton.Yes:
                    QDesktopServices.openUrl(QUrl(info["page"]))
        elif state == "ready":
            self.upd_ready = res
            self._update_ready(res)

    def _update_ready(self, res: dict):
        ver = res["info"]["version"]
        self.lbl_upd.setText(f"⬇️ Версия {ver} скачана и готова к установке")
        auto = (self.cfg.get("updates") or {}).get("auto_install", False)
        if auto and not self.upd_manual:
            if self.busy():
                self.install_after_run = True
                self.log(f"Скачано обновление {ver} — установлю, когда закончится текущая работа")
            else:
                self.install_update()
            return
        if not self.upd_manual and ver in self.upd_postponed:
            return
        self.upd_postponed.add(ver)
        self.tray.showMessage(appconfig.APP_TITLE, f"Доступна новая версия {ver}",
                              QSystemTrayIcon.MessageIcon.Information, 5000)
        self.show_window()
        text = (f"Вышла новая версия <b>{ver}</b> (у тебя {appconfig.app_version()}). "
                f"Обновление уже скачано.<br><br>Установить сейчас? Программа закроется и через "
                f"несколько секунд откроется снова. Настройки и вход в hh сохранятся."
                f"<br><a href='{res['info']['page']}'>Что нового</a>")
        if self.busy():
            text += "<br><br>Текущая работа (поиск и отклик) будет остановлена."
        box = QMessageBox(QMessageBox.Icon.Question, "Обновление", text, parent=self)
        box.setTextFormat(Qt.TextFormat.RichText)
        yes = box.addButton("Обновить сейчас", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Позже", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is yes:
            self.install_update()
        else:
            self.log("Обновление отложено. Установить: вкладка «Ещё» → «Проверить обновления»")

    def install_update(self):
        if not self.upd_ready:
            return
        path = self.upd_ready["path"]
        self.log(f"Устанавливаю версию {self.upd_ready['info']['version']}… программа перезапустится")
        self.tray.showMessage(appconfig.APP_TITLE, "Устанавливаю обновление, программа перезапустится",
                              QSystemTrayIcon.MessageIcon.Information, 4000)
        try:
            updater.launch_installer(Path(path))
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Обновление", f"Не удалось запустить установку: {e}")
            return
        self.quit_app()

    # ---------- Telegram ----------
    def restart_tg(self):
        if self.tg:
            self.tg.stop()
        T = self.cfg["telegram"]
        self.tg = TG(T.get("bot_token"), T.get("chat_id"), self.store,
                     commands={"/run": self.bridge.run_req.emit, "/stop": self.bridge.stop_req.emit},
                     on_change=self.bridge.changed.emit)
        self.tg.start_polling()
        if self.engine:
            self.engine.tg = self.tg
        self.tg_state.setText("✅ Telegram настроен" if self.tg.enabled
                              else "⚠️ Telegram не настроен — отчёты будут только в журнале")

    def open_wizard(self):
        self.collect_form()
        if self.tg:
            self.tg.stop()
        T = self.cfg["telegram"]
        dlg = TelegramWizard(self, self.store, T.get("bot_token", ""), str(T.get("chat_id", "")))
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.ed_token.setText(dlg.token.text().strip())
            self.ed_chat.setText(dlg.chat_id())
        self.tg = None
        self.save_form()
        self.restart_tg()

    # ---------- запуск / стоп ----------
    def busy(self) -> bool:
        return bool(self.worker and self.worker.isRunning())

    def set_busy(self, what: str | None):
        running = what is not None
        self.btn_login.setEnabled(not running)
        self.btn_run.setEnabled(not running)
        self.btn_stop.setEnabled(running)
        self.a_run.setEnabled(not running)
        self.a_stop.setEnabled(running)
        self.btn_login_done.setVisible(what == "login")
        if what == "resumes":
            text = "📄 Читаю резюме на hh…"
        elif what == "login":
            text = "🔑 Вход в hh — войди в открывшемся окне браузера"
        elif what == "run":
            text = "🟢 Работает: тест без откликов" if self.chk_dry.isChecked() else "🟢 Работает: поиск и отклик"
        elif self.store.get_state("paused") == "1":
            text = "⏸ Пауза (из Telegram: /resume)"
        else:
            text = "⚪ Остановлено"
        self.status.setText(text)
        self.tray.setToolTip(f"{appconfig.APP_TITLE}\n{text}")

    def _new_engine(self) -> Engine:
        self.stop_event = threading.Event()
        self.engine = Engine(appconfig.with_runtime_paths(self.cfg), self.store, self.tg,
                             self.stop_event, on_log=self.bridge.log.emit,
                             on_event=self.bridge.changed.emit)
        return self.engine

    def _start_worker(self, fn, what: str):
        self.job = what
        self.worker = Worker(fn)
        self.worker.result.connect(self.on_done)
        self.set_busy(what)
        self.worker.start()

    def start_login(self):
        if self.busy():
            return
        self.save_form()
        eng = self._new_engine()
        self.tabs.setCurrentIndex(0)
        self._start_worker(eng.login, "login")

    def confirm_login(self):
        if self.engine and self.job == "login":
            self.engine.login_confirm.set()
            self.log("Проверяю вход в hh…")

    def start_run(self):
        if self.busy():
            self.show_window()
            return
        self.save_form()
        if not self.cfg["searches"]:
            self.show_window()
            self.tabs.setCurrentIndex(1)
            QMessageBox.information(self, "Поиски", "Добавь хотя бы одну ссылку на поиск hh.")
            return
        if self.store.get_state("paused") == "1":
            self.store.set_state("paused", "0")
        eng = self._new_engine()
        dry, repeat = self.chk_dry.isChecked(), self.chk_repeat.isChecked()
        self.tabs.setCurrentIndex(0)
        self._start_worker(lambda: eng.run(dry=dry, repeat=repeat), "run")

    def start_read_resumes(self):
        if self.busy():
            QMessageBox.information(self, "Резюме", "Сначала дождись окончания текущей работы или нажми «Стоп».")
            return
        self.save_form()
        eng = self._new_engine()
        self.tabs.setCurrentIndex(0)
        self._start_worker(eng.read_resumes, "resumes")

    def show_resume_dialog(self) -> bool:
        try:
            sugs = json.loads(self.store.get_state("resume_suggestions") or "[]")
        except ValueError:
            sugs = []
        if not sugs:
            return False
        self.show_window()
        self.collect_form()
        cur_sal = {k.upper(): v for k, v in
                   (self.cfg["filters"]["salary"].get("min_by_currency") or {}).items()}
        dlg = ResumeDialog(self, sugs, self.cfg["letter"], cur_sal)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.apply_resume(dlg.result_data())
        return True

    def apply_resume(self, d: dict):
        self.ed_resume.setText(d["resume_title"])
        self.ed_name.setText(d["my_name"])
        self.ed_skills.setText(join_csv(d["my_skills"]))
        self.ed_about.setPlainText(d["about"])
        if d["template"]:
            self.ed_template.setPlainText(d["template"])
        if d["search_url"] and not self.lst_searches.findItems(d["search_url"], Qt.MatchFlag.MatchExactly):
            self.lst_searches.addItem(d["search_url"])
        spins = {"KZT": self.sp_kzt, "RUR": self.sp_rur, "USD": self.sp_usd}
        for cur, amount in (d["salary_min"] or {}).items():
            if cur in spins:
                spins[cur].setValue(int(amount))
        self.save_form()
        self.log("📄 Настройки заполнены по резюме: имя, навыки, «о себе», шаблон письма"
                 + (", поиск по резюме" if d["search_url"] else "")
                 + (", минимальная зарплата" if d["salary_min"] else ""))
        self.statusBar().showMessage("Готово: настройки заполнены по резюме", 5000)

    def stop(self):
        if self.busy():
            self.stop_event.set()
            self.status.setText("⏳ Останавливаюсь — дожидаюсь конца текущего отклика…")
            self.btn_stop.setEnabled(False)

    def on_done(self, res: str):
        job = getattr(self, "job", "")
        self.engine = None
        self.set_busy(None)
        self.refresh_live()
        if self.install_after_run and self.upd_ready and not self.quitting:
            self.install_after_run = False
            self.install_update()
            return
        if (job == "login" and res == "True") or res == "resumes_ok":
            if not self.quitting:
                self.show_resume_dialog()
            return
        if res == "error" and job == "resumes" and not self.quitting:
            QMessageBox.warning(self, "Резюме", "Не получилось прочитать резюме — подробности в журнале.")
            return
        if res == "need_login" and not self.quitting:
            self.show_window()
            if QMessageBox.question(self, "Вход в hh", "Не выполнен вход в hh. Войти сейчас?") \
                    == QMessageBox.StandardButton.Yes:
                self.start_login()
        elif res.startswith("error") and not self.quitting:
            self.tray.showMessage(appconfig.APP_TITLE, res[:200], QSystemTrayIcon.MessageIcon.Warning, 5000)

    def logout(self):
        if self.busy():
            QMessageBox.information(self, "Выход", "Сначала нажми «Стоп».")
            return
        if QMessageBox.question(self, "Выход из hh", "Удалить сохранённый вход в hh? "
                                "Потом нужно будет войти заново.") != QMessageBox.StandardButton.Yes:
            return
        shutil.rmtree(self.cfg["browser"]["profile_dir"], ignore_errors=True)
        self.store.set_state("logged_in", "0")
        self.refresh_live()
        self.log("Вход в hh сброшен")

    # ---------- обновление ----------
    def log(self, text: str):
        self.logview.appendPlainText(f"{datetime.now():%H:%M:%S}  {text}")

    def refresh_live(self):
        s = self.store.stats()
        logged = {"1": "вход в hh ✓", "0": "нет входа в hh"}.get(self.store.get_state("logged_in"), "")
        self.stats.setText(f"За 24 ч: <b>{self.store.applied_today()}</b> откликов · "
                           f"всего {s.get('applied', 0)} · вручную {s.get('manual', 0)}"
                           + (f" · {logged}" if logged else ""))
        if not self.busy():
            self.set_busy(None)
        i = self.tabs.currentIndex()
        if self.tabs.tabText(i) == "Чёрный список":
            self.refresh_blacklist()
        elif self.tabs.tabText(i) == "История":
            self.refresh_history()

    def refresh_blacklist(self):
        rows = self.store.bl_list()
        self.tbl_bl.setRowCount(len(rows))
        for r, (kind, value) in enumerate(rows):
            it = QTableWidgetItem(BL_RU.get(kind, kind))
            it.setData(Qt.ItemDataRole.UserRole, kind)
            self.tbl_bl.setItem(r, 0, it)
            self.tbl_bl.setItem(r, 1, QTableWidgetItem(value))
        self.tbl_bl.resizeColumnToContents(0)

    def refresh_history(self):
        rows = self.store.history(500, self.cb_hist.currentData() or None)
        self.tbl_hist.setRowCount(len(rows))
        for r, d in enumerate(rows):
            why = d["bad"] or d["ok"]
            vals = [d["ts"].replace("T", " ")[5:16], STATUS_RU.get(d["status"], d["status"]),
                    d["title"], d["company"], d["salary"] or "", "; ".join(why)]
            for c, v in enumerate(vals):
                it = QTableWidgetItem(str(v))
                if c == 0:
                    it.setData(Qt.ItemDataRole.UserRole, d)
                if c == 5:
                    it.setToolTip("За:\n" + "\n".join(d["ok"]) + ("\n\nПротив:\n" + "\n".join(d["bad"])
                                                                if d["bad"] else ""))
                self.tbl_hist.setItem(r, c, it)
        self.tbl_hist.resizeColumnsToContents()
        self.tbl_hist.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)


# ───────────────────────── запуск ─────────────────────────
def setup_logging():
    h = logging.handlers.RotatingFileHandler(appconfig.app_dir() / "app.log", maxBytes=2_000_000,
                                             backupCount=2, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[h],
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main():
    setup_logging()
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("HHAutoApply.App")
            # именованный мьютекс: установщик не даст обновлять программу, пока она открыта
            main._mutex = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
        except Exception:  # noqa: BLE001
            pass
    app = QApplication(sys.argv)
    app.setApplicationName(appconfig.APP_NAME)
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(make_icon())

    # уже запущена? — просим ту копию показать окно и выходим
    sock = QLocalSocket()
    sock.connectToServer(IPC_NAME)
    if sock.waitForConnected(500):
        sock.write(b"show")
        sock.flush()
        sock.waitForBytesWritten(500)
        sock.disconnectFromServer()
        return 0
    QLocalServer.removeServer(IPC_NAME)
    server = QLocalServer()
    server.listen(IPC_NAME)

    w = MainWindow()

    def on_connect():
        c = server.nextPendingConnection()
        if c:
            c.readyRead.connect(lambda: (c.readAll(), w.show_window()))
            c.disconnected.connect(c.deleteLater)
            w.show_window()
    server.newConnection.connect(on_connect)

    need_wizard = not w.cfg["telegram"].get("bot_token") and "--no-wizard" not in sys.argv
    if "--tray" in sys.argv and not need_wizard:
        w.log("Запущено вместе с Windows — окно свёрнуто в трей")
    else:
        w.show()
    if need_wizard:
        QTimer.singleShot(300, w.open_wizard)
    rc = app.exec()
    server.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
