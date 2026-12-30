"""Downloads from Cloud replies. No network access occurs while rendering."""

import base64
from dataclasses import dataclass
import http.client
import ipaddress
import json
import mimetypes
from pathlib import Path, PurePosixPath
import re
import socket
import tempfile
from urllib.parse import quote, unquote, unquote_to_bytes, urlencode, urljoin, urlsplit

@dataclass(frozen=True)
class FileLink:
    name: str
    source: str
    kind: str


_LINK = re.compile(
    r'\[([^\]\n]*)\]\(\s*(?:<([^>\n]+)>|((?:https://|sandbox:/|data:|file-service://|/mnt/data/)'
    r'(?:[^()\n]|\([^()\n]*\))*))\s*\)'
    r'|(?<![\w/])((?:https://|sandbox:/|file-service://|/mnt/data/)[^\s<>"\x60\]]+)', re.I)


def file_links(text):
    """Find downloadable Markdown links and bare file URLs outside code fences."""
    seen = set()
    for block in re.split(r'(?m)^\x60{3}[^\n]*\n?', text)[::2]:
        for match in _LINK.finditer(block):
            caption, angle, link, bare = match.groups()
            raw = angle or link or bare.rstrip(".,;:!?)")
            raw = re.sub(r'\s+["\x27][^"\x27]*["\x27]$', '', raw.strip())
            if raw in seen or any(ord(c) < 32 for c in raw):
                continue
            seen.add(raw)
            if raw.lower().startswith("data:") and "," in raw:
                mime = raw[5:].partition(",")[0].split(";")[0]
                ext = mimetypes.guess_extension(mime) or ".bin"
                yield FileLink(_name(caption if PurePosixPath(caption or "").suffix else "download" + ext), raw, "data")
                continue
            if raw.startswith("sandbox://mnt/data/"):
                raw = "sandbox:/mnt/data/" + raw[len("sandbox://mnt/data/"):]
            try:
                url = urlsplit(raw)
                host = url.hostname
            except ValueError:
                continue
            path = unquote(url.path)
            name = PurePosixPath(path).name
            if url.scheme == "https" and host and not url.username:
                if not (PurePosixPath(name).suffix or PurePosixPath(caption or "").suffix
                        or re.search(r"download|attachment|/files/|/artifacts/|/estuary/|[?&]sig=", raw, re.I)
                        or re.search(r"download|indir|télécharger|скачать", caption or "", re.I)):
                    continue
                if not PurePosixPath(name).suffix and PurePosixPath(caption or "").suffix:
                    name = caption
                yield FileLink(_name(name), raw, "https")
            elif url.scheme == "file-service" and re.fullmatch(r'file[-_][\w-]+', url.netloc):
                yield FileLink(_name(caption or url.netloc), url.netloc, "file")
            elif (url.scheme in ("sandbox", "") and not url.netloc and path.startswith("/")
                  and ".." not in path.split("/") and name and not re.search(r'[\x00-\x1f\\]', path)):
                yield FileLink(_name(name), path, "sandbox")


def _name(name):
    name = re.sub(r'[/\\\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', "_", name).strip(" .")
    return name.encode("utf-8")[:220].decode("utf-8", "ignore") or "download"


class _PublicHTTPS(http.client.HTTPSConnection):
    def connect(self):
        # Connect to the validated address, retaining the hostname for TLS.
        for family, kind, proto, _, address in socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM):
            ip = ipaddress.ip_address(address[0])
            if not ip.is_global or ip.is_multicast:
                continue
            sock = socket.socket(family, kind, proto)
            try:
                sock.settimeout(self.timeout)
                sock.connect(address)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except OSError:
                sock.close()
        raise OSError("No public HTTPS connection")


def _download(item, thread_id, message_id, account, token, output):
    if item.kind == "data":
        header, data = item.source.split(",", 1)
        data = unquote_to_bytes(data)
        output.write(base64.b64decode(data, validate=True) if header.lower().endswith(";base64") else data)
        return

    protected = item.kind in ("sandbox", "file")
    if item.kind == "sandbox":
        query = urlencode({"message_id": message_id, "sandbox_path": item.source, "download_intent": "true"})
        url = f"https://chatgpt.com/backend-api/conversation/{quote(thread_id, safe='')}/interpreter/download?{query}"
    elif item.kind == "file":
        url = "https://chatgpt.com/backend-api/files/download/" + quote(item.source, safe="")
    else:
        url = item.source

    for hop in range(7):
        target = urlsplit(url)
        if target.scheme != "https" or not target.hostname or target.username is not None or target.password is not None:
            raise ValueError("Invalid download address")
        headers = {"Accept-Encoding": "identity", "User-Agent": "NexCLI"}
        # Only the fixed first-party resolver receives the current sign-in.
        # Never forward credentials to a provided link, signed URL or redirect.
        resolver = protected and hop == 0
        if resolver:
            if not token or target.netloc != "chatgpt.com":
                raise ValueError("No Cloud session")
            headers.update({"Authorization": "Bearer " + token, "ChatGPT-Account-ID": account})
        path = quote(target.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if target.query:
            path += "?" + quote(target.query, safe="/%?:@!$&'()*+,;=-._~")
        conn = _PublicHTTPS(target.hostname.encode("idna").decode(), target.port or 443, timeout=35)
        try:
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                url = urljoin(url, response.getheader("Location"))
                continue
            if response.status != 200:
                raise OSError("Download unavailable")
            mime = response.headers.get_content_type()
            attachment = response.headers.get_content_disposition() == "attachment"
            if resolver and mime == "application/json" and not attachment:
                info = json.loads(response.read(131072))
                url = info.get("download_url") if isinstance(info, dict) else None
                if not isinstance(url, str) or not url.startswith("https://"):
                    raise ValueError("Missing download link")
                continue
            if mime == "text/html" and not attachment and not item.name.lower().endswith((".html", ".htm")):
                raise ValueError("Expected a file")
            expected = response.length
            while chunk := response.read(128 * 1024):
                output.write(chunk)
            if expected is not None and output.tell() != expected:
                raise OSError("Incomplete download")
            return
        finally:
            conn.close()
    raise OSError("Too many redirects")


def stage_download(item, destination, thread_id, message_id, account, token):
    """Keep partial data private until the UI rechecks the active session."""
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".nexcli-", delete=False) as output:
        pending = Path(output.name)
        try:
            _download(item, thread_id, message_id, account, token, output)
            output.flush()
        except BaseException:
            pending.unlink(missing_ok=True)
            raise
    return pending
