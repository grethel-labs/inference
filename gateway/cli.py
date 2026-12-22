"""`gateway [OPERATION]`: the server, and the actions an orchestrator runs beside it.

run              (default) the API and the management page on port 9445 with TLS, and
                 Ollama's server on loopback
connection       the client's connection data as JSON: url, ca_pem, models (all classes)
sign-in B        start signing in subscription backend B (codex, gemini, ollama): prints
                 the address and code to give its owner, and returns; the sign-in
                 finishes in the server while the owner completes it in a browser
sign-in-code gemini CODE   finish Google's sign-in with the code the browser showed
sign-in-status   per subscription backend: signed in or not, and the account
sign-out B       sign backend B out; its stored sign-in is deleted
client-key-add [--scope S] [--alias A] [--expires TIME | --for MINUTES] [--tokens N] NAME
                 make a key of its own for the client NAME (small letters, digits, '-')
                 and print it, alone, on the first line; it is not shown again. The
                 server keeps only its hash
client-key-revoke NAME
                 switch that client's key off, at once and without a restart; no other
                 key is touched. A name without a key is no error
client-keys      the clients that have a key: name, scope, creation time; never a key
emergency-status      the emergency path: grants, approved providers, whether it is in use
emergency-provider P  approve provider P (subscription or cloud connection) for emergencies
emergency-provider-remove P   take that back
emergency-grant --alias A --to MODEL [--to MODEL] [--redact] [--ask-first] [--beyond-scope]
                [--limit NAME=NUMBER] NAME
                      while the engine is down, shareable requests of client NAME for the
                      local model or alias A may be answered by these models, in this order
emergency-revoke NAME     remove every grant of client NAME
emergency-approve --alias A NAME   for a grant that asks first: yes, for this outage
emergency-on, emergency-off    the one switch for every grant
status           everything the management API's status says
health           the server answers (exit code 1 if not)
build-tools      (image build only) download, check and unpack the pinned tools

The actions talk to the running server's management API with the admin password (the
same environment as the server), trusting only the authority in the state volume.
Every command prints one JSON object, except client-key-add, which prints the key on one
line and nothing else (a failure prints the object). Invalid configuration or arguments:
exit code 2. Failure: 1.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from gateway import settings as config
from gateway import tools
from gateway.clients import NAME as CLIENT_NAME
from gateway.clients import STAMP
from gateway.common import GatewayError, log
from gateway.server import Gateway, run_in_thread, serve, serve_public
from gateway.subscription import Ollama
from inference import certs
from inference.config import Invalid

RENEW_CHECK_SECONDS = 12 * 3600
MAX_MINUTES = 10 * 366 * 24 * 60


class Client:
    """The running server, seen from an action: first on this container's loopback
    (`podman exec`), then under the service's name in the application's network (a
    one-off container beside it). Never through a proxy.
    """

    def __init__(self, s: config.Settings) -> None:
        self.s = s
        context = ssl.create_default_context(cafile=str(s.tls / "ca.crt"))
        # The authority is this installation's own and signs nothing but this server.
        context.check_hostname = False
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
        )
        given = os.environ.get("GATEWAY_CONTROL_HOST", "")
        self.hosts = [given] if given else ["127.0.0.1", "gateway"]

    def call(self, path: str, body: Any = None, timeout: float = 600, method: str | None = None) -> Any:
        failure: Exception | None = None
        for host in self.hosts:
            request = urllib.request.Request(  # noqa: S310 - always https
                f"https://{host}:{self.s.port}{path}",
                data=json.dumps(body).encode() if body is not None else None,
                headers={"authorization": f"Bearer {self.s.admin_password}", "content-type": "application/json"},
                method=method,
            )
            try:
                with self.opener.open(request, timeout=timeout) as answer:
                    return json.loads(answer.read())
            except urllib.error.HTTPError as exc:
                try:
                    reason = json.loads(exc.read()).get("error", {}).get("message", "")
                except (ValueError, AttributeError):
                    reason = ""
                raise RuntimeError(reason or f"the gateway answered {exc.code}") from None
            except (OSError, ssl.SSLError) as exc:
                failure = exc
        raise RuntimeError(f"the gateway's server does not answer ({failure}); is the service running?")


NO_MODEL_YET = ("no model yet: the engine has none loaded or reachable, no subscription is signed in and no "
                "cloud connection is added. Sign in (actions \"Sign in: …\") or add a connection on the "
                "management page, then try again.")


def connection(s: config.Settings, client: Client) -> dict[str, Any]:
    """What the ai-model contract of OpsTend asks for, with the models of every class.
    Address and authority are given even while there is no model at all (an engine that
    still starts or downloads): the list is then empty and `note` says what to do.
    """
    models = client.call("/admin/v1/models?scope=cloud", timeout=120).get("models", [])
    url = f"https://{s.names[0]}:{s.port}/v1"
    if ":" in s.names[0]:
        url = f"https://[{s.names[0]}]:{s.port}/v1"
    found: dict[str, Any] = {
        "api": "openai",
        "url": url,
        "ca_pem": (s.tls / "ca.crt").read_text(),
        "models": [{"id": m["id"], "class": m["class"], "context_tokens": m.get("context_tokens"), "tools": m["tools"],
                    "default": bool(m.get("default")), **({"alias": True, "resolves_to": m["resolves_to"]}
                                                           if m.get("alias") else {})}
                   for m in models if m.get("visible", True)],
    }
    if not models:
        found["note"] = NO_MODEL_YET
    return found


def emergency(args: argparse.Namespace, client: Client) -> Any:
    """The emergency path's operations, on the running server."""
    operation, name = args.operation.removeprefix("emergency-"), args.backend or ""
    if args.code or (operation in ("status", "on", "off")) == bool(name):
        raise Invalid(f"{args.operation}: " + ("takes no argument" if operation in ("status", "on", "off")
                                              else "needs one name"))  # fmt: skip
    if operation == "status":
        return client.call("/admin/v1/emergency")
    if operation in ("on", "off"):
        return client.call("/admin/v1/emergency", {"enabled": operation == "on"})
    if not CLIENT_NAME.fullmatch(name):
        raise Invalid(f"{args.operation}: a name is 1 to 63 small letters, digits or '-', not starting with '-'")
    if operation.startswith("provider"):
        return client.call("/admin/v1/emergency/providers", {"name": name, "approved": operation == "provider"})
    if operation == "revoke":
        return client.call(f"/admin/v1/emergency/grants/{name}", method="DELETE")
    if not args.alias:
        raise Invalid(f"{args.operation} needs --alias, e.g. --alias local:high")
    if operation == "approve":
        return client.call("/admin/v1/emergency/approve", {"client": name, "alias": args.alias})
    limits = {}
    for given in args.limit or []:
        key, _, value = given.partition("=")
        if not value.isdigit():
            raise Invalid("--limit is NAME=NUMBER")
        limits[key] = int(value)
    return client.call("/admin/v1/emergency/grants", {
        "client": name, "alias": args.alias, "chain": args.to or [], "secrets": "redact" if args.redact else "refuse",
        "ask_first": args.ask_first, "beyond_scope": args.beyond_scope, "limits": limits})


class Supervisor:
    def __init__(self, s: config.Settings) -> None:
        self.s = s
        self.stopping = threading.Event()

    def prepare(self) -> certs.Store:
        os.umask(0o077)  # sign-ins, keys and certificates: readable by this user only
        for folder in (self.s.state, self.s.tools, self.s.tls):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        store = certs.Store(self.s.tls)
        changed = certs.ensure(store, self._names())
        if changed:
            log(f"gateway: made {', '.join(changed)} for {', '.join(self.s.names)}")
        return store

    def _names(self) -> list[str]:
        return list(dict.fromkeys([*self.s.names, "localhost", "127.0.0.1"]))

    def run(self) -> int:
        store = self.prepare()
        gateway = Gateway(self.s)
        for backend in gateway.backends.values():
            backend.prepare()
        ollama = gateway.backends.get("ollama")
        if isinstance(ollama, Ollama) and ollama.installed():
            try:
                ollama.start()
            except GatewayError as exc:
                log(f"gateway: {exc.message}")
        server = serve(gateway, str(store.cert), str(store.key))
        public = serve_public(gateway, str(store.cert), str(store.key)) if self.s.public_port else None
        gateway.emergency.start()
        gateway.start_catalog_refresh()
        signal.signal(signal.SIGTERM, lambda *_: self.stopping.set())
        signal.signal(signal.SIGINT, lambda *_: self.stopping.set())
        run_in_thread(server)
        if public:
            run_in_thread(public)
            log(f"gateway: public port {self.s.host}:{self.s.public_port} (TLS): person keys, local models only")
        state = {b.name: ("installed" if b.installed() else "missing") for b in gateway.backends.values()}
        log(f"gateway: listening on {self.s.host}:{self.s.port} (TLS); backends: {state}")
        last = time.monotonic()
        while not self.stopping.wait(30):
            if time.monotonic() - last > RENEW_CHECK_SECONDS:
                last = time.monotonic()
                if certs.ensure(store, self._names()):
                    log("gateway: certificate renewed; restarting to use it")
                    break
        server.shutdown()
        if public:
            public.shutdown()
        gateway.stop()
        log("gateway: stopped")
        return 0


OPERATIONS = ("run", "connection", "sign-in", "sign-in-code", "sign-in-status", "sign-out", "client-key-add",
              "client-key-revoke", "client-keys", "status", "health", "build-tools", "emergency-status",
              "emergency-provider", "emergency-provider-remove", "emergency-grant", "emergency-revoke",
              "emergency-approve", "emergency-on", "emergency-off")


def wanted_key(args: argparse.Namespace) -> dict[str, Any]:
    """What `client-key-add` asks the management API for."""
    wanted: dict[str, Any] = {"name": args.backend}
    if args.scope:
        wanted["scope"] = args.scope
    for name in ("alias", "expires", "tokens"):
        if getattr(args, name) is not None:
            wanted[name] = getattr(args, name)
    if args.minutes is not None:
        if not 1 <= args.minutes <= MAX_MINUTES:
            raise Invalid(f"--for takes 1 to {MAX_MINUTES} minutes")
        wanted["expires"] = time.strftime(STAMP, time.gmtime(time.time() + args.minutes * 60))
    return wanted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gateway", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)  # fmt: skip
    parser.add_argument("operation", nargs="?", default="run",
                        choices=OPERATIONS)
    parser.add_argument("backend", nargs="?", metavar="backend|name",
                        help="sign-in, sign-in-code, sign-out: codex, gemini or ollama; client-key-add and "
                             "client-key-revoke: the client's name")  # fmt: skip
    parser.add_argument("code", nargs="?", help="sign-in-code: the code (or address) the browser showed")
    parser.add_argument("--scope",
                        help="client-key-add: the farthest class of models the key may use (default: GATEWAY_KEY_SCOPE)")
    parser.add_argument("--alias", help="emergency-grant, emergency-approve: the local model or alias, e.g. local:high; "
                                        "client-key-add: the one model or alias the key may use")
    ending = parser.add_mutually_exclusive_group()
    ending.add_argument("--expires", help="client-key-add: when the key stops working (RFC 3339, e.g. 2030-01-31T12:00:00Z)")
    ending.add_argument("--for", dest="minutes", type=int, metavar="MINUTES",
                        help="client-key-add: how many minutes the key works")
    parser.add_argument("--tokens", type=int, help="client-key-add: the budget of tokens of the key")
    parser.add_argument("--to", action="append", help="emergency-grant: a provider's model; repeat for a chain")
    parser.add_argument("--redact", action="store_true", help="emergency-grant: remove recognised secrets instead of refusing")
    parser.add_argument("--ask-first", action="store_true", help="emergency-grant: wait for a person at every outage")
    parser.add_argument("--beyond-scope", action="store_true",
                        help="emergency-grant: let the client leave farther than its key's scope")
    parser.add_argument("--limit", action="append", help="emergency-grant: NAME=NUMBER, see docs/gateway.md")
    parser.add_argument("--arch", default=os.uname().machine, help="build-tools: amd64 or arm64")
    parser.add_argument("--opt", default="/opt/gateway", help="build-tools: where the tools go")
    args = parser.parse_intermixed_args(argv)  # also `client-key-add --scope S NAME`: older Pythons need this
    result: dict[str, Any] = {}
    code = 0
    try:
        if args.operation != "client-key-add" and (
                (args.expires, args.minutes, args.tokens) != (None, None, None)
                or (args.alias is not None and args.operation.startswith("client-key"))):  # fmt: skip
            raise Invalid("--expires, --for, --tokens and a client key's --alias are for client-key-add")
        if args.operation == "build-tools":
            result = tools.build(args.arch, Path(args.opt))
        elif args.operation == "run":
            return Supervisor(config.load()).run()
        else:
            s = config.load()
            client = Client(s)
            if args.operation in ("sign-in", "sign-in-code", "sign-out"):
                if args.backend not in config.BACKENDS:
                    raise Invalid(f"{args.operation} needs a backend: {', '.join(config.BACKENDS)}")
                body = {}
                if args.operation == "sign-in-code":
                    if not args.code:
                        raise Invalid("sign-in-code needs the code: gateway sign-in-code gemini CODE")
                    body["code"] = args.code
                step = {"sign-in": "sign-in", "sign-in-code": "code", "sign-out": "sign-out"}[args.operation]
                result = client.call(f"/admin/v1/subscriptions/{args.backend}/{step}", body)
            elif args.operation in ("client-key-add", "client-key-revoke"):
                if not CLIENT_NAME.fullmatch(args.backend or "") or args.code:
                    raise Invalid(f"{args.operation} needs the client's name: 1 to 63 small letters, digits or '-', "
                                  "not starting with '-'")  # fmt: skip
                if args.scope is not None and (args.operation != "client-key-add" or args.scope not in config.SCOPES):
                    raise Invalid(f"--scope is for client-key-add, one of {', '.join(config.SCOPES)}")
                if args.operation == "client-key-revoke":
                    result = client.call(f"/admin/v1/clients/{args.backend}", method="DELETE")
                else:
                    made = client.call("/admin/v1/clients", wanted_key(args))
                    print(made["key"], flush=True)  # the key, alone: it is the first line of what the action prints
                    return 0
            elif args.operation.startswith("emergency-"):
                result = emergency(args, client)
            elif args.operation == "client-keys":
                result = client.call("/admin/v1/clients")
            elif args.operation == "sign-in-status":
                result = client.call("/admin/v1/subscriptions", timeout=180)
            elif args.operation == "status":
                result = client.call("/admin/v1/status", timeout=180)
            elif args.operation == "health":
                result = client.call("/admin/v1/health", timeout=60)
            else:
                result = connection(s, client)
    except Invalid as exc:
        result, code = {"result": "invalid_config", "error": str(exc)}, 2
    except (OSError, RuntimeError, ValueError) as exc:
        result, code = {"result": "failed", "error": str(exc)}, 1
    print(json.dumps(result, sort_keys=True))
    if code:
        print(f"gateway {args.operation}: {result['error']}", file=sys.stderr)
    return code
