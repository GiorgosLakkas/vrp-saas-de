# Sprint 21C — Encrypted backup wrapper (operationalization, not new mechanism)

Scope: the native PostgreSQL backup/restore mechanism in
`app/services/backup.py` already existed and was already covered by
`tests/test_postgres_restore.py` (content-level and tenant-boundary
verification, not just row counts). What did not exist was the operator-side
encryption and timing step that `docs/SPRINT13C.md` explicitly left as a
manual "keep them encrypted" instruction. This sprint adds exactly that
wrapper: `scripts/encrypted_backup.sh`, with `backup` and `drill`
subcommands. It does not change `backup.py`, the schema, the solver, or any
API behavior.

## What was verified this round (in a disposable sandbox, not real infrastructure)

- `backup` subcommand: ran `python -m app.services.backup backup`, GPG-encrypted
  the result, and confirmed the plaintext intermediate file is removed
  (`shred -u`, falling back to `rm -f` if `shred` is unavailable) and the
  encrypted output is `0600`.
- Tested both encryption paths end-to-end:
  - Public-key (`ROUTEPILOT_BACKUP_GPG_RECIPIENT`): generated a throwaway GPG
    key, encrypted a real backup to it, decrypted and restored successfully.
  - Symmetric (`ROUTEPILOT_BACKUP_PASSPHRASE`): same, with a passphrase. The
    script prints a warning that this path is weaker (one leaked passphrase
    decrypts every archive ever taken with it, with no per-archive rotation),
    and public-key is the recommended default.
- `drill` subcommand: decrypted each encrypted archive into a private temp
  file, restored it into a separate disposable PostgreSQL database via the
  existing `restore_postgres()` safety rails (refuses a non-empty target,
  refuses the configured source database name), shredded the decrypted copy,
  and independently queried the restored database to confirm the seeded
  organization name actually came through - not just that the command exited
  zero.
- Timing is measured and printed (dump+encrypt elapsed, decrypt elapsed,
  restore elapsed) so a real run on real infrastructure produces an actual
  RPO/RTO number instead of an estimate.

## What this explicitly does NOT establish

- **No real-hardware timing exists yet.** The numbers above come from a
  small synthetic sandbox database on cloud CI-class hardware, not the
  Huawei MateBook D14 laptop, and not a database shaped like real customer
  data volume. Run `backup` and then `drill` on the actual laptop against a
  production-shaped dataset before writing down an RPO/RTO you'd rely on.
- **No off-host transfer is automated.** The script deliberately stops at a
  local encrypted file and prints a reminder to copy it off-host; guessing a
  destination (which cloud provider, which bucket, which credentials) would
  be worse than leaving it manual until that decision is actually made.
- **No app-level verification is automated.** `drill` proves the bytes
  restore and the schema/tenant data is intact at the database level. It
  does not run the "Recovery gate" checklist in `docs/SPRINT16E.md`
  (suspend-while-offline, credential rotation, reconciling post-backup
  events) - that remains a manual, operator-attributed procedure by design,
  since it includes decisions (which tenants to resume, how to reconcile a
  gap) that shouldn't be automated.
- **No encryption key management process exists.** `ROUTEPILOT_BACKUP_GPG_RECIPIENT`
  assumes you already have a GPG keypair whose private key is stored
  somewhere other than the machine taking backups, and whose recovery
  process (per your own notes: an encrypted recovery private key already
  stored off-host) is itself tested. This script does not test *that*.

## Immediate next step (operator action, not more engineering)

1. Generate or reuse a real GPG keypair for backups; keep the private key
   off the backup-taking machine.
2. Run `bash scripts/encrypted_backup.sh backup <dir>` on the real laptop
   against a representative dataset size.
3. Copy the resulting file off-host by whatever method you've actually
   chosen (rclone, rsync, cloud console upload - pick one and write it down).
4. Run `bash scripts/encrypted_backup.sh drill <file> <disposable-target-url>`
   from a *different* machine than the one that made the backup, using the
   off-host copy, to prove the off-host copy itself is usable - not just the
   local one.
5. Write down the real elapsed numbers as your RPO/RTO baseline, then walk
   the `docs/SPRINT16E.md` recovery gate checklist once against that
   restored target.

Until step 4 has been run against the off-host copy from a different
machine, treat disaster recovery as "mechanism verified, drill not yet run,"
not as complete.
