"""Шлюз: читает приборы по Modbus TCP и MQTT и передаёт измерения в REST API.

Измерения сначала попадают в файл-буфер, поэтому при обрыве связи с сервером не теряются.
Повторная отправка безопасна: сервер объединяет записи с одинаковым временем.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
import time
import urllib.error
from pathlib import Path

from .agent import call

log = logging.getLogger("mdmon.gateway")
BATCH = 1000


class Outbox:
    def __init__(self, path: Path, limit: int = 1_000_000):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db, self.lock, self.limit = sqlite3.connect(path, check_same_thread=False), threading.Lock(), limit
        with self.lock, self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY, body TEXT NOT NULL)")

    def put(self, device_id: str, values: dict[str, float], ts: int | None = None) -> None:
        body = json.dumps({"device_id": device_id, "ts": ts or int(time.time()), "values": values})
        with self.lock, self.db:
            self.db.execute("INSERT INTO outbox(body) VALUES(?)", (body,))
            # Если сервер недоступен очень долго, освобождаем место за счёт самых старых измерений.
            self.db.execute("DELETE FROM outbox WHERE id <= (SELECT MAX(id) FROM outbox) - ?", (self.limit,))

    def take(self) -> list[tuple[int, dict]]:
        with self.lock:
            return [(i, json.loads(b)) for i, b in
                    self.db.execute("SELECT id, body FROM outbox ORDER BY id LIMIT ?", (BATCH,))]

    def drop(self, ids: list[int]) -> None:
        with self.lock, self.db:
            self.db.executemany("DELETE FROM outbox WHERE id=?", [(i,) for i in ids])


def flush(outbox: Outbox, url: str, key: str) -> int:
    """Отправляет накопленное. Возвращает число принятых измерений."""
    sent = 0
    while rows := outbox.take():
        try:
            call(f"{url}/api/v1/telemetry", [b for _, b in rows], key)
            sent += len(rows)
        except urllib.error.HTTPError as e:
            if e.code not in (404, 422):  # ключ или сбой сервера: данные ни при чём, оставляем в буфере
                raise
            # Одно неверное измерение не должно останавливать остальные.
            for _, b in rows:
                try:
                    call(f"{url}/api/v1/telemetry", [b], key)
                    sent += 1
                except urllib.error.HTTPError as one:
                    if one.code not in (404, 422):
                        raise
                    log.error("Измерение %s отклонено: %s", b["device_id"], one.read().decode(errors="replace"))
        outbox.drop([i for i, _ in rows])
        if len(rows) < BATCH:
            break
    return sent


def convert(raw: object, spec: dict) -> float | None:
    """Число из показания прибора: value * scale + offset."""
    try:
        value = float(raw) * spec.get("scale", 1) + spec.get("offset", 0)
    except (TypeError, ValueError):
        return None
    return round(value, 6) if math.isfinite(value) else None


def poll_modbus(src: dict, outbox: Outbox, stop: threading.Event) -> None:
    from pymodbus.client import ModbusTcpClient

    client = ModbusTcpClient(src["host"], port=src.get("port", 502), timeout=5)
    while not stop.is_set():
        values: dict[str, float] = {}
        try:
            if not client.connected and not client.connect():
                raise ConnectionError("нет соединения")
            for r in src["registers"]:
                kind = client.DATATYPE[r.get("type", "uint16").upper()]
                read = client.read_input_registers if r.get("table") == "input" else client.read_holding_registers
                reply = read(r["address"], count=kind.value[1], device_id=src.get("unit", 1))
                if reply.isError():
                    log.warning("%s: регистр %s не прочитан: %s", src["device_id"], r["address"], reply)
                    continue
                raw = client.convert_from_registers(reply.registers, kind, word_order=r.get("word_order", "big"))
                if (v := convert(raw, r)) is not None:
                    values[r["param"]] = v
        except Exception as e:  # обрыв связи с одним прибором не останавливает шлюз
            log.warning("%s: Modbus %s: %s", src["device_id"], src["host"], e)
            client.close()
        if values:
            outbox.put(src["device_id"], values)
        stop.wait(src.get("every_seconds", 60))
    client.close()


def listen_mqtt(src: dict, outbox: Outbox, stop: threading.Event) -> None:
    import paho.mqtt.client as mqtt

    position = src["topic"].split("/").index("+")  # на месте «+» в теме стоит номер устройства

    def on_connect(client, _data, _flags, reason, _props) -> None:
        if reason.is_failure:
            log.error("MQTT %s: %s", src["host"], reason)
        else:
            client.subscribe(src["topic"], qos=1)

    def on_message(_client, _data, msg) -> None:
        try:
            body = json.loads(msg.payload)
            ts = body.get(src["time_field"]) if src.get("time_field") else None
            values = {f["param"]: v for f in src["fields"] if (v := convert(body.get(f["field"]), f)) is not None}
            if values:
                outbox.put(msg.topic.split("/")[position], values, int(ts) if ts else None)
        except Exception as e:
            log.warning("MQTT %s: сообщение пропущено: %s", msg.topic, e)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect, client.on_message = on_connect, on_message
    if src.get("username"):
        client.username_pw_set(src["username"], os.environ.get("MDMON_MQTT_PASSWORD", ""))
    if src.get("tls"):
        client.tls_set()
    client.connect_async(src["host"], src.get("port", 1883))
    client.loop_start()  # при обрыве библиотека подключается заново сама
    stop.wait()
    client.loop_stop()
    client.disconnect()


def run_gateway(path: Path, key: str, outbox: Outbox, stop: threading.Event | None = None) -> None:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    url, stop = cfg["server"].rstrip("/"), stop or threading.Event()
    for kind, target in (("modbus", poll_modbus), ("mqtt", listen_mqtt)):
        for src in cfg.get(kind, []):
            threading.Thread(target=target, args=(src, outbox, stop), daemon=True, name=kind).start()
    log.info("Шлюз запущен: Modbus — %d, MQTT — %d", len(cfg.get("modbus", [])), len(cfg.get("mqtt", [])))
    while not stop.wait(cfg.get("send_seconds", 5)):
        try:
            if sent := flush(outbox, url, key):
                log.info("Передано измерений: %d", sent)
        except OSError as e:
            log.warning("Сервер недоступен или отказал (%s), измерения остаются в буфере", e)
