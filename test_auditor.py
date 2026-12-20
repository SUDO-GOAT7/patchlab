#!/usr/bin/env python3
"""
Offline pytest suite for PatchLab Auditor.
Mocks PageSpeed API, Neon DB, and Telegram API.
"""
import json
import os
import sys
from unittest.mock import patch, MagicMock, Mock, ANY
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
    with patch("auditor.get_conn", return_value=mock_conn):
        yield mock_cur

@pytest.fixture
def mock_telegram_env(monkeypatch):
    monkeypatch.setenv("TG_BOT_TOKEN", "test_token")
    monkeypatch.setenv("TG_CHAT_ID", "123456")

# --- Existing tests ---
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
    assert "$199" not in draft
    assert "USDC" not in draft
    assert "flat" not in draft
    assert "48h" in draft or "48 hour" in draft
    assert "60-sec teardown" in draft

def test_upsert_lead_calls_db(mock_db, mock_psi_response):
    score, lcp, issue = auditor.parse_psi(mock_psi_response)
    draft = auditor.generate_outreach("https://example.com", score, lcp, issue)
    auditor.upsert_lead("https://example.com", score, lcp, issue, draft)
    mock_db.execute.assert_called_once()
    call_args = mock_db.execute.call_args[0]
    assert call_args[1] == ("https://example.com", 38, 5200, issue, draft, ANY)
    sql = call_args[0]
    assert "ON CONFLICT (url) DO UPDATE" in sql

def test_init_db_creates_tables(mock_db):
    auditor.init_db()
    assert mock_db.execute.call_count == 3  # leads + payments tables + block_number migration
    calls = [c[0][0] for c in mock_db.execute.call_args_list]
    assert any("CREATE TABLE IF NOT EXISTS patchlab_leads" in c for c in calls)
    assert any("CREATE TABLE IF NOT EXISTS patchlab_payments" in c for c in calls)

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

# --- New Telegram tests ---
def test_send_telegram_alert_noop_without_env(monkeypatch):
    monkeypatch.delenv("TG_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TG_CHAT_ID", raising=False)
    result = auditor.send_telegram_alert("test message")
    assert result is False

@patch("auditor.urllib.request.urlopen")
def test_send_telegram_alert_success(mock_urlopen, mock_telegram_env):
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_urlopen.return_value.__enter__.return_value = mock_resp
    
    result = auditor.send_telegram_alert("test message")
    assert result is True
    mock_urlopen.assert_called_once()
    args, kwargs = mock_urlopen.call_args
    req = args[0]
    assert "sendMessage" in req.full_url
    assert "test_token" in req.full_url

@patch("auditor.urllib.request.urlopen")
def test_send_telegram_alert_failure(mock_urlopen, mock_telegram_env):
    mock_urlopen.side_effect = Exception("network error")
    result = auditor.send_telegram_alert("test message")
    assert result is False

def test_format_lead_alert():
    msg = auditor.format_lead_alert(
        "https://example.com", 38, 5200, "render-blocking", "test outreach"
    )
    assert "New PatchLab Lead" in msg
    assert "example.com" in msg
    assert "38/100" in msg
    assert "5.2s" in msg
    assert "render-blocking" in msg
    assert "test outreach" in msg

# --- Payment watcher tests ---
# Import payment_watcher dynamically since it's a separate file
@pytest.fixture
def payment_watcher_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("payment_watcher", os.path.join(os.path.dirname(__file__), "payment_watcher.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules["payment_watcher"] = module
    spec.loader.exec_module(module)
    return module

def test_classify_tier(payment_watcher_module):
    assert payment_watcher_module.classify_tier(49) == "Audit"
    assert payment_watcher_module.classify_tier(199) == "Speed Rescue"
    assert payment_watcher_module.classify_tier(349) == "Rescue + Security"
    assert payment_watcher_module.classify_tier(48) == "Audit"  # within slippage
    assert payment_watcher_module.classify_tier(200) == "Speed Rescue"
    assert payment_watcher_module.classify_tier(350) == "Rescue + Security"
    assert "Custom" in payment_watcher_module.classify_tier(100)

@patch("payment_watcher.urllib.request.urlopen")
def test_check_base_payments(mock_urlopen, payment_watcher_module, monkeypatch):
    # Mock RPC response with one Transfer event
    mock_response = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": [{
            "data": "0x0000000000000000000000000000000000000000000000000000000001c9c380",  # 30,000,000 = 30 USDC (6 decimals)
            "topics": [
                "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef",
                "0x0000000000000000000000001111111111111111111111111111111111111111",  # from
                "0x000000000000000000000000c2f0c0963b593cf594926a0e66a050bf775ecb0b"   # to (destination)
            ],
            "transactionHash": "0xabc123",
            "blockNumber": "0x1000"
        }]
    }
    mock_resp = MagicMock()
    mock_resp.read.return_value = json.dumps(mock_response).encode()
    mock_resp.__enter__.return_value = mock_resp
    mock_urlopen.return_value = mock_resp
    
    monkeypatch.setattr(payment_watcher_module, "BASE_RPC", "http://mock")
    
    payments = payment_watcher_module.check_base_payments()
    assert len(payments) == 1
    assert payments[0]["tx_hash"] == "0xabc123"
    assert payments[0]["chain"] == "base"
    assert payments[0]["amount_usdc"] == 30.0
    assert payments[0]["sender"] == "0x1111111111111111111111111111111111111111"

@patch("payment_watcher.urllib.request.urlopen")
def test_check_solana_payments(mock_urlopen, payment_watcher_module, monkeypatch):
    # Mock getSignaturesForAddress
    sig_response = {
        "jsonrpc": "2.0", "id": 1,
        "result": [{"signature": "sol_sig_123"}]
    }
    # Mock getTransaction
    tx_response = {
        "jsonrpc": "2.0", "id": 2,
        "result": {
            "meta": {
                "err": None,
                "preTokenBalances": [
                    {"mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "owner": "sender123", "uiTokenAmount": {"amount": "199000000"}},
                    {"mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "owner": "Go9kUjCdDoDufmW1zC3UkWTgFNdDk1hf8q514tjf4MqD", "uiTokenAmount": {"amount": "0"}}
                ],
                "postTokenBalances": [
                    {"mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "owner": "sender123", "uiTokenAmount": {"amount": "0"}},
                    {"mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "owner": "Go9kUjCdDoDufmW1zC3UkWTgFNdDk1hf8q514tjf4MqD", "uiTokenAmount": {"amount": "199000000"}}
                ]
            }
        }
    }
    
    mock_resp1 = MagicMock()
    mock_resp1.read.return_value = json.dumps(sig_response).encode()
    mock_resp1.__enter__.return_value = mock_resp1
    
    mock_resp2 = MagicMock()
    mock_resp2.read.return_value = json.dumps(tx_response).encode()
    mock_resp2.__enter__.return_value = mock_resp2
    
    mock_urlopen.side_effect = [mock_resp1, mock_resp2]
    monkeypatch.setattr(payment_watcher_module, "SOLANA_RPC", "http://mock")
    
    payments = payment_watcher_module.check_solana_payments()
    assert len(payments) == 1
    assert payments[0]["tx_hash"] == "sol_sig_123"
    assert payments[0]["chain"] == "solana"
    assert payments[0]["amount_usdc"] == 199.0
    assert payments[0]["sender"] == "sender123"

def test_format_payment_alert(payment_watcher_module):
    msg = payment_watcher_module.format_payment_alert("base", 199.0, "0xabc", "0xtx123", "Speed Rescue")
    assert "New USDC Payment (Base)" in msg
    assert "$199 USDC" in msg
    assert "Speed Rescue" in msg
    assert "0xabc" in msg
    assert "basescan.org/tx/0xtx123" in msg
    
    msg2 = payment_watcher_module.format_payment_alert("solana", 49.0, "sender456", "sol_sig_789", "Audit")
    assert "New USDC Payment (Solana)" in msg2
    assert "solscan.io/tx/sol_sig_789" in msg2

# --- Integration test: auditor main sends telegram on lead ---
@patch("auditor.send_telegram_alert")
def test_main_sends_telegram_on_lead(mock_send_tg, mock_db, mock_psi_response, monkeypatch, mock_telegram_env):
    def mock_fetch(url):
        return mock_psi_response
    monkeypatch.setattr(auditor, "fetch_psi", mock_fetch)
    with patch.object(sys, "argv", ["auditor.py", "https://slow.com"]):
        auditor.main()
    mock_send_tg.assert_called_once()
    call_msg = mock_send_tg.call_args[0][0]
    assert "New PatchLab Lead" in call_msg
    assert "slow.com" in call_msg

if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
