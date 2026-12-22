"""Подготовка данных: единая сетка времени, сглаживание, нормировка на норму устройства."""

from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import Config

# Температура платы зависит от температуры среды, поэтому анализируется перегрев
# относительно среды. Сама температура среды неисправностью не считается.
CONTEXT = "ambient_temp"


def period(cfg: Config, df: pd.DataFrame) -> int:
    """Во сколько раз реже шага сетки устройство передаёт данные (1 — не реже)."""
    if len(df) < 3:
        return 1
    return max(round(float(np.median(np.diff(df.index.to_numpy()))) / (cfg.sampling_minutes * 60)), 1)


def resample(cfg: Config, df: pd.DataFrame) -> pd.DataFrame:
    """Приводит измерения к сетке sampling_minutes. Пропуски остаются пропусками.

    Если устройство само передаёт данные реже, каждое показание действует до следующего, но не дольше получаса.
    """
    step = cfg.sampling_minutes * 60
    if df.empty:
        return df
    out = df.groupby((df.index // step) * step).mean()
    grid = np.arange(out.index[0], out.index[-1] + step, step)
    out = out.reindex(pd.Index(grid, name="ts"))
    if 1 < (n := period(cfg, df)) <= 1800 // step:
        out = out.ffill(limit=n - 1)
    return out


def feature_keys(cfg: Config) -> list[str]:
    return [k for k in cfg.keys if k != CONTEXT]


def smooth_features(cfg: Config, grid: pd.DataFrame) -> pd.DataFrame:
    """Скользящее среднее только по прошлым точкам, без заглядывания в будущее."""
    x = grid[feature_keys(cfg)].copy()
    if "board_temp" in x and CONTEXT in grid:
        x["board_temp"] = grid["board_temp"] - grid[CONTEXT]
    w = int(cfg.analysis["smooth_samples"])
    return x.rolling(w, min_periods=max(2, w * 2 // 3)).mean()


def fit_baseline(cfg: Config, smooth: pd.DataFrame, previous: dict | None = None,
                 every: int = 1) -> dict[str, dict[str, float]]:
    """Норма конкретного устройства: медиана и устойчивая оценка разброса.

    Разброс учитывает обычные рабочие пики: если прибор загружен только в будни, медианная оценка их не видит.
    После ремонта норма изучается всего пару дней (например, в выходные), поэтому разброс берётся не меньше прежнего.
    every — см. period(): чем реже измерения, тем сильнее шум в сглаженных значениях.
    """
    base = {}
    for k in smooth.columns:
        s = smooth[k].dropna()
        med = float(s.median()) if len(s) else cfg.param(k).nominal
        mad = float((s - med).abs().median()) * 1.4826 if len(s) else 0.0
        peak = max(float(s.quantile(0.98)) - med, med - float(s.quantile(0.02))) / 3 if len(s) else 0.0
        old = previous[k]["scale"] if previous and k in previous else 0.0
        base[k] = {"center": med, "scale": max(mad, peak, old, cfg.param(k).noise * 0.5 * every**0.5)}
    return base


def review_baseline(cfg: Config, grid: pd.DataFrame, smooth: pd.DataFrame) -> list[str]:
    """Проверяет период, по которому изучена норма: не был ли прибор уже неисправен."""
    doubts = []
    for p in cfg.parameters:
        v = grid[p.key].rolling(3, min_periods=1).median().dropna()
        lo, hi = p.warn
        outside = v.lt(-np.inf if lo is None else lo) | v.gt(np.inf if hi is None else hi)
        if len(v) and outside.mean() > 0.02:
            doubts.append(f"{p.name}: показания выходили за допустимые пределы")
        elif p.key in smooth and _drift(smooth[p.key]) > 1.5 * p.noise:
            doubts.append(f"{p.name}: показания всё время менялись в одну сторону")
    return doubts


def _drift(s: pd.Series) -> float:
    """Устойчивый сдвиг между первыми и последними сутками. Рабочие и выходные дни различаются только
    верхними или нижними значениями, а неисправность сдвигает и те и другие."""
    day = (s.index - s.index[0]) // 86400
    days = [d.dropna() for _, d in s.groupby(day)]
    days = [d for d in days if len(d) >= 0.5 * max(len(x) for x in days)]
    if len(days) < 2 or not len(days[0]):
        return 0.0
    low, high = (float(days[-1].quantile(q) - days[0].quantile(q)) for q in (0.1, 0.9))
    return min(abs(low), abs(high)) if low * high > 0 else 0.0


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
