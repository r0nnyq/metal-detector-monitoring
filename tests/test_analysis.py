import numpy as np
import pytest

from mdmon.analysis import Engine
from mdmon.analysis.diagnosis import diagnose
from mdmon.analysis.features import segments
from mdmon.config import load_config
from mdmon.simulator import DAY, HOUR, DeviceSpec, FaultSpec, generate
from mdmon.storage import Storage

CFG = load_config()
START = 1_750_000_000 // DAY * DAY
TS = np.arange(START, START + 14 * DAY, 300)
FAULT_AT = START + 10 * DAY


def device(code=None, name="D", seed=5):
    return DeviceSpec(name, name, "", seed, [FaultSpec(code, FAULT_AT, 72)] if code else [])


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    d = tmp_path_factory.mktemp("m")
    e = Engine(CFG, Storage(d / "t.db", CFG.keys), d / "m.joblib", clock="data")
    e.train({f"D{i}": generate(CFG, device(name=f"D{i}", seed=50 + i), TS[TS < START + 7 * DAY]) for i in range(4)})
    return e


def test_segments_need_minimum_length_and_merge_close_runs():
    flags = np.array([0, 1, 0, 1, 1, 1, 0, 1, 1, 1, 0, 0, 0, 0, 0, 1, 1, 1], bool)
    assert segments(flags, 3, 2) == [(3, 9, 5), (15, 17, 17)]


def test_healthy_device_has_no_incidents(engine):
    r = engine.detect("D0", generate(CFG, device(name="D0", seed=50), TS))
    assert r["incidents"] == [] and r["forecast"] == []


@pytest.mark.parametrize("code", [f.code for f in CFG.faults])
def test_fault_is_found_after_it_starts_and_named(engine, code):
    r = engine.detect("D1", generate(CFG, device(code, "D1", 51), TS))
    assert len(r["incidents"]) == 1
    inc = r["incidents"][0]
    assert inc["active"] and inc["body"]["cause"]["code"] == code
    assert FAULT_AT <= inc["detected_at"] < FAULT_AT + 48 * HOUR


def test_device_without_baseline_is_checked_by_limits_only(engine):
    r = engine.detect("new", generate(CFG, device("TX_DRIVER", "new", 9), TS))
    assert {f["method"] for f in r["incidents"][0]["body"]["findings"]} == {"threshold"}


def test_device_may_report_only_some_parameters(tmp_path):
    keys = ["tx_current", "supply_voltage", "rx_noise"]
    data = generate(CFG, device("TX_DRIVER", "P", 77), TS)
    data[[k for k in CFG.keys if k not in keys]] = np.nan
    e = Engine(CFG, Storage(tmp_path / "t.db", CFG.keys), tmp_path / "m.joblib")
    e.train({"P": data[data.index < START + 7 * DAY]})
    r = e.detect("P", data)
    assert [i["body"]["cause"]["code"] for i in r["incidents"]] == ["TX_DRIVER"]
    assert "ml" in {f["method"] for f in r["incidents"][0]["body"]["findings"]}


def test_forecast_points_to_next_limit(engine):
    data = generate(CFG, DeviceSpec("D2", "", "", 52, [FaultSpec("OSC_DRIFT", FAULT_AT, 240)]), TS)
    f = next(f for f in engine.detect("D2", data)["forecast"] if f["param"] == "tx_frequency")
    assert f["level"] == 1 and f["limit"] == 10.05
    assert f["eta_hours"] == pytest.approx((0.05 - 0.08 * 96 / 240) / 0.08 * 240, rel=0.25)


def test_emi_is_not_reported_when_power_supply_explains_noise():
    assert "EMI" not in [c["code"] for c in diagnose(CFG, {"rx_noise": 20, "psu_ripple": 20})]


def test_incident_keeps_number_and_first_detection_in_short_window(store, engine):
    e = Engine(CFG, store, engine.model_path, clock="data")
    store.upsert_device({"id": "D1", "name": "x"})
    ts = np.arange(START, START + 20 * DAY, 300)
    store.add_frame("D1", generate(CFG, device("COIL_IMBALANCE", "D1", 51), ts))
    e.analyze("D1", full=True)
    [before] = store.incidents("D1")
    store.acknowledge(before["id"], "инженер")
    e.analyze("D1")
    [after] = store.incidents("D1")
    assert after["acknowledged"] and after["id"] == before["id"]
    assert (after["started_at"], after["detected_at"]) == (before["started_at"], before["detected_at"])
    assert after["findings"] == before["findings"]
    assert sum(x["code"] == "INCIDENT" for x in store.events("D1")) == 1


@pytest.fixture
def broken(store, engine):
    """Устройство с историей и открытым отклонением."""
    e = Engine(CFG, store, engine.model_path, clock="data")
    store.upsert_device({"id": "D1", "name": "x"})
    store.add_frame("D1", generate(CFG, device("COIL_IMBALANCE", "D1", 51), TS))
    assert e.analyze("D1", full=True)["status"] == "warning"
    return e


def test_false_alarm_closes_incident_until_it_gets_worse(broken, store):
    [i] = store.incidents("D1", active=True)
    store.set_verdict(i["id"], "false_alarm", None, i["cause"]["code"], "", "инженер", 1)
    assert broken.analyze("D1")["status"] == "ok" and store.incidents("D1", active=True) == []
    later = np.arange(TS[-1] + 300, TS[-1] + 3 * DAY, 300)
    store.add_frame("D1", generate(CFG, DeviceSpec("D1", "", "", 51, [FaultSpec("COIL_IMBALANCE", FAULT_AT, 72),
                                                                     FaultSpec("TX_DRIVER", int(later[0]), 24)]), later))
    broken.analyze("D1")
    [i] = store.incidents("D1", active=True)
    assert i["verdict"] is None and i["level"] == 2


def test_repair_closes_incident_and_new_norm_is_learned(broken, store):
    """После замены узла показания другие: старая норма дала бы ложную тревогу, новая — нет."""
    fixed_at = int(TS[-1]) + 300
    ts = np.arange(fixed_at, fixed_at + 5 * DAY, 300)
    data = generate(CFG, DeviceSpec("D1", "", "", 51, shift_from=fixed_at), ts)
    assert broken.detect("D1", data)["incidents"], "проверка бессмысленна, если старая норма молчит"

    store.maintenance("D1", fixed_at, "Ремонт", relearn=True)
    assert store.incidents("D1", active=True) == []
    assert broken.analyze("D1")["summary"] == "Ожидаются данные после ремонта"
    store.add_frame("D1", data[data.index < fixed_at + DAY])
    s = broken.analyze("D1")
    assert not s["learned"] and s["learning_until"] == fixed_at + 2 * DAY and s["status"] == "ok"
    store.add_frame("D1", data)
    s = broken.analyze("D1")
    assert s["learned"] and s["status"] == "ok" and len(store.incidents("D1")) == 1

    later = np.arange(ts[-1] + 300, ts[-1] + 3 * DAY, 300)
    store.add_frame("D1", generate(CFG, DeviceSpec("D1", "", "", 51, [FaultSpec("TX_DRIVER", int(later[0]), 48)],
                                                  shift_from=fixed_at), later))
    broken.analyze("D1")
    [new] = store.incidents("D1", active=True)
    assert new["cause"]["code"] == "TX_DRIVER"


def test_sensitivity_changes_detection_time(engine):
    data = generate(CFG, DeviceSpec("D1", "", "", 51, [FaultSpec("OSC_DRIFT", FAULT_AT, 100)]), TS)
    high, normal, low = (engine.detect("D1", data, sensitivity=s)["incidents"][0]["detected_at"]
                         for s in ("high", "normal", "low"))
    assert FAULT_AT < high < normal < low


def test_parts_of_one_measurement_are_merged(store):
    store.upsert_device({"id": "D1", "name": "x"})
    store.add_telemetry([("D1", 100, {"tx_current": 1.5})])
    store.add_telemetry([("D1", 100, {"rx_noise": 12.0})])
    row = store.telemetry("D1").loc[100]
    assert (row["tx_current"], row["rx_noise"]) == (1.5, 12.0)
