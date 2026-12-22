"""Загрузка конфигурации: каталог параметров, пороги, база знаний неисправностей."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("MDMON_CONFIG", ROOT / "config" / "default.json"))
DATA_DIR = Path(os.environ.get("MDMON_DATA_DIR", ROOT / "data"))


@dataclass(frozen=True)
class Parameter:
    key: str
    name: str
    unit: str
    group: str
    nominal: float
    noise: float
    warn: tuple[float | None, float | None]
    crit: tuple[float | None, float | None]
    digits: int = 2

    def level(self, value: float) -> int:
        """0 — норма, 1 — предупреждение, 2 — критично."""
        lo, hi = self.crit
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            return 2
        lo, hi = self.warn
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            return 1
        return 0


@dataclass(frozen=True)
class Fault:
    code: str
    title: str
    signature: dict[str, int]
    recommendation: str
    impact: str = ""
    require: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    parameters: tuple[Parameter, ...]
    faults: tuple[Fault, ...]
    analysis: dict
    sampling_minutes: int
    offline_after_minutes: int
    _index: dict[str, Parameter] = field(default_factory=dict, compare=False, repr=False)

    @property
    def keys(self) -> list[str]:
        return [p.key for p in self.parameters]

    def param(self, key: str) -> Parameter:
        if not self._index:
            self._index.update({p.key: p for p in self.parameters})
        return self._index[key]


def load_config(path: Path | None = None) -> Config:
    raw = json.loads(Path(path or CONFIG_PATH).read_text(encoding="utf-8"))
    params = tuple(
        Parameter(
            key=p["key"], name=p["name"], unit=p["unit"], group=p["group"],
            nominal=float(p["nominal"]), noise=float(p["noise"]),
            warn=tuple(p["warn"]), crit=tuple(p["crit"]), digits=int(p.get("digits", 2)),
        )
        for p in raw["parameters"]
    )
    faults = tuple(
        Fault(
            code=f["code"], title=f["title"], signature=dict(f["signature"]),
            recommendation=f["recommendation"], impact=f.get("impact", ""),
            require=tuple(f.get("require", ())), exclude=tuple(f.get("exclude", ())),
        )
        for f in raw["faults"]
    )
    return Config(
        parameters=params, faults=faults, analysis=dict(raw["analysis"]),
        sampling_minutes=int(raw["sampling_minutes"]),
        offline_after_minutes=int(raw["offline_after_minutes"]),
    )
