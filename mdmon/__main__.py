"""Команды: python -m mdmon demo | serve | user | gateway | agent | train | evaluate."""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import threading
import webbrowser
from pathlib import Path

from .config import DATA_DIR, load_config


def target() -> str | Path:
    return os.environ.get("MDMON_DATABASE_URL") or DATA_DIR / "mdmon.db"


def demo(cfg, reset: bool):
    from .analysis import Engine
    from .demo import Scenario, build_demo
    from .storage import Storage
    if os.environ.get("MDMON_DATABASE_URL"):
        raise SystemExit("Демонстрация работает только со своей базой. Уберите MDMON_DATABASE_URL.")
    current, old = DATA_DIR / Scenario.FILE, DATA_DIR / "demo_epoch"  # old — демонстрация прежней версии
    db, model = DATA_DIR / "mdmon.db", DATA_DIR / "models.joblib"
    if db.exists() and not current.exists() and not old.exists():
        raise SystemExit(f"В {DATA_DIR} лежит база с реальными данными. Для демонстрации укажите другую папку "
                         "в MDMON_DATA_DIR.")
    if not reset and current.exists() and db.exists() and model.exists():
        engine = Engine(cfg, Storage(db, cfg.keys), model, clock="data")
        if engine.models is not None:
            return engine, Scenario.load(DATA_DIR)
    logging.info("Создаю демонстрационные данные…")
    return build_demo(cfg)


def serve(cfg, args) -> None:
    import uvicorn

    from .api import create_app
    engine = scenario = None
    if args.cmd == "demo":
        from .agent import run_agent
        engine, scenario = demo(cfg, args.reset)
        if args.step > 0:
            feed = threading.Timer(2, run_agent, (cfg, scenario, f"http://127.0.0.1:{args.port}", args.step,
                                                  os.environ.get("MDMON_API_KEY", "")))
            feed.daemon = True
            feed.start()
    else:
        from .demo import Scenario
        from .storage import Storage
        if not os.environ.get("MDMON_DATABASE_URL") and (DATA_DIR / Scenario.FILE).exists():
            raise SystemExit(f"В {DATA_DIR} лежат демонстрационные данные. Для реальных укажите другую папку "
                             "в MDMON_DATA_DIR.")
        store = Storage(target(), cfg.keys)
        if not any(u["role"] == "admin" and not u["disabled"] for u in store.users()):
            raise SystemExit("Сначала создайте администратора: python -m mdmon user admin --role admin")
        store.db.close()
        if not os.environ.get("MDMON_API_KEY"):
            logging.warning("MDMON_API_KEY не задан: приборы не смогут передавать данные")
    logging.info("Интерфейс: http://localhost:%s  Документация API: http://localhost:%s/docs", args.port, args.port)
    if args.open:
        opener = threading.Timer(2, webbrowser.open, (f"http://localhost:{args.port}",))
        opener.daemon = True
        opener.start()
    uvicorn.run(create_app(cfg, engine, scenario=scenario), host=args.host, port=args.port, log_level="warning")


def main() -> None:
    p = argparse.ArgumentParser(prog="mdmon", description="Мониторинг и диагностика металлодетекторов")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, text in (("demo", "демонстрация: синтетический парк, сервер и живой поток данных"),
                       ("serve", "сервер для реальных данных")):
        s = sub.add_parser(name, help=text)
        s.add_argument("--host", default="127.0.0.1")
        s.add_argument("--port", type=int, default=8000)
        s.add_argument("--open", action="store_true", help="открыть интерфейс в браузере")
        if name == "demo":
            s.add_argument("--reset", action="store_true", help="пересоздать демонстрационные данные")
            s.add_argument("--step", type=float, default=2.0, help="секунд на 5 минут модельного времени; 0 — без потока")
    s = sub.add_parser("user", help="создать пользователя или сменить пароль")
    s.add_argument("login")
    s.add_argument("--name")
    s.add_argument("--role", choices=["operator", "engineer", "admin"], default="operator")
    s = sub.add_parser("gateway", help="шлюз Modbus TCP и MQTT")
    s.add_argument("--config", type=Path, required=True)
    sub.add_parser("train", help="обучить модель на накопленных данных")
    s = sub.add_parser("evaluate", help="проверить качество на случайном синтетическом парке")
    s.add_argument("--seed", type=int, default=2024)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config()

    if args.cmd in ("demo", "serve"):
        serve(cfg, args)
    elif args.cmd == "evaluate":
        from .evaluate import as_markdown, evaluate
        print(as_markdown(evaluate(cfg, seed=args.seed)))
    elif args.cmd == "gateway":
        from .gateway import Outbox, run_gateway
        try:
            run_gateway(args.config, os.environ.get("MDMON_API_KEY", ""), Outbox(DATA_DIR / "gateway.db"))
        except KeyboardInterrupt:
            pass
    elif args.cmd == "user":
        from .auth import MIN_PASSWORD, hash_password
        from .storage import Storage
        password = os.environ.get("MDMON_NEW_PASSWORD") or getpass.getpass("Пароль: ")
        if len(password) < MIN_PASSWORD:
            raise SystemExit(f"Пароль должен быть не короче {MIN_PASSWORD} символов")
        Storage(target(), cfg.keys).save_user(args.login, args.name or args.login, args.role, hash_password(password))
        print(f"Пользователь {args.login} сохранён")
    else:
        from .analysis import Engine
        from .storage import Storage
        print(Engine(cfg, Storage(target(), cfg.keys), DATA_DIR / "models.joblib").train())


if __name__ == "__main__":
    main()
