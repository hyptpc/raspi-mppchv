from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

from modules import db_delta_sync as sync
from modules.db_runs import database_paths


class DeltaSyncTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.old = self.root / "published"
        self.old.mkdir()
        self.exchange = self.root / "exchange"
        self.exchange.mkdir()
        self.replica_root = self.root / "replicas"

    def make_site(self, name="hv4", run="run001"):
        site = sync.Site(name, run, self.exchange)
        site.exchange.mkdir(parents=True)
        source_dir = self.root / name
        source_dir.mkdir()
        paths = database_paths(source_dir, run)
        for stream, table in sync.TABLES.items():
            with closing(sqlite3.connect(paths[stream])) as db:
                db.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, timestamp TEXT, reading REAL)")
                db.execute(f"INSERT INTO {table} VALUES (1, 'initial', 1.5)")
                db.commit()
                with closing(sqlite3.connect(database_paths(self.old, run)[stream])) as snapshot:
                    db.backup(snapshot)
        return site, paths, sync.Replica(site, self.replica_root, self.old)

    @staticmethod
    def append(files, kind, rows):
        with closing(sync.connect(files[kind], "rw")) as db:
            db.executemany(f"INSERT INTO {sync.TABLES[kind]} VALUES (?, ?, ?)", rows)
            db.commit()

    @staticmethod
    def rows(files, kind):
        with closing(sync.connect(files[kind])) as db:
            return db.execute(f"SELECT * FROM {sync.TABLES[kind]} ORDER BY id").fetchall()

    def test_all_sites_use_same_collector_and_preserve_the_published_files(self):
        sites = dict(zip(("hv1", "hv2", "hv3", "hv4"), ("raspi1", "raspi2", "t2", "bht")))
        config = self.root / "collector.yml"
        config.write_text(yaml.safe_dump({
            "sites": sites,
            "exchange_directory": str(self.exchange),
            "replica_directory": str(self.replica_root),
            "bootstrap_directory": str(self.old),
        }))
        states = [self.make_site(name, run) for name, run in sites.items()]
        saved = {file: file.read_bytes() for file in self.old.iterdir()}
        with redirect_stdout(io.StringIO()):
            self.assertEqual(sync.main(["receive", "--config", str(config), "--once"]), 0)
        for index, (site, source, _) in enumerate(states, 1):
            self.append(source, "measurements", [(2, "next", index + 1.5)])
            self.append(source, "action_log", [(3, "action", None)])
            self.assertIn("sent", sync.send(site, source))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(sync.main(["receive", "--config", str(config), "--once"]), 0)
            self.assertEqual(sync.main(["status", "--config", str(config)]), 0)
        status = [json.loads(line) for line in out.getvalue().splitlines() if line.startswith("{")]
        self.assertEqual({row["site"] for row in status}, set(sites))
        for _, source, replica in states:
            for stream in sync.TABLES:
                self.assertEqual(self.rows(replica.files, stream), self.rows(source, stream))
        self.assertTrue(all(path.read_bytes() == content for path, content in saved.items()))

    def test_missing_ack_and_replay_after_interrupted_acknowledgement(self):
        site, source, replica = self.make_site()
        self.append(source, "measurements", [(2, "next", 2.5)])
        self.assertIsNone(sync.send(site, source))
        replica.receive()
        sync.send(site, source)
        ack = site.read("ack.json")
        original_publish = sync.Site.publish

        def interrupted(instance, filename, **payload):
            if filename == "ack.json":
                raise OSError("simulated lost acknowledgement")
            return original_publish(instance, filename, **payload)

        with patch.object(sync.Site, "publish", interrupted):
            with self.assertRaises(OSError):
                replica.receive()
        self.assertEqual(self.rows(replica.files, "measurements"), self.rows(source, "measurements"))
        self.assertEqual(site.read("ack.json"), ack)
        sync.send(site, source)
        self.assertIsNone(replica.receive())
        self.assertEqual(site.read("ack.json")["committed"]["measurements"][0], 2)
        self.assertIsNone(sync.send(site, source))

    def test_catch_up_after_multiple_batches_with_gaps_and_nulls(self):
        site, source, replica = self.make_site()
        replica.receive()
        data = [(i, "next", None) for i in range(3, sync.BATCH_SIZE * 2 + 4)]
        self.append(source, "measurements", data)
        for _ in range(3):
            sync.send(site, source)
            replica.receive()
        self.assertIsNone(sync.send(site, source))
        self.assertEqual(self.rows(replica.files, "measurements"), self.rows(source, "measurements"))

    def test_rebuilt_replica_rewinds_ack_and_fetches_missing_rows(self):
        site, source, replica = self.make_site()
        replica.receive()
        self.append(source, "measurements", [(2, "one", 2.5)])
        sync.send(site, source)
        replica.receive()
        self.append(source, "measurements", [(3, "two", 3.5)])
        sync.send(site, source)
        replica.files["measurements"].unlink()
        self.assertIsNone(replica.receive())
        self.assertEqual(site.read("ack.json")["committed"]["measurements"][0], 1)
        sync.send(site, source)
        replica.receive()
        self.assertEqual(self.rows(replica.files, "measurements"), self.rows(source, "measurements"))

    def test_same_id_with_different_source_history_is_rejected(self):
        site, source, replica = self.make_site()
        replica.receive()
        with closing(sync.connect(source["measurements"], "rw")) as db:
            db.execute("UPDATE measurements SET reading=99 WHERE id=1")
            db.commit()
        with self.assertRaisesRegex(ValueError, "committed row"):
            sync.send(site, source)
        self.assertFalse((site.exchange / "delta.json").exists())
        self.assertEqual(self.rows(replica.files, "measurements"), [(1, "initial", 1.5)])

    def test_replay_with_different_values_does_not_advance_ack(self):
        site, source, replica = self.make_site()
        replica.receive()
        self.append(source, "measurements", [(2, "next", 2.5)])
        sync.send(site, source)
        replica.receive()
        ack = site.read("ack.json")
        batch = site.read("delta.json")["batches"]
        batch["measurements"]["rows"][0][-1] = 17.5
        site.publish("delta.json", batches=batch)
        with self.assertRaisesRegex(ValueError, "replay differs"):
            replica.receive()
        self.assertEqual(site.read("ack.json"), ack)
        self.assertEqual(self.rows(replica.files, "measurements"), self.rows(source, "measurements"))

    def test_reject_wrong_run_or_symlink_replica(self):
        site, source, replica = self.make_site()
        replica.receive()
        path = site.exchange / "ack.json"
        payload = site.read("ack.json")
        payload["run"] = "different-run"
        path.write_bytes(sync.encode(payload))
        with self.assertRaisesRegex(ValueError, "site or run"):
            sync.send(site, source)
        replica.files["measurements"].unlink()
        replica.files["measurements"].symlink_to(source["measurements"])
        with self.assertRaisesRegex(ValueError, "symlink"):
            replica.receive()
        self.assertEqual(self.rows(source, "measurements"), [(1, "initial", 1.5)])

    def test_sender_wrapper_uses_existing_controller_config(self):
        site, source, replica = self.make_site()
        replica.receive()
        self.append(source, "measurements", [(2, "next", 2.5)])
        config = self.root / "controller.yml"
        config.write_text(yaml.safe_dump({
            "databases": {"db_directory": str(source["measurements"].parent), "db_suffix": site.suffix},
        }))
        executable = Path(__file__).resolve().parents[1] / "sync_delta.sh"
        log = subprocess.run(
            [str(executable), "send", "--site", site.name, "--config", str(config),
             "--exchange-directory", str(self.exchange), "--once"],
            env={**os.environ, "HV_PYTHON": os.sys.executable},
            capture_output=True, text=True, check=True,
        )
        self.assertIn("sent", log.stdout)
        replica.receive()
        self.assertEqual(self.rows(replica.files, "measurements"), self.rows(source, "measurements"))


if __name__ == "__main__":
    unittest.main()
