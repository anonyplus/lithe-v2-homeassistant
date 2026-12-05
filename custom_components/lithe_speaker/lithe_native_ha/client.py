"""Fingerprint-pinned TLS 1.3 Python client for the speakerd native v1 API."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import stat
import struct
import tempfile
import time
from typing import Any
import urllib.parse

PROOF_FORMAT = "lithe-pair-v1"
SERVICE_TYPE = "_lithe-speaker._tcp.local."
MAX_RESPONSE_BYTES = 65536
MAX_SSE_LINE_BYTES = 8192
MAX_DNS_PACKET = 1472

_DEVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
_PIN_RE = re.compile(r"^[0-9]{8}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9 _.-]{1,32}$")
_CMD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class NativeClientError(Exception):
    """Base error for the native speakerd Python client."""


class IdentityMismatchError(NativeClientError):
    """Peer certificate fingerprint or descriptor device identity mismatch."""


class UnauthorizedError(NativeClientError):
    """Bearer token is missing, expired, or revoked."""


class ProofRejectedError(NativeClientError):
    """Pairing PIN proof was rejected by the server."""


class AdminRequiredError(NativeClientError):
    """Household Admin Mode unlock or valid X-Admin-Token is required."""


class CooldownError(NativeClientError):
    """Pairing endpoint is in brute-force cooldown (HTTP 429)."""

    def __init__(self, message: str, retry_after_seconds: int = 0) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


def _validate_printable_ascii(value: str, label: str, min_len: int, max_len: int) -> str:
    if not isinstance(value, str) or not min_len <= len(value) <= max_len:
        raise ValueError(f"{label} must be {min_len}-{max_len} characters")
    for ch in value:
        code = ord(ch)
        if code < 0x20 or code > 0x7E:
            raise ValueError(f"{label} must contain printable ASCII characters only")
    return value


def _validate_admin_password(password: str) -> str:
    return _validate_printable_ascii(password, "Admin password", 6, 64)


def _validate_bluetooth_pin(pin: str) -> str:
    return _validate_printable_ascii(pin, "Bluetooth PIN", 4, 16)


def _validate_device_name(name: str) -> str:
    if not isinstance(name, str):
        raise ValueError("Speaker name must be a string")
    clean = name.strip()
    _validate_printable_ascii(clean, "Speaker name", 1, 48)
    for bad in ('"', "\\", ";", "$", "`"):
        if bad in clean:
            raise ValueError("Speaker name contains unsupported characters")
    return clean


def normalize_mac(value: str) -> str:
    """Normalize a 6-byte hardware MAC address to lowercase colon-separated hex."""
    compact = re.sub(r"[:-]", "", value).lower()
    if not re.fullmatch(r"[0-9a-f]{12}", compact) or compact in ("000000000000", "ffffffffffff"):
        raise ValueError("Invalid device MAC")
    return ":".join(compact[i : i + 2] for i in range(0, 12, 2))


_PRIVATE_IPV4 = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.0.2.0/16"))


def validate_loopback_url(raw_url: str, *, allow_lan: bool = False) -> tuple[str, int, str]:
    """Validate a literal HTTPS endpoint, with opt-in private IPv4 support."""
    parsed = urllib.parse.urlsplit(raw_url)
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query != ""
        or parsed.fragment != ""
        or parsed.path not in ("", "/")
        or not parsed.hostname
        or parsed.port is None
    ):
        raise ValueError("URL must be https://<ip>:<port> with no path or query")
    addr = ipaddress.ip_address(parsed.hostname)
    if not addr.is_loopback and not (allow_lan and any(addr in net for net in _PRIVATE_IPV4)):
        raise ValueError("Use a loopback IP or explicitly enable a private IPv4 endpoint")
    if not 1 <= parsed.port <= 65535:
        raise ValueError("Port must be between 1 and 65535")
    host_str = f"[{addr}]" if addr.version == 6 else str(addr)
    return str(addr), parsed.port, f"https://{host_str}:{parsed.port}"


def compute_pairing_proof(
    pin: str,
    device_id: str,
    session_id: str,
    server_nonce: str,
    client_nonce: str,
) -> str:
    """Compute the HMAC-SHA256 pairing proof matching internal/pairing.Proof."""
    if not _PIN_RE.fullmatch(pin):
        raise ValueError("PIN must be 8 digits")
    if not _DEVICE_RE.fullmatch(device_id):
        raise ValueError("Invalid device ID")
    if not _HEX32_RE.fullmatch(session_id) or not _HEX32_RE.fullmatch(server_nonce) or not _HEX32_RE.fullmatch(client_nonce):
        raise ValueError("Session ID and nonces must be 32 lowercase hex characters")
    transcript = f"lithe-pair-v1|{device_id}|{session_id}|{server_nonce}|{client_nonce}".encode("ascii")
    return hmac.new(pin.encode("ascii"), transcript, hashlib.sha256).hexdigest()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection enforcing TLS 1.3 and SHA-256 leaf certificate pinning."""

    def __init__(
        self,
        host: str,
        port: int,
        server_hostname: str,
        pinned_fingerprint: str | None,
        timeout: float = 5.0,
    ) -> None:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        super().__init__(host=host, port=port, timeout=timeout, context=ctx)
        self._server_hostname = server_hostname
        self._pinned_fp = pinned_fingerprint.lower() if pinned_fingerprint else None
        self.peer_fingerprint: str = ""

    def connect(self) -> None:
        raw_sock = socket.create_connection((self.host, self.port), self.timeout)
        try:
            tls_sock = self._context.wrap_socket(raw_sock, server_hostname=self._server_hostname, do_handshake_on_connect=False)
            # Publish the socket before handshake so a watcher can interrupt a
            # stalled TLS peer without waiting for the whole socket timeout.
            self.sock = tls_sock
            tls_sock.do_handshake()
        except Exception:
            self.close()
            raw_sock.close()
            raise
        self.sock = tls_sock
        if tls_sock.version() != "TLSv1.3":
            self.close()
            raise IdentityMismatchError(f"Negotiated TLS version {tls_sock.version()!r} is not TLSv1.3")
        der_cert = tls_sock.getpeercert(binary_form=True)
        if not der_cert:
            self.close()
            raise IdentityMismatchError("Peer did not present a leaf certificate")
        digest = hashlib.sha256(der_cert).hexdigest()
        self.peer_fingerprint = digest
        if self._pinned_fp is not None and not hmac.compare_digest(digest, self._pinned_fp):
            self.close()
            raise IdentityMismatchError(
                f"Certificate fingerprint {digest} does not match pinned {self._pinned_fp}"
            )


@dataclass(frozen=True, slots=True)
class Descriptor:
    device: str
    fingerprint: str
    tls_minimum: str
    proof_format: str
    pin_set: bool


@dataclass(frozen=True, slots=True)
class ClientCredential:
    version: int
    device_id: str
    fingerprint: str
    token_id: str
    token: str
    name: str
    expires_at: str


def _validate_descriptor_dict(data: dict[str, Any], expected_device: str, expected_fp: str) -> Descriptor:
    expected_keys = {"device", "fingerprint", "tls_minimum", "proof_format", "pin_set"}
    if not expected_keys.issubset(data):
        raise NativeClientError("Missing fields in /v1/pairing descriptor")
    device = data.get("device")
    fp = str(data.get("fingerprint", "")).lower()
    tls_min = data.get("tls_minimum")
    proof_fmt = data.get("proof_format")
    pin_set = data.get("pin_set")
    if not isinstance(device, str) or not isinstance(pin_set, bool):
        raise NativeClientError("Malformed /v1/pairing descriptor types")
    if device != expected_device or not hmac.compare_digest(fp, expected_fp.lower()):
        raise IdentityMismatchError(
            f"Descriptor ({device}, {fp}) disagrees with expected ({expected_device}, {expected_fp})"
        )
    if tls_min != "1.3" or proof_fmt != PROOF_FORMAT:
        raise NativeClientError(f"Unsupported pairing protocol ({tls_min}, {proof_fmt})")
    return Descriptor(
        device=device,
        fingerprint=fp,
        tls_minimum=tls_min,
        proof_format=proof_fmt,
        pin_set=pin_set,
    )


def probe_descriptor(base_url: str, expected_device: str, timeout: float = 5.0) -> Descriptor:
    """Connect over loopback TLS 1.3, read GET /v1/pairing, and cross-verify leaf cert."""
    if not _DEVICE_RE.fullmatch(expected_device):
        raise ValueError("Invalid expected device ID")
    host, port, _ = validate_loopback_url(base_url)
    conn = _PinnedHTTPSConnection(
        host=host,
        port=port,
        server_hostname=f"{expected_device}.local",
        pinned_fingerprint=None,
        timeout=timeout,
    )
    try:
        conn.request("GET", "/v1/pairing", headers={"Accept": "application/json"})
        resp = conn.getresponse()
        body = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise NativeClientError("Response exceeds 64 KiB limit")
        if resp.status != 200:
            raise NativeClientError(f"GET /v1/pairing failed with HTTP {resp.status}")
        data = json.loads(body.decode("utf-8"))
        if not isinstance(data, dict):
            raise NativeClientError("Descriptor must be a JSON object")
        return _validate_descriptor_dict(data, expected_device, conn.peer_fingerprint)
    finally:
        conn.close()


def format_txt_record(device_id: str, fingerprint: str) -> list[str]:
    """Format canonical _lithe-speaker._tcp.local. TXT key=value entries."""
    if not _DEVICE_RE.fullmatch(device_id):
        raise ValueError("Invalid device ID")
    fp = fingerprint.lower()
    if not _HEX64_RE.fullmatch(fp):
        raise ValueError("Fingerprint must be 64 lowercase hex characters")
    return [
        "v=1",
        f"id={device_id}",
        f"fp={fp}",
        "api=1",
        "schema=1.3",
        "tls=1.3",
        f"proto={PROOF_FORMAT}",
        "backend=simulated",
        "hw=0",
    ]


def parse_txt_record(entries: list[str]) -> dict[str, str]:
    """Parse and strictly validate a _lithe-speaker._tcp.local. TXT record."""
    if not 1 <= len(entries) <= 12:
        raise ValueError("Invalid TXT entry count")
    parsed: dict[str, str] = {}
    for entry in entries:
        if not entry or len(entry) > 255 or "=" not in entry:
            raise ValueError(f"Malformed TXT entry {entry!r}")
        key, val = entry.split("=", 1)
        if key in parsed:
            raise ValueError(f"Duplicate TXT key {key!r}")
        parsed[key] = val
    required = {
        "v": "1",
        "api": "1",
        "schema": "1.3",
        "tls": "1.3",
        "proto": PROOF_FORMAT,
        "backend": "simulated",
        "hw": "0",
    }
    if set(parsed.keys()) != set(required.keys()) | {"id", "fp"}:
        raise ValueError("TXT record keys do not match canonical schema")
    for k, expected in required.items():
        if parsed[k] != expected:
            raise ValueError(f"TXT key {k!r} must be {expected!r}")
    if not _DEVICE_RE.fullmatch(parsed["id"]):
        raise ValueError("Invalid TXT device id")
    parsed["fp"] = parsed["fp"].lower()
    if not _HEX64_RE.fullmatch(parsed["fp"]):
        raise ValueError("Invalid TXT fingerprint")
    return parsed


def probe_and_verify_txt(entries: list[str], base_url: str, timeout: float = 5.0) -> Descriptor:
    """Parse DNS-SD TXT entries, probe the loopback TLS endpoint, and verify fingerprint match."""
    rec = parse_txt_record(entries)
    desc = probe_descriptor(base_url, rec["id"], timeout=timeout)
    if not hmac.compare_digest(desc.fingerprint, rec["fp"]):
        raise IdentityMismatchError("DNS-SD TXT fingerprint does not match live TLS leaf certificate")
    return desc


def _encode_dns_name(name: str) -> bytes:
    trimmed = name.rstrip(".")
    if not trimmed or len(trimmed) > 253:
        raise ValueError(f"Invalid DNS name {name!r}")
    out = bytearray()
    for label in trimmed.split("."):
        raw = label.encode("ascii")
        if not 1 <= len(raw) <= 63:
            raise ValueError(f"Invalid DNS label {label!r}")
        out.append(len(raw))
        out.extend(raw)
    out.append(0)
    return bytes(out)


def _decode_dns_name(packet: bytes, start: int) -> tuple[str, int]:
    pos = start
    next_offset = -1
    hops = 0
    labels: list[str] = []
    total_len = 0
    while True:
        if pos >= len(packet):
            raise ValueError("Truncated DNS name")
        b = packet[pos]
        if b == 0:
            if next_offset < 0:
                next_offset = pos + 1
            break
        if (b & 0xC0) == 0xC0:
            if pos + 1 >= len(packet):
                raise ValueError("Truncated DNS compression pointer")
            hops += 1
            if hops > 8:
                raise ValueError("DNS compression pointer hop limit exceeded")
            target = ((b & 0x3F) << 8) | packet[pos + 1]
            if target < 12 or target >= pos:
                raise ValueError("Forward or self-referencing DNS compression pointer")
            if next_offset < 0:
                next_offset = pos + 2
            pos = target
            continue
        if (b & 0xC0) != 0:
            raise ValueError("Unsupported DNS label flag")
        pos += 1
        if pos + b > len(packet):
            raise ValueError("Truncated DNS label")
        label = packet[pos : pos + b].decode("ascii")
        labels.append(label)
        total_len += len(label) + 1
        if total_len > 253:
            raise ValueError("Decoded DNS name exceeds 253 bytes")
        pos += b
    if not labels:
        raise ValueError("Empty DNS name")
    return ".".join(labels) + ".", next_offset


def encode_ptr_query(query_id: int = 0x4202) -> bytes:
    """Encode a unicast DNS-SD PTR query for _lithe-speaker._tcp.local."""
    header = struct.pack("!HHHHHH", query_id & 0xFFFF, 0, 1, 0, 0, 0)
    qname = _encode_dns_name(SERVICE_TYPE)
    qtail = struct.pack("!HH", 12, 1)  # TYPE=PTR (12), CLASS=IN (1)
    return header + qname + qtail


def decode_advertisement(packet: bytes) -> dict[str, Any]:
    """Decode and validate a DNS-SD wire response packet."""
    if not 12 <= len(packet) <= MAX_DNS_PACKET:
        raise ValueError("DNS response size out of bounds")
    _qid, flags, qd_count, an_count, ns_count, ar_count = struct.unpack("!HHHHHH", packet[:12])
    if (flags & 0x8000) == 0 or (flags & 0x000F) != 0:
        raise ValueError(f"Invalid DNS response flags 0x{flags:04x}")
    total_rr = an_count + ns_count + ar_count
    if qd_count > 16 or not 4 <= total_rr <= 16:
        raise ValueError("DNS record counts out of bounds")
    offset = 12
    for _ in range(qd_count):
        _, next_off = _decode_dns_name(packet, offset)
        if next_off + 4 > len(packet):
            raise ValueError("Truncated DNS question")
        offset = next_off + 4

    ptr_instance = ""
    srv_owner = ""
    srv_target = ""
    srv_port = 0
    txt_owner = ""
    txt_entries: list[str] = []
    addr_owner = ""
    addr_host = ""

    for _ in range(total_rr):
        rr_name, next_off = _decode_dns_name(packet, offset)
        if next_off + 10 > len(packet):
            raise ValueError("Truncated DNS RR header")
        rr_type, rr_class, _ttl, rd_len = struct.unpack("!HHIH", packet[next_off : next_off + 10])
        rr_class &= 0x7FFF
        rdata_start = next_off + 10
        rdata_end = rdata_start + rd_len
        if rdata_end > len(packet) or rr_class != 1:
            raise ValueError("Invalid DNS RR payload or class")
        offset = rdata_end
        if rr_type == 12:  # PTR
            if rr_name != SERVICE_TYPE or ptr_instance:
                raise ValueError("Unexpected or duplicate PTR record")
            target, end = _decode_dns_name(packet, rdata_start)
            if end != rdata_end:
                raise ValueError("Invalid PTR RDATA")
            ptr_instance = target
        elif rr_type == 33:  # SRV
            if srv_owner or rd_len < 7:
                raise ValueError("Duplicate or short SRV record")
            _prio, _weight, srv_port = struct.unpack("!HHH", packet[rdata_start : rdata_start + 6])
            target, end = _decode_dns_name(packet, rdata_start + 6)
            if end != rdata_end:
                raise ValueError("Invalid SRV target")
            srv_owner = rr_name
            srv_target = target
        elif rr_type == 16:  # TXT
            if txt_owner or rd_len == 0:
                raise ValueError("Duplicate or empty TXT record")
            pos = rdata_start
            while pos < rdata_end:
                slen = packet[pos]
                pos += 1
                if slen == 0 or pos + slen > rdata_end:
                    raise ValueError("Malformed TXT entry")
                txt_entries.append(packet[pos : pos + slen].decode("ascii"))
                pos += slen
            txt_owner = rr_name
        elif rr_type in (1, 28):  # A / AAAA
            expected_len = 4 if rr_type == 1 else 16
            if addr_owner or rd_len != expected_len:
                raise ValueError("Duplicate or invalid A/AAAA record")
            addr_owner = rr_name
            addr_host = str(ipaddress.ip_address(packet[rdata_start:rdata_end]))
        else:
            raise ValueError(f"Unsupported DNS record type {rr_type}")

    if offset != len(packet):
        raise ValueError("Trailing bytes after DNS records")
    if not ptr_instance or srv_owner != ptr_instance or txt_owner != ptr_instance or addr_owner != srv_target:
        raise ValueError("Inconsistent PTR/SRV/TXT/A record names")
    rec = parse_txt_record(txt_entries)
    if ptr_instance != f"{rec['id']}.{SERVICE_TYPE}" or srv_target != f"{rec['id']}.local.":
        raise ValueError("DNS instance/host names disagree with TXT device id")
    ip_obj = ipaddress.ip_address(addr_host)
    host_str = f"[{ip_obj}]" if ip_obj.version == 6 else str(ip_obj)
    _, _, canonical_url = validate_loopback_url(f"https://{host_str}:{srv_port}")
    return {
        "instance": ptr_instance,
        "target": srv_target,
        "host": addr_host,
        "port": srv_port,
        "url": canonical_url,
        "txt_entries": txt_entries,
        "record": rec,
    }


def discover_and_verify_udp(
    server_host: str,
    server_port: int,
    query_id: int = 0x4202,
    timeout: float = 3.0,
) -> tuple[dict[str, Any], Descriptor]:
    """Query a loopback UDP DNS-SD responder and cross-verify the live TLS 1.3 endpoint."""
    ip_obj = ipaddress.ip_address(server_host)
    if not ip_obj.is_loopback or not 1 <= server_port <= 65535:
        raise ValueError("Discovery UDP server must be a valid loopback IP and port")
    family = socket.AF_INET6 if ip_obj.version == 6 else socket.AF_INET
    query = encode_ptr_query(query_id)
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(query, (str(ip_obj), server_port))
        packet, _ = sock.recvfrom(MAX_DNS_PACKET + 1)
    adv = decode_advertisement(packet)
    desc = probe_and_verify_txt(adv["txt_entries"], adv["url"], timeout=timeout)
    return adv, desc


class NativeClient:
    """Fingerprint-pinned TLS 1.3 client for speakerd."""

    def __init__(
        self,
        base_url: str,
        device_id: str,
        fingerprint: str,
        token: str = "",
        timeout: float = 5.0,
        *,
        allow_lan: bool = False,
    ) -> None:
        if not _DEVICE_RE.fullmatch(device_id):
            raise ValueError("Invalid device ID")
        fp = fingerprint.lower()
        if not _HEX64_RE.fullmatch(fp):
            raise ValueError("Fingerprint must be 64 hex characters")
        tok = token.lower()
        if tok and not _HEX64_RE.fullmatch(tok):
            raise ValueError("Bearer token must be 64 hex characters")
        if not 0.1 <= timeout <= 30.0:
            raise ValueError("Timeout must be between 0.1 and 30.0 seconds")
        host, port, canonical = validate_loopback_url(base_url, allow_lan=allow_lan)
        self.host = host
        self.port = port
        self.base_url = canonical
        self.device_id = device_id
        self.fingerprint = fp
        self.token = tok
        self.timeout = timeout

    def _request_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        auth: bool = True,
        admin_token: str | None = None,
        expected_statuses: tuple[int, ...] = (200,),
    ) -> Any:
        headers: dict[str, str] = {"Accept": "application/json"}
        payload_bytes: bytes | None = None
        if body is not None:
            payload_bytes = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth:
            if not self.token:
                raise UnauthorizedError("Bearer token is not configured")
            headers["Authorization"] = f"Bearer {self.token}"
        if admin_token:
            headers["X-Admin-Token"] = admin_token

        conn = _PinnedHTTPSConnection(
            host=self.host,
            port=self.port,
            server_hostname=f"{self.device_id}.local",
            pinned_fingerprint=self.fingerprint,
            timeout=self.timeout,
        )
        try:
            conn.request(method, path, body=payload_bytes, headers=headers)
            resp = conn.getresponse()
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise NativeClientError("Response exceeds 64 KiB bound")
            if resp.status not in expected_statuses:
                self._raise_http_error(resp, raw)
            if resp.status == 204 or not raw:
                return None
            try:
                return json.loads(raw.decode("utf-8"))
            except (ValueError, RecursionError) as error:
                raise NativeClientError("Invalid speaker JSON") from error
        except http.client.HTTPException as error:
            raise NativeClientError("Invalid speaker HTTP response") from error
        finally:
            conn.close()

    def _raise_http_error(self, resp: http.client.HTTPResponse, raw: bytes) -> None:
        msg = f"HTTP {resp.status}"
        try:
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                msg = parsed["error"]
        except Exception:
            pass
        if resp.status == 401:
            raise UnauthorizedError(msg)
        if resp.status == 403 and "proof" in msg.lower():
            raise ProofRejectedError(msg)
        if resp.status == 403 and "admin" in msg.lower():
            raise AdminRequiredError(msg)
        if resp.status == 429:
            retry_after = 0
            hdr = resp.getheader("Retry-After")
            if hdr and hdr.isdigit():
                retry_after = int(hdr)
            raise CooldownError(msg, retry_after_seconds=retry_after)
        raise NativeClientError(f"HTTP {resp.status}: {msg}")

    def describe(self) -> Descriptor:
        data = self._request_json("GET", "/v1/pairing", auth=False, expected_statuses=(200,))
        if not isinstance(data, dict):
            raise NativeClientError("Malformed descriptor")
        return _validate_descriptor_dict(data, self.device_id, self.fingerprint)

    def pair(self, pin: str, client_name: str) -> ClientCredential:
        if not _PIN_RE.fullmatch(pin):
            raise ValueError("PIN must be 8 digits")
        if not _NAME_RE.fullmatch(client_name):
            raise ValueError("Client name must be 1..32 allowed characters")
        desc = self.describe()
        if not desc.pin_set:
            raise NativeClientError("Pairing PIN is not active on device")
        client_nonce = secrets.token_hex(16)
        challenge = self._request_json("POST", "/v1/pairing/begin", body={}, auth=False, expected_statuses=(201,))
        if not isinstance(challenge, dict):
            raise NativeClientError("Malformed pairing challenge")
        session_id = str(challenge.get("session_id", ""))
        server_nonce = str(challenge.get("server_nonce", ""))
        proof = compute_pairing_proof(pin, self.device_id, session_id, server_nonce, client_nonce)
        issued = self._request_json(
            "POST",
            "/v1/pairing/complete",
            body={
                "session_id": session_id,
                "client_nonce": client_nonce,
                "proof": proof,
                "name": client_name,
            },
            auth=False,
            expected_statuses=(201,),
        )
        if not isinstance(issued, dict):
            raise NativeClientError("Malformed token grant")
        token_val = str(issued.get("value", "")).lower()
        token_id = str(issued.get("id", "")).lower()
        if not _HEX64_RE.fullmatch(token_val) or not _HEX16_RE.fullmatch(token_id):
            raise NativeClientError("Malformed issued token fields")
        self.token = token_val
        return ClientCredential(
            version=1,
            device_id=self.device_id,
            fingerprint=self.fingerprint,
            token_id=token_id,
            token=token_val,
            name=str(issued.get("name", "")),
            expires_at=str(issued.get("expires_at", "")),
        )

    def pairing_status(self) -> dict[str, Any]:
        return self._request_json("GET", "/v1/pairing/status", auth=True, expected_statuses=(200,))

    def revoke_token(self, token_id: str) -> None:
        tid = token_id.lower()
        if not _HEX16_RE.fullmatch(tid):
            raise ValueError("Token ID must be 16 lowercase hex characters")
        self._request_json("DELETE", f"/v1/pairing/tokens/{tid}", auth=True, expected_statuses=(204,))

    def get_capabilities(self) -> dict[str, Any]:
        return self._request_json("GET", "/v1/capabilities", auth=True, expected_statuses=(200,))

    def get_state(self) -> dict[str, Any]:
        from .stream import validate_snapshot
        state = self._request_json("GET", "/v1/state", auth=True, expected_statuses=(200,))
        return validate_snapshot(state)

    def get_hardware_audio(self) -> dict[str, Any]:
        return self._request_json("GET", "/v1/hardware/audio")

    def update_hardware_audio(
        self, *, volume=None, left_volume=None, right_volume=None,
        channels_linked=None, muted=None, source=None,
    ) -> dict[str, Any]:
        body = {}
        for key, value in (("volume", volume), ("left_volume", left_volume), ("right_volume", right_volume)):
            if value is not None:
                if type(value) is not int or not 0 <= value <= 100:
                    raise ValueError(f"{key} must be an integer from 0 to 100")
                body[key] = value
        for key, value in (("channels_linked", channels_linked), ("muted", muted)):
            if value is not None:
                if type(value) is not bool:
                    raise ValueError(f"{key} must be a Boolean")
                body[key] = value
        if source is not None:
            if source not in ("wifi", "bluetooth", "aux", "optical"):
                raise ValueError("Unknown hardware audio source")
            body["source"] = source
        if not body:
            raise ValueError("Specify a hardware audio change")
        return self._request_json("POST", "/v1/hardware/audio", body=body)

    def set_playback_priority(
        self,
        priority: str = "high",
        owner: str = "",
        label: str = "",
        ttl_seconds: int = 420,
    ) -> dict[str, Any]:
        level = str(priority or "").strip().lower()
        if level not in ("normal", "high"):
            raise ValueError("priority must be 'normal' or 'high'")
        if ttl_seconds < 0:
            raise ValueError("ttl_seconds cannot be negative")
        body: dict[str, Any] = {
            "priority": level,
            "ttl_seconds": int(ttl_seconds),
        }
        if owner:
            body["owner"] = str(owner)
        if label:
            body["label"] = str(label)
        return self._request_json("POST", "/v1/playback/priority", body=body)

    def clear_playback_priority(
        self,
        *,
        force: bool = False,
        admin_token: str | None = None,
    ) -> dict[str, Any]:
        path = "/v1/playback/priority?force=true" if force else "/v1/playback/priority"
        return self._request_json("DELETE", path, admin_token=admin_token)

    def submit_command(self, cmd_id: str, field: str, value: int | bool, timeout_ms: int = 1000,
                       *, admin_token: str | None = None) -> dict[str, Any]:
        """Submit a single setting mutation without automatic retry."""
        if not _CMD_ID_RE.fullmatch(cmd_id):
            raise ValueError("Invalid command ID")
        payload: dict[str, Any] = {"id": cmd_id, "field": field, "value": value, "timeout_ms": timeout_ms}
        return self._request_json("POST", "/v1/commands", body=payload, auth=True,
                                  admin_token=admin_token, expected_statuses=(200, 202))

    def set_airplay_password(self, password: str, *, admin_token: str | None = None) -> dict[str, Any]:
        """Set the write-only AirPlay 2 receiver password on speakerd."""
        _validate_printable_ascii(password, "AirPlay password", 4, 64)
        if any(ch in ('"', "\\", ";") for ch in password):
            raise ValueError("AirPlay password contains unsupported characters")
        return self._request_json("POST", "/v1/airplay/password", body={"password": password},
                                  auth=True, admin_token=admin_token)

    def set_bluetooth_pin(self, pin: str, *, admin_token: str | None = None) -> dict[str, Any]:
        """Set the write-only Bluetooth pairing PIN on speakerd."""
        _validate_bluetooth_pin(pin)
        return self._request_json("POST", "/v1/bluetooth/pin", body={"pin": pin},
                                  auth=True, admin_token=admin_token)

    def set_management_pin(self, pin: str, *, admin_token: str | None = None) -> dict[str, Any]:
        """Update the speaker's 8-digit Management PIN (requires Admin Mode configured & unlocked)."""
        if not isinstance(pin, str) or not _PIN_RE.fullmatch(pin):
            raise ValueError("Management PIN must be 8 digits")
        return self._request_json("POST", "/v1/pairing/pin", body={"pin": pin},
                                  auth=True, admin_token=admin_token)

    def get_admin_status(self, *, admin_token: str | None = None) -> dict[str, Any]:
        """Fetch Household Admin Mode and SSH status."""
        return self._request_json("GET", "/v1/admin/status", auth=True, admin_token=admin_token)

    def set_admin_password(
        self,
        new_password: str,
        current_password: str = "",
        *,
        disable_ssh: bool | None = None,
    ) -> dict[str, Any]:
        """Configure or rotate the Household Admin Password and return the admin token."""
        _validate_admin_password(new_password)
        body: dict[str, Any] = {"current_password": current_password, "new_password": new_password}
        if disable_ssh is not None:
            if type(disable_ssh) is not bool:
                raise ValueError("disable_ssh must be a Boolean")
            body["disable_ssh"] = disable_ssh
        return self._request_json("POST", "/v1/admin/password", body=body, auth=True)

    def unlock_admin(self, password: str) -> dict[str, Any]:
        """Verify the Admin password and obtain a temporary Admin token."""
        if not isinstance(password, str) or not password:
            raise ValueError("Admin password is required")
        return self._request_json("POST", "/v1/admin/unlock", body={"password": password}, auth=True)

    def lock_admin(self, *, admin_token: str | None = None) -> dict[str, Any]:
        """Revoke the current Admin token session."""
        return self._request_json("POST", "/v1/admin/lock", body={}, auth=True, admin_token=admin_token)

    def set_ssh_enabled(self, enabled: bool, *, admin_token: str | None = None) -> dict[str, Any]:
        """Enable or disable the speaker SSH daemon."""
        if type(enabled) is not bool:
            raise ValueError("enabled must be a Boolean")
        return self._request_json("POST", "/v1/admin/ssh", body={"enabled": enabled},
                                  auth=True, admin_token=admin_token)

    def get_network_status(self) -> dict[str, Any]:
        """Fetch Wi-Fi / SoftAP interface status from speakerd."""
        return self._request_json("GET", "/v1/network/status", auth=True)

    def set_device_name(self, name: str) -> dict[str, Any]:
        """Update the universal speaker name across AirPlay, Bluetooth, Cast, and Wi-Fi."""
        clean = _validate_device_name(name)
        return self._request_json("POST", "/v1/device/name", body={"device_name": clean}, auth=True)

    def reset_network(self, *, admin_token: str | None = None) -> dict[str, Any]:
        """Queue onboarding Setup AP mode on the speaker."""
        return self._request_json("POST", "/v1/network/reset", body={"confirm": True},
                                  auth=True, admin_token=admin_token)

    def software_reset(self, *, admin_token: str | None = None) -> dict[str, Any]:
        """Reset audio/EQ/BT preferences and restart speakerd."""
        return self._request_json("POST", "/v1/system/software-reset", body={"confirm": True},
                                  auth=True, admin_token=admin_token, expected_statuses=(200, 202))

    def reboot(self, *, admin_token: str | None = None) -> dict[str, Any]:
        """Request a clean operating-system reboot of the speaker."""
        return self._request_json("POST", "/v1/system/reboot", body={"confirm": True},
                                  auth=True, admin_token=admin_token, expected_statuses=(200, 202))

    def factory_reset(self, *, admin_token: str | None = None) -> dict[str, Any]:
        """Erase mutable Wi-Fi, pairing, admin, and audio state and restore onboarding SoftAP."""
        return self._request_json("POST", "/v1/system/factory-reset", body={"confirm": True},
                                  auth=True, admin_token=admin_token, expected_statuses=(200, 202))

    def get_command(self, cmd_id: str) -> dict[str, Any]:
        if not _CMD_ID_RE.fullmatch(cmd_id):
            raise ValueError("Invalid command ID")
        return self._request_json("GET", f"/v1/commands/{cmd_id}", auth=True, expected_statuses=(200,))

    def wait_command(self, cmd_id: str, poll_interval: float = 0.015, timeout: float = 2.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            cmd = self.get_command(cmd_id)
            if cmd.get("status") not in ("accepted", "running"):
                return cmd
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Command {cmd_id} did not reach terminal status within {timeout}s")
            time.sleep(poll_interval)

    def submit_source(
        self,
        cmd_id: str,
        operation: str,
        source: str = "",
        session_id: str = "",
        takeover: bool | None = None,
        lease: dict[str, Any] | None = None,
        timeout_ms: int = 1000,
    ) -> dict[str, Any]:
        if not _CMD_ID_RE.fullmatch(cmd_id):
            raise ValueError("Invalid source command ID")
        resolved_lease = lease
        if operation == "release" and resolved_lease is None:
            current = self.get_state()
            policy = current.get("source", {}).get("policy") or {}
            active = policy.get("active")
            if isinstance(active, dict) and isinstance(active.get("ticket"), dict):
                resolved_lease = active["ticket"]
        body: dict[str, Any] = {"id": cmd_id, "operation": operation, "timeout_ms": timeout_ms}
        if source:
            body["source"] = source
        if session_id:
            body["session_id"] = session_id
        if takeover is not None:
            body["takeover"] = bool(takeover)
        if resolved_lease is not None:
            body["lease"] = resolved_lease
        return self._request_json("POST", "/v1/source-commands", body=body, auth=True, expected_statuses=(200, 202))

    def get_source_command(self, cmd_id: str) -> dict[str, Any]:
        if not _CMD_ID_RE.fullmatch(cmd_id):
            raise ValueError("Invalid source command ID")
        return self._request_json("GET", f"/v1/source-commands/{cmd_id}", auth=True, expected_statuses=(200,))

    def wait_source_command(self, cmd_id: str, poll_interval: float = 0.015, timeout: float = 2.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            cmd = self.get_source_command(cmd_id)
            if cmd.get("status") not in ("accepted", "running"):
                return cmd
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Source command {cmd_id} did not finish within {timeout}s")
            time.sleep(poll_interval)

    def read_sse_events(self, max_events: int = 1) -> list[dict[str, Any]]:
        """Open GET /v1/events and read up to max_events decoded SSE frames."""
        from .stream import EventStream, StreamCursor, WatchOptions
        if type(max_events) is not int or not 1 <= max_events <= 256:
            raise ValueError("max_events must be between 1 and 256")
        if not self.token:
            raise UnauthorizedError("Bearer token is not configured")
        stream = EventStream(self, WatchOptions(idle_timeout=self.timeout))
        try:
            events: list[dict[str, Any]] = []
            cursor = StreamCursor()
            for frame in stream.frames():
                cursor.accept(frame)
                stream.baseline_ready()
                events.append(frame.payload)
                if len(events) == max_events:
                    break
            return events
        finally:
            stream.close()

    def watch_state(self, options=None):
        """Return an async iterator of latest full state/availability replacements.

        GET subscriptions reconnect; mutating commands and pairing never retry.
        Close the iterator with aclose() when leaving its consumer early.
        """
        from .stream import watch_state
        return watch_state(self, options)


def save_credential_atomic(path: Path, cred: ClientCredential) -> None:
    """Persist ClientCredential atomically with owner-only 0600 permissions."""
    if not path.is_absolute():
        raise ValueError("Credential store path must be absolute")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".cred-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if os.name != "nt":
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        payload = json.dumps(
            {
                "version": cred.version,
                "device_id": cred.device_id,
                "fingerprint": cred.fingerprint,
                "token_id": cred.token_id,
                "token": cred.token,
                "name": cred.name,
                "expires_at": cred.expires_at,
            },
            indent=2,
        ).encode("utf-8")
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def load_credential(path: Path, expected_device: str) -> ClientCredential:
    """Load and validate a persisted ClientCredential."""
    if not path.is_absolute():
        raise ValueError("Credential store path must be absolute")
    raw = path.read_bytes()
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("Credential file exceeds size limit")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("Unsupported credential store version")
    if data.get("device_id") != expected_device:
        raise IdentityMismatchError("Credential store device_id mismatch")
    fp = str(data.get("fingerprint", "")).lower()
    tok = str(data.get("token", "")).lower()
    tid = str(data.get("token_id", "")).lower()
    if not _HEX64_RE.fullmatch(fp) or not _HEX64_RE.fullmatch(tok) or not _HEX16_RE.fullmatch(tid):
        raise ValueError("Malformed credential digest or token")
    return ClientCredential(
        version=1,
        device_id=expected_device,
        fingerprint=fp,
        token_id=tid,
        token=tok,
        name=str(data.get("name", "")),
        expires_at=str(data.get("expires_at", "")),
    )
