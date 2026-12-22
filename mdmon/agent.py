"""Имитатор парка: передаёт измерения через REST API, как это делал бы агент на устройстве.

Каждый шаг соответствует sampling_minutes модельного времени, поэтому
развитие неисправностей видно за минуты. Служит и примером интеграции.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request

from .config import Config
from .demo import Scenario

log = logging.getLogger("mdmon")


def call(url: str, body: object | None = None, key: str = "") -> object:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, {"Content-Type": "application/json", "X-API-Key": key})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def run_agent(cfg: Config, scenario: Scenario, url: str, seconds_per_step: float, key: str = "") -> None:
    base, step = url.rstrip("/") + "/api/v1", cfg.sampling_minutes * 60
    ts = None
    while True:
        try:
            if ts is None:
                ts = call(f"{base}/devices", key=key)["now"] // step * step + step
            call(f"{base}/telemetry", scenario.generate(cfg, ts), key)
            ts += step
        except urllib.error.HTTPError as e:
            raise SystemExit(f"Сервер отклонил данные: {e.code} {e.read().decode(errors='replace')}") from e
        except OSError as e:
            log.warning("Сервер недоступен (%s), повтор через 2 с", e)
            time.sleep(2)
            continue
        time.sleep(seconds_per_step)
