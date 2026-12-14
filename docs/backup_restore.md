# Backup and restore acceptance contract

This Phase 14 contract is implemented by `core.backup` and `scripts.backup_vault`,
with isolated real-container verification below. Persistent Docker volumes alone
are not backups. Follow [runtime setup](runtime_guide.md) and
[recovery operations](recovery.md) for existing behavior.

## Consistent capture

The host-owned backup operation stops admission of new work and
exclude all database and repository writers for the entire capture. This
includes API mutations, reflection, recovery, and Git promotion. Confirm parent
and child execution has stopped; elapsed time or a stale session is insufficient.
If exclusion or termination cannot be established, fail without publishing a
complete backup. Preserve RUNNING and PREPARED records without resolving them.

Capture SQLite through its backup API into a new destination, not by copying
only the main database file while journals may be active. Check database
integrity and foreign-key consistency on the captured database. Include all
issues, sessions, signals, observations, proposals, recovery evidence, and
strategy versions, preserving IDs and links.

Capture each repository referenced by proposal evidence, including recorded base
revisions and applied commit objects even when no current branch reaches them.
A default branch clone or an unchecked bundle of current refs is insufficient.
Record branch and HEAD state separately. Reject dirty repositories until their
state has been explicitly preserved and investigated; do not reset them.

## Backup manifest

Publish a versioned manifest only after all artifacts have been verified. Record:

- Backup ID, UTC capture time, application revision, and database schema version.
- Artifact relative paths, byte sizes, and SHA-256 digests.
- Original repository identities, branch/HEAD state, and required commit IDs.
- Counts of audit entities and unresolved sessions/proposals for restore checks.

Write into a new staging directory and publish the completed set atomically.
Failed captures must remain distinguishable from complete backups. Never replace
a previous valid backup on failure. Protect stored artifacts as sensitive audit
data; do not collect provider environment variables or credential files.

## Restore into an isolated destination

Restore must refuse an existing database or nonempty repository destination.
Validate manifest version, artifact paths and digests before consuming artifacts;
reject traversal, symlinks escaping the backup, missing files, and unknown formats.
Do not start the API, run migrations, schedule work, or contact model providers
as part of validation.

Open the restored database read-only for integrity and linkage checks. Verify
that every referenced Git revision exists and that recorded applied changes
match retained proposal evidence. Compare entity counts and strategy versions
with the manifest. Retain unresolved states exactly; restoring must not release
claims or authorize retries.

Repository evidence contains original paths. A restore to a different host must
retain those identities and provide an explicit audited mapping to restored
paths before enabling recovery. Do not silently rewrite evidence or point
recovery at the original live checkout. Restore now writes immutable audited
mapping rows. Recovery uses a matching explicit mapping for read-only inspection,
retains the original snapshot unchanged, and records the mapping ID in its audit.
That mapping grants no execution-stop proof or retry permission.

## Required demonstration

Use disposable SQLite and Git fixtures containing an applied proposal, strategy
versions, a failed attempt, and unresolved RUNNING/PREPARED state. Capture and
restore into separate directories, then verify exact IDs, links, configuration
history, commit availability, and unresolved state. Include a referenced commit
that is unreachable from ordinary refs.

Negative tests must cover tampered and missing artifacts, invalid manifests,
unsafe paths, occupied destinations, failed capture, unavailable revisions,
concurrent writers, and uncertain execution termination. Each failure must leave
the source and any existing destination unchanged. Retain the verification report
and artifact identities before marking Phase 14 backup/restore tasks complete.

## Host administration commands

Use the configured Python environment and initialized schema v2. Set
`SMELT_HOST_ID` to the same stable host identity used by execution supervision.
Set `SMELT_DB_PATH`, a new `SMELT_BACKUP_PATH`, the full deployed
`SMELT_APPLICATION_REVISION`, and your host operator identifier `SMELT_OPERATOR_ID`.
These commands run at the trusted host administration boundary; they are not
anonymous API operations. Artifact directories are private, and credentials or
provider configuration directories are not collected.

```sh
PYTHONPATH=. python -m scripts.backup_vault capture "$SMELT_DB_PATH" "$SMELT_BACKUP_PATH" \
  --application-revision "$SMELT_APPLICATION_REVISION" \
  --actor "$SMELT_OPERATOR_ID" --reason "Operator-requested capture"
PYTHONPATH=. python -m scripts.backup_vault restore "$SMELT_BACKUP_PATH" "$SMELT_RESTORE_PATH" \
  --actor "$SMELT_OPERATOR_ID" --reason "Validate isolated restore"
```

Set `SMELT_RESTORE_PATH` to a new directory before restore. Neither command
overwrites an existing destination. Capture takes repository locks, then exclusive
database exclusion, then per-session launch locks. Every managed database client
holds a shared access lock for its connection lifetime; new claims and API,
reflection, promotion and recovery writes cannot enter during capture. The lock
wait is bounded by `SMELT_DATABASE_LOCK_TIMEOUT`, default 10 seconds. Do not delete
live lock files. Capture is synchronous and must not yield while holding exclusion.

The read-only stop assessment requires that database exclusion and preserves
all source state. Missing legacy ownership, changed host/boot/PID identity,
unknown child launch outcomes, unavailable daemons or active execution refuse
capture. A RUNNING/PREPARED record can be captured when its protected execution
is positively stopped; the record itself is retained unresolved.

Git history is fetched into a private bare repository with disabled host templates
and hooks. Explicit required-commit refs retain otherwise unreachable commits in
the bundle. No refs, HEAD, files or index are changed in the source. Restore
imports all retained refs, checks actual object-database existence/type, validates
historical applied contents and cross-checks required IDs against SQLite evidence.
Git SHA-1 commits and schema v2 are the currently supported formats.

Completed sets are published by directory rename after verification. Failed
captures remain private `.smelt-incomplete-*` directories with `FAILURE.json` and
cannot be restored as complete backups. Artifact and total byte budgets and
per-step timeouts live in `BackupConfig`. Restore rechecks exact copied artifact
bytes, validates the database read-only, then appends only the explicitly audited
path mapping. Its report distinguishes original counts from those additional
mapping/audit rows. It starts no service, claim, model call or migration.

## Retained verification

```sh
PYTHONPATH=. python -m scripts.check_backup_restore /tmp/new-backup-demo
```

Build both documented images first. This demonstration performs real offline
RPC and isolated checks with host-authored fixtures, retains one checked applied
commit, two strategy proposals, a failed attempt and a positively stopped
RUNNING/PREPARED attempt. It deliberately makes the applied fixture commit
unreachable from ordinary refs before capture; the backup code itself never
resets repositories. Restore uses a separate directory and proves unresolved
admission stays blocked and source fingerprints are unchanged.

The final 2026-11-14 run is under `/tmp/sifh-backup-restore-final-20261114`, backup
`c1667132-3af6-45cd-a244-cb03d40fe06e`, unreachable commit
`cf7a13baa5a94e805a4dd46dd42fa0881426c1c6`. It retains the manifest, exact
implementation hashes, before/after fingerprints and restore report. The
administration CLI was also verified independently. Eight backup tests cover
tampering, missing/linked/unsafe artifacts, unknown manifests, occupied targets,
failed capture, unavailable commits, dirty repositories, live/uncertain workers,
concurrent database writers and explicit mapping recovery. Four connection-fence
tests cover exclusion, existing writers, nested use and unsafe lock files.
