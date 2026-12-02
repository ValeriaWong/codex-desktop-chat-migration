# Codex Desktop Chat Migration

Move a Codex desktop project's local chats and working directory to another
computer, one project at a time, as an offline ZIP. Carry it over by USB,
shared folder, or SSH, then import with a preflight check before anything is
written. Conflicts are reported and both sides' originals are kept.

Why this instead of remote control or SSH: when you switch computers,
remote control sometimes can't reach the old machine, and SSH can feel
insecure or just be more hassle than it's worth. This package needs neither —
export a ZIP, carry it over on a USB stick, import on the other side.

## What's in the package

- `SKILL.md` — the full workflow in Chinese (88 lines)
- `import-codex.cmd` / `bulk-sidebar.cmd` — Windows launchers: import (menu 1 preview, 2 import, 4 verify, 5/6 offline sidebar) and batch sidebar assignment
- `scripts/import_bundle.py` — the import entry: single-project ZIPs, multi-project bundles, byte-split volumes (`.zip.001` / `.zip.002`, read in sequence, no reassembly), `--project-zip` to pick one sub-package
- `scripts/migrate.py` — `list` / `export` / `inspect` / `import` / `transcript` (incl. `--handoff-only` text deltas)
- `scripts/history.py` — rollout (`.jsonl` / `.jsonl.zst`) and SQLite history
- `scripts/packages.py` — bundle reading, multi-volume streaming, whole-bundle SHA-256
- `scripts/sidebar.py` + `scripts/desktop_batch.js` — batch sidebar assignment (offline merge, or via a draft chat in the running desktop app)
- `scripts/native.py` — stdio client for the local Codex app-server
- `scripts/project.py` — verify and register the project on the target machine
- `tests/test_migration.py` — 10 unit tests (`python -B -m unittest discover -s tests`)
- `使用教程.md` — the import tutorial in Chinese (first use, preview → import → verify, PowerShell usage, exit codes)

Stdlib only. Python 3.10+ (`.zst` rollouts need `compression.zstd` from
Python 3.14, or the `zstandard` module).

## Quick start

On the source machine:

```text
python scripts/migrate.py list --root "D:/原项目" --details
python scripts/migrate.py export --root "D:/原项目" --bundle "E:/迁移/项目.zip"
```

On the target machine:

```text
python scripts/migrate.py inspect --bundle "E:/迁移/项目.zip" --details
python scripts/migrate.py import --bundle "E:/迁移/项目.zip" --root "C:/Projects/项目" --sha256 "<64-hex digest from export>" --apply
python scripts/project.py --bundle "E:/迁移/项目.zip" --root "C:/Projects/项目" --apply
```

`import` without `--apply` is a preflight only. A wrong SHA-256 stops the
import. Re-importing the same bundle skips identical files and paginated
records. To keep Git history as well, use `git bundle` separately — see
`SKILL.md`.

## Safety

Login state is never migrated: no `auth.json`, keychain, `config.toml`, or
any token. Each machine signs in with its own account. The bundle only
carries the project's files and chat text, and stays inside the transfer
range the user chose. Defaults skip `.git/`, `.env` files, private keys,
caches, and symlinks; `manifest.json` records every included file's size
and SHA-256.

## Verification

- File migration was tested on Linux (Python 3.12.3): a 2-file project
  exported to a 743-byte ZIP, SHA-256 matched, `--apply` landed the files
  intact, a wrong SHA-256 was rejected, and re-import reported
  "0 new files, 2 identical".
- The author tested the full flow on real Codex desktop machines and
  reports it works.
- The rollout/SQLite/app-server paths were verified by reading the code;
  the Linux test machine had no Codex desktop, so that half was not run
  end-to-end there.

An import walkthrough and screenshots are being added.
