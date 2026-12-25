"""DM-05 onboarding: first administrator, organisation, people and access, mappings, connections.

Mounted with the signed-in API (``DATAMATIC_IDENTITY=oidc``). Every decision is made in
PostgreSQL by functions that authorise against the caller's own session and write their
audit record in the same transaction; this package validates input, calls them and shapes
their answers. Nothing here contacts a provider: connection checks run against the
configured credential adapter, which in development is the isolated test adapter.
"""
