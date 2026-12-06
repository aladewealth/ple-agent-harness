"""ple-agent-harness WebSocket server (PLE serve protocol v1).

Binds 0.0.0.0:$PORT through the official protocol bridge (taskbridge.py), which
validates frames, correlates request ids, caps concurrent requests, handles
cancel, and always sends `done` (or `error`). Each task session goes to the
controller in harness.py; protocol code stays separate from engineering policy.
"""

import harness
import taskbridge

if __name__ == "__main__":
  taskbridge.run(harness.solve)
