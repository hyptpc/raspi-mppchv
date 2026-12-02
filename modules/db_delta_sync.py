"""Send appended HV SQLite rows and collect them in local read replicas."""

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import NamedTemporaryFile
import time

import yaml

from modules.db_runs import database_paths

TABLES = {"measurements": "measurements", "action_log": "action_logs"}
PROTOCOL_VERSION = 1
BATCH_SIZE = 256
MAX_MESSAGE_BYTES = 2 * 1024 * 1024
SQLITE_TIMEOUT = 2
SITE_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
SYNC_ERRORS = (OSError, RuntimeError, ValueError, TypeError, KeyError, sqlite3.Error, yaml.YAMLError)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def read_config(path):
    data = yaml.safe_load(Path(path).read_text())
    if not isinstance(data, dict):
        raise ValueError(f"Expected a YAML mapping in {path}")
    return data


def directory(value):
    if not isinstance(value, str) or not value:
        raise ValueError("Expected a directory path")
    return Path(value).expanduser().resolve()


def interval(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Interval must be finite and positive")
    return seconds


@dataclass(frozen=True)
class Site:
    name: str
    suffix: str
    exchange_root: Path

    def __post_init__(self):
        if not isinstance(self.name, str) or not SITE_NAME.fullmatch(self.name):
            raise ValueError(f"Invalid site identifier: {self.name!r}")
        if not isinstance(self.suffix, str) or not self.suffix:
            raise ValueError(f"{self.name}: a nonempty databases.db_suffix is required")
        database_paths(".", self.suffix)

    @property
    def exchange(self):
        return self.exchange_root / self.name / self.suffix

    def read(self, filename):
        raw = read_bytes(self.exchange / filename)
        data = json.loads(raw)
        if not isinstance(data, dict) or (
            data.get("version"), data.get("site"), data.get("run")
        ) != (PROTOCOL_VERSION, self.name, self.suffix):
            raise ValueError(f"{filename}: unexpected protocol, site or run")
        return data

    def publish(self, filename, **payload):
        data = encode({
            "version": PROTOCOL_VERSION,
            "site": self.name,
            "run": self.suffix,
            **payload,
        })
        if len(data) > MAX_MESSAGE_BYTES:
            raise ValueError(f"{filename}: message exceeds {MAX_MESSAGE_BYTES} bytes")
        path = self.exchange / filename
        try:
            if read_bytes(path) == data:
                return 0
        except FileNotFoundError:
            pass
        with temporary_file(path.parent) as temp:
            with temp.open("wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        return len(data)


def read_bytes(path):
    with path.open("rb") as stream:
        data = stream.read(MAX_MESSAGE_BYTES + 1)
    if len(data) > MAX_MESSAGE_BYTES:
        raise ValueError(f"{path}: oversized message")
    return data


@contextmanager
def temporary_file(parent):
    with NamedTemporaryFile(dir=parent, prefix=".hv-delta-", delete=False) as stream:
        path = Path(stream.name)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


@contextmanager
def single_process(lock_path):
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"Already running: {lock_path}") from error
        yield


def connect(path, mode="ro", *, snapshot=False):
    uri = path.as_uri() + f"?mode={mode}"
    if snapshot:
        uri += "&immutable=1"
    return sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT)


def schema(db, table):
    info = db.execute(f"PRAGMA table_info({table})").fetchall()
    if not info or info[0][1:3] != ("id", "INTEGER") or info[0][5] != 1:
        raise ValueError(f"{table}: expected an integer id primary key as the first column")
    return [list(column) for column in info]


def marker(row):
    return [0, None] if row is None else [row[0], hashlib.sha256(encode(row)).hexdigest()]


def latest(db, table):
    return db.execute(f"SELECT * FROM {table} ORDER BY id DESC LIMIT 1").fetchone()


def verify_marker(db, table, committed):
    if (not isinstance(committed, list) or len(committed) != 2
            or type(committed[0]) is not int or committed[0] < 0):
        raise ValueError(f"{table}: invalid committed ID")
    saved = db.execute(f"SELECT * FROM {table} WHERE id=?", (committed[0],)).fetchone()
    if marker(saved) != committed:
        raise ValueError(f"{table}: committed row {committed[0]} differs from this database")


def extract(db, table, committed):
    db.execute("BEGIN")
    verify_marker(db, table, committed)
    columns = schema(db, table)
    rows = db.execute(
        f"SELECT * FROM {table} WHERE id>? ORDER BY id LIMIT ?", (committed[0], BATCH_SIZE)
    ).fetchall()
    return {"base": committed, "schema": columns, "rows": rows}


def apply(db, table, batch):
    db.execute("BEGIN IMMEDIATE")
    info = schema(db, table)
    if info != batch["schema"]:
        raise ValueError(f"{table}: source and replica schemas differ")
    verify_marker(db, table, batch["base"])
    last_id = batch["base"][0]
    current = marker(latest(db, table))[0]
    rows = batch["rows"]
    if not isinstance(rows, list) or len(rows) > BATCH_SIZE:
        raise ValueError(f"{table}: invalid row batch")

    inserted = []
    for row in rows:
        if (not isinstance(row, list) or len(row) != len(info)
                or type(row[0]) is not int or row[0] <= last_id):
            raise ValueError(f"{table}: invalid or out-of-order row")
        last_id = row[0]
        if last_id <= current:
            actual = db.execute(f"SELECT * FROM {table} WHERE id=?", (last_id,)).fetchone()
            if actual != tuple(row):
                raise ValueError(f"{table}: replay differs at ID {last_id}")
        else:
            inserted.append(row)
    params = ", ".join("?" for _ in info)
    db.executemany(f"INSERT INTO {table} VALUES ({params})", inserted)
    db.commit()
    return len(inserted)


@dataclass(frozen=True)
class Replica:
    site: Site
    root: Path
    bootstrap: Path

    @property
    def files(self):
        return database_paths(self.root / self.site.name, self.site.suffix)

    def prepare(self):
        files = self.files
        parent = files["measurements"].parent
        if parent.is_symlink():
            raise ValueError(f"Replica directory is a symlink: {parent}")
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        seed_files = database_paths(self.bootstrap, self.site.suffix)
        for kind, target in files.items():
            original = seed_files[kind]
            if target.is_symlink():
                raise ValueError(f"Replica is a symlink: {target}")
            if target.is_file():
                if original.is_file() and target.samefile(original):
                    raise ValueError(f"Replica and bootstrap are the same file: {target}")
                continue
            with temporary_file(parent) as temp, closing(connect(original, snapshot=True)) as src:
                with closing(connect(temp, "rw")) as copy:
                    src.backup(copy, pages=512, sleep=.05)
                    copy.execute("PRAGMA journal_mode=DELETE")
                    if copy.execute("PRAGMA quick_check").fetchone() != ("ok",):
                        raise ValueError(f"Bootstrap integrity check failed: {original}")
                    schema(copy, TABLES[kind])
                os.replace(temp, target)

    def receive(self):
        self.prepare()
        committed = {}
        for kind, table in TABLES.items():
            with closing(connect(self.files[kind])) as db:
                committed[kind] = marker(latest(db, table))
        try:
            batches = self.site.read("delta.json")["batches"]
        except FileNotFoundError:
            batches = None

        # A rebuilt replica may be older than the last outbound batch. Publish
        # its real head so the sender can regenerate the missing rows.
        if batches is None or any(batches[kind]["base"][0] > mark[0] for kind, mark in committed.items()):
            self.site.publish("ack.json", committed=committed)
            return None

        inserted = {}
        for kind, table in TABLES.items():
            with closing(connect(self.files[kind], "rw")) as db:
                inserted[kind] = apply(db, table, batches[kind])
                committed[kind] = marker(latest(db, table))
        self.site.publish("ack.json", committed=committed)
        if any(inserted.values()):
            ids = {kind: value[0] for kind, value in committed.items()}
            return f"appended {inserted}, IDs {ids}"
        return None


def send(site, source_files):
    try:
        committed = site.read("ack.json")["committed"]
    except FileNotFoundError:
        return None
    batches = {}
    for kind, table in TABLES.items():
        with closing(connect(source_files[kind])) as db:
            batches[kind] = extract(db, table, committed[kind])
    counts = {kind: len(batch["rows"]) for kind, batch in batches.items()}
    if any(counts.values()):
        size = site.publish("delta.json", batches=batches)
        if size:
            return f"sent {counts}, {size} bytes"
    return None


def receiver_config(path):
    config = read_config(path)
    exchange = directory(config["exchange_directory"])
    root = directory(config["replica_directory"])
    bootstrap = directory(config["bootstrap_directory"])
    if any(root.is_relative_to(other) or other.is_relative_to(root) for other in (bootstrap, exchange)):
        raise ValueError("Replica directory must be separate from bootstrap and exchange directories")
    sites = config["sites"]
    if not isinstance(sites, dict) or not sites:
        raise ValueError("Configure at least one receiver site")
    replicas = [Replica(Site(name, suffix, exchange), root, bootstrap) for name, suffix in sites.items()]
    return root, replicas, interval(config.get("interval_seconds", 3))


def watch(operations, seconds, once):
    errors = {}
    while True:
        started = time.monotonic()
        for name, operation in operations:
            try:
                message = operation()
                if errors.pop(name, None) is not None:
                    print(f"{name}: recovered", flush=True)
                if message:
                    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {name}: {message}", flush=True)
            except SYNC_ERRORS as error:
                if str(error) != errors.get(name):
                    print(f"{name}: {error}", file=sys.stderr, flush=True)
                errors[name] = str(error)
        if once:
            return int(bool(errors))
        time.sleep(max(0, seconds - (time.monotonic() - started)))


def status(replicas):
    failed = False
    for replica in replicas:
        try:
            info = {}
            for kind, table in TABLES.items():
                with closing(connect(replica.files[kind])) as db:
                    row = latest(db, table)
                    info[kind] = {"id": row[0], "timestamp": row[1]} if row else None
            print(json.dumps({"site": replica.site.name, "run": replica.site.suffix, **info}))
        except SYNC_ERRORS as error:
            print(f"{replica.site.name}: {error}", file=sys.stderr, flush=True)
            failed = True
    return int(failed)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="role", required=True)
    sender = sub.add_parser("send", help="Read a site's existing local databases")
    sender.add_argument("--config", required=True, help="Existing HV controller YAML")
    sender.add_argument("--site", required=True)
    sender.add_argument("--exchange-directory", required=True)
    sender.add_argument("--interval", default=10, type=float)
    sender.add_argument("--once", action="store_true")
    collector = sub.add_parser("receive", help="Collect all configured sites")
    collector.add_argument("--config", required=True)
    collector.add_argument("--once", action="store_true")
    observer = sub.add_parser("status", help="Show the most recent row on each local replica")
    observer.add_argument("--config", required=True)
    args = parser.parse_args(argv)

    try:
        if args.role == "send":
            db_config = read_config(args.config)["databases"]
            site = Site(args.site, db_config["db_suffix"], directory(args.exchange_directory))
            sources = database_paths(directory(db_config["db_directory"]), site.suffix)
            if not site.exchange_root.is_dir():
                raise ValueError(f"Exchange directory unavailable: {site.exchange_root}")
            with single_process(Path(".local-dev") / "delta-sync" / f"{site.name}.lock"):
                return watch([(site.name, lambda: send(site, sources))], interval(args.interval), args.once)

        root, replicas, seconds = receiver_config(args.config)
        if args.role == "status":
            return status(replicas)
        with single_process(root / ".receiver.lock"):
            if not replicas[0].site.exchange_root.is_dir():
                raise ValueError(f"Exchange directory unavailable: {replicas[0].site.exchange_root}")
            for replica in replicas:
                replica.site.exchange.mkdir(mode=0o700, parents=True, exist_ok=True)
            return watch([(replica.site.name, replica.receive) for replica in replicas], seconds, args.once)
    except KeyboardInterrupt:
        return 0
    except SYNC_ERRORS as error:
        print(f"Database delta sync: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
