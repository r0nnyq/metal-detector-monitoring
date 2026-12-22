"""Уведомления в Telegram и на почту о новых отклонениях, ухудшении и потере связи."""

from __future__ import annotations

import json
import logging
import os
import queue
import smtplib
import ssl
import threading
import urllib.error
import urllib.request
from email.message import EmailMessage

from .analysis import Engine
from .storage import Storage

log = logging.getLogger("mdmon")
DEFAULTS = {
    "min_level": 1, "offline": True,
    "telegram": {"enabled": False, "token": "", "chat_id": ""},
    "email": {"enabled": False, "host": "", "port": 587, "security": "starttls", "user": "", "password": "",
              "sender": "", "recipients": ""},
}
SECRETS = (("telegram", "token"), ("email", "password"))
LEVEL = {1: "Внимание", 2: "Критично"}


def load(store: Storage) -> dict:
    saved = store.setting("notify", {})
    return DEFAULTS | saved | {k: DEFAULTS[k] | saved.get(k, {}) for k in ("telegram", "email")}


def public(cfg: dict) -> dict:
    """Настройки без секретов: вместо них признак, что значение задано."""
    out = json.loads(json.dumps(cfg))
    for group, key in SECRETS:
        out[group][f"{key}_set"] = bool(out[group].pop(key))
    return out


def save(store: Storage, new: dict) -> None:
    old = load(store)
    for group, key in SECRETS:  # пустое поле означает «оставить прежнее»
        new[group][key] = new[group].get(key) or old[group][key]
    store.save_setting("notify", new)


def send_telegram(c: dict, text: str) -> None:
    base = os.environ.get("MDMON_TELEGRAM_URL", "https://api.telegram.org")
    body = json.dumps({"chat_id": c["chat_id"], "text": text[:4000]}).encode()
    req = urllib.request.Request(f"{base}/bot{c['token']}/sendMessage", body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15):
            pass
    except urllib.error.HTTPError as e:
        try:
            reason = json.load(e).get("description", "")
        except ValueError:
            reason = ""
        raise RuntimeError(f"Telegram отклонил сообщение: {e.code} {reason}".strip()) from None
    except (OSError, ValueError) as e:  # адрес с ключом бота в текст ошибки не попадает
        raise RuntimeError(f"Нет связи с Telegram: {getattr(e, 'reason', type(e).__name__)}") from None


def send_email(c: dict, subject: str, text: str) -> None:
    msg = EmailMessage()
    msg["Subject"], msg["From"] = subject, c["sender"]
    to = [a.strip() for a in c["recipients"].split(",") if a.strip()]
    msg["To"] = ", ".join(to)
    msg.set_content(text)
    try:
        tls = ssl.create_default_context()
        server = (smtplib.SMTP_SSL(c["host"], c["port"], timeout=20, context=tls) if c["security"] == "ssl"
                  else smtplib.SMTP(c["host"], c["port"], timeout=20))
        with server as s:
            if c["security"] == "starttls":
                s.starttls(context=tls)
            if c["user"]:
                s.login(c["user"], c["password"])
            s.send_message(msg, to_addrs=to)
    except smtplib.SMTPAuthenticationError:
        raise RuntimeError("Почтовый сервер не принял имя или пароль") from None
    except (OSError, smtplib.SMTPException) as e:
        raise RuntimeError(f"Письмо не отправлено: {e}") from None


def deliver(cfg: dict, subject: str, text: str) -> dict[str, str | None]:
    """Отправляет по всем включённым каналам. Возвращает ошибку или None для каждого."""
    result: dict[str, str | None] = {}
    for name, call in (("telegram", lambda: send_telegram(cfg["telegram"], f"{subject}\n\n{text}")),
                       ("email", lambda: send_email(cfg["email"], subject, text))):
        if cfg[name]["enabled"]:
            try:
                call()
                result[name] = None
            except RuntimeError as e:
                result[name] = str(e)
    return result


class Notifier(threading.Thread):
    """Отбирает новые события после анализа и отправляет их в фоне, повторяя при сбое."""

    PAUSES = (5, 30)

    def __init__(self, store: Storage, engine: Engine):
        super().__init__(daemon=True, name="notify")
        self.store, self.engine = store, engine
        self.queue: queue.Queue[tuple[str, str] | None] = queue.Queue(maxsize=1000)
        self.offline: dict[str, bool] = {}  # устройство без связи -> сообщили ли об этом
        self.started = False
        self.stop_event = threading.Event()
        self.last: dict[str, str | None] = {}

    def check(self) -> None:
        cfg = load(self.store)
        active = cfg["telegram"]["enabled"] or cfg["email"]["enabled"]
        lines = []
        if active:
            names = {d["id"]: d for d in self.store.devices()}
            for i in self.store.claim_notifications(cfg["min_level"]):
                d = names[i["device_id"]]
                place = f", {d['location']}" if d["location"] else ""
                lines.append(f"{LEVEL[i['level']]}: {d['id']} ({d['name']}{place})\n{i['title']}\n"
                             f"Что сделать: {i['cause']['recommendation']}")
        for d in self.store.devices():
            off = self.engine.status(d["id"])["status"] == "offline"
            was = d["id"] in self.offline
            if off and not was:
                tell = active and cfg["offline"] and self.started
                self.offline[d["id"]] = tell
                if tell:
                    lines.append(f"Нет связи: {d['id']} ({d['name']})")
            elif was and not off and self.offline.pop(d["id"]) and active:
                lines.append(f"Связь восстановлена: {d['id']} ({d['name']})")
        self.started = True
        if lines:
            subject = "Мониторинг металлодетекторов" + (f": {len(lines)} сообщений" if len(lines) > 1 else "")
            try:
                self.queue.put_nowait((subject, "\n\n".join(lines)))
            except queue.Full:
                log.error("Очередь уведомлений переполнена, сообщение потеряно")

    def run(self) -> None:
        while (item := self.queue.get()) is not None:
            cfg = load(self.store)
            for pause in (*self.PAUSES, None):
                self.last |= (result := deliver(cfg, *item))
                failed = {k: v for k, v in result.items() if v}
                if not failed:
                    break
                log.warning("Уведомление не доставлено: %s", "; ".join(failed.values()))
                for name in ("telegram", "email"):  # повторяем только там, где не получилось
                    cfg[name]["enabled"] = name in failed
                if pause is None or self.stop_event.wait(pause):
                    break

    def close(self) -> None:
        self.stop_event.set()
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass
