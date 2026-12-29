"""
Failure handling that must not lose data silently:

- a report that fails (Error status) is retried once with a new request, then
  fails the sync; it is never skipped, and its request id is never reused;
- a report that times out fails the sync instead of counting as empty;
- a saved request id is resumed only for the window it was made for;
- 429 (after Retry-After) and 5xx responses are retried, other errors are not.

Each case checks the state bookmarks: the date bookmark must stay at the last
window that was really loaded.
"""
import unittest
from unittest.mock import MagicMock, patch

import arrow
import singer
from singer import metadata
from singer.catalog import CatalogEntry, Schema

from tap_bing_ads.client import Client
from tap_bing_ads.exceptions import (
    BingAdsBadRequestError,
    BingAdsError,
    BingAdsRateLimitError,
    BingAdsReportError,
    BingAdsReportTimeoutError,
    BingAdsServerError,
)
from tap_bing_ads.streams.campaign_performance_report import CampaignPerformanceReport

CONFIG = {
    "oauth_client_id": "id",
    "oauth_client_secret": "secret",
    "refresh_token": "refresh",
    "developer_token": "dev",
    "customer_id": "12345",
    "account_ids": "67890",
    "start_date": "2024-01-01T00:00:00Z",
    "end_date": "2024-01-31T00:00:00Z",   # one 30-day window: 2024-01-01..2024-01-31
    "report_max_days": 30,
    "conversion_window": -30,
}
ACCOUNT = "67890"
STATE_KEY = f"{ACCOUNT}_campaign_performance_report"
COLUMNS = ["TimePeriod", "AccountId", "Clicks"]
WINDOW = "2024-01-01/2024-01-31"


class MockResponse:
    def __init__(self, status_code, json_data=None, headers=None, content=b""):
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}
        self.content = content
        self.text = str(json_data)

    def json(self):
        if self._json_data is None:
            raise ValueError("No JSON content")
        return self._json_data


def _report_stream():
    schema = {
        "type": "object",
        "properties": {
            "TimePeriod": {"type": ["null", "string"], "format": "date-time"},
            "AccountId": {"type": ["null", "integer"]},
            "Clicks": {"type": ["null", "integer"]},
        },
    }
    mdata = metadata.new()
    mdata = metadata.write(mdata, (), "selected", True)
    for col in schema["properties"]:
        mdata = metadata.write(mdata, ("properties", col), "selected", True)
    entry = CatalogEntry(
        tap_stream_id="campaign_performance_report",
        stream="campaign_performance_report",
        schema=Schema.from_dict(schema),
        metadata=metadata.to_list(mdata),
        key_properties=[],
    )
    client = MagicMock(spec=Client)
    client.config = dict(CONFIG)
    return CampaignPerformanceReport(client, entry)


@patch("tap_bing_ads.streams.abstracts.write_schema")
@patch("tap_bing_ads.streams.abstracts.write_state")
class TestReportFailures(unittest.TestCase):

    def _sync(self, stream, state, poll, submit=("req-1", "req-2", "req-3")):
        with patch.object(stream, "get_selected_columns", return_value=COLUMNS), \
             patch.object(stream, "_submit_report", side_effect=list(submit)) as mock_submit, \
             patch.object(stream, "_poll_report", side_effect=poll) as mock_poll, \
             patch.object(stream, "_stream_report_csv", return_value=5):
            try:
                result = stream.sync(state, ACCOUNT, CONFIG)
            finally:
                self.submit_calls = mock_submit.call_count
                self.polled_ids = [c.args[1] for c in mock_poll.call_args_list]
        return result

    def _bookmark(self, state, key):
        return singer.get_bookmark(state, STATE_KEY, key)

    def test_error_twice_fails_without_advancing_or_keeping_the_request(self, *_):
        stream, state = _report_stream(), {}
        with self.assertRaises(BingAdsReportError):
            self._sync(stream, state, poll=[BingAdsReportError("Error"), BingAdsReportError("Error")])
        self.assertEqual(self.submit_calls, 2)              # the retry used a new request
        self.assertEqual(self.polled_ids, ["req-1", "req-2"])
        self.assertIsNone(self._bookmark(state, "date"))
        self.assertIsNone(self._bookmark(state, "request_id"))
        self.assertIsNone(self._bookmark(state, "request_window"))

    def test_error_once_then_success_loads_the_window(self, *_):
        stream, state = _report_stream(), {}
        result = self._sync(stream, state, poll=[BingAdsReportError("Error"), "https://dl/r.zip"])
        self.assertEqual(result, 5)
        self.assertEqual(self.polled_ids, ["req-1", "req-2"])
        self.assertEqual(arrow.get(self._bookmark(state, "date")).date().isoformat(), "2024-01-31")
        self.assertIsNone(self._bookmark(state, "request_id"))

    def test_next_run_after_a_failure_does_not_poll_the_failed_request(self, *_):
        stream, state = _report_stream(), {}
        with self.assertRaises(BingAdsReportError):
            self._sync(stream, state, poll=[BingAdsReportError("Error"), BingAdsReportError("Error")])
        self._sync(stream, state, poll=["https://dl/r.zip"], submit=["req-new"])
        self.assertEqual(self.polled_ids, ["req-new"])
        self.assertEqual(arrow.get(self._bookmark(state, "date")).date().isoformat(), "2024-01-31")

    def test_timeout_fails_without_advancing_the_bookmark(self, *_):
        stream, state = _report_stream(), {}
        with self.assertRaises(BingAdsReportTimeoutError):
            self._sync(stream, state, poll=[BingAdsReportTimeoutError("not ready")])
        self.assertEqual(self.submit_calls, 1)               # no second 2-hour wait
        self.assertIsNone(self._bookmark(state, "date"))
        self.assertIsNone(self._bookmark(state, "request_id"))

    def test_success_without_download_url_is_an_empty_report(self, *_):
        stream, state = _report_stream(), {}
        result = self._sync(stream, state, poll=[None])
        self.assertEqual(result, 0)
        self.assertEqual(arrow.get(self._bookmark(state, "date")).date().isoformat(), "2024-01-31")


@patch("tap_bing_ads.streams.abstracts.write_schema")
@patch("tap_bing_ads.streams.abstracts.write_state")
class TestReportRequestResume(unittest.TestCase):

    def _interval(self, state):
        stream = _report_stream()
        with patch.object(stream, "_submit_report", return_value="req-new") as mock_submit, \
             patch.object(stream, "_poll_report", return_value=None) as mock_poll:
            stream._sync_interval(state, STATE_KEY, ACCOUNT, COLUMNS,
                                  arrow.get("2024-01-01"), arrow.get("2024-01-31"))
        return mock_submit.call_count, mock_poll.call_args.args[1]

    def test_resumes_a_request_for_the_same_window(self, *_):
        state = {}
        singer.write_bookmark(state, STATE_KEY, "request_id", "req-saved")
        singer.write_bookmark(state, STATE_KEY, "request_window", WINDOW)
        self.assertEqual(self._interval(state), (0, "req-saved"))

    def test_does_not_resume_a_request_for_another_window(self, *_):
        state = {}
        singer.write_bookmark(state, STATE_KEY, "request_id", "req-saved")
        singer.write_bookmark(state, STATE_KEY, "request_window", "2023-12-02/2024-01-01")
        self.assertEqual(self._interval(state), (1, "req-new"))

    def test_does_not_resume_a_request_without_a_window(self, *_):
        """State written by the SOAP tap carries request_id but no window."""
        state = {}
        singer.write_bookmark(state, STATE_KEY, "request_id", "req-soap")
        self.assertEqual(self._interval(state), (1, "req-new"))

    def test_new_request_is_saved_with_its_window(self, *_):
        state = {}
        stream = _report_stream()
        with patch.object(stream, "_submit_report", return_value="req-new"), \
             patch.object(stream, "_poll_report", side_effect=BingAdsReportTimeoutError("x")):
            with self.assertRaises(BingAdsReportTimeoutError):
                stream._sync_interval(state, STATE_KEY, ACCOUNT, COLUMNS,
                                      arrow.get("2024-01-01"), arrow.get("2024-01-31"))
        # cleared again because the request timed out
        self.assertIsNone(singer.get_bookmark(state, STATE_KEY, "request_id"))


@patch("time.sleep")
class TestRequestRetries(unittest.TestCase):

    def _client(self):
        client = Client(CONFIG)
        client._access_token = "token"
        client._expires_at = None
        return client

    @patch("tap_bing_ads.client.Client._execute_request")
    def test_5xx_is_retried(self, mock_execute, mock_sleep):
        mock_execute.side_effect = [MockResponse(503, {"message": "busy"}),
                                    MockResponse(502, {"message": "gateway"}),
                                    MockResponse(200, {"ok": True})]
        self.assertEqual(self._client().make_request("POST", "https://x/api"), {"ok": True})
        self.assertEqual(mock_execute.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

    @patch("tap_bing_ads.client.Client._execute_request")
    def test_429_waits_for_retry_after(self, mock_execute, mock_sleep):
        mock_execute.side_effect = [MockResponse(429, {"message": "slow down"}, headers={"Retry-After": "7"}),
                                    MockResponse(200, {"ok": True})]
        self.assertEqual(self._client().make_request("POST", "https://x/api"), {"ok": True})
        mock_sleep.assert_called_once_with(7)

    @patch("tap_bing_ads.client.Client._execute_request")
    def test_429_without_retry_after_waits_60s(self, mock_execute, mock_sleep):
        mock_execute.side_effect = [MockResponse(429, {"message": "slow down"}),
                                    MockResponse(200, {"ok": True})]
        self._client().make_request("POST", "https://x/api")
        mock_sleep.assert_called_once_with(60)

    @patch("tap_bing_ads.client.Client._execute_request")
    def test_persistent_5xx_gives_up_after_5_tries(self, mock_execute, mock_sleep):
        mock_execute.return_value = MockResponse(500, {"message": "down"})
        with self.assertRaises(BingAdsServerError):
            self._client().make_request("POST", "https://x/api")
        self.assertEqual(mock_execute.call_count, 5)

    @patch("tap_bing_ads.client.Client._execute_request")
    def test_persistent_429_gives_up_after_5_tries(self, mock_execute, mock_sleep):
        """The 5xx loop leaves 429 to the Retry-After loop: 5 tries, not 5 x 5."""
        mock_execute.return_value = MockResponse(429, {"message": "slow down"}, headers={"Retry-After": "1"})
        with self.assertRaises(BingAdsRateLimitError):
            self._client().make_request("POST", "https://x/api")
        self.assertEqual(mock_execute.call_count, 5)

    @patch("tap_bing_ads.client.Client._execute_request")
    def test_400_is_not_retried(self, mock_execute, mock_sleep):
        mock_execute.return_value = MockResponse(400, {"message": "bad"})
        with self.assertRaises(BingAdsBadRequestError):
            self._client().make_request("POST", "https://x/api")
        self.assertEqual(mock_execute.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("tap_bing_ads.client.Client._refresh_access_token")
    @patch("tap_bing_ads.client.Client._execute_request")
    def test_401_refresh_then_5xx_is_retried(self, mock_execute, mock_refresh, mock_sleep):
        mock_execute.side_effect = [MockResponse(401, {"message": "expired"}),
                                    MockResponse(503, {"message": "busy"}),
                                    MockResponse(200, {"ok": True})]
        self.assertEqual(self._client().make_request("POST", "https://x/api"), {"ok": True})
        mock_refresh.assert_called_once()
        self.assertEqual(mock_execute.call_count, 3)

    def test_download_retries_5xx(self, mock_sleep):
        client = self._client()
        with patch.object(client._session, "get",
                          side_effect=[MockResponse(503), MockResponse(200, content=b"zip")]) as mock_get:
            self.assertEqual(client.download_file("https://blob/r.zip?sig=secret"), b"zip")
        self.assertEqual(mock_get.call_count, 2)

    def test_download_404_is_not_retried_and_hides_the_signature(self, mock_sleep):
        client = self._client()
        with patch.object(client._session, "get", return_value=MockResponse(404)) as mock_get:
            with self.assertRaises(BingAdsError) as ctx:
                client.download_file("https://blob/r.zip?sig=secret")
        self.assertEqual(mock_get.call_count, 1)
        self.assertNotIn("secret", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
