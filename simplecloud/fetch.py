"""SSRF-safe URL fetching.

Each hop: resolve the hostname, reject if ANY resolved address is non-public, then connect to the
checked IP directly (pinning, so DNS rebinding can't swap the address between check and connect).
For HTTPS the TLS handshake still uses the original hostname: urllib3 gets
server_hostname=<host> (SNI) and assert_hostname=<host> (certificate verification), while the
TCP connection goes to the pinned IP. Redirects are never followed automatically; each Location is
re-validated through the same path.
"""
import ipaddress
import os
import socket
import time
from email.message import Message
from urllib.parse import unquote, urljoin, urlsplit

import certifi
import urllib3

USER_AGENT = "SimpleCloud-Fetch/1.0"
REDIRECT_CODES = {301, 302, 303, 307, 308}


class FetchError(Exception):
    pass


def is_public_ip(ip):
    addr = ipaddress.ip_address(ip.split("%", 1)[0])
    if addr.version == 6:
        embedded = addr.ipv4_mapped or addr.sixtofour or (addr.teredo[1] if addr.teredo else None)
        if embedded is not None and not is_public_ip(str(embedded)):
            return False
    return not (
        not addr.is_global or addr.is_private or addr.is_loopback or addr.is_link_local
        or addr.is_multicast or addr.is_reserved or addr.is_unspecified
    )


def _getaddrinfo(host, port):  # separate so tests can stub DNS
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


def resolve_public(host, port):
    try:
        infos = _getaddrinfo(host, port)
    except (socket.gaierror, UnicodeError):
        raise FetchError("Could not resolve host")
    # IPv4 first: many home servers get IPv6 addresses from DNS but have no IPv6 route.
    ips = sorted({info[4][0] for info in infos}, key=lambda ip: (":" in ip, ip))
    if not ips:
        raise FetchError("Could not resolve host")
    for ip in ips:
        if not is_public_ip(ip):
            raise FetchError("Destination address is not allowed")
    return ips


def _filename(resp, url):
    cd = resp.headers.get("Content-Disposition")
    if cd:
        msg = Message()
        msg["content-disposition"] = cd
        name = msg.get_filename()  # handles filename*= (RFC 2231/5987)
        if name:
            return os.path.basename(name.replace("\\", "/"))
    path = urlsplit(url).path
    return "" if path.endswith("/") else unquote(path.split("/")[-1])  # "" -> caller picks a default


def _open(url, cfg, method="GET", body=None):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise FetchError("Only http and https URLs are allowed")
    if parts.username or parts.password:
        raise FetchError("URLs with credentials are not allowed")
    host = parts.hostname
    if not host:
        raise FetchError("Invalid URL")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise FetchError("Invalid port")

    ips = resolve_public(host, port)
    timeout = urllib3.Timeout(connect=cfg["FETCH_CONNECT_TIMEOUT"], read=cfg["FETCH_READ_TIMEOUT"])
    host_header = f"[{host}]" if ":" in host else host
    if parts.port:
        host_header += f":{parts.port}"
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    for i, ip in enumerate(ips):  # every address was checked; the next one is tried if this can't connect
        if parts.scheme == "https":
            pool = urllib3.HTTPSConnectionPool(
                ip, port, timeout=timeout, retries=False,
                cert_reqs="CERT_REQUIRED", ca_certs=cfg.get("FETCH_CA_BUNDLE") or certifi.where(),
                server_hostname=host, assert_hostname=host,
            )
        else:
            pool = urllib3.HTTPConnectionPool(ip, port, timeout=timeout, retries=False)
        try:
            return pool.urlopen(method, path, body=body, headers={"Host": host_header, "User-Agent": USER_AGENT},
                                redirect=False, preload_content=False, assert_same_host=False, retries=False)
        except urllib3.exceptions.SSLError as e:
            raise FetchError(f"TLS error: {e}")
        except (urllib3.exceptions.NewConnectionError, urllib3.exceptions.ConnectTimeoutError) as e:
            if i == len(ips) - 1:
                raise FetchError(f"Connection failed: {e.__class__.__name__}")
        except urllib3.exceptions.HTTPError as e:
            raise FetchError(f"Connection failed: {e.__class__.__name__}")


def _follow(url, cfg, method="GET", body=None):
    """Open url, following redirects (each hop re-checked). Returns (response, final url)."""
    for _ in range(cfg["FETCH_MAX_REDIRECTS"] + 1):
        resp = _open(url, cfg, method, body)
        if resp.status in REDIRECT_CODES and resp.headers.get("Location"):
            resp.drain_conn()
            resp.release_conn()
            url, method, body = urljoin(url, resp.headers["Location"]), "GET", None
            continue
        return resp, url
    raise FetchError("Too many redirects")


def fetch_bytes(url, cfg, limit=2 * 1024 * 1024, method="GET", body=None):
    """A small response (a web page, an API answer), read whole. Returns (bytes, final url)."""
    resp, url = _follow(url, cfg, method, body)
    try:
        if resp.status != 200:
            raise FetchError(f"HTTP {resp.status}")
        data = resp.read(limit + 1, decode_content=True)
        if len(data) > limit:
            raise FetchError("File is larger than the allowed maximum")
        return data, url
    except urllib3.exceptions.HTTPError as e:
        raise FetchError(f"Download failed: {e.__class__.__name__}")
    finally:
        resp.release_conn()


def fetch_into(url, f, cfg, progress=None, decrypt=None, start=0, deadline=None):
    """Stream url into the open file f. Returns (filename_hint, bytes written, content_type).

    `start` bytes already count toward FETCH_MAX_BYTES and `progress(done, total_or_None)` (a folder
    downloaded file by file shares one limit and one deadline). `decrypt(chunk) -> chunk` (same
    length) transforms the bytes before they're written (Mega).
    """
    max_bytes = cfg["FETCH_MAX_BYTES"]
    deadline = deadline or time.monotonic() + cfg["FETCH_TOTAL_TIMEOUT"]
    resp, url = _follow(url, cfg)
    try:
        if resp.status != 200:
            raise FetchError(f"HTTP {resp.status}")
        total = resp.headers.get("Content-Length")
        total = start + int(total) if total and total.isdigit() else None
        if total is not None and total > max_bytes:
            raise FetchError("File is larger than the allowed maximum")
        done = start
        try:
            for chunk in resp.stream(64 * 1024, decode_content=True):
                done += len(chunk)
                if done > max_bytes:
                    raise FetchError("File is larger than the allowed maximum")
                if time.monotonic() > deadline:
                    raise FetchError("Download took too long")
                f.write(decrypt(chunk) if decrypt else chunk)
                if progress:
                    progress(done, total)
        except (urllib3.exceptions.HTTPError, OSError) as e:
            raise FetchError(f"Download failed: {e.__class__.__name__}")
        return _filename(resp, url), done - start, resp.headers.get("Content-Type", "")
    finally:
        resp.release_conn()


def fetch_to_file(url, dest_path, cfg, progress=None, decrypt=None):
    """Download url into dest_path (deleted on any failure). Returns (filename_hint, size, content_type)."""
    try:
        with open(dest_path, "wb") as f:
            return fetch_into(url, f, cfg, progress, decrypt)
    except BaseException:
        try:
            os.remove(dest_path)
        except FileNotFoundError:
            pass
        raise
