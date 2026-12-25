"""Tests never touch the database in .env: these variables override it before the app is imported.

The flow tests need a disposable Postgres and are skipped without one:

    TEST_DATABASE_URL=postgresql://user@localhost/carepoint_test pytest
"""
import os

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
os.environ["DATABASE_URL"] = TEST_DATABASE_URL or "postgresql://nobody@127.0.0.1:1/no_test_database"
os.environ["SECRET_KEY"] = "tests-only"
os.environ["HTTPS_ONLY"] = "false"
os.environ.setdefault("MEDICATION_CHART", "true")
