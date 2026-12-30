import asyncio
import inspect
import os
import unittest
from contextlib import contextmanager
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")

import main
from fastapi import Response


class FakeCursor:
    def __init__(self):
        self.params = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=()):
        self.query = query
        self.params = params

    def fetchall(self):
        return [
            {"document_id": "1", "market_code": "EU", "document_number": "Reg. (EU) current", "title": "Current", "published_date": "2026-10-01", "effective_date": "2026-10-15", "source_url": None, "ai_summary_vi": "Active", "status": "active"},
            {"document_id": "2", "market_code": "EU", "document_number": "Reg. (EU) future", "title": "Future", "published_date": "2026-10-01", "effective_date": "2027-01-29", "source_url": None, "ai_summary_vi": "Upcoming", "status": "upcoming"},
        ]


class FakeConnection:
    def __init__(self):
        self.cursor_obj = FakeCursor()

    def cursor(self):
        return self.cursor_obj


class FrontendApiFilterTests(unittest.TestCase):
    def test_documents_endpoint_exposes_month_and_year_filters(self):
        params = inspect.signature(main.list_regulatory_documents).parameters
        self.assertIn("year", params)
        self.assertIn("month", params)

    def test_news_filter_returns_active_and_upcoming_documents(self):
        conn = FakeConnection()

        @contextmanager
        def fake_session():
            yield conn

        with patch.object(main, "db_session", fake_session):
            result = asyncio.run(main.list_regulatory_documents(markets="EU", ingredient_slug=None, commodity_id=None, year=2026, month=10))

        self.assertEqual(len(result["active"]), 1)
        self.assertEqual(len(result["upcoming"]), 1)
        self.assertIn("EXTRACT(YEAR", conn.cursor_obj.query)
        self.assertIn("EXTRACT(MONTH", conn.cursor_obj.query)
        self.assertEqual(conn.cursor_obj.params[1:5], (2026, 2026, 10, 10))


if __name__ == "__main__":
    unittest.main()

