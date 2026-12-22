"""Отчёты о выявленных отклонениях: самостоятельная HTML-страница и CSV."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from html import escape

import pandas as pd

from .config import Config

STATUS = {"ok": "Норма", "warning": "Внимание", "critical": "Критично", "offline": "Нет связи", "no_data": "Нет данных"}
LEVEL = {1: "Внимание", 2: "Критично"}
VERDICT = {"confirmed": "Подтвердилось", "false_alarm": "Ложная тревога"}
CSS = """body{font:15px/1.5 system-ui,sans-serif;color:#191919;background:#fff;max-width:960px;margin:32px auto;padding:0 20px}
h1{font-size:26px;margin:0 0 4px}h2{font-size:19px;margin:32px 0 8px}h3{font-size:16px;margin:0 0 6px}.m{color:#666}
table{border-collapse:collapse;width:100%;font-size:14px}th,td{text-align:left;padding:6px 10px 6px 0;border-bottom:1px solid #ddd;
vertical-align:top}th{color:#666;font-weight:500}td.n{text-align:right;font-variant-numeric:tabular-nums}
.i{border:1px solid #ccc;border-radius:8px;padding:14px 16px;margin:12px 0;break-inside:avoid}.i p{margin:6px 0}
svg{display:block;width:100%;height:90px}@media print{body{margin:0}}"""


class Clock:
    """Время в часовом поясе того, кто открыл отчёт."""

    def __init__(self, offset_minutes: int = 0):
        self.tz = timezone(timedelta(minutes=offset_minutes))
        self.name = self.tz.tzname(None)

    def __call__(self, ts: int | None) -> str:
        return datetime.fromtimestamp(ts, self.tz).strftime("%d.%m.%Y %H:%M") if ts else "—"


def num(v: float | None, digits: int) -> str:
    return "—" if v is None or pd.isna(v) else f"{v:.{digits}f}".replace(".", ",")


def limits(p) -> str:
    lo, hi = p.warn
    if lo is not None and hi is not None:
        return f"{num(lo, p.digits)} – {num(hi, p.digits)}"
    return f"не более {num(hi, p.digits)}" if hi is not None else f"не менее {num(lo, p.digits)}"


def _spark(s: pd.Series, p) -> str:
    s = s.dropna()
    if len(s) < 2:
        return ""
    s = s.groupby(pd.cut(s.index, min(300, len(s)), labels=False)).mean()
    lo, hi = float(s.min()), float(s.max())
    marks = [x for x in (*p.warn, *p.crit) if x is not None and lo - (hi - lo) <= x <= hi + (hi - lo)]
    lo, hi = min([lo, *marks]), max([hi, *marks])
    y = lambda v: 86 - 82 * (v - lo) / ((hi - lo) or 1)  # noqa: E731
    pts = " ".join(f"{i * 900 / (len(s) - 1):.1f},{y(v):.1f}" for i, v in enumerate(s))
    lines = "".join(f'<line x1="0" x2="900" y1="{y(m):.1f}" y2="{y(m):.1f}" stroke="#999" stroke-dasharray="4 4"/>'
                    for m in marks)
    return (f'<svg viewBox="0 0 900 90" preserveAspectRatio="none" role="img" aria-label="{escape(p.name)}">{lines}'
            f'<polyline points="{pts}" fill="none" stroke="#257de0" stroke-width="2" '
            f'vector-effect="non-scaling-stroke"/></svg>')


def page(title: str, body: str) -> str:
    return (f'<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><title>{escape(title)}</title>'
            f'<meta name="viewport" content="width=device-width"><style>{CSS}</style></head><body>{body}</body></html>')


def device_report(cfg: Config, dev: dict, status: dict, incidents: list[dict], events: list[dict],
                  data: pd.DataFrame, start: int, end: int, when: Clock) -> str:
    h = [f"<h1>{escape(dev['id'])} · {escape(dev['name'])}</h1>",
         f'<div class="m">{escape(dev["location"])} · модель {escape(dev["model"])}, ПО {escape(dev["firmware"])}</div>',
         f"<p>Период: {when(start)} – {when(end)} ({when.name}). Состояние: <b>{STATUS[status['status']]}</b>, "
         f"индекс состояния {status['health']} из 100.</p>", "<h2>Выявленные отклонения</h2>"]
    if not incidents:
        h.append("<p>За период отклонений не выявлено.</p>")
    for i in incidents:
        c = i["cause"]
        h.append(f'<div class="i"><h3>{escape(i["title"])}</h3><div class="m">{LEVEL[i["level"]]} · '
                 f'{"продолжается" if i["active"] else "завершено"} · начало {when(i["started_at"])}, '
                 f'обнаружено {when(i["detected_at"])}</div><p>{escape(c["impact"])}</p>'
                 f"<p><b>Рекомендация.</b> {escape(c['recommendation'])}</p>")
        if i["verdict"]:
            h.append(f"<p><b>Проверка.</b> {VERDICT[i['verdict']]} ({escape(i['verdict_by'])}). "
                     f"{escape(i['verdict_note'])}</p>")
        for ch in i["changes"][:3]:
            p = cfg.param(ch["param"])
            h.append(f'<div class="m">{escape(p.name)}, {escape(p.unit)}: {"рост" if ch["z"] > 0 else "снижение"} до {num(ch["peak"], p.digits)} '
                     f"(допустимо {limits(p)})</div>" + _spark(data[p.key], p))
        h.append("</div>")
    if status["forecast"]:
        h.append("<h2>Прогноз</h2><ul>")
        for f in status["forecast"]:
            p = cfg.param(f["param"])
            h.append(f"<li>{escape(p.name)}: при текущем тренде достигнет {num(f['limit'], p.digits)} {escape(p.unit)} "
                     f"примерно через {f['eta_hours']:.0f} ч.</li>")
        h.append("</ul>")
    h.append("<h2>Параметры за период</h2><table><tr><th>Параметр</th><th>Сейчас</th><th>Минимум</th>"
             "<th>Среднее</th><th>Максимум</th><th>Допустимо</th></tr>")
    current = {v["param"]: v["value"] for v in status["values"]}
    for p in cfg.parameters:
        s = data[p.key].dropna()
        cells = [current.get(p.key), *((s.min(), s.mean(), s.max()) if len(s) else (None,) * 3)]
        h.append(f"<tr><td>{escape(p.name)}, {escape(p.unit)}</td>"
                 + "".join(f"<td>{num(c, p.digits)}</td>" for c in cells) + f"<td>{limits(p)}</td></tr>")
    h.append("</table><h2>События</h2><table>")
    notable = [e for e in events if e["code"] != "SELF_TEST"]
    h += [f"<tr><td>{when(e['ts'])}</td><td>{escape(e['message'])}</td></tr>" for e in notable[:40]]
    h.append("</table>")
    if tests := len(events) - len(notable):
        h.append(f'<p class="m">Записей о самотестировании: {tests}.</p>')
    return page(f"Отчёт {dev['id']}", "".join(h))


def fleet_report(rows: list[dict], incidents: list[dict], now: int, when: Clock) -> str:
    h = [f'<h1>Отчёт по парку металлодетекторов</h1><div class="m">На {when(now)} ({when.name})</div>',
         "<h2>Состояние устройств</h2><table><tr><th>Устройство</th><th>Место</th><th>Состояние</th>"
         "<th>Индекс</th><th>Вывод</th></tr>"]
    h += [f"<tr><td>{escape(d['id'])}</td><td>{escape(d['location'])}</td><td>{STATUS[d['status']]}</td>"
          f"<td>{'—' if d['health'] is None else d['health']}</td><td>{escape(d['summary'])}</td></tr>" for d in rows]
    h.append("</table><h2>Открытые отклонения</h2>")
    for i in incidents:
        h.append(f'<div class="i"><h3>{escape(i["device_id"])}: {escape(i["title"])}</h3><div class="m">'
                 f'{LEVEL[i["level"]]} · обнаружено {when(i["detected_at"])}</div>'
                 f"<p>{escape(i['cause']['recommendation'])}</p></div>")
    if not incidents:
        h.append("<p>Открытых отклонений нет.</p>")
    return page("Отчёт по парку", "".join(h))


def incidents_csv(incidents: list[dict], when: Clock) -> str:
    z = when.name
    df = pd.DataFrame([{
        "Номер": i["id"], "Устройство": i["device_id"], "Отклонение": i["title"], "Уровень": LEVEL[i["level"]],
        "Активно": "да" if i["active"] else "нет", f"Начало ({z})": when(i["started_at"]),
        f"Обнаружено ({z})": when(i["detected_at"]), f"Последнее проявление ({z})": when(i["last_seen"]),
        "Рекомендация": i["cause"]["recommendation"], "Проверка": VERDICT.get(i["verdict"], ""),
        "Комментарий": i["verdict_note"] or ""} for i in incidents],
        columns=["Номер", "Устройство", "Отклонение", "Уровень", "Активно", f"Начало ({z})", f"Обнаружено ({z})",
                 f"Последнее проявление ({z})", "Рекомендация", "Проверка", "Комментарий"])
    return "\ufeff" + df.to_csv(index=False, sep=";")  # BOM и «;» — чтобы файл сразу открылся в Excel
