"""Конвейер анализа: пороги, статистика, ML, прогноз, диагноз, инциденты, индекс состояния."""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from ..config import Config
from ..storage import Storage
from . import features as ft
from .diagnosis import UNKNOWN, diagnose
from .ml import AnomalyModels
from .trend import forecast

log = logging.getLogger("mdmon")
DAY = 86400
FORMAT = 2
MIN_FLEET = 6  # с меньшим числом одинаковых приборов сравнивать нормы бессмысленно
METHODS = {"threshold": "Допустимые пределы", "statistics": "Отклонение от нормы устройства", "ml": "Модель аномалий"}


class NotTrained(RuntimeError):
    pass


class Engine:
    """Норма устройства хранится эпохами: после ремонта с изменением показаний начинается новая эпоха."""

    def __init__(self, cfg: Config, store: Storage, model_path: Path, clock: str = "wall"):
        self.cfg, self.store, self.model_path, self.clock = cfg, store, Path(model_path), clock
        self.models: AnomalyModels | None = None
        self.baselines: dict[str, list[dict]] = {}
        self.trained_at: int | None = None
        self._fleet: dict[str, dict[str, tuple[float, float]]] | None = None
        self.state: dict[str, dict] = {}
        self._lock = threading.RLock()
        if self.model_path.exists():
            saved = joblib.load(self.model_path)
            if saved["keys"] == cfg.keys and saved.get("format") == FORMAT:
                self.models, self.baselines = saved["models"], saved["baselines"]
                self.trained_at = saved["trained_at"]
            else:
                log.warning("Модель от другой версии или другого набора параметров, её нужно обучить заново")

    def now(self) -> int:
        """Текущее время; в режиме data — время последнего измерения в парке."""
        if self.clock == "data":
            return self.store.latest() or int(time.time())
        return int(time.time())

    # --- норма и обучение -------------------------------------------------
    def baseline(self, device_id: str, era: int) -> dict | None:
        """Норма, изученная не раньше начала текущей эпохи."""
        eras = self.baselines.get(device_id)
        return eras[-1]["base"] if eras and eras[-1]["from"] >= era else None

    def _learn_window(self, dev: dict) -> tuple[int, int] | None:
        """Период, по которому изучается норма: первые дни устройства или дни после ремонта."""
        era = dev["baseline_from"] or 0
        first, _ = self.store.bounds(dev["id"], era)
        days = self.cfg.analysis["relearn_days" if era else "baseline_days"]
        return (first, first + int(days * DAY)) if first is not None else None

    def _fit(self, df: pd.DataFrame, previous: dict | None = None) -> tuple[dict, pd.DataFrame] | None:
        """Норма по периоду df или None, если данных меньше четверти полного периода либо меньше суток."""
        a, per_day = self.cfg.analysis, 1440 / self.cfg.sampling_minutes
        grid = ft.resample(self.cfg, df)
        if grid.empty:
            return None
        smooth = ft.smooth_features(self.cfg, grid)
        need = max(a["baseline_days"] * per_day / 4, per_day) if previous is None else per_day
        if len(smooth.dropna(how="all")) < need:
            return None
        return {"from": int(df.index[0]), "base": ft.fit_baseline(self.cfg, smooth, previous, ft.period(self.cfg, df)),
                "doubts": ft.review_baseline(self.cfg, grid, smooth)}, smooth

    def _previous(self, device_id: str, start: int) -> dict | None:
        """Норма, действовавшая до момента start."""
        eras = [e for e in self.baselines.get(device_id, []) if e["from"] < start]
        return eras[-1]["base"] if eras else None

    def doubts(self, dev: dict) -> list[str]:
        """Почему норме устройства нельзя полностью доверять."""
        if not self.baseline(dev["id"], dev["baseline_from"] or 0):
            return []
        era = self.baselines[dev["id"]][-1]
        out = list(era.get("doubts", []))
        if self._fleet is None:
            groups: dict[str, list[dict]] = {}
            for d in self.store.devices():
                if d["model"] and (e := self.baselines.get(d["id"])):
                    groups.setdefault(d["model"], []).append(e[-1]["base"])
            self._fleet = {}
            for model, bases in groups.items():
                if len(bases) >= MIN_FLEET:
                    centers = pd.DataFrame([{k: b[k]["center"] for k in b} for b in bases])
                    mid = centers.median()
                    spread = (centers - mid).abs().median() * 1.4826
                    self._fleet[model] = {k: (float(mid[k]), max(float(spread[k]), self.cfg.param(k).noise * 1.5))
                                          for k in centers}
        for k, (mid, spread) in self._fleet.get(dev["model"], {}).items():
            name = self.cfg.param(k).name
            if abs(era["base"][k]["center"] - mid) > 5 * spread and not any(d.startswith(name) for d in out):
                out.append(f"{name}: норма заметно отличается от других приборов этой модели")
        return out

    def train(self, frames: dict[str, pd.DataFrame] | None = None) -> dict:
        """Обучает норму устройств и ML-модели на периодах нормальной работы."""
        a = self.cfg.analysis
        if frames is None:
            frames = {d["id"]: self.store.telemetry(d["id"], *w)
                      for d in self.store.devices() if (w := self._learn_window(d))}
        fitted, parts, skipped = {}, [], []
        for dev, df in frames.items():
            if df.empty or (fit := self._fit(df, self._previous(dev, int(df.index[0])))) is None:
                skipped.append(dev)
                continue
            fitted[dev] = fit[0]
            parts.append(ft.normalize(fit[1], fit[0]["base"]))
        if not parts:
            raise NotTrained("Недостаточно данных: нужен период нормальной работы хотя бы одного устройства")
        # Приборы с сомнительной нормой не должны учить модель тому, что неисправность — это нормально.
        good = [p for p, era in zip(parts, fitted.values(), strict=True) if not era["doubts"]]
        parts = good or parts
        models = AnomalyModels(a["ml_quantile"], a["ml_margin"]).fit(pd.concat(parts))
        with self._lock:
            for dev, era in fitted.items():
                self.baselines[dev] = [e for e in self.baselines.get(dev, []) if e["from"] < era["from"]] + [era]
            self.models, self.trained_at, self._fleet = models, int(time.time()), None
            self.state.clear()
            self._save()
        return self.info() | {"skipped": skipped}

    def _learn_new_norm(self, dev: dict) -> None:
        """Сам изучает норму нового или отремонтированного устройства, когда накопилось достаточно данных."""
        window = self._learn_window(dev)
        if self.models is None or window is None or self.baseline(dev["id"], dev["baseline_from"] or 0):
            return
        last = self.store.bounds(dev["id"])[1]
        if last < window[1]:
            return
        # Если из-за обрывов связи данных за период не хватило, он продлевается до нужного объёма.
        previous = self._previous(dev["id"], window[0])
        for end in (window[1], last):
            if fit := self._fit(self.store.telemetry(dev["id"], window[0], end), previous):
                self.baselines.setdefault(dev["id"], []).append(fit[0])
                self._fleet = None
                self._save()
                doubts = self.doubts(dev)
                self.store.add_events([(dev["id"], end, "NORM_LEARNED", "warning" if doubts else "info",
                                        "Норма устройства изучена" + (f", но вызывает сомнения. {'; '.join(doubts)}" if doubts else ""))])
                return

    def _save(self) -> None:
        self.model_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.model_path.with_suffix(".tmp")
        joblib.dump({"format": FORMAT, "keys": self.cfg.keys, "models": self.models, "baselines": self.baselines,
                     "trained_at": self.trained_at}, tmp)
        os.replace(tmp, self.model_path)

    def info(self) -> dict:
        return {"trained": self.models is not None, "trained_at": self.trained_at,
                "devices": sorted(self.baselines), "samples": self.models.trained_rows if self.models else 0,
                "algorithms": ["Isolation Forest", "Автоэнкодер (нейросеть 16-5-16)"]}

    def scores(self, device_id: str, df: pd.DataFrame) -> pd.Series:
        """Оценка аномальности для графика: каждый участок сравнивается с нормой своей эпохи."""
        eras, parts = self.baselines.get(device_id, []), []
        if self.models is None:
            return pd.Series(dtype=float)
        dev = self.store.device(device_id)
        learning = (dev["baseline_from"] or 0) if dev else 0
        for i, era in enumerate(eras):
            start = era["from"] if i else 0
            end = eras[i + 1]["from"] if i + 1 < len(eras) else learning if learning > era["from"] else 2**62
            part = df[(df.index >= start) & (df.index < end)]
            if len(part):
                smooth = ft.smooth_features(self.cfg, ft.resample(self.cfg, part))
                parts.append(self.models.score(ft.normalize(smooth, era["base"]))["score"])
        return pd.concat(parts) if parts else pd.Series(dtype=float)

    # --- анализ -----------------------------------------------------------
    def detect(self, device_id: str, df: pd.DataFrame, era: int = 0, sensitivity: str = "normal",
               start: int = 0) -> dict:
        """Анализ одного устройства без записи в базу. Измерения до start нужны только для сглаживания."""
        cfg, a = self.cfg, self.cfg.analysis
        grid = ft.resample(cfg, df)
        smooth = ft.smooth_features(cfg, grid)
        grid, smooth = grid[grid.index >= start], smooth[smooth.index >= start]
        base = self.baseline(device_id, era)
        tolerance = float(a["sensitivity"][sensitivity])
        run, gap = int(a["min_run_samples"]), int(a["merge_gap_samples"])
        ts = grid.index.to_numpy()
        hits: list[dict] = []

        def collect(flags: np.ndarray, method: str, level: int, param: str | None, run: int = run) -> None:
            for s, e, d in ft.segments(flags, run, gap):
                hits.append({"method": method, "level": level, "param": param, "s": s, "e": e, "d": d})

        # 1. Допустимые пределы (медиана по трём точкам убирает одиночные выбросы).
        med = grid.rolling(3, min_periods=1).median()
        for p in cfg.parameters:
            v = med[p.key].to_numpy()
            for level, (lo, hi) in ((1, p.warn), (2, p.crit)):
                bad = np.zeros(len(v), bool)
                if lo is not None:
                    bad |= v < lo
                if hi is not None:
                    bad |= v > hi
                collect(bad, "threshold", level, p.key)

        # 2. Отклонение от нормы этого устройства и 3. ML-модели.
        z = scores = None
        if base is not None and self.models is not None:
            z = ft.normalize(smooth, base)
            for k in z.columns:
                collect(z[k].abs().to_numpy() > a["z_warn"] * tolerance, "statistics", 1, k)
            scores = self.models.score(z)
            # Один короткий всплеск держится в сглаженных данных целое окно, поэтому модель ждёт дольше окна.
            collect(scores["score"].to_numpy() > tolerance, "ml", 1, None, int(a["ml_min_run_samples"]))

        return {"grid": grid, "z": z, "scores": scores, "incidents": self._incidents(hits, ts, z, grid),
                "forecast": forecast(cfg, grid, base) if base is not None else []}

    def _incidents(self, hits: list[dict], ts: np.ndarray, z: pd.DataFrame | None, grid: pd.DataFrame) -> list[dict]:
        """Объединяет близкие по времени срабатывания в один инцидент с диагнозом."""
        a = self.cfg.analysis
        gap = int(a["incident_gap_hours"] * 60 / self.cfg.sampling_minutes)
        groups: list[list[dict]] = []
        reach = -1
        for h in sorted(hits, key=lambda h: h["s"]):
            if groups and h["s"] - reach <= gap:
                groups[-1].append(h)
                reach = max(reach, h["e"])
            else:
                groups.append([h])
                reach = h["e"]
        out = []
        for g in groups:
            s, e = min(h["s"] for h in g), max(h["e"] for h in g)
            active = len(ts) - 1 - e <= gap
            peak_z: dict[str, float] = {}
            if z is not None:
                part = z.iloc[s:e + 1]
                for k in part.columns:
                    col = part[k].dropna()
                    if len(col):
                        # Устойчивый максимум: одиночный выброс не меняет диагноз.
                        lo, hi = float(col.quantile(0.05)), float(col.quantile(0.95))
                        peak_z[k] = hi if hi >= -lo else lo
            causes = diagnose(self.cfg, peak_z) or [UNKNOWN]
            findings = {}
            for h in g:
                key = (h["method"], h["param"])
                f = findings.setdefault(key, {"method": h["method"], "method_name": METHODS[h["method"]],
                                              "param": h["param"], "level": 0, "detected_at": int(ts[h["d"]])})
                f["level"] = max(f["level"], h["level"])
                f["detected_at"] = min(f["detected_at"], int(ts[h["d"]]))
            changes = []
            for k in sorted(peak_z, key=lambda k: -abs(peak_z[k])):
                if abs(peak_z[k]) >= a["z_warn"] * 0.8:
                    p, col = self.cfg.param(k), grid[k].iloc[s:e + 1].dropna()
                    changes.append({"param": k, "name": p.name, "unit": p.unit, "z": round(peak_z[k], 1),
                                    "peak": round(float(col.quantile(0.98 if peak_z[k] > 0 else 0.02)), p.digits)})
            out.append({
                "started_at": int(ts[s]), "last_seen": int(ts[e]), "detected_at": min(int(ts[h["d"]]) for h in g),
                "active": active, "level": max(h["level"] for h in g),
                "body": {"title": causes[0]["title"], "cause": causes[0], "alternatives": causes[1:3],
                         "findings": sorted(findings.values(), key=lambda f: f["detected_at"]), "changes": changes},
            })
        return out

    def analyze(self, device_id: str, full: bool = False) -> dict:
        """Анализирует данные устройства, обновляет отклонения и текущее состояние."""
        a = self.cfg.analysis
        with self._lock:
            dev = self.store.device(device_id)
            since = dev["analysis_from"] or 0
            _, last = self.store.bounds(device_id, since)
            if last is None:
                last_any = self.store.bounds(device_id)[1]
                self.state[device_id] = {
                    "status": "ok" if last_any else "no_data", "health": None, "last_ts": last_any, "values": [],
                    "forecast": [], "learned": False, "learning_until": None, "norm_doubts": [], "ml_score": None,
                    "summary": "Ожидаются данные после ремонта" if last_any else "Нет данных"}
                return self.state[device_id]
            self._learn_new_norm(dev)
            start = max(since, 0 if full else last - int(a["window_days"] * DAY))
            era = dev["baseline_from"] or 0
            warm = int(a["smooth_samples"] * self.cfg.sampling_minutes * 60)
            step = self.cfg.sampling_minutes * 60
            res = self.detect(device_id, self.store.telemetry(device_id, max(since, start - warm)), era,
                              dev["sensitivity"], start // step * step)
            self.store.sync_incidents(device_id, res["incidents"], start, int(a["incident_gap_hours"] * 3600))
            state = self._status(device_id, res, last)
            state["learned"] = self.baseline(device_id, era) is not None
            window = self._learn_window(dev)
            learning = not state["learned"] and self.models is not None and window is not None
            state["learning_until"] = window[1] if learning and window[1] > last else None
            state["norm_doubts"] = self.doubts(dev)
            if learning and state["status"] == "ok":
                state["summary"] = "Изучается норма устройства" + ("" if state["learning_until"] else ": пока мало данных")
            self.state[device_id] = state
            return state

    def _status(self, device_id: str, res: dict, last: int) -> dict:
        cfg = self.cfg
        recent = res["grid"].tail(12)
        values, worst = [], 0.0
        for p in cfg.parameters:
            col = recent[p.key].dropna()
            if col.empty:
                values.append({"param": p.key, "value": None, "level": 0, "z": None})
                continue
            v = float(col.tail(3).median())
            z = res["z"][p.key].dropna() if res["z"] is not None and p.key in res["z"] else None
            values.append({"param": p.key, "value": round(v, p.digits), "level": p.level(v),
                           "z": round(float(z.iloc[-1]), 1) if z is not None and len(z) else None})
            side = p.crit[1] if v >= p.nominal else p.crit[0]
            if side is not None and side != p.nominal and p.key != ft.CONTEXT:
                worst = max(worst, min((v - p.nominal) / (side - p.nominal), 1.0))
        active = self.store.incidents(device_id, active=True)
        level = max((v["level"] for v in values), default=0)
        deviating = bool(active)
        # Индекс: близость худшего параметра к критическому пределу и штрафы за инцидент и прогноз.
        health = 100 - 60 * max(0.0, worst - 0.15) / 0.85
        health -= 25 if level == 2 else 15 if deviating else 0
        health -= 5 if res["forecast"] else 0
        status = "critical" if level == 2 else "warning" if deviating or level else "ok"
        summary = active[0]["title"] if active else "Отклонений нет"
        return {"status": status, "health": int(round(min(max(health, 0), 100))), "last_ts": last,
                "values": values, "forecast": res["forecast"], "summary": summary,
                "ml_score": self._last(res["scores"])}

    @staticmethod
    def _last(scores: pd.DataFrame | None) -> float | None:
        if scores is None:
            return None
        s = scores["score"].dropna()
        return round(float(s.iloc[-1]), 2) if len(s) else None

    def analyze_all(self, full: bool = False) -> None:
        for d in self.store.devices():
            self.analyze(d["id"], full=full)

    def status(self, device_id: str) -> dict:
        with self._lock:
            s = self.state.get(device_id) or self.analyze(device_id)
        # Потеря связи определяется по последнему измерению, даже если оно ещё ждёт анализа.
        limit = self.now() - self.cfg.offline_after_minutes * 60
        if s["last_ts"] and s["last_ts"] < limit:
            last = self.store.bounds(device_id)[1]
            if last < limit:
                return s | {"status": "offline", "summary": "Нет связи с устройством"}
            return s | {"last_ts": last}
        return s
