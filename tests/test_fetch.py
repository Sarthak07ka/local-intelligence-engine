import socket

import pytest

from lie.fetch import _public_addresses, _ReadableHTML, fetch_document


@pytest.mark.parametrize(
    "url", ["http://example.org", "https://user@example.org", "https://example.org:80"]
)
def test_rejects_unsupported_research_urls(url):
    with pytest.raises(ValueError, match="public HTTPS"):
        fetch_document(url)


def test_rejects_local_address_before_connection(monkeypatch):
    def resolve(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with pytest.raises(ValueError, match="public addresses"):
        _public_addresses("example.org")


def test_extracts_readable_text_without_scripts():
    html = _ReadableHTML()
    html.feed(
        "<html><head><title>Test</title><script>hide()</script></head>"
        "<body><h1>Facts</h1><p>A &amp; B</p></body></html>"
    )
    assert "".join(html.title) == "Test"
    assert "hide()" not in "".join(html.body)
    assert "A & B" in "".join(html.body)
