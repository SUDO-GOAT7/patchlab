#!/usr/bin/env python3
"""
PatchLab Payment Watcher - Monitors Base & Solana for incoming USDC payments.
Usage: python payment_watcher.py
Env: DATABASE_URL (required), TG_BOT_TOKEN (optional), TG_CHAT_ID (optional)
"""
import json
import os
import sys
import time
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime
from typing import Optional, List, Dict, Any

try:
    import psycopg
except Exception:
    psycopg = None

def _get_env(name: str) -> Optional[str]:
    return os.environ.get(name)

# Chain configurations
BASE_RPC = "https://mainnet.base.org"
BASE_USDC_CONTRACT = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
BASE_DESTINATION = "0xc2f0c0963b593cf594926a0e66a050bf775ecb0b".lower()
BASE_DECIMALS = 6
BASE_BLOCKS_PER_CHUNK = 1000
BASE_FIRST_RUN_LOOKBACK_BLOCKS = 18000  # ~1 hour at 5 blocks/sec (200ms canonical)

SOLANA_RPC = "https://api.mainnet-beta.solana.com"
SOLANA_USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOLANA_DESTINATION = "Go9kUjCdDoDufmW1zC3UkWTgFNdDk1hf8q514tjf4MqD"
SOLANA_DECIMALS = 6
SOLANA_PAGE_LIMIT = 50

TIER_THRESHOLDS = {
    49: "Audit",
    199: "Speed Rescue",
    349: "Rescue + Security",
}

def get_conn():
    database_url = _get_env("DATABASE_URL")
    if not database_url or psycopg is None:
        return None
    try:
        return psycopg.connect(database_url)
    except Exception as e:
        print(f"[warn] DB connection failed: {e}", file=sys.stderr)
        return None

def init_db():
    conn = get_conn()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS patchlab_payments (
                    tx_hash TEXT PRIMARY KEY,
                    chain TEXT NOT NULL,
                    amount_usdc NUMERIC NOT NULL,
                    sender TEXT NOT NULL,
                    block_number BIGINT,
                    seen_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)
            cur.execute("ALTER TABLE patchlab_payments ADD COLUMN IF NOT EXISTS block_number BIGINT;")
            # Dedicated cursor table — keeps pagination cursors out of patchlab_payments
            # so COUNT/SUM/MAX queries on payments are never polluted by cursor rows.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS watcher_cursors (
                    chain TEXT NOT NULL,
                    token_account TEXT,
                    cursor_value TEXT NOT NULL,
                    updated_at TIMESTAMPTZ DEFAULT NOW(),
                    PRIMARY KEY (chain, token_account)
                );
            """)
        conn.commit()
    finally:
        conn.close()

def send_telegram_alert(message: str) -> bool:
    tg_token = _get_env("TG_BOT_TOKEN")
    tg_chat_id = _get_env("TG_CHAT_ID")
    if not tg_token or not tg_chat_id:
        return False
    try:
        api_url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
        data = urllib.parse.urlencode({
            "chat_id": tg_chat_id,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true"
        }).encode()
        req = urllib.request.Request(api_url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as e:
        print(f"[warn] Telegram send failed: {e}", file=sys.stderr)
        return False

def send_telegram_error(message: str) -> None:
    if _get_env("TG_BOT_TOKEN") and _get_env("TG_CHAT_ID"):
        send_telegram_alert(f"⚠️ <b>PatchLab Payment Watcher error</b>\n{message}")

def rpc_call(url: str, payload: dict, timeout: int = 15, retries: int = 3) -> Optional[dict]:
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            data = json.dumps(payload).encode()
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}"
            print(f"[warn] RPC HTTP error: {e.code} (attempt {attempt}/{retries})", file=sys.stderr)
        except Exception as e:
            last_err = str(e)
            print(f"[warn] RPC call failed: {e} (attempt {attempt}/{retries})", file=sys.stderr)
        if attempt < retries:
            time.sleep(min(2 ** attempt, 10))
    print(f"[error] RPC exhausted after {retries} retries; last error: {last_err}", file=sys.stderr)
    return None

# ---------------------------------------------------------------------------
# Dedicated cursor helpers (watcher_cursors table)
# ---------------------------------------------------------------------------
def _db_get_base_cursor(cur) -> Optional[int]:
    cur.execute("SELECT cursor_value FROM watcher_cursors WHERE chain = 'base'")
    row = cur.fetchone()
    return int(row[0]) if row and row[0] else None

def _db_set_base_cursor(conn, cur, block_number: int) -> None:
    cur.execute(
        """
        INSERT INTO watcher_cursors (chain, cursor_value, updated_at)
        VALUES ('base', %s, %s)
        ON CONFLICT (chain, token_account) DO UPDATE
            SET cursor_value = EXCLUDED.cursor_value,
                updated_at = EXCLUDED.updated_at
        """,
        (str(block_number), datetime.now()),
    )
    conn.commit()

def _db_get_solana_cursor(cur, token_account: str) -> Optional[str]:
    cur.execute(
        "SELECT cursor_value FROM watcher_cursors WHERE chain = 'solana' AND token_account = %s",
        (token_account,),
    )
    row = cur.fetchone()
    return row[0] if row and row[0] else None

def _db_set_solana_cursor(conn, cur, token_account: str, signature: str) -> None:
    cur.execute(
        """
        INSERT INTO watcher_cursors (chain, token_account, cursor_value, updated_at)
        VALUES ('solana', %s, %s, %s)
        ON CONFLICT (chain, token_account) DO UPDATE
            SET cursor_value = EXCLUDED.cursor_value,
                updated_at = EXCLUDED.updated_at
        """,
        (token_account, signature, datetime.now()),
    )
    conn.commit()

# ---------------------------------------------------------------------------
# Base
# ---------------------------------------------------------------------------
def _check_finalized_block(conn, cur) -> Optional[int]:
    """Fetch finalized block number via eth_getBlockByNumber('finalized', false)."""
    result = rpc_call(BASE_RPC, {"jsonrpc": "2.0", "method": "eth_getBlockByNumber", "params": ["finalized", False], "id": 1})
    if not result or "result" not in result or not result["result"]:
        return None
    return int(result["result"]["number"], 16)

def _parse_base_logs(result: dict) -> List[Dict[str, Any]]:
    payments: List[Dict[str, Any]] = []
    if not result or "result" not in result or not result["result"]:
        return payments
    for log in result["result"]:
        try:
            amount_hex = log["data"]
            amount_raw = int(amount_hex, 16)
            amount_usdc = amount_raw / (10 ** BASE_DECIMALS)
            sender = "0x" + log["topics"][1][-40:].lower()
            tx_hash = log["transactionHash"]
            block_num = int(log["blockNumber"], 16)
            payments.append({
                "tx_hash": tx_hash,
                "chain": "base",
                "amount_usdc": amount_usdc,
                "sender": sender,
                "block_number": block_num,
            })
        except Exception as e:
            print(f"[warn] Failed to parse Base log: {e}", file=sys.stderr)
    return payments

def check_base_payments(conn: Optional[Any] = None, cur: Optional[Any] = None) -> List[Dict[str, Any]]:
    """Fetch USDC Transfer events to destination on Base, paginated in 1k-block chunks,
    bounded by the finalized block (not latest). When called without a DB connection
    (backward-compat path), falls back to a single eth_getLogs call."""
    transfer_topic = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
    dest_padded = BASE_DESTINATION[2:].zfill(64)

    if conn is None:
        params = {
            "fromBlock": "latest",
            "toBlock": "latest",
            "address": BASE_USDC_CONTRACT,
            "topics": [transfer_topic, None, "0x" + dest_padded],
        }
        result = rpc_call(BASE_RPC, {"jsonrpc": "2.0", "method": "eth_getLogs", "params": [params], "id": 1})
        return _parse_base_logs(result)

    own_conn = False
    if cur is None:
        cur = conn.cursor()
        own_conn = True

    try:
        finalized_block = _check_finalized_block(conn, cur)
        if finalized_block is None:
            print("[error] Base: could not determine finalized block", file=sys.stderr)
            return []

        base_cursor = _db_get_base_cursor(cur)
        if base_cursor is not None:
            since_block = base_cursor + 1
        else:
            since_block = max(0, finalized_block - BASE_FIRST_RUN_LOOKBACK_BLOCKS)

        if since_block > finalized_block:
            print(f"  Base: no new blocks to scan (since={since_block}, finalized={finalized_block})")
            return []

        payments: List[Dict[str, Any]] = []
        chunk_start = since_block

        while chunk_start <= finalized_block:
            chunk_end = min(chunk_start + BASE_BLOCKS_PER_CHUNK - 1, finalized_block)
            params = {
                "fromBlock": hex(chunk_start),
                "toBlock": hex(chunk_end),
                "address": BASE_USDC_CONTRACT,
                "topics": [transfer_topic, None, "0x" + dest_padded],
            }
            result = rpc_call(BASE_RPC, {"jsonrpc": "2.0", "method": "eth_getLogs", "params": [params], "id": 1})
            if result is None:
                print(f"[error] Base: eth_getLogs failed for blocks {chunk_start}-{chunk_end}; stopping cursor advance", file=sys.stderr)
                break
            payments.extend(_parse_base_logs(result))
            chunk_start = chunk_end + 1

        # Advance cursor only after chunks succeed; advance to last block we successfully read
        if payments:
            last_processed_block = max(p["block_number"] for p in payments)
            try:
                _db_set_base_cursor(conn, cur, last_processed_block)
            except Exception as e:
                print(f"[warn] Could not persist Base cursor: {e}", file=sys.stderr)
                conn.rollback()

        print(f"  Base: scanned blocks {since_block}-{finalized_block}, found {len(payments)} payments")
        return payments
    finally:
        if own_conn:
            conn.close()

# ---------------------------------------------------------------------------
# Solana
# ---------------------------------------------------------------------------
def _get_solana_token_accounts(conn: Optional[Any] = None, cur: Optional[Any] = None) -> List[str]:
    """Fetch USDC token accounts for SOLANA_DESTINATION; handle empty result.value."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getTokenAccountsByOwner",
        "params": [
            SOLANA_DESTINATION,
            {"mint": SOLANA_USDC_MINT},
            {"commitment": "finalized", "encoding": "jsonParsed"},
        ],
    }
    result = rpc_call(SOLANA_RPC, payload)
    if not result or "result" not in result or not result["result"]:
        print("[error] Solana: getTokenAccountsByOwner failed", file=sys.stderr)
        return []
    accounts = result["result"].get("value", []) or []
    pubkeys = [acc["pubkey"] for acc in accounts if "pubkey" in acc]
    if not pubkeys:
        print("  Solana: no USDC token accounts found for destination")
    return pubkeys

def _find_sender_in_instructions(instructions: List[dict], destination_ata: str, mint: str) -> str:
    """Scan parsed instructions for transfer/transferChecked matching destination ATA.

    Matches info.destination against the recipient TOKEN ACCOUNT (ATA), not the
    wallet owner. Enforces info.mint == mint only for transferChecked (plain
    transfer may omit info.mint).
    """
    for inst in instructions:
        parsed = inst.get("parsed", {})
        if not isinstance(parsed, dict):
            continue
        info = parsed.get("info", {})
        if not isinstance(info, dict):
            continue
        if parsed.get("type") not in ("transfer", "transferChecked"):
            continue
        if info.get("destination") != destination_ata:
            continue
        # Only enforce mint for transferChecked; plain transfer may omit it.
        if parsed.get("type") == "transferChecked" and info.get("mint") != mint:
            continue
        source = info.get("from") or info.get("source") or "unknown"
        return source
    return "unknown"

def _extract_solana_sender(tx: dict, destination_wallet: str, destination_ata: str, mint: str) -> str:
    """Extract sender from top-level instructions, innerInstructions (CPI/swaps),
    or token balance changes (fallback)."""
    # Check top-level message instructions (direct sends)
    message = tx.get("transaction", {}).get("message", {})
    instructions = message.get("instructions", [])
    sender = _find_sender_in_instructions(instructions, destination_ata, mint)
    if sender != "unknown":
        return sender

    # Check innerInstructions (CPI / swap programs)
    inner_instructions = tx.get("meta", {}).get("innerInstructions", [])
    for inner_block in inner_instructions:
        inner_insts = inner_block.get("instructions", [])
        sender = _find_sender_in_instructions(inner_insts, destination_ata, mint)
        if sender != "unknown":
            return sender

    # Fallback: derive sender from token balance changes (owner == wallet, mint check)
    meta = tx.get("meta", {})
    pre_balances = meta.get("preTokenBalances", [])
    post_balances = meta.get("postTokenBalances", [])
    for pre in pre_balances:
        if pre.get("mint") != mint or pre.get("owner") == destination_wallet:
            continue
        pre_amt = int(pre.get("uiTokenAmount", {}).get("amount", "0"))
        for post2 in post_balances:
            if post2.get("mint") == mint and post2.get("owner") == pre.get("owner"):
                post_amt = int(post2.get("uiTokenAmount", {}).get("amount", "0"))
                if pre_amt > post_amt:
                    return pre.get("owner")
    return "unknown"

def _parse_solana_tx(tx: dict, destination_wallet: str, destination_ata: str, mint: str) -> List[Dict[str, Any]]:
    """Parse a single getTransaction result into payment dicts."""
    payments: List[Dict[str, Any]] = []
    meta = tx.get("meta", {})
    if meta.get("err") is not None:
        return payments

    pre_balances = meta.get("preTokenBalances", [])
    post_balances = meta.get("postTokenBalances", [])

    for post in post_balances:
        if post.get("mint") != mint:
            continue
        if post.get("owner") != destination_wallet:
            continue

        pre_amount = 0
        for pre in pre_balances:
            if pre.get("mint") == mint and pre.get("owner") == destination_wallet:
                pre_amount = int(pre.get("uiTokenAmount", {}).get("amount", "0"))
                break

        post_amount = int(post.get("uiTokenAmount", {}).get("amount", "0"))
        diff = post_amount - pre_amount
        if diff <= 0:
            continue

        sender = _extract_solana_sender(tx, destination_wallet, destination_ata, mint)
        amount_usdc = diff / (10 ** SOLANA_DECIMALS)
        payments.append({
            "chain": "solana",
            "amount_usdc": amount_usdc,
            "sender": sender,
        })
    return payments

def check_solana_payments(conn: Optional[Any] = None, cur: Optional[Any] = None) -> List[Dict[str, Any]]:
    """Poll USDC transfers on token account(s) derived via getTokenAccountsByOwner.
    When called without a DB connection (backward-compat path), falls back to polling
    getSignaturesForAddress on SOLANA_DESTINATION directly."""
    if conn is None:
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getSignaturesForAddress",
            "params": [SOLANA_DESTINATION, {"limit": SOLANA_PAGE_LIMIT}],
        }
        result = rpc_call(SOLANA_RPC, payload)
        if not result or "result" not in result or not result["result"]:
            return []
        sigs = result["result"]
        payments: List[Dict[str, Any]] = []
        for sig_info in sigs:
            tx_sig = sig_info["signature"]
            tx_payload = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "getTransaction",
                "params": [tx_sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
            }
            tx_result = rpc_call(SOLANA_RPC, tx_payload)
            if not tx_result or "result" not in tx_result or not tx_result["result"]:
                continue
            for p in _parse_solana_tx(tx_result["result"], SOLANA_DESTINATION, SOLANA_DESTINATION, SOLANA_USDC_MINT):
                p["tx_hash"] = tx_sig
                p["block_number"] = None
                payments.append(p)
        print(f"  Solana: found {len(payments)} payments")
        return payments

    token_accounts = _get_solana_token_accounts(conn, cur)
    if not token_accounts:
        return []

    payments: List[Dict[str, Any]] = []

    for token_account in token_accounts:
        cursor = _db_get_solana_cursor(cur, token_account) if cur else None
        before = None

        while True:
            payload_params: Dict[str, Any] = {"limit": SOLANA_PAGE_LIMIT, "commitment": "finalized"}
            if cursor:
                payload_params["until"] = cursor
            if before:
                payload_params["before"] = before

            result = rpc_call(SOLANA_RPC, {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getSignaturesForAddress",
                "params": [token_account, payload_params],
            })
            if not result or "result" not in result or not result["result"]:
                break

            sigs = result["result"]
            if not sigs:
                break

            # Reverse to process oldest-to-newest
            sigs.reverse()

            page_hit_cursor = False
            # Process newest-to-oldest within this page
            for sig_info in sigs:
                tx_sig = sig_info["signature"]
                if cursor and tx_sig == cursor:
                    page_hit_cursor = True
                    break
                tx_payload = {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "getTransaction",
                    "params": [tx_sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "finalized"}],
                }
                tx_result = rpc_call(SOLANA_RPC, tx_payload)
                if not tx_result or "result" not in tx_result or not tx_result["result"]:
                    continue
                tx = tx_result["result"]
                for p in _parse_solana_tx(tx, SOLANA_DESTINATION, token_account, SOLANA_USDC_MINT):
                    p["tx_hash"] = tx_sig
                    p["block_number"] = None
                    p["solana_token_account"] = token_account
                    p["solana_signature_cursor"] = tx_sig
                    payments.append(p)

            # Pagination: if page hit cursor or is short, we're done.
            # Otherwise use 'before' with the oldest sig to fetch the next older batch.
            if page_hit_cursor:
                break
            if len(sigs) < SOLANA_PAGE_LIMIT:
                break
            before = sigs[-1]["signature"]

        # Advance cursor past the newest successfully processed tx for this token account
        if payments:
            newest_sig = payments[-1]["tx_hash"]  # payments appended oldest-to-newest within page
            try:
                _db_set_solana_cursor(conn, cur, token_account, newest_sig)
            except Exception as e:
                print(f"[warn] Could not persist Solana cursor: {e}", file=sys.stderr)
                conn.rollback()

    print(f"  Solana: found {len(payments)} payments across {len(token_accounts)} token account(s)")
    return payments

# ---------------------------------------------------------------------------
# Shared
# ---------------------------------------------------------------------------
def classify_tier(amount_usdc: float) -> str:
    for threshold, tier in sorted(TIER_THRESHOLDS.items()):
        if abs(amount_usdc - threshold) <= 1:
            return tier
    return f"Custom (${amount_usdc:.0f})"

def save_payments(payments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not payments:
        return []
    conn = get_conn()
    if not conn:
        return []
    new_payments: List[Dict[str, Any]] = []
    try:
        with conn.cursor() as cur:
            for p in payments:
                cur.execute("""
                    INSERT INTO patchlab_payments (tx_hash, chain, amount_usdc, sender, block_number)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (tx_hash) DO NOTHING
                    RETURNING tx_hash
                """, (p["tx_hash"], p["chain"], p["amount_usdc"], p["sender"], p.get("block_number")))
                if cur.fetchone():
                    new_payments.append(p)
        conn.commit()
    except Exception as e:
        print(f"[warn] DB save failed: {e}", file=sys.stderr)
        conn.rollback()
    finally:
        conn.close()
    return new_payments

def format_payment_alert(chain: str, amount_usdc: float, sender: str, tx_hash: str, tier: str) -> str:
    if chain == "base":
        explorer = f"https://basescan.org/tx/{tx_hash}"
        chain_name = "Base"
    else:
        explorer = f"https://solscan.io/tx/{tx_hash}"
        chain_name = "Solana"
    return (
        f"💰 <b>New USDC Payment ({chain_name})</b>\n"
        f"💵 Amount: <b>${amount_usdc:.0f} USDC</b>\n"
        f"🎯 Likely Tier: <b>{tier}</b>\n"
        f"👤 Sender: <code>{sender}</code>\n"
        f"🔗 <a href=\"{explorer}\">View on Explorer</a>"
    )

def main():
    if not _get_env("DATABASE_URL"):
        print("[error] DATABASE_URL not set", file=sys.stderr)
        if _get_env("TG_BOT_TOKEN") and _get_env("TG_CHAT_ID"):
            send_telegram_alert("⚠️ <b>PatchLab Payment Watcher</b>\nDATABASE_URL not set — exiting.")
        return 1

    init_db()
    print("=== PatchLab Payment Watcher ===")

    conn = get_conn()
    if not conn:
        print("[error] DB unavailable", file=sys.stderr)
        send_telegram_error("DB unavailable — payment watcher cannot run.")
        return 1

    all_new: List[Dict[str, Any]] = []
    try:
        cur = conn.cursor()
        print("Checking Base mainnet...")
        base_payments = check_base_payments(conn, cur)
        new_base = save_payments(base_payments)
        print(f"  Base: {len(base_payments)} found, {len(new_base)} new")
        all_new.extend(new_base)

        print("Checking Solana mainnet...")
        solana_payments = check_solana_payments(conn, cur)
        new_solana = save_payments(solana_payments)
        print(f"  Solana: {len(solana_payments)} found, {len(new_solana)} new")
        all_new.extend(new_solana)
        cur.close()
    finally:
        conn.close()

    for p in all_new:
        tier = classify_tier(p["amount_usdc"])
        msg = format_payment_alert(p["chain"], p["amount_usdc"], p["sender"], p["tx_hash"], tier)
        send_telegram_alert(msg)
        print(f"  🔔 Alert sent: {p['chain']} ${p['amount_usdc']:.0f} -> {tier}")

    print("Done.")
    return 0

if __name__ == "__main__":
    sys.exit(main())