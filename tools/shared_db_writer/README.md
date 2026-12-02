# Shared SQLite writer

This optional tool is for the operator responsible for publishing the HV
databases from **monitor2**. HV1–HV4 keep recording to their own local
databases. The existing delta collector builds local replicas on monitor2.
This tool reads those replicas and appends rows to the existing published
SQLite files. The exchange, collector, and trip monitor operate independently
of this tool.

The receiver YAML defines site IDs, run suffixes, and local replica paths.
The destination is always an explicit argument. This tool opens existing files
with their current schema, names and permissions, validates the current shared
row against the replica, and applies at most 256 new rows per table per pass.
Each table commit is independent. The committed ID in the shared file is the
publication checkpoint. Restarting resumes from that ID with no separate
publication state file.

## Validate an isolated destination

Copy consistent snapshots into a dedicated test directory on the share. Use
the existing filenames inside that directory. From the repository root run:

```bash
python -m tools.shared_db_writer check \
  --config /path/to/receiver.yml --destination /path/to/isolated-share-dir

python -m tools.shared_db_writer publish --once \
  --config /path/to/receiver.yml --destination /path/to/isolated-share-dir
```

`check` only reads the published files and the local replicas. Use a normal
SQLite read-only connection on another host to confirm that it can see a
subsequent commit. Compare the same IDs in the replica and test publication.

## Coordinate a production change

1. Confirm all four replicas are current. Run `check` for the intended
   destination and verify the consumers use SQLite locking, for example
   `mode=ro`, with fresh connections or short read transactions.
2. Stop the compatibility full-copy jobs for the target files and confirm they
   cannot restart while this publisher owns those files. A full-copy job and
   an incremental writer must never publish the same targets concurrently.
3. Run `publish` on monitor2 with the production destination. Omit `--once`
   for continuous operation. Confirm each shared DB advances and agrees with
   the replica at the same ID. The local process lock permits one publisher
   per replica root. An inode replacement is reported and fences that file
   for the rest of the process.
4. When reverting, stop this writer first and confirm it has exited. Then
   resume the original snapshot jobs. The HV control processes do not need
   to restart in either direction.

Published SQLite files use DELETE rollback journals. A reader can delay a
commit and the writer retries on the next pass. Following an interruption
during a transaction, the next writable connection can recover the journal.
A read-only client can fail temporarily until that recovery completes.
`immutable=1` readers can return stale data against mutable files. If a
consumer requires immutable snapshots, retain the original snapshot publisher
for its path. `trip_monitor` continues reading the local replicas.
