"""Workflow transport (DM-05A): Datamatic's own processes around an isolated n8n.

n8n carries signed messages; it decides nothing and stores nothing about the business. Every
rule, permission, duplicate check, approval, retry and record lives in PostgreSQL
(migration 0007) and is reached only from here:

``gateway``  the one authenticated entry for provider updates and receipts. Checks the
             provider's signature, stages free text directly with ``service``, signs a minimal
             envelope and hands it to a fixed n8n webhook. Holds no database credentials.
``service``  verifies every envelope and calls the database. The only process that reaches the
             provider's sending address, and only after the final gate allowed that attempt.
``worker``   claims due jobs, signs them, hands them to n8n, recovers lost leases, asks about
             unknown outcomes and reports what it sees of the runtime. The only retry owner.

None of the three is reachable through the browser's proxy or published on the host. The
standalone and data-mode API never import this package's processes: ``routes`` (observation
and replay for signed-in employees) reads the database and works while n8n is stopped.
"""
