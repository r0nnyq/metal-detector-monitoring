"""Подготовка данных: единая сетка времени, сглаживание, нормировка на норму устройства."""

from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import Config

# Температура платы зависит от температуры среды, поэтому анализируется перегрев
# относительно среды. Сама температура среды неисправностью не считается.
CONTEXT = "ambient_temp"


def resample(cfg: Config, df: pd.DataFrame) -> pd.DataFrame:
    """Приводит измерения к сетке sampling_minutes. Пропуски остаются пропусками."""
    step = cfg.sampling_minutes * 60
    if df.empty:
        return df
    out = df.groupby((df.index // step) * step).mean()
    grid = np.arange(out.index[0], out.index[-1] + step, step)
    return out.reindex(pd.Index(grid, name="ts"))


def feature_keys(cfg: Config) -> list[str]:
    return [k for k in cfg.keys if k != CONTEXT]


def smooth_features(cfg: Config, grid: pd.DataFrame) -> pd.DataFrame:
    """Скользящее среднее только по прошлым точкам, без заглядывания в будущее."""
    x = grid[feature_keys(cfg)].copy()
    if "board_temp" in x and CONTEXT in grid:
        x["board_temp"] = grid["board_temp"] - grid[CONTEXT]
    w = int(cfg.analysis["smooth_samples"])
    return x.rolling(w, min_periods=max(2, w * 2 // 3)).mean()


def fit_baseline(cfg: Config, smooth: pd.DataFrame) -> dict[str, dict[str, float]]:
    """Норма конкретного устройства: медиана и устойчивая оценка разброса."""
    base = {}
    for k in smooth.columns:
        s = smooth[k].dropna()
        med = float(s.median()) if len(s) else cfg.param(k).nominal
        mad = float((s - med).abs().median()) * 1.4826 if len(s) else 0.0
        base[k] = {"center": med, "scale": max(mad, cfg.param(k).noise * 0.5)}
    return base


def normalize(smooth: pd.DataFrame, base: dict) -> pd.DataFrame:
    center = pd.Series({k: base[k]["center"] for k in smooth.columns})
    scale = pd.Series({k: base[k]["scale"] for k in smooth.columns})
    return (smooth - center) / scale


def segments(flags: np.ndarray, min_run: int, merge_gap: int) -> list[tuple[int, int, int]]:
    """Интервалы (начало, конец, момент подтверждения) по индексам отсчётов."""
    idx = np.flatnonzero(flags)
    if not len(idx):
        return []
    runs = [r for r in np.split(idx, np.flatnonzero(np.diff(idx) > 1) + 1) if len(r) >= min_run]
    out: list[tuple[int, int, int]] = []
    for r in runs:
        a, b = int(r[0]), int(r[-1])
        if out and a - out[-1][1] <= merge_gap:
            out[-1] = (out[-1][0], b, out[-1][2])
        else:
            out.append((a, b, a + min_run - 1))
    return out
