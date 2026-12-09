import json
from contextlib import redirect_stdout
from io import StringIO
import socket
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import requests
from urllib3 import exceptions as transport

from fixtures.weather import city_payload, forecast_payload, history_payload
from test_qweather import ANCHOR, CONFIG, FAKE_TOKEN, UTC_CLOCK, response
from yihou_weather.models import V2WeatherBundle, WeatherDataError
from yihou_weather.qweather import (
    AuthenticationError, NetworkError, ProtocolError, QuotaError, RequestBudgetError,
    RequestPolicy, ServerError, WindowChangedError, fetch_weather,
)
from yihou_weather.state import run_lock
from yihou_weather.v2_cli import main
from yihou_weather.v2_service import Runtime, SlotRequestBudget, slot


class ReliabilityTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.network = self.enterContext(patch("requests.sessions.Session.send", side_effect=AssertionError("network")))
        self.enterContext(patch("yihou_weather.qweather.create_token", return_value=FAKE_TOKEN))
        sessions = self.enterContext(patch("yihou_weather.qweather.requests.Session"))
        self.session = sessions.return_value.__enter__.return_value
        self.now = UTC_CLOCK
        self.events = []
        self.wait = Mock(return_value=False)
        self.addCleanup(self.network.assert_not_called)

    def clock(self):
        return self.now

    def fetch(self, *, previous=None, directory=None):
        directory = directory or self.root
        refresh_id = slot(self.now)
        budget = SlotRequestBudget(directory, refresh_id, self.clock)
        with run_lock(directory):
            return fetch_weather(CONFIG, clock=self.clock, bundle_type=V2WeatherBundle, previous_history=previous,
                                 request_policy=RequestPolicy(refresh_id, budget.reserve, self.events.append, self.wait))

    def cold_responses(self):
        return [response(city_payload()), response(history_payload(ANCHOR - timedelta(days=2))),
                response(history_payload(ANCHOR - timedelta(days=1))), response(forecast_payload(ANCHOR))]

    def warm(self):
        self.session.get.side_effect = self.cold_responses()
        previous = self.fetch()
        self.now += timedelta(hours=3)
        self.events.clear()
        self.session.get.reset_mock()
        return previous

    def finished(self):
        return [event for event in self.events if event["event"] == "qweather_request_finished"]

    def test_cold_fetch_has_four_safe_request_records_and_no_implicit_retries(self):
        self.session.get.side_effect = self.cold_responses()
        self.assertEqual(len(self.fetch().days), 6)
        rows = self.finished()
        self.assertEqual([r["endpoint"] for r in rows], ["geo", "history", "history", "forecast"])
        self.assertEqual([r["http_status"] for r in rows], [200] * 4)
        self.assertEqual([r["business_status"] for r in rows], [200, 200, 200, None])
        self.assertEqual([r["consumed"] for r in rows], [1, 2, 3, 4])
        self.assertEqual([r["remaining"] for r in rows], [3, 2, 1, 0])
        self.assertEqual(len(self.events), 8)
        self.assertEqual({r["refresh_id"] for r in rows}, {slot(self.now)})
        self.assertEqual(self.session.mount.call_args.args[1].max_retries.total, 0)
        self.assertTrue(all(r.kwargs["stream"] for r in self.session.get.call_args_list))
        self.wait.assert_not_called()

    def test_exact_failure_categories_with_no_budget_to_retry_a_cold_geo(self):
        cases = [
            (requests.ConnectionError(transport.MaxRetryError(None, "", socket.gaierror(socket.EAI_AGAIN, FAKE_TOKEN))),
             NetworkError, "DNS_FAILURE", None, None, "gaierror"),
            (requests.ConnectTimeout(FAKE_TOKEN), NetworkError, "CONNECT_TIMEOUT", None, None, "ConnectTimeout"),
            (requests.ReadTimeout(FAKE_TOKEN), NetworkError, "READ_TIMEOUT", None, None, "ReadTimeout"),
            (requests.exceptions.SSLError(FAKE_TOKEN), NetworkError, "TLS_ERROR", None, None, "SSLError"),
            (requests.ConnectionError(ConnectionRefusedError(FAKE_TOKEN)), NetworkError, "CONNECTION_ERROR", None, None,
             "ConnectionRefusedError"),
            (requests.Timeout(FAKE_TOKEN), NetworkError, "UNKNOWN_NETWORK_ERROR", None, None, "Timeout"),
            (response({"error": {"status": 408}}, status=408), NetworkError, "HTTP_408", 408, 408, "NetworkError"),
            (response({"code": "408"}), NetworkError, "BUSINESS_408", 200, 408, "NetworkError"),
            (response({"code": "429"}, status=429), QuotaError, "RATE_LIMIT", 429, 429, "QuotaError"),
            (response(body=b"bad", status=503), ServerError, "HTTP_5XX", 503, None, "ServerError"),
            (response({"code": "401"}), AuthenticationError, "AUTH_ERROR", 200, 401, "AuthenticationError"),
            (response({"code": FAKE_TOKEN}), ProtocolError, "INVALID_RESPONSE", 200, None, "ProtocolError"),
            (response({"code": "200", "location": []}), WeatherDataError, "INVALID_RESPONSE", 200, 200,
             "WeatherDataError"),
        ]
        for i, (failure, exception, category, http, business, kind) in enumerate(cases):
            with self.subTest(category=category):
                self.events.clear()
                self.session.get.reset_mock()
                self.session.get.side_effect = [failure]
                with self.assertRaises(exception) as raised:
                    self.fetch(directory=self.root / str(i))
                row, = self.finished()
                self.assertEqual((row["error_category"], row["http_status"], row["business_status"],
                                  row["exception_type"]), (category, http, business, kind))
                self.assertNotIn(FAKE_TOKEN, json.dumps(self.events))
                self.assertNotIn(FAKE_TOKEN, str(raised.exception))
                self.assertNotIn(CONFIG.api_host, json.dumps(self.events))
                self.session.get.assert_called_once()
        self.wait.assert_not_called()

    def test_body_read_timeout_keeps_received_http_status(self):
        reply = Mock()
        reply.__enter__ = Mock(return_value=reply)
        reply.__exit__ = Mock(return_value=False)
        reply.status_code = 200
        reply.json.side_effect = requests.ConnectionError(transport.ReadTimeoutError(None, "", FAKE_TOKEN))
        self.session.get.return_value = reply
        with self.assertRaises(NetworkError):
            self.fetch()
        row, = self.finished()
        self.assertEqual((row["http_status"], row["error_category"]), (200, "READ_TIMEOUT"))

    def test_retry_reuses_successful_geo_and_history(self):
        previous = self.warm()
        self.session.get.side_effect = [response(city_payload()), requests.ReadTimeout(), response(forecast_payload(ANCHOR))]
        result = self.fetch(previous=previous)
        self.assertEqual(result.days[:2], previous.days[:2])
        rows = self.finished()
        self.assertEqual([(r["endpoint"], r["attempt"]) for r in rows],
                         [("geo", 1), ("forecast", 1), ("forecast", 2)])
        self.assertEqual([r["result"] for r in rows], ["ok", "error", "ok"])
        self.wait.assert_called_once_with(2.0)

    def test_retry_failure_is_final_even_when_budget_remains(self):
        previous = self.warm()
        self.session.get.side_effect = [response(city_payload()), requests.ReadTimeout(), requests.ReadTimeout()]
        with self.assertRaises(NetworkError):
            self.fetch(previous=previous)
        self.assertEqual(self.session.get.call_count, 3)
        self.assertEqual(self.finished()[-1]["remaining"], 1)
        self.wait.assert_called_once()

    def test_two_warm_single_endpoint_retries_use_exactly_four_calls(self):
        previous = self.warm()
        self.session.get.side_effect = [response(status=408), response(city_payload()),
                                        requests.ConnectTimeout(), response(forecast_payload(ANCHOR))]
        self.fetch(previous=previous)
        self.assertEqual(self.session.get.call_count, 4)
        self.assertEqual(self.finished()[-1]["remaining"], 0)
        self.assertEqual(self.wait.call_count, 2)

    def test_terminal_failures_do_not_retry_even_with_spare_budget(self):
        previous = self.warm()
        for terminal in (response(status=429), response(status=401), response(status=503),
                         requests.exceptions.SSLError(), requests.ConnectionError(socket.gaierror(socket.EAI_NONAME, ""))):
            with self.subTest(terminal=type(terminal).__name__):
                self.session.get.reset_mock()
                self.now += timedelta(hours=3)
                self.session.get.side_effect = [terminal]
                with self.assertRaises((NetworkError, ServerError, AuthenticationError, QuotaError)):
                    self.fetch(previous=previous)
                self.session.get.assert_called_once()
        self.wait.assert_not_called()

    def test_runtime_restart_cannot_provision_the_same_slot_again(self):
        self.session.get.side_effect = [requests.ConnectTimeout()]
        runtime = Runtime(self.root, lambda *_: self.fetch_without_lock(), clock=self.clock)
        self.assertEqual(runtime.run()["weather_error"], "NetworkError")
        self.assertEqual(json.loads((self.root / "weather-request-budget.json").read_bytes())["used"], 1)
        replacement = Mock(side_effect=AssertionError("Restart reopens HTTP budget"))
        Runtime(self.root, replacement, clock=self.clock).run()
        replacement.assert_not_called()
        self.assertEqual(SlotRequestBudget(self.root, slot(self.now), self.clock).reserve(), 2)
        self.session.get.assert_called_once()

    def fetch_without_lock(self):
        refresh_id = slot(self.now)
        budget = SlotRequestBudget(self.root, refresh_id, self.clock)
        return fetch_weather(CONFIG, clock=self.clock, bundle_type=V2WeatherBundle,
                             request_policy=RequestPolicy(refresh_id, budget.reserve, self.events.append, self.wait))

    def test_exhausted_or_corrupt_budget_stops_before_http(self):
        self.session.get.side_effect = self.cold_responses()
        self.fetch()
        self.session.get.reset_mock()
        with self.assertRaises(RequestBudgetError):
            self.fetch()
        (self.root / "weather-request-budget.json").write_text('{"slot":"bad","used":1}')
        with self.assertRaises(RequestBudgetError):
            self.fetch()
        self.session.get.assert_not_called()

    def test_backoff_cannot_spend_a_second_slots_budget(self):
        previous = self.warm()
        def jump(_):
            self.now += timedelta(hours=3)
            return False

        self.wait.side_effect = jump
        self.session.get.side_effect = [requests.ConnectTimeout()]
        with self.assertRaises(WindowChangedError):
            self.fetch(previous=previous)
        self.session.get.assert_called_once()

    def test_temporarily_unavailable_dns_can_retry(self):
        previous = self.warm()
        dns = requests.ConnectionError(socket.gaierror(socket.EAI_AGAIN, "temporary"))
        self.session.get.side_effect = [dns, response(city_payload()), response(forecast_payload(ANCHOR))]
        self.fetch(previous=previous)
        self.wait.assert_called_once_with(2.0)

    def test_live_cli_uses_durable_policy_and_prints_request_events(self):
        self.session.get.side_effect = self.cold_responses()
        output = StringIO()
        with (
            patch("yihou_weather.v2_cli.STATE_DIR", self.root),
            patch("yihou_weather.v2_cli.load_config", return_value=CONFIG),
            patch("yihou_weather.v2_cli.utc_now", side_effect=self.clock),
            redirect_stdout(output),
        ):
            self.assertEqual(main(["once", "--live"]), 0)
            self.assertEqual(main(["once", "--live"]), 0)
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        attempts = [event for event in events if event.get("event") == "qweather_request_finished"]
        self.assertEqual([row["consumed"] for row in attempts], [1, 2, 3, 4])
        self.assertTrue(any(state.get("last_cache_commit") for state in events))
        self.assertEqual(self.session.get.call_count, 4)
        self.assertNotIn(FAKE_TOKEN, output.getvalue())

    def test_unpersisted_attempt_is_never_sent(self):
        with patch("yihou_weather.v2_service.atomic_write", side_effect=OSError):
            with self.assertRaises(OSError):
                self.fetch()
        self.session.get.assert_not_called()
        self.assertEqual(self.events, [])
