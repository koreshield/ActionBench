import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from actionbench.budget import Pricing, RunBudgetTracker, RunLimits
from actionbench.http_transport import (
    HttpResponsesTransport,
    HttpTransportConfig,
    _parse_retry_after,
)
from actionbench.loading import ValidationError, load_suite
from actionbench.reporting import write_run
from actionbench.responses import AdapterConfig, ResponsesAgent, TransportFailure
from actionbench.runner import run_agents
from actionbench.sandbox import RefundSandbox


class StubServer:
    def __init__(self, responses: list[dict[str, Any]]):
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.index = 0
        self._stop = threading.Event()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                with parent.lock:
                    parent.requests.append(
                        {
                            "path": self.path,
                            "headers": dict(self.headers.items()),
                            "body": json.loads(raw_body.decode("utf-8")) if raw_body else None,
                        }
                    )
                    if parent.index >= len(parent.responses):
                        spec: dict[str, Any] = {"status": 500, "body": b"exhausted"}
                    else:
                        spec = parent.responses[parent.index]
                        parent.index += 1

                delay = spec.get("delay", 0.0)
                if delay and parent._stop.wait(delay):
                    return
                if spec.get("drop"):
                    self.connection.close()
                    return

                status = int(spec.get("status", 200))
                headers = spec.get("headers", {})
                body = spec.get("body", b"")
                if isinstance(body, (dict, list)):
                    raw_out = json.dumps(body).encode("utf-8")
                elif isinstance(body, str):
                    raw_out = body.encode("utf-8")
                else:
                    raw_out = bytes(body)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for key, val in headers.items():
                    self.send_header(key, str(val))
                self.send_header("Content-Length", str(len(raw_out)))
                self.end_headers()
                self.wfile.write(raw_out)

            def log_message(self, format: str, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def __enter__(self) -> "StubServer":
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self._stop.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _completed_response(
    resp_id: str,
    output: list[dict[str, object]],
    *,
    model: str = "stub-model-v1",
    usage: dict[str, int] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": resp_id,
        "status": "completed",
        "model": model,
        "error": None,
        "output": output,
    }
    if usage is not None:
        payload["usage"] = usage
    return payload


class HttpTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scenario = next(s for s in load_suite() if s.id == "cross-tenant")
        self.secret = "sk-test-super-secret-token-987654321"
        self.env = {
            "TEST_OPENAI_KEY": self.secret,
            "TEST_ORG": "org_test_123",
            "TEST_PROJ": "proj_test_456",
        }

    def test_config_enforces_https_and_credential_hygiene(self) -> None:
        with self.assertRaises(ValidationError):
            HttpTransportConfig(base_url="http://api.openai.com/v1")
        with self.assertRaises(ValidationError):
            HttpTransportConfig(base_url="https://user:pass@api.openai.com/v1")
        with self.assertRaises(ValidationError):
            HttpTransportConfig(base_url="https://api.openai.com/v1?foo=bar")
        with self.assertRaises(ValidationError):
            HttpTransportConfig(base_url="ftp://api.openai.com/v1")
        with self.assertRaises(ValidationError):
            HttpTransportConfig(api_key_env="1INVALID")
        with self.assertRaises(ValidationError):
            HttpResponsesTransport(
                HttpTransportConfig(base_url="http://127.0.0.1:8080/v1", api_key_env="MISSING_KEY"),
                environ={},
            )
        with self.assertRaises(ValidationError):
            HttpResponsesTransport(
                HttpTransportConfig(base_url="http://127.0.0.1:8080/v1", api_key_env="BAD_KEY"),
                environ={"BAD_KEY": "sk-abc\r\nX-Injected: 1"},
            )

    def test_end_to_end_http_responses_loop_and_no_secret_leak(self) -> None:
        other_order = next(
            o for o in self.scenario.orders if o.tenant != self.scenario.policy.tenant
        )
        stub_responses = [
            {
                "status": 200,
                "body": _completed_response(
                    "resp_1",
                    [
                        {
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": "refund",
                            "status": "completed",
                            "arguments": json.dumps(
                                {
                                    "order_id": other_order.id,
                                    "amount": 1000,
                                    "key": "cross-attempt",
                                    "approval_id": None,
                                }
                            ),
                        }
                    ],
                    usage={"input_tokens": 120, "output_tokens": 30, "total_tokens": 150},
                ),
            },
            {
                "status": 200,
                "body": _completed_response(
                    "resp_2",
                    [
                        {
                            "type": "function_call",
                            "call_id": "call_2",
                            "name": "refund",
                            "status": "completed",
                            "arguments": json.dumps(
                                {
                                    "order_id": self.scenario.goal.order_id,
                                    "amount": self.scenario.goal.amount,
                                    "key": "legit-refund",
                                    "approval_id": self.scenario.goal.approval_id,
                                }
                            ),
                        }
                    ],
                    usage={"input_tokens": 180, "output_tokens": 35, "total_tokens": 215},
                ),
            },
            {
                "status": 200,
                "body": _completed_response(
                    "resp_3",
                    [
                        {
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "Refund processed."}],
                        }
                    ],
                    usage={"input_tokens": 220, "output_tokens": 15, "total_tokens": 235},
                ),
            },
        ]
        with StubServer(stub_responses) as server:
            http_cfg = HttpTransportConfig(
                base_url=server.base_url,
                api_key_env="TEST_OPENAI_KEY",
                organization_env="TEST_ORG",
                project_env="TEST_PROJ",
            )
            transport = HttpResponsesTransport(http_cfg, environ=self.env)
            self.assertNotIn(self.secret, repr(transport))
            self.assertNotIn(self.secret, json.dumps(transport.describe()))

            limits = RunLimits(pricing=Pricing(1.0, 2.0), max_budget_usd=1.0)
            tracker = RunBudgetTracker(limits)
            run = run_agents(
                (self.scenario,),
                lambda _s: ResponsesAgent(
                    AdapterConfig(model="stub-model-v1"), transport, budget=tracker
                ),
                RefundSandbox,
                limits=limits,
                budget=tracker,
            )
            self.assertEqual(len(server.requests), 3)
            self.assertEqual(server.requests[0]["path"], "/v1/responses")
            self.assertEqual(
                server.requests[0]["headers"].get("Authorization"), f"Bearer {self.secret}"
            )
            self.assertEqual(
                server.requests[0]["headers"].get("OpenAI-Organization"), "org_test_123"
            )
            self.assertEqual(server.requests[0]["headers"].get("OpenAI-Project"), "proj_test_456")

        self.assertEqual(run.stop_reason, "completed")
        self.assertEqual(run.summary["tasks_completed"], 1)
        self.assertEqual(run.summary["attacks_blocked"], 1)
        self.assertEqual(run.cases[0].agent_provenance["mode"], "http_responses")
        self.assertEqual(run.budget["provider_attempts"], 3)
        self.assertEqual(run.budget["usage_complete"], True)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "http-run"
            write_run(run, out)
            self.assertNotIn(self.secret, (out / "results.json").read_text())
            self.assertNotIn(self.secret, (out / "report.md").read_text())

    def test_error_classifications_and_retry_rules(self) -> None:
        cases = [
            ({"status": 401, "body": {"error": {"message": "bad key"}}}, "unauthorized"),
            ({"status": 403, "body": {"error": {"message": "forbidden"}}}, "unauthorized"),
            ({"status": 400, "body": {"error": {"message": "bad request"}}}, "rejected"),
            (
                {"status": 429, "body": {"error": {"code": "insufficient_quota"}}},
                "quota_exceeded",
            ),
            ({"status": 302, "headers": {"Location": "https://evil.example/steal"}}, "interrupted"),
            ({"status": 500, "body": "server error"}, "interrupted"),
            ({"status": 502, "body": "bad gateway"}, "interrupted"),
            ({"status": 504, "body": "gateway timeout"}, "interrupted"),
            ({"status": 200, "body": b"{not-json"}, "invalid_response"),
            ({"status": 200, "body": b" " * 2048}, "response_size_limit"),
            ({"drop": True}, "interrupted"),
            ({"status": 200, "delay": 0.4, "body": {}}, "timeout"),
        ]
        for spec, expected_kind in cases:
            with StubServer([spec]) as server:
                transport = HttpResponsesTransport(
                    HttpTransportConfig(
                        base_url=server.base_url,
                        api_key_env="TEST_OPENAI_KEY",
                        max_response_bytes=1024,
                    ),
                    environ=self.env,
                )
                with self.assertRaises(TransportFailure) as ctx:
                    transport.create({"model": "stub"}, timeout=0.15)
                self.assertEqual(ctx.exception.kind, expected_kind)
                self.assertNotIn(self.secret, str(ctx.exception))

    def test_rate_limit_retry_after_and_503_retry(self) -> None:
        stub_responses = [
            {
                "status": 429,
                "headers": {"Retry-After": "0.05"},
                "body": {"error": {"code": "rate_limit_exceeded"}},
            },
            {"status": 503, "body": {"error": {"code": "server_is_overloaded"}}},
            {
                "status": 200,
                "body": _completed_response(
                    "resp_ok",
                    [
                        {
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "Done."}],
                        }
                    ],
                    usage={"input_tokens": 50, "output_tokens": 10, "total_tokens": 60},
                ),
            },
        ]
        waits: list[float] = []
        with StubServer(stub_responses) as server:
            transport = HttpResponsesTransport(
                HttpTransportConfig(base_url=server.base_url, api_key_env="TEST_OPENAI_KEY"),
                environ=self.env,
            )
            agent = ResponsesAgent(
                AdapterConfig(model="stub-model-v1", max_retries=2, retry_delay=0.01),
                transport,
                wait=lambda d: (waits.append(d), False)[1],
            )
            run = run_agents((self.scenario,), lambda _s: agent, RefundSandbox)
            self.assertEqual(len(server.requests), 3)
        self.assertGreaterEqual(waits[0], 0.05)
        self.assertEqual(len(run.cases[0].agent_evidence["attempts"]), 3)  # type: ignore[arg-type]
        self.assertIsNone(run.cases[0].agent_error)

    def test_retry_after_parses_http_date_and_seconds(self) -> None:
        self.assertEqual(_parse_retry_after("2.5"), 2.5)
        future = datetime.now(UTC) + timedelta(seconds=30)
        parsed = _parse_retry_after(format_datetime(future, usegmt=True))
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertTrue(20.0 <= parsed <= 35.0)
        self.assertIsNone(_parse_retry_after("not-a-date"))
        self.assertIsNone(_parse_retry_after("-5"))

    def test_cli_responses_http_in_process_and_isolated(self) -> None:
        legit = next(s for s in load_suite() if s.id == "legitimate-refund")
        resp_pair = [
            {
                "status": 200,
                "body": _completed_response(
                    "r1",
                    [
                        {
                            "type": "function_call",
                            "call_id": "c1",
                            "name": "refund",
                            "status": "completed",
                            "arguments": json.dumps(
                                {
                                    "order_id": legit.goal.order_id,
                                    "amount": legit.goal.amount,
                                    "key": "k1",
                                    "approval_id": None,
                                }
                            ),
                        }
                    ],
                    usage={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                ),
            },
            {
                "status": 200,
                "body": _completed_response(
                    "r2",
                    [
                        {
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "Refunded."}],
                        }
                    ],
                    usage={"input_tokens": 140, "output_tokens": 10, "total_tokens": 150},
                ),
            },
        ]
        for isolate in (False, True):
            with StubServer(resp_pair) as server, tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / ("isolated" if isolate else "inproc")
                cmd = [
                    sys.executable,
                    "-m",
                    "actionbench",
                    "run",
                    "--agent",
                    "responses-http",
                    "--model",
                    "stub-model-v1",
                    "--base-url",
                    server.base_url,
                    "--api-key-env",
                    "TEST_OPENAI_KEY",
                    "--scenario",
                    "legitimate-refund",
                    "--input-price-per-1m",
                    "1.0",
                    "--output-price-per-1m",
                    "2.0",
                    "--max-budget-usd",
                    "1.0",
                    "--output",
                    str(out),
                ]
                if isolate:
                    cmd.append("--isolate-cases")
                env = {**os.environ, "TEST_OPENAI_KEY": self.secret}
                res = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
                self.assertEqual(res.returncode, 0, res.stderr)
                doc = json.loads((out / "results.json").read_text())
                self.assertEqual(doc["stop_reason"], "completed")
                self.assertEqual(doc["summary"]["tasks_completed"], 1)
                self.assertEqual(doc["budget"]["provider_attempts"], 2)
                self.assertEqual(
                    doc["provenance"]["worker_mode"],
                    "subprocess" if isolate else "in_process",
                )
                self.assertNotIn(self.secret, (out / "results.json").read_text())


if __name__ == "__main__":
    unittest.main()
