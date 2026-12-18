"""Linux CLI integration test using a fresh Secret Service and loopback router.

Run with a keyring-enabled CLI:
    python3 tests/local_keyring.py target/debug/zte-cpe-rs

Requires dbus-daemon, dbus-send, gnome-keyring-daemon, OpenSSL and Python 3.
All credential data is synthetic. The test starts its own D-Bus session and
GNOME Keyring with a temporary home; it never uses the desktop session bus.
"""

import hashlib
import http.server
import json
import os
from pathlib import Path
import secrets
import ssl
import subprocess
import sys
import tempfile
import threading
import time


class Router(http.server.BaseHTTPRequestHandler):
    salt = "SYNTHETIC-SALT"

    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))[0]
        _, _, method, params = request["params"]
        self.server.calls.append(method)
        if method == "web_login_info":
            result = {"zte_web_sault": self.salt}
        elif method == "web_login":
            self.server.hashes.append(params["password"])
            result = {"result": 1}  # Refuse the mock login after receiving the hash.
        else:
            self.send_error(403)
            return
        response = json.dumps([{"jsonrpc": "2.0", "id": request["id"], "result": [0, result]}]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


def password_hash(password):
    inner = hashlib.sha256(password.encode()).hexdigest().upper()
    return hashlib.sha256((inner + Router.salt).encode()).hexdigest().upper()


def stop(process):
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def wait_for_service(env, daemon):
    for _ in range(50):
        if daemon.poll() is not None:
            raise RuntimeError("private GNOME Keyring daemon exited")
        result = subprocess.run(
            [
                "dbus-send", "--session", "--print-reply",
                "--dest=org.freedesktop.DBus", "/org/freedesktop/DBus",
                "org.freedesktop.DBus.NameHasOwner", "string:org.freedesktop.secrets",
            ],
            env=env, capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0 and "boolean true" in result.stdout:
            return
        time.sleep(0.1)
    raise RuntimeError("private Secret Service did not become ready")


def run_checks(binary, env, directory):
    cert = directory / "router.pem"
    key = directory / "router.key"
    subprocess.run(
        [
            "openssl", "req", "-newkey", "rsa:2048", "-nodes", "-x509",
            "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
            "-addext", "basicConstraints=critical,CA:FALSE", "-days", "1",
            "-keyout", str(key), "-out", str(cert),
        ],
        env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    help_text = subprocess.check_output([binary, "--help"], env=env, text=True)
    # Compatible with the separate TLS verification change when it is merged.
    tls_options = ["--ca-cert", str(cert)] if "--ca-cert" in help_text else []
    assert "--keyring" in help_text, "build with --features keyring"

    first = " " + secrets.token_hex(16) + " "
    replacement = secrets.token_hex(16)
    checks = 0

    with http.server.HTTPServer(("127.0.0.1", 0), Router) as server:
        server.calls = []
        server.hashes = []
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"https://127.0.0.1:{server.server_port}"

        def check(
            *options, password=None, success=False, error=None, expected_hash=None,
            target=url, model="g5ts", override_env=None, router=False,
        ):
            nonlocal checks
            before = len(server.calls)
            before_hash = len(server.hashes)
            result = subprocess.run(
                [binary, "--model", model, "--url", target,
                 *(tls_options if router else []), *options],
                input="" if password is None else password + "\n",
                env=env if override_env is None else override_env,
                capture_output=True, text=True, timeout=15,
            )
            for secret in (first.strip(), replacement):
                assert secret not in result.stdout + result.stderr
            assert (result.returncode == 0) == success, result.stderr
            if success:
                assert result.stdout.strip() == "ok", result.stdout
            else:
                assert not result.stdout
            if error:
                assert error in result.stderr, result.stderr
            if expected_hash is None:
                assert len(server.calls) == before, "unexpected router access"
            else:
                assert server.calls[before:] == ["web_login_info", "web_login"]
                assert server.hashes[before_hash:] == [password_hash(expected_hash)]
            checks += 1

        try:
            check("--keyring", "status", error="no stored password", router=True)
            check("--password-stdin", "keyring-store", password=first, success=True)
            check("--keyring", "status", expected_hash=first, router=True, target=url + "/")
            check("--keyring", "status", target=url + "/other",
                  error="no stored password", router=True)
            check("--keyring", "status", target=url, model="mf289f",
                  error="no stored password")
            check("--keyring", "keyring-store", error="requires a new password")
            check("--password-stdin", "keyring-delete", error="does not take a password option")
            check("--password-stdin", "keyring-store", password="", error="empty or invalid password")
            check("--keyring", "status", expected_hash=first, router=True)
            check("--password-env", "ZTE_TEST_SECRET", "keyring-store", success=True,
                  override_env=dict(env, ZTE_TEST_SECRET=replacement))
            check("--keyring", "status", expected_hash=replacement, router=True)
            check("keyring-delete", success=True)
            check("--keyring", "status", error="no stored password", router=True)
            check("--keyring", "status", error="no system credential store available",
                  override_env=dict(env, DBUS_SESSION_BUS_ADDRESS="unix:path=" + str(directory / "missing.sock")),
                  router=True)
        finally:
            server.shutdown()
            thread.join()
    print(f"{checks} isolated keyring integration checks passed")


def main():
    binary = str(Path(sys.argv[1]).resolve())
    with tempfile.TemporaryDirectory(prefix="zte-keyring-test-") as tmp:
        directory = Path(tmp)
        for subdir in ("home", "run", "data", "config", "cache", "control"):
            (directory / subdir).mkdir(mode=0o700)
        env = {
            "PATH": os.defpath,
            "HOME": str(directory / "home"),
            "XDG_RUNTIME_DIR": str(directory / "run"),
            "XDG_DATA_HOME": str(directory / "data"),
            "XDG_CONFIG_HOME": str(directory / "config"),
            "XDG_CACHE_HOME": str(directory / "cache"),
            "NO_PROXY": "*",
        }
        bus = subprocess.Popen(
            ["dbus-daemon", "--session", "--nofork", "--print-address=1"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        daemon = None
        try:
            env["DBUS_SESSION_BUS_ADDRESS"] = bus.stdout.readline().strip()
            assert env["DBUS_SESSION_BUS_ADDRESS"].startswith("unix:")
            daemon = subprocess.Popen(
                [
                    "gnome-keyring-daemon", "--foreground", "--components=secrets", "--unlock",
                    "--control-directory", str(directory / "control"),
                ],
                env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            daemon.stdin.write(secrets.token_hex(24).encode())
            daemon.stdin.close()
            wait_for_service(env, daemon)
            run_checks(binary, env, directory)
        finally:
            if daemon is not None:
                stop(daemon)
            stop(bus)


if __name__ == "__main__":
    main()
