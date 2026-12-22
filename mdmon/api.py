"""REST API и веб-интерфейс."""

import logging
import math
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import pandas as pd
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, notify, reports
from .analysis import Engine
from .analysis.engine import NotTrained
from .analysis.features import resample
from .auth import MIN_PASSWORD, RANK, ROLES, Auth, TooManyAttempts, hash_password
from .config import DATA_DIR, ROOT, Config, load_config
from .demo import Scenario
from .storage import Storage

log = logging.getLogger("mdmon")
Offset = Annotated[int, Query(ge=-840, le=840, description="Часовой пояс отчёта: смещение от UTC, минуты")]
EARLIEST = 1_577_836_800  # 1 января 2020 года
SENSITIVITY = {"low": "пониженная", "normal": "обычная", "high": "повышенная"}
DeviceId = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")]


class DeviceIn(BaseModel):
    id: DeviceId
    name: str = Field(min_length=1, max_length=200)
    location: str = Field("", max_length=200)
    model: str = Field("", max_length=100)
    firmware: str = Field("", max_length=100)


class Measurement(BaseModel):
    device_id: DeviceId
    ts: int | None = Field(None, gt=0, description="Время измерения, Unix, секунды. По умолчанию — время приёма.")
    values: dict[str, float | None] = Field(description="Значения параметров из GET /parameters")


class EventIn(BaseModel):
    device_id: DeviceId
    ts: int | None = Field(None, gt=0)
    code: str = Field(min_length=1, max_length=64)
    level: Literal["info", "warning", "error"] = "info"
    message: str = Field(min_length=1, max_length=500)


class LoginIn(BaseModel):
    login: str = Field(max_length=100)
    password: str = Field(max_length=200)


class MaintenanceIn(BaseModel):
    note: str = Field("", max_length=400, description="Что сделано")
    relearn: bool = Field(False, description="Показания могли измениться: изучить норму заново")


class SensitivityIn(BaseModel):
    value: Literal["low", "normal", "high"]


class VerdictIn(BaseModel):
    verdict: Literal["confirmed", "false_alarm"]
    cause: str | None = Field(None, max_length=64, description="Код фактической причины; OTHER — другая")
    note: str = Field("", max_length=400)


class UserIn(BaseModel):
    login: str = Field(pattern=r"^[A-Za-z0-9._@-]{2,64}$")
    name: str = Field(min_length=1, max_length=100)
    role: Literal["operator", "engineer", "admin"]
    password: str | None = Field(None, min_length=MIN_PASSWORD, max_length=200)
    disabled: bool = False


class TelegramIn(BaseModel):
    enabled: bool
    token: str = Field("", max_length=100, pattern=r"^[A-Za-z0-9:_-]*$")
    chat_id: str = Field("", max_length=64, pattern=r"^[A-Za-z0-9@_-]*$")


class EmailIn(BaseModel):
    enabled: bool
    host: str = Field("", max_length=200, pattern=r"^[A-Za-z0-9.-]*$")
    port: int = Field(587, ge=1, le=65535)
    security: Literal["starttls", "ssl", "none"] = "starttls"
    user: str = Field("", max_length=200)
    password: str = Field("", max_length=200)
    sender: str = Field("", max_length=200, pattern=r"^[^\r\n]*$")
    recipients: str = Field("", max_length=1000, pattern=r"^[^\r\n]*$")


class NotifyIn(BaseModel):
    min_level: Literal[1, 2]
    offline: bool
    telegram: TelegramIn
    email: EmailIn


class BreakIn(BaseModel):
    code: str = Field(max_length=64)


class Worker(threading.Thread):
    """Фоновый анализ устройств, по которым пришли новые данные."""

    def __init__(self, engine: Engine, interval: float, notifier: notify.Notifier):
        super().__init__(daemon=True, name="analysis")
        self.engine, self.interval, self.notifier = engine, interval, notifier
        self.dirty: set[str] = set()
        self.lock, self.stop = threading.Lock(), threading.Event()

    def mark(self, ids: set[str]) -> None:
        with self.lock:
            self.dirty |= ids

    def run(self) -> None:
        while not self.stop.wait(self.interval):
            with self.lock:
                todo, self.dirty = self.dirty, set()
            for device_id in sorted(todo):
                try:
                    self.engine.analyze(device_id)
                except Exception:
                    log.exception("Ошибка анализа устройства %s", device_id)
            try:
                self.notifier.check()
            except Exception:
                log.exception("Ошибка подготовки уведомлений")


def create_app(cfg: Config | None = None, engine: Engine | None = None, api_key: str | None = None,
               interval: float | None = None, scenario: Scenario | None = None) -> FastAPI:
    cfg = cfg or load_config()
    if engine is None:
        engine = Engine(cfg, Storage(os.environ.get("MDMON_DATABASE_URL") or DATA_DIR / "mdmon.db", cfg.keys), DATA_DIR / "models.joblib",
                        clock=os.environ.get("MDMON_CLOCK", "wall"))
    store = engine.store
    api_key = api_key if api_key is not None else os.environ.get("MDMON_API_KEY", "")
    auth, notifier = Auth(store), notify.Notifier(store, engine)
    worker = Worker(engine, interval or float(os.environ.get("MDMON_ANALYSIS_INTERVAL", "2")), notifier)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        worker.mark({d["id"] for d in store.devices()})
        notifier.start()
        worker.start()
        yield
        worker.stop.set()
        worker.join(timeout=10)
        notifier.close()

    def principal(request: Request, x_api_key: Annotated[str | None, Header()] = None) -> dict:
        """Кто обращается: прибор или программа с ключом, вошедший пользователь либо зритель демонстрации."""
        if x_api_key and api_key:
            if secrets.compare_digest(x_api_key.encode(), api_key.encode()):
                return {"login": "api-key", "name": "Ключ API", "role": "device"}
            raise HTTPException(401, "Неверный ключ X-API-Key")
        if scenario:
            role = request.cookies.get("demo_role", "admin")
            return {"login": "demo", "name": "Демонстрация", "role": role if role in ROLES else "admin"}
        if (token := request.cookies.get("session")) and (user := auth.user(token)):
            return user
        raise HTTPException(401, "Нужно войти в систему или передать ключ X-API-Key")

    Who = Annotated[dict, Depends(principal)]

    def role(minimum: str):
        def check(who: Who) -> dict:
            if RANK[who["role"]] < RANK[minimum]:
                raise HTTPException(403, f"Недостаточно прав. Нужна роль: {ROLES[minimum].lower()}")
            return who
        return check

    Operator, Engineer, Admin = (Annotated[dict, Depends(role(r))] for r in ("operator", "engineer", "admin"))

    def ingestor(who: Who) -> dict:
        """Данные передают приборы по ключу; вручную это может сделать инженер."""
        if who["role"] == "operator":
            raise HTTPException(403, "Недостаточно прав. Нужен ключ API или роль: инженер")
        return who

    Ingestor = Annotated[dict, Depends(ingestor)]

    def audit(who: dict, action: str) -> None:
        store.log_action(int(time.time()), who["name"] if who["login"] == "demo" else who["login"], action)

    app = FastAPI(title="Мониторинг металлодетекторов", version=__version__, lifespan=lifespan)
    api = APIRouter(prefix="/api/v1", dependencies=[Depends(principal)])

    def need(device_id: str) -> dict:
        dev = store.device(device_id)
        if not dev:
            raise HTTPException(404, f"Устройство {device_id} не зарегистрировано")
        return dev

    def check_time(ts: int | None, prefix: str = "") -> None:
        """Сбитые часы прибора испортили бы историю и период изучения нормы."""
        if engine.clock == "wall" and ts and not EARLIEST <= ts <= time.time() + 600:
            raise HTTPException(422, f"{prefix}неверное время измерения, проверьте часы устройства")

    @app.get("/api/v1/health", tags=["Сервис"], summary="Проверка работоспособности")
    def health() -> dict:
        return {"status": "ok", "version": __version__, "model_trained": engine.models is not None}

    # --- вход и пользователи ----------------------------------------------
    @app.post("/api/v1/login", tags=["Пользователи"], summary="Войти по имени и паролю")
    def login(body: LoginIn, request: Request, response: Response) -> dict:
        try:
            token = auth.login(body.login, body.password)
        except TooManyAttempts:
            raise HTTPException(429, "Слишком много попыток. Подождите минуту") from None
        if not token:
            raise HTTPException(401, "Неверное имя или пароль")
        response.set_cookie("session", token, max_age=12 * 3600, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https")
        user = auth.user(token)
        audit(user, "Вход в систему")
        return user

    @app.post("/api/v1/logout", tags=["Пользователи"], summary="Выйти")
    def logout(request: Request, response: Response) -> dict:
        if token := request.cookies.get("session"):
            auth.logout(token)
        response.delete_cookie("session")
        return {"ok": True}

    @api.get("/me", tags=["Пользователи"], summary="Текущий пользователь и его возможности")
    def me(who: Who) -> dict:
        return who | {"role_name": ROLES.get(who["role"], "Устройство"), "demo": scenario is not None, "roles": ROLES,
                      "faults": [{"code": f.code, "title": f.title} for f in cfg.faults]}

    @api.get("/users", tags=["Пользователи"], summary="Список пользователей")
    def users(_: Admin) -> list[dict]:
        return store.users()

    @api.put("/users", tags=["Пользователи"], summary="Добавить или изменить пользователя")
    def save_user(u: UserIn, who: Admin) -> dict:
        old = store.user(u.login)
        if not old and not u.password:
            raise HTTPException(422, "Для нового пользователя нужен пароль")
        if u.login == who["login"] and (u.disabled or u.role != "admin"):
            raise HTTPException(422, "Нельзя отключить себя или снять с себя роль администратора")
        store.save_user(u.login, u.name, u.role, hash_password(u.password) if u.password else None, u.disabled)
        audit(who, f"{'Изменён' if old else 'Добавлен'} пользователь {u.login}: {ROLES[u.role].lower()}"
                   f"{', отключён' if u.disabled else ''}{', новый пароль' if old and u.password else ''}")
        return {"ok": True}

    @api.get("/audit", tags=["Пользователи"], summary="Журнал действий")
    def audit_log(_: Admin, limit: Annotated[int, Query(ge=1, le=1000)] = 200) -> list[dict]:
        return store.audit(limit)

    @api.get("/parameters", tags=["Сервис"], summary="Каталог параметров и допустимые пределы")
    def parameters() -> list[dict]:
        return [{"key": p.key, "name": p.name, "unit": p.unit, "group": p.group, "nominal": p.nominal,
                 "warn": p.warn, "crit": p.crit, "digits": p.digits} for p in cfg.parameters]

    # --- устройства -------------------------------------------------------
    def with_status(d: dict) -> dict:
        s = engine.status(d["id"])
        return d | {k: s[k] for k in ("status", "health", "summary", "last_ts")}

    @api.get("/devices", tags=["Устройства"], summary="Список устройств с текущим состоянием")
    def devices() -> dict:
        return {"now": engine.now(), "devices": [with_status(d) for d in store.devices()]}

    @api.post("/devices", tags=["Устройства"], status_code=201, summary="Зарегистрировать или обновить устройство")
    def add_device(d: DeviceIn, _: Ingestor) -> dict:
        store.upsert_device(d.model_dump())
        return store.device(d.id)

    @api.get("/devices/{device_id}", tags=["Устройства"], summary="Полное состояние устройства")
    def device(device_id: str) -> dict:
        dev = need(device_id)
        return dev | engine.status(device_id) | {
            "now": engine.now(), "incidents": store.incidents(device_id), "events": store.events(device_id, limit=30),
            "can_break": bool(scenario and scenario.can_break(device_id))}

    @api.post("/devices/{device_id}/maintenance", tags=["Устройства"], summary="Отметить ремонт")
    def maintenance(device_id: str, body: MaintenanceIn, who: Engineer) -> dict:
        """Закрывает открытые отклонения. При relearn норма изучается заново, а до этого действуют только пределы."""
        need(device_id)
        now = engine.now()
        if scenario:  # в демонстрации прибор действительно «чинится», ремонт вступает в силу со следующего измерения
            now += cfg.sampling_minutes * 60
            scenario.repair(device_id, now, body.relearn)
        text = f"Ремонт ({who['name']})" + (f": {body.note}" if body.note else "")
        store.maintenance(device_id, now, text + (". Норма изучается заново" if body.relearn else ""), body.relearn)
        audit(who, f"{device_id}: отмечен ремонт" + (", норма изучается заново" if body.relearn else ""))
        engine.analyze(device_id)
        return {"ok": True}

    @api.put("/devices/{device_id}/sensitivity", tags=["Устройства"], summary="Чувствительность к отклонениям")
    def sensitivity(device_id: str, body: SensitivityIn, who: Engineer) -> dict:
        need(device_id)
        store.set_sensitivity(device_id, body.value)
        audit(who, f"{device_id}: чувствительность — {SENSITIVITY[body.value]}")
        engine.analyze(device_id)
        return {"ok": True}

    @api.post("/devices/{device_id}/break", tags=["Демонстрация"], summary="Сломать прибор (только в демонстрации)")
    def break_device(device_id: str, body: BreakIn, who: Engineer) -> dict:
        need(device_id)
        if not scenario:
            raise HTTPException(404, "Доступно только в демонстрации")
        title = next((f.title for f in cfg.faults if f.code == body.code), None)
        if title is None:
            raise HTTPException(422, "Неизвестная неисправность")
        if not scenario.can_break(device_id):
            raise HTTPException(409, "Прибор уже неисправен. Сначала отметьте ремонт")
        scenario.inject(device_id, body.code, engine.now())
        audit(who, f"{device_id}: имитация неисправности «{title}»")
        return {"ok": True}

    @api.get("/devices/{device_id}/telemetry", tags=["Телеметрия"], summary="История параметров и оценка аномальности")
    def telemetry(device_id: str, hours: Annotated[int, Query(ge=1, le=24 * 366)] = 72,
                  points: Annotated[int, Query(ge=10, le=2000)] = 300) -> dict:
        need(device_id)
        end = engine.now()
        start = end - hours * 3600
        warm = cfg.analysis["smooth_samples"] * cfg.sampling_minutes * 60
        raw = store.telemetry(device_id, start - warm, end)
        if raw.empty:
            return {"start": start, "end": end, "ts": [], "values": {k: [] for k in cfg.keys}, "score": []}
        grid = resample(cfg, raw)
        grid["_score"] = engine.scores(device_id, raw).reindex(grid.index)
        grid = grid[grid.index >= start]
        bucket = max(math.ceil(hours * 60 / cfg.sampling_minutes / points), 1) * cfg.sampling_minutes * 60
        g = grid.groupby((grid.index // bucket) * bucket)
        out = g.mean()
        clean = lambda s: [None if pd.isna(v) else round(float(v), 4) for v in s]  # noqa: E731
        return {"start": start, "end": end, "ts": [int(t) for t in out.index],
                "values": {k: clean(out[k]) for k in cfg.keys}, "score": clean(g["_score"].max())}

    @api.post("/telemetry", tags=["Телеметрия"], status_code=202, summary="Передать измерения (до 5000 за запрос)")
    def ingest(items: Annotated[list[Measurement], Field(min_length=1, max_length=5000)], _: Ingestor) -> dict:
        known, keys, received = {d["id"] for d in store.devices()}, set(cfg.keys), int(time.time())
        rows = []
        for n, m in enumerate(items):
            if m.device_id not in known:
                raise HTTPException(404, f"Элемент {n}: устройство {m.device_id} не зарегистрировано")
            if extra := set(m.values) - keys:
                raise HTTPException(422, f"Элемент {n}: неизвестные параметры {', '.join(sorted(extra))}")
            if not any(v is not None for v in m.values.values()):
                raise HTTPException(422, f"Элемент {n}: нет ни одного значения")
            if any(v is not None and not math.isfinite(v) for v in m.values.values()):
                raise HTTPException(422, f"Элемент {n}: значения должны быть конечными числами")
            check_time(m.ts, f"Элемент {n}: ")
            rows.append((m.device_id, m.ts or received, m.values))
        store.add_telemetry(rows)
        worker.mark({r[0] for r in rows})
        return {"accepted": len(rows)}

    # --- события и инциденты ----------------------------------------------
    @api.post("/events", tags=["События"], status_code=202, summary="Передать событие устройства")
    def add_event(e: EventIn, _: Ingestor) -> dict:
        need(e.device_id)
        check_time(e.ts)
        store.add_events([(e.device_id, e.ts or int(time.time()), e.code, e.level, e.message)])
        return {"accepted": 1}

    @api.get("/devices/{device_id}/events", tags=["События"], summary="Журнал событий устройства")
    def events(device_id: str, limit: Annotated[int, Query(ge=1, le=1000)] = 100) -> list[dict]:
        need(device_id)
        return store.events(device_id, limit=limit)

    @api.get("/incidents", tags=["Отклонения"], summary="Выявленные отклонения с причиной и рекомендацией")
    def incidents(active: bool | None = None, device_id: str | None = None) -> list[dict]:
        return store.incidents(device_id, active)

    @api.post("/incidents/{incident_id}/ack", tags=["Отклонения"], summary="Отметить отклонение как принятое в работу")
    def acknowledge(incident_id: int, who: Operator) -> dict:
        if not store.acknowledge(incident_id, who["name"]):
            raise HTTPException(404, "Отклонение не найдено")
        audit(who, f"Отклонение {incident_id} взято в работу")
        return {"acknowledged": True}

    @api.post("/incidents/{incident_id}/verdict", tags=["Отклонения"], summary="Подтвердить или отметить ложную тревогу")
    def verdict(incident_id: int, body: VerdictIn, who: Engineer) -> dict:
        inc = store.incident(incident_id)
        if not inc:
            raise HTTPException(404, "Отклонение не найдено")
        shown = inc["cause"]["code"]
        cause = (body.cause or shown) if body.verdict == "confirmed" else None
        if cause and cause not in {f.code for f in cfg.faults} | {"OTHER", "UNKNOWN"}:
            raise HTTPException(422, "Неизвестная причина")
        store.set_verdict(incident_id, body.verdict, cause, shown, body.note, who["name"], int(time.time()))
        audit(who, f"Отклонение {incident_id} ({inc['device_id']}): "
                   f"{'подтверждено' if body.verdict == 'confirmed' else 'ложная тревога'}")
        engine.analyze(inc["device_id"])
        return {"ok": True}

    @api.get("/quality", tags=["Отклонения"], summary="Точность по отметкам инженеров")
    def quality() -> dict:
        rows = store.incidents(limit=100_000)
        done = [i for i in rows if i["verdict"]]

        def count(items: list[dict]) -> dict:
            ok = [i for i in items if i["verdict"] == "confirmed"]
            return {"reviewed": len(items), "confirmed": len(ok), "false_alarms": len(items) - len(ok),
                    "cause_correct": sum(i["verdict_cause"] == i["verdict_shown"] for i in ok)}

        titles = {f.code: f.title for f in cfg.faults} | {"UNKNOWN": "Причина не определена"}
        groups: dict[str, list[dict]] = {}
        for i in done:
            groups.setdefault(i["verdict_shown"], []).append(i)
        noisy: dict[str, int] = {}
        for i in done:
            if i["verdict"] == "false_alarm":
                noisy[i["device_id"]] = noisy.get(i["device_id"], 0) + 1
        return {"total": len(rows), **count(done),
                "by_cause": [{"title": titles.get(c, c), **count(g)} for c, g in sorted(groups.items(), key=lambda x: -len(x[1]))],
                "noisy_devices": [{"device_id": d, "false_alarms": n} for d, n in sorted(noisy.items(), key=lambda x: -x[1]) if n > 1]}

    # --- уведомления ------------------------------------------------------
    @api.get("/notifications", tags=["Уведомления"], summary="Настройки уведомлений (без паролей)")
    def notifications(_: Admin) -> dict:
        return notify.public(notify.load(store)) | {"last": notifier.last}

    @api.put("/notifications", tags=["Уведомления"], summary="Изменить настройки уведомлений")
    def save_notifications(body: NotifyIn, who: Admin) -> dict:
        new, old = body.model_dump(), notify.load(store)
        t, m = new["telegram"], new["email"]
        if t["enabled"] and not ((t["token"] or old["telegram"]["token"]) and t["chat_id"]):
            raise HTTPException(422, "Для Telegram нужны ключ бота и номер чата")
        if m["enabled"] and not (m["host"] and m["sender"] and m["recipients"].strip(" ,")):
            raise HTTPException(422, "Для почты нужны сервер, адрес отправителя и получатели")
        notify.save(store, new)
        audit(who, "Изменены настройки уведомлений")
        return {"ok": True}

    @api.post("/notifications/test", tags=["Уведомления"], summary="Отправить проверочное сообщение")
    def test_notification(_: Admin) -> dict:
        result = notify.deliver(notify.load(store), "Мониторинг металлодетекторов", "Проверка: уведомления работают.")
        if not result:
            raise HTTPException(422, "Включите хотя бы один способ и сохраните настройки")
        return result

    # --- отчёты -----------------------------------------------------------
    @api.get("/devices/{device_id}/report", tags=["Отчёты"], summary="Отчёт об отклонениях устройства (HTML)")
    def device_report(device_id: str, days: Annotated[int, Query(ge=1, le=366)] = 30,
                      utc_offset: Offset = 0) -> Response:
        dev, end = need(device_id), engine.now()
        start = end - days * 86400
        inc = [i for i in store.incidents(device_id) if i["last_seen"] >= start]
        return Response(reports.device_report(cfg, dev, engine.status(device_id), inc, store.events(device_id, start, 1000),
                                              store.telemetry(device_id, start, end), start, end,
                                              reports.Clock(utc_offset)),
                        media_type="text/html; charset=utf-8")

    @api.get("/report", tags=["Отчёты"], summary="Сводный отчёт: HTML или CSV")
    def fleet_report(format: Literal["html", "csv"] = "html", utc_offset: Offset = 0) -> Response:
        if format == "csv":
            return Response(reports.incidents_csv(store.incidents(), reports.Clock(utc_offset)), media_type="text/csv; charset=utf-8")
        rows = [with_status(d) for d in store.devices()]
        return Response(reports.fleet_report(rows, store.incidents(active=True), engine.now(),
                                             reports.Clock(utc_offset)),
                        media_type="text/html; charset=utf-8")

    # --- модель -----------------------------------------------------------
    @api.get("/model", tags=["Модель"], summary="Сведения об обученной модели")
    def model() -> dict:
        return engine.info()

    @api.post("/model/train", tags=["Модель"], summary="Обучить модель на начальном периоде каждого устройства")
    def train(who: Engineer) -> dict:
        try:
            info = engine.train()
        except NotTrained as e:
            raise HTTPException(409, str(e)) from e
        audit(who, "Модель обучена заново")
        worker.mark({d["id"] for d in store.devices()})
        return info

    app.include_router(api)
    app.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="web")
    return app
