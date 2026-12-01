"""Transport for the policy-checked commands emitted by the pi extension."""

import json
import os
import socket
import sys

with socket.socket(socket.AF_UNIX) as sock:
    sock.connect("/run/sadoc-transport.sock")
    sock.sendall(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}).encode() + b"\n")
    with sock.makefile("rb") as stream:
        result = json.load(stream)
sys.stdout.write(result["stdout"])
sys.stderr.write(result["stderr"])
sys.exit(result["code"])
