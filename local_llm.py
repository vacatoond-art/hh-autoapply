"""Встроенная нейросеть для писем: Qwen3-4B-Instruct-2507 (Apache-2.0) через llama.cpp.

Модель (~2,5 ГБ) скачивается один раз в %APPDATA%\\HHAutoApply\\models и дальше
работает без интернета и без ключей. Нужно ~4 ГБ свободной памяти.
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

import requests

import appconfig

log = logging.getLogger("local_llm")

MODEL_NAME = "Qwen3-4B-Instruct-2507 (Q4_K_M)"
MODEL_FILE = "Qwen3-4B-Instruct-2507-Q4_K_M.gguf"
MODEL_URL = ("https://huggingface.co/lmstudio-community/Qwen3-4B-Instruct-2507-GGUF/"
             f"resolve/main/{MODEL_FILE}")
MODEL_MIN_BYTES = 2_000_000_000          # всё, что меньше, — недокачанный файл
MODEL_SIZE_HUMAN = "≈2,5 ГБ"

_lock = threading.Lock()
_llm = None


class Cancelled(Exception):
    pass


def models_dir() -> Path:
    d = appconfig.app_dir() / "models"
    d.mkdir(parents=True, exist_ok=True)
    return d


def model_path() -> Path:
    return models_dir() / MODEL_FILE


def runtime_available() -> bool:
    """Есть ли движок llama.cpp (в собранной программе — всегда)."""
    try:
        import llama_cpp  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def is_downloaded() -> bool:
    p = model_path()
    return p.exists() and p.stat().st_size >= MODEL_MIN_BYTES


def download(progress=None, stop: threading.Event | None = None):
    """Качает модель с докачкой. progress(done_bytes, total_bytes)."""
    final = model_path()
    part = final.with_suffix(".part")
    done = part.stat().st_size if part.exists() else 0
    headers = {"Range": f"bytes={done}-"} if done else {}
    with requests.get(MODEL_URL, headers=headers, stream=True, timeout=60) as r:
        if r.status_code == 416:          # уже всё скачано
            r.close()
        else:
            r.raise_for_status()
            if done and r.status_code != 206:  # сервер не умеет докачку — начинаем заново
                done = 0
            total = done + int(r.headers.get("Content-Length", 0) or 0)
            with open(part, "ab" if done else "wb") as f:
                for chunk in r.iter_content(chunk_size=1 << 20):
                    if stop is not None and stop.is_set():
                        raise Cancelled()
                    if chunk:
                        f.write(chunk)
                        done += len(chunk)
                        if progress:
                            progress(done, total)
    if part.stat().st_size < MODEL_MIN_BYTES:
        raise RuntimeError("файл модели скачался не полностью — попробуй ещё раз")
    os.replace(part, final)


def delete_model():
    unload()
    for p in (model_path(), model_path().with_suffix(".part")):
        try:
            p.unlink()
        except FileNotFoundError:
            pass


def _load():
    global _llm
    if _llm is None:
        if not is_downloaded():
            raise RuntimeError("встроенная модель не скачана (Письмо → Нейросеть…)")
        from llama_cpp import Llama
        threads = max(2, (os.cpu_count() or 4) - 1)
        log.info("Загружаю модель, потоков: %d", threads)
        _llm = Llama(model_path=str(model_path()), n_ctx=4096, n_threads=threads, verbose=False)
    return _llm


def chat(messages: list[dict], max_tokens: int = 450, temperature: float = 0.7) -> str:
    with _lock:
        llm = _load()
        out = llm.create_chat_completion(messages=messages, max_tokens=max_tokens,
                                         temperature=temperature, top_p=0.9,
                                         repeat_penalty=1.1)
    return (out["choices"][0]["message"]["content"] or "").strip()


def unload():
    """Освобождает память (~3 ГБ) после прохода."""
    global _llm
    with _lock:
        _llm = None
