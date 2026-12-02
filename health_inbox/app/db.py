"""SQLite schema, migrations and queries. No ORM.

Each thread opens its own connection with `connect()`. Writes are short, so
the default rollback journal plus a busy timeout is enough for one ingestion
task and a handful of web requests.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Sequence

# One entry per schema version. Never edit an entry that has shipped; append.
MIGRATIONS: tuple[str, ...] = (
    """
    CREATE TABLE person (
      id          INTEGER PRIMARY KEY,
      name        TEXT NOT NULL UNIQUE,
      created_at  TEXT NOT NULL,
      archived    INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE device (
      id            INTEGER PRIMARY KEY,
      kind          TEXT NOT NULL,
      name          TEXT NOT NULL,
      ha_device_id  TEXT UNIQUE,
      config        TEXT NOT NULL
    );

    CREATE TABLE measurement (
      id           INTEGER PRIMARY KEY,
      device_id    INTEGER NOT NULL REFERENCES device(id),
      kind         TEXT NOT NULL,
      measured_at  TEXT NOT NULL,
      person_id    INTEGER REFERENCES person(id),
      assigned_at  TEXT,
      ingested_at  TEXT NOT NULL,
      source_key   TEXT NOT NULL,
      UNIQUE (device_id, source_key)
    );

    CREATE TABLE value (
      measurement_id  INTEGER NOT NULL REFERENCES measurement(id) ON DELETE CASCADE,
      metric          TEXT NOT NULL,
      num             REAL,
      text            TEXT,
      unit            TEXT,
      PRIMARY KEY (measurement_id, metric)
    );

    -- The newest reading ingestion has seen per device. Home Assistant keeps
    -- each sensor's current state, so that one reading is offered again on
    -- every catch-up. Remembering it here, apart from `measurement`, stops a
    -- deleted measurement from coming back, and lets readings without a
    -- device timestamp be recognised after HA restarts and resets their
    -- last_changed.
    CREATE TABLE ingest_cursor (
      device_id    INTEGER PRIMARY KEY REFERENCES device(id) ON DELETE CASCADE,
      source_key   TEXT NOT NULL,
      primary_num  REAL
    );

    CREATE INDEX measurement_measured_at ON measurement(measured_at);
    CREATE INDEX measurement_person ON measurement(person_id, measured_at);
    """,
    # 2: devices are chosen in the app instead of the options, and a device's
    # kind is the kind of what it measures, not a brand. A device that is no
    # longer watched keeps its row for as long as it has measurements.
    """
    ALTER TABLE device ADD COLUMN watched INTEGER NOT NULL DEFAULT 1;
    UPDATE device SET kind = 'blood_pressure' WHERE kind = 'omron_bp';
    UPDATE device SET kind = 'body_composition' WHERE kind = 'xiaomi_scale';
    """,
    # 3: choices made by hand about which entity carries which metric. They
    # were an app option before; now they are made in the app, from lists.
    """
    CREATE TABLE entity_override (
      entity_id     TEXT PRIMARY KEY,
      ha_device_id  TEXT NOT NULL,
      metric        TEXT NOT NULL
    );
    CREATE INDEX entity_override_device ON entity_override(ha_device_id);
    """,
    # 4: phones that fetch one person's measurements, and what each has been
    # sent. Only a hash of a phone's token is kept: the database is in backups
    # and can be downloaded. One measurement can yield several samples on the
    # phone (blood pressure and heart rate), each acknowledged separately.
    """
    CREATE TABLE sync_link (
      id            INTEGER PRIMARY KEY,
      person_id     INTEGER NOT NULL REFERENCES person(id) ON DELETE CASCADE,
      name          TEXT NOT NULL,
      token_hash    TEXT NOT NULL UNIQUE,
      created_at    TEXT NOT NULL,
      since         TEXT,
      last_seen_at  TEXT
    );
    CREATE TABLE sync_delivery (
      link_id         INTEGER NOT NULL REFERENCES sync_link(id) ON DELETE CASCADE,
      measurement_id  INTEGER NOT NULL REFERENCES measurement(id) ON DELETE CASCADE,
      sample          TEXT NOT NULL,
      delivered_at    TEXT NOT NULL,
      PRIMARY KEY (link_id, measurement_id, sample)
    );
    CREATE INDEX sync_delivery_measurement ON sync_delivery(measurement_id);
    """,
    # v5: what the owner sets in the UI, starting with the address phones use.
    """
    CREATE TABLE setting (
      key    TEXT PRIMARY KEY,
      value  TEXT NOT NULL
    );
    """,
)


class DbError(Exception):
    """A rule of the data model was broken (duplicate name, person in use, ...)."""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        folder = os.path.dirname(os.path.abspath(path))
        os.makedirs(folder, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    """Bring the schema up to date. Returns the resulting version."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > len(MIGRATIONS):
        raise DbError(
            f"database is at schema version {version}, newer than this app "
            f"supports ({len(MIGRATIONS)})"
        )
    for number in range(version, len(MIGRATIONS)):
        # executescript commits any open transaction first, so wrap each
        # migration and its version bump in one explicit transaction.
        conn.executescript(
            f"BEGIN;\n{MIGRATIONS[number]}\nPRAGMA user_version = {number + 1};\nCOMMIT;"
        )
    return len(MIGRATIONS)


# --- people ---------------------------------------------------------------


def list_people(conn: sqlite3.Connection, *, include_archived: bool = True) -> list[sqlite3.Row]:
    where = "" if include_archived else "WHERE p.archived = 0"
    return conn.execute(
        f"""
        SELECT p.id, p.name, p.created_at, p.archived,
               (SELECT COUNT(*) FROM measurement m WHERE m.person_id = p.id) AS measurements
        FROM person p {where}
        ORDER BY p.archived, p.name COLLATE NOCASE
        """
    ).fetchall()


def get_person(conn: sqlite3.Connection, person_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM person WHERE id = ?", (person_id,)).fetchone()


def _clean_name(name: str) -> str:
    name = " ".join(name.split())
    if not name:
        raise DbError("A name is required.")
    if len(name) > 80:
        raise DbError("That name is too long (80 characters at most).")
    return name


def create_person(conn: sqlite3.Connection, name: str) -> int:
    name = _clean_name(name)
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO person (name, created_at) VALUES (?, ?)", (name, utcnow())
            )
    except sqlite3.IntegrityError as err:
        raise DbError(f"There is already a person called {name}.") from err
    return int(cur.lastrowid)


def rename_person(conn: sqlite3.Connection, person_id: int, name: str) -> None:
    name = _clean_name(name)
    try:
        with conn:
            cur = conn.execute("UPDATE person SET name = ? WHERE id = ?", (name, person_id))
    except sqlite3.IntegrityError as err:
        raise DbError(f"There is already a person called {name}.") from err
    if cur.rowcount == 0:
        raise DbError("That person no longer exists.")


def set_person_archived(conn: sqlite3.Connection, person_id: int, archived: bool) -> None:
    with conn:
        cur = conn.execute(
            "UPDATE person SET archived = ? WHERE id = ?", (1 if archived else 0, person_id)
        )
    if cur.rowcount == 0:
        raise DbError("That person no longer exists.")


def delete_person(conn: sqlite3.Connection, person_id: int) -> None:
    """Hard delete, allowed only while the person has no measurements."""
    with conn:
        used = conn.execute(
            "SELECT COUNT(*) FROM measurement WHERE person_id = ?", (person_id,)
        ).fetchone()[0]
        if used:
            raise DbError(
                "This person has measurements and cannot be deleted. Archive them instead."
            )
        conn.execute("DELETE FROM person WHERE id = ?", (person_id,))


# --- devices --------------------------------------------------------------


def watch_device(
    conn: sqlite3.Connection, *, kind: str, name: str, ha_device_id: str, config: dict
) -> int:
    """Start watching a Home Assistant device, or update one already known."""
    payload = json.dumps(config, sort_keys=True)
    with conn:
        conn.execute(
            """
            INSERT INTO device (kind, name, ha_device_id, config, watched) VALUES (?, ?, ?, ?, 1)
            ON CONFLICT (ha_device_id) DO UPDATE
              SET kind = excluded.kind, name = excluded.name, config = excluded.config,
                  watched = 1
            """,
            (kind, name, ha_device_id, payload),
        )
    row = conn.execute("SELECT id FROM device WHERE ha_device_id = ?", (ha_device_id,)).fetchone()
    return int(row["id"])


def update_device(
    conn: sqlite3.Connection, device_id: int, *, name: str, config: dict, kind: str | None = None
) -> None:
    """Record what ingestion found for a watched device on this connection.

    `kind` is left as it is when the device could not be recognised.
    """
    payload = json.dumps(config, sort_keys=True)
    with conn:
        conn.execute(
            "UPDATE device SET name = ?, config = ?, kind = COALESCE(?, kind) WHERE id = ?",
            (name, payload, kind, device_id),
        )


def unwatch_device(conn: sqlite3.Connection, ha_device_id: str) -> bool:
    """Stop watching a device. Its measurements stay.

    The device row stays too while measurements refer to it; without any it
    is removed. Returns False when the device was not being watched.
    """
    with conn:
        row = conn.execute(
            "SELECT id FROM device WHERE ha_device_id = ? AND watched = 1", (ha_device_id,)
        ).fetchone()
        if row is None:
            return False
        used = conn.execute(
            "SELECT COUNT(*) FROM measurement WHERE device_id = ?", (row["id"],)
        ).fetchone()[0]
        if used:
            conn.execute("UPDATE device SET watched = 0 WHERE id = ?", (row["id"],))
        else:
            conn.execute("DELETE FROM device WHERE id = ?", (row["id"],))
    return True


def overrides_by_device(conn: sqlite3.Connection) -> dict[str, dict[str, str]]:
    """Entity choices made by hand: ha_device_id -> {entity_id: metric or "ignore"}."""
    found: dict[str, dict[str, str]] = {}
    for row in conn.execute("SELECT entity_id, ha_device_id, metric FROM entity_override"):
        found.setdefault(row["ha_device_id"], {})[row["entity_id"]] = row["metric"]
    return found


def set_overrides(conn: sqlite3.Connection, ha_device_id: str, choices: dict[str, str]) -> None:
    """Replace the choices made by hand for one device.

    An entity left out of `choices` goes back to automatic mapping.
    """
    with conn:
        conn.execute("DELETE FROM entity_override WHERE ha_device_id = ?", (ha_device_id,))
        # An entity belongs to one device: a choice made for it elsewhere is replaced.
        conn.executemany(
            "INSERT OR REPLACE INTO entity_override (entity_id, ha_device_id, metric) VALUES (?, ?, ?)",
            [(entity_id, ha_device_id, metric) for entity_id, metric in sorted(choices.items())],
        )


def list_devices(conn: sqlite3.Connection, *, watched: bool | None = None) -> list[sqlite3.Row]:
    """Devices with their last ingestion time. `watched` filters when given."""
    where = "" if watched is None else f"WHERE d.watched = {1 if watched else 0}"
    return conn.execute(
        f"""
        SELECT d.*,
               (SELECT MAX(m.ingested_at) FROM measurement m WHERE m.device_id = d.id)
                 AS last_ingested_at,
               (SELECT COUNT(*) FROM measurement m WHERE m.device_id = d.id) AS measurements
        FROM device d {where} ORDER BY d.name COLLATE NOCASE
        """
    ).fetchall()


# --- measurements ---------------------------------------------------------


@dataclass(frozen=True)
class MetricValue:
    """One stored value. Exactly one of `num` and `text` is normally set."""

    metric: str
    num: float | None = None
    text: str | None = None
    unit: str | None = None


def insert_measurement(
    conn: sqlite3.Connection,
    *,
    device_id: int,
    kind: str,
    measured_at: str,
    source_key: str,
    values: Iterable[MetricValue],
) -> int | None:
    """Store one measurement with its values.

    Returns the new id, or None when (device_id, source_key) already exists,
    which makes re-ingesting the same reading a no-op.
    """
    with conn:
        cur = conn.execute(
            """
            INSERT INTO measurement (device_id, kind, measured_at, ingested_at, source_key)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (device_id, source_key) DO NOTHING
            """,
            (device_id, kind, measured_at, utcnow(), source_key),
        )
        if cur.rowcount == 0:
            return None
        measurement_id = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO value (measurement_id, metric, num, text, unit) VALUES (?, ?, ?, ?, ?)",
            [(measurement_id, v.metric, v.num, v.text, v.unit) for v in values],
        )
    return measurement_id


def store_reading(
    conn: sqlite3.Connection,
    *,
    device_id: int,
    kind: str,
    measured_at: str,
    source_key: str,
    values: Iterable[MetricValue],
    primary_num: float | None = None,
    uncertain: bool = False,
) -> int | None:
    """Ingest one reading, skipping it if it was seen before.

    On top of the UNIQUE constraint this consults the device's ingest cursor:

    - a reading with the cursor's source_key was already ingested, even if
      its measurement has since been deleted;
    - an `uncertain` reading (one that may just be Home Assistant restoring an
      old value under a new timestamp) is skipped when its primary value
      equals the last one seen.

    Returns the new measurement id, or None when the reading was skipped.
    """
    cursor = conn.execute(
        "SELECT source_key, primary_num FROM ingest_cursor WHERE device_id = ?", (device_id,)
    ).fetchone()
    if cursor is not None:
        if cursor["source_key"] == source_key:
            return None
        if uncertain and primary_num is not None and cursor["primary_num"] == primary_num:
            return None
    measurement_id = insert_measurement(
        conn,
        device_id=device_id,
        kind=kind,
        measured_at=measured_at,
        source_key=source_key,
        values=values,
    )
    with conn:
        conn.execute(
            """
            INSERT INTO ingest_cursor (device_id, source_key, primary_num) VALUES (?, ?, ?)
            ON CONFLICT (device_id) DO UPDATE
              SET source_key = excluded.source_key, primary_num = excluded.primary_num
            """,
            (device_id, source_key, primary_num),
        )
    return measurement_id


@dataclass(frozen=True)
class Filters:
    """Filters of the measurements table.

    `person` is "unassigned", "all", or a person id as text. The date bounds
    are UTC ISO timestamps: `since` inclusive, `until` exclusive.
    """

    person: str = "unassigned"
    kind: str = ""
    since: str | None = None
    until: str | None = None

    def where(self) -> tuple[str, list]:
        clauses: list[str] = []
        params: list = []
        if self.person == "unassigned":
            clauses.append("m.person_id IS NULL")
        elif self.person != "all":
            clauses.append("m.person_id = ?")
            params.append(int(self.person))
        if self.kind:
            clauses.append("m.kind = ?")
            params.append(self.kind)
        if self.since:
            clauses.append("m.measured_at >= ?")
            params.append(self.since)
        if self.until:
            clauses.append("m.measured_at < ?")
            params.append(self.until)
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


@dataclass(frozen=True)
class Measurement:
    id: int
    kind: str
    measured_at: str
    ingested_at: str
    assigned_at: str | None
    source_key: str
    device_id: int
    device_name: str
    person_id: int | None
    person_name: str | None
    values: dict[str, MetricValue]


_SELECT = """
    SELECT m.id, m.kind, m.measured_at, m.ingested_at, m.assigned_at, m.source_key,
           m.device_id, d.name AS device_name, m.person_id, p.name AS person_name
    FROM measurement m
    JOIN device d ON d.id = m.device_id
    LEFT JOIN person p ON p.id = m.person_id
"""


def _with_values(conn: sqlite3.Connection, rows: Sequence[sqlite3.Row]) -> list[Measurement]:
    values: dict[int, dict[str, MetricValue]] = {row["id"]: {} for row in rows}
    ids = list(values)
    # Stay well under SQLite's bound-parameter limit.
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        marks = ",".join("?" * len(chunk))
        for v in conn.execute(
            f"SELECT * FROM value WHERE measurement_id IN ({marks}) ORDER BY metric", chunk
        ):
            values[v["measurement_id"]][v["metric"]] = MetricValue(
                v["metric"], v["num"], v["text"], v["unit"]
            )
    return [
        Measurement(
            id=row["id"],
            kind=row["kind"],
            measured_at=row["measured_at"],
            ingested_at=row["ingested_at"],
            assigned_at=row["assigned_at"],
            source_key=row["source_key"],
            device_id=row["device_id"],
            device_name=row["device_name"],
            person_id=row["person_id"],
            person_name=row["person_name"],
            values=values[row["id"]],
        )
        for row in rows
    ]


def count_measurements(conn: sqlite3.Connection, filters: Filters) -> int:
    where, params = filters.where()
    return conn.execute(f"SELECT COUNT(*) FROM measurement m{where}", params).fetchone()[0]


def list_measurements(
    conn: sqlite3.Connection, filters: Filters, *, limit: int | None = None, offset: int = 0
) -> list[Measurement]:
    where, params = filters.where()
    sql = f"{_SELECT}{where} ORDER BY m.measured_at DESC, m.id DESC"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params += [limit, offset]
    return _with_values(conn, conn.execute(sql, params).fetchall())


def get_measurement(conn: sqlite3.Connection, measurement_id: int) -> Measurement | None:
    rows = conn.execute(f"{_SELECT} WHERE m.id = ?", (measurement_id,)).fetchall()
    found = _with_values(conn, rows)
    return found[0] if found else None


def list_kinds(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT DISTINCT kind FROM measurement ORDER BY kind")]


def assign(conn: sqlite3.Connection, measurement_ids: Sequence[int], person_id: int | None) -> int:
    """Assign measurements to a person, or unassign them with person_id=None.

    Returns the number of measurements changed.
    """
    if not measurement_ids:
        return 0
    with conn:
        if person_id is not None:
            person = get_person(conn, person_id)
            if person is None:
                raise DbError("That person no longer exists.")
            if person["archived"]:
                raise DbError(f"{person['name']} is archived and cannot be assigned.")
        changed = 0
        assigned_at = utcnow() if person_id is not None else None
        for start in range(0, len(measurement_ids), 500):
            chunk = list(measurement_ids[start : start + 500])
            marks = ",".join("?" * len(chunk))
            cur = conn.execute(
                f"UPDATE measurement SET person_id = ?, assigned_at = ? WHERE id IN ({marks})",
                [person_id, assigned_at, *chunk],
            )
            changed += cur.rowcount
    return changed


def delete_measurement(conn: sqlite3.Connection, measurement_id: int) -> bool:
    with conn:
        cur = conn.execute("DELETE FROM measurement WHERE id = ?", (measurement_id,))
    return cur.rowcount > 0


# --- phone links ------------------------------------------------------------


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_link(
    conn: sqlite3.Connection, person_id: int, name: str, *, include_history: bool = True
) -> tuple[int, str]:
    """Register a phone for a person. Returns the link id and its token.

    The token is returned once and never stored: only its hash is. With
    `include_history` off the phone gets measurements taken from now on.
    """
    name = " ".join(name.split())
    if not name:
        raise DbError("Give the phone a name.")
    if len(name) > 80:
        raise DbError("That name is too long (80 characters at most).")
    person = get_person(conn, person_id)
    if person is None:
        raise DbError("That person no longer exists.")
    token = secrets.token_urlsafe(32)
    now = utcnow()
    with conn:
        cur = conn.execute(
            "INSERT INTO sync_link (person_id, name, token_hash, created_at, since) VALUES (?, ?, ?, ?, ?)",
            (person_id, name, _token_hash(token), now, None if include_history else now),
        )
    return int(cur.lastrowid), token


def find_link(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    """The link a token belongs to, with the person's name, or None."""
    return conn.execute(
        """
        SELECT l.*, p.name AS person_name FROM sync_link l JOIN person p ON p.id = l.person_id
        WHERE l.token_hash = ?
        """,
        (_token_hash(token),),
    ).fetchone()


def get_link(conn: sqlite3.Connection, link_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT l.*, p.name AS person_name FROM sync_link l JOIN person p ON p.id = l.person_id
        WHERE l.id = ?
        """,
        (link_id,),
    ).fetchone()


def list_links(conn: sqlite3.Connection, person_id: int | None = None) -> list[sqlite3.Row]:
    """The phones of one person, or of everyone, grouped by person."""
    return conn.execute(
        """
        SELECT l.*, p.name AS person_name,
               (SELECT COUNT(DISTINCT d.measurement_id) FROM sync_delivery d WHERE d.link_id = l.id)
                 AS measurements_sent
        FROM sync_link l JOIN person p ON p.id = l.person_id
        WHERE ?1 IS NULL OR l.person_id = ?1
        ORDER BY p.name COLLATE NOCASE, l.created_at, l.id
        """,
        (person_id,),
    ).fetchall()


def count_links(conn: sqlite3.Connection) -> dict[int, int]:
    """Number of linked phones per person id."""
    return {
        row["person_id"]: row["phones"]
        for row in conn.execute("SELECT person_id, COUNT(*) AS phones FROM sync_link GROUP BY person_id")
    }


def delete_link(conn: sqlite3.Connection, link_id: int) -> bool:
    with conn:
        cur = conn.execute("DELETE FROM sync_link WHERE id = ?", (link_id,))
    return cur.rowcount > 0


def get_setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    """Store a setting. An empty value removes it."""
    with conn:
        if value:
            conn.execute(
                "INSERT INTO setting (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        else:
            conn.execute("DELETE FROM setting WHERE key = ?", (key,))


def touch_link(conn: sqlite3.Connection, link_id: int) -> None:
    with conn:
        conn.execute("UPDATE sync_link SET last_seen_at = ? WHERE id = ?", (utcnow(), link_id))


def link_measurements(conn: sqlite3.Connection, link: sqlite3.Row) -> list[Measurement]:
    """The measurements a phone is entitled to: its person's, oldest first."""
    filters = Filters(person=str(link["person_id"]), since=link["since"])
    return list(reversed(list_measurements(conn, filters)))


def delivered_samples(conn: sqlite3.Connection, link_id: int) -> set[tuple[int, str]]:
    return {
        (row["measurement_id"], row["sample"])
        for row in conn.execute("SELECT measurement_id, sample FROM sync_delivery WHERE link_id = ?", (link_id,))
    }


def mark_delivered(conn: sqlite3.Connection, link: sqlite3.Row, measurement_id: int, sample: str) -> bool:
    """Record that a phone stored one sample of a measurement.

    Returns False when the measurement is not this phone's person's, so a
    phone can only acknowledge what it was offered. Repeating is harmless.
    """
    with conn:
        owner = conn.execute(
            "SELECT person_id FROM measurement WHERE id = ?", (measurement_id,)
        ).fetchone()
        if owner is None or owner["person_id"] != link["person_id"]:
            return False
        conn.execute(
            """
            INSERT INTO sync_delivery (link_id, measurement_id, sample, delivered_at) VALUES (?, ?, ?, ?)
            ON CONFLICT (link_id, measurement_id, sample) DO NOTHING
            """,
            (link["id"], measurement_id, sample, utcnow()),
        )
    return True


def deliveries(conn: sqlite3.Connection, measurement_ids: Sequence[int]) -> dict[int, list[sqlite3.Row]]:
    """Where measurements have been sent: per measurement, one row per phone."""
    found: dict[int, list[sqlite3.Row]] = {}
    for start in range(0, len(measurement_ids), 500):
        chunk = list(measurement_ids[start : start + 500])
        marks = ",".join("?" * len(chunk))
        for row in conn.execute(
            f"""
            SELECT d.measurement_id, l.name AS phone, p.name AS person_name, MAX(d.delivered_at) AS delivered_at
            FROM sync_delivery d JOIN sync_link l ON l.id = d.link_id JOIN person p ON p.id = l.person_id
            WHERE d.measurement_id IN ({marks})
            GROUP BY d.measurement_id, l.id ORDER BY delivered_at
            """,
            chunk,
        ):
            found.setdefault(row["measurement_id"], []).append(row)
    return found


def snapshot(conn: sqlite3.Connection, target_path: str) -> None:
    """Write a consistent copy of the database to `target_path`."""
    target = sqlite3.connect(target_path)
    try:
        conn.backup(target)
    finally:
        target.close()
