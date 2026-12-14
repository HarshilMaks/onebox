"""Migration regression coverage for converting stored JSON null credentials to SQL NULL."""
from __future__ import annotations

import json
import os
import uuid

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from server.config import settings

JSON_NULL_USER = "11111111-1111-1111-1111-111111111111"
CREDENTIAL_USER = "22222222-2222-2222-2222-222222222222"
SQL_NULL_USER = "33333333-3333-3333-3333-333333333333"
PREVIOUS_HEAD = "f5a3c9d8e271"


@pytest.mark.asyncio
async def test_json_null_credentials_become_sql_null_and_real_credentials_are_kept(monkeypatch):
    configured = make_url(os.environ["DATABASE_URL"])
    database_name = f"onebox_token_null_{uuid.uuid4().hex}"
    admin_url = configured.set(drivername="postgresql+asyncpg", database="postgres")
    admin_dsn = admin_url.render_as_string(hide_password=False).replace(
        "postgresql+asyncpg://", "postgresql://", 1
    )
    database_url = configured.set(database=database_name)
    try:
        admin = await asyncpg.connect(admin_dsn)
    except Exception as exc:
        pytest.skip(f"disposable PostgreSQL database is unavailable: {exc}")

    try:
        await admin.execute(f'CREATE DATABASE "{database_name}"')
        monkeypatch.setattr(settings, "DATABASE_URL", database_url.render_as_string(hide_password=False))
        alembic_config = Config("alembic.ini")
        command.upgrade(alembic_config, PREVIOUS_HEAD)

        engine = create_async_engine(database_url)
        async with engine.begin() as db:
            await db.execute(
                text(
                    f"""
                    INSERT INTO onebox_tokens (user_id, token_json, connection_status) VALUES
                        ('{JSON_NULL_USER}', 'null'::json, 'reconnect_required'),
                        ('{CREDENTIAL_USER}', '{{"refresh_token": "kept"}}'::json, 'reconnect_required'),
                        ('{SQL_NULL_USER}', NULL, 'reconnect_required')
                    """
                )
            )
        await engine.dispose()

        command.upgrade(alembic_config, "head")
        engine = create_async_engine(database_url)
        async with engine.connect() as db:
            rows = (
                await db.execute(
                    text(
                        """
                        SELECT user_id::text AS user_id,
                               token_json IS NULL AS is_sql_null,
                               token_json::text AS token_text
                        FROM onebox_tokens
                        ORDER BY user_id
                        """
                    )
                )
            ).all()
        await engine.dispose()

        assert [(row.user_id, row.is_sql_null) for row in rows] == [
            (JSON_NULL_USER, True),
            (CREDENTIAL_USER, False),
            (SQL_NULL_USER, True),
        ]
        assert json.loads(rows[1].token_text) == {"refresh_token": "kept"}
        command.downgrade(alembic_config, PREVIOUS_HEAD)
    finally:
        await admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1 AND pid <> pg_backend_pid()",
            database_name,
        )
        await admin.execute(f'DROP DATABASE IF EXISTS "{database_name}"')
        await admin.close()
