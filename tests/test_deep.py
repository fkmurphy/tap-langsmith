"""Unit tests for the parts of the tap that actually broke in production.

Each test exercises one named branch in `tap.py`:
    - `to_v1_shape`       — v2 items mapped onto the v1 columns
    - `_get_initial_bookmark` — context state -> tap_state -> config -> default
    - `prepare_request_payload` — payload structure and pagination cursor
    - `parse_response` — the configurable rate-limit delay

We instantiate the stream directly and drive its methods. The HTTP layer is
faked with a `unittest.mock.Mock` only where strictly necessary (parse_response,
which calls `response.json()`).

These do NOT test what `singer-sdk` already covers (pagination loop, state
persistence) — we trust the SDK there.
"""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest

from tap_langsmith.tap import (
    DEFAULT_LOOKBACK_HOURS,
    DEFAULT_REQUEST_DELAY_SECONDS,
    RUN_SELECTS,
    LangSmithStream,
    LangSmithTap,
    strip_null_characters,
    to_v1_shape,
)

MINIMAL_CONFIG = {
    "api_key": "lsv2_pt_fake",
    "session_id": "00000000-0000-0000-0000-000000000000",
}


def _stream(extra_config: dict | None = None) -> LangSmithStream:
    cfg = {**MINIMAL_CONFIG, **(extra_config or {})}
    tap = LangSmithTap(config=cfg, parse_env_config=False)
    return tap.discover_streams()[0]


# ---------------------------------------------------------------------------
# to_v1_shape
# ---------------------------------------------------------------------------

class TestToV1Shape:
    def test_lowercases_run_type_and_status(self):
        shaped = to_v1_shape({"run_type": "CHAIN", "status": "SUCCESS"})
        assert shaped["run_type"] == "chain"
        assert shaped["status"] == "success"

    def test_keeps_lowercase_values(self):
        shaped = to_v1_shape({"run_type": "llm", "status": "error"})
        assert (shaped["run_type"], shaped["status"]) == ("llm", "error")

    def test_parent_run_id_is_the_closest_ancestor(self):
        shaped = to_v1_shape({"parent_run_ids": ["root", "middle", "parent"]})
        assert shaped["parent_run_id"] == "parent"
        assert "parent_run_ids" not in shaped

    def test_root_has_no_parent(self):
        assert to_v1_shape({"parent_run_ids": []})["parent_run_id"] is None
        assert to_v1_shape({})["parent_run_id"] is None

    def test_project_id_becomes_session_id(self):
        shaped = to_v1_shape({"project_id": "p-1"})
        assert shaped["session_id"] == "p-1"
        assert "project_id" not in shaped

    def test_unwraps_raw_details(self):
        shaped = to_v1_shape({
            "prompt_token_details": {"raw": {"cache_read": 100}},
            "completion_token_details": {"raw": {"reasoning": 5}},
            "prompt_cost_details": {"raw": {"cache_read": 0.01}},
            "completion_cost_details": {"raw": {}},
        })
        assert shaped["prompt_token_details"] == {"cache_read": 100}
        assert shaped["completion_token_details"] == {"reasoning": 5}
        assert shaped["prompt_cost_details"] == {"cache_read": 0.01}
        assert shaped["completion_cost_details"] == {}

    def test_leaves_unwrapped_details_and_nulls_alone(self):
        shaped = to_v1_shape({"prompt_token_details": {"cache_read": 1}, "prompt_cost_details": None})
        assert shaped["prompt_token_details"] == {"cache_read": 1}
        assert shaped["prompt_cost_details"] is None

    def test_missing_tokens_are_zero_like_v1(self):
        """v1 sent 0 for runs without model usage; v2 omits the field. AVG over tokens depends on it."""
        shaped = to_v1_shape({"total_tokens": None, "prompt_tokens": 7})
        assert (shaped["total_tokens"], shaped["prompt_tokens"], shaped["completion_tokens"]) == (0, 7, 0)

    def test_missing_cost_stays_null_like_v1(self):
        assert to_v1_shape({}).get("total_cost") is None

    def test_drops_query_metadata_and_keeps_the_rest(self):
        row = {"id": "r1", "query_metadata": None, "extra": {"metadata": {"channel": "slack"}}, "total_cost": 0.5}
        assert to_v1_shape(row) == {
            "id": "r1",
            "extra": {"metadata": {"channel": "slack"}},
            "total_cost": 0.5,
            "parent_run_id": None,
            "total_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }

    def test_does_not_mutate_input(self):
        row = {"run_type": "CHAIN", "parent_run_ids": ["a"]}
        to_v1_shape(row)
        assert row == {"run_type": "CHAIN", "parent_run_ids": ["a"]}


# ---------------------------------------------------------------------------
# _get_initial_bookmark
# ---------------------------------------------------------------------------

class TestInitialBookmark:
    def test_uses_context_state_when_present(self):
        s = _stream()
        with patch.object(s, "get_context_state", return_value={"replication_key_value": "ctx-value"}):
            assert s._get_initial_bookmark(context=None) == "ctx-value"

    def test_falls_back_to_tap_state_bookmarks(self):
        s = _stream()
        with patch.object(s, "get_context_state", return_value={}), \
             patch.object(LangSmithStream, "tap_state", new={"bookmarks": {"tap-langsmith": {
                 "replication_key": "start_time", "replication_key_value": "tap-state-value"}}}):
            assert s._get_initial_bookmark(context=None) == "tap-state-value"

    def test_state_bookmark_is_rewound_by_default_overlap(self):
        s = _stream()
        with patch.object(s, "get_context_state", return_value={"replication_key_value": "2026-12-02T21:41:00.770001"}):
            assert s._get_initial_bookmark(context=None) == "2026-12-02T19:41:00Z"

    def test_state_bookmark_honors_overlap_config(self):
        s = _stream({"overlap_minutes": 30})
        with patch.object(s, "get_context_state", return_value={"replication_key_value": "2026-12-02T21:41:00Z"}):
            assert s._get_initial_bookmark(context=None) == "2026-12-02T21:11:00Z"

    def test_zero_overlap_keeps_state_bookmark(self):
        s = _stream({"overlap_minutes": 0})
        with patch.object(s, "get_context_state", return_value={"replication_key_value": "2026-12-02T21:41:00+00:00"}):
            assert s._get_initial_bookmark(context=None) == "2026-12-02T21:41:00Z"

    def test_naive_state_bookmark_is_utc(self):
        """The loader wrote v1 bookmarks without offset; reading them as local time shifts the window."""
        s = _stream()
        assert s._iso_utc(s._parse_iso("2026-12-02T21:41:00.770001")) == "2026-12-02T21:41:00Z"

    def test_overlap_does_not_apply_to_config_start_time(self):
        s = _stream({"start_time": "2025-12-01T00:00:00Z"})
        with patch.object(s, "get_context_state", return_value={}), \
             patch.object(LangSmithStream, "tap_state", new={}):
            assert s._get_initial_bookmark(context=None) == "2025-12-01T00:00:00Z"

    def test_falls_back_to_start_time_config(self):
        s = _stream({"start_time": "2025-12-01T00:00:00Z"})
        with patch.object(s, "get_context_state", return_value={}), \
             patch.object(LangSmithStream, "tap_state", new={}):
            assert s._get_initial_bookmark(context=None) == "2025-12-01T00:00:00Z"

    def test_invalid_start_time_falls_back_to_lookback(self):
        s = _stream({"start_time": "not-a-date"})
        with patch.object(s, "get_context_state", return_value={}), \
             patch.object(LangSmithStream, "tap_state", new={}), \
             patch.object(s, "_default_start_time", return_value="lookback-default"):
            assert s._get_initial_bookmark(context=None) == "lookback-default"

    def test_no_state_no_config_uses_default_lookback(self):
        s = _stream()
        with patch.object(s, "get_context_state", return_value={}), \
             patch.object(LangSmithStream, "tap_state", new={}), \
             patch.object(s, "_default_start_time", return_value="LOOKBACK"):
            assert s._get_initial_bookmark(context=None) == "LOOKBACK"

    def test_default_lookback_honors_config_hours(self):
        from datetime import datetime, timedelta, timezone
        s = _stream({"lookback_hours": 24})
        result = s._default_start_time()
        # Should be within 1 minute of now-24h.
        expected = datetime.now(timezone.utc) - timedelta(hours=24)
        parsed = datetime.fromisoformat(result.replace("Z", "+00:00"))
        diff = abs((parsed - expected).total_seconds())
        assert diff < 60, f"expected ~now-24h, got {result} (diff {diff}s)"

    def test_default_lookback_uses_default_when_unset(self):
        from datetime import datetime, timedelta, timezone
        s = _stream()
        result = s._default_start_time()
        expected = datetime.now(timezone.utc) - timedelta(hours=DEFAULT_LOOKBACK_HOURS)
        parsed = datetime.fromisoformat(result.replace("Z", "+00:00"))
        assert abs((parsed - expected).total_seconds()) < 60


# ---------------------------------------------------------------------------
# prepare_request_payload
# ---------------------------------------------------------------------------

class TestRequestPayload:
    def _payload(self, stream, next_token=None, bookmark="2026-01-15T00:00:00Z"):
        stream._initial_bookmark = None
        with patch.object(stream, "_get_initial_bookmark", return_value=bookmark):
            return stream.prepare_request_payload(context=None, next_page_token=next_token)

    def test_payload_targets_project_and_window(self):
        s = _stream({"session_id": "deadbeef-cafe-babe-dead-beefcafebabe"})
        payload = self._payload(s, bookmark="2026-01-15T00:00:00Z")
        assert payload["project_ids"] == ["deadbeef-cafe-babe-dead-beefcafebabe"]
        assert payload["min_start_time"] == "2026-01-15T00:00:00Z"
        assert payload["max_start_time"] > payload["min_start_time"]

    def test_min_start_time_is_always_sent(self):
        """v2 silently scopes the query to the last 24 h when it is missing."""
        s = _stream()
        with patch.object(s, "_default_start_time", return_value="2026-01-01T00:00:00Z"):
            payload = self._payload(s, bookmark="not-a-date")
        assert payload["min_start_time"] == "2026-01-01T00:00:00Z"

    def test_window_is_fixed_across_pages(self):
        s = _stream()
        first = self._payload(s)
        with patch.object(s, "_get_initial_bookmark", side_effect=AssertionError("re-read bookmark")):
            second = s.prepare_request_payload(context=None, next_page_token="c2")
        assert (second["min_start_time"], second["max_start_time"]) == (
            first["min_start_time"], first["max_start_time"],
        )

    def test_page_size_matches_config(self):
        assert self._payload(_stream({"page_size": 25}))["page_size"] == 25

    def test_roots_by_default(self):
        payload = self._payload(_stream())
        assert payload["is_root"] is True
        assert "filter" not in payload

    def test_is_root_only_false_extracts_every_run(self):
        payload = self._payload(_stream({"is_root_only": False}))
        assert "is_root" not in payload
        assert "filter" not in payload

    def test_custom_filter_replaces_roots_default(self):
        payload = self._payload(_stream({"filter": 'eq(run_type, "llm")', "is_root_only": True}))
        assert payload["filter"] == 'eq(run_type, "llm")'
        assert "is_root" not in payload

    def test_subtree_usage_keeps_root_totals(self):
        """Without it the root only carries its own tokens and cost, and every cost panel reads null."""
        assert self._payload(_stream())["include_subtree_usage"] is True

    def test_cursor_added_when_paginating(self):
        assert self._payload(_stream(), next_token="some-cursor")["cursor"] == "some-cursor"

    def test_no_cursor_on_first_page(self):
        assert "cursor" not in self._payload(_stream(), next_token=None)

    def test_selects_cover_critical_columns(self):
        """A column missing from selects is silently absent from the response."""
        payload = self._payload(_stream())
        assert payload["selects"] == RUN_SELECTS
        for col in ("ID", "TRACE_ID", "START_TIME", "TOTAL_TOKENS", "TOTAL_COST", "THREAD_ID", "EXTRA", "PARENT_RUN_IDS"):
            assert col in payload["selects"], f"selects missing critical column: {col}"


# ---------------------------------------------------------------------------
# parse_response
# ---------------------------------------------------------------------------

class TestParseResponse:
    def _mock_response(self, runs):
        m = Mock()
        m.json.return_value = {"items": runs, "next_cursor": None}
        return m

    def test_extracts_items_array(self):
        s = _stream({"request_delay_seconds": 0})  # no sleep during tests
        sample = [{"id": "r1"}, {"id": "r2"}]
        assert s.parse_response(self._mock_response(sample)) == sample

    def test_returns_empty_list_when_no_runs(self):
        s = _stream({"request_delay_seconds": 0})
        m = Mock()
        m.json.return_value = {}
        assert s.parse_response(m) == []

    def test_zero_delay_skips_sleep(self):
        s = _stream({"request_delay_seconds": 0})
        with patch("tap_langsmith.tap.time.sleep") as sleep_mock:
            s.parse_response(self._mock_response([]))
            sleep_mock.assert_not_called()

    def test_default_delay_applies_sleep(self):
        s = _stream()
        with patch("tap_langsmith.tap.time.sleep") as sleep_mock:
            s.parse_response(self._mock_response([]))
            sleep_mock.assert_called_once_with(float(DEFAULT_REQUEST_DELAY_SECONDS))

    def test_custom_delay_passed_to_sleep(self):
        s = _stream({"request_delay_seconds": 2.5})
        with patch("tap_langsmith.tap.time.sleep") as sleep_mock:
            s.parse_response(self._mock_response([]))
            sleep_mock.assert_called_once_with(2.5)


# ---------------------------------------------------------------------------
# Stream-level config wiring
# ---------------------------------------------------------------------------

class TestStreamConfig:
    def test_url_base_default(self):
        s = _stream()
        assert s.url_base == "https://api.smith.langchain.com"

    def test_url_base_can_be_overridden(self):
        s = _stream({"api_url": "https://langsmith.internal.example.com"})
        assert s.url_base == "https://langsmith.internal.example.com"

    def test_page_size_default(self):
        assert _stream().page_size == 80

    def test_page_size_can_be_overridden(self):
        assert _stream({"page_size": 200}).page_size == 200

    def test_http_headers_carry_api_key(self):
        s = _stream({"api_key": "lsv2_pt_specific"})
        headers = s.http_headers
        assert headers["X-Api-Key"] == "lsv2_pt_specific"
        assert headers["Content-Type"] == "application/json"
        assert "X-Tenant-Id" not in headers

    def test_http_headers_carry_workspace_when_set(self):
        assert _stream({"workspace_id": "ws-1"}).http_headers["X-Tenant-Id"] == "ws-1"

    def test_next_page_token_reads_next_cursor(self):
        assert _stream().next_page_token_jsonpath == "$.next_cursor"

    def test_path_is_v2_runs_query(self):
        assert _stream().path == "/api/v2/runs/query"


# ---------------------------------------------------------------------------
# Regression guard for PR #1 (primary_keys ausente causaba duplicación)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("attr,expected", [
    ("primary_keys", ["id"]),
    ("replication_key", "start_time"),
    ("is_sorted", False),
])
def test_stream_critical_attributes(attr, expected):
    """If any of these change silently, the upsert path in target-postgres
    breaks (the very bug PR #1 fixed)."""
    s = _stream()
    assert getattr(s, attr) == expected


# ---------------------------------------------------------------------------
# post_process — U+0000 breaks the Postgres loader
# ---------------------------------------------------------------------------

class TestStripNullCharacters:
    def test_removes_nul_at_any_depth(self):
        row = {
            "outputs": {"result": {"answer": "abc\u0000def"}},
            "events": [{"name": "x\u0000"}, "y\u0000"],
            "error": "e\u0000rr",
        }
        cleaned = strip_null_characters(row)
        assert cleaned == {
            "outputs": {"result": {"answer": "abcdef"}},
            "events": [{"name": "x"}, "y"],
            "error": "err",
        }

    def test_keeps_the_literal_escape_text(self):
        literal = 'print("\\u0000")'
        assert strip_null_characters({"code": literal}) == {"code": literal}

    def test_leaves_non_strings_untouched(self):
        row = {"total_tokens": 10, "total_cost": 0.5, "parent_run_id": None, "flag": True}
        assert strip_null_characters(row) == row

    def test_stream_post_process_applies_it(self):
        row = {"outputs": {"text": "a\u0000"}, "run_type": "CHAIN"}
        assert _stream().post_process(row) == {
            "outputs": {"text": "a"},
            "run_type": "chain",
            "parent_run_id": None,
            "total_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }
