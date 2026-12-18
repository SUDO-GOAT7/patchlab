#!/usr/bin/env python3
import time
"""
Offline pytest suite for PatchLab Discover.
Mocks DefiLlama API, Neon DB, PSI API, and Telegram API.
"""
import json
import os
import sys
from unittest.mock import patch, MagicMock, Mock, ANY
import pytest

sys.path.insert(0, os.path.dirname(__file__))
import discover
import auditor

# --- Fixtures ---

@pytest.fixture
def mock_db(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "mock://test")
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur
    with patch("auditor.get_conn", return_value=mock_conn):
        with patch("discover.auditor.get_conn", return_value=mock_conn):
            yield mock_cur

@pytest.fixture
def mock_telegram_env(monkeypatch):
    monkeypatch.setenv("TG_BOT_TOKEN", "test_token")
    monkeypatch.setenv("TG_CHAT_ID", "123456")

@pytest.fixture
def mock_audited_urls():
    return {"https://example.com", "https://fast.com"}

# --- URL normalization tests ---

def test_normalize_url_basic():
    assert discover.normalize_url("https://example.com") == "https://example.com"
    assert discover.normalize_url("https://example.com/") == "https://example.com"
    assert discover.normalize_url("https://example.com/path") == "https://example.com/path"
    assert discover.normalize_url("https://example.com/path/") == "https://example.com/path"
    assert discover.normalize_url("http://example.com") == "http://example.com"

def test_normalize_url_invalid():
    assert discover.normalize_url("") == ""
    assert discover.normalize_url("not-a-url") == ""
    assert discover.normalize_url("ftp://example.com") == ""
    assert discover.normalize_url("javascript:alert(1)") == ""

def test_normalize_url_case_insensitive():
    assert discover.normalize_url("HTTPS://EXAMPLE.COM") == "https://example.com"
    assert discover.normalize_url("https://Example.Com/Path") == "https://example.com/path"

# --- DefiLlama filtering tests ---

def test_filter_defillama_deadurl_skipped():
    protocols = [{
        "name": "Dead Protocol",
        "url": "https://dead.com",
        "deadUrl": True,
        "chains": ["base"],
        "tvl": 100000,
        "category": "dex",
        "listedAt": 1000,
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 0

def test_filter_defillama_deadfrom_skipped():
    protocols = [{
        "name": "Dead Protocol",
        "url": "https://dead.com",
        "deadFrom": "2023-01-01",
        "chains": ["base"],
        "tvl": 100000,
        "category": "dex",
        "listedAt": 1000,
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 0

def test_filter_defillama_cex_category_skipped():
    protocols = [{
        "name": "CEX",
        "url": "https://cex.com",
        "chains": ["base"],
        "tvl": 100000,
        "category": "cex",
        "listedAt": 1000,
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 0

def test_filter_defillama_chain_category_skipped():
    protocols = [{
        "name": "Chain",
        "url": "https://chain.com",
        "chains": ["base"],
        "tvl": 100000,
        "category": "chain",
        "listedAt": 1000,
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 0

def test_filter_defillama_non_http_skipped():
    protocols = [{
        "name": "No URL",
        "url": "not-a-url",
        "chains": ["base"],
        "tvl": 100000,
        "category": "dex",
        "listedAt": 1000,
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 0

def test_filter_defillama_skip_hosts():
    for skip_host in discover.SKIP_HOSTS:
        protocols = [{
            "name": f"Skip {skip_host}",
            "url": f"https://{skip_host}/project",
            "chains": ["base"],
            "tvl": 100000,
            "category": "dex",
            "listedAt": 1000,
        }]
        result = discover.filter_defillama(protocols, 5000, 5000000)
        assert len(result) == 0, f"Should skip {skip_host}"

def test_filter_defillama_chain_match():
    # Should match "base" or "solana" case-insensitive
    for chain in ["base", "Base", "BASE", "solana", "Solana", "SOLANA"]:
        protocols = [{
            "name": f"Chain {chain}",
            "url": "https://valid.com",
            "chains": [chain],
            "tvl": 100000,
            "category": "dex",
            "listedAt": 1000,
        }]
        result = discover.filter_defillama(protocols, 5000, 5000000)
        assert len(result) == 1, f"Should match chain {chain}"

def test_filter_defillama_no_target_chain_skipped():
    protocols = [{
        "name": "Ethereum only",
        "url": "https://eth.com",
        "chains": ["ethereum", "arbitrum"],
        "tvl": 100000,
        "category": "dex",
        "listedAt": 1000,
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 0

def test_filter_defillama_tvl_bounds():
    # Below min
    protocols = [{
        "name": "Low TVL",
        "url": "https://low.com",
        "chains": ["base"],
        "tvl": 1000,
        "category": "dex",
        "listedAt": 1000,
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 0
    
    # Above max
    protocols[0]["tvl"] = 10000000
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 0
    
    # Within bounds
    protocols[0]["tvl"] = 100000
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 1

def test_filter_defillama_newest_first():
    protocols = [
        {"name": "Old", "url": "https://old.com", "chains": ["base"], "tvl": 100000, "category": "dex", "listedAt": 1000},
        {"name": "New", "url": "https://new.com", "chains": ["base"], "tvl": 100000, "category": "dex", "listedAt": 2000},
        {"name": "Mid", "url": "https://mid.com", "chains": ["base"], "tvl": 100000, "category": "dex", "listedAt": 1500},
    ]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 3
    assert result[0]["url"] == "https://new.com"
    assert result[1]["url"] == "https://mid.com"
    assert result[2]["url"] == "https://old.com"

def test_filter_defillama_dedupe_by_host():
    protocols = [
        {"name": "First", "url": "https://example.com/a", "chains": ["base"], "tvl": 100000, "category": "dex", "listedAt": 2000},
        {"name": "Second", "url": "https://example.com/b", "chains": ["base"], "tvl": 100000, "category": "dex", "listedAt": 1000},
    ]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 1
    assert result[0]["name"] == "First"  # newer listedAt wins

# --- Lighthouse 13 insight extraction tests ---

def test_parse_psi_lh13_insight_priority(mock_db):
    """Test that LH13 insight IDs are prioritized over legacy IDs when savings tie."""
    # Create a response with both legacy and insight IDs having same savings
    psi_response = {
        "lighthouseResult": {
            "categories": {"performance": {"score": 0.38}},
            "audits": {
                "largest-contentful-paint": {"numericValue": 5200},
                # Legacy ID with savings
                "render-blocking-resources": {
                    "score": 0.1,
                    "title": "Eliminate render-blocking resources (legacy)",
                    "description": "Legacy description",
                    "scoreDisplayMode": "numeric",
                    "details": {"type": "opportunity", "overallSavingsMs": 500}
                },
                # LH13 insight ID with same savings
                "render-blocking-insight": {
                    "score": 0.1,
                    "title": "Render-blocking insight (LH13)",
                    "description": "LH13 insight description",
                    "scoreDisplayMode": "numeric",
                    "details": {"type": "opportunity", "overallSavingsMs": 500}
                },
                # Another insight with higher savings
                "lcp-phases-insight": {
                    "score": 0.2,
                    "title": "LCP phases insight",
                    "description": "LCP phases description",
                    "scoreDisplayMode": "numeric",
                    "details": {"type": "opportunity", "overallSavingsMs": 800}
                },
            }
        }
    }
    score, lcp, issue = auditor.parse_psi(psi_response)
    assert score == 38
    assert lcp == 5200
    # Should pick lcp-phases-insight (highest savings 800)
    assert issue == "LCP phases insight"

def test_parse_psi_insight_tiebreaker_over_legacy(mock_db):
    """Test that insight IDs win ties over legacy IDs."""
    psi_response = {
        "lighthouseResult": {
            "categories": {"performance": {"score": 0.38}},
            "audits": {
                "largest-contentful-paint": {"numericValue": 5200},
                "render-blocking-resources": {
                    "score": 0.1,
                    "title": "Legacy render-blocking",
                    "scoreDisplayMode": "numeric",
                    "details": {"type": "opportunity", "overallSavingsMs": 500}
                },
                "render-blocking-insight": {
                    "score": 0.1,
                    "title": "Insight render-blocking",
                    "scoreDisplayMode": "numeric",
                    "details": {"type": "opportunity", "overallSavingsMs": 500}
                },
            }
        }
    }
    score, lcp, issue = auditor.parse_psi(psi_response)
    # Insight should win the tie
    assert issue == "Insight render-blocking"

def test_parse_psi_skips_core_metrics(mock_db):
    """Test that core metric IDs are not returned as top issue."""
    psi_response = {
        "lighthouseResult": {
            "categories": {"performance": {"score": 0.38}},
            "audits": {
                "largest-contentful-paint": {"numericValue": 5200},
                "first-contentful-paint": {
                    "score": 0.1,
                    "title": "FCP",
                    "scoreDisplayMode": "numeric",
                    "details": {"type": "opportunity", "overallSavingsMs": 1000}
                },
                "cumulative-layout-shift": {
                    "score": 0.1,
                    "title": "CLS",
                    "scoreDisplayMode": "numeric",
                    "details": {"type": "opportunity", "overallSavingsMs": 1000}
                },
                "render-blocking-insight": {
                    "score": 0.1,
                    "title": "Render blocking insight",
                    "scoreDisplayMode": "numeric",
                    "details": {"type": "opportunity", "overallSavingsMs": 100}
                },
            }
        }
    }
    score, lcp, issue = auditor.parse_psi(psi_response)
    # Should not return FCP or CLS even though they have higher savings
    assert issue == "Render blocking insight"

def test_parse_psi_excludes_score_modes(mock_db):
    """Test that excluded scoreDisplayModes are skipped."""
    psi_response = {
        "lighthouseResult": {
            "categories": {"performance": {"score": 0.38}},
            "audits": {
                "largest-contentful-paint": {"numericValue": 5200},
                "manual-audit": {
                    "score": 0.1,
                    "title": "Manual audit",
                    "scoreDisplayMode": "manual",
                    "details": {"type": "opportunity", "overallSavingsMs": 1000}
                },
                "not-applicable": {
                    "score": 0.1,
                    "title": "Not applicable",
                    "scoreDisplayMode": "notApplicable",
                    "details": {"type": "opportunity", "overallSavingsMs": 1000}
                },
                "informative-audit": {
                    "score": 0.1,
                    "title": "Informative",
                    "scoreDisplayMode": "informative",
                    "details": {"type": "opportunity", "overallSavingsMs": 1000}
                },
                "render-blocking-insight": {
                    "score": 0.1,
                    "title": "Render blocking insight",
                    "scoreDisplayMode": "numeric",
                    "details": {"type": "opportunity", "overallSavingsMs": 100}
                },
            }
        }
    }
    score, lcp, issue = auditor.parse_psi(psi_response)
    assert issue == "Render blocking insight"

def test_parse_psi_fast_page_returns_no_major_insight(mock_db):
    """Test that fast pages with no flagged issues return 'no major insight flagged'."""
    psi_response = {
        "lighthouseResult": {
            "categories": {"performance": {"score": 0.95}},
            "audits": {
                "largest-contentful-paint": {"numericValue": 1200},
                "first-contentful-paint": {"numericValue": 800, "score": 1, "scoreDisplayMode": "numeric"},
                "cumulative-layout-shift": {"numericValue": 0.01, "score": 1, "scoreDisplayMode": "numeric"},
                "total-blocking-time": {"numericValue": 10, "score": 1, "scoreDisplayMode": "numeric"},
            }
        }
    }
    score, lcp, issue = auditor.parse_psi(psi_response)
    assert score == 95
    assert issue == "no major insight flagged"

def test_parse_psi_backward_compat_legacy_only(mock_db):
    """Test backward compatibility when only legacy IDs present."""
    psi_response = {
        "lighthouseResult": {
            "categories": {"performance": {"score": 0.38}},
            "audits": {
                "largest-contentful-paint": {"numericValue": 5200},
                "render-blocking-resources": {
                    "score": 0.1,
                    "title": "Eliminate render-blocking resources",
                    "scoreDisplayMode": "numeric",
                    "details": {"type": "opportunity", "overallSavingsMs": 500}
                },
                "unused-css-rules": {
                    "score": 0.2,
                    "title": "Reduce unused CSS",
                    "scoreDisplayMode": "numeric",
                    "details": {"type": "opportunity", "overallSavingsMs": 300}
                },
            }
        }
    }
    score, lcp, issue = auditor.parse_psi(psi_response)
    assert score == 38
    assert lcp == 5200
    assert issue == "Eliminate render-blocking resources"  # highest savings

# --- Integration test for discover queue building ---

def test_discover_dry_run_queue(mock_db, monkeypatch, mock_audited_urls):
    """Test discover.py --dry-run builds correct queue."""
    # Mock audited URLs
    monkeypatch.setattr(discover, "get_audited_urls", lambda: mock_audited_urls)
    
    # Mock DefiLlama
    llama_protocols = [{
        "name": "Llama Protocol",
        "url": "https://llama.com",
        "chains": ["base"],
        "tvl": 100000,
        "category": "dex",
        "listedAt": 2000,
        "twitter": "llamaprotocol",
    }]
    monkeypatch.setattr(discover, "fetch_defillama_protocols", lambda: llama_protocols)
    
    # Mock time.sleep
    monkeypatch.setattr(time, "sleep", lambda x: None)
    
    # Run with --dry-run --limit 5
    with patch.object(sys, "argv", ["discover.py", "--dry-run", "--limit", "5"]):
        result = discover.main()
    
    assert result == 0

if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])

# --- New tests for parentProtocol skip and alert logic ---

def test_filter_defillama_parentprotocol_skipped():
    """Test that child sub-protocols (parentProtocol truthy) are skipped."""
    protocols = [{
        "name": "Child Protocol",
        "url": "https://child.com",
        "chains": ["base"],
        "tvl": 100000,
        "category": "dex",
        "listedAt": 1000,
        "parentProtocol": "parent-protocol",  # truthy - should be skipped
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 0

def test_filter_defillama_parentprotocol_false_not_skipped():
    """Test that parentProtocol=False or "" is not skipped."""
    protocols = [{
        "name": "Root Protocol",
        "url": "https://root.com",
        "chains": ["base"],
        "tvl": 100000,
        "category": "dex",
        "listedAt": 1000,
        "parentProtocol": "",  # falsy - should NOT be skipped
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 1

def test_filter_defillama_parentprotocol_none_not_skipped():
    """Test that parentProtocol=None (absent) is not skipped."""
    protocols = [{
        "name": "Root Protocol",
        "url": "https://root.com",
        "chains": ["base"],
        "tvl": 100000,
        "category": "dex",
        "listedAt": 1000,
        # no parentProtocol key
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 1

def test_should_alert_score_under_50_always_triggers():
    """Score < 50 always triggers alert regardless of LCP."""
    assert discover.should_alert(49, 1000, 65, False) is True
    assert discover.should_alert(30, 500, 65, False) is True
    assert discover.should_alert(49, 3000, 65, False) is True

def test_should_alert_score_50_to_threshold_with_slow_lcp():
    """Score 50-64 with LCP > 2500 triggers alert."""
    assert discover.should_alert(50, 2501, 65, False) is True
    assert discover.should_alert(64, 3000, 65, False) is True
    assert discover.should_alert(60, 5000, 65, False) is True

def test_should_alert_score_50_to_threshold_with_fast_lcp_no_alert():
    """Score 50-64 with LCP <= 2500 does NOT trigger alert (default behavior)."""
    assert discover.should_alert(50, 2500, 65, False) is False
    assert discover.should_alert(64, 2000, 65, False) is False
    assert discover.should_alert(60, 1000, 65, False) is False

def test_should_alert_score_at_threshold_no_alert():
    """Score >= threshold never triggers alert."""
    assert discover.should_alert(65, 5000, 65, False) is False
    assert discover.should_alert(70, 5000, 65, False) is False
    assert discover.should_alert(90, 10000, 65, False) is False

def test_should_alert_fast_lcp_flag_enables_old_behavior():
    """--alert-on-fast-lcp flag restores old behavior: any score < threshold."""
    assert discover.should_alert(50, 1000, 65, True) is True
    assert discover.should_alert(64, 500, 65, True) is True
    assert discover.should_alert(60, 2000, 65, True) is True
    # Still respects threshold
    assert discover.should_alert(65, 1000, 65, True) is False
    assert discover.should_alert(70, 5000, 65, True) is False

def test_generate_outreach_tight_fast_lcp_no_lcp_frame():
    """LCP <= 2500: outreach doesn't frame LCP as slow."""
    draft = discover.generate_outreach_tight("https://example.com", 55, 2000, "render-blocking scripts")
    assert "LCP" not in draft
    assert "2.0s" not in draft
    assert "55/100" in draft
    assert "render-blocking scripts" in draft
    assert "hurting mobile responsiveness" in draft

def test_generate_outreach_tight_slow_lcp_includes_lcp():
    """LCP > 2500: outreach includes LCP as concern."""
    draft = discover.generate_outreach_tight("https://example.com", 55, 3000, "large images")
    assert "LCP" in draft
    assert "3.0s" in draft
    assert "55/100" in draft
    assert "large images" in draft
    assert "hurting mobile responsiveness" not in draft

def test_generate_outreach_tight_boundary_lcp_2500():
    """LCP exactly 2500: uses fast-LCP framing."""
    draft = discover.generate_outreach_tight("https://example.com", 55, 2500, "scripts")
    assert "LCP" not in draft
    assert "hurting mobile responsiveness" in draft

def test_generate_outreach_tight_boundary_lcp_2501():
    """LCP exactly 2501: uses slow-LCP framing."""
    draft = discover.generate_outreach_tight("https://example.com", 55, 2501, "scripts")
    assert "LCP" in draft
    assert "2.5s" in draft
    assert "hurting mobile responsiveness" not in draft

if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
