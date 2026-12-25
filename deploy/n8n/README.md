# The private workflow engine (n8n) for local integration

DM-05A. Three small n8n workflows carry signed envelopes between a provider and Datamatic. n8n
moves messages; Datamatic decides. Scope, approvals, the last check before sending, deduplication,
retries, receipts, replay and audit all live in PostgreSQL and the workflow service, never in a
workflow.

**Opt-in, local and simulated.** Nothing here starts unless you pass `--workflow`. Standalone
mode, data mode, the preview, company sign-in and onboarding do not need it. The provider is a
simulation that ships only in the test image. No real provider has been connected or verified.

## The pinned engine

| | |
|---|---|
| Image | `docker.n8n.io/n8nio/n8n:3.7.6` (official) |
| Digest, the runnable pin | `sha256:159f0a34add1ebc16dfc788997f2c2d7efafc505527ce735564245520df7d7b4` |
| Mode | regular (one container, no Redis, no queue mode) |
| Database | its own PostgreSQL server, `n8n-db`, with the restricted role `n8n_app` |

To move to another version, change the tag and digest together in `scripts/datamatic_workflow.py`,
then run the whole integration journey. `stack workflow settings` fails when a setting this
installation relies on no longer resolves to the wanted value.

## Commands (PowerShell, from the backend folder)

```powershell
$py = "<your Python 3.12>"
& $py scripts\datamatic.py workspace                              # mirror the source
& $py scripts\datamatic.py stack pull --workflow                  # once: the pinned images
& $py scripts\datamatic.py stack image --offline                  # build the API and test images

# Setup, import and activation in one step. Prints the run ID.
& $py scripts\datamatic.py stack up --identity --web-origin https://localhost:<port> --workflow --observability

& $py scripts\datamatic.py stack workflow ready    --run <ID>     # three separate answers, see below
& $py scripts\datamatic.py stack workflow import   --run <ID>     # again, with no duplicates; leaves them inactive
& $py scripts\datamatic.py stack workflow publish  --run <ID> intake      # then dispatch, receipts
& $py scripts\datamatic.py stack workflow list     --run <ID>     # active, drift from the exports, pinned data
& $py scripts\datamatic.py stack workflow settings --run <ID>     # what n8n itself resolved
& $py scripts\datamatic.py stack workflow storage  --run <ID>     # what n8n kept of executions: a total per workflow
& $py scripts\datamatic.py stack workflow routes   --run <ID>     # what n8n can and cannot reach
& $py scripts\datamatic.py stack workflow recreate --run <ID>     # a new container, same key and database
& $py scripts\datamatic.py stack down              --run <ID>     # this run only: containers, volumes, keys
```

The one integration test, from the web app's folder. It builds both applications, installs twice,
and ends with `RESULT PASS`, `FAIL` or `BLOCKED`:

```powershell
node scripts/datamatic.mjs workflow-journey --backend-root ..\datamatic-backend
```

`ready` answers three questions that must not be confused: does the engine answer, does its
database answer, and did a signed question go through the real Dispatch workflow and come back.
Only the third proves that messages can move.

## What runs, and who can reach whom

| Service | Does | Reaches |
|---|---|---|
| `n8n` | runs the three workflows | the workflow service and its own database |
| `n8n-db` | keeps workflows and encrypted credentials | nothing |
| `workflow-gateway` | takes in provider updates and receipts, checks their signature, signs them again for the engine | n8n |
| `workflow-service` | checks every envelope, records, decides, calls the provider | Datamatic's database, the provider |
| `workflow-worker` | claims approved answers, retries, asks about unknown outcomes | Datamatic's database, n8n, the service |

None of them publishes a port. n8n's editor, API, webhooks, database and metrics cannot be reached
from the host or the browser. n8n has no Datamatic database credential and no route to that
database, to the API or to the provider.

## The workflow files

`workflows/*.json` are the source of truth and `workflows/manifest.json` holds their SHA-256.
Change them in `scripts/dm05a_workflow_assets.py`, never in an editor, and run it to write them
again. A test fails when a file, its checksum, the allowed node list or a fixed destination
differs. They hold no pinned data, credential, instance ID or address outside the run.

## Secrets

`stack up` makes every key, token and password for one run, including n8n's encryption key. They
live in the run's own folder under `datamatic-build/dm02-runs/<ID>/secrets`, never in either
application copy, and `stack down` removes them. A new container of the same run keeps the key;
another run has its own.

## When something is wrong

The Workflow health page (Connections, Workflow health) shows each part, the queue, and why a
message stopped or cannot be replayed.

| What you see | What it means | What to do |
|---|---|---|
| Stopped, engine down | Approved answers wait in Datamatic and use up no retries. Updates are refused, so the provider sends them again. | Start or `recreate` n8n. The queue drains by itself. |
| State not known | The worker has stopped reporting. | Start `workflow-worker`. A claimed message returns to the queue when its lease ends. |
| Outcome unknown | The provider may have the message. It is never sent again on a guess. | Wait for a receipt, or ask the provider. |
| Gave up after retries | Every try failed before the provider took it. | Fix the cause, then replay with a reason. It needs the replay right and a recent sign-in. |

## Rolling back

Stop `workflow-worker`, `workflow-service`, `workflow-gateway` and the API, then migrate down to
`0005_accountable_owner` and start the 2.0.0 applications. The step down removes the workflow
tables and what they hold. It was rehearsed on throwaway databases only. Never run it on a working
installation without a backup and a decision.
