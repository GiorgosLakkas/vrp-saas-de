#!/usr/bin/env bash
# Encrypts a database backup for off-host storage, and times a decrypt+restore
# drill so RPO/RTO can be measured on the real deployment.
#
# This wraps the existing `python -m app.services.backup` commands (see
# docs/SPRINT13C.md); it does not change backup/restore semantics, only adds
# the encryption and timing step that SPRINT13C explicitly leaves to the
# operator. Run from a trusted operator machine, same database configuration
# as the running service. Never run the `drill` command against a live
# customer database or a live customer target.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

usage() {
  printf '%s\n' \
    'Usage:' \
    '  bash scripts/encrypted_backup.sh backup <output-dir>' \
    '      Creates <output-dir>/routepilot-<timestamp>.dump.gpg' \
    '      Requires ROUTEPILOT_BACKUP_GPG_RECIPIENT (preferred, public-key)' \
    '      or ROUTEPILOT_BACKUP_PASSPHRASE (symmetric fallback, weaker: a' \
    '      leaked passphrase alone decrypts every past backup, with no way' \
    '      to rotate already-taken archives).' \
    '' \
    '  bash scripts/encrypted_backup.sh drill <encrypted-file> <restore-target-url>' \
    '      Decrypts into a private temp file, restores into the given' \
    '      EMPTY, DISPOSABLE target (passed straight to --confirm-empty-target,' \
    '      i.e. this really does restore - never point it at a live DB),' \
    '      shreds the decrypted copy, and prints timing for your RPO/RTO log.' \
    '      Follow up with the app-level verification in docs/SPRINT16E.md' \
    '      ("Recovery gate") before trusting the result - this script only' \
    '      proves the bytes restore, not that the application is healthy.'
}

require_gpg() { command -v gpg >/dev/null || { echo 'gpg is required' >&2; exit 1; }; }

cmd_backup() {
  local out_dir="${1:?output directory required}"
  mkdir -m 700 -p "$out_dir"
  require_gpg
  local stamp dump encrypted start end
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  dump="$(mktemp -p "$out_dir" .routepilot-plain-XXXXXX)"
  rm -f "$dump"  # backup.py refuses to write to an existing path
  encrypted="$out_dir/routepilot-$stamp.dump.gpg"
  [[ -e "$encrypted" ]] && { echo "Refusing to overwrite $encrypted" >&2; exit 1; }

  start="$(date +%s)"
  python -m app.services.backup backup "$dump"

  if [[ -n "${ROUTEPILOT_BACKUP_GPG_RECIPIENT:-}" ]]; then
    gpg --batch --yes --trust-model always --output "$encrypted" \
        --encrypt --recipient "$ROUTEPILOT_BACKUP_GPG_RECIPIENT" "$dump"
  elif [[ -n "${ROUTEPILOT_BACKUP_PASSPHRASE:-}" ]]; then
    echo 'WARNING: symmetric passphrase encryption in use; prefer' \
         'ROUTEPILOT_BACKUP_GPG_RECIPIENT (public-key) so a single' \
         'leaked passphrase cannot decrypt every archive you ever took.' >&2
    gpg --batch --yes --output "$encrypted" --symmetric --cipher-algo AES256 \
        --passphrase "$ROUTEPILOT_BACKUP_PASSPHRASE" --pinentry-mode loopback "$dump"
  else
    rm -f "$dump"
    echo 'Set ROUTEPILOT_BACKUP_GPG_RECIPIENT or ROUTEPILOT_BACKUP_PASSPHRASE' >&2
    exit 1
  fi
  end="$(date +%s)"

  shred -u "$dump" 2>/dev/null || rm -f "$dump"
  chmod 600 "$encrypted"

  printf '%s\n' \
    "Encrypted backup: $encrypted" \
    "Elapsed (dump + encrypt): $((end - start))s" \
    '' \
    'This file is NOT yet off-host. Copy it to your approved off-host' \
    'location now (e.g. rclone/rsync/scp to your cloud storage), then' \
    'confirm it there before deleting any local copy. This script does' \
    'not perform that transfer: destinations vary per operator and a' \
    'wrong guess here is worse than no automation at all.'
}

cmd_drill() {
  local encrypted="${1:?encrypted backup file required}" target="${2:?restore target URL required}"
  require_gpg
  local plain start_decrypt end_decrypt start_restore end_restore
  plain="$(mktemp)"
  start_decrypt="$(date +%s)"
  if [[ -n "${ROUTEPILOT_BACKUP_PASSPHRASE:-}" ]]; then
    gpg --batch --yes --output "$plain" --decrypt --passphrase "$ROUTEPILOT_BACKUP_PASSPHRASE" \
        --pinentry-mode loopback "$encrypted"
  else
    gpg --batch --yes --output "$plain" --decrypt "$encrypted"
  fi
  end_decrypt="$(date +%s)"
  chmod 600 "$plain"

  start_restore="$(date +%s)"
  ROUTEPILOT_RESTORE_DATABASE_URL="$target" \
    python -m app.services.backup restore-postgres "$plain" --confirm-empty-target \
    || { shred -u "$plain" 2>/dev/null || rm -f "$plain"; exit 1; }
  end_restore="$(date +%s)"

  shred -u "$plain" 2>/dev/null || rm -f "$plain"

  printf '%s\n' \
    "Decrypt: $((end_decrypt - start_decrypt))s" \
    "Restore: $((end_restore - start_restore))s" \
    "Total (this is your drill RTO component for the restore step itself,"\
    "not the full incident RTO - add detection, decision and app-level"\
    "verification time from docs/SPRINT16E.md): $((end_restore - start_decrypt))s" \
    '' \
    'Next: run the app-level "Recovery gate" checklist in docs/SPRINT16E.md' \
    'against this target before considering the drill complete.'
}

case "${1:-}" in
  backup) shift; cmd_backup "$@" ;;
  drill) shift; cmd_drill "$@" ;;
  *) usage; exit 2 ;;
esac
