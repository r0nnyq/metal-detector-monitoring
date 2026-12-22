"""Модели машинного обучения для поиска нетипичных режимов.

* Isolation Forest — ищет редкие сочетания параметров.
* Автоэнкодер — небольшая нейросеть, которая учится восстанавливать нормальные
  показания; большая ошибка восстановления означает незнакомый режим.

Обе модели обучаются без разметки, только на периоде нормальной работы.
Оценка каждой модели делится на её порог, поэтому значение > 1 — аномалия.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest
from sklearn.neural_network import MLPRegressor

CLIP = 25.0
MAX_ROWS = 60_000


class AnomalyModels:
    def __init__(self, quantile: float, margin: float, seed: int = 7):
        self.quantile, self.margin, self.seed = quantile, margin, seed
        self.columns: list[str] = []
        self.trained_rows = 0

    @staticmethod
    def _matrix(z: pd.DataFrame) -> np.ndarray:
        # Параметр, который устройство не измеряет, считается нормальным (отклонение 0).
        return np.clip(np.nan_to_num(z.to_numpy(float), nan=0.0), -CLIP, CLIP)

    def fit(self, z: pd.DataFrame) -> AnomalyModels:
        z = z.dropna(how="all")
        self.columns, self.trained_rows = list(z.columns), len(z)
        if len(z) > MAX_ROWS:  # большой парк: случайной выборки достаточно, а обучение остаётся быстрым
            z = z.sample(MAX_ROWS, random_state=self.seed)
        x = self._matrix(z)
        self.forest = IsolationForest(n_estimators=150, max_samples=1024, random_state=self.seed).fit(x)
        self.autoencoder = MLPRegressor(
            hidden_layer_sizes=(16, 5, 16), activation="tanh", alpha=1e-3, max_iter=300,
            early_stopping=True, random_state=self.seed).fit(x, x)
        f = -self.forest.score_samples(x)
        self.f_mid = float(np.median(f))
        self.f_span = (float(np.quantile(f, self.quantile)) - self.f_mid) * self.margin
        e = np.sqrt(self._residual(x).mean(axis=1))
        self.a_limit = float(np.quantile(e, self.quantile)) * self.margin
        return self

    def _residual(self, x: np.ndarray) -> np.ndarray:
        return (self.autoencoder.predict(x) - x) ** 2

    def score(self, z: pd.DataFrame) -> pd.DataFrame:
        """Столбцы forest, autoencoder и score (максимум из двух)."""
        out = pd.DataFrame(np.nan, index=z.index, columns=["forest", "autoencoder", "score"])
        ok = z[self.columns].notna().any(axis=1)
        if ok.any():
            x = self._matrix(z.loc[ok, self.columns])
            f = (-self.forest.score_samples(x) - self.f_mid) / self.f_span
            a = np.sqrt(self._residual(x).mean(axis=1)) / self.a_limit
            out.loc[ok, "forest"], out.loc[ok, "autoencoder"] = np.clip(f, 0, None), a
            out.loc[ok, "score"] = np.maximum(f, a)
        return out
