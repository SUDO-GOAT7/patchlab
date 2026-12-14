#!/usr/bin/env python3
"""
Offline pytest suite for PatchLab Auditor.
Mocks PageSpeed API and Neon DB.
"""
import json
import os
import sys
import tempfile
from unittest.mock import patch, MagicMock, Mock
import pytest

sys.path.insert(0, os.path.dirname(__file__))
import auditor

@pytest.fixture
def mock_psi_response():
    return {
        "lighthouseResult": {
            "categories": {"performance": {"score": 0.38}},
            "audits": {
                "largest-contentful-paint": {"numericValue": 5200},
                "render-blocking-resources": {"score": 0.1, "title": "Eliminate render-blocking resources", "description": "Resources are blocking the first paint"},
                "unused-css-rules": {"score": 0.2, "title": "Reduce unused CSS", "description": "Unused CSS rules"},
                "unoptimized-images": {"score": 0.3, "title": "Properly size images", "description": "Images not optimized"}
            }
        }
    }

@pytest.fixture
def mock_psi_fast():
    return {
        "lighthouseResult": {
            "categories": {"performance": {"score": 0.82}},
            "audits": {"largest-contentful-paint": {"numericValue": 1800}}
        }
    }

@pytest.fixture(autouse=True)
def mock_db(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "mock://test")
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur
    with patch("auditor.psycopg.connect", return_value=mock_conn):
        yield mock_cur

def test_parse_psi_slow(mock_psi_response):
    score, lcp, issue = auditor.parse_psi(mock_psi_response)
    assert score == 38
    assert lcp == 5200
    assert issue == "Eliminate render-blocking resources"

def test_parse_psi_fast(mock_psi_fast):
    score, lcp, issue = auditor.parse_psi(mock_psi_fast)
    assert score == 82
    assert lcp == 1800

def test_outreach_under_85_words(mock_psi_response):
    score, lcp, issue = auditor.parse_psi(mock_psi_response)
    draft = auditor.generate_outreach("https://example.com", score, lcp, issue)
    word_count = len(draft.split())
    assert word_count <= 85, f"Outreach is {word_count} words, must be <= 85"
    assert "38" in draft
    assert "5.2s" in draft
    assert "render-blocking" in draft

def test_outreach_contains_key_elements(mock_psi_response):
    score, lcp, issue = auditor.parse_psi(mock_psi_response)
    draft = auditor.generate_outreach("https://example.com", score, lcp, issue)
    assert "PatchLab" in draft
    assert "$199" in draft
    assert "48h" in draft or "48 hour" in draft

def test_upsert_lead_calls_db(mock_db, mock_psi_response):
    score, lcp, issue = auditor.parse_psi(mock_psi_response)
    draft = auditor.generate_outreach("https://example.com", score, lcp, issue)
    auditor.upsert_lead("https://example.com", score, lcp, issue, draft)
    mock_db.execute.assert_called_once()
    call_args = mock_db.execute.call_args[0]
    assert call_args[1] == ("https://example.com", 38, 5200, issue, draft, pytest.any)
    sql = call_args[0]
    assert "ON CONFLICT (url) DO UPDATE" in sql

def test_init_db_creates_table(mock_db):
    auditor.init_db()
    mock_db.execute.assert_called_once()
    sql = mock_db.execute.call_args[0][0]
    assert "CREATE TABLE IF NOT EXISTS patchlab_leads" in sql
    assert "url TEXT PRIMARY KEY" in sql
    assert "mobile_score INT" in sql

def test_main_dry_run_slow_site(capsys, mock_psi_response, monkeypatch):
    def mock_fetch(url):
        return mock_psi_response
    monkeypatch.setattr(auditor, "fetch_psi", mock_fetch)
    monkeypatch.setattr(auditor, "init_db", lambda: None)
    with patch.object(sys, "argv", ["auditor.py", "https://slow.com", "--dry-run"]):
        auditor.main()
    out = capsys.readouterr().out
    assert "Mobile Score: 38" in out
    assert "OUTREACH" in out
    assert "words" in out

def test_main_dry_run_fast_site(capsys, mock_psi_fast, monkeypatch):
    def mock_fetch(url):
        return mock_psi_fast
    monkeypatch.setattr(auditor, "fetch_psi", mock_fetch)
    monkeypatch.setattr(auditor, "init_db", lambda: None)
    with patch.object(sys, "argv", ["auditor.py", "https://fast.com", "--dry-run"]):
        auditor.main()
    out = capsys.readouterr().out
    assert "Mobile Score: 82" in out
    assert "OUTREACH" not in out
    assert "pass" in out.lower()

def test_main_saves_to_db(mock_db, mock_psi_response, monkeypatch):
    def mock_fetch(url):
        return mock_psi_response
    monkeypatch.setattr(auditor, "fetch_psi", mock_fetch)
    with patch.object(sys, "argv", ["auditor.py", "https://slow.com"]):
        auditor.main()
    upsert_calls = [c for c in mock_db.execute.call_args_list if "ON CONFLICT" in str(c)]
    assert len(upsert_calls) >= 1

if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
