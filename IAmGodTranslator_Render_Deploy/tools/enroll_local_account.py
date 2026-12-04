"""Enroll or reset an explicitly selected IAGT account from a trusted terminal."""
import argparse
import getpass
from pathlib import Path
import sys
import uuid
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import native_auth
from app.db import Database


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", type=uuid.UUID, required=True, help="Existing verified identity UUID")
    parser.add_argument("--login", required=True, help="Operator-assigned local login")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--reset", action="store_true")
    mode.add_argument("--import-verified-email", help="Import a missing profile using its independently verified UUID")
    args = parser.parse_args()
    db = Database()
    if not sys.stdin.isatty() or native_auth.mode() != "native" or db.config.backend != "postgres":
        parser.error("Native PostgreSQL mode and a trusted interactive terminal are required")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("New passphrase (15–128 characters): ")
            confirm = getpass.getpass("Confirm passphrase: ")
        if password != confirm:
            parser.error("Passphrases do not match")
        native_auth.enroll(db, str(args.user_id), args.login, password, reset=args.reset,
                           verified_email=args.import_verified_email)
    except native_auth.AuthDenied as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception:
        print("Enrollment failed. Check protected database access, profile and login uniqueness.", file=sys.stderr)
        return 1
    print("Credential recorded for the selected application identity.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
