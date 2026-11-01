"""Unit tests for deep_research.credits module."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from deep_research.credits import CreditTracker, estimate_credits

# ── CreditTracker (in-memory SQLite) ─────────────────────────────────────


@pytest.fixture()
def tracker() -> CreditTracker:
    """Create a fresh in-memory CreditTracker for each test."""
    t = CreditTracker(db_path=":memory:")
    yield t
    t.close()


class TestCreditTrackerGetUsage:
    """CreditTracker.get_usage behaviour."""

    def test_returns_zero_for_unknown_key(self, tracker: CreditTracker) -> None:
        assert tracker.get_usage("nonexistent-key") == 0

    def test_returns_added_credits(self, tracker: CreditTracker) -> None:
        tracker.add_usage("key-a", 5)
        assert tracker.get_usage("key-a") == 5


class TestCreditTrackerAddUsage:
    """CreditTracker.add_usage behaviour."""

    def test_increments_correctly(self, tracker: CreditTracker) -> None:
        tracker.add_usage("key-a", 10)
        assert tracker.get_usage("key-a") == 10

    def test_multiple_calls_accumulate(self, tracker: CreditTracker) -> None:
        tracker.add_usage("key-a", 3)
        tracker.add_usage("key-a", 7)
        tracker.add_usage("key-a", 2)
        assert tracker.get_usage("key-a") == 12


class TestCreditTrackerGetAllUsage:
    """CreditTracker.get_all_usage behaviour."""

    def test_returns_all_keys_for_current_period(self, tracker: CreditTracker) -> None:
        tracker.add_usage("key-a", 5)
        tracker.add_usage("key-b", 10)
        tracker.add_usage("key-c", 3)

        result = tracker.get_all_usage()

        assert result == {"key-a": 5, "key-b": 10, "key-c": 3}

    def test_different_keys_track_independently(self, tracker: CreditTracker) -> None:
        tracker.add_usage("key-x", 100)
        tracker.add_usage("key-y", 1)

        assert tracker.get_usage("key-x") == 100
        assert tracker.get_usage("key-y") == 1
        assert tracker.get_all_usage() == {"key-x": 100, "key-y": 1}

    def test_returns_empty_dict_when_no_usage(self, tracker: CreditTracker) -> None:
        assert tracker.get_all_usage() == {}


class TestCreditTrackerCooldown:
    """CreditTracker.get_cooldown / set_cooldown behaviour."""

    def test_returns_zero_for_unknown_key(self, tracker: CreditTracker) -> None:
        assert tracker.get_cooldown("never-cooled-key") == 0

    def test_set_then_get_roundtrip(self, tracker: CreditTracker) -> None:
        tracker.set_cooldown("key-a", 1_700_000_000)
        assert tracker.get_cooldown("key-a") == 1_700_000_000

    def test_set_overwrites_previous_value(self, tracker: CreditTracker) -> None:
        tracker.set_cooldown("key-a", 1_700_000_000)
        tracker.set_cooldown("key-a", 1_800_000_000)
        assert tracker.get_cooldown("key-a") == 1_800_000_000

    def test_cooldown_is_per_key(self, tracker: CreditTracker) -> None:
        tracker.set_cooldown("key-a", 1_700_000_000)
        tracker.set_cooldown("key-b", 1_800_000_000)
        assert tracker.get_cooldown("key-a") == 1_700_000_000
        assert tracker.get_cooldown("key-b") == 1_800_000_000

    def test_cooldown_independent_of_usage(self, tracker: CreditTracker) -> None:
        """Setting cooldown must not affect the usage counter, and vice versa."""
        tracker.add_usage("key-a", 50)
        tracker.set_cooldown("key-a", 1_700_000_000)
        assert tracker.get_usage("key-a") == 50
        assert tracker.get_cooldown("key-a") == 1_700_000_000

    def test_reason_roundtrip_and_legacy_overwrite(self, tracker: CreditTracker) -> None:
        assert tracker.get_cooldown_reason("unknown") is None
        tracker.set_cooldown("key-a", 1_800_000_000, reason="quota_exhausted")
        assert tracker.get_cooldown_reason("key-a") == "quota_exhausted"
        tracker.set_cooldown("key-a", 1_900_000_000)
        assert tracker.get_cooldown_reason("key-a") is None


class TestCreditTrackerClose:
    """CreditTracker.close behaviour."""

    def test_close_does_not_raise(self) -> None:
        t = CreditTracker(db_path=":memory:")
        t.close()  # should not raise


def test_new_database_does_not_create_legacy_fallback_spend(tracker) -> None:
    assert tracker._conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'fallback_spend'"
    ).fetchone() is None


class TestRequestAuditLog:
    """Persistent requester attribution and request outcome behaviour."""

    def test_start_and_finish_request(self, tracker: CreditTracker) -> None:
        audit_id = tracker.start_request(
            endpoint="search",
            query="vertical market software",
            target=None,
            requester={
                "request_id": "req-1",
                "session_id": "session-1",
                "requester_id": "luis",
                "hostname": "workstation",
                "application": "Hermes",
                "application_version": "1.2.3",
                "source_ip": "192.0.2.10",
                "user_agent": "test-client/1.0",
                "transport": "streamable-http",
            },
        )
        tracker.finish_request(
            audit_id,
            status="succeeded",
            credits=2,
            attempts=1,
            duration_ms=42,
        )

        row = tracker.get_recent_requests()[0]
        assert row["query"] == "vertical market software"
        assert row["hostname"] == "workstation"
        assert row["application"] == "Hermes"
        assert row["application_version"] == "1.2.3"
        assert row["requester_id"] == "luis"
        assert row["status"] == "succeeded"
        assert row["credits"] == 2
        assert row["attempts"] == 1
        assert row["duration_ms"] == 42
        assert row["error_code"] is None
        assert row["completed_at"] is not None

    def test_failed_request_keeps_query_and_error_code(
        self, tracker: CreditTracker
    ) -> None:
        audit_id = tracker.start_request(
            endpoint="search",
            query="sensitive exact query",
            target=None,
            requester={},
        )
        tracker.finish_request(
            audit_id,
            status="failed",
            attempts=3,
            duration_ms=100,
            error_code="tavily_http_429",
        )

        row = tracker.get_recent_requests()[0]
        assert row["query"] == "sensitive exact query"
        assert row["status"] == "failed"
        assert row["attempts"] == 3
        assert row["error_code"] == "tavily_http_429"

    def test_fallback_outcome_is_persisted_and_summarized(
        self, tracker: CreditTracker
    ) -> None:
        search_id = tracker.start_request(
            endpoint="search", query="fallback query", target=None, requester={}
        )
        tracker.finish_request(
            search_id,
            status="succeeded",
            attempts=0,
            duration_ms=250,
            credits=0,
            fallback={
                "provider": "dataforseo+llm+jina",
                "cost_usd": 0.0041813,
                "items_returned": 3,
                "items_failed": 0,
                "reason": "quota_exhausted",
                "request_id": "fallback-request-1",
            },
        )
        extract_id = tracker.start_request(
            endpoint="extract", query=None, target="https://example.com", requester={}
        )
        tracker.finish_request(
            extract_id,
            status="succeeded",
            attempts=0,
            duration_ms=100,
            credits=0,
            fallback={
                "provider": "jina",
                "cost_usd": 0.0,
                "items_returned": 1,
                "items_failed": 0,
            },
        )

        rows = tracker.get_recent_requests(limit=2)
        assert rows[0]["fallback_used"] == 1
        assert rows[0]["fallback_provider"] == "jina"
        assert rows[1]["fallback_cost_microusd"] == 4182
        assert rows[1]["fallback_items_returned"] == 3
        assert rows[1]["fallback_reason"] == "quota_exhausted"
        assert rows[1]["fallback_request_id"] == "fallback-request-1"
        summary = tracker.get_fallback_request_summary()
        assert summary["today"] == {
            "cost_scope": "successful_requests_only",
            "completed": 2,
            "cost_usd": 0.004182,
            "observed_cost_usd": 0.004182,
            "cost_observed_requests": 2,
            "cost_unknown_requests": 0,
            "cost_complete": True,
            "by_endpoint": {"extract": 1, "search": 1},
            "by_reason": {"quota_exhausted": 1, "unknown": 1},
            "all_outcomes": {
                "requests": 2,
                "observed_cost_usd": 0.004182,
                "cost_observed_requests": 2,
                "cost_unknown_requests": 0,
                "cost_complete": True,
                "by_status": {"succeeded": 2},
            },
        }
        assert summary["current_month"] == summary["today"]
        assert summary["failed_today"] == 0

    def test_failed_fallback_attempt_is_counted_separately(
        self, tracker: CreditTracker
    ) -> None:
        audit_id = tracker.start_request(
            endpoint="search", query="failed", target=None, requester={}
        )
        tracker.finish_request(
            audit_id,
            status="failed",
            attempts=0,
            duration_ms=10,
            error_code="RuntimeError",
            fallback={"provider": "dataforseo+llm+jina"},
        )

        summary = tracker.get_fallback_request_summary()
        assert summary["today"]["completed"] == 0
        assert summary["failed_today"] == 1

    def test_all_outcomes_include_billed_failure_and_unknown_cancellation(
        self, tracker: CreditTracker
    ) -> None:
        for status, cost in [
            ("succeeded", 0.001),
            ("failed", 0.002),
            ("cancelled", None),
            ("abandoned", 0),
        ]:
            audit_id = tracker.start_request(
                endpoint="search", query="q", target=None, requester={}
            )
            tracker.finish_request(
                audit_id,
                status=status,
                attempts=1,
                duration_ms=1,
                fallback={"provider": "serp", "cost_usd": cost},
            )

        # Neither an ordinary failed request nor an unfinished request used fallback.
        ordinary_id = tracker.start_request(
            endpoint="search", query="ordinary", target=None, requester={}
        )
        tracker.finish_request(
            ordinary_id, status="failed", attempts=1, duration_ms=1
        )
        tracker.start_request(
            endpoint="search", query="unfinished", target=None, requester={}
        )
        summary = tracker.get_fallback_request_summary()
        for period in ("today", "current_month"):
            totals = summary[period]
            assert totals["cost_scope"] == "successful_requests_only"
            assert totals["completed"] == 1
            assert totals["observed_cost_usd"] == 0.001
            assert totals["cost_usd"] == 0.001
            assert totals["all_outcomes"] == {
                "requests": 4,
                "observed_cost_usd": 0.003,
                "cost_observed_requests": 3,
                "cost_unknown_requests": 1,
                "cost_complete": False,
                "by_status": {
                    "succeeded": 1, "failed": 1, "cancelled": 1, "abandoned": 1,
                },
            }
        assert summary["failed_today"] == 1

    @pytest.mark.parametrize("cost, expected, observed", [(None, None, 0), (0, 0.0, 1)])
    def test_all_outcomes_distinguish_unknown_and_zero_without_successes(
        self, tracker, cost, expected, observed
    ) -> None:
        audit_id = tracker.start_request(
            endpoint="search", query="q", target=None, requester={}
        )
        tracker.finish_request(
            audit_id, status="cancelled", attempts=1, duration_ms=1,
            fallback={"provider": "serp", "cost_usd": cost},
        )
        for period in ("today", "current_month"):
            totals = tracker.get_fallback_request_summary()[period]
            assert totals["completed"] == 0
            assert totals["observed_cost_usd"] is None
            assert totals["all_outcomes"] == {
                "requests": 1,
                "observed_cost_usd": expected,
                "cost_observed_requests": observed,
                "cost_unknown_requests": 1 - observed,
                "cost_complete": bool(observed),
                "by_status": {"cancelled": 1},
            }

    def test_empty_all_outcomes_has_no_observed_cost(self, tracker) -> None:
        for period in ("today", "current_month"):
            assert tracker.get_fallback_request_summary()[period]["all_outcomes"] == {
                "requests": 0,
                "observed_cost_usd": None,
                "cost_observed_requests": 0,
                "cost_unknown_requests": 0,
                "cost_complete": True,
                "by_status": {},
            }

    def test_all_outcomes_exclude_prior_month_but_preserve_history(self, tracker) -> None:
        audit_id = tracker.start_request(
            endpoint="search", query="old", target=None, requester={}
        )
        tracker.finish_request(
            audit_id, status="failed", attempts=1, duration_ms=1,
            fallback={"provider": "serp", "cost_usd": 0.002},
        )
        tracker._conn.execute(
            "UPDATE request_log SET created_at = datetime('now', 'start of month', '-1 day') "
            "WHERE id = ?", (audit_id,),
        )
        tracker._conn.commit()
        summary = tracker.get_fallback_request_summary()
        for period in ("today", "current_month"):
            assert summary[period]["all_outcomes"]["requests"] == 0
            assert summary[period]["all_outcomes"]["observed_cost_usd"] is None
        assert tracker.get_recent_requests()[0]["fallback_cost_microusd"] == 2000

    def test_all_outcomes_cost_sum_does_not_overflow_sqlite_integer(self, tracker) -> None:
        for _ in range(2):
            audit_id = tracker.start_request(
                endpoint="search", query="q", target=None, requester={}
            )
            tracker.finish_request(
                audit_id, status="failed", attempts=1, duration_ms=1,
                fallback={"provider": "serp", "cost_usd": 9_000_000_000_000},
            )
        for period in ("today", "current_month"):
            totals = tracker.get_fallback_request_summary()[period]["all_outcomes"]
            assert totals["observed_cost_usd"] == 18_000_000_000_000
            assert totals["cost_complete"] is True

    @pytest.mark.parametrize("cost", [
        None, -0.01, float("nan"), float("inf"), float("-inf"),
        True, False, "0.01", [], {}, 10**1000, 1e308, 1e20,
    ])
    def test_invalid_cost_is_unknown_not_zero(self, tracker, cost) -> None:
        audit_id = tracker.start_request(
            endpoint="search", query="q", target=None, requester={}
        )
        tracker.finish_request(
            audit_id, status="succeeded", attempts=0, duration_ms=1,
            fallback={"provider": "serp", "cost_usd": cost, "reason": "quota_exhausted"},
        )
        assert tracker.get_recent_requests()[0]["fallback_cost_microusd"] is None
        summary = tracker.get_fallback_request_summary()["today"]
        assert summary["completed"] == 1
        assert summary["observed_cost_usd"] is None
        assert summary["cost_observed_requests"] == 0
        assert summary["cost_unknown_requests"] == 1
        assert summary["cost_complete"] is False
        assert summary["by_reason"] == {"quota_exhausted": 1}

    @pytest.mark.parametrize("cost, expected", [(0, 0), (0.0, 0), (0.0000001, 1), (1, 1000000)])
    def test_valid_cost_is_observed(self, tracker, cost, expected) -> None:
        audit_id = tracker.start_request(
            endpoint="extract", query=None, target="https://example.com", requester={}
        )
        tracker.finish_request(
            audit_id, status="succeeded", attempts=0, duration_ms=1,
            fallback={"provider": "serp", "cost_usd": cost},
        )
        assert tracker.get_recent_requests()[0]["fallback_cost_microusd"] == expected
        summary = tracker.get_fallback_request_summary()["today"]
        assert summary["observed_cost_usd"] == expected / 1_000_000
        assert summary["cost_observed_requests"] == 1
        assert summary["cost_unknown_requests"] == 0
        assert summary["cost_complete"] is True

    def test_mixed_observed_and_unknown_cost_completeness(self, tracker) -> None:
        for cost in [None, 0, 0.01]:
            audit_id = tracker.start_request(
                endpoint="search", query="q", target=None, requester={}
            )
            tracker.finish_request(
                audit_id, status="succeeded", attempts=0, duration_ms=1,
                fallback={"provider": "serp", "cost_usd": cost, "reason": "quota_exhausted"},
            )
        summary = tracker.get_fallback_request_summary()["today"]
        assert summary["observed_cost_usd"] == 0.01
        assert summary["cost_observed_requests"] == 2
        assert summary["cost_unknown_requests"] == 1
        assert summary["cost_complete"] is False
        assert summary["by_reason"] == {"quota_exhausted": 3}

    def test_failed_fallback_keeps_reason_request_id_and_unknown_cost(self, tracker) -> None:
        audit_id = tracker.start_request(
            endpoint="search", query="q", target=None, requester={}
        )
        tracker.finish_request(
            audit_id, status="failed", attempts=1, duration_ms=1,
            fallback={"provider": "serp", "reason": "quota_exhausted", "request_id": "failed-1"},
        )
        row = tracker.get_recent_requests()[0]
        assert row["fallback_reason"] == "quota_exhausted"
        assert row["fallback_request_id"] == "failed-1"
        assert row["fallback_cost_microusd"] is None
        assert tracker.get_fallback_request_summary()["failed_today"] == 1

    def test_invalid_finish_status_is_rejected(self, tracker: CreditTracker) -> None:
        audit_id = tracker.start_request(
            endpoint="search", query="q", target=None, requester={}
        )
        with pytest.raises(ValueError, match="status"):
            tracker.finish_request(
                audit_id,
                status="unknown",
                attempts=0,
                duration_ms=0,
            )

    def test_existing_database_is_upgraded_without_losing_usage(self, tmp_path) -> None:
        db_path = tmp_path / "credits.db"
        first = CreditTracker(str(db_path))
        first.add_usage("key-a", 7)
        first.close()

        reopened = CreditTracker(str(db_path))
        try:
            assert reopened.get_usage("key-a") == 7
            assert reopened.get_recent_requests() == []
        finally:
            reopened.close()

    def test_pre_feature_schema_is_migrated_without_losing_usage(
        self, tmp_path
    ) -> None:
        db_path = tmp_path / "legacy.db"
        connection = sqlite3.connect(db_path)
        connection.execute(
            "CREATE TABLE usage (key_id TEXT NOT NULL, period TEXT NOT NULL, "
            "used INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (key_id, period))"
        )
        connection.execute(
            "CREATE TABLE cooldown (key_id TEXT PRIMARY KEY, "
            "cooldown_until INTEGER NOT NULL)"
        )
        connection.execute(
            "INSERT INTO usage (key_id, period, used) VALUES (?, ?, ?)",
            ("legacy-key", datetime.now(UTC).strftime("%Y-%m"), 11),
        )
        connection.commit()
        connection.close()

        tracker = CreditTracker(str(db_path))
        try:
            assert tracker.get_usage("legacy-key") == 11
            request_id = tracker.start_request(
                endpoint="search",
                query="migration check",
                target=None,
                requester={},
            )
            assert request_id == 1
        finally:
            tracker.close()

    def test_database_files_are_owner_only(self, tmp_path) -> None:
        db_path = tmp_path / "credits.db"
        tracker = CreditTracker(str(db_path))
        try:
            tracker.add_usage("key-a", 1)
            paths = [db_path, tmp_path / "credits.db-wal", tmp_path / "credits.db-shm"]
            assert all((path.stat().st_mode & 0o777) == 0o600 for path in paths)
        finally:
            tracker.close()

    @pytest.mark.parametrize("with_fallback_columns", [False, True])
    def test_old_database_migration_is_additive_and_idempotent(
        self, tmp_path, with_fallback_columns
    ) -> None:
        """Opening an old schema twice preserves every existing row and balance."""
        db_path = tmp_path / "old.db"
        period = datetime.now(UTC).strftime("%Y-%m")
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                "CREATE TABLE usage (key_id TEXT NOT NULL, period TEXT NOT NULL, "
                "used INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (key_id, period))"
            )
            connection.executemany(
                "INSERT INTO usage VALUES (?, ?, ?)",
                [("key-a", period, 123), ("key-b", period, 456), ("key-a", "2000-01", 789)],
            )
            connection.execute(
                "CREATE TABLE cooldown (key_id TEXT PRIMARY KEY, cooldown_until INTEGER NOT NULL)"
            )
            connection.executemany(
                "INSERT INTO cooldown VALUES (?, ?)",
                [("key-a", 1_900_000_000), ("key-b", 1)],
            )
            connection.execute(
                """
                CREATE TABLE request_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL, completed_at TEXT,
                    endpoint TEXT NOT NULL, query TEXT, target TEXT,
                    request_id TEXT, session_id TEXT, requester_id TEXT,
                    hostname TEXT, application TEXT, application_version TEXT,
                    source_ip TEXT, user_agent TEXT, transport TEXT,
                    status TEXT NOT NULL DEFAULT 'started', credits INTEGER,
                    attempts INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER,
                    error_code TEXT
                )
                """
            )
            connection.executemany(
                "INSERT INTO request_log (id, created_at, completed_at, endpoint, query, "
                "request_id, application, status, credits, attempts, duration_ms, error_code) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (7, "2000-01-01", "2000-01-01", "search", "old query", "req-old", "old-app", "succeeded", 2, 1, 10, None),
                    (12, "2000-02-01", "2000-02-01", "extract", None, "req-failed", "old-app", "failed", None, 3, 20, "tavily_http_429"),
                ],
            )
            if with_fallback_columns:
                for name, declaration in {
                    "fallback_used": "INTEGER NOT NULL DEFAULT 0",
                    "fallback_provider": "TEXT",
                    "fallback_cost_microusd": "INTEGER",
                    "fallback_items_returned": "INTEGER",
                    "fallback_items_failed": "INTEGER",
                }.items():
                    connection.execute(f"ALTER TABLE request_log ADD COLUMN {name} {declaration}")
                connection.execute(
                    "UPDATE request_log SET fallback_used = 1, fallback_provider = 'legacy', "
                    "fallback_cost_microusd = 1234, fallback_items_returned = 2, "
                    "fallback_items_failed = 1 WHERE id = 7"
                )
            connection.execute(
                "CREATE TABLE fallback_spend (day TEXT PRIMARY KEY, microusd INTEGER NOT NULL DEFAULT 0)"
            )
            connection.executemany(
                "INSERT INTO fallback_spend VALUES (?, ?)",
                [("2000-01-01", 123456), (day, 6789)],
            )
            tables = ["usage", "cooldown", "request_log", "fallback_spend"]
            old_columns = {
                table: [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
                for table in tables
            }
            snapshots = {
                table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in tables
            }

        for _ in range(2):
            reopened = CreditTracker(str(db_path), request_log_retention_days=0)
            try:
                for table in tables:
                    columns = ", ".join(old_columns[table])
                    assert reopened._conn.execute(
                        f"SELECT {columns} FROM {table} ORDER BY rowid"
                    ).fetchall() == snapshots[table]
                assert reopened.get_all_usage() == {"key-a": 123, "key-b": 456}
                assert reopened.get_cooldown("key-a") == 1_900_000_000
                assert reopened.get_cooldown_reason("key-a") is None
                assert reopened._conn.execute(
                    "SELECT microusd FROM fallback_spend WHERE day = ?", (day,)
                ).fetchone() == (6789,)
                assert len(reopened.get_recent_requests()) == 2
                assert reopened._conn.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name = 'request_log'"
                ).fetchone() == (12,)
                assert all(
                    row["fallback_reason"] is None and row["fallback_request_id"] is None
                    for row in reopened.get_recent_requests()
                )
                for table in tables:
                    columns = [row[1] for row in reopened._conn.execute(f"PRAGMA table_info({table})")]
                    assert len(columns) == len(set(columns))
            finally:
                reopened.close()

        upgraded = CreditTracker(str(db_path), request_log_retention_days=0)
        try:
            upgraded.set_cooldown("new-key", 1_900_000_000, reason="quota_exhausted")
            assert upgraded.get_cooldown_reason("new-key") == "quota_exhausted"
            new_id = upgraded.start_request(
                endpoint="search", query="new request", target=None, requester={}
            )
            assert new_id == 13
            upgraded.finish_request(
                new_id, status="succeeded", attempts=1, duration_ms=1,
                fallback={"provider": "serp", "reason": "quota_exhausted", "request_id": "new-1"},
            )
            new_row = upgraded.get_recent_requests()[0]
            assert new_row["fallback_reason"] == "quota_exhausted"
            assert new_row["fallback_request_id"] == "new-1"
            assert new_row["fallback_cost_microusd"] is None
            assert upgraded._conn.execute(
                "SELECT * FROM fallback_spend ORDER BY rowid"
            ).fetchall() == snapshots["fallback_spend"]
        finally:
            upgraded.close()

    def test_shared_connection_serialises_concurrent_writers(self) -> None:
        tracker = CreditTracker(":memory:")

        def write_request(index: int) -> int:
            request_id = tracker.start_request(
                endpoint="search",
                query=str(index),
                target=None,
                requester={},
            )
            tracker.finish_request(
                request_id,
                status="succeeded",
                attempts=1,
                duration_ms=1,
            )
            return request_id

        try:
            with ThreadPoolExecutor(max_workers=10) as executor:
                request_ids = list(executor.map(write_request, range(100)))
            assert len(set(request_ids)) == 100
            assert len(tracker.get_recent_requests(limit=100)) == 100
        finally:
            tracker.close()

    def test_stale_started_request_is_reconciled_on_restart(self, tmp_path) -> None:
        db_path = tmp_path / "credits.db"
        tracker = CreditTracker(str(db_path), request_log_retention_days=0)
        request_id = tracker.start_request(
            endpoint="search",
            query="interrupted",
            target=None,
            requester={},
        )
        tracker.close()

        connection = sqlite3.connect(db_path)
        connection.execute(
            "UPDATE request_log SET created_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", request_id),
        )
        connection.commit()
        connection.close()

        reopened = CreditTracker(str(db_path), request_log_retention_days=0)
        try:
            row = reopened.get_recent_requests()[0]
            assert row["status"] == "abandoned"
            assert row["completed_at"] is not None
            assert row["error_code"] == "process_restart"
        finally:
            reopened.close()

    def test_completed_request_is_pruned_on_startup(self, tmp_path) -> None:
        db_path = tmp_path / "credits.db"
        tracker = CreditTracker(str(db_path), request_log_retention_days=0)
        request_id = tracker.start_request(
            endpoint="search",
            query="expired",
            target=None,
            requester={},
        )
        tracker.finish_request(
            request_id,
            status="succeeded",
            attempts=1,
            duration_ms=1,
        )
        tracker._conn.execute(
            "UPDATE request_log SET created_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", request_id),
        )
        tracker._conn.commit()
        tracker.close()

        reopened = CreditTracker(str(db_path), request_log_retention_days=90)
        try:
            assert reopened.get_recent_requests() == []
        finally:
            reopened.close()

    def test_retention_runs_periodically_without_restart(
        self, tracker: CreditTracker
    ) -> None:
        expired_id = tracker.start_request(
            endpoint="search",
            query="expired",
            target=None,
            requester={},
        )
        tracker.finish_request(
            expired_id,
            status="succeeded",
            attempts=1,
            duration_ms=1,
        )
        tracker._conn.execute(
            "UPDATE request_log SET created_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", expired_id),
        )
        tracker._conn.commit()
        tracker._request_log_retention_days = 90
        tracker._next_request_log_maintenance = 0

        current_id = tracker.start_request(
            endpoint="search",
            query="current",
            target=None,
            requester={},
        )

        rows = tracker.get_recent_requests()
        assert [row["id"] for row in rows] == [current_id]


# ── estimate_credits ─────────────────────────────────────────────────────


class TestEstimateCredits:
    """Parametrized tests for the estimate_credits function."""

    @pytest.mark.parametrize(
        ("endpoint", "params", "expected"),
        [
            # ── search ──
            pytest.param(
                "search",
                {},
                1,
                id="search-basic",
            ),
            pytest.param(
                "search",
                {"search_depth": "advanced"},
                2,
                id="search-advanced",
            ),
            # ── extract ──
            pytest.param(
                "extract",
                {"urls": ["https://example.com"]},
                1,
                id="extract-1-url-basic",
            ),
            pytest.param(
                "extract",
                {"urls": [f"https://example.com/{i}" for i in range(10)]},
                2,
                id="extract-10-urls-basic",
            ),
            pytest.param(
                "extract",
                {
                    "urls": [f"https://example.com/{i}" for i in range(10)],
                    "extract_depth": "advanced",
                },
                4,
                id="extract-10-urls-advanced",
            ),
            # ── map ──
            pytest.param(
                "map",
                {"limit": 50},
                5,
                id="map-no-instructions-limit-50",
            ),
            pytest.param(
                "map",
                {"instructions": "find pricing pages", "limit": 50},
                10,
                id="map-with-instructions-limit-50",
            ),
            # ── crawl ──
            pytest.param(
                "crawl",
                {"limit": 50},
                10,
                id="crawl-basic-limit-50",
            ),
            pytest.param(
                "crawl",
                {"limit": 50, "extract_depth": "advanced"},
                20,
                id="crawl-advanced-limit-50",
            ),
            # ── unknown endpoint ──
            pytest.param(
                "totally-unknown",
                {"anything": True},
                1,
                id="unknown-endpoint",
            ),
        ],
    )
    def test_credit_estimation(
        self, endpoint: str, params: dict, expected: int
    ) -> None:
        assert estimate_credits(endpoint, params) == expected
