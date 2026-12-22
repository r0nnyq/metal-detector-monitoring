"""Хранилище: устройства, телеметрия, события, отклонения, пользователи, настройки, журнал действий."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from .db import Database, Session

DEVICE_EXTRA = {
    "sensitivity": "TEXT NOT NULL DEFAULT 'normal'",
    "analysis_from": "BIGINT",   # данные раньше последнего ремонта в текущем анализе не участвуют
    "baseline_from": "BIGINT",   # с этого момента изучается новая норма
}
INCIDENT_EXTRA = {
    "verdict": "TEXT", "verdict_cause": "TEXT", "verdict_shown": "TEXT", "verdict_level": "INTEGER", "verdict_note": "TEXT",
    "verdict_by": "TEXT", "verdict_at": "BIGINT", "ack_by": "TEXT", "notified_level": "INTEGER NOT NULL DEFAULT 0",
}
# Отклонение, отмеченное как ложная тревога, открытым не считается.
OPEN = "active=1 AND (verdict IS NULL OR verdict<>'false_alarm')"


class Storage:
    def __init__(self, target: str | Path, keys: list[str]):
        self.db = Database(target)
        self.keys = list(keys)
        self._init()

    def _init(self) -> None:
        d = self.db
        with d.session(write=True) as s:
            if d.postgres:  # два процесса могут создавать таблицы одновременно
                s.run("SELECT pg_advisory_xact_lock(724001)")
            s.run("""CREATE TABLE IF NOT EXISTS devices(
                id TEXT PRIMARY KEY, name TEXT NOT NULL, location TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '', firmware TEXT NOT NULL DEFAULT '')""")
            cols = ", ".join(f'"{k}" {d.real}' for k in self.keys)
            s.run(f"""CREATE TABLE IF NOT EXISTS telemetry(
                device_id TEXT NOT NULL REFERENCES devices(id), ts BIGINT NOT NULL, {cols},
                PRIMARY KEY(device_id, ts)){'' if d.postgres else ' WITHOUT ROWID'}""")
            s.run(f"""CREATE TABLE IF NOT EXISTS events(
                id {d.identity}, device_id TEXT NOT NULL REFERENCES devices(id),
                ts BIGINT NOT NULL, code TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL)""")
            s.run("CREATE INDEX IF NOT EXISTS ix_events ON events(device_id, ts)")
            s.run(f"""CREATE TABLE IF NOT EXISTS incidents(
                id {d.identity}, device_id TEXT NOT NULL REFERENCES devices(id),
                started_at BIGINT NOT NULL, detected_at BIGINT NOT NULL, last_seen BIGINT NOT NULL,
                active INTEGER NOT NULL, level INTEGER NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0,
                body TEXT NOT NULL)""")
            s.run("CREATE INDEX IF NOT EXISTS ix_incidents ON incidents(device_id, started_at)")
            s.run(f"""CREATE TABLE IF NOT EXISTS users(
                id {d.identity}, login TEXT NOT NULL UNIQUE, name TEXT NOT NULL, role TEXT NOT NULL,
                password TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0)""")
            s.run("""CREATE TABLE IF NOT EXISTS sessions(
                token TEXT PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id), expires BIGINT NOT NULL)""")
            s.run(f"""CREATE TABLE IF NOT EXISTS audit(
                id {d.identity}, ts BIGINT NOT NULL, who TEXT NOT NULL, action TEXT NOT NULL)""")
            s.run("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            # Обновление базы прежней версии и новые параметры из конфигурации.
            for table, extra in (("telemetry", dict.fromkeys(self.keys, d.real)), ("devices", DEVICE_EXTRA),
                                 ("incidents", INCIDENT_EXTRA)):
                have = d.columns(s, table)
                for name, kind in extra.items():
                    if name not in have:
                        s.run(f'ALTER TABLE {table} ADD COLUMN "{name}" {kind}')

    # --- устройства -------------------------------------------------------
    def upsert_device(self, d: dict) -> None:
        with self.db.session(write=True) as s:
            s.run("""INSERT INTO devices(id,name,location,model,firmware) VALUES(?,?,?,?,?)
                     ON CONFLICT(id) DO UPDATE SET name=excluded.name, location=excluded.location,
                     model=excluded.model, firmware=excluded.firmware""",
                  (d["id"], d["name"], d.get("location", ""), d.get("model", ""), d.get("firmware", "")))

    def devices(self) -> list[dict]:
        with self.db.session() as s:
            return s.all("SELECT * FROM devices ORDER BY id")

    def device(self, device_id: str) -> dict | None:
        with self.db.session() as s:
            return s.one("SELECT * FROM devices WHERE id=?", (device_id,))

    def set_sensitivity(self, device_id: str, value: str) -> None:
        with self.db.session(write=True) as s:
            s.run("UPDATE devices SET sensitivity=? WHERE id=?", (value, device_id))

    def maintenance(self, device_id: str, ts: int, message: str, relearn: bool) -> None:
        """Ремонт: закрывает открытые отклонения и начинает анализ с чистого листа."""
        with self.db.session(write=True) as s:
            s.run("UPDATE devices SET analysis_from=?, baseline_from=CASE WHEN ?=1 THEN ? ELSE baseline_from END WHERE id=?",
                  (ts, int(relearn), ts, device_id))
            s.run("UPDATE incidents SET active=0, last_seen=CASE WHEN last_seen<? THEN last_seen ELSE ? END "
                  "WHERE device_id=? AND active=1", (ts, ts - 1, device_id))
            s.run("INSERT INTO events(device_id,ts,code,level,message) VALUES(?,?,?,?,?)",
                  (device_id, ts, "MAINTENANCE", "info", message))

    # --- телеметрия -------------------------------------------------------
    def add_telemetry(self, rows: list[tuple[str, int, dict]]) -> None:
        cols = ",".join(f'"{k}"' for k in self.keys)
        marks = ",".join("?" * (len(self.keys) + 2))
        # Параметры одного момента могут прийти разными сообщениями, поэтому пустые значения не затирают прежние.
        keep = ",".join(f'"{k}"=COALESCE(excluded."{k}",telemetry."{k}")' for k in self.keys)
        data = [(d, int(ts), *(v.get(k) for k in self.keys)) for d, ts, v in rows]
        with self.db.session(write=True) as s:
            s.many(f"INSERT INTO telemetry(device_id,ts,{cols}) VALUES({marks}) "
                   f"ON CONFLICT(device_id,ts) DO UPDATE SET {keep}", data)

    def add_frame(self, device_id: str, df: pd.DataFrame) -> None:
        clean = df[self.keys].astype(object).where(df[self.keys].notna(), None)
        self.add_telemetry([(device_id, int(ts), dict(zip(self.keys, vals, strict=True)))
                            for ts, vals in zip(clean.index, clean.itertuples(index=False, name=None), strict=True)])

    def telemetry(self, device_id: str, start: int | None = None, end: int | None = None) -> pd.DataFrame:
        cols = ",".join(f'"{k}"' for k in self.keys)
        with self.db.session() as s:
            rows = s.all(f"SELECT ts,{cols} FROM telemetry WHERE device_id=? AND ts>=? AND ts<=? ORDER BY ts",
                         (device_id, int(start or 0), int(end if end is not None else 2**62)))
        return pd.DataFrame(rows, columns=["ts", *self.keys]).set_index("ts").astype(float)

    def bounds(self, device_id: str, start: int = 0) -> tuple[int | None, int | None]:
        with self.db.session() as s:
            r = s.one("SELECT MIN(ts) AS a, MAX(ts) AS b FROM telemetry WHERE device_id=? AND ts>=?", (device_id, start))
        return r["a"], r["b"]

    def latest(self) -> int | None:
        """Время последнего измерения в парке (по индексу каждого устройства, без просмотра всей таблицы)."""
        with self.db.session() as s:
            return s.one("SELECT MAX(last) AS b FROM (SELECT (SELECT MAX(ts) FROM telemetry t WHERE t.device_id=d.id) "
                         "AS last FROM devices d) AS x")["b"]

    # --- события ----------------------------------------------------------
    def add_events(self, rows: list[tuple[str, int, str, str, str]]) -> None:
        with self.db.session(write=True) as s:
            s.many("INSERT INTO events(device_id,ts,code,level,message) VALUES(?,?,?,?,?)", rows)

    def events(self, device_id: str, start: int = 0, limit: int = 100) -> list[dict]:
        with self.db.session() as s:
            return s.all("SELECT * FROM events WHERE device_id=? AND ts>=? ORDER BY ts DESC, id DESC LIMIT ?",
                         (device_id, start, limit))

    # --- отклонения -------------------------------------------------------
    @staticmethod
    def _incident(d: dict) -> dict:
        d.update(json.loads(d.pop("body")))
        d["acknowledged"] = bool(d["acknowledged"])
        d["active"] = bool(d["active"]) and d["verdict"] != "false_alarm"
        return d

    def incidents(self, device_id: str | None = None, active: bool | None = None, limit: int = 500) -> list[dict]:
        q, args = "SELECT * FROM incidents WHERE 1=1", []
        if device_id is not None:
            q, args = q + " AND device_id=?", [device_id]
        if active is not None:
            q += f" AND {OPEN}" if active else f" AND NOT ({OPEN})"
        with self.db.session() as s:
            rows = s.all(q + " ORDER BY active DESC, level DESC, started_at DESC LIMIT ?", [*args, limit])
        return [self._incident(r) for r in rows]

    def incident(self, incident_id: int) -> dict | None:
        with self.db.session() as s:
            r = s.one("SELECT * FROM incidents WHERE id=?", (incident_id,))
        return self._incident(r) if r else None

    def sync_incidents(self, device_id: str, found: list[dict], window_start: int, gap: int) -> None:
        """Сопоставляет найденные отклонения с сохранёнными по пересечению во времени.

        Номер, отметки людей и время первого обнаружения сохраняются.
        """
        with self.db.session(write=True) as s:
            old = s.all("SELECT * FROM incidents WHERE device_id=? AND (active=1 OR last_seen>=?)",
                        (device_id, window_start))
            used: set[int] = set()
            for inc in found:
                body = inc["body"]
                match = next((o for o in old if o["id"] not in used
                              and o["started_at"] <= inc["last_seen"] + gap
                              and o["last_seen"] >= inc["started_at"] - gap), None)
                if match is None:
                    s.run("""INSERT INTO incidents(device_id,started_at,detected_at,last_seen,active,level,body)
                             VALUES(?,?,?,?,?,?,?)""",
                          (device_id, inc["started_at"], inc["detected_at"], inc["last_seen"], int(inc["active"]),
                           inc["level"], json.dumps(body, ensure_ascii=False)))
                    self._event(s, device_id, inc["detected_at"], f"Обнаружено отклонение: {body['title']}")
                    continue
                used.add(match["id"])
                # Окно анализа короче отклонения: первые моменты срабатывания берём из сохранённых.
                earlier = {(f["method"], f["param"]): f for f in json.loads(match["body"])["findings"]}
                for f in body["findings"]:
                    if o := earlier.pop((f["method"], f["param"]), None):
                        f["detected_at"] = min(f["detected_at"], o["detected_at"])
                        f["level"] = max(f["level"], o["level"])
                body["findings"] = sorted([*body["findings"], *earlier.values()], key=lambda f: f["detected_at"])
                level = max(match["level"], inc["level"])
                s.run("UPDATE incidents SET started_at=?, detected_at=?, last_seen=?, active=?, level=?, body=? WHERE id=?",
                      (min(match["started_at"], inc["started_at"]), min(match["detected_at"], inc["detected_at"]),
                       inc["last_seen"], int(inc["active"]), level, json.dumps(body, ensure_ascii=False), match["id"]))
                # «Ложная тревога» относится к тому, что человек видел. Если стало хуже или причина
                # другая, отклонение открывается снова.
                code = body["cause"]["code"]
                if match["verdict"] == "false_alarm" and inc["active"] and (
                        level > match["verdict_level"] or code not in ("UNKNOWN", match["verdict_shown"])):
                    s.run("UPDATE incidents SET verdict=NULL, verdict_note=NULL, verdict_by=NULL, verdict_at=NULL, "
                          "acknowledged=0 WHERE id=?", (match["id"],))
                    self._event(s, device_id, inc["last_seen"], f"Отклонение открыто снова: {body['title']}")
            for o in old:
                if o["id"] not in used and o["active"]:
                    s.run("UPDATE incidents SET active=0 WHERE id=?", (o["id"],))

    @staticmethod
    def _event(s: Session, device_id: str, ts: int, message: str) -> None:
        s.run("INSERT INTO events(device_id,ts,code,level,message) VALUES(?,?,?,?,?)",
              (device_id, ts, "INCIDENT", "warning", message))

    def acknowledge(self, incident_id: int, who: str) -> bool:
        with self.db.session(write=True) as s:
            return s.run("UPDATE incidents SET acknowledged=1, ack_by=? WHERE id=?", (who, incident_id)) > 0

    def set_verdict(self, incident_id: int, verdict: str, cause: str | None, shown: str, note: str, who: str,
                    ts: int) -> bool:
        """cause — фактическая причина, shown — причина, которую назвала система на момент оценки."""
        with self.db.session(write=True) as s:
            return s.run("UPDATE incidents SET verdict=?, verdict_cause=?, verdict_shown=?, verdict_level=level, verdict_note=?, "
                         "verdict_by=?, verdict_at=? WHERE id=?",
                         (verdict, cause, shown, note, who, ts, incident_id)) > 0

    def claim_notifications(self, min_level: int) -> list[dict]:
        """Открытые отклонения, о которых ещё не сообщали или уровень которых вырос. Сразу помечает их."""
        with self.db.session(write=True) as s:
            rows = s.all(f"SELECT * FROM incidents WHERE {OPEN} AND level>notified_level AND level>=?"
                         + (" FOR UPDATE SKIP LOCKED" if self.db.postgres else ""), (min_level,))
            s.many("UPDATE incidents SET notified_level=? WHERE id=?", [(r["level"], r["id"]) for r in rows])
        return [self._incident(r) for r in rows]

    # --- пользователи и журнал --------------------------------------------
    def users(self) -> list[dict]:
        with self.db.session() as s:
            return s.all("SELECT id,login,name,role,disabled FROM users ORDER BY login")

    def user(self, login: str) -> dict | None:
        with self.db.session() as s:
            return s.one("SELECT * FROM users WHERE login=?", (login,))

    def save_user(self, login: str, name: str, role: str, password: str | None, disabled: bool = False) -> None:
        with self.db.session(write=True) as s:
            if s.one("SELECT id FROM users WHERE login=?", (login,)):
                s.run("UPDATE users SET name=?, role=?, disabled=?, password=COALESCE(?,password) WHERE login=?",
                      (name, role, int(disabled), password, login))
            else:
                s.run("INSERT INTO users(login,name,role,password,disabled) VALUES(?,?,?,?,?)",
                      (login, name, role, password, int(disabled)))
            if password or disabled:  # после смены пароля прежние входы недействительны
                s.run("DELETE FROM sessions WHERE user_id=(SELECT id FROM users WHERE login=?)", (login,))

    def add_session(self, token: str, user_id: int, now: int, expires: int) -> None:
        with self.db.session(write=True) as s:
            s.run("DELETE FROM sessions WHERE expires<?", (now,))
            s.run("INSERT INTO sessions(token,user_id,expires) VALUES(?,?,?)", (token, user_id, expires))

    def session_user(self, token: str, now: int) -> dict | None:
        with self.db.session() as s:
            return s.one("SELECT u.login,u.name,u.role FROM sessions s JOIN users u ON u.id=s.user_id "
                         "WHERE s.token=? AND s.expires>=? AND u.disabled=0", (token, now))

    def drop_session(self, token: str) -> None:
        with self.db.session(write=True) as s:
            s.run("DELETE FROM sessions WHERE token=?", (token,))

    def log_action(self, ts: int, who: str, action: str) -> None:
        with self.db.session(write=True) as s:
            s.run("INSERT INTO audit(ts,who,action) VALUES(?,?,?)", (ts, who, action))

    def audit(self, limit: int = 200) -> list[dict]:
        with self.db.session() as s:
            return s.all("SELECT ts,who,action FROM audit ORDER BY id DESC LIMIT ?", (limit,))

    # --- настройки --------------------------------------------------------
    def setting(self, key: str, default: dict) -> dict:
        with self.db.session() as s:
            r = s.one("SELECT value FROM settings WHERE key=?", (key,))
        return default | (json.loads(r["value"]) if r else {})

    def save_setting(self, key: str, value: dict) -> None:
        with self.db.session(write=True) as s:
            s.run("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(value, ensure_ascii=False)))
