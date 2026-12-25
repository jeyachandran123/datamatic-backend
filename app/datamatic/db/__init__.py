"""Datamatic's own PostgreSQL layer (DM-02): runtime engine, readiness, migrations, bootstrap.

Imported only in data mode or by the explicit database command
(``python -m app.datamatic.db``). The standalone process never imports it.

Four roles, four jobs:

``dm_bootstrap``       superuser in a local, disposable cluster only. Creates the
                       roles, the database and the ``vector`` extension, which it owns.
``datamatic_migrator`` owns the ``datamatic`` schema. Runs Alembic. Nothing else.
``datamatic_runtime``  the API's login. Reads; never owns, creates or alters anything.
``datamatic_workflow`` DM-05A: the workflow service's and worker's login. Runs the ``wf_*``
                       functions and reads no table. It cannot log in at all unless the run
                       has the workflow profile.
"""

from __future__ import annotations

#: Schema that holds Datamatic's tables and Alembic's version table.
SCHEMA = "datamatic"
#: The revision this code expects. tests_datamatic/test_migrations_offline.py keeps it
#: equal to the newest migration in app/datamatic/migrations/versions.
SCHEMA_REVISION = "0007_workflow"

BOOTSTRAP_ROLE = "dm_bootstrap"
MIGRATOR_ROLE = "datamatic_migrator"
RUNTIME_ROLE = "datamatic_runtime"
WORKFLOW_ROLE = "datamatic_workflow"
DATABASE = "datamatic"
