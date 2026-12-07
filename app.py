"""Автоотклик hh — Windows-приложение (PySide6).

Крестик сворачивает в трей, полностью закрыть: трей → «Выход».
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import shutil
import sys
import threading
from datetime import datetime

# в собранном exe без консоли stdout/stderr = None — любой print упал бы
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

from PySide6.QtCore import QObject, QThread, QTime, QTimer, QUrl, Qt, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtGui import (QAction, QColor, QDesktopServices, QFont, QIcon, QPainter, QPixmap)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QListWidget, QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
    QScrollArea, QSpinBox, QSystemTrayIcon, QTableWidget, QTableWidgetItem, QTabWidget,
    QTimeEdit, QVBoxLayout, QWidget,
)

import appconfig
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
        for b in (self.btn_login, self.btn_run, self.btn_stop):
            b.setMinimumHeight(40)
        self.btn_run.setStyleSheet("QPushButton{font-weight:bold;}")
        self.chk_dry = QCheckBox("Тест (без откликов)")
        self.chk_repeat = QCheckBox("Повторять каждые")
        self.sp_interval = spin(5, 1440, 5, " мин")
        self.btn_save = QPushButton("💾 Сохранить")
        btns.addWidget(self.btn_login)
        btns.addWidget(self.btn_run, 2)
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
        self.cb_letter_mode = combo([("По шаблону", "template"),
                                     ("Нейросеть (Claude API), при ошибке — шаблон", "llm")])
        self.ed_name = QLineEdit()
        self.ed_skills = QLineEdit()
        self.ed_skills.setPlaceholderText("Python, Django, SQL, Docker")
        self.ed_template = QPlainTextEdit()
        self.ed_template.setMinimumHeight(140)
        self.ed_about = QPlainTextEdit()
        self.ed_about.setMinimumHeight(90)
        self.ed_about.setPlaceholderText("Коротко о себе: опыт, стек, достижения — для нейросети")
        self.ed_api_key = QLineEdit()
        self.ed_api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_api_key.setPlaceholderText("sk-ant-… (только для режима «Нейросеть»)")
        b_prev = QPushButton("Предпросмотр шаблона")
        fl.addRow("Когда писать письмо:", self.cb_letter_send)
        fl.addRow("Как писать:", self.cb_letter_mode)
        fl.addRow("Имя (подпись):", self.ed_name)
        fl.addRow("Мои навыки:", self.ed_skills)
        fl.addRow("Шаблон:", self.ed_template)
        fl.addRow("", hint("Подстановки: {title} — вакансия, {company} — компания, "
                           "{skills} — твои навыки, которые есть в описании вакансии, {name} — имя."))
        fl.addRow("", b_prev)
        fl.addRow("О себе (для нейросети):", self.ed_about)
        fl.addRow("Ключ Claude API:", self.ed_api_key)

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
        set_combo(self.cb_letter_mode, L.get("mode", "template"))
        self.ed_name.setText(L.get("my_name", ""))
        self.ed_skills.setText(join_csv(L.get("my_skills")))
        self.ed_template.setPlainText(L.get("template", ""))
        self.ed_about.setPlainText(L.get("about", ""))
        self.ed_api_key.setText(L.get("anthropic_api_key", ""))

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
            "send": self.cb_letter_send.currentData(), "mode": self.cb_letter_mode.currentData(),
            "my_name": self.ed_name.text().strip(), "my_skills": split_csv(self.ed_skills.text()),
            "template": self.ed_template.toPlainText(), "about": self.ed_about.toPlainText(),
            "anthropic_api_key": self.ed_api_key.text().strip()})
        c["telegram"] = {"bot_token": self.ed_token.text().strip(), "chat_id": self.ed_chat.text().strip(),
                         "notify_skipped": self.cb_notify.currentData()}
        lo, hi = sorted((self.sp_delay_lo.value(), self.sp_delay_hi.value()))
        c["limits"].update({"daily_max": self.sp_daily.value(), "per_run_max": self.sp_per_run.value(),
                            "interval_minutes": self.sp_interval.value(),
                            "delay_between_applies": [lo, hi]})
        c["browser"].update({"channel": self.cb_channel.currentData(),
                             "headless": not self.chk_show_browser.isChecked(),
                             "captcha_wait_minutes": self.sp_captcha.value()})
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
        if what == "login":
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

    def stop(self):
        if self.busy():
            self.stop_event.set()
            self.status.setText("⏳ Останавливаюсь — дожидаюсь конца текущего отклика…")
            self.btn_stop.setEnabled(False)

    def on_done(self, res: str):
        self.engine = None
        self.set_busy(None)
        self.refresh_live()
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
