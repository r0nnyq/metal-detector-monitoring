"""Демонстрационный парк: создание истории и управление неисправностями на ходу."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict
from pathlib import Path

import numpy as np

from .analysis import Engine
from .config import DATA_DIR, Config
from .simulator import DAY, DeviceSpec, FaultSpec, demo_events, demo_fleet, generate
from .storage import Storage

HISTORY_DAYS = 30
RAMP_HOURS = 4


class Scenario:
    """Состояние имитатора. Лежит в файле, чтобы демонстрацию можно было продолжить после перезапуска."""

    FILE = "scenario.json"

    def __init__(self, path: Path, fleet: list[DeviceSpec]):
        self.path, self.fleet, self.lock = path, fleet, threading.Lock()

    @classmethod
    def load(cls, folder: Path) -> Scenario:
        raw = json.loads((folder / cls.FILE).read_text(encoding="utf-8"))
        return cls(folder / cls.FILE, [DeviceSpec(**d | {"faults": [FaultSpec(**f) for f in d["faults"]]}) for d in raw])

    def save(self) -> None:
        self.path.write_text(json.dumps([asdict(d) for d in self.fleet], ensure_ascii=False, indent=1), encoding="utf-8")

    def _device(self, device_id: str) -> DeviceSpec | None:
        return next((d for d in self.fleet if d.id == device_id), None)

    def broken(self, device_id: str) -> bool:
        d = self._device(device_id)
        return bool(d) and (d.offline_from is not None or any(f.end is None for f in d.faults))

    def can_break(self, device_id: str) -> bool:
        return self._device(device_id) is not None and not self.broken(device_id)

    def inject(self, device_id: str, code: str, now: int) -> None:
        with self.lock:
            self._device(device_id).faults.append(FaultSpec(code, now, RAMP_HOURS, always=True))
            self.save()

    def repair(self, device_id: str, now: int, replaced: bool) -> None:
        with self.lock:
            if d := self._device(device_id):
                for f in d.faults:
                    f.end = f.end or now
                d.offline_from = None
                if replaced:
                    d.shift_from = d.shift_from or now
                self.save()

    def generate(self, cfg: Config, ts: int) -> list[dict]:
        with self.lock:
            batch = []
            for dev in self.fleet:
                df = generate(cfg, dev, np.array([ts]))
                batch += [{"device_id": dev.id, "ts": int(t), "values": row}
                          for t, row in zip(df.index, df.to_dict("records"), strict=True)]
            return batch


def build_demo(cfg: Config, now: int | None = None, folder: Path = DATA_DIR) -> tuple[Engine, Scenario]:
    step = cfg.sampling_minutes * 60
    now = (now or int(time.time())) // step * step
    for name in ("mdmon.db", "mdmon.db-wal", "mdmon.db-shm", "models.joblib", "demo_epoch", Scenario.FILE):
        (folder / name).unlink(missing_ok=True)
    folder.mkdir(parents=True, exist_ok=True)
    scenario = Scenario(folder / Scenario.FILE, demo_fleet(now))
    scenario.save()  # признак демонстрационной базы появляется раньше самой базы
    store = Storage(folder / "mdmon.db", cfg.keys)
    start = now - HISTORY_DAYS * DAY
    ts = np.arange(start, now + 1, step)
    for dev in scenario.fleet:
        store.upsert_device(vars(dev))
        store.add_frame(dev.id, generate(cfg, dev, ts))
        store.add_events(demo_events(dev, start, now))
    engine = Engine(cfg, store, folder / "models.joblib", clock="data")
    engine.train()
    engine.analyze_all(full=True)
    store.claim_notifications(0)  # о заранее заложенных отклонениях не уведомляем
    return engine, scenario
