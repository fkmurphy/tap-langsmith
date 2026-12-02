from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from singer_sdk import Tap
from singer_sdk import typing as th
from singer_sdk.streams import RESTStream

DEFAULT_API_URL = "https://api.smith.langchain.com"
DEFAULT_LOOKBACK_HOURS = 36
DEFAULT_REQUEST_DELAY_SECONDS = 1
DEFAULT_PAGE_SIZE = 80
DEFAULT_OVERLAP_MINUTES = 120
DEFAULT_IS_ROOT_ONLY = True

RUN_SELECTS = [
    "ID", "NAME", "RUN_TYPE", "STATUS", "START_TIME", "END_TIME", "FIRST_TOKEN_TIME", "ERROR", "EXTRA", "EVENTS",
    "INPUTS", "INPUTS_PREVIEW", "OUTPUTS", "OUTPUTS_PREVIEW", "PARENT_RUN_IDS", "PROJECT_ID", "TRACE_ID",
    "THREAD_ID", "TAGS", "FEEDBACK_STATS", "TOTAL_TOKENS", "PROMPT_TOKENS", "COMPLETION_TOKENS",
    "PROMPT_TOKEN_DETAILS", "COMPLETION_TOKEN_DETAILS", "TOTAL_COST", "PROMPT_COST", "COMPLETION_COST",
    "PROMPT_COST_DETAILS", "COMPLETION_COST_DETAILS", "PRICE_MODEL_ID",
]

TOKEN_FIELDS = ("total_tokens", "prompt_tokens", "completion_tokens")

DETAIL_FIELDS = (
    "prompt_token_details", "completion_token_details", "prompt_cost_details", "completion_cost_details",
)


def strip_null_characters(value):
    """Remove U+0000 from every string, at any depth.

    Postgres rejects that character in text and jsonb, so a single run carrying
    it fails the loader's whole batch on every sync.
    """
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {key: strip_null_characters(item) for key, item in value.items()}
    if isinstance(value, list):
        return [strip_null_characters(item) for item in value]
    return value


def to_v1_shape(row: dict) -> dict:
    """Map a /api/v2/runs/query item onto the columns /api/v1/runs/query produced."""
    shaped = dict(row)
    shaped.pop("query_metadata", None)

    for field in ("run_type", "status"):
        if isinstance(shaped.get(field), str):
            shaped[field] = shaped[field].lower()

    parent_run_ids = shaped.pop("parent_run_ids", None) or []
    shaped["parent_run_id"] = parent_run_ids[-1] if parent_run_ids else None

    if "project_id" in shaped:
        shaped["session_id"] = shaped.pop("project_id")

    for field in TOKEN_FIELDS:
        if shaped.get(field) is None:
            shaped[field] = 0

    for field in DETAIL_FIELDS:
        details = shaped.get(field)
        if isinstance(details, dict) and "raw" in details:
            shaped[field] = details["raw"]

    return shaped


class LangSmithStream(RESTStream):
    name = "tap-langsmith"
    primary_keys = ["id"]
    replication_key = "start_time"

    @property
    def is_sorted(self) -> bool:
        return False

    @property
    def url_base(self) -> str:
        return self.config.get("api_url", DEFAULT_API_URL)

    @property
    def schema(self) -> dict:
        return th.PropertiesList(
            th.Property("name", th.StringType, required=False, nullable=True),
            th.Property("inputs", th.ObjectType(additional_properties=True)),
            th.Property("inputs_preview", th.StringType, required=False, nullable=True),
            th.Property("run_type", th.StringType, required=False, nullable=True),
            th.Property("start_time", th.DateTimeType, required=True),
            th.Property("end_time", th.DateTimeType),
            th.Property("extra", th.ObjectType(additional_properties=True)),
            th.Property("error", th.StringType, required=False, nullable=True),
            th.Property("execution_order", th.NumberType, required=False, nullable=True),
            th.Property("outputs", th.ObjectType(additional_properties=True)),
            th.Property("outputs_preview", th.StringType, required=False, nullable=True),
            th.Property("events", th.ArrayType(th.ObjectType(additional_properties=True))),
            th.Property("parent_run_id", th.StringType, required=False, nullable=True),
            th.Property("tags", th.ArrayType(th.AnyType)),
            th.Property("trace_min_start_time", th.StringType, required=False, nullable=True),
            th.Property("trace_max_start_time", th.StringType, required=False, nullable=True),
            th.Property("id", th.StringType, required=False, nullable=True),
            th.Property("status", th.StringType, required=False, nullable=True),
            th.Property("trace_id", th.StringType, required=True),
            th.Property("child_run_ids", th.ArrayType(th.AnyType)),
            th.Property("feedback_stats", th.ObjectType(additional_properties=True)),
            th.Property("session_id", th.StringType, required=False, nullable=True),
            th.Property("total_tokens", th.NumberType),
            th.Property("prompt_tokens", th.NumberType),
            th.Property("prompt_token_details", th.ObjectType(additional_properties=True), required=False, nullable=True),
            th.Property("completion_tokens", th.NumberType),
            th.Property("completion_token_details", th.ObjectType(additional_properties=True), required=False, nullable=True),
            th.Property("total_cost", th.NumberType),
            th.Property("prompt_cost", th.NumberType),
            th.Property("prompt_cost_details", th.ObjectType(additional_properties=True), required=False, nullable=True),
            th.Property("completion_cost", th.NumberType),
            th.Property("completion_cost_details", th.ObjectType(additional_properties=True), required=False, nullable=True),
            th.Property("price_model_id", th.StringType, required=False, nullable=True),
            th.Property("first_token_time", th.DateTimeType),
            th.Property("ttl_seconds", th.NumberType),
            th.Property("thread_id", th.StringType, required=False, nullable=True),
        ).to_dict()

    @property
    def path(self) -> str:
        return "/api/v2/runs/query"

    @property
    def rest_method(self) -> str:
        return "POST"

    @property
    def page_size(self) -> int:
        return int(self.config.get("page_size", DEFAULT_PAGE_SIZE))

    @property
    def next_page_token_jsonpath(self) -> str:
        return "$.next_cursor"

    @property
    def http_headers(self):
        headers = {
            "X-Api-Key": self.config["api_key"],
            "Content-Type": "application/json",
        }
        workspace_id = self.config.get("workspace_id")
        if workspace_id:
            headers["X-Tenant-Id"] = workspace_id
        return headers

    def _iso_utc(self, dt: datetime) -> str:
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _parse_iso(self, s: str) -> datetime:
        parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    def _default_start_time(self) -> str:
        hours = int(self.config.get("lookback_hours", DEFAULT_LOOKBACK_HOURS))
        return self._iso_utc(datetime.now(timezone.utc) - timedelta(hours=hours))

    def __init__(self, tap, name=None):
        super().__init__(tap, name)
        self._initial_bookmark = None
        self._sync_upper_bound = None

    def _get_initial_bookmark(self, context):
        ctx_state = self.get_context_state(context)
        bk = ctx_state.get("replication_key_value")

        if not bk:
            tap_state = self.tap_state or {}
            bookmarks = tap_state.get("bookmarks", {})
            stream_bk = bookmarks.get(self.name, {})
            self.logger.info(f"Setting bookmark - from tap state {stream_bk}")
            bk = stream_bk.get("replication_key_value")

        if bk:
            bk = self._with_overlap(bk)
        else:
            conf_bk = self.config.get("start_time")
            if conf_bk:
                try:
                    bk = self._iso_utc(self._parse_iso(conf_bk))
                except Exception:
                    self.logger.warning(
                        f"Invalid start_time in config: {conf_bk}, falling back to -{self.config.get('lookback_hours', DEFAULT_LOOKBACK_HOURS)}h default"
                    )
                    bk = self._default_start_time()
            else:
                bk = self._default_start_time()
                self.logger.info(f"Setting bookmark - default lookback {bk}")

            self.logger.info(f"Setting bookmark - from config {bk}")

        self.logger.info(f"final bookmark set {bk}")
        return bk

    def _with_overlap(self, state_bookmark: str) -> str:
        minutes = int(self.config.get("overlap_minutes", DEFAULT_OVERLAP_MINUTES))
        try:
            rewound = self._parse_iso(str(state_bookmark)) - timedelta(minutes=minutes)
        except ValueError:
            return state_bookmark
        self.logger.info(f"Setting bookmark - from state {state_bookmark}, minus {minutes} min overlap")
        return self._iso_utc(rewound)

    def _roots_only(self) -> bool:
        return self.config.get("filter") is None and self.config.get("is_root_only", DEFAULT_IS_ROOT_ONLY)

    def prepare_request_payload(self, context, next_page_token):
        last_start_time = self.get_starting_replication_key_value(context)
        self.logger.info(f"Preparado filtros {self.tap_state} {last_start_time}")
        if self._initial_bookmark is None:
            self._initial_bookmark = self._get_initial_bookmark(context)
            self._sync_upper_bound = self._iso_utc(datetime.now(timezone.utc))
            self.logger.info(f"Initial bookmark for this run: {self._initial_bookmark}")

        try:
            min_start_time = self._iso_utc(self._parse_iso(str(self._initial_bookmark)))
        except Exception:
            min_start_time = self._default_start_time()
            self.logger.warning(
                f"Could not parse initial bookmark '{self._initial_bookmark}', falling back to {min_start_time}"
            )

        payload = {
            "project_ids": [self.config["session_id"]],
            "min_start_time": min_start_time,
            "max_start_time": self._sync_upper_bound,
            "page_size": self.page_size,
            "selects": RUN_SELECTS,
            "include_subtree_usage": True,
        }
        custom_filter = self.config.get("filter")
        if custom_filter:
            payload["filter"] = custom_filter
        if self._roots_only():
            payload["is_root"] = True

        self.logger.info(
            f"Window {min_start_time} .. {self._sync_upper_bound}, filter={custom_filter}, is_root={self._roots_only()}"
        )
        if next_page_token:
            self.logger.info(f"Using cursor {next_page_token}")
            payload["cursor"] = next_page_token

        return payload

    def post_process(self, row, context=None):
        return strip_null_characters(to_v1_shape(row))

    def parse_response(self, response):
        results = response.json().get("items", [])
        delay = float(self.config.get("request_delay_seconds", DEFAULT_REQUEST_DELAY_SECONDS))
        if delay > 0:
            time.sleep(delay)
        return results


class LangSmithTap(Tap):
    name = "tap-langsmith"
    config_jsonschema = th.PropertiesList(
        th.Property(
            "api_key",
            th.StringType,
            required=True,
            secret=True,
            description="LangSmith API key (e.g. lsv2_pt_...).",
        ),
        th.Property(
            "session_id",
            th.StringType,
            required=True,
            description="LangSmith session/project UUID to extract runs from.",
        ),
        th.Property(
            "start_time",
            th.StringType,
            required=False,
            description="Initial replication start time in ISO 8601 (e.g. 2025-11-01T00:46:00Z). Only used when there is no state bookmark.",
        ),
        th.Property(
            "api_url",
            th.StringType,
            required=False,
            default=DEFAULT_API_URL,
            description="LangSmith API base URL. Override for self-hosted deployments.",
        ),
        th.Property(
            "workspace_id",
            th.StringType,
            required=False,
            description="Workspace UUID sent as X-Tenant-Id. Required only for organization-scoped service keys.",
        ),
        th.Property(
            "is_root_only",
            th.BooleanType,
            required=False,
            default=DEFAULT_IS_ROOT_ONLY,
            description="If true (default), only extracts root runs (is_root=true). Ignored when `filter` is set.",
        ),
        th.Property(
            "filter",
            th.StringType,
            required=False,
            description="Custom LangSmith filter expression. When set, replaces the is_root_only default. The bookmark is sent as min_start_time.",
        ),
        th.Property(
            "lookback_hours",
            th.IntegerType,
            required=False,
            default=DEFAULT_LOOKBACK_HOURS,
            description="Hours to look back on first run when no state bookmark and no start_time are set.",
        ),
        th.Property(
            "overlap_minutes",
            th.IntegerType,
            required=False,
            default=DEFAULT_OVERLAP_MINUTES,
            description="Minutes re-read before the state bookmark, so runs that were still pending or arrived late get their final values.",
        ),
        th.Property(
            "request_delay_seconds",
            th.NumberType,
            required=False,
            default=DEFAULT_REQUEST_DELAY_SECONDS,
            description="Delay between paginated requests to avoid rate limits. Set to 0 to disable.",
        ),
        th.Property(
            "page_size",
            th.IntegerType,
            required=False,
            default=DEFAULT_PAGE_SIZE,
            description="Records per page requested from the LangSmith API.",
        ),
    ).to_dict()

    def discover_streams(self):
        return [LangSmithStream(self)]


cli = LangSmithTap.cli
