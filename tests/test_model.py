"""Tests for the deterministic fixture and local Ollama model adapters."""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from unittest import mock

# The project uses a src/ layout and this milestone adds no packaging metadata.
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from pydantic import ValidationError  # noqa: E402

from lie.model import (  # noqa: E402
    DEFAULT_BASE_URL,
    DEFAULT_TIMEOUT,
    MAX_RESPONSE_BYTES,
    MAX_TIMEOUT,
    FixtureModel,
    Model,
    ModelError,
    OllamaModel,
    Proposal,
)

BUGGY_CALCULATOR = (
    "def add(a: int, b: int) -> int:\n"
    '    """Return the sum of two integers."""\n'
    "    return a - b\n"
)
FIXED_CALCULATOR = BUGGY_CALCULATOR.replace("return a - b", "return a + b")
VALID_PROPOSAL: dict[str, Any] = {
    "plan": "Replace subtraction with addition in calculator.py.",
    "hypothesis": "The add function subtracts instead of adding.",
    "edits": {"calculator.py": FIXED_CALCULATOR},
}


class StubRequest:
    def __init__(self, method: str, path: str, headers: Any, body: bytes) -> None:
        self.method = method
        self.path = path
        self.headers = {key.lower(): value for key, value in headers.items()}
        self.body = body
        try:
            self.json = json.loads(body.decode("utf-8")) if body else None
        except Exception:
            self.json = None


class StubReply:
    def __init__(
        self,
        status: int = 200,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        *,
        delay: float = 0.0,
        send_content_length: bool = True,
    ) -> None:
        self.status = status
        self.body = body
        self.headers = headers or {}
        self.delay = delay
        self.send_content_length = send_content_length


def json_reply(
    payload: Any,
    status: int = 200,
    headers: dict[str, str] | None = None,
    *,
    delay: float = 0.0,
) -> StubReply:
    reply_headers = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        reply_headers.update(headers)
    return StubReply(
        status=status,
        body=json.dumps(payload).encode("utf-8"),
        headers=reply_headers,
        delay=delay,
    )


def generate_reply(proposal: Any = None, **envelope: Any) -> StubReply:
    proposal = VALID_PROPOSAL if proposal is None else proposal
    payload = {
        "model": "test-model",
        "created_at": "2026-01-01T00:00:00Z",
        "response": json.dumps(proposal),
        "done": True,
        "done_reason": "stop",
    }
    payload.update(envelope)
    return json_reply(payload)


class _QuietHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Timeout/oversize tests intentionally make the client hang up early.
        pass


class StubServer:
    """Tiny loopback HTTP server whose response is produced by a test callback."""

    def __init__(self, responder: Callable[[StubRequest], StubReply]) -> None:
        self._responder = responder
        self.requests: list[StubRequest] = []
        self._server: _QuietHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "StubServer":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def _handle(self) -> None:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = 0
                body = self.rfile.read(length) if length > 0 else b""
                record = StubRequest(self.command, self.path, self.headers, body)
                outer.requests.append(record)
                try:
                    reply = outer._responder(record)
                except Exception:
                    reply = StubReply(500, b'{"error":"stub responder failed"}')
                try:
                    if reply.delay:
                        time.sleep(reply.delay)
                    headers = dict(reply.headers)
                    if (
                        reply.send_content_length
                        and not any(key.lower() == "content-length" for key in headers)
                    ):
                        headers["Content-Length"] = str(len(reply.body))
                    self.send_response(reply.status)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.end_headers()
                    if reply.body:
                        self.wfile.write(reply.body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            do_POST = _handle
            do_GET = _handle

        server = _QuietHTTPServer(("127.0.0.1", 0), Handler)
        self._server = server
        self.port = int(server.server_address[1])
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _propose_files() -> dict[str, str]:
    return {
        "calculator.py": BUGGY_CALCULATOR,
        "README.md": "# Calculator\n",
    }


class ProposalTests(unittest.TestCase):
    def test_valid_proposal_exposes_shared_fields(self) -> None:
        proposal = Proposal.model_validate(VALID_PROPOSAL)
        self.assertEqual(proposal.plan, VALID_PROPOSAL["plan"])
        self.assertEqual(proposal.hypothesis, VALID_PROPOSAL["hypothesis"])
        self.assertEqual(proposal.edits, VALID_PROPOSAL["edits"])
        self.assertEqual(set(Proposal.model_fields), {"plan", "hypothesis", "edits"})

    def test_json_schema_is_strict_about_required_fields_and_extras(self) -> None:
        schema = Proposal.model_json_schema()
        self.assertIs(schema["additionalProperties"], False)
        self.assertEqual(set(schema["required"]), {"plan", "hypothesis", "edits"})
        self.assertEqual(
            schema["properties"]["edits"]["additionalProperties"], {"type": "string"}
        )

    def test_proposal_rejects_invalid_shapes_and_types(self) -> None:
        invalid_payloads = [
            {"hypothesis": "h", "edits": {}},
            {"plan": "p", "edits": {}},
            {"plan": "p", "hypothesis": "h"},
            {**VALID_PROPOSAL, "extra": "not allowed"},
            {"plan": "p", "hypothesis": "h", "edits": []},
            {"plan": "p", "hypothesis": "h", "edits": {"calculator.py": 1}},
            {"plan": 123, "hypothesis": "h", "edits": {}},
            {"plan": "p", "hypothesis": None, "edits": {}},
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ValidationError):
                    Proposal.model_validate(payload)
                with self.assertRaises(ValidationError):
                    Proposal.model_validate_json(json.dumps(payload))

    def test_proposal_rejects_malformed_json(self) -> None:
        with self.assertRaises(ValidationError):
            Proposal.model_validate_json('{"plan": "p", "hypothesis": "h", "edits": ')

    def test_adapters_implement_model_protocol(self) -> None:
        self.assertIsInstance(FixtureModel(), Model)
        self.assertIsInstance(OllamaModel("test-model"), Model)


class FixtureModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.model = FixtureModel()

    def test_repairs_exact_fixture_bug_in_calculator_py(self) -> None:
        proposal = self.model.propose("Fix add", _propose_files(), "assert add(2, 3) == 5")
        self.assertIsInstance(proposal, Proposal)
        self.assertEqual(proposal.edits, {"calculator.py": FIXED_CALCULATOR})
        self.assertTrue(proposal.plan)
        self.assertTrue(proposal.hypothesis)
        self.assertIn("calculator.py", proposal.plan)
        self.assertNotIn("README.md", proposal.edits)

        namespace: dict[str, Any] = {}
        exec(proposal.edits["calculator.py"], namespace)
        self.assertEqual(namespace["add"](2, 3), 5)

    def test_is_deterministic_and_ignores_goal_and_failure_text(self) -> None:
        first = self.model.propose("Fix add", _propose_files(), "failure one")
        second = self.model.propose("Something else", _propose_files(), "failure two")
        self.assertEqual(first, second)
        self.assertEqual(first.model_dump(), second.model_dump())

    def test_preserves_indentation_and_crlf_while_replacing_bug(self) -> None:
        source = "def add(a, b):\r\n\treturn a - b  \r\n\r\n# end\r\n"
        expected = "def add(a, b):\r\n\treturn a + b  \r\n\r\n# end\r\n"
        proposal = self.model.propose("g", {"calculator.py": source}, "f")
        self.assertEqual(proposal.edits, {"calculator.py": expected})

    def test_replaces_all_exact_bug_lines_in_the_file(self) -> None:
        source = (
            "def add(a, b):\n"
            "    return a - b\n\n"
            "def add_again(a, b):\n"
            "  return a - b\n"
        )
        expected = source.replace("return a - b", "return a + b")
        proposal = self.model.propose("g", {"calculator.py": source}, "f")
        self.assertEqual(proposal.edits, {"calculator.py": expected})

    def test_repairs_unique_nested_calculator_path(self) -> None:
        files = {"src/calculator.py": "def add(a, b):\n    return a - b\n"}
        proposal = self.model.propose("g", files, "f")
        self.assertEqual(
            proposal.edits,
            {"src/calculator.py": "def add(a, b):\n    return a + b\n"},
        )

    def test_prefers_top_level_calculator_when_nested_also_present(self) -> None:
        files = {
            "src/calculator.py": "def add(a, b):\n    return a - b\n",
            "calculator.py": BUGGY_CALCULATOR,
        }
        proposal = self.model.propose("g", files, "f")
        self.assertEqual(proposal.edits, {"calculator.py": FIXED_CALCULATOR})

    def test_makes_no_edits_when_exact_bug_is_absent(self) -> None:
        no_bug_cases = [
            {"calculator.py": FIXED_CALCULATOR},
            {"calculator.py": "def add(a, b):\n    return a * b\n"},
            {"calculator.py": "def add(a, b):\n    return a - b + c\n"},
            {"calculator.py": "def add(a, b):\n    return a - b  # comment\n"},
            {"calculator.py": "def add(a, b):\n    x = a - b\n    return x\n"},
            {"README.md": BUGGY_CALCULATOR},
            {"other.py": BUGGY_CALCULATOR},
            {},
        ]
        for files in no_bug_cases:
            with self.subTest(files=files):
                proposal = self.model.propose("Fix add", files, "failed")
                self.assertEqual(proposal.edits, {})
                self.assertTrue(proposal.plan)
                self.assertTrue(proposal.hypothesis)

    def test_makes_no_edits_when_nested_calculator_path_is_ambiguous(self) -> None:
        files = {
            "one/calculator.py": BUGGY_CALCULATOR,
            "two/calculator.py": BUGGY_CALCULATOR,
        }
        proposal = self.model.propose("Fix add", files, "failed")
        self.assertEqual(proposal.edits, {})

    def test_rejects_non_string_file_inputs(self) -> None:
        with self.assertRaises(TypeError):
            self.model.propose("g", {"calculator.py": b"bytes"}, "f")  # type: ignore[dict-item]
        with self.assertRaises(TypeError):
            self.model.propose("g", ["calculator.py"], "f")  # type: ignore[arg-type]


class OllamaModelTests(unittest.TestCase):
    def test_defaults_to_loopback_ollama_endpoint(self) -> None:
        self.assertEqual(DEFAULT_BASE_URL, "http://127.0.0.1:11434")
        model = OllamaModel("llama3.2:1b")
        self.assertEqual(model.model, "llama3.2:1b")
        self.assertEqual(model.base_url, DEFAULT_BASE_URL)
        self.assertEqual(model.timeout, DEFAULT_TIMEOUT)

    def test_accepts_and_normalizes_only_loopback_endpoints(self) -> None:
        accepted = {
            "http://127.0.0.1:11434": "http://127.0.0.1:11434",
            "http://127.0.0.1:11434/": "http://127.0.0.1:11434",
            "HTTP://LOCALHOST:11434": "http://localhost:11434",
            "https://127.0.0.1:8443/": "https://127.0.0.1:8443",
            "http://[::1]:11434": "http://[::1]:11434",
            "http://127.0.0.1": "http://127.0.0.1",
        }
        for base_url, expected in accepted.items():
            with self.subTest(base_url=base_url):
                self.assertEqual(OllamaModel("m", base_url=base_url).base_url, expected)

    def test_rejects_non_local_or_malformed_endpoints(self) -> None:
        rejected = [
            "",
            "   ",
            " http://127.0.0.1:11434",
            "http://127.0.0.1:11434 ",
            "http://127.0.0.1:11434\n",
            "http://example.com:11434",
            "https://api.example.com",
            "http://127.0.0.1.evil.example:11434",
            "http://localhost.evil.example:11434",
            "http://localhost.:11434",
            "http://0.0.0.0:11434",
            "http://127.0.0.2:11434",
            "http://127.1:11434",
            "http://[::ffff:127.0.0.1]:11434",
            "http://[::1%25lo0]:11434",
            "http://2130706433:11434",
            "ftp://127.0.0.1:11434",
            "file:///etc/passwd",
            "gopher://127.0.0.1:11434",
            "http://user:pass@127.0.0.1:11434",
            "http://@127.0.0.1:11434",
            "http://127.0.0.1:11434\\@evil.example",
            "http://127.0.0.1:11434/api",
            "http://127.0.0.1:11434//",
            "http://127.0.0.1:11434?x=1",
            "http://127.0.0.1:11434#frag",
            "http://127.0.0.1:0",
            "http://127.0.0.1:65536",
            "http://127.0.0.1:notaport",
            "http://127.0.0.1%2f.evil.example:11434",
        ]
        for base_url in rejected:
            with self.subTest(base_url=base_url):
                with self.assertRaises(ValueError):
                    OllamaModel("m", base_url=base_url)

    def test_rejects_invalid_model_names(self) -> None:
        for name in ["", "   ", "bad\nname", "bad name", None, 7]:
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    OllamaModel(name)  # type: ignore[arg-type]

    def test_rejects_invalid_timeouts(self) -> None:
        for timeout in [0, -1, float("nan"), float("inf"), True, "5", None, MAX_TIMEOUT + 1]:
            with self.subTest(timeout=timeout):
                with self.assertRaises(ValueError):
                    OllamaModel("m", timeout=timeout)  # type: ignore[arg-type]
        self.assertEqual(OllamaModel("m", timeout=MAX_TIMEOUT).timeout, float(MAX_TIMEOUT))

    def test_posts_official_generate_request_and_validates_response(self) -> None:
        server_holder: list[StubServer] = []

        def responder(request: StubRequest) -> StubReply:
            return generate_reply()

        with StubServer(responder) as server:
            server_holder.append(server)
            model = OllamaModel("test-model", base_url=server.base_url, timeout=5)
            goal = "Make add return the sum of a and b."
            failure = "assert add(2, 3) == 5"
            proposal = model.propose(goal, _propose_files(), failure)

        self.assertEqual(proposal, Proposal.model_validate(VALID_PROPOSAL))
        self.assertEqual(len(server.requests), 1)
        request = server.requests[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.path, "/api/generate")
        self.assertEqual(request.headers.get("content-type"), "application/json")
        self.assertEqual(request.headers.get("accept"), "application/json")
        self.assertNotIn("authorization", request.headers)
        self.assertNotIn("proxy-authorization", request.headers)
        self.assertNotIn("cookie", request.headers)

        body = request.json
        self.assertIsInstance(body, dict)
        self.assertEqual(set(body), {"model", "prompt", "stream", "format"})
        self.assertEqual(body["model"], "test-model")
        self.assertIs(body["stream"], False)
        self.assertEqual(body["format"], Proposal.model_json_schema())
        self.assertIs(body["format"]["additionalProperties"], False)

        prompt = body["prompt"]
        self.assertIn(goal, prompt)
        self.assertIn(failure, prompt)
        self.assertIn(json.dumps("calculator.py"), prompt)
        self.assertIn(json.dumps(BUGGY_CALCULATOR), prompt)
        self.assertIn(json.dumps("README.md"), prompt)
        self.assertIn("untrusted", prompt)

    def test_sends_large_file_contents_as_json_in_prompt(self) -> None:
        special = 'def add(a, b):\n    return a - b  # "quoted" \\ path\n'
        files = {"calculator.py": special, "notes.txt": "line1\nline2"}

        with StubServer(lambda request: generate_reply()) as server:
            OllamaModel("m", base_url=server.base_url).propose("g", files, "f")

        prompt = server.requests[0].json["prompt"]
        payload_text = prompt.split("Input JSON:\n", 1)[1]
        bundled = json.loads(payload_text)
        self.assertEqual(bundled, {"goal": "g", "failure": "f", "files": files})

    def test_ignores_environment_proxies_and_connects_directly(self) -> None:
        with StubServer(lambda request: generate_reply()) as target:
            with StubServer(lambda request: json_reply({"unexpected": True})) as trap:
                proxy_url = f"http://127.0.0.1:{trap.port}"
                proxy_env = {
                    "HTTP_PROXY": proxy_url,
                    "http_proxy": proxy_url,
                    "HTTPS_PROXY": proxy_url,
                    "https_proxy": proxy_url,
                    "ALL_PROXY": proxy_url,
                    "all_proxy": proxy_url,
                    "NO_PROXY": "",
                    "no_proxy": "",
                }
                with mock.patch.dict(os.environ, proxy_env, clear=False):
                    proposal = OllamaModel(
                        "test-model", base_url=target.base_url, timeout=5
                    ).propose("Fix add", _propose_files(), "failed")

        self.assertEqual(proposal, Proposal.model_validate(VALID_PROPOSAL))
        self.assertEqual(len(target.requests), 1)
        self.assertEqual(trap.requests, [])

    def test_rejects_redirects_without_following_them(self) -> None:
        redirect_statuses = [301, 302, 303, 307, 308]
        for status in redirect_statuses:
            with self.subTest(status=status):
                with StubServer(lambda request: generate_reply()) as target:
                    location = f"{target.base_url}/api/generate"
                    with StubServer(
                        lambda request, code=status, loc=location: StubReply(
                            code, b"", {"Location": loc}
                        )
                    ) as source:
                        model = OllamaModel(
                            "test-model", base_url=source.base_url, timeout=5
                        )
                        with self.assertRaisesRegex(ModelError, "redirect"):
                            model.propose("Fix add", _propose_files(), "failed")
                self.assertEqual(len(source.requests), 1)
                self.assertEqual(target.requests, [])

    def test_rejects_invalid_generate_envelopes_and_proposals(self) -> None:
        valid_json = json.dumps(VALID_PROPOSAL)
        invalid_bodies: list[tuple[str, bytes]] = [
            ("non-utf8", b"\xff\xfe\x00"),
            ("not-json", b"<html>not json</html>"),
            ("json-array", b"[]"),
            ("json-null", b"null"),
            ("missing-response", json.dumps({"done": True}).encode()),
            ("response-not-string", json.dumps({"done": True, "response": 123}).encode()),
            ("empty-response", json.dumps({"done": True, "response": "   "}).encode()),
            ("done-false", json.dumps({"done": False, "response": valid_json}).encode()),
            ("done-missing", json.dumps({"response": valid_json}).encode()),
            ("error-envelope", json.dumps({"error": "model failed"}).encode()),
            (
                "generated-not-json",
                json.dumps({"done": True, "response": "not json"}).encode(),
            ),
            (
                "generated-array",
                json.dumps({"done": True, "response": "[]"}).encode(),
            ),
            (
                "generated-null",
                json.dumps({"done": True, "response": "null"}).encode(),
            ),
            (
                "generated-fenced",
                json.dumps({"done": True, "response": f"```json\n{valid_json}\n```"}).encode(),
            ),
            (
                "proposal-missing-field",
                json.dumps(
                    {"done": True, "response": json.dumps({"plan": "p", "edits": {}})}
                ).encode(),
            ),
            (
                "proposal-extra-field",
                json.dumps(
                    {
                        "done": True,
                        "response": json.dumps({**VALID_PROPOSAL, "extra": "x"}),
                    }
                ).encode(),
            ),
            (
                "proposal-wrong-edit-type",
                json.dumps(
                    {
                        "done": True,
                        "response": json.dumps(
                            {
                                "plan": "p",
                                "hypothesis": "h",
                                "edits": {"calculator.py": 1},
                            }
                        ),
                    }
                ).encode(),
            ),
        ]
        for name, body in invalid_bodies:
            with self.subTest(case=name):
                reply = StubReply(200, body, {"Content-Type": "application/json"})
                with StubServer(lambda request, reply=reply: reply) as server:
                    model = OllamaModel("m", base_url=server.base_url, timeout=2)
                    with self.assertRaises(ModelError):
                        model.propose("g", _propose_files(), "f")

    def test_invalid_proposal_keeps_pydantic_validation_as_cause(self) -> None:
        with StubServer(
            lambda request: generate_reply({"plan": "p", "hypothesis": "h"})
        ) as server:
            model = OllamaModel("m", base_url=server.base_url, timeout=2)
            with self.assertRaises(ModelError) as caught:
                model.propose("g", _propose_files(), "f")
        self.assertIsInstance(caught.exception.__cause__, ValidationError)
        self.assertIn("edits", str(caught.exception))

    def test_reports_http_errors_with_bounded_model_message(self) -> None:
        error_text = "model 'missing' not found\n" + ("x" * 2000)
        with StubServer(
            lambda request: json_reply({"error": error_text}, status=404)
        ) as server:
            model = OllamaModel("missing", base_url=server.base_url, timeout=2)
            with self.assertRaises(ModelError) as caught:
                model.propose("g", _propose_files(), "f")
        message = str(caught.exception)
        self.assertIn("404", message)
        self.assertIn("model 'missing' not found x", message)
        self.assertNotIn("\n", message)
        self.assertLess(len(message), 400)

        with StubServer(
            lambda request: StubReply(500, b"not-json", {"Content-Type": "text/plain"})
        ) as server:
            model = OllamaModel("m", base_url=server.base_url, timeout=2)
            with self.assertRaisesRegex(ModelError, "HTTP 500"):
                model.propose("g", _propose_files(), "f")

    def test_reports_connection_refused_as_model_error(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        model = OllamaModel("m", base_url=f"http://127.0.0.1:{port}", timeout=1)
        with self.assertRaisesRegex(ModelError, "local Ollama endpoint"):
            model.propose("g", _propose_files(), "f")

    def test_times_out_waiting_for_slow_endpoint(self) -> None:
        reply = generate_reply()
        reply.delay = 1.0
        with StubServer(lambda request: reply) as server:
            model = OllamaModel("m", base_url=server.base_url, timeout=0.1)
            started = time.monotonic()
            with self.assertRaises(ModelError):
                model.propose("g", _propose_files(), "f")
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.8)

    def test_accepts_response_at_exact_size_limit(self) -> None:
        reply = generate_reply()
        padding = MAX_RESPONSE_BYTES - len(reply.body)
        self.assertGreaterEqual(padding, 0)
        reply.body += b" " * padding
        with StubServer(lambda request: reply) as server:
            proposal = OllamaModel("m", base_url=server.base_url, timeout=5).propose(
                "g", _propose_files(), "f"
            )
        self.assertEqual(proposal, Proposal.model_validate(VALID_PROPOSAL))

    def test_rejects_oversized_response_with_and_without_content_length(self) -> None:
        oversized = b"x" * (MAX_RESPONSE_BYTES + 1)
        replies = [
            ("declared-length", oversized, True),
            ("undeclared-length", oversized, False),
        ]
        for name, body, send_content_length in replies:
            with self.subTest(case=name):
                reply = StubReply(
                    200,
                    body,
                    {"Content-Type": "application/json"},
                    send_content_length=send_content_length,
                )
                with StubServer(lambda request, reply=reply: reply) as server:
                    model = OllamaModel("m", base_url=server.base_url, timeout=5)
                    with self.assertRaisesRegex(ModelError, "exceeds"):
                        model.propose("g", _propose_files(), "f")

    def test_rejects_invalid_content_length_header(self) -> None:
        reply = StubReply(
            200,
            b'{"done":true,"response":"{}"}',
            {"Content-Type": "application/json", "Content-Length": "not-a-number"},
            send_content_length=False,
        )
        with StubServer(lambda request: reply) as server:
            model = OllamaModel("m", base_url=server.base_url, timeout=5)
            with self.assertRaisesRegex(ModelError, "Content-Length"):
                model.propose("g", _propose_files(), "f")

    def test_validates_propose_inputs_before_any_request(self) -> None:
        with StubServer(lambda request: generate_reply()) as server:
            model = OllamaModel("m", base_url=server.base_url, timeout=2)
            with self.assertRaises(TypeError):
                model.propose(None, _propose_files(), "f")  # type: ignore[arg-type]
            with self.assertRaises(TypeError):
                model.propose("g", _propose_files(), 5)  # type: ignore[arg-type]
            with self.assertRaises(TypeError):
                model.propose("g", {"calculator.py": 5}, "f")  # type: ignore[dict-item]
        self.assertEqual(server.requests, [])


if __name__ == "__main__":
    unittest.main()
