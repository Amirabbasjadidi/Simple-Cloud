"""Share links of file hosts (Mega, Google Drive, MediaFire, Dropbox) turned into a direct download.

Every request still goes through fetch (public addresses only, each redirect re-checked).
Any other URL is downloaded as it is.
"""
import base64
import json
import re
import struct
from collections import namedtuple
from html import unescape
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from .fetch import FetchError, fetch_bytes

# url: what to download; name: the file name if the host told us; decrypt: chunk -> chunk (Mega);
# html_error: a text/html answer means this went wrong (a private file, a sign-in page).
Source = namedtuple("Source", "url name decrypt html_error", defaults=(None, None, None))

NOT_PUBLIC = "The file isn't public, or the link is wrong."


def _host(url):
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


# ---------------------------------------------------------------- Mega

MEGA_API = "https://g.api.mega.co.nz/cs?id=1"
MEGA_ERRORS = {-2: "Mega: invalid link.", -9: "Mega: the file was not found (deleted?).",
               -11: "Mega: access denied.", -16: "Mega: the file was taken down.",
               -17: "Mega: download quota exceeded, try again later.",
               -18: "Mega is busy, try again later."}


def _b64(s):
    s = s.replace("-", "+").replace("_", "/").replace(",", "")
    return base64.b64decode(s + "=" * (-len(s) % 4))


def mega_parts(url):
    """(handle, key) of a Mega file link: mega.nz/file/H#K or the old mega.nz/#!H!K."""
    p = urlsplit(url)
    if "/folder/" in p.path or p.fragment.startswith("F!"):
        raise FetchError("Mega folder links aren't supported; open the folder and copy a file's link.")
    m = re.fullmatch(r"/file/([\w-]+)", p.path.rstrip("/"))
    if m and p.fragment:
        return m[1], p.fragment
    m = re.fullmatch(r"!([\w-]+)!([\w,-]+)", p.fragment)
    if m:
        return m[1], m[2]
    raise FetchError("Mega: the link has no key (the part after #). Copy the full link.")


def mega_keys(key):
    """AES key and CTR nonce from a file link's 256-bit key."""
    try:
        a = struct.unpack(">8I", _b64(key))
    except (ValueError, struct.error):
        raise FetchError("Mega: the key in the link is damaged.")
    aes = struct.pack(">4I", a[0] ^ a[4], a[1] ^ a[5], a[2] ^ a[6], a[3] ^ a[7])
    return aes, struct.pack(">4I", a[4], a[5], 0, 0)


def mega_name(at, aes):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    dec = Cipher(algorithms.AES(aes), modes.CBC(bytes(16))).decryptor()
    raw = dec.update(_b64(at)) + dec.finalize()
    if not raw.startswith(b"MEGA{"):
        raise FetchError("Mega: the key in the link is wrong.")
    return json.loads(raw[4:].rstrip(b"\0").decode()).get("n")


def _mega(url, cfg):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    handle, key = mega_parts(url)
    aes, nonce = mega_keys(key)
    body = json.dumps([{"a": "g", "g": 1, "ssl": 1, "p": handle}]).encode()
    try:
        answer = json.loads(fetch_bytes(MEGA_API, cfg, method="POST", body=body)[0])
    except ValueError:
        raise FetchError("Mega sent an unexpected answer.")
    info = answer[0] if isinstance(answer, list) and answer else answer
    if isinstance(info, int):
        raise FetchError(MEGA_ERRORS.get(info, f"Mega error {info}."))
    if not isinstance(info, dict) or "g" not in info:
        raise FetchError("Mega: the file is not available.")
    # shortcut: the file's MAC isn't checked (a broken download can't be told from a good one); add it if that matters.
    ctr = Cipher(algorithms.AES(aes), modes.CTR(nonce)).decryptor()
    return Source(info["g"], mega_name(info["at"], aes), ctr.update)


# ---------------------------------------------------------------- the others

def _drive(url, cfg):
    p = urlsplit(url)
    m = re.search(r"/(?:file/)?d/([\w-]{10,})", p.path)
    file_id = m[1] if m else (parse_qs(p.query).get("id") or [None])[0]
    if not file_id:
        raise FetchError("Google Drive: no file id in the link (folders aren't supported).")
    # confirm=t skips the "can't scan this file for viruses" page of large files.
    query = urlencode({"id": file_id, "export": "download", "confirm": "t"})
    return Source(f"https://drive.usercontent.google.com/download?{query}", html_error=NOT_PUBLIC)


def mediafire_link(page):
    """The real download link on a MediaFire file page."""
    m = re.search(rb'data-scrambled-url="([A-Za-z0-9+/=]+)"', page)
    if m:
        return base64.b64decode(m[1]).decode()
    m = re.search(rb'href="(https?://download\d*\.mediafire\.com/[^"]+)"', page)
    if m:
        return unescape(m[1].decode())
    raise FetchError("MediaFire: no download link on the page (deleted, or a folder?).")


def _mediafire(url, cfg):
    if "/folder/" in urlsplit(url).path:
        raise FetchError("MediaFire folder links aren't supported; copy a file's link.")
    link = mediafire_link(fetch_bytes(url, cfg)[0])
    if not _host(link).endswith("mediafire.com"):
        raise FetchError("MediaFire: unexpected download link.")
    return Source(link, html_error=NOT_PUBLIC)


def _dropbox(url, cfg):
    p = urlsplit(url)
    query = {k: v for k, v in parse_qs(p.query).items() if k != "dl"}
    query["dl"] = ["1"]
    return Source(urlunsplit((p.scheme, p.netloc, p.path, urlencode(query, doseq=True), "")), html_error=NOT_PUBLIC)


HOSTS = {"mega.nz": _mega, "mega.co.nz": _mega,
         "drive.google.com": _drive, "drive.usercontent.google.com": _drive,
         "mediafire.com": _mediafire, "dropbox.com": _dropbox}


def resolve(url, cfg):
    """Source for url: a known host's share link becomes its direct download; anything else stays as it is."""
    handler = HOSTS.get(_host(url))
    return handler(url, cfg) if handler else Source(url)
