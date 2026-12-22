"""Генератор синтетической телеметрии с заложенными неисправностями.

Значения вычисляются как функция времени: норма конкретного устройства +
суточные циклы + влияние неисправности + шум. Поэтому тем же кодом можно
создать и историю, и живой поток.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .config import Config

HOUR = 3600
DAY = 24 * HOUR


@dataclass
class FaultSpec:
    code: str
    start: int
    ramp_hours: float
    severity: float = 1.0
    end: int | None = None  # момент ремонта
    always: bool = False  # помехи круглосуточно, а не только в рабочие часы


@dataclass
class DeviceSpec:
    id: str
    name: str
    location: str
    seed: int
    faults: list[FaultSpec] = field(default_factory=list)
    offline_from: int | None = None
    shift_from: int | None = None  # после замены узла прибор исправен, но показания другие
    weekends_off: bool = False  # в выходные прибором почти не пользуются
    model: str = "MD-X200"
    firmware: str = "2.4.1"


def _progress(ts: np.ndarray, f: FaultSpec) -> np.ndarray:
    p = np.clip((ts - f.start) / (f.ramp_hours * HOUR), 0, 1)
    p[ts < f.start] = 0
    if f.end is not None:
        p[ts >= f.end] = 0
    return p * f.severity


def generate(cfg: Config, dev: DeviceSpec, ts: np.ndarray) -> pd.DataFrame:
    ts = np.asarray(ts, dtype=np.int64)
    traits = np.random.default_rng(dev.seed)  # постоянные особенности устройства
    # Шум зависит от времени начала блока, чтобы живой поток не повторял историю.
    rng = np.random.default_rng([dev.seed, int(ts[0]) if len(ts) else 0])
    n = len(ts)
    hour = (ts % DAY) / HOUR
    day_cycle = np.sin(2 * np.pi * (hour - 9) / 24)
    work = 1 / (1 + np.exp(-(hour - 8) * 2)) * 1 / (1 + np.exp((hour - 19) * 2))
    if dev.weekends_off:
        work = work * ((ts // DAY + 3) % 7 < 5)  # 1 января 1970 года — четверг

    noise = {p.key: rng.normal(0, p.noise, n) for p in cfg.parameters}
    off = {p.key: traits.normal(0, p.noise * 1.5) for p in cfg.parameters}

    v: dict[str, np.ndarray] = {}
    v["ambient_temp"] = 22 + off["ambient_temp"] * 3 + 3 * day_cycle + noise["ambient_temp"]
    v["cpu_load"] = 30 + off["cpu_load"] + 12 * work + noise["cpu_load"]
    v["fan_rpm"] = 3000 + off["fan_rpm"] + noise["fan_rpm"]
    v["supply_voltage"] = 24 + off["supply_voltage"] - 0.10 * work + noise["supply_voltage"]
    v["psu_ripple"] = 40 + off["psu_ripple"] + noise["psu_ripple"]
    v["tx_frequency"] = 10 + off["tx_frequency"] + noise["tx_frequency"]
    v["rx_noise"] = 12 + off["rx_noise"] + 1.0 * work + noise["rx_noise"]
    v["coil_balance"] = 3 + off["coil_balance"] + noise["coil_balance"]
    v["phase_offset"] = off["phase_offset"] + noise["phase_offset"]
    tx_factor = np.ones(n)
    comm_rate = np.full(n, 0.05)
    heat = np.zeros(n)

    for f in dev.faults:
        p = _progress(ts, f)
        if f.code == "OSC_DRIFT":
            v["tx_frequency"] += 0.08 * p
            v["phase_offset"] += 1.6 * p
        elif f.code == "COOLING_FAILURE":
            v["fan_rpm"] -= 2100 * p
            heat += 30 * p**1.5
        elif f.code == "PSU_DEGRADATION":
            v["psu_ripple"] += 70 * p
            v["supply_voltage"] -= 1.0 * p
            v["rx_noise"] += 8 * p
        elif f.code == "COIL_IMBALANCE":
            v["coil_balance"] += np.where(p > 0, 2.0 * f.severity + 3.0 * p, 0)
            v["phase_offset"] += 0.7 * p
        elif f.code == "EMI":
            v["rx_noise"] += np.where(p > 0, 10 * f.severity * (1 if f.always else work), 0)
        elif f.code == "TX_DRIVER":
            tx_factor -= 0.24 * p
        elif f.code == "COMM_FAULT":
            comm_rate += 9 * p
        elif f.code == "CONTROLLER_OVERLOAD":
            v["cpu_load"] += 50 * p
        else:
            raise ValueError(f"Неизвестная неисправность: {f.code}")

    if dev.shift_from is not None:
        after = ts >= dev.shift_from
        v["supply_voltage"] += 0.45 * after
        v["tx_frequency"] += 0.022 * after
        v["coil_balance"] += 1.2 * after

    # Физические связи между параметрами.
    v["tx_current"] = 1.5 * tx_factor * v["supply_voltage"] / 24 + off["tx_current"] + noise["tx_current"]
    v["board_temp"] = (v["ambient_temp"] + 14 + 0.06 * (v["cpu_load"] - 30) + heat
                       + off["board_temp"] + noise["board_temp"])
    v["comm_errors"] = rng.poisson(comm_rate).astype(float)
    v["cpu_load"] = np.clip(v["cpu_load"], 0, 100)
    v["fan_rpm"] = np.clip(v["fan_rpm"], 0, None)

    df = pd.DataFrame({k: v[k] for k in cfg.keys}, index=pd.Index(ts, name="ts"))
    for p in cfg.parameters:
        df[p.key] = df[p.key].round(max(p.digits, 0) + 1 if p.digits else 0)
    keep = np.ones(n, bool)
    if dev.offline_from is not None:
        keep &= ts < dev.offline_from
    # Ошибки связи приводят и к потере части измерений.
    keep &= rng.random(n) > np.clip((comm_rate - 0.05) / 9, 0, 1) * 0.3
    return df[keep]


def demo_fleet(now: int) -> list[DeviceSpec]:
    """Парк для демонстрации: исправные устройства и разные стадии отказов."""
    h = lambda x: now - int(x * HOUR)  # noqa: E731
    return [
        DeviceSpec("MD-001", "Рамка 1", "Главный вход", 101),
        DeviceSpec("MD-002", "Рамка 2", "Главный вход", 102, [FaultSpec("OSC_DRIFT", h(110), 240)]),
        DeviceSpec("MD-003", "Рамка 3", "Служебный вход", 103, [FaultSpec("COOLING_FAILURE", h(60), 66)]),
        DeviceSpec("MD-004", "Рамка 4", "Склад A", 104, [FaultSpec("PSU_DEGRADATION", h(290), 90, 0.9, end=h(205))]),
        DeviceSpec("MD-005", "Рамка 5", "Склад A", 105, [FaultSpec("PSU_DEGRADATION", h(190), 260)]),
        DeviceSpec("MD-006", "Рамка 6", "Склад Б", 106, [FaultSpec("COIL_IMBALANCE", h(36), 120)]),
        DeviceSpec("MD-007", "Рамка 7", "Производство", 107, [FaultSpec("EMI", h(80), 1)]),
        DeviceSpec("MD-008", "Рамка 8", "Производство", 108),
        DeviceSpec("MD-009", "Рамка 9", "Проходная", 109, [FaultSpec("TX_DRIVER", h(72), 80)]),
        DeviceSpec("MD-010", "Рамка 10", "Проходная", 110, [FaultSpec("COMM_FAULT", h(48), 60)], offline_from=h(2)),
    ]


def demo_events(dev: DeviceSpec, start: int, now: int) -> list[tuple[str, int, str, str, str]]:
    """Журнал событий: самотестирование, ремонт, потеря связи."""
    rows = []
    t = (start // DAY + 1) * DAY + 3 * HOUR
    while t < (dev.offline_from or now):
        rows.append((dev.id, t, "SELF_TEST", "info", "Ежесуточное самотестирование выполнено"))
        t += DAY
    for f in dev.faults:
        if f.end:
            rows.append((dev.id, f.end, "MAINTENANCE", "info", "Проведён ремонт, устройство возвращено в работу"))
    if dev.offline_from:
        rows.append((dev.id, dev.offline_from, "LINK_LOST", "error", "Потеряна связь с устройством"))
    return rows
