from sqla_wrapper import SQLAlchemy
from program.settings import settings_manager


engine_options = {
    # 10 + 10, down from 25 + 25. The live server held 17 connections with
    # the app idle, and each pooled connection costs a few MB in the backend's
    # own process as well as a Postgres backend on the other end. Twenty is
    # still more than the thread pools that use it can occupy at once.
    "pool_size": 10,  # Prom: Set to 1 when debugging sql queries
    "max_overflow": 10,  # Prom: Set to 0 when debugging sql queries
    "pool_pre_ping": True,  # Prom: Set to False when debugging sql queries
    "pool_recycle": 1800,  # Prom: Set to -1 when debugging sql queries
    "echo": False,  # Prom: Set to true when debugging sql queries
}

db_host = str(settings_manager.settings.database.host)
db = SQLAlchemy(db_host, engine_options=engine_options)
