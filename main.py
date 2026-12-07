"""Консольный режим (для Windows-приложения см. app.py).

  python main.py login            — войти в hh (откроется браузер)
  python main.py run --dry-run    — только показать в Telegram, что подошло бы
  python main.py run              — откликаться по кругу
  python main.py run --once       — один проход и выход
  python main.py check 123456     — проверить одну вакансию по фильтрам
"""
from __future__ import annotations

import argparse
import logging

import yaml

from engine import Engine, card, plain
from filters import evaluate
from storage import Store
from telegram_bot import TG


def load_config(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def main():
    ap = argparse.ArgumentParser(description="Автоотклики hh.ru / hh.kz")
    ap.add_argument("command", choices=["login", "run", "check"])
    ap.add_argument("vacancy_id", nargs="?")
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("--dry-run", action="store_true", help="не откликаться, только присылать подходящие")
    ap.add_argument("--once", action="store_true", help="один проход и выход")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(args.config)
    store = Store(cfg.get("db_path", "hh.db"))
    t = cfg.get("telegram") or {}
    tg = TG(t.get("bot_token"), t.get("chat_id"), store)
    eng = Engine(cfg, store, tg, on_log=print)

    if args.command == "login":
        eng.login()
    elif args.command == "check":
        if not args.vacancy_id:
            ap.error("укажи id вакансии: python main.py check 123456")
        eng._open()
        try:
            v = eng.hh.open_vacancy(args.vacancy_id)
            ok, why, bad = evaluate(v, cfg.get("filters") or {}, store.blacklist(cfg.get("blacklist") or {}))
            print(plain(card(v, "ПОДХОДИТ:" if ok else "НЕ ПОДХОДИТ:", why, bad)))
        finally:
            eng._close()
    else:
        tg.start_polling()
        try:
            eng.run(dry=args.dry_run, repeat=not args.once)
        except KeyboardInterrupt:
            eng.stop.set()


if __name__ == "__main__":
    main()
