"""Publish committed HV replica rows to existing shared SQLite files."""

import argparse
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sys

from modules import db_delta_sync as delta


class PublicationReplaced(RuntimeError):
    """The existing publication was replaced by another process."""


def identity(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Expected an existing, regular shared database: {path}")
    stat = path.stat()
    return stat.st_dev, stat.st_ino


@dataclass(frozen=True)
class Publication:
    name: str
    source: Path
    target: Path
    table: str
    target_identity: tuple[int, int]

    @classmethod
    def select(cls, name, source, target, table):
        ident = identity(target)
        if not source.is_file() or source.is_symlink() or source.samefile(target):
            raise ValueError(f"Invalid local replica for {name}: {source}")
        return cls(name, source, target, table, ident)

    def verify_identity(self):
        if identity(self.target) != self.target_identity:
            raise PublicationReplaced(f"Publication was replaced: {self.target}")

    def pending(self, shared):
        if shared.execute("PRAGMA journal_mode").fetchone() != ("delete",):
            raise ValueError(f"Expected DELETE journal mode: {self.target}")
        shared_columns = delta.schema(shared, self.table)
        head = delta.latest(shared, self.table)
        with closing(delta.connect(self.source)) as local:
            batch = delta.extract(local, self.table, delta.marker(head))
        if batch["schema"] != shared_columns:
            raise ValueError(f"Replica and publication schemas differ: {self.target}")
        return batch

    def check(self):
        self.verify_identity()
        with closing(delta.connect(self.target)) as shared:
            batch = self.pending(shared)
        self.verify_identity()
        return f"shared ID {batch['base'][0]}, pending batch rows {len(batch['rows'])}"

    def publish(self):
        self.verify_identity()
        # Using a writable connection here permits rollback-journal recovery.
        with closing(delta.connect(self.target, "rw")) as shared:
            shared.execute("PRAGMA synchronous=FULL")
            batch = self.pending(shared)
            self.verify_identity()
            if not batch["rows"]:
                return None
            # Use the same validated row representation as the delta receiver.
            batch["rows"] = [list(row) for row in batch["rows"]]
            inserted = delta.apply(shared, self.table, batch)
        self.verify_identity()
        return f"appended {inserted} rows, last ID {batch['rows'][-1][0]}"


def publications(replica_root, replicas, destination):
    if not destination.is_dir():
        raise ValueError(f"Publication directory unavailable: {destination}")
    if destination == replica_root or destination.is_relative_to(replica_root):
        raise ValueError("The publication directory must be separate from the local replicas")
    results = []
    for replica in replicas:
        if destination == replica.site.exchange_root or destination.is_relative_to(replica.site.exchange_root):
            raise ValueError("The publication directory must be separate from the exchange directories")
        for kind, table in delta.TABLES.items():
            source = replica.files[kind]
            results.append(Publication.select(
                f"{replica.site.name}/{kind}", source, destination / source.name, table,
            ))
    if len({item.target_identity for item in results}) != len(results):
        raise ValueError("Each stream must have its own publication file")
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check", "publish"))
    parser.add_argument("--config", required=True, help="Existing delta receiver configuration")
    parser.add_argument("--destination", required=True, help="Directory of existing published SQLite files")
    parser.add_argument("--interval", type=float, default=3)
    parser.add_argument("--once", action="store_true", help="Publish one bounded batch per stream")
    args = parser.parse_args(argv)

    try:
        root, replicas, _ = delta.receiver_config(args.config)
        selected = publications(root, replicas, delta.directory(args.destination))
        seconds = delta.interval(args.interval)
        if args.mode == "check":
            return delta.watch([(item.name, item.check) for item in selected], seconds, once=True)
        with delta.single_process(root / ".shared-db-writer.lock"):
            return delta.watch(
                [(item.name, item.publish) for item in selected], seconds, once=args.once,
            )
    except KeyboardInterrupt:
        return 0
    except delta.SYNC_ERRORS as error:
        print(f"Shared database writer: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
