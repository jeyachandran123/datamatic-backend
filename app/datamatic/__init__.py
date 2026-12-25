"""Datamatic's supported API runtime (DM-01).

Everything the default ``datamatic-api`` process imports lives here: the
application factory, its own settings, request IDs, liveness and the optional
module registry. It depends on FastAPI, Pydantic and the standard library only.

The rest of the ``app`` package is inherited source. None of it is imported,
routed or started by this runtime until a later phase registers it as an
optional module and a deployment turns it on explicitly.
"""
