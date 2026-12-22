"""Определение вероятной причины по сочетанию отклонений (база знаний в конфигурации)."""

from __future__ import annotations

from ..config import Config


def diagnose(cfg: Config, z: dict[str, float]) -> list[dict]:
    """Возвращает гипотезы, упорядоченные по совпадению признаков (0..1).

    Совпадение — доля ожидаемых признаков, которые наблюдаются, и доля
    наблюдаемых отклонений, которые гипотеза объясняет. Это не вероятность.
    """
    limit = float(cfg.analysis["z_warn"])
    strong = {k: v for k, v in z.items() if abs(v) >= limit}
    if not strong:  # аномалию нашла только ML-модель: берём самые заметные отклонения
        strong = {k: v for k, v in z.items() if abs(v) >= limit * 0.6}
    if not strong:
        return []
    weight = {k: min(abs(v) / limit, 4.0) for k, v in strong.items()}

    def matches(key: str, direction: int) -> bool:
        return key in strong and (direction == 0 or strong[key] * direction > 0)

    out = []
    for f in cfg.faults:
        if not all(matches(k, f.signature.get(k, 0)) for k in f.require) or any(k in strong for k in f.exclude):
            continue
        hit = [k for k, d in f.signature.items() if matches(k, d)]
        present = len(hit) / len(f.signature)
        explained = sum(weight[k] for k in hit) / sum(weight.values())
        out.append({"code": f.code, "title": f.title, "match": round(0.4 * present + 0.6 * explained, 2),
                    "evidence": hit, "recommendation": f.recommendation, "impact": f.impact})
    return sorted(out, key=lambda d: -d["match"])


UNKNOWN = {
    "code": "UNKNOWN", "title": "Нетипичный режим, причина не определена", "match": 0.0, "evidence": [],
    "recommendation": "Проверить параметры с наибольшим отклонением и провести самотестирование устройства.",
    "impact": "Режим работы отличается от обычного для этого устройства.",
}
