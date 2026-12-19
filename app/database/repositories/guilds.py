from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.database.repositories.base import BaseRepository

if TYPE_CHECKING:
    from collections.abc import Iterable

    import asyncpg

__all__ = (
    'AdminRepository',
    'GuildsRepository',
)


# -- Guilds (config, sentinel, plonks, command toggles) ------------------


class GuildsRepository(BaseRepository):
    """Data access for the per-guild configuration tables.

    Covers ``guild_config`` and ``guild_sentinel`` as well as the ignore list
    (``plonks``) and per-channel command toggles (``command_config``). The methods
    return raw records and scalars; mapping them onto the
    :class:`~app.database.base.GuildConfig` / :class:`~app.database.base.Sentinel`
    domain objects (and caching the result) is left to :class:`~app.database.base.Database`.
    """

    # -- guild_config -----------------------------------------------------

    async def get_music_panels(self) -> list[asyncpg.Record]:
        """Every guild's music panel channel and message."""
        query = """
            SELECT id, music_panel_channel_id, music_panel_message_id
            FROM guild_config
            WHERE music_panel_channel_id IS NOT NULL AND music_panel_message_id IS NOT NULL;
        """
        return await self.fetch(query)

    async def get_config_record(self, guild_id: int) -> asyncpg.Record:
        """Fetches the config row for a guild, inserting a default row if absent."""
        record = await self.fetchrow("SELECT * FROM guild_config WHERE id=$1;", guild_id)
        if record is not None:
            return record
        # Upsert, not a plain INSERT: two concurrent first lookups would otherwise race to a UniqueViolation.
        return await self.fetchrow(
            "INSERT INTO guild_config (id) VALUES ($1) ON CONFLICT (id) DO UPDATE SET id = EXCLUDED.id RETURNING *;",
            guild_id)

    async def delete_config(self, guild_id: int) -> None:
        """Deletes the config row for a guild (e.g. when the bot leaves it)."""
        await self.execute("DELETE FROM guild_config WHERE id = $1;", guild_id)
        # Otherwise a rejoin is served the deleted row from cache, and its updates match no row.
        self.invalidate_cache("guild_config_changed", guild_id)
        self.invalidate_cache("ai_config_changed", guild_id)

    # -- guild_sentinel -------------------------------------------------

    async def get_sentinel_record(self, guild_id: int) -> asyncpg.Record | None:
        """Fetches the sentinel row for a guild, or ``None`` if none is configured."""
        return await self.fetchrow("SELECT * FROM guild_sentinel WHERE id=$1;", guild_id)

    async def get_sentinel_members(self, guild_id: int) -> list[asyncpg.Record]:
        """Fetches all sentinel member rows for a guild."""
        return await self.fetch("SELECT * FROM guild_sentinel_members WHERE guild_id=$1;", guild_id)

    async def delete_sentinel_members(self, guild_id: int) -> None:
        """Removes all sentinel member rows for a guild."""
        await self.delete_where("guild_sentinel_members", ("guild_id",), (guild_id,))

    async def delete_sentinel_member(self, guild_id: int, user_id: int, *, only_state: str | None = None) -> bool:
        """Removes a single sentinel member row, or only while it is still in ``only_state``.

        Returns whether a row was removed.
        """
        status = await self.execute(
            "DELETE FROM guild_sentinel_members WHERE guild_id = $1 AND user_id = $2 AND ($3::text IS NULL OR state::text = $3);",
            guild_id, user_id, only_state,
        )
        return status == "DELETE 1"

    # A member blocked again before their removal ran goes back to ``pending_add``;
    # one already ``added`` keeps that state, since they still hold the role.
    _HOLD_SENTINEL_MEMBER = """
        INSERT INTO guild_sentinel_members(guild_id, user_id) VALUES ($1, $2)
        ON CONFLICT (guild_id, user_id) DO UPDATE SET state = 'pending_add'
        WHERE guild_sentinel_members.state = 'pending_remove';
    """

    async def insert_sentinel_member(self, guild_id: int, user_id: int) -> None:
        """Queues a member for the lockdown role (see ``_HOLD_SENTINEL_MEMBER``)."""
        await self.execute(self._HOLD_SENTINEL_MEMBER, guild_id, user_id)

    async def insert_sentinel_members_bulk(self, guild_id: int, user_ids: list[int]) -> None:
        """Queues several members for the lockdown role in one transaction."""
        async with self.acquire() as conn, conn.transaction():
            await conn.executemany(self._HOLD_SENTINEL_MEMBER, [(guild_id, uid) for uid in user_ids])

    async def update_sentinel_member_state(
        self, guild_id: int, user_id: int, state: str, *, only_from: str | None = None
    ) -> None:
        """Updates the state of a single sentinel member, or only while it is still ``only_from``."""
        await self.execute(
            "UPDATE guild_sentinel_members SET state = $3"
            " WHERE guild_id = $1 AND user_id = $2 AND ($4::text IS NULL OR state::text = $4);",
            guild_id, user_id, state, only_from,
        )

    async def release_sentinel_member(self, guild_id: int, user_id: int) -> None:
        """Queues the lockdown role's removal for one member, adding the row if they had none
        (a member still wearing the role from an earlier hold)."""
        await self.execute(
            "INSERT INTO guild_sentinel_members(guild_id, user_id, state) VALUES ($1, $2, 'pending_remove')"
            " ON CONFLICT (guild_id, user_id) DO UPDATE SET state = 'pending_remove';",
            guild_id, user_id,
        )

    async def release_sentinel_members(self, guild_id: int) -> None:
        """Queues the lockdown role's removal for every member of a guild still held or about to be."""
        await self.execute(
            "UPDATE guild_sentinel_members SET state = 'pending_remove' WHERE guild_id = $1 AND state <> 'pending_remove';",
            guild_id,
        )

    async def get_queued_sentinel_members(self, guild_id: int) -> list[asyncpg.Record]:
        """The rows of a guild whose lockdown role still has to be given or taken away."""
        return await self.fetch(
            "SELECT user_id, state::text AS state FROM guild_sentinel_members WHERE guild_id = $1 AND state <> 'added';",
            guild_id,
        )

    async def get_sentinel_queue_guild_ids(self) -> list[int]:
        """Every guild with unfinished lockdown-role work, whatever its sentinel flag says."""
        records = await self.fetch("SELECT DISTINCT guild_id FROM guild_sentinel_members WHERE state <> 'added';")
        return [r["guild_id"] for r in records]

    async def upsert_sentinel(self, guild_id: int, fields: dict[str, Any]) -> None:
        """Ensures a sentinel row exists for a guild and updates the given columns.

        ``fields`` keys must be ``guild_sentinel`` column names (callers pass a
        validated allow-list). Invalidates the cached sentinel record afterwards.
        """
        async with self.acquire() as con, con.transaction():
            await con.execute(
                "INSERT INTO guild_sentinel (id) VALUES ($1) ON CONFLICT (id) DO NOTHING;", guild_id)
            if fields:
                set_clause = ", ".join(f'"{col}" = ${i}' for i, col in enumerate(fields, start=2))
                await con.execute(
                    f"UPDATE guild_sentinel SET {set_clause} WHERE id = $1;", guild_id, *fields.values())
        self.invalidate_cache("sentinel_changed", guild_id)

    # -- plonks (ignore list) --------------------------------------------

    async def is_plonked(self, guild_id: int, entity_ids: Iterable[int]) -> bool:
        """Returns whether any of ``entity_ids`` is on the guild's ignore list."""
        return await self.fetchval(
            "SELECT 1 FROM plonks WHERE guild_id=$1 AND entity_id = ANY($2::bigint[]);",
            guild_id, list(entity_ids)) is not None

    async def get_plonks(self, guild_id: int) -> list[asyncpg.Record]:
        """Fetches every ignored entity id for a guild."""
        return await self.fetch("SELECT entity_id FROM plonks WHERE guild_id=$1;", guild_id)

    async def add_plonk(self, guild_id: int, entity_id: int) -> None:
        """Adds a single entity to the guild's ignore list (no-op if already present)."""
        await self.execute(
            "INSERT INTO plonks (guild_id, entity_id) VALUES ($1, $2) ON CONFLICT DO NOTHING;",
            guild_id, entity_id)

    async def bulk_add_plonks(self, guild_id: int, entity_ids: Iterable[int]) -> None:
        """Adds many entities to the guild's ignore list, skipping ones already present."""
        # One statement: the old read-then-COPY raised on duplicate input ids or a concurrent insert.
        await self.execute(
            "INSERT INTO plonks (guild_id, entity_id) SELECT $1, unnest($2::bigint[]) ON CONFLICT DO NOTHING;",
            guild_id, list(entity_ids))

    async def remove_plonks(self, guild_id: int, entity_ids: Iterable[int]) -> None:
        """Removes the given entities from the guild's ignore list."""
        await self.execute(
            "DELETE FROM plonks WHERE guild_id=$1 AND entity_id = ANY($2::bigint[]);",
            guild_id, list(entity_ids))

    async def clear_plonks(self, guild_id: int) -> None:
        """Removes every ignored entity for a guild."""
        await self.execute("DELETE FROM plonks WHERE guild_id=$1;", guild_id)

    # -- command_config (per-channel command toggles) --------------------

    async def get_command_config(self, guild_id: int) -> list[asyncpg.Record]:
        """Fetches all per-channel command toggles for a guild."""
        return await self.fetch(
            "SELECT name, channel_id, whitelist FROM command_config WHERE guild_id=$1;", guild_id)

    async def set_command_config(
            self, guild_id: int, channel_id: int | None, name: str, *, whitelist: bool
    ) -> None:
        """Replaces a command toggle for a (guild, channel, command) triple.

        Raises :exc:`asyncpg.UniqueViolationError` if an identical toggle already exists.
        """
        if channel_id is None:
            subcheck = 'channel_id IS NULL'
            args = (guild_id, name)
        else:
            subcheck = 'channel_id=$3'
            args = (guild_id, name, channel_id)

        async with self.acquire() as con, con.transaction():
            await con.execute(
                f"DELETE FROM command_config WHERE guild_id=$1 AND name=$2 AND {subcheck};", *args)
            await con.execute(
                "INSERT INTO command_config (guild_id, channel_id, name, whitelist) VALUES ($1, $2, $3, $4);",
                guild_id, channel_id, name, whitelist)

    async def clear_command_config(self, guild_id: int, name: str) -> None:
        """Removes every toggle (guild-wide and per-channel) for a command in a guild."""
        await self.execute(
            "DELETE FROM command_config WHERE guild_id=$1 AND name=$2;", guild_id, name)

    async def clear_command_config_channel(self, guild_id: int, name: str, channel_id: int) -> None:
        """Removes the toggle for a command in one specific channel."""
        await self.execute(
            "DELETE FROM command_config WHERE guild_id=$1 AND name=$2 AND channel_id=$3;",
            guild_id, name, channel_id)

    # -- command permission overrides (per-command "who may run this") ----

    async def get_command_permission_overrides(self, guild_id: int) -> list[asyncpg.Record]:
        """Fetches every command permission override for a guild."""
        return await self.fetch(
            "SELECT command, permissions, allowed_roles FROM command_permission_overrides WHERE guild_id=$1;",
            guild_id,
        )

    async def upsert_command_permission_override(
        self, guild_id: int, command: str, permissions: int | None, allowed_roles: list[int]
    ) -> None:
        """Create or replace the override for a command, then bust the cached lookup."""
        await self.execute(
            "INSERT INTO command_permission_overrides (guild_id, command, permissions, allowed_roles) "
            "VALUES ($1, $2, $3, $4) "
            "ON CONFLICT (guild_id, command) DO UPDATE "
            "SET permissions = EXCLUDED.permissions, allowed_roles = EXCLUDED.allowed_roles;",
            guild_id, command, permissions, allowed_roles,
        )
        self.invalidate_cache("command_overrides_changed", guild_id)

    async def delete_command_permission_override(self, guild_id: int, command: str) -> str:
        """Remove the override for a command (returns the asyncpg status), then bust the cache."""
        status = await self.execute(
            "DELETE FROM command_permission_overrides WHERE guild_id=$1 AND command=$2;",
            guild_id, command,
        )
        self.invalidate_cache("command_overrides_changed", guild_id)
        return status

    # -- AI config (ai_flags + per-channel overrides) --------------------

    async def get_ai_overrides(self, guild_id: int) -> list[asyncpg.Record]:
        """Fetches every per-channel AI override row for a guild."""
        return await self.fetch(
            "SELECT channel_id, flags_mask, enabled_mask FROM guild_ai_channel_overrides WHERE guild_id=$1;",
            guild_id)

    async def set_ai_flags(self, guild_id: int, value: int) -> None:
        """Sets the server-wide ``ai_flags`` bitfield, creating the config row if needed.

        Invalidates both the guild-config cache (it carries ``ai_flags``) and the resolved
        AI-config cache.
        """
        async with self.acquire() as con, con.transaction():
            await con.execute("INSERT INTO guild_config (id) VALUES ($1) ON CONFLICT (id) DO NOTHING;", guild_id)
            await con.execute("UPDATE guild_config SET ai_flags = $2 WHERE id = $1;", guild_id, value)
        self.invalidate_cache("guild_config_changed", guild_id)
        self.invalidate_cache("ai_config_changed", guild_id)

    async def upsert_ai_override(self, guild_id: int, channel_id: int, flags_mask: int, enabled_mask: int) -> None:
        """Inserts or replaces a per-channel AI override, then busts the AI-config cache."""
        await self.execute(
            """
            INSERT INTO guild_ai_channel_overrides (guild_id, channel_id, flags_mask, enabled_mask)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (guild_id, channel_id)
                DO UPDATE SET flags_mask = EXCLUDED.flags_mask, enabled_mask = EXCLUDED.enabled_mask;
            """,
            guild_id, channel_id, flags_mask, enabled_mask)
        self.invalidate_cache("ai_config_changed", guild_id)

    async def delete_ai_override(self, guild_id: int, channel_id: int) -> None:
        """Removes a per-channel AI override, then busts the AI-config cache."""
        await self.execute(
            "DELETE FROM guild_ai_channel_overrides WHERE guild_id=$1 AND channel_id=$2;",
            guild_id, channel_id)
        self.invalidate_cache("ai_config_changed", guild_id)


# -- Admin (DB introspection) ---------------------------------------------


class AdminRepository(BaseRepository):
    """Database introspection queries for the owner-only ``Admin`` cog.

    These are fixed maintenance/diagnostic queries against the PostgreSQL catalog
    and ``INFORMATION_SCHEMA``; they do not touch any domain table. The arbitrary
    SQL console (``sql``) intentionally stays in the cog, as it evaluates
    user-supplied statements rather than a fixed query.
    """

    async def get_table_schema(self, table_name: str) -> list[asyncpg.Record]:
        """Describes the columns of a table."""
        query = """
            SELECT column_name, data_type, column_default, is_nullable
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE table_name = $1
            ORDER BY ordinal_position;
        """
        return await self.fetch(query, table_name)

    async def list_tables(self) -> list[asyncpg.Record]:
        """Lists all base tables in the public schema."""
        query = """
            SELECT table_name
            FROM INFORMATION_SCHEMA.TABLES
            WHERE table_schema = 'public'
              AND table_type = 'BASE TABLE'
            ORDER BY table_name;
        """
        return await self.fetch(query)

    async def get_table_sizes(self) -> list[asyncpg.Record]:
        """Returns the 20 largest relations with their on-disk size and row estimate."""
        query = """
            SELECT nspname || '.' || relname                   AS "relation",
                   pg_size_pretty(pg_relation_size(C.oid))     AS "size",
                   COALESCE(pg_row_estimate(relname::text), 0) AS "rows"
            FROM pg_class C
                     LEFT JOIN pg_namespace N ON (N.oid = C.relnamespace)
            WHERE nspname NOT IN ('pg_catalog', 'information_schema')
            ORDER BY pg_relation_size(C.oid) DESC
            LIMIT 20;
        """
        return await self.fetch(query)

    async def explain_query(self, query: str, *, analyze: bool) -> asyncpg.Record | None:
        """Returns the JSON ``EXPLAIN`` plan for a query, optionally running ``ANALYZE``."""
        options = 'ANALYZE, COSTS, VERBOSE, BUFFERS, FORMAT JSON' if analyze else 'COSTS, VERBOSE, FORMAT JSON'
        return await self.fetchrow(f'EXPLAIN ({options})\n{query}')
