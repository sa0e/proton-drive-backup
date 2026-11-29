#!/usr/bin/env python3
"""Stand-in for the proton-drive CLI, for trying the UI without a Proton account.

`fs upload` replays a recorded terminal session from tests/fixtures (when run in a
terminal, the way the app runs it), one redraw at a time. Everything else answers
just enough for the app to work. Use it with PROTON_DRIVE_BIN, e.g.

    docker run ... -v "$PWD/tests:/tests:ro" -e PROTON_DRIVE_BIN=/tests/fake_cli.py ...

FAKE_CLI_FIXTURE picks the recording (default upload_all_new.tty) and
FAKE_CLI_DELAY the seconds between redraws (default 0.15).
"""
import json
import os
import re
import sys
import time
from pathlib import Path

args = [a for a in sys.argv[1:] if a not in ("--json", "-j", "-v", "--verbose")]
fixtures = Path(__file__).resolve().parent / "fixtures"

if args[:1] == ["--version"]:
    print("Proton Drive CLI cli-drive@0.0.0-fake\nProton Drive SDK js@0.0.0-fake")
elif args[:2] == ["fs", "info"]:
    print(json.dumps({"name": {"ok": True, "value": "root"}, "type": "folder",
                      "ownedBy": {"email": "fake@example.invalid"}}))
elif args[:2] == ["fs", "list"]:
    print("[]")
elif args[:2] in (["fs", "create-folder"], ["auth", "logout"]):
    pass
elif args[:2] == ["auth", "login"]:
    print("Open following URL manually (can be on another device):\nhttps://example.invalid/login")
    time.sleep(2)
    print("Authentication successful")
elif args[:2] == ["fs", "upload"]:
    data = (fixtures / os.environ.get("FAKE_CLI_FIXTURE", "upload_all_new.tty")).read_text()
    delay = float(os.environ.get("FAKE_CLI_DELAY", "0.15"))
    for piece in re.split(r"(?=\x1b\[\?25l)", data):
        sys.stdout.write(piece)
        sys.stdout.flush()
        time.sleep(delay)
else:
    sys.exit(f"fake_cli: unsupported command: {' '.join(sys.argv[1:])}")
