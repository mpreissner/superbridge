#!/usr/bin/env python3
import http.server, ssl, json, sys, datetime, os, subprocess

import sb_config

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 443
STATE_FILE = "/opt/superbridge/state.json"


def _is_adopted():
    try:
        with open(STATE_FILE) as f:
            return bool(json.load(f).get("adopted"))
    except (OSError, ValueError):
        return False

class Handler(http.server.BaseHTTPRequestHandler):
    def _log(self, method):
        body = b""
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length:
            body = self.rfile.read(length)
        ts = datetime.datetime.utcnow().isoformat()
        print(f"\n=== {ts} {method} {self.path} ===", flush=True)
        for k, v in self.headers.items():
            print(f"  {k}: {v}", flush=True)
        if body:
            print(f"  BODY: {body[:2000]!r}", flush=True)
        return body

    def do_GET(self):
        self._log("GET")
        resp = {
            "mac": sb_config.env("GATEWAY_MAC").replace(":", "").lower(),
            "host": sb_config.env("GATEWAY_IP"),
            "type": "UP-SuperLink-US",
            "name": "USL Gateway",
            "model": "USL-GW",
            "firmwareVersion": "1.10.0",
            "deviceId": sb_config.identity("HTTPS")[0],
            "isAdopted": _is_adopted(),
            "isAdopting": False,
            "systemId": "0xae90",
        }
        body = json.dumps(resp).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self._log("POST")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")
        if self.path.rstrip("/").endswith("/manage"):
            store_adoption_token(body)


def store_adoption_token(body):
    # A real device treats every /manage as a fresh adoption: drop any prior
    # adopted state and redial the controller presenting the new one-time token.
    try:
        token = json.loads(body)["mgmt"]["token"]
    except (ValueError, KeyError, TypeError):
        print("  /manage without mgmt.token; ignoring", flush=True)
        return
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"adopted": False, "token": token}, f)
    os.replace(tmp, STATE_FILE)
    print(f"  stored adoption token in {STATE_FILE}; restarting superbridge-ws", flush=True)
    subprocess.Popen(["systemctl", "restart", "superbridge-ws.service"], start_new_session=True)

    def log_message(self, fmt, *args):
        pass

ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain("/opt/superbridge/cert.pem", "/opt/superbridge/key.pem")

httpd = http.server.HTTPServer(("0.0.0.0", PORT), Handler)
httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
print(f"listening on :{PORT}", flush=True)
httpd.serve_forever()
