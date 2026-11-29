"""Shared pytest configuration.

Pins YARIS_LOG_DIR to a throwaway directory *before* any test module imports
`yaris_obd_mcp.api_server`. Without this, a host where the production log
directory is writable (the VPS) would let the import-time `create_app()` attach
a handler to /opt/yaris-obd-mcp/logs/error.log, so test records would land in
the file the iOS app reads and the production handler would be closed by the
test teardown.
"""

from __future__ import annotations

import os
import tempfile

os.environ.setdefault("YARIS_LOG_DIR", tempfile.mkdtemp(prefix="yaris-test-logs-"))
