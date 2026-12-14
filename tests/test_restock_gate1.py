"""Phase 6C.1 Gate 1 Acceptance and Regression Test Suite.

Comprehensive tests verifying schema, migrations, drift-safety, constraints, defaults,
pure effective-mode resolution, product input normalization, service transaction ownership,
authoritative row concurrency locking, scoped side effects, rollback guarantees,
and SQLAdmin bypass protection on PostgreSQL 16.
"""

import asyncio
import datetime
from contextlib import asynccontextmanager
import os
import re
import subprocess
import sys
from unittest.mock import patch
import uuid

import asyncpg
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.database import Database
from bot.database.models.main import (
    Categories,
    Goods,
    ProductRestockSubscription,
    Role,
    StoreSettings,
    User,
)
from bot.misc.services.restock_settings_service import (
    ProductNotFoundError,
    RestockSettingsService,
    StoreSettingsNotFoundError,
    _apply_global_mode_mutation,
    _apply_product_mode_mutation,
    resolve_effective_mode,
)


def _validate_safe_test_db(database_url: str) -> str:
    """Ensure DATABASE_URL strictly points to an isolated test database."""
    if not database_url:
        raise ValueError("DATABASE_URL is not set")
    base, database = database_url.rsplit("/", 1)
    database = database.split("?", 1)[0]
    if not database or not re.fullmatch(r"[A-Za-z0-9_]+", database):
        raise ValueError(f"Invalid database name in DATABASE_URL: {database}")
    if database.lower() in ("telegram_shop", "postgres", "production", "prod"):
        raise RuntimeError(f"CRITICAL SAFETY VIOLATION: Refusing to run tests against database '{database}'")
    if "test" not in database.lower():
        raise RuntimeError(f"Test suite requires a database name containing 'test' (got: '{database}')")
    return database


def _get_admin_url(database_url: str) -> str:
    """Derive PostgreSQL admin connection URL for managing isolated test databases."""
    base = database_url.rsplit("/", 1)[0]
    sync_base = base.replace("postgresql+asyncpg://", "postgresql://")
    return f"{sync_base}/postgres"


def _run_alembic(database_url: str, *args: str) -> subprocess.CompletedProcess:
    """Execute Alembic command targeting the specified database URL."""
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, f"Alembic {' '.join(args)} failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    return result


@asynccontextmanager
async def isolated_test_database(base_database_url: str):
    """Context manager creating and tearing down an isolated PostgreSQL test database."""
    _validate_safe_test_db(base_database_url)
    base_url = base_database_url.rsplit("/", 1)[0]
    unique_name = f"gate1v5_test_{uuid.uuid4().hex[:10]}"
    sub_db_url = f"{base_url}/{unique_name}"
    admin_url = _get_admin_url(base_database_url)

    admin = await asyncpg.connect(admin_url)
    try:
        await admin.execute(f'CREATE DATABASE "{unique_name}"')
    finally:
        await admin.close()

    try:
        yield sub_db_url
    finally:
        admin = await asyncpg.connect(admin_url)
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{unique_name}" WITH (FORCE)')
        finally:
            await admin.close()


@pytest.fixture(scope="module")
def safe_database_url():
    url = os.environ.get("DATABASE_URL")
    if not url or "postgres" not in url.lower():
        pytest.skip("DATABASE_URL pointing to isolated PostgreSQL required for Gate 1 tests")
    _validate_safe_test_db(url)
    return url


@pytest.fixture(scope="module")
def pg_test_env(safe_database_url):
    _run_alembic(safe_database_url, "upgrade", "head")
    return safe_database_url


@pytest.fixture
async def pg_session(pg_test_env):
    url = pg_test_env
    engine = create_async_engine(url, echo=False, pool_pre_ping=True)
    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )

    db = Database()
    old_engine = getattr(db, "_Database__engine", None)
    old_session = getattr(db, "_Database__SessionLocal", None)

    db.__dict__["_Database__engine"] = engine
    db.__dict__["_Database__SessionLocal"] = session_factory

    async with session_factory() as session:
        await session.execute(text("TRUNCATE TABLE product_restock_subscriptions CASCADE"))
        await session.execute(text("TRUNCATE TABLE goods CASCADE"))
        await session.execute(text("TRUNCATE TABLE categories CASCADE"))
        await session.execute(text("TRUNCATE TABLE users CASCADE"))
        await session.execute(text("TRUNCATE TABLE store_settings CASCADE"))

        await session.execute(text(
            "INSERT INTO roles (id, name, permissions, \"default\") "
            "VALUES (1, 'USER', 1, true), (2, 'ADMIN', 2, false), (3, 'OWNER', 4, false) "
            "ON CONFLICT (id) DO NOTHING"
        ))
        await session.execute(text(
            "INSERT INTO store_settings (id, restock_notification_mode) "
            "VALUES (1, 'manual') ON CONFLICT (id) DO UPDATE SET restock_notification_mode = 'manual'"
        ))
        await session.commit()

    try:
        async with session_factory() as session:
            yield session
    finally:
        await engine.dispose()
        if old_engine is not None:
            db.__dict__["_Database__engine"] = old_engine
        if old_session is not None:
            db.__dict__["_Database__SessionLocal"] = old_session


# 1. Migration parent and single head
def test_migration_parent_and_single_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config("alembic.ini")
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1, f"Expected exactly 1 Alembic head, got {len(heads)}: {heads}"
    assert heads[0] == "c9d0e1f2a3b4"

    rev_7a = script.get_revision("c9d0e1f2a3b4")
    assert rev_7a is not None
    assert rev_7a.down_revision == "b8c9d0e1f2a3"

    rev_6d23 = script.get_revision("b8c9d0e1f2a3")
    assert rev_6d23 is not None
    assert rev_6d23.down_revision == "a7b8c9d0e1f2"

    rev_6d1 = script.get_revision("a7b8c9d0e1f2")
    assert rev_6d1 is not None
    assert rev_6d1.down_revision == "f1a2b3c4d5e6"

    rev_6c1_ann = script.get_revision("f1a2b3c4d5e6")
    assert rev_6c1_ann is not None
    assert rev_6c1_ann.down_revision == "e955edac91f3"

    rev = script.get_revision("e955edac91f3")
    assert rev is not None
    assert rev.down_revision == "c7d8e9f0a1b2"


# 2. Migration upgrade from c7d8e9f0a1b2
@pytest.mark.asyncio
async def test_migration_upgrade_from_c7d8e9f0a1b2(safe_database_url):
    async with isolated_test_database(safe_database_url) as test_url:
        _run_alembic(test_url, "upgrade", "c7d8e9f0a1b2")
        _run_alembic(test_url, "upgrade", "e955edac91f3")
        res = _run_alembic(test_url, "current")
        assert "e955edac91f3" in res.stdout


# 3. Migration repair partial schema and backfill (drift-safe)
@pytest.mark.asyncio
async def test_migration_repair_partial_schema_and_backfill(safe_database_url):
    async with isolated_test_database(safe_database_url) as test_url:
        _run_alembic(test_url, "upgrade", "c7d8e9f0a1b2")
        conn_url = test_url.replace("postgresql+asyncpg://", "postgresql://")
        conn = await asyncpg.connect(conn_url)
        try:
            await conn.execute("INSERT INTO roles (id, name, permissions, \"default\") VALUES (1, 'USER', 1, true) ON CONFLICT (id) DO NOTHING")
            await conn.execute("INSERT INTO users (telegram_id, role_id, balance) VALUES (888001, 1, 0), (888002, 1, 0)")
            await conn.execute("INSERT INTO categories (id, name) VALUES (1, 'RepairCat')")
            await conn.execute("INSERT INTO goods (id, name, price, description, category_id) VALUES (701, 'ValidProd', 50, 'desc', 1), (702, 'InvalidProd', 60, 'desc', 1)")
            await conn.execute("INSERT INTO store_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")

            # Simulate partially applied schema / drift:
            # 1. Existing nullable column on store_settings with valid and dirty data
            await conn.execute("ALTER TABLE store_settings ADD COLUMN IF NOT EXISTS restock_notification_mode VARCHAR(20)")
            # Row 1 has valid configured value 'off' which must be preserved
            await conn.execute("UPDATE store_settings SET restock_notification_mode = 'off' WHERE id = 1")
            # Insert dirty row 2 with invalid value that would need normalization to 'manual'
            await conn.execute("INSERT INTO store_settings (id, restock_notification_mode) VALUES (2, 'dirty_val')")

            # A named StoreSettings constraint that blocks normalization to manual ('manual' not allowed)
            await conn.execute("ALTER TABLE store_settings ADD CONSTRAINT ck_store_settings_restock_mode CHECK (restock_notification_mode IN ('off', 'other')) NOT VALID")

            # 2. Goods column with an incorrect server default such as 'automatic'
            await conn.execute("ALTER TABLE goods ADD COLUMN IF NOT EXISTS restock_notification_mode VARCHAR(20) DEFAULT 'automatic'")
            await conn.execute("UPDATE goods SET restock_notification_mode = 'invalid_goods' WHERE id = 702")

            # A named Goods constraint that contains all three valid keywords ('off', 'manual', 'automatic') but additionally permits an invalid value 'bogus_extra'
            await conn.execute("ALTER TABLE goods ADD CONSTRAINT ck_goods_restock_mode CHECK (restock_notification_mode IN ('off', 'manual', 'automatic', 'bogus_extra')) NOT VALID")

            # 3. product_restock_subscriptions with notification_pending
            await conn.execute("ALTER TABLE product_restock_subscriptions ADD COLUMN IF NOT EXISTS notification_pending BOOLEAN")

            # Rejected legacy index
            await conn.execute("CREATE INDEX ix_restock_sub_pending ON product_restock_subscriptions (notification_pending)")

            # A same-name ix_restock_sub_status_pending with the correct two key columns but an extra INCLUDE column
            await conn.execute("CREATE INDEX ix_restock_sub_status_pending ON product_restock_subscriptions (status, notification_pending) INCLUDE (attempts)")

            # Valid and invalid data
            await conn.execute(
                "INSERT INTO product_restock_subscriptions (user_id, item_id, status, attempts, notification_pending) "
                "VALUES (888001, 701, 'active', 5, true)"
            )
            await conn.execute(
                "INSERT INTO product_restock_subscriptions (user_id, item_id, status, attempts, notification_pending) "
                "VALUES (888002, 702, 'active', 2, NULL)"
            )
        finally:
            await conn.close()

        # Run migration e955edac91f3 to repair and backfill
        _run_alembic(test_url, "upgrade", "e955edac91f3")

        conn = await asyncpg.connect(conn_url)
        try:
            # Assert exact data values
            settings_mode = await conn.fetchval("SELECT restock_notification_mode FROM store_settings WHERE id = 1")
            assert settings_mode == "off", f"Expected valid global mode 'off' preserved, got {settings_mode}"

            # Dirty row 2 was normalized to 'manual' (proves the blocking constraint was dropped before update)
            row2_mode = await conn.fetchval("SELECT restock_notification_mode FROM store_settings WHERE id = 2")
            assert row2_mode == "manual", f"Expected dirty row normalized to 'manual', got {row2_mode}"

            goods_mode = await conn.fetchval("SELECT restock_notification_mode FROM goods WHERE id = 702")
            assert goods_mode is None, f"Expected invalid goods mode normalized to NULL, got {goods_mode}"

            sub1 = await conn.fetchrow("SELECT notification_pending, attempts FROM product_restock_subscriptions WHERE user_id = 888001")
            assert sub1["notification_pending"] is False
            sub2 = await conn.fetchval("SELECT notification_pending FROM product_restock_subscriptions WHERE user_id = 888002")
            assert sub2 is False

            # Assert exact VARCHAR/BOOLEAN types, nullability, server defaults
            cols = await conn.fetch("SELECT table_name, column_name, data_type, character_maximum_length, is_nullable, column_default FROM information_schema.columns WHERE column_name IN ('restock_notification_mode', 'notification_pending')")
            cols_dict = {(c['table_name'], c['column_name']): c for c in cols}

            ss_col = cols_dict[('store_settings', 'restock_notification_mode')]
            assert ss_col['data_type'] == 'character varying'
            assert ss_col['character_maximum_length'] == 20
            assert ss_col['is_nullable'] == 'NO'
            assert ss_col['column_default'] == "'manual'::character varying"

            goods_col = cols_dict[('goods', 'restock_notification_mode')]
            assert goods_col['data_type'] == 'character varying'
            assert goods_col['character_maximum_length'] == 20
            assert goods_col['is_nullable'] == 'YES'
            # Assert the drifted server default 'automatic' was removed and final column_default is NULL
            assert goods_col['column_default'] is None

            sub_col = cols_dict[('product_restock_subscriptions', 'notification_pending')]
            assert sub_col['data_type'] == 'boolean'
            assert sub_col['is_nullable'] == 'NO'
            assert sub_col['column_default'] == 'false'

            # Assert exact check constraint expressions and convalidated = true
            chk = await conn.fetch(
                "SELECT c.conname, c.convalidated, pg_get_constraintdef(c.oid) as def "
                "FROM pg_constraint c "
                "JOIN pg_class t ON c.conrelid = t.oid "
                "WHERE c.conname IN ('ck_store_settings_restock_mode', 'ck_goods_restock_mode')"
            )
            chk_dict = {c['conname']: c for c in chk}

            assert 'ck_store_settings_restock_mode' in chk_dict
            assert chk_dict['ck_store_settings_restock_mode']['convalidated'] is True
            assert 'other' not in chk_dict['ck_store_settings_restock_mode']['def']
            assert 'automatic' in chk_dict['ck_store_settings_restock_mode']['def']

            assert 'ck_goods_restock_mode' in chk_dict
            assert chk_dict['ck_goods_restock_mode']['convalidated'] is True
            assert 'bogus_extra' not in chk_dict['ck_goods_restock_mode']['def']
            assert 'automatic' in chk_dict['ck_goods_restock_mode']['def']

            # Assert exact accepted/rejected values behavior after repair
            # StoreSettings: accepts 'off', 'manual', 'automatic'; rejects others and NULL
            await conn.execute("UPDATE store_settings SET restock_notification_mode = 'automatic' WHERE id = 1")
            await conn.execute("UPDATE store_settings SET restock_notification_mode = 'off' WHERE id = 1")
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute("UPDATE store_settings SET restock_notification_mode = 'bogus' WHERE id = 1")
            with pytest.raises(asyncpg.NotNullViolationError):
                await conn.execute("UPDATE store_settings SET restock_notification_mode = NULL WHERE id = 1")

            # Goods: accepts NULL, 'off', 'manual', 'automatic'; rejects 'bogus_extra'
            await conn.execute("UPDATE goods SET restock_notification_mode = 'automatic' WHERE id = 701")
            await conn.execute("UPDATE goods SET restock_notification_mode = NULL WHERE id = 701")
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute("UPDATE goods SET restock_notification_mode = 'bogus_extra' WHERE id = 701")

            # Assert exact ordered index columns, non-unique, non-partial, indnkeyatts=2, indnatts=2
            idx_q = """
                SELECT
                    i.relname as index_name,
                    ix.indisunique as is_unique,
                    ix.indpred IS NOT NULL as is_partial,
                    ix.indnatts,
                    ix.indnkeyatts,
                    array_agg(a.attname ORDER BY array_position(ix.indkey, a.attnum)) as columns
                FROM pg_class t
                JOIN pg_index ix ON t.oid = ix.indrelid
                JOIN pg_class i ON i.oid = ix.indexrelid
                JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(ix.indkey)
                WHERE t.relname = 'product_restock_subscriptions' AND i.relname = 'ix_restock_sub_status_pending'
                GROUP BY i.relname, ix.indisunique, ix.indpred, ix.indnatts, ix.indnkeyatts
            """
            idx_row = await conn.fetchrow(idx_q)
            assert idx_row is not None
            assert idx_row['is_unique'] is False
            assert idx_row['is_partial'] is False
            assert idx_row['indnatts'] == 2, f"Expected exactly 2 attributes (no INCLUDE), got {idx_row['indnatts']}"
            assert idx_row['indnkeyatts'] == 2, f"Expected exactly 2 key attributes, got {idx_row['indnkeyatts']}"
            assert idx_row['columns'] == ['status', 'notification_pending']

            # Assert legacy index is absent
            legacy_count = await conn.fetchval("SELECT count(*) FROM pg_class WHERE relname = 'ix_restock_sub_pending'")
            assert legacy_count == 0, "Legacy index ix_restock_sub_pending must be dropped"

        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_migration_reentry_preserves_values(safe_database_url):
    async with isolated_test_database(safe_database_url) as test_url:
        _run_alembic(test_url, "upgrade", "c7d8e9f0a1b2")
        conn_url = test_url.replace("postgresql+asyncpg://", "postgresql://")

        # 1. Run the migration normally
        _run_alembic(test_url, "upgrade", "e955edac91f3")

        conn = await asyncpg.connect(conn_url)
        try:
            await conn.execute("INSERT INTO roles (id, name, permissions, \"default\") VALUES (1, 'USER', 1, true) ON CONFLICT (id) DO NOTHING")
            await conn.execute("INSERT INTO users (telegram_id, role_id, balance) VALUES (888001, 1, 0)")
            await conn.execute("INSERT INTO categories (id, name) VALUES (1, 'ReentryCat')")
            await conn.execute("INSERT INTO goods (id, name, price, description, category_id, restock_notification_mode) VALUES (701, 'Prod', 50, 'desc', 1, 'automatic')")
            await conn.execute("INSERT INTO store_settings (id, restock_notification_mode) VALUES (1, 'off') ON CONFLICT (id) DO UPDATE SET restock_notification_mode = 'off'")
            await conn.execute("INSERT INTO product_restock_subscriptions (user_id, item_id, status, attempts, notification_pending) VALUES (888001, 701, 'active', 5, false)")
        finally:
            await conn.close()

        # 2. Stamp the database back to c7d8e9f0a1b2
        _run_alembic(test_url, "stamp", "c7d8e9f0a1b2")

        # 3. Inject supported schema drift (create legacy index, index with INCLUDE, correct-looking constraint with NOT VALID, server default)
        conn = await asyncpg.connect(conn_url)
        try:
            await conn.execute("CREATE INDEX ix_restock_sub_pending ON product_restock_subscriptions (notification_pending)")
            await conn.execute("DROP INDEX ix_restock_sub_status_pending")
            await conn.execute("CREATE INDEX ix_restock_sub_status_pending ON product_restock_subscriptions (status, notification_pending) INCLUDE (attempts)")

            await conn.execute("ALTER TABLE goods ALTER COLUMN restock_notification_mode SET DEFAULT 'automatic'")

            await conn.execute("ALTER TABLE goods DROP CONSTRAINT ck_goods_restock_mode")
            # Create correct-looking named constraint with NOT VALID
            await conn.execute("ALTER TABLE goods ADD CONSTRAINT ck_goods_restock_mode CHECK (restock_notification_mode IN ('off', 'manual', 'automatic')) NOT VALID")

            await conn.execute("ALTER TABLE store_settings DROP CONSTRAINT ck_store_settings_restock_mode")
            # Create constraint that contains all 3 keywords but also extra value NOT VALID
            await conn.execute("ALTER TABLE store_settings ADD CONSTRAINT ck_store_settings_restock_mode CHECK (restock_notification_mode IN ('off', 'manual', 'automatic', 'extra')) NOT VALID")
        finally:
            await conn.close()

        # 4. Run upgrade e955edac91f3 again
        _run_alembic(test_url, "upgrade", "e955edac91f3")

        # 5. Verify exact convergence without losing valid configured values
        conn = await asyncpg.connect(conn_url)
        try:
            settings_mode = await conn.fetchval("SELECT restock_notification_mode FROM store_settings WHERE id = 1")
            assert settings_mode == "off", "Valid global mode 'off' was lost on re-entry"

            goods_mode = await conn.fetchval("SELECT restock_notification_mode FROM goods WHERE id = 701")
            assert goods_mode == "automatic", "Valid goods mode 'automatic' was lost on re-entry"

            # Check constraints re-validated
            chk = await conn.fetch(
                "SELECT conname, convalidated, pg_get_constraintdef(c.oid) as def "
                "FROM pg_constraint c "
                "JOIN pg_class t ON c.conrelid = t.oid "
                "WHERE c.conname IN ('ck_store_settings_restock_mode', 'ck_goods_restock_mode')"
            )
            chk_dict = {c['conname']: c for c in chk}
            assert chk_dict['ck_goods_restock_mode']['convalidated'] is True
            assert chk_dict['ck_store_settings_restock_mode']['convalidated'] is True
            assert 'extra' not in chk_dict['ck_store_settings_restock_mode']['def']

            # Goods server default removed
            g_def = await conn.fetchval(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_name = 'goods' AND column_name = 'restock_notification_mode'"
            )
            assert g_def is None

            # Legacy index dropped
            sub_count = await conn.fetchval("SELECT count(*) FROM pg_class WHERE relname = 'ix_restock_sub_pending'")
            assert sub_count == 0, "Legacy index was not dropped on re-entry"

            # Index recreated with exact 2 attributes
            idx_atts = await conn.fetchrow(
                "SELECT ix.indnatts, ix.indnkeyatts FROM pg_index ix "
                "JOIN pg_class i ON i.oid = ix.indexrelid "
                "WHERE i.relname = 'ix_restock_sub_status_pending'"
            )
            assert idx_atts['indnatts'] == 2
            assert idx_atts['indnkeyatts'] == 2
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_migration_normalizes_null_and_invalid_global_mode_to_manual(safe_database_url):
    async with isolated_test_database(safe_database_url) as test_url:
        _run_alembic(test_url, "upgrade", "c7d8e9f0a1b2")
        conn_url = test_url.replace("postgresql+asyncpg://", "postgresql://")
        conn = await asyncpg.connect(conn_url)
        try:
            await conn.execute("INSERT INTO store_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING")
            await conn.execute("ALTER TABLE store_settings ADD COLUMN IF NOT EXISTS restock_notification_mode VARCHAR(20)")
            await conn.execute("UPDATE store_settings SET restock_notification_mode = 'garbage_val' WHERE id = 1")
            # A named constraint blocking manual
            await conn.execute("ALTER TABLE store_settings ADD CONSTRAINT ck_store_settings_restock_mode CHECK (restock_notification_mode IN ('garbage_val', 'off')) NOT VALID")
        finally:
            await conn.close()

        _run_alembic(test_url, "upgrade", "e955edac91f3")

        conn = await asyncpg.connect(conn_url)
        try:
            settings_mode = await conn.fetchval("SELECT restock_notification_mode FROM store_settings WHERE id = 1")
            assert settings_mode == "manual", f"Expected invalid global mode normalized to 'manual', got {settings_mode}"
        finally:
            await conn.close()


# 5. PostgreSQL defaults
@pytest.mark.asyncio
async def test_postgresql_defaults(safe_database_url):
    async with isolated_test_database(safe_database_url) as test_url:
        _run_alembic(test_url, "upgrade", "e955edac91f3")
        conn_url = test_url.replace("postgresql+asyncpg://", "postgresql://")
        conn = await asyncpg.connect(conn_url)
        try:
            await conn.execute("INSERT INTO roles (id, name, permissions, \"default\") VALUES (1, 'USER', 1, true) ON CONFLICT (id) DO NOTHING")
            await conn.execute("INSERT INTO users (telegram_id, role_id, balance) VALUES (888002, 1, 0)")
            await conn.execute("INSERT INTO categories (id, name) VALUES (1, 'DefCat')")

            # StoreSettings default
            await conn.execute("INSERT INTO store_settings (id) VALUES (1)")
            mode = await conn.fetchval("SELECT restock_notification_mode FROM store_settings WHERE id = 1")
            assert mode == "manual"

            # Goods default (NULL)
            await conn.execute("INSERT INTO goods (id, name, price, description, category_id) VALUES (778, 'DefProd', 10, 'desc', 1)")
            g_mode = await conn.fetchval("SELECT restock_notification_mode FROM goods WHERE id = 778")
            assert g_mode is None

            # ProductRestockSubscription default (False)
            await conn.execute("INSERT INTO product_restock_subscriptions (user_id, item_id, status, attempts) VALUES (888002, 778, 'active', 0)")
            pending = await conn.fetchval(
                "SELECT notification_pending FROM product_restock_subscriptions WHERE user_id = 888002 AND item_id = 778"
            )
            assert pending is False
        finally:
            await conn.close()


# 6. Upgrade -> Downgrade -> Upgrade
@pytest.mark.asyncio
async def test_upgrade_downgrade_upgrade(safe_database_url):
    async with isolated_test_database(safe_database_url) as test_url:
        _run_alembic(test_url, "upgrade", "e955edac91f3")
        conn_url = test_url.replace("postgresql+asyncpg://", "postgresql://")

        # Downgrade to parent
        _run_alembic(test_url, "downgrade", "c7d8e9f0a1b2")
        conn = await asyncpg.connect(conn_url)
        try:
            ss_col = await conn.fetchval(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'store_settings' AND column_name = 'restock_notification_mode'"
            )
            assert ss_col is None

            goods_col = await conn.fetchval(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'goods' AND column_name = 'restock_notification_mode'"
            )
            assert goods_col is None

            sub_col = await conn.fetchval(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'product_restock_subscriptions' AND column_name = 'notification_pending'"
            )
            assert sub_col is None

            idx = await conn.fetchval(
                "SELECT indexname FROM pg_indexes WHERE indexname = 'ix_restock_sub_status_pending'"
            )
            assert idx is None
        finally:
            await conn.close()

        # Re-upgrade to e955edac91f3
        _run_alembic(test_url, "upgrade", "e955edac91f3")
        conn = await asyncpg.connect(conn_url)
        try:
            ss_col = await conn.fetchval(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'store_settings' AND column_name = 'restock_notification_mode'"
            )
            assert ss_col == "restock_notification_mode"
        finally:
            await conn.close()


# 7. Global constraint rejection
@pytest.mark.asyncio
async def test_global_constraint_rejection(pg_session: AsyncSession):
    with pytest.raises(Exception):
        async with pg_session.begin_nested():
            await pg_session.execute(text(
                "UPDATE store_settings SET restock_notification_mode = 'invalid' WHERE id = 1"
            ))

    with pytest.raises(Exception):
        async with pg_session.begin_nested():
            await pg_session.execute(text(
                "UPDATE store_settings SET restock_notification_mode = 'inherit' WHERE id = 1"
            ))

    with pytest.raises(Exception):
        async with pg_session.begin_nested():
            await pg_session.execute(text(
                "UPDATE store_settings SET restock_notification_mode = NULL WHERE id = 1"
            ))


# 8. Product NULL acceptance
@pytest.mark.asyncio
async def test_product_null_acceptance(pg_session: AsyncSession):
    cat = Categories(name="NullAcceptCat")
    pg_session.add(cat)
    await pg_session.flush()

    prod = Goods(name="ProdNull", price=100, description="desc", category_id=cat.id, restock_notification_mode=None)
    pg_session.add(prod)
    await pg_session.commit()

    val = (await pg_session.execute(
        select(Goods.restock_notification_mode).where(Goods.id == prod.id)
    )).scalar_one_or_none()
    assert val is None

    prod.restock_notification_mode = "manual"
    await pg_session.commit()
    prod.restock_notification_mode = None
    await pg_session.commit()

    val = (await pg_session.execute(
        select(Goods.restock_notification_mode).where(Goods.id == prod.id)
    )).scalar_one_or_none()
    assert val is None


# 9. Product "inherit" database constraint rejection
@pytest.mark.asyncio
async def test_product_inherit_database_rejection(pg_session: AsyncSession):
    cat = Categories(name="InheritRejectCat")
    pg_session.add(cat)
    await pg_session.flush()
    prod = Goods(name="ProdRejectInherit", price=100, description="desc", category_id=cat.id)
    pg_session.add(prod)
    await pg_session.commit()

    with pytest.raises(Exception):
        async with pg_session.begin_nested():
            await pg_session.execute(text(
                f"UPDATE goods SET restock_notification_mode = 'inherit' WHERE id = {prod.id}"
            ))


# 10. Unknown product-mode database constraint rejection
@pytest.mark.asyncio
async def test_unknown_product_mode_database_rejection(pg_session: AsyncSession):
    cat = Categories(name="UnknownRejectCat")
    pg_session.add(cat)
    await pg_session.flush()
    prod = Goods(name="ProdRejectUnknown", price=100, description="desc", category_id=cat.id)
    pg_session.add(prod)
    await pg_session.commit()

    with pytest.raises(Exception):
        async with pg_session.begin_nested():
            await pg_session.execute(text(
                f"UPDATE goods SET restock_notification_mode = 'unknown_val' WHERE id = {prod.id}"
            ))


# 11. Notification_pending NOT NULL and default
@pytest.mark.asyncio
async def test_notification_pending_not_null_and_default(pg_session: AsyncSession):
    now = datetime.datetime.now(datetime.timezone.utc)
    user = User(telegram_id=888100, role_id=1, balance=0, registration_date=now)
    cat = Categories(name="PendingCat")
    pg_session.add_all([user, cat])
    await pg_session.flush()
    prod = Goods(name="PendingProd", price=50, description="desc", category_id=cat.id)
    pg_session.add(prod)
    await pg_session.flush()

    sub = ProductRestockSubscription(user_id=user.telegram_id, item_id=prod.id)
    pg_session.add(sub)
    await pg_session.commit()

    val = (await pg_session.execute(
        select(ProductRestockSubscription.notification_pending).where(
            ProductRestockSubscription.id == sub.id
        )
    )).scalar_one()
    assert val is False

    with pytest.raises(Exception):
        async with pg_session.begin_nested():
            await pg_session.execute(text(
                f"UPDATE product_restock_subscriptions SET notification_pending = NULL WHERE id = {sub.id}"
            ))


# 12. Approved index contract ix_restock_sub_status_pending
@pytest.mark.asyncio
async def test_approved_index_contract_ix_restock_sub_status_pending(pg_session: AsyncSession):
    idx_def = (await pg_session.execute(text(
        "SELECT indexdef FROM pg_indexes "
        "WHERE tablename = 'product_restock_subscriptions' AND indexname = 'ix_restock_sub_status_pending'"
    ))).scalar_one_or_none()
    assert idx_def is not None, "Index ix_restock_sub_status_pending must exist"
    assert "status" in idx_def, "Index must contain status column"
    assert "notification_pending" in idx_def, "Index must contain notification_pending column"
    assert "WHERE" not in idx_def.upper(), "Index must be standard non-partial matching contract"


# 13. Complete effective-mode matrix (pure resolver)
def test_complete_effective_mode_matrix():
    assert resolve_effective_mode("off", None) == "off"
    assert resolve_effective_mode("off", "inherit") == "off"
    assert resolve_effective_mode("off", "") == "off"
    assert resolve_effective_mode("off", "off") == "off"
    assert resolve_effective_mode("off", "manual") == "off"
    assert resolve_effective_mode("off", "automatic") == "off"

    assert resolve_effective_mode("manual", None) == "manual"
    assert resolve_effective_mode("manual", "inherit") == "manual"
    assert resolve_effective_mode("manual", "") == "manual"
    assert resolve_effective_mode("manual", "off") == "off"
    assert resolve_effective_mode("manual", "manual") == "manual"
    assert resolve_effective_mode("manual", "automatic") == "automatic"

    assert resolve_effective_mode("automatic", None) == "automatic"
    assert resolve_effective_mode("automatic", "inherit") == "automatic"
    assert resolve_effective_mode("automatic", "") == "automatic"
    assert resolve_effective_mode("automatic", "off") == "off"
    assert resolve_effective_mode("automatic", "manual") == "manual"
    assert resolve_effective_mode("automatic", "automatic") == "automatic"

    invalid_cases = [
        ("invalid", "manual"),
        ("manual", "invalid"),
        ("invalid", None),
        ("off", "invalid"),
        (None, "manual"),
        ("", "manual"),
    ]
    for g_mode, p_mode in invalid_cases:
        with pytest.raises(ValueError):
            resolve_effective_mode(g_mode, p_mode)


# 14. Product input normalization: 'inherit' persists as SQL NULL
@pytest.mark.asyncio
async def test_product_input_normalization_inherit_persists_sql_null(pg_session: AsyncSession):
    cat = Categories(name="InheritNormCat")
    pg_session.add(cat)
    await pg_session.flush()
    prod = Goods(name="NormInheritProd", price=50, description="desc", category_id=cat.id, restock_notification_mode="manual")
    pg_session.add(prod)
    await pg_session.commit()

    service = RestockSettingsService()
    persisted = await service.update_product_mode(prod.id, "inherit")
    assert persisted is None

    val = (await pg_session.execute(
        select(Goods.restock_notification_mode).where(Goods.id == prod.id)
    )).scalar_one_or_none()
    assert val is None


# 15. Product input normalization: '' persists as SQL NULL
@pytest.mark.asyncio
async def test_product_input_normalization_empty_string_persists_sql_null(pg_session: AsyncSession):
    cat = Categories(name="EmptyNormCat")
    pg_session.add(cat)
    await pg_session.flush()
    prod = Goods(name="NormEmptyProd", price=50, description="desc", category_id=cat.id, restock_notification_mode="manual")
    pg_session.add(prod)
    await pg_session.commit()

    service = RestockSettingsService()
    persisted = await service.update_product_mode(prod.id, "")
    assert persisted is None

    val = (await pg_session.execute(
        select(Goods.restock_notification_mode).where(Goods.id == prod.id)
    )).scalar_one_or_none()
    assert val is None


# 16. Invalid non-empty product inputs raise ValueError with zero mutation
@pytest.mark.asyncio
async def test_invalid_non_empty_product_input_raises_value_error_zero_mutation(pg_session: AsyncSession):
    cat = Categories(name="ZeroMutCat")
    pg_session.add(cat)
    await pg_session.flush()
    prod = Goods(name="ZeroMutProd", price=50, description="desc", category_id=cat.id, restock_notification_mode="manual")
    pg_session.add(prod)
    await pg_session.commit()

    service = RestockSettingsService()

    with pytest.raises(ValueError, match="Invalid product restock mode"):
        await service.update_product_mode(prod.id, "invalid_product")

    with pytest.raises(ValueError, match="Invalid product restock mode"):
        await service.update_product_mode(prod.id, "inherit_typo")

    prod_mode = (await pg_session.execute(
        select(Goods.restock_notification_mode).where(Goods.id == prod.id)
    )).scalar_one()
    assert prod_mode == "manual"


# 17. Invalid global mode input raises ValueError with zero mutation
@pytest.mark.asyncio
async def test_invalid_global_mode_input_raises_value_error_zero_mutation(pg_session: AsyncSession):
    service = RestockSettingsService()

    with pytest.raises(ValueError, match="Invalid global restock mode"):
        await service.update_global_mode("invalid_global")

    with pytest.raises(ValueError, match="Invalid global restock mode"):
        await service.update_global_mode("")

    with pytest.raises(ValueError, match="Invalid global restock mode"):
        await service.update_global_mode("inherit")

    global_mode = (await pg_session.execute(
        select(StoreSettings.restock_notification_mode).where(StoreSettings.id == 1)
    )).scalar_one()
    assert global_mode == "manual"


# 18. Missing-product rejection
@pytest.mark.asyncio
async def test_missing_product_rejection(pg_session: AsyncSession):
    service = RestockSettingsService()
    non_existent_id = 999999

    with pytest.raises(ProductNotFoundError):
        await service.get_effective_mode(non_existent_id)

    with pytest.raises(ProductNotFoundError):
        await service.update_product_mode(non_existent_id, "manual")


# 19. Service public mutation return values
@pytest.mark.asyncio
async def test_service_public_mutation_return_values(pg_session: AsyncSession):
    cat = Categories(name="ReturnValCat")
    pg_session.add(cat)
    await pg_session.flush()
    prod = Goods(name="ReturnValProd", price=50, description="desc", category_id=cat.id)
    pg_session.add(prod)
    await pg_session.commit()

    service = RestockSettingsService()

    res_global = await service.update_global_mode("automatic")
    assert res_global == "automatic"

    res_prod = await service.update_product_mode(prod.id, "manual")
    assert res_prod == "manual"

    res_prod_null = await service.update_product_mode(prod.id, "inherit")
    assert res_prod_null is None

    eff = await service.get_effective_mode(prod.id)
    assert eff == "automatic"


# 20. Internal mutation helpers accept session and never commit
@pytest.mark.asyncio
async def test_internal_mutation_helpers_accept_session_and_never_commit(pg_session: AsyncSession):
    cat = Categories(name="HelperCat")
    pg_session.add(cat)
    await pg_session.flush()
    prod = Goods(name="HelperProd", price=50, description="desc", category_id=cat.id)
    pg_session.add(prod)
    await pg_session.commit()
    prod_id = prod.id

    # Call internal helper with active session
    ret_global = await _apply_global_mode_mutation(pg_session, "off")
    assert ret_global == "off"

    ret_prod = await _apply_product_mode_mutation(pg_session, prod_id, "manual")
    assert ret_prod == "manual"

    # Roll back pg_session to prove internal helper did not commit
    await pg_session.rollback()

    global_mode = (await pg_session.execute(
        select(StoreSettings.restock_notification_mode).where(StoreSettings.id == 1)
    )).scalar_one()
    assert global_mode == "manual", "Global mode should have rolled back"

    prod_mode = (await pg_session.execute(
        select(Goods.restock_notification_mode).where(Goods.id == prod_id)
    )).scalar_one_or_none()
    assert prod_mode is None, "Product mode should have rolled back"


# 21. Global-off side effects
@pytest.mark.asyncio
async def test_global_off_side_effects(pg_session: AsyncSession):
    now = datetime.datetime.now(datetime.timezone.utc)
    user1 = User(telegram_id=888201, role_id=1, balance=0, registration_date=now)
    user2 = User(telegram_id=888202, role_id=1, balance=0, registration_date=now)
    user3 = User(telegram_id=888203, role_id=1, balance=0, registration_date=now)
    user4 = User(telegram_id=888204, role_id=1, balance=0, registration_date=now)
    cat = Categories(name="GlobalOffCat")
    pg_session.add_all([user1, user2, user3, user4, cat])
    await pg_session.flush()

    prod1 = Goods(name="GOffProd1", price=100, description="desc", category_id=cat.id)
    prod2 = Goods(name="GOffProd2", price=200, description="desc", category_id=cat.id)
    pg_session.add_all([prod1, prod2])
    await pg_session.flush()

    sub1 = ProductRestockSubscription(
        user_id=user1.telegram_id, item_id=prod1.id,
        notification_pending=True, status="processing",
        processing_started_at=now, attempts=1
    )
    sub2 = ProductRestockSubscription(
        user_id=user2.telegram_id, item_id=prod2.id,
        notification_pending=True, status="processing",
        processing_started_at=now, attempts=2
    )
    sub3 = ProductRestockSubscription(
        user_id=user3.telegram_id, item_id=prod1.id,
        notification_pending=True, status="active",
        attempts=0
    )
    sub4 = ProductRestockSubscription(
        user_id=user4.telegram_id, item_id=prod2.id,
        notification_pending=False, status="completed",
        attempts=1
    )
    pg_session.add_all([sub1, sub2, sub3, sub4])
    await pg_session.commit()

    service = RestockSettingsService()
    res = await service.update_global_mode("off")
    assert res == "off"

    await pg_session.refresh(sub1)
    await pg_session.refresh(sub2)
    await pg_session.refresh(sub3)
    await pg_session.refresh(sub4)

    assert sub1.notification_pending is False
    assert sub1.status == "active"
    assert sub1.processing_started_at is None
    assert sub1.attempts == 1

    assert sub2.notification_pending is False
    assert sub2.status == "active"
    assert sub2.processing_started_at is None
    assert sub2.attempts == 2

    assert sub3.notification_pending is False
    assert sub3.status == "active"
    assert sub3.attempts == 0

    assert sub4.notification_pending is False
    assert sub4.status == "completed"
    assert sub4.attempts == 1


# 22. Product-off scoped side effects
@pytest.mark.asyncio
async def test_product_off_scoped_side_effects(pg_session: AsyncSession):
    now = datetime.datetime.now(datetime.timezone.utc)
    user1 = User(telegram_id=888301, role_id=1, balance=0, registration_date=now)
    user2 = User(telegram_id=888302, role_id=1, balance=0, registration_date=now)
    cat = Categories(name="ProdOffCat")
    pg_session.add_all([user1, user2, cat])
    await pg_session.flush()

    prod_a = Goods(name="ScopedProdA", price=10, description="desc", category_id=cat.id, restock_notification_mode="manual")
    prod_b = Goods(name="ScopedProdB", price=20, description="desc", category_id=cat.id, restock_notification_mode="manual")
    pg_session.add_all([prod_a, prod_b])
    await pg_session.flush()

    sub_a = ProductRestockSubscription(
        user_id=user1.telegram_id, item_id=prod_a.id,
        notification_pending=True, status="processing",
        processing_started_at=now, attempts=1
    )
    sub_b = ProductRestockSubscription(
        user_id=user2.telegram_id, item_id=prod_b.id,
        notification_pending=True, status="processing",
        processing_started_at=now, attempts=3
    )
    pg_session.add_all([sub_a, sub_b])
    await pg_session.commit()

    service = RestockSettingsService()
    res = await service.update_product_mode(prod_a.id, "off")
    assert res == "off"

    await pg_session.refresh(sub_a)
    await pg_session.refresh(sub_b)

    assert sub_a.notification_pending is False
    assert sub_a.status == "active"
    assert sub_a.processing_started_at is None
    assert sub_a.attempts == 1

    assert sub_b.notification_pending is True
    assert sub_b.status == "processing"
    assert sub_b.processing_started_at is not None
    assert sub_b.attempts == 3


# 23. Attempts remain unchanged on mode changes
@pytest.mark.asyncio
async def test_attempts_remain_unchanged(pg_session: AsyncSession):
    now = datetime.datetime.now(datetime.timezone.utc)
    user = User(telegram_id=888401, role_id=1, balance=0, registration_date=now)
    cat = Categories(name="AttemptsCat")
    pg_session.add_all([user, cat])
    await pg_session.flush()

    prod = Goods(name="AttemptsProd", price=100, description="desc", category_id=cat.id)
    pg_session.add(prod)
    await pg_session.flush()

    sub = ProductRestockSubscription(
        user_id=user.telegram_id, item_id=prod.id,
        notification_pending=True, status="processing",
        attempts=7
    )
    pg_session.add(sub)
    await pg_session.commit()

    service = RestockSettingsService()
    await service.update_global_mode("off")

    await pg_session.refresh(sub)
    assert sub.attempts == 7


# 24. Transition from Off produces no retroactive authorization
@pytest.mark.asyncio
async def test_off_transition_produces_no_retroactive_authorization(pg_session: AsyncSession):
    now = datetime.datetime.now(datetime.timezone.utc)
    user = User(telegram_id=888501, role_id=1, balance=0, registration_date=now)
    cat = Categories(name="NoAuthCat")
    pg_session.add_all([user, cat])
    await pg_session.flush()

    prod = Goods(name="NoAuthProd", price=100, description="desc", category_id=cat.id, restock_notification_mode="off")
    pg_session.add(prod)
    await pg_session.flush()

    sub = ProductRestockSubscription(
        user_id=user.telegram_id, item_id=prod.id,
        notification_pending=False, status="active"
    )
    pg_session.add(sub)
    await pg_session.commit()

    service = RestockSettingsService()

    await service.update_product_mode(prod.id, "manual")
    await pg_session.refresh(sub)
    assert sub.notification_pending is False
    assert sub.status == "active"

    await service.update_product_mode(prod.id, "automatic")
    await pg_session.refresh(sub)
    assert sub.notification_pending is False
    assert sub.status == "active"

    await service.update_product_mode(prod.id, "inherit")
    await pg_session.refresh(sub)
    assert sub.notification_pending is False
    assert sub.status == "active"

    await service.update_global_mode("off")
    await service.update_global_mode("manual")
    await pg_session.refresh(sub)
    assert sub.notification_pending is False
    assert sub.status == "active"


# 25. Real rollback test: failure injected at commit boundary after flush
@pytest.mark.asyncio
async def test_injected_transaction_failure_at_commit_boundary_rolls_back(pg_session: AsyncSession, pg_test_env: str):
    now = datetime.datetime.now(datetime.timezone.utc)
    user = User(telegram_id=888601, role_id=1, balance=0, registration_date=now)
    cat = Categories(name="RollbackCat")
    pg_session.add_all([user, cat])
    await pg_session.flush()

    prod = Goods(name="RollbackProd", price=100, description="desc", category_id=cat.id, restock_notification_mode="manual")
    pg_session.add(prod)
    await pg_session.flush()

    sub = ProductRestockSubscription(
        user_id=user.telegram_id, item_id=prod.id,
        notification_pending=True, status="processing",
        processing_started_at=now, attempts=3
    )
    pg_session.add(sub)
    await pg_session.commit()

    service = RestockSettingsService()

    commit_attempts = 0
    rollback_count = 0
    orig_rollback = AsyncSession.rollback

    async def failing_commit(self, *args, **kwargs):
        nonlocal commit_attempts
        commit_attempts += 1
        # Changes have been executed by real mutation helper; flush changes to database connection
        await self.flush()
        # Fail exactly at the commit boundary after flush
        raise RuntimeError("Injected atomic commit failure at boundary")

    async def counting_rollback(self, *args, **kwargs):
        nonlocal rollback_count
        rollback_count += 1
        return await orig_rollback(self, *args, **kwargs)

    with patch.object(AsyncSession, "commit", failing_commit), \
         patch.object(AsyncSession, "rollback", counting_rollback):
        with pytest.raises(RuntimeError, match="Injected atomic commit failure at boundary"):
            await service.update_global_mode("off")

    assert commit_attempts == 1, f"Expected 1 commit attempt, got {commit_attempts}"
    assert rollback_count == 1, f"Expected exactly 1 rollback, got {rollback_count}"

    # Verify using a fresh independent PostgreSQL session that both the mode and all side effects rolled back
    fresh_engine = create_async_engine(pg_test_env, echo=False)
    fresh_factory = async_sessionmaker(bind=fresh_engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with fresh_factory() as fresh_session:
            db_mode = (await fresh_session.execute(
                select(StoreSettings.restock_notification_mode).where(StoreSettings.id == 1)
            )).scalar_one()
            assert db_mode == "manual", f"Expected mode rolled back to 'manual', got '{db_mode}'"

            fresh_sub = (await fresh_session.execute(
                select(ProductRestockSubscription).where(
                    ProductRestockSubscription.user_id == user.telegram_id,
                    ProductRestockSubscription.item_id == prod.id
                )
            )).scalar_one()
            assert fresh_sub.notification_pending is True, "notification_pending was not rolled back"
            assert fresh_sub.status == "processing", "status was not rolled back"
            assert fresh_sub.processing_started_at is not None, "processing_started_at was not rolled back"
            assert fresh_sub.attempts == 3, "attempts changed unexpectedly"
    finally:
        await fresh_engine.dispose()


# 26. Real PostgreSQL concurrency and authoritative row locking
@pytest.mark.asyncio
async def test_postgresql_concurrency_and_authoritative_row_locking(pg_session: AsyncSession, pg_test_env: str):
    # Ensure row id=1 and row id=2 exist with manual mode
    await pg_session.execute(text(
        "INSERT INTO store_settings (id, restock_notification_mode) VALUES (2, 'manual') "
        "ON CONFLICT (id) DO UPDATE SET restock_notification_mode = 'manual'"
    ))
    await pg_session.execute(text(
        "UPDATE store_settings SET restock_notification_mode = 'manual' WHERE id = 1"
    ))
    await pg_session.commit()

    conn_url = pg_test_env.replace("postgresql+asyncpg://", "postgresql://")
    conn_a = await asyncpg.connect(conn_url)
    tr_a = conn_a.transaction()
    await tr_a.start()
    task_b = None
    try:
        # Session A locks StoreSettings id=1 with FOR UPDATE
        row1 = await conn_a.fetchrow("SELECT id, restock_notification_mode FROM store_settings WHERE id = 1 FOR UPDATE")
        assert row1["id"] == 1

        service = RestockSettingsService()

        # Session B attempts the global update; it must block on row id=1
        task_b = asyncio.create_task(service.update_global_mode("off"))

        # Wait until task_b is definitely blocked on the database
        conn_check = await asyncpg.connect(conn_url)
        try:
            for _ in range(50):
                is_waiting = await conn_check.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM pg_locks WHERE granted = false)"
                )
                if is_waiting:
                    break
                await asyncio.sleep(0.1)
            else:
                assert False, "Session B did not block on row lock"

            assert not task_b.done(), "Session B should be blocked waiting for row lock on StoreSettings id=1"

            # Verify row id=2 was not used or mutated as fallback
            row2_mode = await conn_check.fetchval("SELECT restock_notification_mode FROM store_settings WHERE id = 2")
            assert row2_mode == "manual", "Row id=2 must never be modified"
        finally:
            await conn_check.close()

        # Release Session A's lock
        await tr_a.commit()

        # After releasing id=1, Session B completes
        persisted = await asyncio.wait_for(task_b, timeout=5.0)
        assert persisted == "off"

        # Verify row id=1 was updated to off, and row id=2 remains manual
        conn_final = await asyncpg.connect(conn_url)
        try:
            final_row1 = await conn_final.fetchval("SELECT restock_notification_mode FROM store_settings WHERE id = 1")
            final_row2 = await conn_final.fetchval("SELECT restock_notification_mode FROM store_settings WHERE id = 2")
            assert final_row1 == "off"
            assert final_row2 == "manual", "Row id=2 must never be used as authoritative settings row"
        finally:
            await conn_final.close()
    finally:
        # Cleanup cancellation-safe: suppress only expected already-finished transaction cleanup conditions
        try:
            await tr_a.rollback()
        except (asyncpg.InterfaceError, asyncpg.InvalidTransactionStateError):
            pass
        if task_b and not task_b.done():
            task_b.cancel()
            try:
                await task_b
            except asyncio.CancelledError:
                pass
        await conn_a.close()



# 27. StoreSettings row id=2 is never used as authoritative row when row 1 is missing
@pytest.mark.asyncio
async def test_storesettings_row_2_never_authoritative_when_row_1_missing(pg_session: AsyncSession):
    await pg_session.execute(text("DELETE FROM store_settings WHERE id = 1"))
    await pg_session.execute(text(
        "INSERT INTO store_settings (id, restock_notification_mode) VALUES (2, 'manual') "
        "ON CONFLICT (id) DO UPDATE SET restock_notification_mode = 'manual'"
    ))
    await pg_session.commit()

    service = RestockSettingsService()

    with pytest.raises(StoreSettingsNotFoundError):
        await service.update_global_mode("off")

    row2_mode = (await pg_session.execute(
        select(StoreSettings.restock_notification_mode).where(StoreSettings.id == 2)
    )).scalar_one()
    assert row2_mode == "manual", "Row id=2 must never be used as authoritative settings row"


# 28. SQLAdmin GoodsAdmin form cannot edit restock_notification_mode
def test_sqladmin_goods_admin_cannot_edit_restock_notification_mode():
    from bot.web.admin import GoodsAdmin

    col_names = [c if isinstance(c, str) else getattr(c, "key", getattr(c, "name", str(c))) for c in GoodsAdmin.form_columns]
    assert "restock_notification_mode" not in col_names


# 29. SQLAdmin StoreSettingsAdmin form cannot edit restock_notification_mode
def test_sqladmin_storesettings_admin_cannot_edit_restock_notification_mode():
    from bot.web.admin import StoreSettingsAdmin

    col_names = [c if isinstance(c, str) else getattr(c, "key", getattr(c, "name", str(c))) for c in StoreSettingsAdmin.form_columns]
    assert "restock_notification_mode" not in col_names


# 30. ProductRestockSubscriptionAdmin remains read-only
def test_product_restock_subscription_admin_is_read_only():
    from bot.web.admin import ProductRestockSubscriptionAdmin

    assert ProductRestockSubscriptionAdmin.can_create is False
    assert ProductRestockSubscriptionAdmin.can_edit is False
    assert ProductRestockSubscriptionAdmin.can_delete is False
