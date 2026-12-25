"""Active checks for Datamatic's supported runtime (DM-01).

Separate from ``tests/``, the inherited suite, whose conftest imports the
database, cache and identity stack. These tests import only ``app.datamatic``,
the standard library and the locked test tools.
"""
