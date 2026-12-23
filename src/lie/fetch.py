"""Retrieve one explicitly selected public HTTPS research document."""

import http.client
import ipaddress
import re
import socket
import ssl
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import quote, urlsplit

MAX_BYTES = 1024 * 1024
TIMEOUT = 12.0


@dataclass(frozen=True)
class Document:
    title: str
    text: str
    url: str


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host: str, address: str, timeout: float):
        super().__init__(host, port=443, timeout=timeout)
        self.address = address
        self.tls = ssl.create_default_context()

    def connect(self) -> None:
        raw = socket.create_connection((self.address, 443), timeout=self.timeout)
        try:
            self.sock = self.tls.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


class _ReadableHTML(HTMLParser):
    BLOCKS = {"p", "div", "li", "br", "article", "section", "tr", "pre"} | {
        f"h{level}" for level in range(1, 7)
    }
    HIDDEN = {"script", "style", "template", "svg", "noscript", "head", "nav", "footer"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden: list[str] = []
        self.in_title = False
        self.title: list[str] = []
        self.body: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        if tag in self.HIDDEN:
            self.hidden.append(tag)
        if tag in self.BLOCKS and not self.hidden:
            self.body.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()
        if tag in self.BLOCKS and not self.hidden:
            self.body.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data)
        if not self.hidden:
            self.body.append(re.sub(r"\s+", " ", data))


def _public_addresses(host: str) -> list[str]:
    records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(record[4][0] for record in records))
    if not addresses:
        raise ValueError("No public address was found")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError("Research retrieval requires public addresses")
    return addresses


def fetch_document(url: str) -> Document:
    if len(url) > 2048 or any(
        character.isspace() or ord(character) < 32 for character in url
    ):
        raise ValueError("Invalid research URL")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or "%" in parsed.netloc
        or "\\" in url
    ):
        raise ValueError("Use a public HTTPS URL without credentials")
    host = parsed.hostname.encode("idna").decode("ascii")
    addresses = _public_addresses(host)
    target = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parsed.query:
        target += "?" + quote(parsed.query, safe="/?%:@!$&'()*+,;=-._~")
    deadline = time.monotonic() + TIMEOUT
    response = None
    connection = None
    for address in addresses[:3]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        connection = _PinnedHTTPS(host, address, remaining)
        try:
            connection.request(
                "GET",
                target,
                headers={
                    "Accept": "text/html, text/plain",
                    "Accept-Encoding": "identity",
                    "User-Agent": "LocalIntelligenceEngine/0.1",
                },
            )
            response = connection.getresponse()
            break
        except OSError:
            connection.close()
    if response is None or connection is None:
        raise ValueError("Could not retrieve the public HTTPS document")
    try:
        if response.status != 200:
            raise ValueError(
                f"Expected a direct document URL, received HTTP {response.status}"
            )
        kind = response.headers.get_content_type()
        if kind not in {"text/plain", "text/html"}:
            raise ValueError("Research retrieval supports plain text and HTML")
        if response.headers.get("Content-Encoding", "identity") != "identity":
            raise ValueError("Compressed responses are unsupported")
        body = bytearray()
        while time.monotonic() < deadline:
            chunk = response.read1(min(16384, MAX_BYTES + 1 - len(body)))
            if not chunk:
                break
            body.extend(chunk)
            if len(body) > MAX_BYTES:
                raise ValueError("Research document exceeds one MiB")
        else:
            raise ValueError("Research retrieval timed out")
    finally:
        response.close()
        connection.close()
    text = body.decode(
        response.headers.get_content_charset() or "utf-8", errors="replace"
    )
    title = host
    if kind == "text/html":
        parser = _ReadableHTML()
        parser.feed(text)
        parser.close()
        title = " ".join("".join(parser.title).split())[:500] or host
        text = "\n".join(
            line.strip() for line in "".join(parser.body).splitlines() if line.strip()
        )
    if not text.strip():
        raise ValueError("Document contains no readable source text")
    return Document(title, text, parsed._replace(fragment="").geturl())
