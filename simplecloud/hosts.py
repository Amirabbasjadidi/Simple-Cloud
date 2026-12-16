"""Share links of file hosts (Mega, Google Drive, MediaFire, Dropbox, Picofile) turned into a direct download.

Every request still goes through fetch (public addresses only, each redirect re-checked).
Any other URL is downloaded as it is. A folder link (Mega, MediaFire) becomes one ZIP of all its
files; Dropbox makes the ZIP of a folder itself.
"""
import base64
import json
import re
import struct
import time
import zipfile
from collections import namedtuple
from html import unescape
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from .fetch import FetchError, fetch_bytes, fetch_into
from .storage import clean_name

# url: what to download; name: the file name if the host told us; decrypt: chunk -> chunk (Mega);
# html_error: a text/html answer means this went wrong (a private file, a sign-in page);
# files: a folder, as [(path inside the ZIP, size, () -> Source)] (url is None then).
Source = namedtuple("Source", "url name decrypt html_error files", defaults=(None, None, None, None))

NOT_PUBLIC = "The file isn't public, or the link is wrong."
MAX_FOLDER_FILES = 5000


def _host(url):
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def _json(data, host):
    try:
        return json.loads(data)
    except ValueError:
        raise FetchError(f"{host} sent an unexpected answer.")


# ---------------------------------------------------------------- Mega

MEGA_API = "https://g.api.mega.co.nz/cs?id=1"
MEGA_ERRORS = {-2: "Mega: invalid link.", -9: "Mega: the file was not found (deleted?).",
               -11: "Mega: access denied.", -16: "Mega: the file was taken down.",
               -17: "Mega: download quota exceeded, try again later.",
               -18: "Mega is busy, try again later."}


def _b64(s):
    s = s.replace("-", "+").replace("_", "/").replace(",", "")
    return base64.b64decode(s + "=" * (-len(s) % 4))


def _aes(key):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms
    return Cipher, algorithms.AES(key)


def mega_parts(url):
    """("file" | "folder", handle, key, sub-folder handle or None) of a Mega link."""
    p = urlsplit(url)
    m = re.fullmatch(r"/(file|folder)/([\w-]+)", p.path.rstrip("/"))
    if m and p.fragment:
        key, _, rest = p.fragment.partition("/")
        if m[1] == "folder" and rest.startswith("file/"):
            raise FetchError("Mega: this is a file inside a folder link; download the whole folder link instead.")
        sub = rest.removeprefix("folder/") or None
        return m[1], m[2], key, sub
    m = re.fullmatch(r"(F?)!([\w-]+)!([\w,-]+)", p.fragment)
    if m:
        return ("folder" if m[1] else "file"), m[2], m[3], None
    raise FetchError("Mega: the link has no key (the part after #). Copy the full link.")


def mega_file_keys(raw):
    """AES key and CTR nonce from a file's 256-bit key."""
    try:
        a = struct.unpack(">8I", raw)
    except struct.error:
        raise FetchError("Mega: the key in the link is damaged.")
    aes = struct.pack(">4I", a[0] ^ a[4], a[1] ^ a[5], a[2] ^ a[6], a[3] ^ a[7])
    return aes, struct.pack(">4I", a[4], a[5], 0, 0)


def mega_name(at, aes):
    from cryptography.hazmat.primitives.ciphers import modes
    cipher, algo = _aes(aes)
    dec = cipher(algo, modes.CBC(bytes(16))).decryptor()
    raw = dec.update(_b64(at)) + dec.finalize()
    if not raw.startswith(b"MEGA{"):
        raise FetchError("Mega: the key in the link is wrong.")
    return json.loads(raw[4:].rstrip(b"\0").decode()).get("n")


def _mega_call(api, command, cfg):
    answer = _json(fetch_bytes(api, cfg, method="POST", body=json.dumps([command]).encode())[0], "Mega")
    info = answer[0] if isinstance(answer, list) and answer else answer
    if isinstance(info, int):
        raise FetchError(MEGA_ERRORS.get(info, f"Mega error {info}."))
    if not isinstance(info, dict):
        raise FetchError("Mega sent an unexpected answer.")
    return info


def _mega_download(api, command, aes, nonce, cfg):
    from cryptography.hazmat.primitives.ciphers import modes
    info = _mega_call(api, dict(command, a="g", g=1, ssl=1), cfg)
    if "g" not in info:
        raise FetchError("Mega: the file is not available.")
    cipher, algo = _aes(aes)
    # shortcut: the file's MAC isn't checked (a broken download can't be told from a good one); add it if that matters.
    return info, cipher(algo, modes.CTR(nonce)).decryptor().update


def _mega(url, cfg):
    kind, handle, key, sub = mega_parts(url)
    if kind == "folder":
        return _mega_folder(handle, key, sub, cfg)
    aes, nonce = mega_file_keys(_b64(key))
    info, decrypt = _mega_download(MEGA_API, {"p": handle}, aes, nonce, cfg)
    return Source(info["g"], mega_name(info["at"], aes), decrypt)


def _mega_folder(handle, key, sub, cfg):
    from cryptography.hazmat.primitives.ciphers import modes
    master = _b64(key)
    if len(master) != 16:
        raise FetchError("Mega: the key in the link is damaged.")
    cipher, algo = _aes(master)
    api = f"{MEGA_API}&n={handle}"
    nodes = {}
    for n in _mega_call(api, {"a": "f", "c": 1, "r": 1, "ca": 1}, cfg).get("f", []):
        keys = dict(k.split(":", 1) for k in n.get("k", "").split("/") if ":" in k)
        enc = keys.get(handle) or next(iter(keys.values()), None)
        if not enc or n.get("t") not in (0, 1):
            continue
        dec = cipher(algo, modes.ECB()).decryptor()
        enc = _b64(enc)
        raw = dec.update(enc[:len(enc) // 16 * 16]) + dec.finalize()
        aes, nonce = mega_file_keys(raw[:32]) if n["t"] == 0 else (raw[:16], None)
        nodes[n["h"]] = dict(n, name=mega_name(n["a"], aes), aes=aes, nonce=nonce)
    top = sub or next((h for h, n in nodes.items() if n["t"] == 1 and n.get("p") not in nodes), None)
    if top not in nodes:
        raise FetchError("Mega: the folder is not available.")

    def path(n):  # path under top, or None if n is elsewhere
        parts = []
        while n["h"] != top:
            parts.append(n["name"])
            n = nodes.get(n.get("p"))
            if n is None:
                return None
        return "/".join(reversed(parts))
    files = []
    for n in nodes.values():
        p = path(n) if n["t"] == 0 else None
        if p:
            def get(n=n):
                info, decrypt = _mega_download(api, {"n": n["h"]}, n["aes"], n["nonce"], cfg)
                return Source(info["g"], decrypt=decrypt)
            files.append((p, n.get("s") or 0, get))
    return Source(None, f"{nodes[top]['name']}.zip", files=sorted(files, key=lambda f: f[0]))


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


def _mediafire_file(url, cfg):
    link = mediafire_link(fetch_bytes(url, cfg)[0])
    if not _host(link).endswith("mediafire.com"):
        raise FetchError("MediaFire: unexpected download link.")
    return Source(link, html_error=NOT_PUBLIC)


def _mediafire_folder(key, cfg):
    def call(action, **query):
        url = f"https://www.mediafire.com/api/1.5/folder/{action}.php?{urlencode(dict(query, response_format='json'))}"
        answer = _json(fetch_bytes(url, cfg)[0], "MediaFire").get("response", {})
        if answer.get("result") != "Success":
            raise FetchError("MediaFire: the folder is not available.")
        return answer
    files = []

    def walk(key, prefix, depth):
        if depth > 20 or len(files) > MAX_FOLDER_FILES:
            raise FetchError("The folder is too big (more than 5000 files or 20 levels).")
        for kind in ("files", "folders"):
            chunk = 1
            while True:
                content = call("get_content", folder_key=key, content_type=kind, chunk=chunk)["folder_content"]
                for item in content.get(kind, []):
                    if kind == "files":
                        link = item["links"]["normal_download"]
                        files.append((prefix + item["filename"], int(item.get("size") or 0),
                                      lambda link=link: _mediafire_file(link, cfg)))
                    else:
                        walk(item["folderkey"], f"{prefix}{item['name']}/", depth + 1)
                if content.get("more_chunks") != "yes":
                    break
                chunk += 1
    try:
        name = call("get_info", folder_key=key)["folder_info"]["name"]
        walk(key, "", 0)
    except (KeyError, TypeError, ValueError):
        raise FetchError("MediaFire sent an unexpected answer.")
    return Source(None, f"{name}.zip", files=files)


def _mediafire(url, cfg):
    m = re.match(r"/folder/(\w+)", urlsplit(url).path)
    return _mediafire_folder(m[1], cfg) if m else _mediafire_file(url, cfg)


def _dropbox(url, cfg):  # a folder link (/scl/fo/) with dl=1 is a ZIP made by Dropbox
    p = urlsplit(url)
    query = {k: v for k, v in parse_qs(p.query).items() if k != "dl"}
    query["dl"] = ["1"]
    return Source(urlunsplit((p.scheme, p.netloc, p.path, urlencode(query, doseq=True), "")), html_error=NOT_PUBLIC)


def _picofile(url, cfg):  # the page's "get download link" button: an empty POST answers the direct link
    m = re.match(r"/f/(\w+)", urlsplit(url).path)
    if not m:
        raise FetchError("Picofile: no file id in the link.")
    try:
        data = fetch_bytes(f"https://www.picofile.com/api/f/{m[1]}/generate-link", cfg, method="POST", body=b"")[0]
    except FetchError as e:
        if str(e) == "HTTP 404":
            raise FetchError("Picofile: the file was not found (deleted?).")
        raise
    link = _json(data, "Picofile").get("url") or ""
    if not _host(link).endswith("picofile.com"):
        raise FetchError("Picofile sent an unexpected answer.")
    return Source(link, html_error=NOT_PUBLIC)


HOSTS = {"mega.nz": _mega, "mega.co.nz": _mega,
         "drive.google.com": _drive, "drive.usercontent.google.com": _drive,
         "mediafire.com": _mediafire, "dropbox.com": _dropbox, "picofile.com": _picofile}


def resolve(url, cfg):
    """Source for url: a known host's share link becomes its direct download; anything else stays as it is."""
    handler = HOSTS.get(_host(url))
    return handler(url, cfg) if handler else Source(url)


def _zip_path(path, seen):
    parts = [clean_name(p) for p in path.replace("\\", "/").split("/") if p.strip() not in ("", ".", "..")]
    name = "/".join(p for p in parts if p) or "file"
    stem, dot, ext = name.rpartition(".") if "." in name.rsplit("/", 1)[-1] else (name, "", "")
    n = 1
    while name in seen:
        n += 1
        name = f"{stem} ({n}){dot}{ext}"
    seen.add(name)
    return name


def fetch_zip(src, f, cfg, progress=None):
    """Download a folder's files one by one into a ZIP written to the open file f (stored, not
    compressed: mostly media). One size limit and one deadline for the whole folder."""
    if not src.files:
        raise FetchError("The folder is empty.")
    total = sum(size for _, size, _ in src.files) or None
    deadline = time.monotonic() + cfg["FETCH_TOTAL_TIMEOUT"]
    done, seen = 0, set()
    with zipfile.ZipFile(f, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
        for path, _size, get in src.files:
            item = get()
            with z.open(_zip_path(path, seen), "w", force_zip64=True) as out:
                _name, n, ctype = fetch_into(item.url, out, cfg, progress and (lambda d, _t: progress(d, total)),
                                             item.decrypt, done, deadline)
            if item.html_error and ctype.startswith("text/html"):
                raise FetchError(item.html_error)
            done += n
    return done
