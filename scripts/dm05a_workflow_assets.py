"""DM-05A: the per-run keys, tokens and passwords of the workflow profile.

Run only by ``scripts/datamatic.py stack up --identity ... --workflow``, with the build
workspace's interpreter (it needs ``cryptography``) and ``-I``. Everything it writes belongs to
one run, goes into that run's ``secrets`` directory and is listed (name and SHA-256, never a
value) in the JSON it prints, so ``stack down`` can remove exactly those files.

* one P-256 pair per direction (provider, intake, receipts, dispatch); each process is given
  only its own private key and the public keys of those it listens to;
* one webhook token per workflow, one token for the simulated provider;
* n8n's encryption key, its own database passwords, a runner token no runner is given, and an owner password hash that was made
  from random characters, so no password for it exists.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import string
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

DIRECTIONS = ("provider", "intake", "receipts", "dispatch")
TOKENS = (
    "workflow_db_password",
    "n8n_db_admin_password",
    "n8n_db_password",
    "n8n_encryption_key",
    "n8n_runner_token",
    "wf_intake_hook",
    "wf_receipts_hook",
    "wf_dispatch_hook",
    "wf_provider_token",
)
BCRYPT = "./" + string.ascii_uppercase + string.ascii_lowercase + string.digits


def unusable_owner_hash() -> str:
    """The form of a bcrypt hash without a known password behind it."""
    salt = "".join(secrets.choice(BCRYPT) for _ in range(21)) + secrets.choice(".Oeu")
    return "$2b$12$" + salt + "".join(secrets.choice(BCRYPT) for _ in range(31))


def key_pair() -> tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return private.decode("ascii"), public.decode("ascii")


def build() -> dict[str, str]:
    files = {name: secrets.token_urlsafe(32) for name in TOKENS}
    files["n8n_owner_hash"] = unusable_owner_hash()
    for direction in DIRECTIONS:
        files[f"wf_{direction}_key"], files[f"wf_{direction}_public"] = key_pair()
    return files


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="dm05a_workflow_assets.py")
    parser.add_argument("--secrets", type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.secrets.is_dir():
        print("the run's secrets directory does not exist", file=sys.stderr)
        return 2
    written: dict[str, str] = {}
    for name, value in build().items():
        path = args.secrets / name
        if path.exists():
            print("refused: a file of this name already exists", file=sys.stderr)
            return 2
        data = value.encode("ascii")
        path.write_bytes(data)
        written[name] = hashlib.sha256(data).hexdigest()
    print(json.dumps({"files": written}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
