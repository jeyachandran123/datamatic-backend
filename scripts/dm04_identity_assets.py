"""DM-04: per-run assets for the disposable local OpenID Connect issuer (Keycloak).

Run only by ``scripts/datamatic.py stack up --identity``, with the build workspace's
interpreter (it needs ``cryptography``) and ``-I``. Everything it writes is synthetic,
belongs to one run, goes into that run's ``secrets`` directory and is listed (name and
SHA-256, never a value) in the JSON it prints, so ``stack down`` can remove exactly
those files. Nothing here reaches a company directory or a live provider.

Written files:

* ``idp_ca`` - the run's own CA certificate (its private key is never written).
* ``idp_tls_cert`` / ``idp_tls_key`` - one leaf for ``localhost``, ``127.0.0.1`` and
  ``keycloak`` (the issuer inside the run's network); the journey's HTTPS front reuses it.
* ``oidc_client_secret``, ``identity_key`` - random, 43 URL-safe characters.
* ``idp_realm.json`` - the realm Keycloak imports: one confidential client (exact
  callback, PKCE S256), a browser flow with a real second factor (TOTP), synthetic users.
* ``idp_users.json`` - the synthetic users' passwords and TOTP seeds, for the journey only.

``--interactive`` (the hands-on launcher, never a journey): no TOTP seed is generated. Each
person gets a one-time password and must choose a new password and enrol their own
authenticator on the issuer's own pages, so the second factor is set up in that person's
browser and phone and never passes through any tool. The one-time passwords are written only
to ``sign_in_sheet.txt`` (listed by name and SHA-256 like every other file here, and removed
by ``stack down``) for the person at the keyboard to open.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import ipaddress
import json
import secrets
import string
import sys
import uuid
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

REALM = "datamatic"
CLIENT_ID = "datamatic-web"
#: ACR values this issuer uses: "pwd" is one factor, "mfa" is password and TOTP.
ACR_LOA = {"pwd": 1, "mfa": 2}

#: Synthetic people. ``person`` names the employee record the seed links (None: no
#: employee, the "not set up" case).
USERS = (
    ("dm-manager-a", "manager-a", "Synthetic", "Manager A"),
    ("dm-manager-b", "manager-b", "Synthetic", "Manager B"),
    ("dm-access-admin", "access-admin", "Synthetic", "Access Admin"),
    ("dm-inactive", "inactive", "Synthetic", "Former Manager"),
    ("dm-outsider", None, "Synthetic", "Outsider"),
    # DM-05 onboarding: the designated first administrator (linked only by the operator
    # command, never by the seed) and pre-provisioned people with no grants until setup.
    ("dm-first-admin", "first-admin", "Synthetic", "First Admin"),
    ("dm-it-admin", "it-admin", "Synthetic", "IT Admin"),
    ("dm-steward", "steward", "Synthetic", "Data Steward"),
    ("dm-finance", "finance", "Synthetic", "Finance Reviewer"),
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(directory: Path, name: str, data: bytes, written: dict[str, str]) -> None:
    path = directory / name
    if path.exists():
        raise SystemExit(f"{name} already exists: every run starts fresh")
    path.write_bytes(data)
    written[name] = _sha(data)


def _token() -> str:
    return secrets.token_urlsafe(32)


def _password() -> str:
    alphabet = string.ascii_letters + string.digits
    return "Dm4-" + "".join(secrets.choice(alphabet) for _ in range(24))


def _seed() -> str:
    # Keycloak keys TOTP with the UTF-8 bytes of this value.
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(32))


def certificates(run: str) -> tuple[bytes, bytes, bytes, str]:
    """(CA certificate, leaf certificate chain, leaf key, leaf SPKI SHA-256 base64)."""
    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Datamatic {run} local CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.DNSName("keycloak"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    spki = leaf.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return (
        ca.public_bytes(pem),
        leaf.public_bytes(pem) + ca.public_bytes(pem),
        leaf_key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ),
        base64.b64encode(hashlib.sha256(spki).digest()).decode("ascii"),
    )


def _execution(**fields: Any) -> dict[str, Any]:
    flow = bool(fields.get("flowAlias"))
    # Keycloak's representation carries both spellings of this field.
    return {
        "authenticatorFlow": flow,
        "autheticatorFlow": flow,
        "userSetupAllowed": False,
        **fields,
    }


#: Required actions the interactive realm turns on: the issuer's own pages for a new password
#: and for enrolling an authenticator (QR code shown only in that person's browser).
INTERACTIVE_ACTIONS = (
    ("UPDATE_PASSWORD", "Update Password", 30),
    ("CONFIGURE_TOTP", "Configure OTP", 10),
)

#: Who each synthetic person is, for the sign-in sheet (interactive runs only).
ROLES_FOR_PEOPLE = {
    "dm-first-admin": "designated first administrator: claims the company in Setup",
    "dm-it-admin": "pre-provisioned; becomes IT administrator once granted",
    "dm-steward": "pre-provisioned; becomes data steward once granted",
    "dm-finance": "pre-provisioned; becomes finance reviewer once granted",
    "dm-manager-a": "pre-provisioned; outlet manager once granted",
    "dm-manager-b": "pre-provisioned; area manager once granted",
    "dm-access-admin": "pre-provisioned employee",
    "dm-inactive": "a former employee: sign-in is refused",
    "dm-outsider": "no employee record: sign-in is refused",
}


def _credentials(p: dict[str, Any], interactive: bool) -> list[dict[str, Any]]:
    if interactive:
        return [{"type": "password", "value": p["password"], "temporary": True}]
    return [
        {"type": "password", "value": p["password"], "temporary": False},
        {
            "type": "otp",
            "userLabel": "synthetic authenticator",
            "secretData": json.dumps({"value": p["totp_seed"]}),
            "credentialData": json.dumps(
                {
                    "subType": "totp",
                    "digits": 6,
                    "counter": 0,
                    "period": 30,
                    "algorithm": "HmacSHA1",
                }
            ),
        },
    ]


def realm(
    web_origin: str,
    client_secret: str,
    people: list[dict[str, Any]],
    interactive: bool = False,
) -> dict[str, Any]:
    loa_map = json.dumps(ACR_LOA)
    return {
        "realm": REALM,
        "enabled": True,
        "sslRequired": "all",
        "registrationAllowed": False,
        "resetPasswordAllowed": False,
        "rememberMe": False,
        "loginWithEmailAllowed": False,
        "duplicateEmailsAllowed": False,
        "editUsernameAllowed": False,
        "bruteForceProtected": False,
        "accessTokenLifespan": 300,
        "ssoSessionIdleTimeout": 900,
        "ssoSessionMaxLifespan": 3600,
        "otpPolicyType": "totp",
        "otpPolicyAlgorithm": "HmacSHA1",
        "otpPolicyDigits": 6,
        "otpPolicyPeriod": 30,
        "otpPolicyLookAheadWindow": 1,
        "otpPolicyCodeReusable": False,
        "browserFlow": "datamatic-browser",
        "attributes": {"acr.loa.map": loa_map},
        "authenticationFlows": [
            {
                "alias": "datamatic-browser",
                "description": "Password, then a time-based one-time code (DM-04 local issuer)",
                "providerId": "basic-flow",
                "topLevel": True,
                "builtIn": False,
                "authenticationExecutions": [
                    _execution(authenticator="auth-cookie", requirement="ALTERNATIVE", priority=10),
                    _execution(flowAlias="datamatic-forms", requirement="ALTERNATIVE", priority=20),
                ],
            },
            {
                "alias": "datamatic-forms",
                "description": "Step-up by level of authentication",
                "providerId": "basic-flow",
                "topLevel": False,
                "builtIn": False,
                "authenticationExecutions": [
                    _execution(
                        flowAlias="datamatic-level-1", requirement="CONDITIONAL", priority=10
                    ),
                    _execution(
                        flowAlias="datamatic-level-2", requirement="CONDITIONAL", priority=20
                    ),
                ],
            },
            {
                "alias": "datamatic-level-1",
                "description": "Level 1: password",
                "providerId": "basic-flow",
                "topLevel": False,
                "builtIn": False,
                "authenticationExecutions": [
                    _execution(
                        authenticator="conditional-level-of-authentication",
                        authenticatorConfig="datamatic-loa-1",
                        requirement="REQUIRED",
                        priority=10,
                    ),
                    _execution(
                        authenticator="auth-username-password-form",
                        requirement="REQUIRED",
                        priority=20,
                    ),
                ],
            },
            {
                "alias": "datamatic-level-2",
                "description": "Level 2: one-time code",
                "providerId": "basic-flow",
                "topLevel": False,
                "builtIn": False,
                "authenticationExecutions": [
                    _execution(
                        authenticator="conditional-level-of-authentication",
                        authenticatorConfig="datamatic-loa-2",
                        requirement="REQUIRED",
                        priority=10,
                    ),
                    _execution(authenticator="auth-otp-form", requirement="REQUIRED", priority=20),
                ],
            },
        ],
        "authenticatorConfig": [
            {
                "alias": "datamatic-loa-1",
                "config": {"loa-condition-level": "1", "loa-max-age": "36000"},
            },
            {
                "alias": "datamatic-loa-2",
                "config": {"loa-condition-level": "2", "loa-max-age": "0"},
            },
        ],
        "requiredActions": [
            {
                "alias": "VERIFY_PROFILE",
                "name": "Verify Profile",
                "providerId": "VERIFY_PROFILE",
                "enabled": False,
                "defaultAction": False,
                "priority": 90,
                "config": {},
            },
            *(
                {
                    "alias": alias,
                    "name": name,
                    "providerId": alias,
                    "enabled": True,
                    "defaultAction": False,
                    "priority": priority,
                    "config": {},
                }
                for alias, name, priority in (INTERACTIVE_ACTIONS if interactive else ())
            ),
        ],
        "clients": [
            {
                "clientId": CLIENT_ID,
                "name": "Datamatic (local test)",
                "enabled": True,
                "protocol": "openid-connect",
                "publicClient": False,
                "clientAuthenticatorType": "client-secret",
                "secret": client_secret,
                "standardFlowEnabled": True,
                "implicitFlowEnabled": False,
                "directAccessGrantsEnabled": False,
                "serviceAccountsEnabled": False,
                "frontchannelLogout": False,
                "consentRequired": False,
                "fullScopeAllowed": False,
                "redirectUris": [f"{web_origin}/api/auth/callback"],
                "webOrigins": [],
                "attributes": {
                    "pkce.code.challenge.method": "S256",
                    "acr.loa.map": loa_map,
                    "use.refresh.tokens": "false",
                    "post.logout.redirect.uris": "",
                },
                "defaultClientScopes": ["basic", "acr"],
                "optionalClientScopes": [],
            }
        ],
        "users": [
            {
                "id": p["subject"],
                "username": p["username"],
                "enabled": True,
                "email": f"{p['username']}@synthetic.example",
                "emailVerified": True,
                "firstName": p["first"],
                "lastName": p["last"],
                "requiredActions": (
                    [alias for alias, _, _ in INTERACTIVE_ACTIONS] if interactive else []
                ),
                "credentials": _credentials(p, interactive),
            }
            for p in people
        ],
    }


def sign_in_sheet(args: argparse.Namespace, people: list[dict[str, Any]]) -> bytes:
    """The one page the person at the keyboard reads. Synthetic, local, one run only."""
    lines = [
        "Datamatic local app: synthetic sign-in sheet (this run only; deleted by stack down)",
        "",
        f"Open {args.web_origin} and choose Sign in.",
        f"The sign-in pages are served from https://localhost:{args.idp_port}.",
        "Both use this run's own certificate: your browser warns once for each address.",
        "",
        "Each password below works once. The sign-in page then asks you to choose a new",
        "password and to scan a QR code with an authenticator app on your phone (Google or",
        "Microsoft Authenticator, or any TOTP app); after that it asks for the 6-digit code.",
        "",
        "Start with dm-first-admin: claim the company in Setup, then grant the others access.",
        "",
    ]
    for p in people:
        lines.append(
            f"{p['username']:<17} {p['password']}   {ROLES_FOR_PEOPLE.get(p['username'], '')}"
        )
    return ("\n".join(lines) + "\n").encode("utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dm04_identity_assets.py")
    parser.add_argument("--run", required=True)
    parser.add_argument("--secrets", type=Path, required=True)
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--idp-port", type=int, required=True)
    parser.add_argument("--web-origin", required=True)
    parser.add_argument("--interactive", action="store_true")
    args = parser.parse_args(argv)
    if not args.web_origin.startswith("https://localhost:"):
        raise SystemExit("the web origin must be https://localhost:<port>")
    written: dict[str, str] = {}
    ca, chain, key, spki = certificates(args.run)
    _write(args.secrets, "idp_ca", ca, written)
    _write(args.secrets, "idp_tls_cert", chain, written)
    _write(args.secrets, "idp_tls_key", key, written)
    client_secret = _token()
    _write(args.secrets, "oidc_client_secret", client_secret.encode(), written)
    _write(args.secrets, "identity_key", _token().encode(), written)
    people = [
        {
            "username": username,
            "person": person,
            "first": first,
            "last": last,
            "subject": str(uuid.uuid4()),
            "password": _password(),
            "totp_seed": None if args.interactive else _seed(),
        }
        for username, person, first, last in USERS
    ]
    document = realm(args.web_origin, client_secret, people, args.interactive)
    _write(args.secrets, "idp_realm.json", json.dumps(document, indent=1).encode(), written)
    _write(args.secrets, "idp_users.json", json.dumps(people, indent=1).encode(), written)
    issuer = f"https://localhost:{args.idp_port}/realms/{REALM}"
    if args.interactive:
        _write(args.secrets, "sign_in_sheet.txt", sign_in_sheet(args, people), written)
    subjects = {p["person"]: p["subject"] for p in people if p["person"]}
    args.seed.mkdir(exist_ok=True)
    (args.seed / "subjects.json").write_text(json.dumps(subjects, indent=1), encoding="utf-8")
    print(
        json.dumps(
            {
                "files": written,
                "issuer": issuer,
                "client_id": CLIENT_ID,
                "acr": ACR_LOA,
                "users": [p["username"] for p in people],
                "leaf_spki_sha256": spki,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
