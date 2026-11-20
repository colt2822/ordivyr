# Board operations

## master.key

`<home>/master.key` seals secrets, MFA seeds and hosted-worker tokens stored by Board. It is mode 0600 inside a 0700 home.

- **Backups never contain it.** `ordivyr-board backup` omits it on purpose, so a stolen backup alone reveals no sealed value.
- **Back it up separately**, to a different place than the backup archive (password manager, encrypted removable media, or a secrets store). Keeping both in one location defeats the separation.
- **Without it, sealed values are unrecoverable.** A restore without `master.key` runs, but secrets, MFA seeds and hosted tokens stored through the vault cannot be read and must be re-entered.
- **Restore:** `ordivyr-board restore`, then place the saved `master.key` into the new home as mode 0600 before `up`.
- **Do not rotate or delete it** on a live install unless you intend to re-enter every sealed value.

## --include-personal backups

`backup --include-personal` also saves owner/worker tokens and the model config, including the API key, so a restored personal install runs at a new path. Treat that archive like those secrets. It still does not contain `master.key`.

## Verifying a backup

`ordivyr-board backup-verify --from <archive>` checks integrity and reports whether personal files are present; its note states that `master.key` is not included.
