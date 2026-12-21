from __future__ import annotations

import json
import sqlite3

from .util import utc_now


SCHEMA_VERSION = 7


def grants_workspace_write(method: str, response: dict) -> bool:
    if method in {"applyPatchApproval", "item/fileChange/requestApproval"}:
        return response.get("decision") in ("accept", "acceptForSession", "approved", "approved_for_session")
    if method != "item/permissions/requestApproval":
        return False
    permissions = response.get("permissions")
    filesystem = permissions.get("fileSystem") if isinstance(permissions, dict) else None
    if not isinstance(filesystem, dict):
        return False
    entries = filesystem.get("entries") or []
    return bool(filesystem.get("write")) or not isinstance(entries, list) or any(
        isinstance(entry, dict) and entry.get("access") == "write" for entry in entries
    )


def initialize_schema(connection: sqlite3.Connection) -> None:
    version = int(connection.execute("pragma user_version").fetchone()[0])
    if version not in {0, 3, 4, 5, 6, SCHEMA_VERSION}:
        raise RuntimeError(
            f"State database schema version {version} is incompatible with this broker "
            f"(expected {SCHEMA_VERSION}); start with an empty data directory."
        )
    if version == 0:
        existing_tables = connection.execute(
            "select name from sqlite_master where type = 'table' and name not like 'sqlite_%'"
        ).fetchall()
        if existing_tables:
            raise RuntimeError(
                "Unversioned state database is incompatible with this broker; "
                "start with an empty data directory."
            )
    connection.execute("pragma journal_mode = wal")
    connection.executescript(
        """
        begin immediate;
        create table if not exists auth_profiles (
          auth_principal_hash text not null,
          profile text not null,
          instance_id text not null,
          auth_type text,
          auth_status text not null default 'unknown',
          auth_fingerprint text,
          created_at text not null,
          updated_at text not null,
          primary key (auth_principal_hash, profile)
        );
        create table if not exists ephemeral_runs (
          owner_hash text not null,
          key_hash text not null,
          run_id text not null unique,
          status text not null,
          cleanup text not null,
          updated_at text not null,
          primary key(owner_hash, key_hash)
        );
        create table if not exists deletions (
          deletion_id text primary key,
          owner_hash text not null,
          thread_hash text not null,
          thread_id text,
          status text not null,
          created_at text not null,
          completed_at text,
          remaining_json text not null,
          overlays_json text not null default '[]',
          unique(owner_hash, thread_hash)
        );
        create table if not exists threads (
          owner_hash text not null,
          thread_id text not null,
          auth_principal_hash text not null,
          auth_profile_instance_id text not null,
          profile text not null,
          codex_thread_id text,
          config_profile text not null default 'default',
          host_app text,
          bundle_id text,
          cwd text,
          status text not null,
          created_at text not null,
          updated_at text not null,
          primary key (owner_hash, thread_id)
        );
        create table if not exists turns (
          owner_hash text not null,
          thread_id text not null,
          turn_id text not null,
          auth_principal_hash text not null,
          auth_profile_instance_id text not null,
          codex_turn_id text,
          profile text not null,
          config_profile text not null,
          host_app text,
          bundle_id text,
          cwd text,
          mode text not null,
          idempotency_key text,
          product_correlation_id text,
          status text not null,
          input_json text not null,
          error text,
          error_code text,
          public_message text,
          admin_message text,
          request_fingerprint text,
          comparison_hash text,
          cancel_requested integer not null default 0,
          interrupt_confirmed integer not null default 0,
          dispatch_started integer not null default 0,
          final_reply text,
          bundle_digest text,
          resolved_options_json text,
          broker_version text,
          created_at text not null,
          started_at text,
          completed_at text,
          updated_at text not null,
          primary key (owner_hash, thread_id, turn_id)
        );
        create table if not exists blocked_turn_keys (
          owner_hash text not null,
          thread_id text not null,
          key_hash text not null,
          reason text not null,
          primary key(owner_hash, thread_id, key_hash)
        );
        create unique index if not exists idx_turn_idempotency
          on turns(owner_hash, thread_id, idempotency_key)
          where idempotency_key is not null;
        create index if not exists idx_turn_owner_turn
          on turns(owner_hash, turn_id);
        create index if not exists idx_turns_created_at
          on turns(created_at);
        create index if not exists idx_turns_status_created_at
          on turns(status, created_at);
        create table if not exists events (
          id integer primary key autoincrement,
          owner_hash text not null,
          thread_id text not null,
          turn_id text,
          product_correlation_id text,
          codex_thread_id text,
          codex_turn_id text,
          event_type text not null,
          payload_json text not null,
          raw_method text,
          raw_params_json text,
          ambiguous integer not null default 0,
          created_at text not null
        );
        create table if not exists bundle_digests (
          bundle_id text primary key,
          digest text not null,
          source text not null,
          path text not null,
          created_at text not null,
          updated_at text not null
        );
        create table if not exists app_server_processes (
          id integer primary key autoincrement,
          pool_key_hash text not null,
          auth_principal_hash text not null,
          profile text not null,
          config_profile text not null,
          pid integer,
          status text not null,
          started_at text not null,
          last_seen_at text not null,
          closed_at text,
          exit_code integer
        );
        create table if not exists audit_logs (
          id integer primary key autoincrement,
          owner_hash text not null,
          auth_principal_hash text not null,
          profile text,
          thread_id text,
          turn_id text,
          action text not null,
          payload_json text not null,
          created_at text not null
        );
        create table if not exists pending_interactions (
          owner_hash text not null,
          interaction_id text not null,
          thread_id text not null,
          turn_id text not null,
          product_correlation_id text,
          codex_thread_id text,
          codex_turn_id text,
          kind text not null,
          method text not null,
          status text not null,
          request_json text not null,
          response_json text,
          fallback_json text not null,
          resolution_source text,
          created_at text not null,
          expires_at text,
          resolved_at text,
          updated_at text not null,
          primary key (owner_hash, interaction_id)
        );
        create index if not exists idx_pending_interactions_thread
          on pending_interactions(owner_hash, thread_id, turn_id, status, created_at);
        create index if not exists idx_events_stream
          on events(owner_hash, thread_id, turn_id, id);
        create index if not exists idx_audit_owner_cursor
          on audit_logs(owner_hash, id);
        create index if not exists idx_audit_owner_principal_cursor
          on audit_logs(owner_hash, auth_principal_hash, id);
        create table if not exists audit_action_counts (
          action text primary key,
          count integer not null
        );
        """
    )
    if version == 3:
        # The schema, backfill and version stamp commit together.
        connection.execute("alter table turns add column comparison_hash text")
        connection.execute("alter table turns add column cancel_requested integer not null default 0")
        connection.execute("alter table turns add column dispatch_started integer not null default 0")
        connection.execute("alter table turns add column interrupt_confirmed integer not null default 0")
        connection.execute("alter table turns add column final_reply text")
        connection.execute("update turns set dispatch_started = 1 where status = 'running'")
    if version == 4:
        # Both development variants used v4, only the later one recorded
        # explicit native interruption confirmation.
        columns = {row[1] for row in connection.execute("pragma table_info(turns)")}
        if "interrupt_confirmed" not in columns:
            connection.execute("alter table turns add column interrupt_confirmed integer not null default 0")
    if version < 6:
        for table, field, definition in (
            ("threads", "native_start_pending", "integer not null default 0"),
            ("threads", "external_write", "integer not null default 0"),
            ("blocked_turn_keys", "created_at", "text"),
        ):
            if field not in {row[1] for row in connection.execute(f"pragma table_info({table})")}:
                connection.execute(f"alter table {table} add column {field} {definition}")
        connection.execute("update blocked_turn_keys set created_at=? where created_at is null", (utc_now(),))
        connection.execute("""update threads set external_write=1 where exists (
            select 1 from turns t where t.owner_hash=threads.owner_hash and t.thread_id=threads.thread_id
            and (json_extract(t.resolved_options_json,'$.sandbox')='danger-full-access'
              or ((t.cwd is not null or t.bundle_id is null)
                  and json_extract(t.resolved_options_json,'$.sandbox')='workspace-write')))""")
    # Older builds recorded grants without marking the owning thread.
    # Recover the evidence before age pruning can remove interactions.
    for owner, thread_id, method, raw in connection.execute("""
        select owner_hash, thread_id, method, response_json from pending_interactions
        join threads using(owner_hash,thread_id) where external_write=0 and response_json is not null
        and method in ('item/permissions/requestApproval','applyPatchApproval','item/fileChange/requestApproval')
    """):
        if grants_workspace_write(method, json.loads(raw)):
            connection.execute("update threads set external_write=1 where owner_hash=? and thread_id=?",
                               (owner, thread_id))
    connection.execute("create index if not exists blocked_key_age on blocked_turn_keys(created_at)")
    connection.execute("delete from audit_action_counts")
    connection.execute(
        "insert into audit_action_counts(action, count) select action, count(*) from audit_logs group by action"
    )
    now = utc_now()
    connection.execute(
        """
        update app_server_processes
        set status = 'orphaned', closed_at = coalesce(closed_at, ?), last_seen_at = ?
        where status = 'running'
        """,
        (now, now),
    )
    connection.execute(f"pragma user_version = {SCHEMA_VERSION}")
