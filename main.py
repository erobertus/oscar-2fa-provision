"""Interactive 2FA provisioning for OSCAR EMR.

Workflow:
    1. Prompt for last-name search (or select directly via --provider-no).
    2. Show matching person(s); prompt to pick one if multiple.
    3. Show their account(s) and current 2FA status; confirm before writing.
    4. Generate a fresh secret and update all of their security rows in
       a single transaction, turning on OSCAR's PIN check marks where they
       are cleared (without them the code is never asked for).
    5. Render the instruction document (HTML + PDF).
    6. Email the user (if their address is on file) and copy the PDF to
       Nextcloud (if a directory is configured).
    7. Append a row to the audit log.

Exits with distinct codes (see EXIT_CODES_HELP / --help) so shell
callers — notably provider-onboarding's optional 2FA phase — can tell
success, refusal, DB failure, skip, not-found, and cancellation apart.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import uuid
from pathlib import Path
from typing import List, Optional, Tuple

import db_config as cfg
import term
from audit import write_event
from db_connection import connect_to_database, missing_pin_lock_grant
from distribute import save_pdf, send_email, upload_webdav
from document import DocumentContext, render_html, render_pdf_bytes, render_plain_text
from provider import (
    Account,
    Person,
    find_by_provider_no,
    is_high_id,
    search_by_lastname,
)
from qr import render_qr_png_bytes
from sql_const import (
    BEGIN_TRAN,
    COMMIT_TRAN,
    PROVIDER_NO_MAX,
    ROLLBACK_TRAN,
    SQL_CHECK_PIN_LOCKS,
    SQL_ENABLE_PIN_LOCKS,
    SQL_UPDATE_2FA,
)
from totp import build_otpauth_uri, generate_secret


# Semantic version. The provider-onboarding orchestrator feature-detects
# the non-interactive flags via --version, so bump this whenever the CLI
# surface or an exit code changes.
__version__ = "1.2.0"

# Exit codes — documented in --help and README, relied on by the bash
# caller (provider-onboarding phase 6). Keep stable.
EXIT_OK = 0           # provisioned successfully
EXIT_REFUSED = 1      # refused / precondition failed (e.g. no delivery channel)
EXIT_DB_FAILURE = 2   # database connection failure
EXIT_SKIPPED = 3      # 2FA already enabled and --if-enabled skip
EXIT_NOT_FOUND = 4    # no active provider matches --provider-no
EXIT_CANCELLED = 130  # operator cancelled at a prompt (or Ctrl-C)

EXIT_CODES_HELP = """\
exit codes:
  0    provisioned successfully
  1    refused / precondition failed (e.g. no delivery channel configured)
  2    database connection failure
  3    skipped: 2FA already enabled (--if-enabled skip)
  4    no active provider matches --provider-no
  130  cancelled at a prompt (or Ctrl-C)
"""


# ---------------------------------------------------------------------------
# Pretty-printing helpers
# ---------------------------------------------------------------------------
def _yn(prompt: str, default: bool = False) -> bool:
    suffix = (
        f" {term.dim('[Y/n]')} " if default else f" {term.dim('[y/N]')} "
    )
    while True:
        ans = input(term.bold(prompt) + suffix).strip().lower()
        if not ans:
            return default
        if ans in ("y", "yes"):
            return True
        if ans in ("n", "no"):
            return False
        term.say_warn("  Please answer 'y' or 'n'.")


def _pick_one(prompt: str, options: List[str]) -> int:
    """Prompt the user to pick one of `options` by number. Returns 0-based index."""
    for i, label in enumerate(options, 1):
        print(f"  {term.picker_index(i)} {label}")
    while True:
        ans = input(term.bold(prompt) + " ").strip()
        if ans.isdigit():
            n = int(ans)
            if 1 <= n <= len(options):
                return n - 1
        term.say_warn(f"  Enter a number between 1 and {len(options)}.")


# ---------------------------------------------------------------------------
# Search → pick → confirm
# ---------------------------------------------------------------------------
def search_and_select(
    connection, allow_high_ids: bool = False
) -> Optional[Person]:
    """Run the interactive search loop until the user picks a Person or quits."""
    while True:
        query = input(
            term.bold("Search by last name") + term.dim(" (blank to quit): ")
        ).strip()
        if not query:
            return None

        people = search_by_lastname(
            connection, query, allow_high_ids=allow_high_ids
        )
        if not people:
            term.say_warn(f"  No active users found matching '{query}'.")
            continue

        if len(people) == 1:
            return people[0]

        print()
        term.say_ok(f"Found {len(people)} matches for '{query}':")
        labels = []
        for p in people:
            if p.practitioner_no and len(p.accounts) > 1:
                labels.append(
                    f"{term.bold(p.full_name)}  {term.dim('—')}  "
                    f"practitionerNo {p.practitioner_no}  {term.dim('—')}  "
                    f"{len(p.accounts)} offices"
                )
            else:
                # Standalone or single-office account
                team = (
                    f" {term.dim('(' + p.accounts[0].team + ')')}"
                    if p.accounts and p.accounts[0].team
                    else ""
                )
                user = p.accounts[0].user_name if p.accounts else "?"
                labels.append(
                    f"{term.bold(p.full_name)}  {term.dim('—')}  {user}{team}"
                )
        idx = _pick_one("  Pick one:", labels)
        return people[idx]


def _pin_status(account: Account) -> str:
    """'on', 'off', or which of the two PIN check marks is the only one set."""
    if account.pin_locks_on:
        return "on"
    if account.pin_local:
        return "local"
    if account.pin_remote:
        return "remote"
    return "off"


def show_person(person: Person) -> None:
    """Print a summary of the person and all their accounts."""
    term.hr()
    print(f"  {term.bold(person.full_name)}")
    if person.practitioner_no:
        print(f"  {term.dim('practitionerNo:')} {person.practitioner_no}")
    else:
        print(f"  {term.dim('provider_no:   ')} {person.provider_no}")
    email_text = person.email if person.email else term.dim("(none on file)")
    print(f"  {term.dim('email:         ')} {email_text}")
    print(f"  {term.dim('accounts:      ')} {len(person.accounts)}")
    term.hr()
    # Pad to fixed visible widths first, then colorize. Coloring before
    # padding would inflate the f-string width with invisible escape
    # characters and misalign columns.
    h_2fa = f"{'2FA':<5}"
    h_pin = f"{'PIN':<7}"
    h_user = f"{'Username':<14}"
    h_name = f"{'Display name':<18}"
    print(
        f"    {term.bold(h_2fa)} {term.bold(h_pin)} {term.bold(h_user)}  "
        f"{term.bold(h_name)} {term.bold('Office')}"
    )
    term.hr()
    for a in person.accounts:
        status_padded = f"{'on' if a.is_2fa_enabled else 'off':<5}"
        if a.is_2fa_enabled:
            status = term.green(status_padded)
        else:
            status = term.dim(status_padded)
        pin_padded = f"{_pin_status(a):<7}"
        pin = term.green(pin_padded) if a.pin_locks_on else term.yellow(pin_padded)
        team = term.dim(f"({a.team})") if a.team else ""
        print(f"    {status} {pin} {a.user_name:<14}  {a.first_name:<18} {team}")
    term.hr()


# ---------------------------------------------------------------------------
# DB write
# ---------------------------------------------------------------------------
def update_2fa_for_person(
    connection, person: Person, secret: str, algorithm: str
) -> Tuple[int, int]:
    """Update all of `person`'s security rows in a single transaction.

    Also turns on both PIN check marks wherever one is cleared, and reads
    them back before committing: 2FA without them would look enabled while
    OSCAR never asks for the code.

    Returns (accounts updated, accounts whose PIN check marks were turned on).
    """
    cur = connection.cursor(buffered=True)
    autocommit_was = connection.autocommit
    connection.autocommit = False
    pin_enabled = 0

    try:
        cur.execute(BEGIN_TRAN)
        for account in person.accounts:
            cur.execute(
                SQL_UPDATE_2FA, (secret, algorithm, account.security_no)
            )
            cur.execute(SQL_ENABLE_PIN_LOCKS, (account.security_no,))
            pin_enabled += cur.rowcount
            cur.execute(SQL_CHECK_PIN_LOCKS, (account.security_no,))
            if cur.fetchone() != (1, 1):
                raise RuntimeError(
                    f"PIN check marks did not take effect for "
                    f"{account.user_name}; nothing was changed."
                )
        cur.execute(COMMIT_TRAN)
        return len(person.accounts), pin_enabled
    except Exception:
        try:
            cur.execute(ROLLBACK_TRAN)
        except Exception:
            pass
        raise
    finally:
        connection.autocommit = autocommit_was
        cur.close()


# ---------------------------------------------------------------------------
# Document build + distribute
# ---------------------------------------------------------------------------
def build_documents(person: Person, secret: str):
    """Render the PDF and HTML/text email bodies for a person.

    The PDF is rendered in memory only — main() decides which destinations
    (OUTPUT_DIR, NEXTCLOUD_DIR, email attachment) receive a copy.

    Returns: (pdf_bytes, pdf_filename, email_html, qr_png_bytes, email_text, qr_cid)
    """
    # Build the otpauth URI; account label is "Lastname, Firstname".
    account_label = person.full_name
    otpauth = build_otpauth_uri(
        secret=secret,
        account=account_label,
        issuer=cfg.TOTP_ISSUER,
        algorithm=cfg.TOTP_ALGORITHM,
        digits=cfg.TOTP_DIGITS,
        period=cfg.TOTP_PERIOD,
        image_url=cfg.TOTP_IMAGE_URL,
    )

    # QR is rendered once and reused: as bytes for the email cid embed,
    # and as a base64 data URI for the PDF render.
    qr_png = render_qr_png_bytes(otpauth)
    import base64
    qr_data_uri = "data:image/png;base64," + base64.b64encode(qr_png).decode("ascii")

    # Display the secret in a human-friendly way: groups of 4 for readability,
    # but the underlying string fed to the QR remains the canonical form.
    secret_display = " ".join(
        secret.upper()[i : i + 4] for i in range(0, len(secret), 4)
    )

    ctx = DocumentContext(
        full_name=person.full_name,
        usernames=[
            {"user_name": a.user_name, "team": a.team} for a in person.accounts
        ],
        login_url=cfg.OSCAR_LOGIN_URL,
        initial_password=cfg.INITIAL_PASSWORD,
        secret_display=secret_display,
        totp_issuer=cfg.TOTP_ISSUER,
        totp_digits=cfg.TOTP_DIGITS,
        totp_period=cfg.TOTP_PERIOD,
        clinic_admin_contact=cfg.CLINIC_ADMIN_CONTACT,
    )

    # PDF: QR is embedded as a data URI so WeasyPrint doesn't need access
    # to any external file.
    pdf_html = render_html(ctx, qr_src=qr_data_uri)
    pdf_bytes = render_pdf_bytes(pdf_html)
    pdf_filename = f"{person.safe_filename_stem}.pdf"

    # Email: QR is referenced by cid: and attached as a related part.
    qr_cid = f"qr-{uuid.uuid4().hex}"
    email_html = render_html(ctx, qr_src=f"cid:{qr_cid}")
    email_text = render_plain_text(email_html)

    return pdf_bytes, pdf_filename, email_html, qr_png, email_text, qr_cid


# ---------------------------------------------------------------------------
# Machine-readable summary (for the provider-onboarding orchestrator)
# ---------------------------------------------------------------------------
def write_summary_file(
    path: str,
    updated: int,
    pin_enabled: int,
    email_sent_to: str,
    webdav_copy: str,
    dry_run: bool,
) -> None:
    """Append shell-sourceable KEY=VALUE lines describing the outcome.

    Never writes the secret, or anything that could reconstruct it.
    """

    def _q(value: str) -> str:
        # POSIX single-quoting: close, escaped quote, reopen.
        return "'" + str(value).replace("'", "'\\''") + "'"

    lines = [
        f"TFA_UPDATED_ROWS={updated}",
        f"TFA_PIN_LOCKS_ENABLED={pin_enabled}",
        f"TFA_EMAIL_SENT_TO={_q(email_sent_to)}",
        f"TFA_WEBDAV_COPY={_q(webdav_copy)}",
        f"TFA_DRY_RUN={1 if dry_run else 0}",
    ]
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# Top-level run
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Provision OSCAR EMR 2FA for a user — interactively, or "
            "non-interactively via --provider-no."
        ),
        epilog=EXIT_CODES_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"oscar-2fa-provision {__version__}",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Render the document but do NOT update the DB or send email.",
    )
    parser.add_argument(
        "-s", "--ssh", dest="ssh_mode",
        choices=["on", "off", "1", "0", "true", "false"],
        help="Override SSH_ENABLED for this run.",
    )
    parser.add_argument(
        "--no-email",
        action="store_true",
        help="Skip sending the email even if SMTP and recipient are configured.",
    )
    parser.add_argument(
        "--provider-no",
        type=int,
        metavar="N",
        help=(
            "Skip the interactive search and select the person owning this "
            "provider_no (multi-office practitionerNo grouping still "
            "applies). Exits 4 if no active provider matches."
        ),
    )
    parser.add_argument(
        "--allow-high-ids",
        action="store_true",
        help=(
            f"Also accept provider_no {PROVIDER_NO_MAX} and above (support, "
            "test and migrated accounts), which are left out by default. "
            "Such an account is always set up on its own, even when it "
            "shares a practitionerNo with someone else."
        ),
    )
    parser.add_argument(
        "--if-enabled",
        choices=["skip", "replace", "ask"],
        default="ask",
        help=(
            "What to do when the person already has 2FA enabled on any "
            "account: 'ask' (default) shows the REPLACE warning and prompts; "
            "'replace' proceeds with the replacement; 'skip' prints a note "
            "and exits 3 without touching anything."
        ),
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help=(
            "Assume 'yes' at the provision confirmation. Requires "
            "--provider-no; combine with --if-enabled skip|replace so no "
            "prompt can appear (with 'ask', an already-enabled person still "
            "prompts)."
        ),
    )
    parser.add_argument(
        "--summary-file",
        metavar="PATH",
        help=(
            "After successful provisioning, append shell-sourceable "
            "TFA_* KEY=VALUE lines to this file (never the secret)."
        ),
    )
    args = parser.parse_args()

    if args.yes and args.provider_no is None:
        parser.error("--yes requires --provider-no")

    # Resolve effective SSH mode
    use_ssh = cfg.SSH_ENABLED
    if args.ssh_mode is not None:
        use_ssh = args.ssh_mode.lower() in ("on", "1", "true")

    # Connect
    db_config = {
        "db_user": cfg.DB_USER,
        "db_secret": cfg.DB_SECRET,
        "db_host": cfg.DB_HOST,
        "db_port": cfg.DB_PORT,
        "db_database": cfg.DB_DATABASE,
        "db_compress": cfg.DB_COMPRESS,
        "ssh_db_host": cfg.SSH_DB_HOST,
        "ssh_user": cfg.SSH_USER,
        "ssh_port": cfg.SSH_PORT,
        "pkey_file": cfg.PKEY_FILE,
        "cert_secret": cfg.CERT_SECRET,
        "verbose": cfg.VERBOSE,
    }

    connection, tunnel = connect_to_database(use_ssh, db_config)
    if connection is None:
        term.say_err("Could not connect to the database. See messages above.")
        return EXIT_DB_FAILURE

    try:
        # The PIN check marks are part of every provisioning, so find out
        # about missing DB rights before anything is generated or sent.
        grant = missing_pin_lock_grant(connection)
        if grant is not None:
            term.say_err(
                "The database user may not read or set OSCAR's PIN check "
                "marks. Nothing was changed."
            )
            term.say_err("Run this once as a DB administrator, then try again:")
            print(grant)
            return EXIT_REFUSED

        # Step 1: select — directly by --provider-no, or interactively.
        if args.provider_no is not None:
            if is_high_id(args.provider_no) and not args.allow_high_ids:
                term.say_err(
                    f"provider_no {args.provider_no} is {PROVIDER_NO_MAX} or "
                    f"above. Add --allow-high-ids to set it up."
                )
                return EXIT_NOT_FOUND
            person = find_by_provider_no(
                connection,
                str(args.provider_no),
                allow_high_ids=args.allow_high_ids,
            )
            if person is None:
                term.say_err(
                    f"No active provider matches provider_no "
                    f"{args.provider_no} (inactive, out of range, or no "
                    f"security row)."
                )
                return EXIT_NOT_FOUND
        else:
            person = search_and_select(
                connection, allow_high_ids=args.allow_high_ids
            )
            if person is None:
                term.say_dim("Cancelled.")
                return EXIT_CANCELLED

        # Step 2: show the picture
        show_person(person)

        # --if-enabled skip short-circuits before the delivery-channel
        # check: nothing will be written, so no channel is needed.
        if person.any_2fa_enabled() and args.if_enabled == "skip":
            term.say_warn(
                "  2FA is already enabled for this person — skipping "
                "(--if-enabled skip). Nothing changed."
            )
            if person.accounts_without_pin_locks():
                term.say_warn(
                    "  WARNING: a PIN check mark is cleared on: "
                    + ", ".join(
                        a.user_name for a in person.accounts_without_pin_locks()
                    )
                    + ". OSCAR may not ask for the code there."
                )
            return EXIT_SKIPPED

        # Which delivery channels can carry the instruction document?
        can_email = (
            person.has_email()
            and not args.no_email
            and bool(cfg.SMTP_HOST)
            and bool(cfg.FROM_ADDR)
        )
        channels = []
        if can_email:
            channels.append(f"email to {person.email}")
        if cfg.OUTPUT_DIR:
            channels.append(f"local copy in {cfg.OUTPUT_DIR}")
        if cfg.WEBDAV_URL:
            channels.append(f"WebDAV upload to {cfg.WEBDAV_URL}")
        if cfg.NEXTCLOUD_DIR:
            channels.append(f"copy in {cfg.NEXTCLOUD_DIR}")

        if not person.has_email():
            term.say_warn(
                "  WARNING: no email on file for this person — "
                "the document cannot be emailed."
            )
            print()

        # Refuse to write a secret nobody will ever see: with no channel
        # at all, provisioning would lock the user out of their account.
        if not channels and not args.dry_run:
            term.say_err(
                "  No delivery channel for the instruction document: email is "
                "unavailable and none of OUTPUT_DIR, WEBDAV_URL, or "
                "NEXTCLOUD_DIR is set."
            )
            term.say_err("  Refusing to provision. Configure at least one channel.")
            return EXIT_REFUSED

        # Step 3: confirmation
        if person.any_2fa_enabled():
            term.say_warn(
                "  WARNING: 2FA is already enabled for one or more accounts."
            )
            print(
                f"  Provisioning will {term.red(term.bold('REPLACE'))} "
                f"the existing secret. The user's"
            )
            print(
                "  current authenticator entry will stop working immediately."
            )
            print()
            if args.if_enabled == "replace" and args.yes:
                term.say_dim(
                    "  --if-enabled replace --yes: replacing without prompting."
                )
            elif not _yn("  Replace the existing secret?", default=False):
                term.say_dim("Cancelled.")
                return EXIT_CANCELLED
        else:
            if args.yes:
                term.say_dim("  --yes: provisioning without prompting.")
            elif not _yn("  Provision 2FA for this user?", default=True):
                term.say_dim("Cancelled.")
                return EXIT_CANCELLED

        # Step 4: generate secret + build documents
        term.header("Provisioning")

        secret = generate_secret()

        pdf_bytes, pdf_filename, email_html, qr_png, email_text, qr_cid = (
            build_documents(person, secret)
        )

        # Local copy is opt-in: the PDF contains the secret, so nothing is
        # written to disk unless OUTPUT_DIR is explicitly configured.
        if cfg.OUTPUT_DIR:
            pdf_path = save_pdf(
                pdf_bytes, cfg.OUTPUT_DIR, pdf_filename, create_dir=True
            )
            print(f"  {term.dim('PDF written:')}    {pdf_path}")
        else:
            term.say_dim("  OUTPUT_DIR not set — no local PDF copy kept.")

        # Step 5: write to DB (unless dry-run)
        if args.dry_run:
            term.say_warn("  DRY-RUN: skipping DB update and email.")
            updated = 0
            pin_enabled = 0
            to_enable = person.accounts_without_pin_locks()
            if to_enable:
                term.say_dim(
                    "  Would turn on the PIN check marks for: "
                    + ", ".join(a.user_name for a in to_enable)
                )
        else:
            updated, pin_enabled = update_2fa_for_person(
                connection, person, secret, cfg.TOTP_ALGORITHM
            )
            term.say_ok(f"  Updated {updated} security row(s).")
            if pin_enabled:
                term.say_ok(
                    f"  PIN check marks turned on for {pin_enabled} account(s)."
                )
            else:
                term.say_dim("  PIN check marks were already on.")

        # Step 6a: email
        email_destination = ""
        if not args.dry_run and can_email:
            try:
                send_email(
                    smtp_host=cfg.SMTP_HOST,
                    smtp_port=cfg.SMTP_PORT,
                    smtp_mode=cfg.SMTP_MODE,
                    smtp_user=cfg.SMTP_USER,
                    smtp_password=cfg.SMTP_PASSWORD,
                    from_addr=cfg.FROM_ADDR,
                    from_friendly=cfg.FROM_FRIENDLY,
                    to_addrs=[person.email],
                    cc_addrs=cfg.CC_ADDRS or None,
                    subject=f"OSCAR EMR access and 2FA setup for {person.full_name}",
                    html_body=email_html,
                    text_body=email_text,
                    qr_png=qr_png,
                    qr_cid=qr_cid,
                    pdf_bytes=pdf_bytes,
                    pdf_filename=pdf_filename,
                )
                email_destination = person.email
                if cfg.CC_ADDRS:
                    term.say_ok(
                        f"  Email sent to {person.email} "
                        f"(cc: {', '.join(cfg.CC_ADDRS)})."
                    )
                else:
                    term.say_ok(f"  Email sent to {person.email}.")
            except Exception as e:
                term.say_err(f"  ERROR: email send failed: {e}")
        elif args.no_email:
            term.say_dim("  --no-email: skipping email send.")
        elif not cfg.SMTP_HOST or not cfg.FROM_ADDR:
            term.say_dim("  Skipping email — SMTP_HOST or FROM_ADDR not configured.")

        # Step 6b: WebDAV upload (preferred remote-copy channel)
        webdav_dest = ""
        if not args.dry_run and cfg.WEBDAV_URL:
            try:
                webdav_dest = upload_webdav(
                    pdf_bytes,
                    pdf_filename,
                    url=cfg.WEBDAV_URL,
                    user=cfg.WEBDAV_USER,
                    password=cfg.WEBDAV_PASSWORD,
                    verify_tls=cfg.WEBDAV_VERIFY_TLS,
                )
                term.say_ok(f"  WebDAV upload: {webdav_dest}")
            except Exception as e:
                term.say_err(f"  ERROR: WebDAV upload failed: {e}")

        # Step 6c: Nextcloud mount copy (legacy — prefer WEBDAV_URL)
        nextcloud_path: Optional[Path] = None
        if not args.dry_run and cfg.NEXTCLOUD_DIR:
            try:
                nextcloud_path = save_pdf(
                    pdf_bytes, cfg.NEXTCLOUD_DIR, pdf_filename
                )
                if nextcloud_path:
                    term.say_ok(f"  Nextcloud copy: {nextcloud_path}")
            except Exception as e:
                term.say_err(f"  ERROR: Nextcloud copy failed: {e}")

        # Step 7: audit log. The remote-copy column records every remote
        # destination that succeeded (WebDAV URL and/or mount path).
        remote_copies = "; ".join(
            dest
            for dest in (
                webdav_dest,
                str(nextcloud_path) if nextcloud_path else "",
            )
            if dest
        )
        write_event(
            cfg.LOG_DIR,
            actor=os.getenv("SUDO_USER") or getpass.getuser(),
            person_id=person.person_id,
            full_name=person.full_name,
            accounts_updated=updated,
            email_sent_to=email_destination,
            nextcloud_copy=remote_copies,
            dry_run=args.dry_run,
            notes=f"pin_locks_enabled={pin_enabled}" if pin_enabled else "",
        )

        # Step 8: machine-readable summary for the orchestrator (optional).
        if args.summary_file:
            try:
                write_summary_file(
                    args.summary_file,
                    updated=updated,
                    pin_enabled=pin_enabled,
                    email_sent_to=email_destination,
                    webdav_copy=webdav_dest,
                    dry_run=args.dry_run,
                )
                term.say_dim(f"  Summary appended to {args.summary_file}.")
            except OSError as e:
                term.say_err(f"  ERROR: could not write summary file: {e}")

        print()
        term.say_ok("Done.")
        return EXIT_OK

    finally:
        try:
            connection.close()
        except Exception:
            pass
        if tunnel is not None and tunnel.is_active:
            tunnel.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print()
        term.say_dim("Cancelled.")
        sys.exit(EXIT_CANCELLED)
