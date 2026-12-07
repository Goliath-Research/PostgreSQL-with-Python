"""Explicitly authorized, synthetic PostgreSQL transaction exercises.

Nothing connects or writes at import time. Approvals are process-local, bound to the
complete configuration and one action: ``provision``, ``run:<name>``, or
``cleanup:<UUID>``. Run IDs identify only this module's synthetic rows.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
from dotenv import dotenv_values


_KEY = secrets.token_bytes(32)
_NAMES = ("commit_rollback", "savepoints", "isolation", "locking", "serializable", "planner", "triggers", "recursive", "rls")
_TABLES = {
    "customers": {"customer_id": "bigint", "email": "text", "customer_name": "text"},
    "products": {"sku": "text", "product_name": "text", "category": "text"},
    "warehouses": {"warehouse_code": "text", "warehouse_city": "text"},
    "orders": {"order_id": "text", "ordered_at": "timestamp(0) without time zone",
               "order_status": "text", "customer_id": "bigint",
               "shipping_address_snapshot": "text"},
    "order_items": {"order_item_id": "bigint", "order_id": "text", "line_no": "bigint",
                    "sku": "text", "warehouse_code": "text", "unit_price_cents": "bigint",
                    "quantity": "bigint"},
    "catalog_observations": {"observation_id": "bigint", "sku": "text",
                             "warehouse_code": "text", "observed_price_cents": "bigint",
                             "observed_quantity": "bigint"},
}
_REL = "lab.module_03_txn_rows"


class LabError(Exception):
    """A deliberately non-diagnostic error suitable for display in a notebook."""


class _CommitOutcomeUnknown(Exception):
    pass


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    database: str
    migrator_password: str = field(repr=False)
    app_password: str = field(repr=False)
    analyst_password: str = field(repr=False)
    timeout: int = 5

    @classmethod
    def load(cls, path: str | os.PathLike = ".env") -> "Config":
        try:
            values = dotenv_values(Path(path), interpolate=False)
            keys = ("PGHOST", "PGPORT", "PGDATABASE", "PGCONNECT_TIMEOUT",
                    "COURSE_MIGRATOR_USER", "COURSE_MIGRATOR_PASSWORD", "COURSE_APP_USER",
                    "COURSE_APP_PASSWORD", "COURSE_ANALYST_USER", "COURSE_ANALYST_PASSWORD")
            data = {key: os.environ[key] if key in os.environ else values.get(key) for key in keys}
            for key, expected in (("COURSE_MIGRATOR_USER", "course_migrator"),
                                  ("COURSE_APP_USER", "course_app"),
                                  ("COURSE_ANALYST_USER", "course_analyst")):
                if data[key] != expected:
                    raise ValueError
            if not all(data[k] for k in ("PGHOST", "PGPORT", "PGDATABASE",
                                         "COURSE_MIGRATOR_PASSWORD", "COURSE_APP_PASSWORD",
                                         "COURSE_ANALYST_PASSWORD")):
                raise ValueError
            port, timeout = int(data["PGPORT"]), int(data["PGCONNECT_TIMEOUT"] or "5")
            if not 1 <= port <= 65535 or not 1 <= timeout <= 30:
                raise ValueError
            return cls(data["PGHOST"], port, data["PGDATABASE"],
                       data["COURSE_MIGRATOR_PASSWORD"], data["COURSE_APP_PASSWORD"],
                       data["COURSE_ANALYST_PASSWORD"], timeout)
        except Exception:
            raise LabError("Invalid configuration.") from None


@dataclass(frozen=True)
class Approval:
    action: str
    _signature: str = field(repr=False)


def _validate_action(action: str) -> None:
    if action == "provision" or action in {f"run:{n}" for n in _NAMES}:
        return
    if action.startswith("cleanup:"):
        try:
            value = action.removeprefix("cleanup:")
            if str(uuid.UUID(value)) == value:
                return
        except (ValueError, AttributeError):
            pass
    raise LabError("Invalid action.")


def _signature(config: Config, action: str) -> str:
    payload = json.dumps([config.host, config.port, config.database, config.timeout,
                          config.migrator_password, config.app_password,
                          config.analyst_password, action], ensure_ascii=True)
    return hmac.new(_KEY, payload.encode(), hashlib.sha256).hexdigest()


def authorize(config: Config, action: str) -> Approval:
    """Create an approval for one explicit action, without connecting."""
    if not isinstance(config, Config) or not isinstance(action, str):
        raise LabError("Invalid action.")
    _validate_action(action)
    return Approval(action, _signature(config, action))


def _guard(config: Config, approval: Approval, action: str) -> None:
    if (not isinstance(config, Config) or not isinstance(approval, Approval)
            or approval.action != action
            or not hmac.compare_digest(approval._signature, _signature(config, action))):
        raise LabError("Authorization required.")


def _connect(config: Config, role: str):
    passwords = {"course_migrator": config.migrator_password, "course_app": config.app_password,
                 "course_analyst": config.analyst_password}
    return psycopg.connect(host=config.host, port=config.port, dbname=config.database,
                           user=role, **{"password": passwords[role]}, connect_timeout=config.timeout,
                           options="-c statement_timeout=5000 -c lock_timeout=4000 -c search_path=pg_catalog")


def _commit(conn):
    try:
        conn.commit()
    except psycopg.OperationalError as error:
        if not error.sqlstate or error.sqlstate.startswith(("08", "57")):
            raise _CommitOutcomeUnknown from None
        raise


@contextmanager
def _session(config, role):
    conn = _connect(config, role)
    try:
        try:
            yield conn
        except BaseException:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        else:
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                _commit(conn)
    finally:
        conn.close()


_SQLSTATES = {
    "42501": "permission_denied",
    "57014": "statement_timeout_or_cancelled",
    "55P03": "lock_unavailable_or_timeout",
    "40P01": "deadlock",
    "40001": "serialization_failure",
    "23505": "unique_violation",
    "42P07": "object_already_exists",
    "42P01": "object_missing",
    "08001": "connection_failed",
    "28P01": "authentication_failed",
    "3D000": "database_missing",
}


def _failure(error: Exception) -> dict:
    if isinstance(error, _CommitOutcomeUnknown):
        return {"error": "commit_outcome_unknown"}
    state = getattr(error, "sqlstate", None)
    if state in _SQLSTATES:
        return {"error": _SQLSTATES[state], "sqlstate": state}
    if isinstance(error, psycopg.OperationalError):
        return {"error": "connection_failed"}
    return {"error": "verification_failed"}


def _retry_serialization(error: Exception, attempt: int, limit: int = 3) -> bool:
    """Only a confirmed server serialization failure permits a complete retry."""
    return (isinstance(error, psycopg.Error) and error.sqlstate == "40001"
            and 0 <= attempt < limit - 1)


def preflight(config: Config) -> dict:
    """Read-only identity, PostgreSQL 19 (or 18), ownership, schema and privilege checks."""
    check = "database"
    try:
        if config.database != "goliath_ecommerce":
            raise ValueError
        for role in ("course_migrator", "course_app", "course_analyst"):
            check = role
            with _session(config, role) as conn:
                conn.execute("SET TRANSACTION READ ONLY")
                version, database, session, current, safe = conn.execute(
                    """SELECT current_setting('server_version_num')::int, current_database(),
                              session_user, current_user,
                              NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
                       FROM pg_catalog.pg_roles WHERE rolname = current_user"""
                ).fetchone()
                if not (180000 <= version < 200000 and database == config.database
                        and session == current == role and safe):
                    raise ValueError
                inherit, owner_member, migrator_member = conn.execute(
                    """SELECT rolinherit, pg_has_role(current_user,'course_owner','MEMBER'),
                              pg_has_role(current_user,'course_migrator','MEMBER')
                       FROM pg_roles WHERE rolname=current_user"""
                ).fetchone()
                if role == "course_migrator":
                    if inherit or not owner_member:
                        raise ValueError
                elif owner_member or migrator_member:
                    raise ValueError
                owner, owner_safe, can_set = conn.execute(
                    """SELECT pg_get_userbyid(n.nspowner), NOT (r.rolcanlogin OR r.rolsuper
                           OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls),
                           pg_has_role('course_migrator','course_owner','SET')
                       FROM pg_namespace n JOIN pg_roles r ON r.oid=n.nspowner
                       WHERE n.nspname='lab'"""
                ).fetchone()
                if (owner, owner_safe, can_set) != ("course_owner", True, True):
                    raise ValueError
                if not conn.execute("SELECT has_schema_privilege(current_user,'lab','USAGE') "
                                    "AND has_schema_privilege(current_user,'commerce','USAGE')").fetchone()[0]:
                    raise ValueError
                if role != "course_migrator" and conn.execute(
                    "SELECT has_schema_privilege(current_user,'lab','CREATE') OR "
                    "has_schema_privilege(current_user,'commerce','CREATE')"
                ).fetchone()[0]:
                    raise ValueError
                columns = conn.execute(
                    """SELECT c.relname, a.attname, pg_catalog.format_type(a.atttypid,a.atttypmod)
                       FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                       JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
                       WHERE n.nspname='commerce' AND c.relname = ANY(%s)
                         AND c.relkind='r' AND pg_get_userbyid(c.relowner)='course_owner'
                         AND NOT c.relispartition AND a.attnum>0 AND NOT a.attisdropped""",
                    (list(_TABLES),),
                ).fetchall()
                actual = {name: {} for name in _TABLES}
                for table, column, typ in columns:
                    actual[table][column] = typ
                if actual != _TABLES:
                    raise ValueError
                for table in _TABLES:
                    relation = "commerce." + table
                    if role == "course_app":
                        privileges = ("SELECT", "INSERT", "UPDATE", "DELETE")
                    else:
                        privileges = ("SELECT",)
                    if role != "course_migrator":
                        for privilege in privileges:
                            if not conn.execute("SELECT has_table_privilege(current_user,%s,%s)",
                                                (relation, privilege)).fetchone()[0]:
                                raise ValueError
                    if role == "course_analyst":
                        for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                            if conn.execute("SELECT has_table_privilege(current_user,%s,%s)",
                                            (relation, privilege)).fetchone()[0]:
                                raise ValueError
        return {"ok": True, "checks": "PostgreSQL 19 (or 18), identities, ownership, commerce schema and access"}
    except Exception as error:
        return {"ok": False, "check": check, **_failure(error)}


def _require_preflight(config: Config) -> None:
    result = preflight(config)
    if not result["ok"]:
        raise LabError("Preflight failed: " + result["error"] + ".")


def read_sql_examples(config: Config) -> dict:
    """Run fixed read-only examples; commerce contributes aggregate counts only.

    The timezone conversion uses a hypothetical literal, not a commerce timestamp.
    No approval is needed because both the preflight and transaction are read-only.
    """
    _require_preflight(config)
    try:
        with _session(config, "course_analyst") as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            scalar = conn.execute(
                """SELECT pg_typeof(1)::text, NULL::integer IS NULL, NULL::integer = NULL::integer,
                          5 / 2, (5::numeric / 2)::numeric(4,1)::text,
                          ('2024-01-15 12:00:00'::timestamp AT TIME ZONE 'America/New_York')
                              AT TIME ZONE 'UTC'"""
            ).fetchone()
            counts = conn.execute(
                """WITH per_order AS (
                       SELECT order_id, count(*) AS lines,
                              count(*) FILTER (WHERE unit_price_cents > 0) AS positive,
                              sum(unit_price_cents::numeric * quantity) AS total_cents
                       FROM commerce.order_items GROUP BY order_id
                   ), ranked AS (
                       SELECT lines, positive,
                              row_number() OVER (ORDER BY total_cents, order_id) AS position
                       FROM per_order
                   )
                   SELECT count(*), coalesce(sum(lines),0)::bigint,
                          coalesce(sum(positive),0)::bigint, coalesce(max(position),0)
                   FROM ranked"""
            ).fetchone()
        return {"ok": True, "integer_type": scalar[0], "null_is_null": scalar[1],
                "null_equals_null": scalar[2], "integer_division": scalar[3],
                "numeric_division": scalar[4],
                "hypothetical_new_york_noon_utc": scalar[5].isoformat(),
                "orders_with_items": counts[0], "order_item_count": counts[1],
                "positive_price_count": counts[2], "ranked_order_count": counts[3]}
    except Exception as error:
        raise LabError("Read-only examples failed: " + _failure(error)["error"] + ".") from None


def _verify_table(conn) -> None:
    row = conn.execute(
        """SELECT c.relkind, pg_get_userbyid(c.relowner), c.relrowsecurity,
                  c.relforcerowsecurity, c.relispartition
           FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE n.nspname='lab' AND c.relname='module_03_txn_rows'"""
    ).fetchone()
    if row != ("r", "course_owner", False, False, False):
        raise ValueError
    columns = conn.execute(
        """SELECT a.attname, format_type(a.atttypid,a.atttypmod), a.attnotnull,
                  a.attidentity, a.attgenerated, a.atthasdef
           FROM pg_attribute a WHERE a.attrelid='lab.module_03_txn_rows'::regclass
           AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum"""
    ).fetchall()
    if columns != [("run_id", "uuid", True, "", "", False),
                   ("slot", "integer", True, "", "", False),
                   ("value", "integer", True, "", "", False)]:
        raise ValueError
    constraints = conn.execute(
        """SELECT contype, pg_get_constraintdef(oid) FROM pg_constraint
           WHERE conrelid='lab.module_03_txn_rows'::regclass"""
    ).fetchall()
    if set(constraints) != {("p", "PRIMARY KEY (run_id, slot)"),
                            ("n", "NOT NULL run_id"), ("n", "NOT NULL slot"),
                            ("n", "NOT NULL value")}:
        raise ValueError
    if conn.execute(
        """SELECT EXISTS(SELECT 1 FROM pg_trigger WHERE tgrelid='lab.module_03_txn_rows'::regclass
                         AND NOT tgisinternal)
                  OR EXISTS(SELECT 1 FROM pg_inherits WHERE inhparent='lab.module_03_txn_rows'::regclass
                            OR inhrelid='lab.module_03_txn_rows'::regclass)
                  OR EXISTS(SELECT 1 FROM pg_rewrite WHERE ev_class='lab.module_03_txn_rows'::regclass)
                  OR EXISTS(SELECT 1 FROM pg_constraint WHERE confrelid='lab.module_03_txn_rows'::regclass)
                  OR (SELECT count(*) FROM pg_index WHERE indrelid='lab.module_03_txn_rows'::regclass) <> 1"""
    ).fetchone()[0]:
        raise ValueError
    for role, required, forbidden in (
        ("course_app", ("SELECT", "INSERT", "UPDATE", "DELETE"), ("TRUNCATE",)),
        ("course_analyst", ("SELECT",), ("INSERT", "UPDATE", "DELETE", "TRUNCATE")),
    ):
        for privilege in required + forbidden:
            present = conn.execute("SELECT has_table_privilege(%s,%s,%s)",
                                   (role, _REL, privilege)).fetchone()[0]
            if present != (privilege in required):
                raise ValueError


def provision(config: Config, approval: Approval) -> dict:
    """Create the fixed lab table, refusing any pre-existing object with its name."""
    _guard(config, approval, "provision")
    _require_preflight(config)
    try:
        with _session(config, "course_migrator") as conn:
            conn.execute("SET LOCAL ROLE course_owner")
            conn.execute("""CREATE TABLE lab.module_03_txn_rows
                         (run_id uuid NOT NULL, slot integer NOT NULL, value integer NOT NULL,
                          PRIMARY KEY (run_id, slot))""")
            conn.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON lab.module_03_txn_rows TO course_app")
            conn.execute("GRANT SELECT ON lab.module_03_txn_rows TO course_analyst")
            _verify_table(conn)
        return {"ok": True}
    except Exception as error:
        raise LabError("Provisioning failed: " + _failure(error)["error"] + ".") from None


def _ready(config: Config) -> None:
    _require_preflight(config)
    try:
        with _session(config, "course_migrator") as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            _verify_table(conn)
    except Exception as error:
        raise LabError("Lab table verification failed: " + _failure(error)["error"] + ".") from None


def _insert(conn, run_id, slot, value):
    conn.execute("INSERT INTO lab.module_03_txn_rows VALUES (%s,%s,%s)", (run_id, slot, value))


def _value(conn, run_id, slot):
    row = conn.execute("SELECT value FROM lab.module_03_txn_rows WHERE run_id=%s AND slot=%s",
                       (run_id, slot)).fetchone()
    return None if row is None else row[0]


def _update(conn, run_id, slot, value):
    conn.execute("UPDATE lab.module_03_txn_rows SET value=%s WHERE run_id=%s AND slot=%s",
                 (value, run_id, slot))


def _commit_rollback(config, run_id):
    with _session(config, "course_app") as conn:
        _insert(conn, run_id, 1, 10)
    with _session(config, "course_app") as conn:
        _update(conn, run_id, 1, 20)
        conn.rollback()
        observed = _value(conn, run_id, 1)
    if observed != 10:
        raise ValueError
    return {"committed": True, "rollback_preserved_committed_value": True}


def _savepoints(config, run_id):
    with _session(config, "course_app") as conn:
        _insert(conn, run_id, 1, 10)
        conn.execute("SAVEPOINT exercise")
        try:
            _insert(conn, run_id, 1, 99)
        except psycopg.Error as error:
            first = error.sqlstate
        else:
            raise ValueError
        try:
            conn.execute("SELECT 1")
        except psycopg.Error as error:
            aborted = error.sqlstate
        else:
            raise ValueError
        conn.execute("ROLLBACK TO SAVEPOINT exercise")
        _insert(conn, run_id, 2, 20)
        conn.execute("RELEASE SAVEPOINT exercise")
        if first != "23505" or aborted != "25P02":
            raise ValueError
    return {"duplicate_sqlstate": first, "aborted_sqlstate": aborted, "savepoint_recovered": True}


def _isolation(config, run_id):
    with _session(config, "course_app") as conn:
        _insert(conn, run_id, 1, 10)
    with _session(config, "course_app") as reader, _session(config, "course_app") as writer:
        reader.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        before = _value(reader, run_id, 1)
        _update(writer, run_id, 1, 20)
        uncommitted = _value(reader, run_id, 1)
        _commit(writer)
        committed = _value(reader, run_id, 1)
    if (before, uncommitted, committed) != (10, 10, 20):
        raise ValueError
    with _session(config, "course_app") as reader, _session(config, "course_app") as writer:
        reader.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        before = _value(reader, run_id, 1)
        _update(writer, run_id, 1, 30)
        _commit(writer)
        snapshot = _value(reader, run_id, 1)
        _commit(reader)
        refreshed = _value(reader, run_id, 1)
    if (before, snapshot, refreshed) != (20, 20, 30):
        raise ValueError
    return {"read_committed_refreshes": True, "repeatable_read_snapshot": True}


def _locking(config, run_id):
    with _session(config, "course_app") as conn:
        settings = conn.execute(
            """SELECT name, setting, unit FROM pg_settings
               WHERE name IN ('deadlock_timeout','lock_timeout','statement_timeout')"""
        ).fetchall()
    try:
        timeouts = {name: int(value) for name, value, unit in settings if unit == "ms"}
        deadlock = timeouts["deadlock_timeout"]
        lock = timeouts["lock_timeout"]
        statement = timeouts["statement_timeout"]
        supported = 0 < deadlock + 250 < lock < statement
    except (KeyError, ValueError):
        supported = False
    if not supported:
        return {"outcome": "inconclusive", "reason": "unsupported_timeout_configuration"}
    with _session(config, "course_app") as conn:
        _insert(conn, run_id, 1, 1)
        _insert(conn, run_id, 2, 1)
    nowait_result = [None]
    nowait_connection = [None]
    nowait_barrier = threading.Barrier(2, timeout=6)
    with _session(config, "course_app") as holder:
        holder.execute("SELECT 1 FROM lab.module_03_txn_rows WHERE run_id=%s AND slot=1 FOR UPDATE",
                       (run_id,))
        def nowait_worker():
            try:
                with _session(config, "course_app") as contender:
                    nowait_connection[0] = contender
                    nowait_barrier.wait()
                    contender.execute("SELECT 1 FROM lab.module_03_txn_rows WHERE run_id=%s AND slot=1 FOR UPDATE NOWAIT",
                                      (run_id,))
                    nowait_result[0] = "unexpected_success"
            except psycopg.Error as error:
                nowait_result[0] = error.sqlstate
            except Exception:
                nowait_result[0] = "failed"
                nowait_barrier.abort()
        thread = threading.Thread(target=nowait_worker, daemon=True)
        thread.start()
        try:
            nowait_barrier.wait()
        except threading.BrokenBarrierError:
            thread.join(6)
            raise ValueError from None
        thread.join(12 + config.timeout)
        if thread.is_alive():
            if nowait_connection[0] is not None:
                nowait_connection[0].cancel_safe(timeout=2)
            thread.join(6)
            raise ValueError
    nowait = nowait_result[0]
    barrier = threading.Barrier(2, timeout=6)
    results = [None, None]
    connections = [None, None]

    def worker(index):
        try:
            with _session(config, "course_app") as conn:
                connections[index] = conn
                conn.execute("SELECT 1 FROM lab.module_03_txn_rows WHERE run_id=%s AND slot=%s FOR UPDATE",
                             (run_id, index + 1))
                barrier.wait()
                conn.execute("SELECT 1 FROM lab.module_03_txn_rows WHERE run_id=%s AND slot=%s FOR UPDATE",
                             (run_id, 2 - index))
                results[index] = "committed"
        except psycopg.Error as error:
            results[index] = error.sqlstate
        except Exception as error:
            results[index] = "failed"
            barrier.abort()

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(12 + config.timeout)
    if any(t.is_alive() for t in threads):
        for conn in connections:
            if conn is not None:
                conn.cancel_safe(timeout=2)
        for thread in threads:
            thread.join(6)
        raise ValueError
    if nowait in ("57014", "08001") or any(result in ("57014", "55P03", "08001")
                                               for result in results):
        state = nowait if nowait in ("57014", "08001") else next(
            result for result in results if result in ("57014", "55P03", "08001"))
        return {"outcome": "inconclusive", "reason": "locking_timeout_or_connection",
                "sqlstate": state, "timeouts_ms": timeouts}
    if nowait != "55P03" or sorted(str(r) for r in results) != ["40P01", "committed"]:
        raise ValueError
    # Both transactions lock in the same order, so neither forms a cycle.
    barrier = threading.Barrier(2, timeout=6)
    ordered = [None, None]
    ordered_connections = [None, None]

    def ordered_worker(index):
        try:
            with _session(config, "course_app") as conn:
                ordered_connections[index] = conn
                barrier.wait()
                for slot in (1, 2):
                    conn.execute("SELECT 1 FROM lab.module_03_txn_rows WHERE run_id=%s AND slot=%s FOR UPDATE",
                                 (run_id, slot))
            ordered[index] = "committed"
        except psycopg.Error as error:
            ordered[index] = error.sqlstate
            barrier.abort()
        except Exception:
            ordered[index] = "failed"
            barrier.abort()

    threads = [threading.Thread(target=ordered_worker, args=(i,), daemon=True) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(12 + config.timeout)
    if any(t.is_alive() for t in threads):
        barrier.abort()
        for conn in ordered_connections:
            if conn is not None:
                conn.cancel_safe(timeout=2)
        for thread in threads:
            thread.join(6)
        raise ValueError
    if any(result in ("57014", "55P03", "08001") for result in ordered):
        state = next(result for result in ordered if result in ("57014", "55P03", "08001"))
        return {"outcome": "inconclusive", "reason": "locking_timeout_or_connection",
                "sqlstate": state, "timeouts_ms": timeouts}
    if ordered != ["committed", "committed"]:
        raise ValueError
    return {"outcome": "observed", "timeouts_ms": timeouts, "nowait_sqlstate": nowait,
            "deadlock_sqlstate": "40P01", "ordered_completed": True}


def _serializable(config, run_id):
    with _session(config, "course_app") as conn:
        _insert(conn, run_id, 1, 100)
        _insert(conn, run_id, 2, 100)
        _insert(conn, run_id, 11, 100)
        _insert(conn, run_id, 12, 100)
    with _session(config, "course_app") as a, _session(config, "course_app") as b:
        for conn in (a, b):
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            total = conn.execute(
                "SELECT sum(value) FROM lab.module_03_txn_rows WHERE run_id=%s AND slot IN (11,12)",
                (run_id,)).fetchone()[0]
            if total != 200:
                raise ValueError
        _update(a, run_id, 11, 0)
        _update(b, run_id, 12, 0)
        _commit(a)
        _commit(b)
    with _session(config, "course_app") as conn:
        baseline = conn.execute(
            "SELECT sum(value) FROM lab.module_03_txn_rows WHERE run_id=%s AND slot IN (11,12)",
            (run_id,)).fetchone()[0]
        if baseline != 0:
            raise ValueError
    with _session(config, "course_app") as a, _session(config, "course_app") as b:
        a.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
        b.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
        for conn in (a, b):
            if conn.execute("SELECT sum(value) FROM lab.module_03_txn_rows WHERE run_id=%s AND slot IN (1,2)",
                            (run_id,)).fetchone()[0] != 200:
                raise ValueError
        _update(a, run_id, 1, 0)
        state = None
        try:
            _update(b, run_id, 2, 0)
        except psycopg.Error as error:
            if error.sqlstate != "40001":
                raise
            state = error.sqlstate
            b.rollback()
        _commit(a)
        if state is None:
            try:
                _commit(b)
            except psycopg.Error as error:
                if error.sqlstate != "40001":
                    raise
                state = error.sqlstate
                b.rollback()
            else:
                raise ValueError
    if state != "40001":
        raise ValueError
    # Retry the complete decision, including the read, in a fresh transaction.
    decision = None
    for attempt in range(3):
        try:
            with _session(config, "course_app") as conn:
                conn.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                count = conn.execute("SELECT sum(value) FROM lab.module_03_txn_rows WHERE run_id=%s AND slot IN (1,2)",
                                     (run_id,)).fetchone()[0]
                decision = "debit" if count >= 200 else "decline"
                if decision == "debit":
                    _update(conn, run_id, 2, 0)
            break
        except Exception as error:
            if not _retry_serialization(error, attempt):
                raise
    with _session(config, "course_app") as conn:
        total = conn.execute("SELECT sum(value) FROM lab.module_03_txn_rows WHERE run_id=%s AND slot IN (1,2)",
                             (run_id,)).fetchone()[0]
    if total < 100 or decision != "decline":
        raise ValueError
    return {"repeatable_read_invariant_violated": True, "conflict_sqlstate": state,
            "retry_decision": decision, "invariant_preserved": True,
            "retry_attempts": attempt + 1}


def _planner(config, run_id):
    """Compare join nodes, then build lab-only GIN and materialized-view objects.

    Commerce is read, not altered. The search table and category view live in lab.
    """
    del run_id
    with _session(config, "course_analyst") as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        plan_rows = conn.execute(
            """EXPLAIN (ANALYZE, BUFFERS)
               SELECT o.order_id, i.line_no
               FROM commerce.orders AS o
               JOIN commerce.order_items AS i ON i.order_id = o.order_id"""
        ).fetchall()
    plan = "\n".join(row[0] for row in plan_rows)
    nested_loop = "Nested Loop" in plan
    hash_join = "Hash Join" in plan
    merge_join = "Merge Join" in plan
    buffers_reported = "Buffers:" in plan
    if not (nested_loop or hash_join or merge_join) or not buffers_reported:
        raise ValueError
    with _session(config, "course_migrator") as conn:
        conn.execute("SET LOCAL ROLE course_owner")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS lab.module_03_search (
                   search_id integer PRIMARY KEY,
                   doc jsonb NOT NULL
               )"""
        )
        conn.execute(
            """CREATE INDEX IF NOT EXISTS module_03_search_doc_gin
               ON lab.module_03_search USING gin (doc)"""
        )
        conn.execute(
            """CREATE MATERIALIZED VIEW IF NOT EXISTS lab.module_03_category_totals AS
               SELECT category, count(*)::integer AS product_count
               FROM commerce.products
               GROUP BY category"""
        )
        conn.execute("REFRESH MATERIALIZED VIEW lab.module_03_category_totals")
        conn.execute(
            """INSERT INTO lab.module_03_search (search_id, doc)
               VALUES (1, '{"sku": "SKU-NVME-2TB"}'::jsonb)
               ON CONFLICT (search_id) DO UPDATE SET doc = EXCLUDED.doc"""
        )
        before = conn.execute(
            "SELECT ctid::text FROM lab.module_03_search WHERE search_id = 1"
        ).fetchone()[0]
        conn.execute(
            """UPDATE lab.module_03_search
               SET doc = jsonb_set(doc, '{sku}', '"SKU-UPDATED"')
               WHERE search_id = 1"""
        )
        after_ctid, after_sku = conn.execute(
            "SELECT ctid::text, doc->>'sku' FROM lab.module_03_search WHERE search_id = 1"
        ).fetchone()
        category_count = conn.execute(
            "SELECT count(*)::integer FROM lab.module_03_category_totals"
        ).fetchone()[0]
        gin_index = conn.execute(
            """SELECT am.amname
               FROM pg_index i
               JOIN pg_class index_rel ON index_rel.oid = i.indexrelid
               JOIN pg_am am ON am.oid = index_rel.relam
               JOIN pg_class table_rel ON table_rel.oid = i.indrelid
               JOIN pg_namespace n ON n.oid = table_rel.relnamespace
               WHERE n.nspname = 'lab' AND table_rel.relname = 'module_03_search'
                 AND am.amname = 'gin'"""
        ).fetchone()
    with _connect(config, "course_migrator") as conn:
        conn.autocommit = True
        conn.execute("SET ROLE course_owner")
        conn.execute("VACUUM lab.module_03_search")
        survived = conn.execute(
            "SELECT doc->>'sku' FROM lab.module_03_search WHERE search_id = 1"
        ).fetchone()[0]
    if (not gin_index or after_sku != "SKU-UPDATED" or survived != "SKU-UPDATED"
            or before == after_ctid):
        raise ValueError
    return {
        "nested_loop": nested_loop,
        "hash_join": hash_join,
        "merge_join": merge_join,
        "buffers_reported": buffers_reported,
        "tuple_version_changed": True,
        "gin_index": True,
        "category_count": category_count,
        "vacuum_completed": True,
        "live_row_survived": True,
    }


def _triggers(config, run_id):
    """Show a status rule, an audit row, and a view insert, all inside lab.

    Commerce is not altered. Every trigger function qualifies its tables and
    keeps its search path on pg_catalog.
    """
    del run_id
    with _session(config, "course_migrator") as conn:
        conn.execute("SET LOCAL ROLE course_owner")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS lab.module_03_status (
                   order_key integer PRIMARY KEY,
                   status text NOT NULL
               )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS lab.module_03_status_audit (
                   audit_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                   order_key integer NOT NULL,
                   old_status text NOT NULL,
                   new_status text NOT NULL
               )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS lab.module_03_lines (
                   line_id integer PRIMARY KEY,
                   sku text NOT NULL,
                   quantity integer NOT NULL
               )"""
        )
        conn.execute(
            """CREATE OR REPLACE VIEW lab.module_03_line_entry AS
               SELECT line_id, sku, quantity FROM lab.module_03_lines"""
        )
        conn.execute(
            """CREATE OR REPLACE FUNCTION lab.module_03_reject_illegal_status()
               RETURNS trigger
               LANGUAGE plpgsql
               SET search_path = pg_catalog
               AS $fn$
               BEGIN
                   IF OLD.status = NEW.status THEN
                       RETURN NEW;
                   END IF;
                   IF (OLD.status, NEW.status) IN (
                       ('PENDING', 'PAID'),
                       ('PAID', 'SHIPPED'),
                       ('PAID', 'CANCELLED'),
                       ('PENDING', 'CANCELLED')
                   ) THEN
                       RETURN NEW;
                   END IF;
                   RAISE EXCEPTION 'illegal status transition';
               END;
               $fn$"""
        )
        conn.execute(
            """CREATE OR REPLACE FUNCTION lab.module_03_audit_status()
               RETURNS trigger
               LANGUAGE plpgsql
               SET search_path = pg_catalog
               AS $fn$
               BEGIN
                   IF OLD.status IS DISTINCT FROM NEW.status THEN
                       INSERT INTO lab.module_03_status_audit (order_key, old_status, new_status)
                       VALUES (NEW.order_key, OLD.status, NEW.status);
                   END IF;
                   RETURN NEW;
               END;
               $fn$"""
        )
        conn.execute(
            """CREATE OR REPLACE FUNCTION lab.module_03_line_entry_insert()
               RETURNS trigger
               LANGUAGE plpgsql
               SET search_path = pg_catalog
               AS $fn$
               BEGIN
                   INSERT INTO lab.module_03_lines (line_id, sku, quantity)
                   VALUES (NEW.line_id, NEW.sku, NEW.quantity);
                   RETURN NEW;
               END;
               $fn$"""
        )
        conn.execute(
            "DROP TRIGGER IF EXISTS module_03_status_transition ON lab.module_03_status"
        )
        conn.execute(
            """CREATE TRIGGER module_03_status_transition
               BEFORE UPDATE ON lab.module_03_status
               FOR EACH ROW
               EXECUTE FUNCTION lab.module_03_reject_illegal_status()"""
        )
        conn.execute(
            "DROP TRIGGER IF EXISTS module_03_status_audit ON lab.module_03_status"
        )
        conn.execute(
            """CREATE TRIGGER module_03_status_audit
               AFTER UPDATE ON lab.module_03_status
               FOR EACH ROW
               EXECUTE FUNCTION lab.module_03_audit_status()"""
        )
        conn.execute(
            "DROP TRIGGER IF EXISTS module_03_line_entry_insert ON lab.module_03_line_entry"
        )
        conn.execute(
            """CREATE TRIGGER module_03_line_entry_insert
               INSTEAD OF INSERT ON lab.module_03_line_entry
               FOR EACH ROW
               EXECUTE FUNCTION lab.module_03_line_entry_insert()"""
        )
        conn.execute("DELETE FROM lab.module_03_status_audit WHERE order_key IN (1, 2)")
        conn.execute("DELETE FROM lab.module_03_status WHERE order_key IN (1, 2)")
        conn.execute("DELETE FROM lab.module_03_lines WHERE line_id = 1")
        conn.execute(
            "INSERT INTO lab.module_03_status (order_key, status) VALUES (1, 'PENDING')"
        )
        conn.execute(
            "UPDATE lab.module_03_status SET status = 'PAID' WHERE order_key = 1"
        )
        status = conn.execute(
            "SELECT status FROM lab.module_03_status WHERE order_key = 1"
        ).fetchone()[0]
        audit = conn.execute(
            """SELECT old_status, new_status FROM lab.module_03_status_audit
               WHERE order_key = 1 ORDER BY audit_id"""
        ).fetchall()
        conn.execute("SAVEPOINT illegal")
        try:
            conn.execute(
                "UPDATE lab.module_03_status SET status = 'PENDING' WHERE order_key = 1"
            )
        except psycopg.Error as error:
            rejected = error.sqlstate
        else:
            raise ValueError
        conn.execute("ROLLBACK TO SAVEPOINT illegal")
        status_after = conn.execute(
            "SELECT status FROM lab.module_03_status WHERE order_key = 1"
        ).fetchone()[0]
        audit_after = conn.execute(
            """SELECT old_status, new_status FROM lab.module_03_status_audit
               WHERE order_key = 1 ORDER BY audit_id"""
        ).fetchall()
        conn.execute("SAVEPOINT extra")
        conn.execute(
            "INSERT INTO lab.module_03_status (order_key, status) VALUES (2, 'PENDING')"
        )
        conn.execute(
            "UPDATE lab.module_03_status SET status = 'PAID' WHERE order_key = 2"
        )
        extra_audit = conn.execute(
            "SELECT count(*) FROM lab.module_03_status_audit WHERE order_key = 2"
        ).fetchone()[0]
        conn.execute("ROLLBACK TO SAVEPOINT extra")
        extra_left = conn.execute(
            """SELECT (SELECT count(*) FROM lab.module_03_status WHERE order_key = 2)
                    + (SELECT count(*) FROM lab.module_03_status_audit WHERE order_key = 2)"""
        ).fetchone()[0]
        conn.execute(
            """INSERT INTO lab.module_03_line_entry (line_id, sku, quantity)
               VALUES (1, 'SKU-NVME-2TB', 1)"""
        )
        landed = conn.execute(
            "SELECT sku, quantity FROM lab.module_03_lines WHERE line_id = 1"
        ).fetchone()
    legal = status == "PAID" and audit == [("PENDING", "PAID")]
    rejected_clean = rejected == "P0001" and status_after == "PAID" and audit_after == audit
    rolled_back = extra_audit == 1 and extra_left == 0
    inserted = landed == ("SKU-NVME-2TB", 1)
    if not (legal and rejected_clean and rolled_back and inserted):
        raise ValueError
    return {
        "legal_transition_applied": True,
        "illegal_transition_rejected": True,
        "audit_row_written": True,
        "rejected_update_wrote_no_audit": True,
        "trigger_work_rolls_back": True,
        "instead_of_insert_landed": True,
    }


def _recursive(config, run_id):
    """Query a lab-only category hierarchy with WITH RECURSIVE and CYCLE detection.

    Commerce is not altered. The hierarchy table lives in lab and is read by
    course_analyst inside a read-only transaction.
    """
    del run_id
    with _session(config, "course_migrator") as conn:
        conn.execute("SET LOCAL ROLE course_owner")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS lab.module_03_categories (
                   category_id integer PRIMARY KEY,
                   parent_id integer REFERENCES lab.module_03_categories(category_id),
                   label text NOT NULL
               )"""
        )
        conn.execute("GRANT SELECT ON lab.module_03_categories TO course_app, course_analyst")
        conn.execute("DELETE FROM lab.module_03_categories")
        conn.execute(
            """INSERT INTO lab.module_03_categories (category_id, parent_id, label) VALUES
                   (1, NULL, 'Hardware'),
                   (2, 1, 'Storage'),
                   (3, 1, 'Cooling'),
                   (4, 2, 'NVMe SSDs'),
                   (5, 3, 'Thermal Compounds')"""
        )
    with _session(config, "course_analyst") as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        tree_rows = conn.execute(
            """WITH RECURSIVE tree AS (
                   SELECT category_id, parent_id, label, 0 AS depth, ARRAY[category_id] AS path
                   FROM lab.module_03_categories
                   WHERE parent_id IS NULL
                   UNION ALL
                   SELECT c.category_id, c.parent_id, c.label, t.depth + 1, t.path || c.category_id
                   FROM lab.module_03_categories AS c
                   JOIN tree AS t ON c.parent_id = t.category_id
               )
               SELECT category_id, depth, array_length(path, 1) AS path_len
               FROM tree
               ORDER BY depth, category_id"""
        ).fetchall()
        leaf_count = conn.execute(
            """SELECT count(*)::integer
               FROM lab.module_03_categories AS c
               WHERE NOT EXISTS (
                   SELECT 1 FROM lab.module_03_categories AS child
                   WHERE child.parent_id = c.category_id
               )"""
        ).fetchone()[0]
    with _session(config, "course_migrator") as conn:
        conn.execute("SET LOCAL ROLE course_owner")
        conn.execute("SAVEPOINT cycle_probe")
        conn.execute("UPDATE lab.module_03_categories SET parent_id = 4 WHERE category_id = 1")
        cycle_rows = conn.execute(
            """WITH RECURSIVE walk(category_id, parent_id) AS (
                   SELECT category_id, parent_id
                   FROM lab.module_03_categories
                   WHERE category_id = 1
                   UNION ALL
                   SELECT c.category_id, c.parent_id
                   FROM lab.module_03_categories AS c
                   JOIN walk AS w ON c.parent_id = w.category_id
               ) CYCLE category_id SET is_cycle USING path
               SELECT bool_or(is_cycle) FROM walk"""
        ).fetchone()[0]
        conn.execute("ROLLBACK TO SAVEPOINT cycle_probe")
    root_count = sum(1 for _, depth, _ in tree_rows if depth == 0)
    node_count = len(tree_rows)
    max_depth = max((depth for _, depth, _ in tree_rows), default=-1)
    if (root_count != 1 or node_count != 5 or max_depth != 2
            or leaf_count != 2 or cycle_rows is not True):
        raise ValueError
    return {
        "root_count": root_count,
        "node_count": node_count,
        "max_depth": max_depth,
        "leaf_count": leaf_count,
        "cycle_detected": True,
    }


def _rls(config, run_id):
    """Demonstrate fail-closed PostgreSQL Row-Level Security on a lab-only table.

    Commerce is not altered. The table is owned by course_owner; course_app and
    course_analyst are bound by a SELECT policy reading app.customer_id.
    """
    del run_id
    with _session(config, "course_migrator") as conn:
        conn.execute("SET LOCAL ROLE course_owner")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS lab.module_03_rls_orders (
                   order_key integer PRIMARY KEY,
                   customer_id integer NOT NULL,
                   total_cents integer NOT NULL CHECK (total_cents >= 0)
               )"""
        )
        conn.execute("GRANT SELECT ON lab.module_03_rls_orders TO course_app, course_analyst")
        conn.execute("ALTER TABLE lab.module_03_rls_orders ENABLE ROW LEVEL SECURITY")
        conn.execute(
            "DROP POLICY IF EXISTS module_03_customer_isolation ON lab.module_03_rls_orders"
        )
        conn.execute(
            """CREATE POLICY module_03_customer_isolation
               ON lab.module_03_rls_orders
               FOR SELECT
               TO course_app, course_analyst
               USING (
                   customer_id = NULLIF(current_setting('app.customer_id', true), '')::integer
               )"""
        )
        conn.execute("DELETE FROM lab.module_03_rls_orders WHERE order_key IN (101, 102)")
        conn.execute(
            """INSERT INTO lab.module_03_rls_orders (order_key, customer_id, total_cents) VALUES
                   (101, 1, 3200),
                   (102, 2, 1200)"""
        )
        rls_enabled = conn.execute(
            """SELECT c.relrowsecurity
               FROM pg_class AS c
               JOIN pg_namespace AS n ON n.oid = c.relnamespace
               WHERE n.nspname = 'lab' AND c.relname = 'module_03_rls_orders'"""
        ).fetchone()[0]
    with _session(config, "course_app") as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        unset_rows = conn.execute(
            "SELECT count(*)::integer FROM lab.module_03_rls_orders"
        ).fetchone()[0]
    with _session(config, "course_app") as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SET LOCAL app.customer_id = '1'")
        c1_rows = conn.execute(
            "SELECT order_key, customer_id, total_cents FROM lab.module_03_rls_orders ORDER BY order_key"
        ).fetchall()
    with _session(config, "course_app") as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SET LOCAL app.customer_id = '2'")
        c2_rows = conn.execute(
            "SELECT order_key, customer_id, total_cents FROM lab.module_03_rls_orders ORDER BY order_key"
        ).fetchall()
    isolated = (
        rls_enabled is True
        and unset_rows == 0
        and c1_rows == [(101, 1, 3200)]
        and c2_rows == [(102, 2, 1200)]
    )
    if not isolated:
        raise ValueError
    return {
        "rls_enabled": True,
        "unset_context_rows": unset_rows,
        "customer_1_rows": len(c1_rows),
        "customer_2_rows": len(c2_rows),
        "cross_tenant_isolated": True,
    }


_EXPERIMENTS = {"commit_rollback": _commit_rollback, "savepoints": _savepoints,
                "isolation": _isolation, "locking": _locking, "serializable": _serializable,
                "planner": _planner, "triggers": _triggers,
                "recursive": _recursive, "rls": _rls}


def run_experiment(config: Config, approval: Approval, name: str) -> dict:
    if name not in _EXPERIMENTS:
        raise LabError("Unknown experiment.")
    _guard(config, approval, "run:" + name)
    _ready(config)
    run_id = uuid.uuid4()
    try:
        result = _EXPERIMENTS[name](config, run_id)
        return {"ok": result.get("outcome") != "inconclusive", "run_id": str(run_id),
                "experiment": name, "result": result}
    except Exception as error:
        # Preserve the ID for explicit, authorized cleanup of partially committed rows.
        return {"ok": False, "run_id": str(run_id), "experiment": name,
                **_failure(error), "cleanup_may_be_required": True}


def cleanup(config: Config, approval: Approval, run_id: str) -> dict:
    if not isinstance(run_id, str):
        raise LabError("Invalid action.")
    action = "cleanup:" + run_id
    _validate_action(action)
    _guard(config, approval, action)
    _ready(config)
    try:
        with _session(config, "course_app") as conn:
            conn.execute("DELETE FROM lab.module_03_txn_rows WHERE run_id=%s", (uuid.UUID(run_id),))
        return {"ok": True, "run_id": run_id}
    except Exception as error:
        raise LabError("Cleanup failed: " + _failure(error)["error"] + ".") from None


def report_json(report: dict) -> str:
    """Export only typed, allowlisted report fields; discard all other content."""
    booleans = {"ok", "cleanup_may_be_required", "null_is_null", "committed",
                "rollback_preserved_committed_value", "savepoint_recovered",
                "read_committed_refreshes", "repeatable_read_snapshot", "ordered_completed",
                "repeatable_read_invariant_violated", "invariant_preserved",
                "nested_loop", "hash_join", "merge_join", "buffers_reported",
                "tuple_version_changed", "gin_index", "vacuum_completed",
                "live_row_survived", "legal_transition_applied",
                "illegal_transition_rejected", "audit_row_written",
                "rejected_update_wrote_no_audit", "trigger_work_rolls_back",
                "instead_of_insert_landed", "cycle_detected", "rls_enabled",
                "cross_tenant_isolated"}
    numbers = {"integer_division", "orders_with_items", "order_item_count",
               "positive_price_count", "ranked_order_count", "retry_attempts",
               "deadlock_timeout", "lock_timeout", "statement_timeout",
               "category_count", "root_count", "node_count", "max_depth",
               "leaf_count", "unset_context_rows", "customer_1_rows",
               "customer_2_rows"}
    strings = {
        "experiment": set(_NAMES),
        "error": set(_SQLSTATES.values()) | {"verification_failed", "connection_failed",
                                               "commit_outcome_unknown"},
        "sqlstate": set(_SQLSTATES),
        "duplicate_sqlstate": {"23505"}, "aborted_sqlstate": {"25P02"},
        "nowait_sqlstate": {"55P03"}, "deadlock_sqlstate": {"40P01"},
        "conflict_sqlstate": {"40001"}, "outcome": {"observed", "inconclusive"},
        "reason": {"unsupported_timeout_configuration", "locking_timeout_or_connection"},
        "retry_decision": {"debit", "decline"}, "integer_type": {"integer"},
        "numeric_division": {"2.5"},
        "hypothetical_new_york_noon_utc": {"2024-01-15T17:00:00"},
        "checks": {"PostgreSQL 19 (or 18), identities, ownership, commerce schema and access"},
        "check": {"database", "course_migrator", "course_app", "course_analyst"},
    }

    def clean(data):
        if not isinstance(data, dict):
            return {}
        output = {}
        for key, value in data.items():
            if not isinstance(key, str):
                continue
            if key in booleans and type(value) is bool:
                output[key] = value
            elif key == "null_equals_null" and value is None:
                output[key] = None
            elif key in numbers and type(value) is int and 0 <= value <= 2**63 - 1:
                output[key] = value
            elif key in strings and isinstance(value, str) and value in strings[key]:
                output[key] = value
            elif key == "run_id" and isinstance(value, str):
                try:
                    parsed = uuid.UUID(value)
                    if str(parsed) == value and parsed.version == 4:
                        output[key] = value
                except ValueError:
                    pass
            elif key in {"result", "timeouts_ms"} and isinstance(value, dict):
                output[key] = clean(value)
        return output
    return json.dumps(clean(report), sort_keys=True, ensure_ascii=True)
