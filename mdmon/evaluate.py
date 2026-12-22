"""Проверка качества на случайном синтетическом парке.

Парк не совпадает с демонстрационным: другие устройства, моменты начала,
скорость развития и тяжесть неисправностей. Половина приборов в выходные не загружена. Момент начала известен точно,
поэтому можно посчитать пропуски, задержку и ложные срабатывания.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import numpy as np

from .analysis import Engine
from .config import Config
from .simulator import DAY, HOUR, DeviceSpec, FaultSpec, generate
from .storage import Storage

DAYS = 21


def evaluate(cfg: Config, per_fault: int = 10, healthy: int = 40, seed: int = 2024) -> dict:
    rng = np.random.default_rng(seed)
    step = cfg.sampling_minutes * 60
    start = 1_750_000_000 // DAY * DAY
    ts = np.arange(start, start + DAYS * DAY, step)
    fleet: list[DeviceSpec] = []
    codes = [f.code for f in cfg.faults for _ in range(per_fault)] + [None] * healthy
    for i, code in enumerate(codes):
        faults = []
        if code:
            faults = [FaultSpec(code, start + int(rng.uniform(9, 16) * DAY),
                                float(rng.uniform(24, 240)), float(rng.uniform(0.3, 1.2)))]
        fleet.append(DeviceSpec(f"T-{i:03d}", "", "", int(rng.integers(1_000, 1_000_000_000)), faults,
                                weekends_off=i % 2 == 1))

    frames = {d.id: generate(cfg, d, ts) for d in fleet}
    with tempfile.TemporaryDirectory() as tmp:
        engine = Engine(cfg, Storage(Path(tmp) / "eval.db", cfg.keys), Path(tmp) / "m.joblib")
        cut = start + cfg.analysis["baseline_days"] * DAY
        engine.train({k: f[f.index < cut] for k, f in frames.items()})
        rows, false_alarms, clean_days = [], 0, 0.0
        for d in fleet:
            # Период обучения в оценку не входит.
            found = [i for i in engine.detect(d.id, frames[d.id])["incidents"] if i["last_seen"] >= cut]
            f = d.faults[0] if d.faults else None
            fault_start = f.start if f else int(ts[-1])
            clean_days += (fault_start - cut) / DAY
            false_alarms += sum(i["detected_at"] < fault_start for i in found)
            if not f:
                continue
            real = [i for i in found if i["detected_at"] >= f.start]
            hit = min(real, key=lambda i: i["detected_at"]) if real else None
            thr = [x["detected_at"] for i in real for x in i["body"]["findings"] if x["method"] == "threshold"]
            rows.append({
                "fault": f.code, "detected": hit is not None,
                "delay_h": (hit["detected_at"] - f.start) / HOUR if hit else None,
                "correct": bool(hit) and hit["body"]["cause"]["code"] == f.code,
                "threshold_detected": bool(thr),
                "threshold_delay_h": (min(thr) - f.start) / HOUR if thr else None,
            })

    def summary(items: list[dict]) -> dict:
        med = lambda k: round(float(np.median(v)), 1) if (v := [r[k] for r in items if r[k] is not None]) else None  # noqa: E731
        return {"count": len(items), "detected": sum(r["detected"] for r in items),
                "diagnosis_correct": sum(r["correct"] for r in items), "median_delay_h": med("delay_h"),
                "threshold_detected": sum(r["threshold_detected"] for r in items),
                "threshold_median_delay_h": med("threshold_delay_h")}

    return {"total": summary(rows),
            "by_fault": {f.code: {"title": f.title, **summary([r for r in rows if r["fault"] == f.code])}
                         for f in cfg.faults},
            "false_alarms": false_alarms, "clean_device_days": round(clean_days),
            "false_alarms_per_device_month": round(false_alarms / clean_days * 30, 2)}


def as_markdown(r: dict) -> str:
    lines = ["| Неисправность | Случаев | Найдено системой | Причина верна | Медианная задержка, ч | "
             "Найдено только порогами | Задержка порогов, ч |", "|---|---|---|---|---|---|---|"]
    show = lambda v: "—" if v is None else str(v).replace(".", ",")  # noqa: E731
    for s in [*r["by_fault"].values(), {"title": "**Всего**", **r["total"]}]:
        lines.append(f"| {s['title']} | {s['count']} | {s['detected']} | {s['diagnosis_correct']} | "
                     f"{show(s['median_delay_h'])} | {s['threshold_detected']} | {show(s['threshold_median_delay_h'])} |")
    lines += ["", f"Ложные срабатывания: {r['false_alarms']} за {r['clean_device_days']} устройство-дней исправной "
                  f"работы ({show(r['false_alarms_per_device_month'])} на устройство в месяц)."]
    return "\n".join(lines)
