"""Уведомления, шлюз и демонстрация — с настоящими серверами на локальных портах."""

import json
import shutil
import socket
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import pytest
from fastapi.testclient import TestClient

from mdmon import gateway, notify
from mdmon.analysis import Engine
from mdmon.api import create_app
from mdmon.config import load_config
from mdmon.demo import Scenario, build_demo
from mdmon.simulator import DAY, DeviceSpec, FaultSpec, generate

CFG = load_config()
TOKEN = "123:секрет".replace("секрет", "SECRET")


def wait_for(check, seconds=8):
    end = time.time() + seconds
    while time.time() < end:
        if result := check():
            return result
        time.sleep(0.02)
    raise AssertionError("не дождались")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Web:
    """Записывает запросы и отвечает заданным кодом."""

    def __init__(self):
        self.got, self.codes = [], []
        web = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                code = web.codes.pop(0) if web.codes else 200
                web.got.append((self.path, body, code))
                self.send_response(code)
                self.end_headers()
                self.wfile.write(b'{"description": "chat not found"}')

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def web():
    w = Web()
    yield w
    w.server.shutdown()


# --- уведомления -----------------------------------------------------------
@pytest.fixture
def notifier(store, tmp_path, web, monkeypatch):
    monkeypatch.setenv("MDMON_TELEGRAM_URL", web.url)
    monkeypatch.setattr(notify.Notifier, "PAUSES", (0.01, 0.01))
    notify.save(store, {"min_level": 1, "offline": True, "email": dict(notify.DEFAULTS["email"]),
                        "telegram": {"enabled": True, "token": TOKEN, "chat_id": "42"}})
    n = notify.Notifier(store, Engine(CFG, store, tmp_path / "m.joblib", clock="data"))
    n.start()
    yield n
    n.close()


def add_broken_device(store, engine):
    store.upsert_device({"id": "D1", "name": "Рамка"})
    start = 1_750_000_000 // DAY * DAY
    store.add_frame("D1", generate(CFG, DeviceSpec("D1", "", "", 5, [FaultSpec("TX_DRIVER", start + DAY, 24)]),
                                   np.arange(start, start + 3 * DAY, 300)))
    engine.analyze("D1")
    return start


def test_incident_is_reported_once(notifier, store, web):
    add_broken_device(store, notifier.engine)
    notifier.check()
    notifier.check()
    path, body, _ = wait_for(lambda: web.got)[0]
    assert path == f"/bot{TOKEN}/sendMessage" and body["chat_id"] == "42"
    assert "Критично: D1 (Рамка)" in body["text"] and "Что сделать" in body["text"]
    time.sleep(0.2)
    assert len(web.got) == 1


def test_failed_delivery_is_repeated_and_token_is_not_leaked(notifier, store, web):
    web.codes = [400, 500]
    add_broken_device(store, notifier.engine)
    notifier.check()
    wait_for(lambda: len(web.got) == 3 and notifier.last == {"telegram": None})
    web.codes = [400]
    error = notify.deliver(notify.load(store), "s", "t")["telegram"]
    assert "chat not found" in error and "SECRET" not in error


def test_lost_and_restored_link_is_reported(notifier, store, web):
    add_broken_device(store, notifier.engine)
    store.upsert_device({"id": "D2", "name": "Вторая"})
    last = store.bounds("D1")[1]
    row = {"tx_current": 1.5}
    store.add_telemetry([("D2", last, row)])
    notifier.check()
    wait_for(lambda: len(web.got) == 1)
    store.add_telemetry([("D1", last + 3600, row)])
    notifier.engine.analyze("D1")
    notifier.check()
    assert "Нет связи: D2" in wait_for(lambda: len(web.got) == 2 and web.got[1][1]["text"])
    store.add_telemetry([("D2", last + 3600, row)])
    notifier.engine.analyze("D2")
    notifier.check()
    assert "Связь восстановлена: D2" in wait_for(lambda: len(web.got) == 3 and web.got[2][1]["text"])


def test_email_is_sent(store):
    from aiosmtpd.controller import Controller

    class Inbox:
        mails = []

        async def handle_DATA(self, _server, _session, envelope):
            self.mails.append(envelope)
            return "250 OK"

    c = Controller(Inbox(), hostname="127.0.0.1", port=free_port())
    c.start()
    try:
        cfg = notify.load(store)
        cfg["email"] |= {"enabled": True, "host": "127.0.0.1", "port": c.port, "security": "none",
                         "sender": "md@example.com", "recipients": "a@example.com, b@example.com"}
        assert notify.deliver(cfg, "Проверка", "Текст") == {"email": None}
        assert Inbox.mails[0].rcpt_tos == ["a@example.com", "b@example.com"]
    finally:
        c.stop()
    assert "Письмо не отправлено" in notify.deliver(cfg, "s", "t")["email"]


# --- шлюз ------------------------------------------------------------------
def test_outbox_survives_server_failure_and_skips_bad_items(tmp_path, web):
    box = gateway.Outbox(tmp_path / "g.db")
    for d in ("A", "B", "C"):
        box.put(d, {"tx_current": 1.5}, ts=100)
    web.codes = [503]
    with pytest.raises(OSError):
        gateway.flush(box, web.url, "k")
    box = gateway.Outbox(tmp_path / "g.db")  # перезапуск шлюза
    assert len(box.take()) == 3
    web.codes = [404, 200, 404, 200]  # пакет отклонён, затем по одному: A принят, B нет, C принят
    assert gateway.flush(box, web.url, "k") == 2 and box.take() == []


def test_modbus_values_are_read_and_scaled(tmp_path):
    """Прибор — минимальный сервер Modbus TCP: функции 3 и 4 из таблиц регистров."""
    temp = struct.unpack(">HH", struct.pack(">f", 37.5))
    tables = {3: {0: 2410, 1: 0xFFF6}, 4: {10: temp[0], 11: temp[1]}}
    server = socket.create_server(("127.0.0.1", 0))

    def serve():
        conn, _ = server.accept()
        with conn:
            while head := conn.recv(12):
                tid, _, _, unit, fn, addr, count = struct.unpack(">HHHBBHH", head)
                data = b"".join(struct.pack(">H", tables[fn][addr + i]) for i in range(count))
                conn.sendall(struct.pack(">HHHBBB", tid, 0, 3 + len(data), unit, fn, len(data)) + data)

    threading.Thread(target=serve, daemon=True).start()
    box, stop = gateway.Outbox(tmp_path / "g.db"), threading.Event()
    src = {"device_id": "M", "host": "127.0.0.1", "port": server.getsockname()[1], "every_seconds": 60, "registers": [
        {"param": "supply_voltage", "address": 0, "scale": 0.01},
        {"param": "phase_offset", "address": 1, "type": "int16", "scale": 0.01},
        {"param": "board_temp", "address": 10, "type": "float32", "table": "input"}]}
    t = threading.Thread(target=gateway.poll_modbus, args=(src, box, stop), daemon=True)
    t.start()
    [(_, got)] = wait_for(box.take)
    stop.set()
    t.join(5)
    assert got["device_id"] == "M" and got["values"] == {"supply_voltage": 24.1, "phase_offset": -0.1, "board_temp": 37.5}


@pytest.mark.skipif(not shutil.which("mosquitto"), reason="нужен брокер mosquitto")
def test_mqtt_messages_are_received(tmp_path):
    import paho.mqtt.publish as publish
    port = free_port()
    broker = subprocess.Popen(["mosquitto", "-p", str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    box, stop = gateway.Outbox(tmp_path / "g.db"), threading.Event()
    src = {"host": "127.0.0.1", "port": port, "topic": "detectors/+/status", "time_field": "time",
           "fields": [{"param": "supply_voltage", "field": "voltage"}, {"param": "fan_rpm", "field": "fan"}]}
    try:
        threading.Thread(target=gateway.listen_mqtt, args=(src, box, stop), daemon=True).start()

        def send():
            for payload in ("не json", '{"voltage": "—"}', '{"voltage": 23.9, "fan": 3010, "time": 1750000000}'):
                try:
                    publish.single("detectors/MD-7/status", payload, qos=1, hostname="127.0.0.1", port=port)
                except OSError:
                    return False
            time.sleep(0.1)
            return box.take()

        got = wait_for(send)
        assert all(b == {"device_id": "MD-7", "ts": 1750000000, "values": {"supply_voltage": 23.9, "fan_rpm": 3010.0}}
                   for _, b in got)
    finally:
        stop.set()
        broker.terminate()


# --- демонстрация ----------------------------------------------------------
@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    folder = tmp_path_factory.mktemp("demo")
    engine, scenario = build_demo(CFG, folder=folder)
    with TestClient(create_app(CFG, engine, scenario=scenario, interval=0.05)) as c:
        yield c, scenario, folder


def feed(c, scenario, steps):
    now = c.get("/api/v1/devices").json()["now"]
    rows = [m for i in range(1, steps + 1) for m in scenario.generate(CFG, now + i * 300)]
    assert c.post("/api/v1/telemetry", json=rows).status_code == 202


def test_break_detect_and_repair(demo):
    c, scenario, folder = demo
    url = "/api/v1/devices/MD-001"
    assert c.get(url).json()["can_break"] and not c.get("/api/v1/devices/MD-003").json()["can_break"]
    assert c.post(url + "/break", json={"code": "COOLING_FAILURE"}).status_code == 200
    assert c.post(url + "/break", json={"code": "EMI"}).status_code == 409
    feed(c, scenario, 24)  # два часа модельного времени
    d = wait_for(lambda: (d := c.get(url).json())["status"] == "warning" and d)
    assert d["incidents"][0]["cause"]["code"] == "COOLING_FAILURE"
    assert Scenario.load(folder).broken("MD-001")

    assert c.post(url + "/maintenance", json={"note": "Заменён вентилятор"}).status_code == 200
    feed(c, scenario, 24)
    d = wait_for(lambda: (d := c.get(url).json())["values"] and d)
    assert d["status"] == "ok" and d["can_break"] and not any(i["active"] for i in d["incidents"])
    assert any("Заменён вентилятор" in e["message"] for e in d["events"])


def test_verdicts_are_counted(demo):
    c, *_ = demo
    [a, b, *_] = c.get("/api/v1/incidents?active=true").json()
    c.post(f"/api/v1/incidents/{a['id']}/verdict", json={"verdict": "confirmed"})
    c.post(f"/api/v1/incidents/{b['id']}/verdict", json={"verdict": "false_alarm", "note": "Шла уборка"})
    q = c.get("/api/v1/quality").json()
    assert (q["reviewed"], q["confirmed"], q["false_alarms"], q["cause_correct"]) == (2, 1, 1, 1)
    assert b["id"] not in [i["id"] for i in c.get("/api/v1/incidents?active=true").json()]
    assert "Шла уборка" in c.get("/api/v1/report?format=csv").text


def test_demo_role_limits_rights(demo):
    c, *_ = demo
    r = c.post("/api/v1/devices/MD-008/break", json={"code": "EMI"}, cookies={"demo_role": "operator"})
    assert r.status_code == 403
