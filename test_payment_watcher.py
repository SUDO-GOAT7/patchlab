#!/usr/bin/env python3
"""
Offline pytest suite for PatchLab Payment Watcher.
Mocks RPC (urllib) and DB (psycopg) so no network or Neon is required.
"""
import json
import os
import sys
from unittest.mock import patch, MagicMock, ANY
import pytest

sys.path.insert(0, os.path.dirname(__file__))
import payment_watcher


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_mock_db(cursor_return=None):
    """Return (conn, cur) MagicMocks. cur.fetchone() returns cursor_return."""
    conn = MagicMock()
    cur = MagicMock()
    conn.cursor.return_value = cur
    cur.fetchone.return_value = cursor_return  # (value,) or None
    return conn, cur


# ---------------------------------------------------------------------------
# Base: finalized upper bound + default cursor (finalized - 18000)
# ---------------------------------------------------------------------------

def test_base_finalized_upper_bound():
    """eth_getBlockByNumber('finalized') is used as the upper bound, not 'latest'."""
    conn, cur = make_mock_db(cursor_return=None)
    finalized_block = 100000

    seen_chunks = []

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        if method == "eth_getBlockByNumber":
            assert payload["params"][0] == "finalized"
            return {"jsonrpc": "2.0", "id": 1, "result": {"number": hex(finalized_block)}}
        # eth_getLogs
        params = payload["params"][0]
        seen_chunks.append((int(params["fromBlock"], 16), int(params["toBlock"], 16)))
        # All chunks must end at or before finalized_block
        assert int(params["toBlock"], 16) <= finalized_block
        assert int(params["fromBlock"], 16) >= finalized_block - 18000
        return {"jsonrpc": "2.0", "id": 1, "result": []}

    with patch("payment_watcher.rpc_call", side_effect=route):
        result = payment_watcher.check_base_payments(conn, cur)
    assert result == []
    # Last chunk must end exactly at finalized_block
    assert seen_chunks, "no chunks were scanned"
    assert seen_chunks[-1][1] == finalized_block, f"last chunk {seen_chunks[-1]} != finalized {finalized_block}"


def test_base_default_cursor_finalized_minus_18000():
    """With no cursor, since_block defaults to finalized - 18000."""
    conn, cur = make_mock_db(cursor_return=None)
    finalized_block = 20000
    expected_since = finalized_block - 18000

    seen_chunks = []

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        if method == "eth_getBlockByNumber":
            return {"jsonrpc": "2.0", "id": 1, "result": {"number": hex(finalized_block)}}
        params = payload["params"][0]
        seen_chunks.append((int(params["fromBlock"], 16), int(params["toBlock"], 16)))
        return {"jsonrpc": "2.0", "id": 1, "result": []}

    with patch("payment_watcher.rpc_call", side_effect=route):
        result = payment_watcher.check_base_payments(conn, cur)
    assert result == []
    assert seen_chunks[0][0] == expected_since, f"expected since={expected_since}, got {seen_chunks[0][0]}"


# ---------------------------------------------------------------------------
# Base: 1,000-block chunking
# ---------------------------------------------------------------------------

def test_base_chunking_1000_blocks():
    """eth_getLogs paginated in <=1000-block chunks from cursor to finalized."""
    conn, cur = make_mock_db(cursor_return=(5000,))  # cursor at block 5000
    finalized_block = 7000

    seen_chunks = []

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        if method == "eth_getBlockByNumber":
            return {"jsonrpc": "2.0", "id": 1, "result": {"number": hex(finalized_block)}}
        params = payload["params"][0]
        seen_chunks.append((int(params["fromBlock"], 16), int(params["toBlock"], 16)))
        return {"jsonrpc": "2.0", "id": 1, "result": []}

    with patch("payment_watcher.rpc_call", side_effect=route):
        payment_watcher.check_base_payments(conn, cur)

    # chunks: 5001-6000, 6001-7000
    assert seen_chunks[0] == (5001, 6000), seen_chunks
    assert seen_chunks[1] == (6001, 7000), seen_chunks
    for fb, tb in seen_chunks:
        assert tb - fb + 1 <= 1000, f"chunk too large: {fb}-{tb}"


# ---------------------------------------------------------------------------
# Base: cursor unchanged if a chunk fails
# ---------------------------------------------------------------------------

def test_base_cursor_unchanged_on_chunk_failure():
    """If an eth_getLogs chunk returns None, cursor is not advanced past it."""
    conn, cur = make_mock_db(cursor_return=(5000,))
    finalized_block = 7000

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        if method == "eth_getBlockByNumber":
            return {"jsonrpc": "2.0", "id": 1, "result": {"number": hex(finalized_block)}}
        params = payload["params"][0]
        # Fail the second chunk (6001-7000)
        if int(params["fromBlock"], 16) == 6001:
            return None
        return {"jsonrpc": "2.0", "id": 1, "result": []}

    with patch("payment_watcher.rpc_call", side_effect=route):
        payment_watcher.check_base_payments(conn, cur)

    # No cursor upsert (INSERT/UPDATE on watcher_cursors) should be attempted.
    # SELECT reads of the cursor are fine; only writes indicate cursor advancement.
    write_calls = [c for c in cur.execute.call_args_list
                   if "watcher_cursors" in str(c) and ("INSERT" in str(c) or "UPDATE" in str(c))]
    assert len(write_calls) == 0, f"cursor should not advance on chunk failure, got {write_calls}"


# ---------------------------------------------------------------------------
# Base: real log parsing (topic2 = padded recipient, 6 decimals)
# ---------------------------------------------------------------------------

def test_base_log_parsing():
    """Base Transfer log: topic2 padded recipient, data = raw amount, 6 decimals."""
    conn, cur = make_mock_db(cursor_return=(999,))  # since_block = 1000
    finalized_block = 1000
    sender_hex = "0x" + "11" * 20
    dest_padded = "0x" + "0" * 24 + payment_watcher.BASE_DESTINATION[2:]

    log = {
        "data": "0x0000000000000000000000000000000000000000000000000000001c9c380",  # 30 USDC
        "topics": [
            "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef",
            "0x" + "0" * 24 + sender_hex[2:],
            dest_padded,
        ],
        "transactionHash": "0xabc123",
        "blockNumber": "0x3e8",  # 1000
    }

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        if method == "eth_getBlockByNumber":
            return {"jsonrpc": "2.0", "id": 1, "result": {"number": hex(finalized_block)}}
        return {"jsonrpc": "2.0", "id": 1, "result": [log]}

    with patch("payment_watcher.rpc_call", side_effect=route):
        result = payment_watcher.check_base_payments(conn, cur)

    assert len(result) == 1
    assert result[0]["tx_hash"] == "0xabc123"
    assert result[0]["chain"] == "base"
    assert result[0]["amount_usdc"] == 30.0
    assert result[0]["sender"] == "0x" + "11" * 20
    assert result[0]["block_number"] == 1000


# ---------------------------------------------------------------------------
# Solana: empty getTokenAccountsByOwner handled cleanly
# ---------------------------------------------------------------------------

def test_solana_no_token_accounts():
    """Empty result.value from getTokenAccountsByOwner -> no crash, empty result."""
    conn, cur = make_mock_db()

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        if method == "getTokenAccountsByOwner":
            return {"jsonrpc": "2.0", "id": 1, "result": {"value": []}}
        return {"jsonrpc": "2.0", "id": 1, "result": None}

    with patch("payment_watcher.rpc_call", side_effect=route):
        result = payment_watcher.check_solana_payments(conn, cur)
    assert result == []


# ---------------------------------------------------------------------------
# Solana: until cursor omitted on first run, present on subsequent
# ---------------------------------------------------------------------------

def test_solana_until_cursor_omitted_first_run():
    """First run: getSignaturesForAddress called without 'until'."""
    conn, cur = make_mock_db(cursor_return=None)
    ata = "ATA1234567890123456789012345678901234567890"

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        params = payload["params"][1] if len(payload["params"]) > 1 else {}
        if method == "getTokenAccountsByOwner":
            return {"jsonrpc": "2.0", "id": 1, "result": {"value": [{"pubkey": ata}]}}
        if method == "getSignaturesForAddress":
            assert "until" not in params, f"until should be omitted on first run, got {params}"
            return {"jsonrpc": "2.0", "id": 1, "result": []}
        return {"jsonrpc": "2.0", "id": 1, "result": None}

    with patch("payment_watcher.rpc_call", side_effect=route):
        payment_watcher.check_solana_payments(conn, cur)


def test_solana_until_cursor_used_on_subsequent_run():
    """Subsequent run: getSignaturesForAddress called with 'until'=cursor."""
    conn, cur = make_mock_db(cursor_return=("sig_cursor_abc",))
    ata = "ATA1234567890123456789012345678901234567890"

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        params = payload["params"][1] if len(payload["params"]) > 1 else {}
        if method == "getTokenAccountsByOwner":
            return {"jsonrpc": "2.0", "id": 1, "result": {"value": [{"pubkey": ata}]}}
        if method == "getSignaturesForAddress":
            assert params.get("until") == "sig_cursor_abc", f"until should be cursor, got {params}"
            return {"jsonrpc": "2.0", "id": 1, "result": []}
        return {"jsonrpc": "2.0", "id": 1, "result": None}

    with patch("payment_watcher.rpc_call", side_effect=route):
        payment_watcher.check_solana_payments(conn, cur)


# ---------------------------------------------------------------------------
# Solana: before pagination on full page
# ---------------------------------------------------------------------------

def test_solana_before_pagination_full_page():
    """When a page hits the limit, 'before' is used to fetch the next older batch."""
    conn, cur = make_mock_db(cursor_return=None)
    ata = "ATA1234567890123456789012345678901234567890"

    calls = []

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        params = payload["params"][1] if len(payload["params"]) > 1 else {}
        if method == "getTokenAccountsByOwner":
            return {"jsonrpc": "2.0", "id": 1, "result": {"value": [{"pubkey": ata}]}}
        if method == "getSignaturesForAddress":
            calls.append(params.copy())
            if len(calls) == 1:
                # First page: full, no before/until
                return {"jsonrpc": "2.0", "id": 1, "result": [
                    {"signature": f"sig_newest_{i}"} for i in range(payment_watcher.SOLANA_PAGE_LIMIT)
                ]}
            # Second page: uses before
            assert "before" in params, f"expected 'before' on page 2, got {params}"
            return {"jsonrpc": "2.0", "id": 1, "result": [{"signature": "sig_older"}]}
        if method == "getTransaction":
            return {"jsonrpc": "2.0", "id": 2, "result": {
                "meta": {"err": None, "preTokenBalances": [], "postTokenBalances": []}
            }}
        return {"jsonrpc": "2.0", "id": 1, "result": None}

    with patch("payment_watcher.rpc_call", side_effect=route):
        result = payment_watcher.check_solana_payments(conn, cur)

    assert len(calls) == 2, f"expected 2 pages, got {len(calls)}: {calls}"
    assert "before" in calls[1]


# ---------------------------------------------------------------------------
# Solana: oldest-to-newest order
# ---------------------------------------------------------------------------

def test_solana_oldest_to_newest():
    """Sigs reversed to process oldest-to-newest."""
    conn, cur = make_mock_db(cursor_return=None)
    ata = "ATA1234567890123456789012345678901234567890"

    processed_order = []

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        if method == "getTokenAccountsByOwner":
            return {"jsonrpc": "2.0", "id": 1, "result": {"value": [{"pubkey": ata}]}}
        if method == "getSignaturesForAddress":
            # RPC returns newest-to-oldest: [newest, middle, oldest]
            return {"jsonrpc": "2.0", "id": 1, "result": [
                {"signature": "sig_newest"},
                {"signature": "sig_middle"},
                {"signature": "sig_oldest"},
            ]}
        if method == "getTransaction":
            sig = payload["params"][0]
            processed_order.append(sig)
            return {"jsonrpc": "2.0", "id": 2, "result": {
                "meta": {"err": None, "preTokenBalances": [], "postTokenBalances": []}
            }}
        return {"jsonrpc": "2.0", "id": 1, "result": None}

    with patch("payment_watcher.rpc_call", side_effect=route):
        payment_watcher.check_solana_payments(conn, cur)

    assert processed_order == ["sig_oldest", "sig_middle", "sig_newest"], processed_order


# ---------------------------------------------------------------------------
# Solana: cursor unchanged on failed tx
# ---------------------------------------------------------------------------

def test_solana_cursor_unchanged_on_failed_tx():
    """If getTransaction fails for a tx, cursor not advanced past it."""
    conn, cur = make_mock_db(cursor_return=None)
    ata = "ATA1234567890123456789012345678901234567890"

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        if method == "getTokenAccountsByOwner":
            return {"jsonrpc": "2.0", "id": 1, "result": {"value": [{"pubkey": ata}]}}
        if method == "getSignaturesForAddress":
            return {"jsonrpc": "2.0", "id": 1, "result": [{"signature": "sig_bad"}, {"signature": "sig_good"}]}
        if method == "getTransaction":
            sig = payload["params"][0]
            if sig == "sig_bad":
                return None  # RPC failure
            return {"jsonrpc": "2.0", "id": 2, "result": {
                "meta": {"err": None, "preTokenBalances": [], "postTokenBalances": []}
            }}
        return {"jsonrpc": "2.0", "id": 1, "result": None}

    with patch("payment_watcher.rpc_call", side_effect=route):
        result = payment_watcher.check_solana_payments(conn, cur)

    # sig_bad skipped (None), sig_good processed but no balances -> no payments
    assert result == []
    # Cursor upsert (INSERT/UPDATE on watcher_cursors) only if payments exist.
    # SELECT reads of the cursor are fine; none should exist here either since
    # cursor_return=None means _db_get_solana_cursor returns None without a SELECT?
    # Actually _db_get_solana_cursor does a SELECT. So we only check for writes.
    write_calls = [c for c in cur.execute.call_args_list
                   if "watcher_cursors" in str(c) and ("INSERT" in str(c) or "UPDATE" in str(c))]
    assert len(write_calls) == 0, f"cursor should not advance, got {write_calls}"


# ---------------------------------------------------------------------------
# Solana: meta.err != None skipped
# ---------------------------------------------------------------------------

def test_solana_meta_err_skipped():
    """Transaction with meta.err != None is skipped, not counted as payment."""
    conn, cur = make_mock_db(cursor_return=None)
    ata = "ATA1234567890123456789012345678901234567890"

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        if method == "getTokenAccountsByOwner":
            return {"jsonrpc": "2.0", "id": 1, "result": {"value": [{"pubkey": ata}]}}
        if method == "getSignaturesForAddress":
            return {"jsonrpc": "2.0", "id": 1, "result": [{"signature": "sig_failed"}]}
        if method == "getTransaction":
            return {"jsonrpc": "2.0", "id": 2, "result": {
                "meta": {"err": {"InstructionError": [0, 1]}, "preTokenBalances": [], "postTokenBalances": []}
            }}
        return {"jsonrpc": "2.0", "id": 1, "result": None}

    with patch("payment_watcher.rpc_call", side_effect=route):
        result = payment_watcher.check_solana_payments(conn, cur)
    assert result == []


# ---------------------------------------------------------------------------
# Solana: spoofed mint rejected (requires BOTH owner and mint)
# ---------------------------------------------------------------------------

def test_solana_spoofed_mint_rejected():
    """postTokenBalance with right owner but wrong mint is ignored."""
    conn, cur = make_mock_db(cursor_return=None)
    ata = "ATA1234567890123456789012345678901234567890"
    wrong_mint = "So11111111111111111111111111111111111111112"

    tx_result = {
        "meta": {
            "err": None,
            "preTokenBalances": [
                {"mint": wrong_mint, "owner": payment_watcher.SOLANA_DESTINATION, "uiTokenAmount": {"amount": "0"}},
                {"mint": payment_watcher.SOLANA_USDC_MINT, "owner": payment_watcher.SOLANA_DESTINATION, "uiTokenAmount": {"amount": "0"}},
            ],
            "postTokenBalances": [
                {"mint": wrong_mint, "owner": payment_watcher.SOLANA_DESTINATION, "uiTokenAmount": {"amount": "1000000"}},
                {"mint": payment_watcher.SOLANA_USDC_MINT, "owner": payment_watcher.SOLANA_DESTINATION, "uiTokenAmount": {"amount": "0"}},
            ],
        }
    }

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        if method == "getTokenAccountsByOwner":
            return {"jsonrpc": "2.0", "id": 1, "result": {"value": [{"pubkey": ata}]}}
        if method == "getSignaturesForAddress":
            return {"jsonrpc": "2.0", "id": 1, "result": [{"signature": "sig"}]}
        if method == "getTransaction":
            return {"jsonrpc": "2.0", "id": 2, "result": tx_result}
        return {"jsonrpc": "2.0", "id": 1, "result": None}

    with patch("payment_watcher.rpc_call", side_effect=route):
        result = payment_watcher.check_solana_payments(conn, cur)
    assert result == [], f"spoofed mint should be rejected, got {result}"


# ---------------------------------------------------------------------------
# Solana: sender from top-level transfer (without info.mint)
# ---------------------------------------------------------------------------

def test_solana_sender_top_level_transfer_no_mint():
    """Plain 'transfer' instruction without info.mint still yields sender."""
    conn, cur = make_mock_db(cursor_return=None)
    ata = "ATA1234567890123456789012345678901234567890"
    sender_wallet = "SenderWallet1234567890123456789012345678901234"

    tx_result = {
        "transaction": {
            "message": {
                "instructions": [
                    {
                        "parsed": {
                            "type": "transfer",
                            "info": {
                                "source": sender_wallet,
                                "destination": ata,
                                # no 'mint' field — plain transfer
                            },
                        }
                    }
                ]
            }
        },
        "meta": {
            "err": None,
            "preTokenBalances": [
                {"mint": payment_watcher.SOLANA_USDC_MINT, "owner": payment_watcher.SOLANA_DESTINATION, "uiTokenAmount": {"amount": "0"}},
            ],
            "postTokenBalances": [
                {"mint": payment_watcher.SOLANA_USDC_MINT, "owner": payment_watcher.SOLANA_DESTINATION, "uiTokenAmount": {"amount": "199000000"}},
            ],
        },
    }

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        if method == "getTokenAccountsByOwner":
            return {"jsonrpc": "2.0", "id": 1, "result": {"value": [{"pubkey": ata}]}}
        if method == "getSignaturesForAddress":
            return {"jsonrpc": "2.0", "id": 1, "result": [{"signature": "sig"}]}
        if method == "getTransaction":
            return {"jsonrpc": "2.0", "id": 2, "result": tx_result}
        return {"jsonrpc": "2.0", "id": 1, "result": None}

    with patch("payment_watcher.rpc_call", side_effect=route):
        result = payment_watcher.check_solana_payments(conn, cur)

    assert len(result) == 1
    assert result[0]["sender"] == sender_wallet
    assert result[0]["amount_usdc"] == 199.0


# ---------------------------------------------------------------------------
# Solana: sender from inner transferChecked (with ATA destination)
# ---------------------------------------------------------------------------

def test_solana_sender_inner_transfer_checked():
    """CPI transferChecked in innerInstructions yields sender; destination matched to ATA."""
    conn, cur = make_mock_db(cursor_return=None)
    ata = "ATA1234567890123456789012345678901234567890"
    sender_wallet = "InnerSender12345678901234567890123456789012"

    tx_result = {
        "transaction": {
            "message": {
                "instructions": []  # no top-level transfer
            }
        },
        "meta": {
            "err": None,
            "innerInstructions": [
                {
                    "instructions": [
                        {
                            "parsed": {
                                "type": "transferChecked",
                                "info": {
                                    "source": sender_wallet,
                                    "destination": ata,
                                    "mint": payment_watcher.SOLANA_USDC_MINT,
                                },
                            }
                        }
                    ]
                }
            ],
            "preTokenBalances": [
                {"mint": payment_watcher.SOLANA_USDC_MINT, "owner": payment_watcher.SOLANA_DESTINATION, "uiTokenAmount": {"amount": "0"}},
            ],
            "postTokenBalances": [
                {"mint": payment_watcher.SOLANA_USDC_MINT, "owner": payment_watcher.SOLANA_DESTINATION, "uiTokenAmount": {"amount": "49000000"}},
            ],
        },
    }

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        if method == "getTokenAccountsByOwner":
            return {"jsonrpc": "2.0", "id": 1, "result": {"value": [{"pubkey": ata}]}}
        if method == "getSignaturesForAddress":
            return {"jsonrpc": "2.0", "id": 1, "result": [{"signature": "sig"}]}
        if method == "getTransaction":
            return {"jsonrpc": "2.0", "id": 2, "result": tx_result}
        return {"jsonrpc": "2.0", "id": 1, "result": None}

    with patch("payment_watcher.rpc_call", side_effect=route):
        result = payment_watcher.check_solana_payments(conn, cur)

    assert len(result) == 1
    assert result[0]["sender"] == sender_wallet
    assert result[0]["amount_usdc"] == 49.0


# ---------------------------------------------------------------------------
# Solana: fallback unknown keeps valid payment
# ---------------------------------------------------------------------------

def test_solana_sender_fallback_unknown_keeps_payment():
    """When sender can't be determined, payment is kept with sender='unknown'."""
    conn, cur = make_mock_db(cursor_return=None)
    ata = "ATA1234567890123456789012345678901234567890"

    tx_result = {
        "transaction": {"message": {"instructions": []}},
        "meta": {
            "err": None,
            "innerInstructions": [],
            "preTokenBalances": [
                {"mint": payment_watcher.SOLANA_USDC_MINT, "owner": payment_watcher.SOLANA_DESTINATION, "uiTokenAmount": {"amount": "0"}},
            ],
            "postTokenBalances": [
                {"mint": payment_watcher.SOLANA_USDC_MINT, "owner": payment_watcher.SOLANA_DESTINATION, "uiTokenAmount": {"amount": "1000000"}},
            ],
        },
    }

    def route(url, payload, *args, **kwargs):
        method = payload.get("method")
        if method == "getTokenAccountsByOwner":
            return {"jsonrpc": "2.0", "id": 1, "result": {"value": [{"pubkey": ata}]}}
        if method == "getSignaturesForAddress":
            return {"jsonrpc": "2.0", "id": 1, "result": [{"signature": "sig"}]}
        if method == "getTransaction":
            return {"jsonrpc": "2.0", "id": 2, "result": tx_result}
        return {"jsonrpc": "2.0", "id": 1, "result": None}

    with patch("payment_watcher.rpc_call", side_effect=route):
        result = payment_watcher.check_solana_payments(conn, cur)

    assert len(result) == 1
    assert result[0]["sender"] == "unknown"
    assert result[0]["amount_usdc"] == 1.0


# ---------------------------------------------------------------------------
# Reliability: rpc_call 3x exponential backoff
# ---------------------------------------------------------------------------

def test_rpc_call_exhausts_retries_returns_none():
    """rpc_call retries 3x then returns None; sleeps with backoff between attempts."""
    sleep_calls = []
    with patch("payment_watcher.urllib.request.urlopen", side_effect=ConnectionError("network down")):
        with patch("payment_watcher.time.sleep", side_effect=lambda s: sleep_calls.append(s)):
            result = payment_watcher.rpc_call("http://x", {"method": "test"})
    assert result is None
    assert len(sleep_calls) == 2, f"expected 2 sleeps (after attempt 1 and 2), got {sleep_calls}"
    assert sleep_calls[0] > 0 and sleep_calls[1] > 0, sleep_calls


def test_rpc_call_succeeds_on_retry():
    """rpc_call succeeds on 2nd attempt after 1 failure."""
    mock_resp = MagicMock()
    mock_resp.read.return_value = json.dumps({"jsonrpc": "2.0", "id": 1, "result": "ok"}).encode()
    mock_resp.__enter__.return_value = mock_resp

    with patch("payment_watcher.urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.side_effect = [ConnectionError("transient"), mock_resp]
        with patch("payment_watcher.time.sleep"):
            result = payment_watcher.rpc_call("http://x", {"method": "test"})
    assert result == {"jsonrpc": "2.0", "id": 1, "result": "ok"}
    assert mock_urlopen.call_count == 2


# ---------------------------------------------------------------------------
# Reliability: Telegram alert + non-zero exit on persistent RPC/DB failure
# ---------------------------------------------------------------------------

def test_main_db_unavailable_sends_telegram_and_exits_nonzero():
    """DB unavailable -> send_telegram_error called + exit code 1."""
    def fake_get_env(name):
        if name == "DATABASE_URL":
            return "postgres://mock"
        return None  # TG creds not needed since we patch send_telemetry_error directly

    with patch("payment_watcher.get_conn", return_value=None):
        with patch("payment_watcher._get_env", side_effect=fake_get_env):
            with patch("payment_watcher.send_telegram_error") as mock_tg_err:
                rc = payment_watcher.main()
    assert rc == 1
    mock_tg_err.assert_called_once()
    assert "DB unavailable" in mock_tg_err.call_args[0][0]


def test_main_database_url_missing_exits_nonzero():
    """No DATABASE_URL -> send_telegram_alert called + exit code 1."""
    def fake_get_env(name):
        if name == "DATABASE_URL":
            return None
        if name == "TG_BOT_TOKEN":
            return "test_token"
        if name == "TG_CHAT_ID":
            return "123456"
        return None

    with patch("payment_watcher._get_env", side_effect=fake_get_env):
        with patch("payment_watcher.send_telegram_alert") as mock_tg:
            rc = payment_watcher.main()
    assert rc == 1
    mock_tg.assert_called_once()


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])