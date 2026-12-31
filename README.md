# oscar-2fa-provision

Interactive provisioning of TOTP two-factor authentication for users in
OSCAR EMR.

This tool is the missing companion piece to
[`Oscar_2FA`](https://github.com/erobertus/Oscar_2FA), which rotates
PINs in OSCAR's `security` table on a schedule. `Oscar_2FA` does the
ongoing rotation; this project does the *one-time* per-user setup that
makes rotation meaningful: generating a fresh secret, writing it to all
of a user's accounts in one transaction, and producing the per-user
instruction document (PDF + email) with the QR code, setup key, and
sign-in steps.

## What it does

1. Searches OSCAR providers by last name (case-insensitive substring).
2. Groups results so each match represents a physical person:
   - Provider rows that share a non-empty `practitionerNo` collapse
     to one entry (multi-office doctors).
   - Anyone else — PAs, NPs, single-office providers, or rows with a
     blank `practitionerNo` — appears as a standalone entry, one per
     provider row.
3. Shows the matched person's accounts with their current 2FA status
   and prompts for confirmation.
4. Generates a fresh base32 secret (256 bits of entropy).
5. In a single transaction, sets `_EYR_2FAenabled = 1`,
   `_EYR_2FASecret = <new>`, and `_EYR_2FAtotp = 'sha256'` on every
   `security` row belonging to that person. In the same transaction it
   turns on OSCAR's two PIN check marks, "Pin(local) Enable" and
   "Pin(remote) Enable", on every account where one is cleared. Without
   them OSCAR never asks for the code, even though 2FA looks enabled.
6. Renders a one-page instruction document **in memory** — same content
   goes to:
   - the user's email (HTML body with inline QR + PDF attachment)
   - an optional local output directory (`OUTPUT_DIR`, off by default —
     the PDF contains the secret, so keeping a copy is opt-in)
   - an optional WebDAV upload (`WEBDAV_URL`, e.g. a Nextcloud folder —
     the preferred recovery-copy channel; a direct HTTP PUT, no mount)
   - a directory mounted on the host (`NEXTCLOUD_DIR`, legacy — prefer
     the WebDAV upload)
   At least one channel must be available or the script refuses to
   provision (a secret nobody can see would lock the user out).
7. Appends an audit-log row recording who provisioned whom and where
   the document went.

## What it does *not* do

By design, this tool only touches five columns of the `security`
table: the three `_EYR_2FA*` columns and the two PIN check marks
(`b_LocalLockSet`, `b_RemoteLockSet`). It does not create users, change
passwords, modify PINs (that's the rotation script's job), or alter the
`provider` table.

## Prerequisites

- **Python 3.8+** with `pip`.
- **MariaDB / MySQL** access to the OSCAR database, ideally via a
  dedicated `tfa_admin` user (see `sql/01_create_tfa_admin.sql`).
- **An SMTP relay** the host can reach.
- (Optional) An NTP-synced clock — TOTP only works correctly when the
  server's time is right.

### System packages

WeasyPrint needs Pango, HarfBuzz, and Cairo at runtime; the `mariadb`
Python driver needs the MariaDB connector library to build.

**AlmaLinux / RHEL / Rocky 8** (and Fedora derivatives still on Pango 1.42):

```sh
sudo dnf install -y python3-pip python3-devel \
                    pango pango-devel harfbuzz \
                    cairo cairo-devel \
                    gdk-pixbuf2 libffi-devel \
                    mariadb-connector-c-devel gcc
```

**AlmaLinux / RHEL / Rocky 9** and **Fedora 36+**:
same as above. The pinned WeasyPrint version (see below) works on
both old and new Pango, so a single package list covers all RHEL
derivatives.

**Debian / Ubuntu:**

```sh
sudo apt update
sudo apt install -y python3-pip python3-venv python3-dev \
                    libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b \
                    libcairo2 libgdk-pixbuf-2.0-0 libffi-dev \
                    libmariadb-dev gcc
```

The `*-devel` / `*-dev` packages are only needed while installing
`mariadb` from pip — you can remove them afterwards if you're tight on
disk.

### Note on WeasyPrint version

`requirements.txt` pins WeasyPrint to **52.5**. AlmaLinux 8 ships
Pango 1.42, but WeasyPrint 53 and later require Pango 1.44 features
(symbols like `pango_context_set_round_glyph_positions`). Without a
backport of newer Pango — which on RHEL-family distros is invasive —
WeasyPrint 53+ crashes at PDF render time with
`AttributeError: function/symbol '...' not found in library`.

WeasyPrint 52.5 produces visually identical PDFs for the limited CSS
this project uses, so the pin is the cleanest fix. If you ever need a
newer WeasyPrint feature (e.g. for a different project on the same
host), upgrade Pango first or run that project on a newer host.

## Installation (system-wide)

Install the system packages above first, then:

```sh
git clone https://github.com/<you>/oscar-2fa-provision.git
cd oscar-2fa-provision
sudo ./install.sh

# Create the dedicated DB user (edit the password first!)
sudo mysql < sql/01_create_tfa_admin.sql

# Fill in DB / SMTP / paths
sudo $EDITOR /etc/oscar-2fa-provision/oscar-2fa-provision.conf
```

`install.sh` lays the tool out FHS-style:

| Path | Purpose |
| --- | --- |
| `/opt/oscar-2fa-provision/` | code, templates, and a private venv with the Python deps |
| `/usr/local/bin/oscar-2fa-provision` | launcher (symlink) |
| `/etc/oscar-2fa-provision/oscar-2fa-provision.conf` | configuration (`root:root`, mode `600`) |
| `/etc/oscar-2fa-provision/ssh/` | SSH tunnel key(s), mode `700` |
| `/var/log/oscar-2fa-provision/` | audit log |
| `/var/lib/oscar-2fa-provision/output/` | generated PDFs |

- **Upgrading from before 1.2.0**: run `sql/02_grant_pin_locks.sql` once
  on the OSCAR database. Until then the tool stops before changing
  anything and prints the exact `GRANT` it needs.
- **Upgrade**: `git pull && sudo ./install.sh` — code and venv are
  refreshed; your existing config is never overwritten (a fresh
  `.conf.sample` is written beside it for diffing).
- **Migrating from a checkout deployment**: if the checkout has a
  populated `.env` and no `/etc` config exists yet, `install.sh`
  migrates the `.env` verbatim (credentials, SMTP, everything), then
  asks per path parameter — `OUTPUT_DIR`, `LOG_DIR`, `PKEY_FILE` —
  whether to **[k]eep** the current location, **[m]ove** the existing
  files to the FHS default and update the config, or (for `OUTPUT_DIR`
  only) **[d]isable** local PDF copies. Moves are performed by the
  installer: PDFs, `provision.log*`, or the SSH key (re-`chmod 600`).
  With `--non-interactive` (or no TTY) everything is kept in place.
  After verifying a run, the old `.env` can be deleted — the wrapper
  prefers the `/etc` config whenever it exists.
- **`--migrate-paths`**: re-run that keep-or-move review later against
  the existing `/etc` config (parameters already at their defaults are
  skipped).
- **`--no-venv`**: skip the private venv and use system-wide Python
  packages instead (the launcher falls back to `python3` on `PATH`).
- **Uninstall**: `sudo ./install.sh --uninstall` — removes code and
  launcher, keeps config, logs, and PDFs.

### Development mode (git checkout, no install)

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.sample .env && chmod 600 .env
$EDITOR .env
./oscar-2fa-provision.sh
```

## Configuration

Settings are read from the first of: `$CONFIG_DIR/$ENV_FILENAME` (explicit
override), `/etc/oscar-2fa-provision/oscar-2fa-provision.conf` (installed),
or `.env` next to the script (development) — or from the process
environment when running under cron / systemd. See `.env.sample` for the
full annotated list. Important groups:

| Group | Purpose |
| --- | --- |
| `DB_*` | OSCAR database connection. Use the `tfa_admin` credentials. |
| `SSH_*`, `PKEY_FILE`, `CERT_SECRET` | Optional SSH-tunnel mode for remote DBs. |
| `SMTP_*`, `FROM_ADDR`, `FROM_FRIENDLY` | Outbound email. `SMTP_MODE=ssl\|starttls\|plain`. |
| `CC_ADDRS` | Optional comma-separated list of addresses to CC on every successfully-sent provisioning email (e.g. clinic managers). Leave blank to skip. |
| `TOTP_*` | Algorithm/digits/period embedded in the QR. SHA-256, 6, 30 by default. |
| `OSCAR_LOGIN_URL`, `INITIAL_PASSWORD`, `CLINIC_ADMIN_CONTACT` | Strings printed in the user's document. |
| `OUTPUT_DIR` | Optional. If set, a copy of each PDF is kept there. Blank (default) = no local copy — the PDF contains the secret. |
| `WEBDAV_URL`, `WEBDAV_USER`, `WEBDAV_PASSWORD` | **Preferred recovery-copy channel.** Direct HTTP PUT of the PDF to a WebDAV folder (for Nextcloud: `https://<host>/remote.php/dav/files/<user>/<folder>`, with an app password). The folder must already exist. Blank `WEBDAV_URL` = disabled. |
| `WEBDAV_VERIFY_TLS` | Verify the server certificate (default `true`). Set `false` only for a trusted self-signed cert. |
| `NEXTCLOUD_DIR` | **Legacy** — prefer `WEBDAV_URL`. Writes the PDF into a directory mounted on the host; kept for setups that still rely on a FUSE/davfs mount (which can misbehave, e.g. in Proxmox LXC containers). |
| `LOG_DIR` | Where the audit log is appended. |

## Usage

```sh
oscar-2fa-provision          # installed
./oscar-2fa-provision.sh     # from a git checkout
```

You'll be prompted:

```
Search by last name (blank to quit): mosaad

──────────────────────────────────────────────────────────────────────
  Mosaad, Sonia
  practitionerNo: 78222
  email:          Soniamosaad@gmail.com
  accounts:       6
──────────────────────────────────────────────────────────────────────
    [disabled] smosaadb        Sonia B            (Burlington)
    [disabled] smosaadk        Sonia K            (Kitchener)
    [disabled] smosaadh        Sonia H            (Hamilton)
    [disabled] smosaadg        Sonia G            (Guelph)
    [disabled] smosaadnf       Sonia NF           (Niagara Falls)
    [disabled] smosaadsc       Sonia SC           (St. Catharines)
──────────────────────────────────────────────────────────────────────
  Provision 2FA for this user? [Y/n] y

  OUTPUT_DIR not set — no local PDF copy kept.
  Updated 6 security row(s).
  Email sent to Soniamosaad@gmail.com.

Done.
```

Useful flags:

- `--dry-run` — render the PDF but skip the DB update and email.
- `--no-email` — write the PDF and update the DB, but skip email.
- `--allow-high-ids` — also accept `provider_no` 100000 and above
  (support, test and migrated accounts), in the search and with
  `--provider-no`. They are left out by default. Such an account is
  always set up on its own, even when it shares a `practitionerNo` with
  someone else, so the two never end up with the same secret.
- `-s on|off` — override `SSH_ENABLED` for one run.
- `--version` — print the semantic version and exit (callers use this
  for feature detection; set `VERBOSE=0` for clean wrapper output).

## Non-interactive invocation

These flags let a calling script — primarily
[`provider-onboarding`](https://github.com/erobertus/provider-onboarding),
which runs this tool as an optional phase after creating a provider —
skip the search step while keeping the person summary and confirmation
prompt on the operator's terminal:

- `--provider-no N` — skip the last-name search and select the person
  owning this `provider_no`. Normal grouping still applies: if the row
  shares a non-empty `practitionerNo` with sibling offices, the whole
  multi-office person is selected and every account gets the same
  secret. The usual filter (`1 <= provider_no < 100000`, active status)
  applies, and `--allow-high-ids` lifts its upper limit; no match exits
  with code 4.
- `--if-enabled skip|replace|ask` — what to do when the person already
  has 2FA enabled on any account. `ask` (default) is the usual REPLACE
  warning prompt; `replace` proceeds with the replacement; `skip`
  prints a note and exits 3 without touching anything. Pass `skip`
  when an existing secret must be preserved (e.g. provider-onboarding's
  "existing doctor moving" mode copies the working secret to the new
  account — replacing it would invalidate the doctor's authenticator).
- `--yes` — assume "yes" at the provision confirmation. Requires
  `--provider-no`; combine with `--if-enabled skip|replace` so no
  prompt can appear (with `ask`, an already-enabled person still
  prompts — a destructive replace always needs an explicit answer).
- `--summary-file PATH` — after successful provisioning, append
  shell-sourceable lines to `PATH` so the caller can report the
  outcome without parsing human-oriented output. The secret is never
  written:

  ```sh
  TFA_UPDATED_ROWS=6
  TFA_PIN_LOCKS_ENABLED=0
  TFA_EMAIL_SENT_TO='user@example.com'
  TFA_WEBDAV_COPY='https://cloud.example.com/remote.php/dav/files/admin/2FA/...'
  TFA_DRY_RUN=0
  ```

### Exit codes

| Code | Meaning |
| --- | --- |
| `0` | provisioned successfully |
| `1` | refused / precondition failed (e.g. no delivery channel configured) |
| `2` | database connection failure |
| `3` | skipped: 2FA already enabled (`--if-enabled skip`) |
| `4` | no active provider matches `--provider-no` |
| `130` | cancelled at a prompt (or Ctrl-C) |

(Argparse usage errors — an unknown flag or bad value — also exit `2`,
per Unix convention. Feature-detect with `--version`, not by probing
flags.)

Example — fully unattended run from an orchestrator:

```sh
oscar-2fa-provision --provider-no 1234 --if-enabled skip --yes \
                    --summary-file /tmp/onboard.$$/2fa.env
```

## Re-issuance (lost phone, etc.)

If a user already has 2FA enabled, the script warns prominently and
requires explicit confirmation before replacing the secret. Replacement
invalidates the old authenticator entry immediately.

For the common case where a user's phone is wiped but the secret is
known to be safe, you don't need this script — fetch the existing PDF
from your recovery copy (the WebDAV folder, or the legacy Nextcloud
mount) and resend it manually.

## Audit log format

`provision.log` (in `LOG_DIR` — `/var/log/oscar-2fa-provision/` when
installed, `logs/` in a checkout) is a tab-separated append-only file
with these columns:

```
timestamp  actor  person_id  full_name  accounts_updated
email_sent_to  nextcloud_copy  dry_run  notes
```

`person_id` is the `practitionerNo` for grouped multi-office doctors,
or `p:<provider_no>` for standalone accounts — the prefix keeps the
two namespaces visually distinct.

The `nextcloud_copy` column (name kept for compatibility with existing
logs) records every remote copy that succeeded: the WebDAV destination
URL and/or the mount path, `;`-separated when both are configured.

`notes` holds `pin_locks_enabled=N` when the PIN check marks had to be
turned on for N accounts.

The secret itself is **never** written to the log.

## Related projects

- [`Oscar_2FA`](https://github.com/erobertus/Oscar_2FA) — the PIN
  rotation script that consumes the `_EYR_2FA*` columns this tool
  populates.
- [`Oscar_Auto_Billing`](https://github.com/erobertus/Oscar_Auto_Billing)
  — shares the configuration and DB connection pattern this tool
  follows on Helium.
- [`provider-onboarding`](https://github.com/erobertus/provider-onboarding)
  — the bash counterpart for cloning provider records and schedules.
