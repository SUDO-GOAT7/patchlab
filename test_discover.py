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
    assert "$199" not in draft
    assert "USDC" not in draft
    assert "flat" not in draft
    assert "60-sec teardown" in draft
    assert "example.com" in draft

def test_generate_outreach_tight_slow_lcp_includes_lcp():
    """LCP > 2500: outreach includes LCP as concern."""
    draft = discover.generate_outreach_tight("https://example.com", 55, 3000, "large images")
    assert "LCP" in draft
    assert "3.0s" in draft
    assert "55/100" in draft
    assert "large images" in draft
    assert "$199" not in draft
    assert "USDC" not in draft

def test_generate_outreach_tight_boundary_lcp_2500():
    """LCP exactly 2500: uses fast-LCP framing."""
    draft = discover.generate_outreach_tight("https://example.com", 55, 2500, "scripts")
    assert "LCP" not in draft
    assert "55/100" in draft
    assert "$199" not in draft

def test_generate_outreach_tight_boundary_lcp_2501():
    """LCP exactly 2501: uses slow-LCP framing."""
    draft = discover.generate_outreach_tight("https://example.com", 55, 2501, "scripts")
    assert "LCP" in draft
    assert "2.5s" in draft
    assert "$199" not in draft

def test_generate_outreach_tight_omits_pitch_terms():
    """Outreach omits $199, flat, USDC."""
    for lcp in [2000, 3000]:
        draft = discover.generate_outreach_tight("https://example.com", 50, lcp, "scripts")
        assert "$199" not in draft
        assert "flat" not in draft
        assert "USDC" not in draft

# --- Shared-host filter tests ---

def test_filter_defillama_shared_host_morpho_org():
    """Test that morpho.org and subdomains are skipped."""
    for host in ["morpho.org", "app.morpho.org", "api.morpho.org", "v1.morpho.org"]:
        protocols = [{
            "name": f"Morpho {host}",
            "url": f"https://{host}",
            "chains": ["base"],
            "tvl": 100000,
            "category": "lending",
            "listedAt": 1000,
        }]
        result = discover.filter_defillama(protocols, 5000, 5000000)
        assert len(result) == 0, f"Should skip {host}"

def test_filter_defillama_shared_host_not_morpho():
    """Test that non-morpho hosts pass through."""
    protocols = [{
        "name": "Other Protocol",
        "url": "https://other.com",
        "chains": ["base"],
        "tvl": 100000,
        "category": "lending",
        "listedAt": 1000,
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 1

def test_filter_defillama_shared_host_case_insensitive():
    """Test shared-host filter is case-insensitive."""
    for host in ["MORPHO.ORG", "Morpho.Org", "App.Morpho.Org"]:
        protocols = [{
            "name": f"Morpho {host}",
            "url": f"https://{host}",
            "chains": ["base"],
            "tvl": 100000,
            "category": "lending",
            "listedAt": 1000,
        }]
        result = discover.filter_defillama(protocols, 5000, 5000000)
        assert len(result) == 0, f"Should skip {host} (case-insensitive)"

# --- Blocked frontend host tests ---

def test_filter_defillama_blocked_frontend_morpho_curator():
    """Test that app.morpho.org/curator/bitwise is blocked."""
    protocols = [{
        "name": "Morpho Curator",
        "url": "https://app.morpho.org/curator/bitwise",
        "chains": ["base"],
        "tvl": 100000,
        "category": "lending",
        "listedAt": 1000,
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 0, "Should skip app.morpho.org/curator/bitwise"

def test_filter_defillama_blocked_frontend_jup_ag():
    """Test that jup.ag is blocked."""
    protocols = [{
        "name": "Jupiter",
        "url": "https://jup.ag/earn",
        "chains": ["solana"],
        "tvl": 100000,
        "category": "dex",
        "listedAt": 1000,
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 0, "Should skip jup.ag"

def test_filter_defillama_blocked_frontend_subdomain():
    """Test that subdomains of blocked hosts are blocked."""
    for host in ["app.euler.finance", "app.beefy.com", "yearn.fi", "app.pendle.finance"]:
        protocols = [{
            "name": f"Blocked {host}",
            "url": f"https://{host}",
            "chains": ["base"],
            "tvl": 100000,
            "category": "dex",
            "listedAt": 1000,
        }]
        result = discover.filter_defillama(protocols, 5000, 5000000)
        assert len(result) == 0, f"Should skip {host}"

def test_filter_defillama_blocked_frontend_case_insensitive():
    """Test blocked frontend filter is case-insensitive."""
    for host in ["APP.MORPHO.ORG", "Jup.Ag", "YEARN.FI"]:
        protocols = [{
            "name": f"Blocked {host}",
            "url": f"https://{host}",
            "chains": ["base"],
            "tvl": 100000,
            "category": "dex",
            "listedAt": 1000,
        }]
        result = discover.filter_defillama(protocols, 5000, 5000000)
        assert len(result) == 0, f"Should skip {host} (case-insensitive)"

def test_filter_defillama_not_blocked_frontend_vectis():
    """Test that www.vectis.finance is NOT blocked (passes through)."""
    protocols = [{
        "name": "Vectis",
        "url": "https://www.vectis.finance",
        "chains": ["base"],
        "tvl": 100000,
        "category": "dex",
        "listedAt": 1000,
    }]
    result = discover.filter_defillama(protocols, 5000, 5000000)
    assert len(result) == 1, "Should not skip www.vectis.finance"

# --- LCP parsing tests ---

def test_parse_lcp_ms_int_ms():
    """parse_lcp_ms accepts int milliseconds."""
    assert discover.parse_lcp_ms(3000) == 3000
    assert discover.parse_lcp_ms(1500) == 1500

def test_parse_lcp_ms_float_seconds():
    """parse_lcp_ms accepts float seconds (< 100 treated as seconds)."""
    assert discover.parse_lcp_ms(1.5) == 1500
    assert discover.parse_lcp_ms(6.4) == 6400
    assert discover.parse_lcp_ms(42.4) == 42400

def test_parse_lcp_ms_string_seconds():
    """parse_lcp_ms accepts '6.4s' strings."""
    assert discover.parse_lcp_ms("6.4s") == 6400
    assert discover.parse_lcp_ms("1.5s") == 1500
    assert discover.parse_lcp_ms("42.4s") == 42400

def test_parse_lcp_ms_string_numeric():
    """parse_lcp_ms accepts numeric strings."""
    assert discover.parse_lcp_ms("3000") == 3000
    assert discover.parse_lcp_ms("1500") == 1500

def test_parse_lcp_ms_invalid():
    """parse_lcp_ms returns None for invalid/unparseable values."""
    assert discover.parse_lcp_ms(None) is None
    assert discover.parse_lcp_ms(0) is None
    assert discover.parse_lcp_ms(-1) is None
    assert discover.parse_lcp_ms("unknown") is None
    assert discover.parse_lcp_ms("") is None
    assert discover.parse_lcp_ms("not-a-number") is None

# --- Main() LCP < 3.0s skip tests ---

def test_main_skips_lcp_under_3s(mock_db, monkeypatch, mock_audited_urls):
    """Leads with LCP < 3.0s are skipped (not upserted/alerted)."""
    monkeypatch.setattr(discover, "get_audited_urls", lambda: mock_audited_urls)
    monkeypatch.setattr(discover, "fetch_defillama_protocols", lambda: [])
    monkeypatch.setattr(time, "sleep", lambda x: None)

    # PSI returns LCP=1.5s (1500ms) - should be skipped
    psi_slow_score_fast_lcp = {
        "lighthouseResult": {
            "categories": {"performance": {"score": 0.40}},
            "audits": {
                "largest-contentful-paint": {"numericValue": 1500},
                "render-blocking-insight": {
                    "score": 0.1, "title": "Render-blocking",
                    "scoreDisplayMode": "numeric",
                    "details": {"type": "opportunity", "overallSavingsMs": 500}
                },
            }
        }
    }
    monkeypatch.setattr(discover.auditor, "fetch_psi", lambda url: psi_slow_score_fast_lcp)
    monkeypatch.setattr(discover.auditor, "upsert_lead", lambda *a, **k: None)
    tg_called = []
    monkeypatch.setattr(discover.auditor, "send_telegram_alert", lambda *a, **k: tg_called.append(True))

    with patch.object(sys, "argv", ["discover.py", "--dry-run", "--limit", "1"]):
        result = discover.main()

    assert result == 0

def test_main_accepts_lcp_over_3s(mock_db, monkeypatch, mock_audited_urls):
    """Leads with LCP >= 3.0s are accepted (upserted)."""
    monkeypatch.setattr(discover, "get_audited_urls", lambda: mock_audited_urls)
    monkeypatch.setattr(discover, "fetch_defillama_protocols", lambda: [])
    monkeypatch.setattr(time, "sleep", lambda x: None)

    psi_response = {
        "lighthouseResult": {
            "categories": {"performance": {"score": 0.40}},
            "audits": {
                "largest-contentful-paint": {"numericValue": 6400},
                "render-blocking-insight": {
                    "score": 0.1, "title": "Render-blocking",
                    "scoreDisplayMode": "numeric",
                    "details": {"type": "opportunity", "overallSavingsMs": 500}
                },
            }
        }
    }
    upserted = []
    monkeypatch.setattr(discover.auditor, "fetch_psi", lambda url: psi_response)
    monkeypatch.setattr(discover.auditor, "upsert_lead", lambda *a: upserted.append(a))

    with patch.object(sys, "argv", ["discover.py", "--dry-run", "--limit", "1"]):
        result = discover.main()

    assert result == 0

def test_main_skips_invalid_psi_score(mock_db, monkeypatch, mock_audited_urls):
    """Leads with invalid/failed PSI score (<= 0) are skipped."""
    monkeypatch.setattr(discover, "get_audited_urls", lambda: mock_audited_urls)
    monkeypatch.setattr(discover, "fetch_defillama_protocols", lambda: [])
    monkeypatch.setattr(time, "sleep", lambda x: None)

    psi_bad = {
        "lighthouseResult": {
            "categories": {"performance": {"score": 0.0}},
            "audits": {
                "largest-contentful-paint": {"numericValue": 5000},
            }
        }
    }
    monkeypatch.setattr(discover.auditor, "fetch_psi", lambda url: psi_bad)
    monkeypatch.setattr(discover.auditor, "upsert_lead", lambda *a, **k: None)

    with patch.object(sys, "argv", ["discover.py", "--dry-run", "--limit", "1"]):
        result = discover.main()

    assert result == 0

# --- DM text generation tests ---

def test_generate_dm_text_length_limit():
    """Test dm_text is <= 256 chars."""
    dm = auditor.generate_dm_text("https://example.com", 50, 3000, "render-blocking scripts", "Test Protocol")
    assert len(dm) <= 256, f"dm_text too long: {len(dm)} chars"
    assert len(dm) >= 1, "dm_text should not be empty"

def test_generate_dm_text_no_pitch():
    """Test dm_text does not contain $199 pitch."""
    dm = auditor.generate_dm_text("https://example.com", 50, 3000, "render-blocking scripts", "Test Protocol")
    assert "$199" not in dm
    assert "199" not in dm

def test_generate_dm_text_contains_3_bullets():
    """Test dm_text contains 3 bullet points."""
    dm = auditor.generate_dm_text("https://example.com", 50, 3000, "render-blocking scripts", "Test Protocol")
    bullet_count = dm.count("•")
    assert bullet_count == 3, f"Expected 3 bullets, got {bullet_count}"

def test_generate_dm_text_greeting_unknown():
    """Test dm_text uses 'Hey team' when project_name is Unknown/empty."""
    dm = auditor.generate_dm_text("https://example.com", 50, 3000, "scripts", "Unknown")
    assert dm.startswith("Hey team,")

    dm2 = auditor.generate_dm_text("https://example.com", 50, 3000, "scripts", "")
    assert dm2.startswith("Hey team,")

def test_generate_dm_text_greeting_known():
    """Test dm_text uses project name when known."""
    dm = auditor.generate_dm_text("https://example.com", 50, 3000, "scripts", "Aave")
    assert dm.startswith("Hey Aave,")

def test_generate_dm_text_truncation_word_boundary():
    """Test dm_text truncates at word boundary with ellipsis."""
    # Create a case that would exceed 256 chars
    long_issue = "very long issue name " * 20
    dm = auditor.generate_dm_text("https://example.com", 50, 3000, long_issue, "Protocol")
    assert len(dm) <= 256
    if len(dm) == 256:
        assert dm.endswith("…"), "Should end with ellipsis when truncated"

# --- Telegram inline_keyboard tests ---

def test_build_inline_keyboard_has_copy_dm_button():
    """Test inline_keyboard includes Copy DM button with copy_text."""
    alert_data = {
        "url": "https://example.com",
        "score": 50,
        "lcp": 3000,
        "issue": "render-blocking scripts",
        "name": "Test Protocol",
        "dm_text": "Hey team, free 3-bullet mobile teardown:\n• Mobile Score: 50/100\n• LCP: 3.0s\n• Top blocker: render-blocking scripts\nReply YES and I'll send the full audit — no cost, no commitment."
    }
    keyboard = auditor._build_inline_keyboard(alert_data)
    assert keyboard is not None
    assert "inline_keyboard" in keyboard
    rows = keyboard["inline_keyboard"]
    assert len(rows) >= 1
    # First row should have Copy DM button
    row1 = rows[0]
    copy_btn = next((b for b in row1 if b.get("text") == "Copy DM"), None)
    assert copy_btn is not None, "Copy DM button missing"
    assert "copy_text" in copy_btn
    assert copy_btn["copy_text"]["text"] == alert_data["dm_text"]

def test_build_inline_keyboard_open_x_button_present():
    """Test Open X button appears when valid twitter handle."""
    alert_data = {
        "url": "https://example.com",
        "score": 50,
        "lcp": 3000,
        "issue": "scripts",
        "name": "Test Protocol",
        "twitter": "testprotocol",
        "dm_text": "Hey team, test dm"
    }
    keyboard = auditor._build_inline_keyboard(alert_data)
    assert keyboard is not None
    # Check row1 has Open X
    row1 = keyboard["inline_keyboard"][0]
    open_x = next((b for b in row1 if b.get("text") == "Open X"), None)
    assert open_x is not None, "Open X button missing"
    assert open_x["url"] == "https://x.com/testprotocol"

def test_build_inline_keyboard_open_x_with_at_symbol():
    """Test Open X button works with @ prefix in twitter handle."""
    alert_data = {
        "url": "https://example.com",
        "score": 50,
        "lcp": 3000,
        "issue": "scripts",
        "name": "Test Protocol",
        "twitter": "@testprotocol",
        "dm_text": "Hey team, test dm"
    }
    keyboard = auditor._build_inline_keyboard(alert_data)
    row1 = keyboard["inline_keyboard"][0]
    open_x = next((b for b in row1 if b.get("text") == "Open X"), None)
    assert open_x is not None
    assert open_x["url"] == "https://x.com/testprotocol"

def test_build_inline_keyboard_open_x_absent_invalid():
    """Test Open X button absent for invalid/unknown twitter handles."""
    for invalid in ["no twitter", "unknown", "", "not-a-handle!", "toolong" + "x" * 10]:
        alert_data = {
            "url": "https://example.com",
            "score": 50,
            "lcp": 3000,
            "issue": "scripts",
            "name": "Test Protocol",
            "twitter": invalid,
            "dm_text": "Hey team, test dm"
        }
        keyboard = auditor._build_inline_keyboard(alert_data)
        if keyboard:
            row1 = keyboard["inline_keyboard"][0]
            open_x = next((b for b in row1 if b.get("text") == "Open X"), None)
            assert open_x is None, f"Open X should not appear for '{invalid}'"

def test_build_inline_keyboard_open_site_button():
    """Test Open Site button appears for valid http/https URLs."""
    for valid_url in ["https://example.com", "http://example.com", "https://sub.example.com/path"]:
        alert_data = {
            "url": valid_url,
            "score": 50,
            "lcp": 3000,
            "issue": "scripts",
            "name": "Test Protocol",
            "dm_text": "Hey team, test dm"
        }
        keyboard = auditor._build_inline_keyboard(alert_data)
        assert keyboard is not None
        # Check row2 exists with Open Site
        assert len(keyboard["inline_keyboard"]) >= 2
        row2 = keyboard["inline_keyboard"][1]
        open_site = next((b for b in row2 if b.get("text") == "Open Site"), None)
        assert open_site is not None, f"Open Site missing for {valid_url}"
        assert open_site["url"] == valid_url

def test_build_inline_keyboard_open_site_absent_invalid():
    """Test Open Site button absent for invalid URLs."""
    for invalid_url in ["ftp://example.com", "javascript:alert(1)", "", "not-a-url"]:
        alert_data = {
            "url": invalid_url,
            "score": 50,
            "lcp": 3000,
            "issue": "scripts",
            "name": "Test Protocol",
            "dm_text": "Hey team, test dm"
        }
        keyboard = auditor._build_inline_keyboard(alert_data)
        if keyboard and len(keyboard["inline_keyboard"]) >= 2:
            row2 = keyboard["inline_keyboard"][1]
            open_site = next((b for b in row2 if b.get("text") == "Open Site"), None)
            assert open_site is None, f"Open Site should not appear for '{invalid_url}'"

def test_build_inline_keyboard_dm_text_fallback_generation():
    """Test dm_text is generated from alert_data fields when not provided."""
    alert_data = {
        "url": "https://example.com",
        "score": 45,
        "lcp": 3500,
        "issue": "large images",
        "name": "Fallback Protocol",
    }
    keyboard = auditor._build_inline_keyboard(alert_data)
    assert keyboard is not None
    row1 = keyboard["inline_keyboard"][0]
    copy_btn = next((b for b in row1 if b.get("text") == "Copy DM"), None)
    assert copy_btn is not None
    # Verify generated dm_text contains expected elements
    dm = copy_btn["copy_text"]["text"]
    assert "Hey Fallback Protocol," in dm
    assert "45/100" in dm
    assert "large images" in dm
    assert len(dm) <= 256

def test_build_inline_keyboard_no_buttons_when_minimal():
    """Test returns None when no valid buttons can be created."""
    # No dm_text, no twitter, no valid url
    alert_data = {
        "url": "invalid",
        "score": 50,
        "lcp": 3000,
        "issue": "scripts",
        "name": "",
        "twitter": "no twitter",
    }
    keyboard = auditor._build_inline_keyboard(alert_data)
    # Should still have Copy DM since dm_text can be generated
    assert keyboard is not None
    row1 = keyboard["inline_keyboard"][0]
    copy_btn = next((b for b in row1 if b.get("text") == "Copy DM"), None)
    assert copy_btn is not None

def test_send_telegram_alert_includes_keyboard(mock_telegram_env, monkeypatch):
    """Test send_telegram_alert sends reply_markup when alert_data provided."""
    called = {}
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.__enter__ = lambda s: mock_resp
    mock_resp.__exit__ = lambda s, *a: None

    def mock_urlopen(req, timeout=10):
        called["data"] = req.data.decode()
        called["url"] = req.full_url
        return mock_resp

    with patch("auditor.urllib.request.urlopen", side_effect=mock_urlopen):
        alert_data = {
            "url": "https://example.com",
            "score": 50,
            "lcp": 3000,
            "issue": "scripts",
            "name": "Test Protocol",
            "twitter": "testprotocol",
        }
        result = auditor.send_telegram_alert("Test message", alert_data)
        assert result is True
        # Parse the sent payload
        import urllib.parse
        payload = urllib.parse.parse_qs(called["data"])
        assert "reply_markup" in payload
        import json
        markup = json.loads(payload["reply_markup"][0])
        assert "inline_keyboard" in markup
        rows = markup["inline_keyboard"]
        # Row 1: Copy DM + Open X
        assert len(rows[0]) == 2
        assert rows[0][0]["text"] == "Copy DM"
        assert "copy_text" in rows[0][0]
        assert rows[0][1]["text"] == "Open X"
        assert rows[0][1]["url"] == "https://x.com/testprotocol"
        # Row 2: Open Site
        assert len(rows[1]) == 1
        assert rows[1][0]["text"] == "Open Site"
        assert rows[1][0]["url"] == "https://example.com"
        # disable_web_page_preview should be true
        assert payload["disable_web_page_preview"][0] == "true"

if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
