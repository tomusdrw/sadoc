"""Exercise the service image and actual pi RPC sandbox without a model or credentials."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from sadoc.config import HOME
from sadoc.piworker import PiError, PiModel, PiSession

if os.getuid() == 0:
    raise SystemExit("Run this smoke check as the image's service user.")

# Exercise the deployment layout, including the outer App-key bubblewrap.
# Call this only in a disposable container without the production volume.
(HOME / "github-app").mkdir()
with TemporaryDirectory(dir=HOME) as temp:
    private = Path(temp)
    marker = private / "orchestrator-only"
    marker.write_text("private")
    workspace = private / "work"
    workspace.mkdir()
    os.environ["SADOC_CACHE_DIR"] = str(private / "cache")
    os.environ["GH_TOKEN"] = "smoke-test"
    os.environ["CUSTOM_SECRET"] = "smoke-test"
    session = PiSession(
        workspace,
        PiModel("smoke", "http://127.0.0.1:1", "smoke"),
        private / "pi",
        allow_network=False,
    )
    try:
        with session:
            result = session.bash(
                f'test "$SADOC_SANDBOX" = 1 && test ! -e {marker} && '
                'test -z "${GH_TOKEN:-}${CUSTOM_SECRET:-}" && '
                'printf "#include <stdlib.h>\\nint main(void) { return EXIT_SUCCESS; }\\n" '
                "| cc -x c -o /tmp/native-smoke - && /tmp/native-smoke && touch verified",
                timeout=30,
            )
            if result.get("data", {}).get("exitCode") != 0 or not (workspace / "verified").exists():
                raise SystemExit(f"pi RPC sandbox check failed: {result}")
    except PiError as exc:
        raise SystemExit(f"pi RPC startup failed: {exc}\n{session.stderr_tail()}") from exc
print("Sadoc's pi session linked and ran a native executable and kept private state hidden.")
