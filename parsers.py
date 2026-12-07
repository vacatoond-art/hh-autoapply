"""Разбор текста со страницы вакансии: зарплата, график, рабочее время."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_SPACES = str.maketrans({"\xa0": " ", " ": " ", " ": " ", " ": " "})

CURRENCIES = [
    ("₽", "RUR"), ("руб", "RUR"), ("RUB", "RUR"),
    ("₸", "KZT"), ("тг", "KZT"), ("тенге", "KZT"), ("KZT", "KZT"),
    ("$", "USD"), ("USD", "USD"), ("€", "EUR"), ("EUR", "EUR"),
    ("сум", "UZS"), ("Br", "BYN"), ("BYN", "BYN"), ("₴", "UAH"),
]


def norm(text: str | None) -> str:
    return (text or "").translate(_SPACES)


@dataclass
class Salary:
    frm: int | None = None
    to: int | None = None
    currency: str | None = None
    gross: bool | None = None          # True = до вычета, False = на руки, None = не указано
    period: str = "month"              # month | hour | shift | day | week

    def best(self) -> int | None:
        """Максимум, который реально предлагают (верх вилки, иначе низ)."""
        return self.to or self.frm

    def human(self) -> str:
        if self.frm and self.to:
            s = f"{self.frm:,}–{self.to:,}"
        elif self.frm:
            s = f"от {self.frm:,}"
        elif self.to:
            s = f"до {self.to:,}"
        else:
            return "не указана"
        sym = {"RUR": "₽", "KZT": "₸", "USD": "$", "EUR": "€"}.get(self.currency or "", self.currency or "")
        s = s.replace(",", " ") + f" {sym}".rstrip()
        if self.gross is True:
            s += " (до вычета)"
        elif self.gross is False:
            s += " (на руки)"
        if self.period != "month":
            s += f" / {self.period}"
        return s


def parse_salary(text: str | None) -> Salary | None:
    t = norm(text).strip()
    if not t or not re.search(r"\d", t):
        return None
    nums = [int(x.replace(" ", "")) for x in re.findall(r"\d[\d ]*\d|\d", t)]
    nums = [n for n in nums if n >= 10]  # отсекаем мусор вроде «за 1 час»
    if not nums:
        return None
    s = Salary()
    low = t.lower()
    if len(nums) >= 2:
        s.frm, s.to = nums[0], nums[1]
    elif re.search(r"(^|\s)до\s*\d", low):
        s.to = nums[0]
    else:
        s.frm = nums[0]
    for sym, code in CURRENCIES:
        if sym.lower() in low:
            s.currency = code
            break
    if "до вычета" in low or "до уплаты" in low:
        s.gross = True
    elif "на руки" in low or "после вычета" in low:
        s.gross = False
    if "за час" in low or "в час" in low:
        s.period = "hour"
    elif "за смену" in low:
        s.period = "shift"
    elif "в день" in low or "за день" in low:
        s.period = "day"
    elif "в неделю" in low or "за неделю" in low:
        s.period = "week"
    return s


# ---------- график по дням (5/2, 2/2 ...) ----------

def parse_schedule_days(info: str, description: str = "") -> list[str]:
    found: list[str] = []
    info_n = norm(info)
    m = re.search(r"График[^:\n]*:\s*([^\n]+)", info_n, re.I)
    sources = [m.group(1)] if m else []
    # в описании ищем только рядом со словом «график»
    for gm in re.finditer(r"график[^\n]{0,40}", norm(description), re.I):
        sources.append(gm.group(0))
    for src in sources:
        for a, b in re.findall(r"\b(\d)\s*/\s*(\d)\b", src):
            v = f"{a}/{b}"
            if v not in found:
                found.append(v)
        if re.search(r"пятиднев", src, re.I) and "5/2" not in found:
            found.append("5/2")
    if not found and re.search(r"пятидневк", norm(description), re.I):
        found.append("5/2")
    return found


def parse_hours_per_day(info: str) -> int | None:
    m = re.search(r"Рабочие часы[^:\n]*:\s*([^\n]+)", norm(info), re.I)
    if not m:
        return None
    nums = [int(x) for x in re.findall(r"\d+", m.group(1))]
    return max(nums) if nums else None


def parse_work_formats(info: str) -> list[str]:
    m = re.search(r"Формат работы[^:\n]*:\s*([^\n]+)", norm(info), re.I)
    if not m:
        return []
    return [x.strip().lower() for x in re.split(r",|;", m.group(1)) if x.strip()]


# ---------- время работы (с 9 до 18) ----------

_TIME_PATTERNS = [
    # «с 9 до 18», «с 9:00 до 18:00», «с 09.00 до 18.00»
    re.compile(r"\bс\s*(\d{1,2})(?:[:.](\d{2}))?\s*(?:ч\.?|час\w*)?\s*до\s*(\d{1,2})(?:[:.](\d{2}))?", re.I),
    # «09:00–18:00»
    re.compile(r"\b(\d{1,2})[:.](\d{2})\s*[-–—]\s*(\d{1,2})[:.](\d{2})\b"),
    # «график 9-18», «время работы: 9–18»
    re.compile(r"(?:график|время работы|режим работы|рабочий день|часы работы)[^\n\d]{0,25}"
               r"(\d{1,2})(?:[:.](\d{2}))?\s*[-–—]\s*(\d{1,2})(?:[:.](\d{2}))?", re.I),
]


def to_minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def fmt_minutes(x: int) -> str:
    return f"{x // 60:02d}:{x % 60:02d}"


def parse_work_time(text: str) -> tuple[int, int] | None:
    """Возвращает (начало, конец) в минутах от полуночи или None."""
    t = norm(text)
    for pat in _TIME_PATTERNS:
        for m in pat.finditer(t):
            h1, m1, h2, m2 = m.groups()
            h1, h2 = int(h1), int(h2)
            m1, m2 = int(m1 or 0), int(m2 or 0)
            if not (5 <= h1 <= 13 and 12 <= h2 <= 24 and m1 < 60 and m2 < 60):
                continue
            start, end = h1 * 60 + m1, h2 * 60 + m2
            if 4 * 60 <= end - start <= 13 * 60:
                return start, end
    return None


@dataclass
class Vacancy:
    id: str
    url: str
    title: str = ""
    company: str = ""
    employer_id: str = ""
    salary_text: str = ""
    salary: Salary | None = None
    info_text: str = ""
    description: str = ""
    experience: str = ""
    schedule_days: list[str] = field(default_factory=list)
    hours_per_day: int | None = None
    work_formats: list[str] = field(default_factory=list)
    work_time: tuple[int, int] | None = None
    already_applied: bool = False

    def enrich(self) -> "Vacancy":
        self.salary = parse_salary(self.salary_text)
        self.schedule_days = parse_schedule_days(self.info_text, self.description)
        self.hours_per_day = parse_hours_per_day(self.info_text)
        self.work_formats = parse_work_formats(self.info_text)
        self.work_time = parse_work_time(self.info_text + "\n" + self.description)
        return self
