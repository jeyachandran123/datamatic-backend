"""DM-03 isolated preview harness: synthetic Today on test-owned loopback ports.

Never packaged (pyproject selects ``app.datamatic*`` only), never copied into the
API image (the Docker context is an allowlist), and never reachable from the normal
application: its routes exist only in :func:`preview_datamatic.app.create_preview_app`.
"""
