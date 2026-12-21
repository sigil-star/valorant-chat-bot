"""Local Riot Client Config + XMPP MITM proxy (Deceive-style).

How it works:
1. Starts a local HTTP server on 127.0.0.1:<config_port> that proxies
   https://clientconfig.rpg.riotgames.com and rewrites:
     - chat.host -> 127.0.0.1
     - chat.port -> <xmpp_port>
     - chat.affinities -> all mapped to 127.0.0.1
     - chat.allow_bad_cert.enabled -> true
2. Starts a local TLS server on 127.0.0.1:<xmpp_port> with a self-signed cert.
   When Riot Client connects, we forward the XMPP stream to Riot's real XMPP
   server while sniffing MUC joins (<presence to="...ares-coregame...">).
3. Because Riot Client authenticates and joins All/Team MUCs using its own
   valid tokens, we can inject <message id="..." to="<muc>" type="groupchat">
   stanzas directly onto the live upstream XMPP socket — no mucToken needed,
   no standing still, and full control over message `id` for in-place edits.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from xml.sax.saxutils import escape as xml_escape, unescape as xml_unescape

from aiohttp import ClientSession, TCPConnector, web
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import pkcs12
import urllib3

CLIENT_CONFIG_UPSTREAM = "https://clientconfig.rpg.riotgames.com"
LOCAL_TLS_DOMAIN = "deceive-localhost.molenzwiebel.xyz"
LOCAL_TLS_PFX_URL = "https://mln.cx/deceive/localhost.pfx"


def local_domain_resolves() -> bool:
    """Riot reaches the proxy through LOCAL_TLS_DOMAIN, which must resolve to this PC.

    Some routers and DNS filters drop answers that point at 127.0.0.1; a hosts-file
    entry fixes that.
    """
    try:
        infos = socket.getaddrinfo(LOCAL_TLS_DOMAIN, None, socket.AF_INET)
    except OSError:
        return False
    return any(i[4][0].startswith("127.") for i in infos)
RIOT_CLIENT_PATHS = [
    Path(r"C:\Riot Games\Riot Client\RiotClientServices.exe"),
    Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    / "Riot Games"
    / "Riot Client"
    / "RiotClientServices.exe",
]

_PRESENCE_TO_RE = re.compile(
    r"""<presence[^>]*\bto=['"]([^'"]+)['"]""", re.IGNORECASE
)
_STREAM_TO_RE = re.compile(
    r"""<stream:stream[^>]*\bto=['"]([^'"]+)['"]""", re.IGNORECASE
)
_MESSAGE_RE = re.compile(
    r"""<message\b([^>]*)>.*?<body[^>]*>(.*?)</body>.*?</message>""",
    re.IGNORECASE | re.DOTALL,
)
_ATTR_RE = re.compile(r"""(\w+)\s*=\s*['"]([^'"]*)['"]""")


def find_riot_client_exe() -> Path | None:
    # Riot records its real install path here, so installs on other drives work.
    installs = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Riot Games" / "RiotClientInstalls.json"
    candidates = list(RIOT_CLIENT_PATHS)
    try:
        data = json.loads(installs.read_text(encoding="utf-8"))
        candidates[:0] = [Path(data[k]) for k in ("rc_live", "rc_default") if isinstance(data.get(k), str)]
    except (OSError, ValueError, AttributeError):
        pass
    for p in candidates:
        if p.is_file():
            return p
    return None


def _ensure_public_localhost_cert(cache_dir: Path) -> tuple[Path, Path]:
    """Download/cache the publicly-trusted Let's Encrypt cert for LOCAL_TLS_DOMAIN.

    Modern Riot Client builds ignore chat.allow_bad_cert.enabled and
    chat.use_tls.enabled, so the local XMPP proxy must present a valid public
    certificate chain for the hostname written into chat.host / chat.affinities.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    cert_path = cache_dir / "chat_cert.pem"
    key_path = cache_dir / "chat_key.pem"

    need_download = not (cert_path.is_file() and key_path.is_file())
    if not need_download:
        try:
            cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
            days_left = (
                cert.not_valid_after_utc - datetime.datetime.now(datetime.timezone.utc)
            ).days
            if days_left < 15:
                need_download = True
        except Exception:
            need_download = True

    if need_download:
        http = urllib3.PoolManager()
        blocked = (
            "couldn't download the chat certificate from mln.cx; "
            "a firewall, DNS filter or antivirus may be blocking it"
        )
        try:
            resp = http.request("GET", LOCAL_TLS_PFX_URL, timeout=15.0, retries=2)
        except urllib3.exceptions.HTTPError as exc:
            raise RuntimeError(f"{blocked} ({type(exc).__name__})") from exc
        if resp.status != 200:
            raise RuntimeError(f"{blocked} (HTTP {resp.status})")
        key, cert, chain = pkcs12.load_key_and_certificates(resp.data, None)
        if key is None or cert is None:
            raise RuntimeError("Invalid PFX certificate bundle")
        key_path.write_bytes(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        pem_chunks = [cert.public_bytes(serialization.Encoding.PEM)]
        for ca in chain or []:
            pem_chunks.append(ca.public_bytes(serialization.Encoding.PEM))
        cert_path.write_bytes(b"".join(pem_chunks))

    return cert_path, key_path


@dataclass
class ProxyState:
    config_port: int = 0
    xmpp_port: int = 0
    upstream_host: str = ""
    upstream_port: int = 5223
    affinities: dict[str, str] = field(default_factory=dict)
    affinity_domains: dict[str, str] = field(default_factory=dict)
    xmpp_connected: bool = False
    config_served_at: float = 0.0  # last time Riot fetched its config through us
    dns_ok: bool = True
    chat_error: str = ""  # why Riot's chat couldn't get through, if it didn't
    all_muc: str = ""
    team_muc: str = ""
    party_muc: str = ""
    last_sent_id: str = ""


class RiotXmppProxy:
    """Runs both the client-config HTTP proxy and the TLS XMPP MITM proxy."""

    def __init__(
        self,
        on_log: Callable[[str], None] | None = None,
        on_state: Callable[[ProxyState], None] | None = None,
    ) -> None:
        self._on_log = on_log or (lambda _msg: None)
        self._on_state = on_state or (lambda _st: None)
        self.state = ProxyState()

        self._runner: Optional[web.AppRunner] = None
        self._http_client: Optional[ClientSession] = None
        self._xmpp_server: Optional[asyncio.AbstractServer] = None
        self._upstream_writer: Optional[asyncio.StreamWriter] = None
        self._write_lock = asyncio.Lock()
        self._tmpdir: Optional[tempfile.TemporaryDirectory[str]] = None
        self._events: list[dict[str, object]] = []
        self._event_seq: int = 0
        self._injected_ids: set[str] = set()

    def _log(self, msg: str) -> None:
        self._on_log(msg)

    def _notify(self) -> None:
        self._write_status_file()
        self._on_state(self.state)

    def _write_status_file(self) -> None:
        try:
            logs = Path("logs")
            logs.mkdir(parents=True, exist_ok=True)
            payload = {
                "config_port": self.state.config_port,
                "xmpp_port": self.state.xmpp_port,
                "control_url": f"http://127.0.0.1:{self.state.config_port}"
                if self.state.config_port
                else "",
                "xmpp_connected": self.state.xmpp_connected,
                "config_served_at": self.state.config_served_at,
                "dns_ok": self.state.dns_ok,
                "chat_error": self.state.chat_error,
                "all_muc": self.state.all_muc,
                "team_muc": self.state.team_muc,
                "party_muc": self.state.party_muc,
                "last_sent_id": self.state.last_sent_id,
            }
            (logs / "proxy-status.json").write_text(
                json.dumps(payload, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

    async def _handle_bot_status(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "config_port": self.state.config_port,
                "xmpp_port": self.state.xmpp_port,
                "xmpp_connected": self.state.xmpp_connected,
                "all_muc": self.state.all_muc,
                "team_muc": self.state.team_muc,
                "party_muc": self.state.party_muc,
                "last_sent_id": self.state.last_sent_id,
            }
        )

    async def _handle_bot_events(self, request: web.Request) -> web.Response:
        try:
            since = int(request.query.get("since", "0"))
        except ValueError:
            since = 0
        items = [e for e in self._events if int(e["seq"]) > since]  # type: ignore[arg-type]
        return web.json_response({"events": items, "latest": self._event_seq})

    async def _handle_bot_send(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

        text = str(body.get("text") or "")
        if not text:
            return web.json_response({"ok": False, "error": "empty text"}, status=400)

        channel = str(body.get("channel") or "all").lower()
        muc = str(body.get("muc") or "")
        if not muc:
            if channel == "team":
                muc = self.state.team_muc
            elif channel == "party":
                muc = self.state.party_muc
            else:
                muc = self.state.all_muc

        msg_id = body.get("msg_id")
        try:
            mid = await self.send_groupchat(
                muc, text, msg_id=str(msg_id) if msg_id else None
            )
            return web.json_response({"ok": True, "id": mid, "muc": muc})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=500)

    async def start(self) -> ProxyState:
        cert_path, key_path = _ensure_public_localhost_cert(Path("logs"))

        self._server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._server_ssl.minimum_version = ssl.TLSVersion.TLSv1_2
        self._server_ssl.load_cert_chain(str(cert_path), str(key_path))

        self._xmpp_server = await asyncio.start_server(
            self._handle_xmpp_client,
            host="127.0.0.1",
            port=0,
        )
        self.state.xmpp_port = self._xmpp_server.sockets[0].getsockname()[1]

        self._http_client = ClientSession(
            connector=TCPConnector(ssl=True),
            auto_decompress=True,
        )
        app = web.Application()
        app.router.add_get("/_bot/status", self._handle_bot_status)
        app.router.add_get("/_bot/events", self._handle_bot_events)
        app.router.add_post("/_bot/send", self._handle_bot_send)
        app.router.add_route("*", "/{path_info:.*}", self._handle_config_http)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.state.config_port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

        self.state.dns_ok = await asyncio.to_thread(local_domain_resolves)
        if not self.state.dns_ok:
            self._log(f"{LOCAL_TLS_DOMAIN} doesn't resolve to this PC; Riot chat can't reach the proxy")
        self._notify()
        self._log(
            f"Proxy ready: config=http://127.0.0.1:{self.state.config_port}  "
            f"xmpp=127.0.0.1:{self.state.xmpp_port}"
        )
        self._notify()
        return self.state

    async def stop(self) -> None:
        if self._xmpp_server is not None:
            self._xmpp_server.close()
            await self._xmpp_server.wait_closed()
            self._xmpp_server = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._http_client is not None:
            await self._http_client.close()
            self._http_client = None
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None

    async def _handle_config_http(self, request: web.Request) -> web.StreamResponse:
        assert self._http_client is not None
        qs = f"?{request.query_string}" if request.query_string else ""
        url = f"{CLIENT_CONFIG_UPSTREAM}{request.path}{qs}"
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in ("host", "accept-encoding", "content-length")
        }
        headers["Accept-Encoding"] = "identity"
        body = await request.read()

        try:
            async with self._http_client.request(
                request.method,
                url,
                headers=headers,
                data=body if body else None,
                allow_redirects=False,
            ) as resp:
                raw = await resp.read()
                ctype = resp.headers.get("Content-Type", "")
                if resp.status == 200 and (
                    "json" in ctype.lower() or raw.lstrip().startswith(b"{")
                ):
                    try:
                        data = json.loads(raw.decode("utf-8"))
                        if isinstance(data, dict) and (
                            "chat.host" in data or "chat.affinities" in data
                        ):
                            data = self._rewrite_client_config(data)
                            self.state.config_served_at = time.time()
                            self.state.dns_ok = await asyncio.to_thread(local_domain_resolves)
                            self._notify()
                            raw = json.dumps(data).encode("utf-8")
                    except Exception as exc:
                        self._log(f"config rewrite skipped: {exc}")

                out_headers = {
                    k: v
                    for k, v in resp.headers.items()
                    if k.lower()
                    not in (
                        "content-encoding",
                        "content-length",
                        "transfer-encoding",
                        "connection",
                    )
                }
                return web.Response(
                    status=resp.status,
                    body=raw,
                    headers=out_headers,
                )
        except Exception as exc:
            self._log(f"config proxy error ({request.path}): {exc}")
            return web.Response(status=502, text=str(exc))

    def _rewrite_client_config(self, data: dict) -> dict:
        if "chat.host" in data and isinstance(data["chat.host"], str):
            self.state.upstream_host = data["chat.host"]
            data["chat.host"] = LOCAL_TLS_DOMAIN

        if "chat.port" in data:
            try:
                self.state.upstream_port = int(data["chat.port"])
            except Exception:
                self.state.upstream_port = 5223
            data["chat.port"] = self.state.xmpp_port

        if isinstance(data.get("chat.affinities"), dict):
            for k, v in data["chat.affinities"].items():
                if isinstance(v, str):
                    self.state.affinities[k] = v
            data["chat.affinities"] = {
                k: LOCAL_TLS_DOMAIN for k in data["chat.affinities"]
            }

        if isinstance(data.get("chat.affinity_domains"), dict):
            for k, v in data["chat.affinity_domains"].items():
                if isinstance(v, str):
                    self.state.affinity_domains[k] = v

        data["chat.allow_bad_cert.enabled"] = True

        self._log(
            f"Rewrote clientconfig → chat.host={LOCAL_TLS_DOMAIN}:{self.state.xmpp_port} "
            f"(upstream={self.state.upstream_host or 'from-affinities'}, "
            f"affinities={len(self.state.affinities)})"
        )
        self._notify()
        return data

    def _pick_upstream_host(self, first_chunk: str) -> str:
        # Match <stream:stream to="br1.pvp.net"> against affinity_domains if possible.
        m = _STREAM_TO_RE.search(first_chunk)
        if m:
            domain = m.group(1).split(".")[0].lower()
            for aff, dom in self.state.affinity_domains.items():
                if dom.lower() == domain and aff in self.state.affinities:
                    return self.state.affinities[aff]
            for aff, host in self.state.affinities.items():
                if domain in aff.lower() or domain in host.lower():
                    return host
        if self.state.upstream_host:
            return self.state.upstream_host
        if self.state.affinities:
            return next(iter(self.state.affinities.values()))
        return "na2.chat.si.riotgames.com"

    async def _handle_xmpp_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        self._log("Riot Client TCP connected to local XMPP proxy; upgrading to TLS…")
        try:
            await client_writer.start_tls(self._server_ssl)
        except Exception as exc:
            self._log(f"Local TLS handshake failed: {exc!r}")
            self.state.chat_error = "local TLS handshake failed"
            self._notify()
            client_writer.close()
            return

        first = await client_reader.read(8192)
        if not first:
            self._log("Client closed right after TLS handshake (no data)")
            client_writer.close()
            return

        first_text = first.decode("utf-8", errors="ignore")
        self._log(f"Client XML start: {first_text[:140]!r}")
        host = self._pick_upstream_host(first_text)
        port = self.state.upstream_port or 5223
        self._log(f"Opening upstream XMPP TLS → {host}:{port}")

        up_ssl = ssl.create_default_context()
        try:
            up_reader, up_writer = await asyncio.open_connection(
                host, port, ssl=up_ssl, server_hostname=host
            )
        except Exception as exc:
            self._log(f"Upstream XMPP connect failed: {exc}")
            self.state.chat_error = f"couldn't reach Riot chat ({host})"
            self._notify()
            client_writer.close()
            return

        self._upstream_writer = up_writer
        self.state.xmpp_connected = True
        self.state.chat_error = ""
        self._notify()

        up_writer.write(first)
        await up_writer.drain()
        self._inspect_outgoing(first_text)

        async def c2s() -> None:
            try:
                while True:
                    chunk = await client_reader.read(16384)
                    if not chunk:
                        break
                    self._inspect_outgoing(chunk.decode("utf-8", errors="ignore"))
                    async with self._write_lock:
                        up_writer.write(chunk)
                        await up_writer.drain()
            except Exception:
                pass

        async def s2c() -> None:
            try:
                while True:
                    chunk = await up_reader.read(16384)
                    if not chunk:
                        break
                    self._inspect_incoming(chunk.decode("utf-8", errors="ignore"))
                    client_writer.write(chunk)
                    await client_writer.drain()
            except Exception:
                pass

        done, pending = await asyncio.wait(
            [asyncio.create_task(c2s()), asyncio.create_task(s2c())],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()

        if self._upstream_writer is up_writer:
            self._upstream_writer = None
            self.state.xmpp_connected = False
            self._notify()
        up_writer.close()
        client_writer.close()
        self._log("XMPP tunnel closed.")

    def _inspect_outgoing(self, text: str) -> None:
        changed = False
        for m in _PRESENCE_TO_RE.finditer(text):
            to_jid = m.group(1).split("/", 1)[0]
            low = to_jid.lower()
            # Ignore federated relay JIDs like ...@ares-coregame.na1.pvp.net.br1.pvp.net
            if low.count(".pvp.net") > 1:
                continue
            if "ares-coregame" in low or "ares-pregame" in low:
                if "-all@" in low:
                    if self.state.all_muc != to_jid:
                        self.state.all_muc = to_jid
                        self._log(f"Detected All MUC: {to_jid}")
                        changed = True
                else:
                    if self.state.team_muc != to_jid:
                        self.state.team_muc = to_jid
                        self._log(f"Detected Team MUC: {to_jid}")
                        changed = True
            elif "ares-parties" in low:
                if self.state.party_muc != to_jid:
                    self.state.party_muc = to_jid
                    self._log(f"Detected Party MUC: {to_jid}")
                    changed = True
        if changed:
            self._notify()
        self._capture_messages(text, is_self=True)

    def _inspect_incoming(self, text: str) -> None:
        self._capture_messages(text, is_self=False)

    def _capture_messages(self, text: str, *, is_self: bool) -> None:
        for m in _MESSAGE_RE.finditer(text):
            attrs = dict(_ATTR_RE.findall(m.group(1)))
            if attrs.get("type", "").lower() != "groupchat":
                continue
            mid = attrs.get("id", "")
            if mid and mid in self._injected_ids:
                continue
            body = xml_unescape(m.group(2)).strip()
            if not body:
                continue
            raw_addr = attrs.get("to", "") if is_self else attrs.get("from", "")
            muc = raw_addr.split("/", 1)[0]
            if muc.lower().count(".pvp.net") > 1:
                muc = muc[: muc.lower().index(".pvp.net") + len(".pvp.net")]
            puuid = ""
            if "/" in raw_addr:
                nick = raw_addr.split("/", 1)[1]
                puuid = nick.split("@", 1)[0]
            self._event_seq += 1
            self._events.append(
                {
                    "seq": self._event_seq,
                    "id": mid,
                    "cid": muc,
                    "puuid": puuid,
                    "body": body,
                    "is_self": is_self,
                    "type": "groupchat",
                }
            )
            if len(self._events) > 500:
                self._events = self._events[-250:]

    async def send_groupchat(
        self,
        muc_jid: str,
        body: str,
        *,
        msg_id: str | None = None,
    ) -> str:
        if not self._upstream_writer or self._upstream_writer.is_closing():
            raise RuntimeError("XMPP tunnel is not connected yet")
        if not muc_jid:
            raise RuntimeError("MUC room not detected yet (load into a match)")
        mid = msg_id or f"valbot-{uuid.uuid4().hex[:12]}"
        self._injected_ids.add(mid)
        if len(self._injected_ids) > 2000:
            self._injected_ids = set(list(self._injected_ids)[-1000:])
        stanza = (
            f'<message id="{xml_escape(mid)}" '
            f'to="{xml_escape(muc_jid)}" '
            f'type="groupchat">'
            f"<body>{xml_escape(body)}</body>"
            f"</message>"
        )
        async with self._write_lock:
            self._upstream_writer.write(stanza.encode("utf-8"))
            await self._upstream_writer.drain()
        self.state.last_sent_id = mid
        self._log(f"Injected [{mid}] → {muc_jid.split('@')[0]}: {body}")
        self._notify()
        return mid


def _process_alive(pid: int, image_hint: str = "") -> bool:
    quiet = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    out = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
        capture_output=True, text=True, creationflags=quiet, check=False,
    ).stdout
    return f'"{pid}"' in out and image_hint.lower() in out.lower()


def riot_client_running() -> bool:
    quiet = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq RiotClientServices.exe", "/NH"],
        capture_output=True, text=True, creationflags=quiet, check=False,
    ).stdout
    return "RiotClientServices" in out


def replace_previous_proxy(pid_file: Path) -> None:
    """Stop the proxy from an earlier launch; one left running would keep
    rewriting proxy-status.json with its own, no longer used, ports."""
    try:
        old = int(pid_file.read_text().strip())
    except (OSError, ValueError):
        old = 0
    me = os.getpid()
    if old and old != me:
        exe = Path(sys.executable).name  # same program as us: banner-bot*.exe or python
        if _process_alive(old, exe.split("-")[0].split(".")[0]):
            subprocess.run(
                ["taskkill", "/PID", str(old), "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(me))


def launch_valorant_with_proxy(config_port: int) -> subprocess.Popen[bytes]:
    exe = find_riot_client_exe()
    if exe is None:
        raise FileNotFoundError(
            "couldn't find the Riot Client; open it yourself once so Riot records where it's installed"
        )
    # Close any running Valorant / Riot Client (e.g. opened on Windows start-up)
    # so it restarts with our --client-config-url and the game's chat goes
    # through the proxy.
    # CREATE_NO_WINDOW: when started from pythonw (the desktop app) every
    # console child would otherwise flash its own window.
    quiet = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    killed = subprocess.run(
        ["taskkill", "/F", "/IM", "VALORANT-Win64-Shipping.exe", "/IM", "VALORANT.exe",
         "/IM", "RiotClientServices.exe", "/IM", "RiotClientUx.exe",
         "/IM", "RiotClientUxRender.exe", "/IM", "Riot Client.exe"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        creationflags=quiet,
    )
    if killed.returncode == 0:  # something was running: wait for it to really exit
        for _ in range(40):
            alive = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq RiotClientServices.exe", "/NH"],
                capture_output=True, text=True, creationflags=quiet,
            ).stdout
            if "RiotClientServices" not in alive:
                break
            time.sleep(0.25)
        time.sleep(1.5)  # let Riot release its lockfile and ports
    args = [
        str(exe),
        f"--client-config-url=http://127.0.0.1:{config_port}",
        "--launch-product=valorant",
        "--launch-patchline=live",
    ]
    io = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Break away from our job object so Riot survives the bot / app exiting.
    flags = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    try:
        return subprocess.Popen(args, creationflags=flags, **io)
    except OSError:  # job forbids breakaway
        return subprocess.Popen(args, **io)
