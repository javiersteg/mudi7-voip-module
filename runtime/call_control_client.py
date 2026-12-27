"""Root-only RPC client used by the AudioSocket media process."""
import json
import socket

CONTROL_SOCKET = "/tmp/mudi7-voip/call.sock"
MAX_RESPONSE = 65536  # Includes the bounded 30-entry RAM call history.


def control(method, identity, socket_path=CONTROL_SOCKET, *, timeout=None, failure_stage=None):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        # ready/release can perform three bounded AT transactions while holding
        # the controller lock. Allow that work and one preceding status poll.
        client.settimeout(timeout if timeout is not None else
                          40 if method in ("ready", "release", "config_begin", "reload") else 12)
        client.connect(socket_path)
        request = {"method": method}
        if identity is not None:
            request["uuid"] = str(identity)
        if method == 'media_failed' and failure_stage is not None:
            request['failure_stage'] = failure_stage
        client.sendall((json.dumps(request) + "\n").encode())
        with client.makefile("rb") as reader:
            row = reader.readline(MAX_RESPONSE + 1)
        if not row or len(row) > MAX_RESPONSE or not row.endswith(b"\n"):
            raise RuntimeError("controller response missing, unterminated or too large")
        response = json.loads(row)
        if not isinstance(response, dict):
            raise RuntimeError("controller response must be an object")
        if response.get("ok") is not True:
            raise RuntimeError(response.get("error", "call controller rejected request"))
        return response
