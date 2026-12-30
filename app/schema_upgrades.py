"""
Lightweight, idempotent schema upgrades for existing databases.

`db.create_all()` only creates missing tables; it never alters existing columns.
Anything that needs to change on a live database goes here and must be safe to
run on every startup.
"""
from sqlalchemy import inspect, or_, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.schema import CreateTable

from app.extensions import db


MYSQL_REFERENCES_DENIED = 1142  # "<COMMAND> command denied" (REFERENCES / CREATE / ALTER ...)
ADMIN_SQL_HINT = ("The database user the app connects with is not allowed to change the schema "
                  "({detail}). Run scripts/sql/2026-11-24_schema_update_mysql.sql once as the database "
                  "admin (e.g. in TiDB Cloud's SQL editor), then redeploy.")


class SchemaPermissionError(RuntimeError):
    """The app's DB user may not create/alter tables; an admin must apply the SQL script."""


def _denied_detail(exc):
    orig = getattr(exc, 'orig', None)
    if orig is not None and orig.args and orig.args[0] == MYSQL_REFERENCES_DENIED:
        return str(orig.args[1]) if len(orig.args) > 1 else 'command denied'
    return None


def create_tables():
    """
    db.create_all(), but tolerant of database users that lack the REFERENCES privilege
    (seen on TiDB Cloud). In that case the missing tables are created WITHOUT database-level
    foreign keys; the ORM still enforces the relationships and cascades in the app.
    """
    existing = set(inspect(db.engine).get_table_names())
    if all(table.name in existing for table in db.metadata.sorted_tables):
        return  # usual startup: one query instead of create_all's check per table
    try:
        db.create_all()
    except OperationalError as exc:
        detail = _denied_detail(exc)
        if detail is None:
            raise
        if 'REFERENCES' not in detail.upper():
            raise SchemaPermissionError(ADMIN_SQL_HINT.format(detail=detail)) from exc
        print(">> SCHEMA: Database user lacks the REFERENCES privilege; creating new tables without "
              "foreign keys (relationships are still enforced by the app).", flush=True)
        db.session.rollback()
        try:
            _create_missing_tables_without_foreign_keys()
        except OperationalError as exc2:
            detail2 = _denied_detail(exc2)
            if detail2 is None:
                raise
            raise SchemaPermissionError(ADMIN_SQL_HINT.format(detail=detail2)) from exc2


def _create_missing_tables_without_foreign_keys():
    engine = db.engine
    existing = set(inspect(engine).get_table_names())
    created = []
    with engine.begin() as conn:
        for table in db.metadata.sorted_tables:
            if table.name in existing:
                continue
            conn.execute(CreateTable(table, include_foreign_key_constraints=[]))
            for index in table.indexes:
                index.create(conn)
            created.append(table.name)
    if created:
        print(f">> SCHEMA: Created {', '.join(created)} (without foreign keys).", flush=True)
    return created


# One Inspector per run_schema_upgrades(): it caches table, column and index lookups, so startup makes a
# handful of schema queries instead of ~70 (each a network round trip to the database). This matters on
# hosts that sleep: the request that wakes the app waits for startup to finish.
_shared_inspector = None


def _inspector():
    return _shared_inspector if _shared_inspector is not None else inspect(db.engine)


def _schema_changed():
    """After DDL, drop cached lookups so later checks see the change."""
    if _shared_inspector is not None:
        _shared_inspector.clear_cache()


def _widen_varchar(table, column, length):
    engine = db.engine
    dialect = engine.dialect.name
    if dialect == 'sqlite':
        return  # SQLite does not enforce VARCHAR lengths

    inspector = _inspector()
    if table not in inspector.get_table_names():
        return
    cols = {c['name']: c for c in inspector.get_columns(table)}
    col = cols.get(column)
    if col is None:
        return
    current = getattr(col['type'], 'length', None)
    if current is not None and current >= length:
        return

    if dialect == 'postgresql':
        stmt = f'ALTER TABLE "{table}" ALTER COLUMN "{column}" TYPE VARCHAR({length})'
    elif dialect in ('mysql', 'mariadb'):
        stmt = f'ALTER TABLE `{table}` MODIFY `{column}` VARCHAR({length})'
    else:
        print(f">> SCHEMA: Unsupported dialect '{dialect}', cannot widen {table}.{column}.")
        return

    try:
        with engine.begin() as conn:
            conn.execute(text(stmt))
    except OperationalError as exc:
        detail = _denied_detail(exc)
        if detail is None:
            raise
        raise SchemaPermissionError(ADMIN_SQL_HINT.format(detail=detail)) from exc
    _schema_changed()
    print(f">> SCHEMA: Widened {table}.{column} to VARCHAR({length}).")


def _add_column(table, column, ddl_type):
    """ALTER TABLE ... ADD COLUMN if the column is missing (SQLite, Postgres and MySQL)."""
    engine = db.engine
    inspector = _inspector()
    if table not in inspector.get_table_names():
        return  # create_all() will build the table with every column
    if column in {c['name'] for c in inspector.get_columns(table)}:
        return
    is_mysql = engine.dialect.name in ('mysql', 'mariadb')
    quote = '`' if is_mysql else '"'
    if ddl_type.upper() == 'DATETIME' and not is_mysql:
        ddl_type = 'TIMESTAMP'  # naive timestamp on Postgres/SQLite (MySQL TIMESTAMP would convert zones)
    try:
        with engine.begin() as conn:
            conn.execute(text(f'ALTER TABLE {quote}{table}{quote} ADD COLUMN {quote}{column}{quote} {ddl_type}'))
    except OperationalError as exc:
        detail = _denied_detail(exc)
        if detail is None:
            raise
        raise SchemaPermissionError(ADMIN_SQL_HINT.format(detail=detail)) from exc
    _schema_changed()
    print(f">> SCHEMA: Added {table}.{column}.")


def _cap_daily_ranks():
    """Dailies created before the cap could be A or S: bring them down to the daily maximum (B)."""
    from app.league import MAX_DAILY_RANK
    from app.models import Quest
    changed = Quest.query.filter(Quest.is_daily.is_(True), Quest.rank.in_(['A', 'S'])).update(
        {Quest.rank: MAX_DAILY_RANK, Quest.rank_reviewed: False}, synchronize_session=False)
    db.session.commit()
    if changed:
        print(f">> SCHEMA: {changed} A/S daily quest(s) capped at Rank {MAX_DAILY_RANK}.")


def _normalize_conditions():
    """Legacy rows used 'Healthy'/'Normal'; the game now uses NORMAL / WELL RESTED / TIRED."""
    from app.models import Player  # ORM update quotes the reserved word `condition` per dialect
    if 'player' not in _inspector().get_table_names():
        return
    count = Player.query.filter(
        or_(Player.condition.is_(None), Player.condition.in_(['Healthy', 'Normal']))
    ).update({Player.condition: 'NORMAL'}, synchronize_session=False)
    db.session.commit()
    if count:
        print(f">> SCHEMA: Normalized condition on {count} player(s).")


def _rescale_xp_to_current_curve():
    """
    When the XP curve changes, keep every player's level and their *percentage* through it.
    Idempotent: players already on the current curve are skipped.
    """
    from app.models import Player
    from app.services import calculate_xp_required
    if 'player' not in _inspector().get_table_names():
        return
    changed = 0
    for p in Player.query.all():
        new_req = calculate_xp_required(p.level or 1)
        if p.xp_required == new_req:
            continue
        old_req = p.xp_required or new_req
        progress = min(max((p.xp or 0) / old_req, 0.0), 0.999) if old_req > 0 else 0.0
        p.xp, p.xp_required = int(progress * new_req), new_req
        changed += 1
    if changed:
        db.session.commit()
        print(f">> SCHEMA: Rescaled XP for {changed} player(s) to the current level curve.")


# Every per-player table is read by player_id on most pages. Tables created through the no-foreign-key
# path (or by old TiDB versions, which ignored FOREIGN KEY) have no index there, so each lookup scans
# the whole table.
PLAYER_ID_INDEXES = ('quest', 'inventory', 'purchase_log', 'daily_snapshot', 'player_title', 'shadow',
                     'notification', 'push_subscription', 'raid_contribution')


# The activity log grows by ~10 rows per player per day and is searched on every page. These serve
# "this player's <kind> since <date>" and "this player's week" without reading the player's whole past.
ACTIVITY_INDEXES = {'ix_activity_player_kind_time': ('player_id', 'kind', 'occurred_at'),
                    'ix_activity_player_week': ('player_id', 'week_start')}


def _ensure_index(table, name, columns):
    """CREATE INDEX unless it exists. Optional, like _ensure_player_id_index."""
    engine = db.engine
    inspector = _inspector()
    if table not in inspector.get_table_names() or name in {ix['name'] for ix in inspector.get_indexes(table)}:
        return
    q = '`' if engine.dialect.name in ('mysql', 'mariadb') else '"'
    try:
        with engine.begin() as conn:
            conn.execute(text(f'CREATE INDEX {q}{name}{q} ON {q}{table}{q} ({", ".join(q + c + q for c in columns)})'))
    except OperationalError as exc:
        if _denied_detail(exc) is None:
            raise
        print(f">> SCHEMA: Not allowed to create index {name} (pages still work, just slower). "
              f"Run scripts/sql/2026-12-29_audit_mysql.sql as the database admin.", flush=True)
        return
    _schema_changed()
    print(f">> SCHEMA: Created index {name}.", flush=True)


def _ensure_player_id_index(table):
    """CREATE INDEX ix_<table>_player_id unless some index already starts with player_id. Optional:
    a database user without the INDEX privilege only gets a warning (see scripts/sql/)."""
    engine = db.engine
    inspector = _inspector()
    if table not in inspector.get_table_names():
        return
    if any((ix.get('column_names') or [None])[0] == 'player_id' for ix in inspector.get_indexes(table)):
        return
    quote = '`' if engine.dialect.name in ('mysql', 'mariadb') else '"'
    try:
        with engine.begin() as conn:
            conn.execute(text(f'CREATE INDEX {quote}ix_{table}_player_id{quote} '
                              f'ON {quote}{table}{quote} ({quote}player_id{quote})'))
    except OperationalError as exc:
        if _denied_detail(exc) is None:
            raise
        print(f">> SCHEMA: Not allowed to index {table}.player_id (pages still work, just slower). "
              f"Run scripts/sql/2026-12-10_player_indexes_mysql.sql as the database admin.", flush=True)
        return
    _schema_changed()
    print(f">> SCHEMA: Indexed {table}.player_id.", flush=True)


def _setup_mark():
    """A fingerprint of everything start-up would check or seed: changes whenever that code does."""
    import hashlib
    import os
    digest = hashlib.sha256()
    here = os.path.dirname(os.path.abspath(__file__))
    for name in ('models.py', 'schema_upgrades.py', 'services.py'):   # tables, upgrades, titles and shop
        with open(os.path.join(here, name), 'rb') as f:
            digest.update(f.read())
    return f'setup:{digest.hexdigest()[:24]}'


def database_is_set_up():
    """
    True if this exact version of the code has already prepared this database. On hosts that sleep the
    app starts several times a day, and the visitor who wakes it waits for ~30 checks otherwise.
    """
    from sqlalchemy.exc import SQLAlchemyError
    try:
        with db.engine.connect() as conn:
            return conn.execute(text('SELECT 1 FROM api_usage WHERE bucket = :b'), {'b': _setup_mark()}).first() is not None
    except SQLAlchemyError:   # no such table yet (or no connection: the checks will report it properly)
        return False


def mark_database_set_up():
    with db.engine.begin() as conn:
        conn.execute(text("DELETE FROM api_usage WHERE bucket LIKE 'setup:%'"))
        conn.execute(text('INSERT INTO api_usage (bucket, uses) VALUES (:b, 1)'), {'b': _setup_mark()})


def run_schema_upgrades():
    global _shared_inspector
    _shared_inspector = inspect(db.engine)
    try:
        _run_schema_upgrades()
    finally:
        _shared_inspector = None


def _run_schema_upgrades():
    # Werkzeug password hashes are ~100-170 chars; the legacy column was VARCHAR(64).
    _widen_varchar('player', 'password_hash', 255)
    # Measured quests
    _add_column('quest', 'metric_target', 'FLOAT')
    _add_column('quest', 'metric_unit', 'VARCHAR(20)')
    # Life Balance / KPI fields on the activity log (for databases created mid-development)
    _add_column('activity_event', 'stat', 'VARCHAR(3)')
    _add_column('activity_event', 'units', 'FLOAT')
    _add_column('activity_event', 'value', 'FLOAT')
    _add_column('activity_event', 'quest_id', 'INTEGER')
    # Soft penalties: XP debt, streak freezes, opt-in Hardcore
    _add_column('player', 'xp_debt', 'INTEGER DEFAULT 0')
    _add_column('player', 'streak_freezes', 'INTEGER DEFAULT 0')
    _add_column('player', 'hardcore', 'BOOLEAN DEFAULT FALSE')
    _add_column('player', 'hardcore_since', 'DATETIME')
    # Hardcore runs: a chosen length you're locked into, with a reward for finishing
    _add_column('player', 'hardcore_until', 'DATETIME')
    _add_column('player', 'hardcore_days', 'INTEGER')
    _add_column('player', 'hardcore_runs', 'INTEGER DEFAULT 0')
    _add_column('player', 'hardcore_best', 'INTEGER DEFAULT 0')
    # Per-player timezone and reminder time
    _add_column('player', 'timezone', "VARCHAR(50) DEFAULT 'Europe/Madrid'")
    _add_column('player', 'reminder_time', "VARCHAR(5) DEFAULT '18:00'")
    # Class skills (Assassinate / Insight / Fortify)
    _add_column('player', 'skill_ready_at', 'DATETIME')
    _add_column('player', 'skill_armed', 'BOOLEAN DEFAULT FALSE')
    # Gates, loot, Shadow Army grades, Second Awakening, Ascension
    _add_column('player', 'specialization', 'VARCHAR(20)')
    _add_column('player', 'ascensions', 'INTEGER DEFAULT 0')
    _add_column('reward_item', 'rarity', 'VARCHAR(12)')
    _add_column('reward_item', 'set_name', 'VARCHAR(40)')
    _add_column('shadow', 'assigned_quest_id', 'INTEGER')
    _add_column('shadow', 'kills', 'INTEGER DEFAULT 0')
    # Daily quests: rank B at most, Architect-reviewed ranks
    _add_column('quest', 'rank_reviewed', 'BOOLEAN DEFAULT FALSE')
    _cap_daily_ranks()
    # Weekly rest day
    _add_column('player', 'rest_weekday', 'INTEGER')
    _add_column('player', 'rest_day_date', 'DATE')
    # Void rest reminders (push when a rest ends and the next round is waiting)
    _add_column('player', 'focus_rest_ends_at', 'DATETIME')
    _add_column('player', 'focus_next_round', 'INTEGER')
    _add_column('player', 'focus_nudges', 'INTEGER DEFAULT 0')
    # Assassinate (the Assassin skill): a marked target quest, which must be a day old
    _add_column('quest', 'created_at', 'DATETIME')
    _add_column('player', 'skill_target_id', 'INTEGER')
    _add_column('player', 'skill_target_until', 'DATETIME')
    # When the last vacation ended: the next one is 30 days later
    _add_column('player', 'last_vacation_end', 'DATETIME')
    # Being ill: protected days and the XP boost
    _add_column('player', 'ill_since', 'DATE')
    _add_column('player', 'ill_until', 'DATE')
    _add_column('player', 'ill_boost_since', 'DATE')
    # Password changes sign out every other device
    _add_column('player', 'session_version', 'INTEGER DEFAULT 0')
    _normalize_conditions()
    for table in PLAYER_ID_INDEXES:
        _ensure_player_id_index(table)
    for name, columns in ACTIVITY_INDEXES.items():
        _ensure_index('activity_event', name, columns)
    _rescale_xp_to_current_curve()
