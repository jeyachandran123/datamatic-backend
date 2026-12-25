# First administrator: operating and recovery procedure (DM-05)

Audience: the operator who installs and runs Datamatic for one company. This procedure has
**no bypass**: there is no master password, magic header, recovery route, environment flag or
first-login promotion. Every step below goes through the same database functions, locks and
audit records as normal use.

## 1. Before the claim

| Situation | What to do |
|---|---|
| The designated person has not claimed yet and the time ran out | Run `designate-admin` again (it replaces the earlier designation and ends its setup sessions). |
| The wrong person was designated | `revoke-designation`, then `designate-admin` with the correct issuer and subject. |
| The person's sign-in is refused with "MFA required" | Their identity provider account must enrol and use a second factor. Datamatic does not lower the requirement. |
| `designate-admin` answers `already_installed`, `company_exists`, `business_records` or `administrator_exists` | The installation is not empty. Do not designate: go to section 2. |
| `subject_already_linked` | That identity already belongs to an employee. Designate a separate administrative identity; existing employees are never promoted. |

Commands (as the migration role, from the backend folder, never through the web app):

```powershell
python -m app.datamatic.db designate-admin --issuer https://<issuer> --subject <exact subject> --display-name "<name>" --ttl-minutes 30
python -m app.datamatic.db revoke-designation
```

Each prints JSON with a short hash of the subject only, and writes an audit record with the actor
`system`. Exit code 3 means refused (nothing changed).

## 2. After the claim

A claimed (or upgraded) installation never gets a new administrator from the operator command.
Administrators are added, changed and removed only by another administrator in Setup, People and
access, within their delegated scope. The last administrator cannot be removed, even by two
concurrent edits.

| Situation | What to do |
|---|---|
| One administrator is away and another exists | The other administrator assigns or removes access in Setup. |
| An administrator's phone or session is lost | Another administrator revokes that person's access (open sessions end at once), or the identity provider disables the account. Phone links and sessions are revoked as in DM-04. |
| The only administrator left the company or lost their identity | **Restore, do not bypass.** Restore the database from the last backup taken while a reachable administrator existed (section 3), or, for a new installation with no business records yet, rebuild it empty and designate again. Record the decision in the change log. |
| A suspected compromise of an administrator | Disable the identity at the provider, revoke the person's grants from another administrator account, review the audit log (`access.grant.*`, `setup.claim`, `organisation.*`, `connection.*`). |

## 3. Restoring

1. Stop the web app and the API (the database stays up).
2. Restore the database backup into a new database, check its revision with `python -m app.datamatic.db migrate current` (and `head` for the code's), then point the API at it.
3. Start the API, then the web app; sign in as the restored administrator (MFA required).
4. Revoke anything the restored state should not have (sessions, phone links, connection references).

Migrations can be rolled back with `python -m app.datamatic.db migrate downgrade 0002_identity` only on a disposable copy: rehearse it first (the DM-05 report records one
rehearsal).

## 4. What never to do

- Insert grants, employees, identity links or installation rows by hand.
- Run the API with `DATAMATIC_CREDENTIAL_STORE=test` in production (it is refused at start).
- Share an administrator's identity or second factor.
- Reuse a designation subject for an ordinary employee.
