"""Прогноз выхода параметра за допустимый предел по линейному тренду."""

from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import Config


def forecast(cfg: Config, grid: pd.DataFrame, base: dict) -> list[dict]:
    a = cfg.analysis
    if grid.empty:
        return []
    hourly = grid.groupby((grid.index // 3600) * 3600).mean()
    end = hourly.index[-1]
    found = []
    for p in cfg.parameters:
        if p.key not in base:
            continue
        best = None
        for hours in a["trend_windows_hours"]:
            s = hourly.loc[hourly.index > end - hours * 3600, p.key].dropna()
            if len(s) < hours * 0.6:
                continue
            x = (s.index.to_numpy() - end) / 3600
            slope, now = np.polyfit(x, s.to_numpy(), 1)
            ss = float(((s - s.mean()) ** 2).sum())
            r2 = 1 - float(((s - (slope * x + now)) ** 2).sum()) / ss if ss else 0.0
            if r2 < a["trend_min_r2"] or abs(slope * hours) < a["trend_min_change_z"] * base[p.key]["scale"]:
                continue
            if best is None or r2 > best["r2"]:
                best = {"slope": float(slope), "now": float(now), "r2": r2, "window_hours": hours}
        if best is None:
            continue
        side = 1 if best["slope"] > 0 else 0
        for level, limit in ((1, p.warn[side]), (2, p.crit[side])):
            if limit is None:
                continue
            recent = float(hourly[p.key].dropna().iloc[-1])
            if (recent - limit) * best["slope"] >= 0:  # предел уже пройден
                continue
            eta = (limit - best["now"]) / best["slope"]
            if 0 < eta <= a["trend_horizon_hours"]:
                found.append({"param": p.key, "level": level, "limit": limit, "eta_hours": round(float(eta), 1),
                              "slope_per_day": best["slope"] * 24, "r2": round(best["r2"], 3),
                              "window_hours": best["window_hours"], "now": best["now"]})
                break
    return sorted(found, key=lambda f: (f["eta_hours"]))
