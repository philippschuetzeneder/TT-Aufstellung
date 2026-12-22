import os

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker


def _database_url() -> str:
    url = os.getenv("DATABASE_URL", "postgresql+psycopg://tt:tt_dev@localhost:5432/tt_aufstellung")
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://") :]
    elif url.startswith("postgresql+psycopg2://"):
        url = "postgresql+psycopg://" + url[len("postgresql+psycopg2://") :]
    return url


DATABASE_URL = _database_url()
engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=15,
    pool_timeout=10,
    connect_args={"connect_timeout": 2},
)
# Keep autoflush enabled so upsert lookups see rows added earlier in the same transaction.
SessionLocal = sessionmaker(bind=engine, autoflush=True, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


_SCHEMA_INITIALIZED = False


def create_all() -> None:
    """Create tables and apply lightweight PG patches once per process."""
    global _SCHEMA_INITIALIZED
    if _SCHEMA_INITIALIZED:
        return
    from . import models  # noqa: F401
    Base.metadata.create_all(bind=engine)

    if engine.dialect.name == "postgresql":
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE match_players DROP CONSTRAINT IF EXISTS uq_match_player"))
            exists = connection.execute(text(
                "SELECT 1 FROM pg_constraint WHERE conname = 'uq_match_player' AND conrelid = 'match_players'::regclass"
            )).scalar()
            if not exists:
                connection.execute(text(
                    "ALTER TABLE match_players ADD CONSTRAINT uq_match_player UNIQUE (match_id, external_player_id, side)"
                ))
            connection.execute(text("ALTER TABLE xttv_players ADD COLUMN IF NOT EXISTS rc_player_id INTEGER"))
            connection.execute(text("ALTER TABLE xttv_players ADD COLUMN IF NOT EXISTS spieltyp VARCHAR(20)"))
            connection.execute(text("ALTER TABLE xttv_players ADD COLUMN IF NOT EXISTS hand VARCHAR(10)"))
            connection.execute(text("ALTER TABLE player_rating_snapshots ADD COLUMN IF NOT EXISTS rc_deviation DOUBLE PRECISION"))
            connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_xttv_players_rc_player_id ON xttv_players (rc_player_id) WHERE rc_player_id IS NOT NULL"))
            connection.execute(text("CREATE INDEX IF NOT EXISTS ix_xttv_matches_home_team ON xttv_matches (home_team)"))
            connection.execute(text("CREATE INDEX IF NOT EXISTS ix_xttv_matches_away_team ON xttv_matches (away_team)"))
            connection.execute(text("CREATE INDEX IF NOT EXISTS ix_match_players_external_id ON match_players (external_player_id)"))
            connection.execute(text("CREATE INDEX IF NOT EXISTS ix_match_players_match_side_position ON match_players (match_id, side, position)"))
            connection.execute(text("CREATE INDEX IF NOT EXISTS ix_match_games_match_id ON match_games (match_id)"))
            connection.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_match_game_sequence "
                "ON match_games (match_id, sequence) WHERE sequence IS NOT NULL"
            ))
    _SCHEMA_INITIALIZED = True


def database_health() -> dict:
    try:
        with engine.connect() as connection:
            connection.execute(text("SET statement_timeout = '1500ms'"))
            connection.execute(text("SELECT 1"))
        return {"ok": True, "database": "connected"}
    except Exception as exc:
        return {"ok": False, "database": "error", "error": f"{type(exc).__name__}: {exc}"}
