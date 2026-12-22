import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from mdmon.analysis import Engine
from mdmon.api import create_app
from mdmon.auth import ROLES, hash_password
from mdmon.config import load_config
from mdmon.simulator import DAY, HOUR, DeviceSpec, FaultSpec, generate

CFG = load_config()


PASSWORD = "надёжный пароль"
KEY = {"X-API-Key": "secret"}


@pytest.fixture
def make(store, tmp_path):
    """Приложение с пользователями трёх ролей; возвращает клиента, вошедшего под нужной ролью."""
    engine = Engine(CFG, store, tmp_path / "m.joblib")
    for role in ROLES:
        store.save_user(role, role, role, hash_password(PASSWORD))
    with TestClient(create_app(CFG, engine, api_key="secret", interval=0.05)) as root:
        def login(role=None):
            c = TestClient(root.app)
            if role:
                assert c.post("/api/v1/login", json={"login": role, "password": PASSWORD}).status_code == 200
            return c
        yield login


@pytest.fixture
def client(make):
    return make("admin")


def test_full_path_from_ingest_to_report(client):
    """Регистрация, передача истории, обучение, обнаружение, отметка, отчёт."""
    now = int(time.time()) // 300 * 300
    dev = DeviceSpec("X-1", "<b>Рамка</b>", "Вход", 3, [FaultSpec("TX_DRIVER", now - 60 * HOUR, 60)])
    assert client.post("/api/v1/devices", json={"id": dev.id, "name": dev.name}).status_code == 201
    df = generate(CFG, dev, np.arange(now - 12 * DAY, now + 1, 300))
    rows = [{"device_id": dev.id, "ts": int(t), "values": v} for t, v in zip(df.index, df.to_dict("records"), strict=True)]
    assert client.post("/api/v1/telemetry", json=rows).json() == {"accepted": len(rows)}
    assert client.post("/api/v1/model/train").json()["devices"] == [dev.id]
    for _ in range(100):
        d = client.get("/api/v1/devices/X-1").json()
        if d["incidents"] and d["ml_score"]:
            break
        time.sleep(0.05)
    assert d["status"] == "critical" and d["incidents"][0]["cause"]["code"] == "TX_DRIVER"
    assert client.post(f"/api/v1/incidents/{d['incidents'][0]['id']}/ack").status_code == 200
    assert client.get("/api/v1/incidents?active=true").json()[0]["acknowledged"]
    t = client.get("/api/v1/devices/X-1/telemetry?hours=72&points=100").json()
    assert 0 < len(t["ts"]) <= 101 and len(t["ts"]) == len(t["score"]) == len(t["values"]["tx_current"])
    html = client.get("/api/v1/devices/X-1/report?utc_offset=300").text
    assert "Деградация выходного каскада" in html and "UTC+05:00" in html
    assert "<b>Рамка</b>" not in html and "&lt;b&gt;Рамка" in html
    assert "X-1;Деградация" in client.get("/api/v1/report?format=csv").text


def test_silent_device_becomes_offline(client):
    client.post("/api/v1/devices", json={"id": "A", "name": "A"})
    assert client.get("/api/v1/devices/A").json()["status"] == "no_data"
    client.post("/api/v1/telemetry", json=[{"device_id": "A", "ts": int(time.time()) - 7200, "values": {"tx_current": 1.5}}])
    time.sleep(0.3)
    assert client.get("/api/v1/devices/A").json()["status"] == "offline"


@pytest.mark.parametrize("item,code", [
    ({"device_id": "нет", "values": {"tx_current": 1}}, 422),
    ({"device_id": "B", "values": {"tx_current": 1}}, 404),
    ({"device_id": "A", "values": {"unknown": 1}}, 422),
    ({"device_id": "A", "values": {}}, 422),
    ({"device_id": "A", "ts": 9_999_999_999, "values": {"tx_current": 1}}, 422),
])
def test_bad_telemetry_is_rejected(client, item, code):
    client.post("/api/v1/devices", json={"id": "A", "name": "A"})
    assert client.post("/api/v1/telemetry", json=[item]).status_code == code


def test_training_without_data_is_explained(client):
    r = client.post("/api/v1/model/train")
    assert r.status_code == 409 and "Недостаточно данных" in r.json()["detail"]


def test_key_and_login_are_required(make):
    guest = make()
    assert guest.get("/api/v1/health").status_code == 200
    assert guest.get("/api/v1/devices").status_code == 401
    assert guest.get("/api/v1/devices", headers={"X-API-Key": "wrong"}).status_code == 401
    assert guest.get("/api/v1/devices", headers=KEY).status_code == 200
    assert guest.post("/api/v1/devices", json={"id": "K", "name": "K"}, headers=KEY).status_code == 201
    assert guest.get("/api/v1/users", headers=KEY).status_code == 403


@pytest.mark.parametrize("method,path,body,minimum", [
    ("POST", "/telemetry", [{"device_id": "A", "values": {"tx_current": 1.5}}], "engineer"),
    ("POST", "/devices/A/maintenance", {}, "engineer"),
    ("PUT", "/devices/A/sensitivity", {"value": "low"}, "engineer"),
    ("POST", "/incidents/1/verdict", {"verdict": "confirmed"}, "engineer"),
    ("POST", "/incidents/1/ack", None, "operator"),
    ("GET", "/users", None, "admin"),
    ("GET", "/audit", None, "admin"),
    ("GET", "/notifications", None, "admin"),
    ("POST", "/notifications/test", None, "admin"),
])
def test_roles_limit_actions(make, method, path, body, minimum):
    make("admin").post("/api/v1/devices", json={"id": "A", "name": "A"})
    for i, role in enumerate(ROLES):
        code = make(role).request(method, "/api/v1" + path, json=body).status_code
        assert (code == 403) == (i < list(ROLES).index(minimum)), (role, code)


def test_password_change_and_blocking_end_sessions(make):
    admin, operator = make("admin"), make("operator")
    user = {"login": "operator", "name": "Оператор", "role": "operator"}
    assert admin.put("/api/v1/users", json=user | {"password": "короткий"}).status_code == 422
    assert admin.put("/api/v1/users", json=user | {"password": "другой пароль"}).status_code == 200
    assert operator.get("/api/v1/me").status_code == 401
    admin.put("/api/v1/users", json=user | {"disabled": True})
    assert make().post("/api/v1/login", json={"login": "operator", "password": "другой пароль"}).status_code == 401
    assert admin.put("/api/v1/users", json={"login": "admin", "name": "a", "role": "operator"}).status_code == 422
    assert "password" not in admin.get("/api/v1/users").text


def test_password_guessing_is_slowed_down(make):
    c = make()
    codes = [c.post("/api/v1/login", json={"login": "admin", "password": "x"}).status_code for _ in range(7)]
    assert codes == [401] * 5 + [429] * 2


def test_logout_ends_session(make):
    c = make("engineer")
    token = c.cookies["session"]
    c.post("/api/v1/logout")
    assert make().get("/api/v1/me", cookies={"session": token}).status_code == 401


@pytest.mark.parametrize("ts", [5000, int(time.time()) + 3600])
def test_wrong_device_clock_is_rejected(client, ts):
    """Одно измерение из 1970 года навсегда сдвинуло бы период изучения нормы."""
    client.post("/api/v1/devices", json={"id": "C-1", "name": "Рамка"})
    r = client.post("/api/v1/telemetry", json=[{"device_id": "C-1", "ts": ts, "values": {"tx_current": 1.5}}])
    assert r.status_code == 422 and "часы" in r.json()["detail"]
    assert client.post("/api/v1/events", json={"device_id": "C-1", "ts": ts, "code": "X", "message": "x"}).status_code == 422
