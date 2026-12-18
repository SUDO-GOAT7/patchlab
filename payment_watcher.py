#!/usr/bin/env python3
"""
PatchLab Payment Watcher - Monitors Base & Solana for incoming USDC payments.
Usage: python payment_watcher.py
Env: DATABASE_URL (required), TG_BOT_TOKEN (optional), TG_CHAT_ID (optional)
"""
import json
import os
import sys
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

SOLANA_RPC = "https://api.mainnet-beta.solana.com"
SOLANA_USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOLANA_DESTINATION = "Go9kUjCdDoDufmW1zC3UkWTgFNdDk1hf8q514tjf4MqD"
SOLANA_DECIMALS = 6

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

def rpc_call(url: str, payload: dict, timeout: int = 15) -> Optional[dict]:
    try:
        data = json.dumps(payload).encode()
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        print(f"[warn] RPC HTTP error: {e.code}", file=sys.stderr)
    except Exception as e:
        print(f"[warn] RPC call failed: {e}", file=sys.stderr)
    return None

def check_base_payments(since_block: Optional[int] = None) -> List[Dict[str, Any]]:
    """Fetch recent USDC Transfer events to destination on Base."""
    transfer_topic = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
    dest_padded = BASE_DESTINATION[2:].zfill(64)
    
    params = {
        "fromBlock": hex(since_block) if since_block else "latest",
        "toBlock": "latest",
        "address": BASE_USDC_CONTRACT,
        "topics": [transfer_topic, None, "0x" + dest_padded]
    }
    
    payload = {"jsonrpc": "2.0", "method": "eth_getLogs", "params": [params], "id": 1}
    result = rpc_call(BASE_RPC, payload)
    
    payments = []
    if result and "result" in result:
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
                    "block_number": block_num
                })
            except Exception as e:
                print(f"[warn] Failed to parse Base log: {e}", file=sys.stderr)
    return payments

def check_solana_payments(limit: int = 50) -> List[Dict[str, Any]]:
    """Fetch recent USDC transfers to destination on Solana."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getSignaturesForAddress",
        "params": [SOLANA_DESTINATION, {"limit": limit}]
    }
    result = rpc_call(SOLANA_RPC, payload)
    
    payments = []
    if result and "result" in result:
        for sig_info in result["result"]:
            tx_sig = sig_info["signature"]
            tx_payload = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "getTransaction",
                "params": [tx_sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}]
            }
            tx_result = rpc_call(SOLANA_RPC, tx_payload)
            if not tx_result or "result" not in tx_result or not tx_result["result"]:
                continue
            
            tx = tx_result["result"]
            meta = tx.get("meta", {})
            if meta.get("err"):
                continue
            
            pre_balances = meta.get("preTokenBalances", [])
            post_balances = meta.get("postTokenBalances", [])
            
            for post in post_balances:
                if post.get("mint") != SOLANA_USDC_MINT:
                    continue
                if post.get("owner") != SOLANA_DESTINATION:
                    continue
                
                pre_amount = 0
                for pre in pre_balances:
                    if pre.get("mint") == SOLANA_USDC_MINT and pre.get("owner") == SOLANA_DESTINATION:
                        pre_amount = int(pre.get("uiTokenAmount", {}).get("amount", "0"))
                        break
                
                post_amount = int(post.get("uiTokenAmount", {}).get("amount", "0"))
                diff = post_amount - pre_amount
                
                if diff > 0:
                    sender = "unknown"
                    for pre in pre_balances:
                        if pre.get("mint") == SOLANA_USDC_MINT and pre.get("owner") != SOLANA_DESTINATION:
                            pre_amt = int(pre.get("uiTokenAmount", {}).get("amount", "0"))
                            for post2 in post_balances:
                                if post2.get("mint") == SOLANA_USDC_MINT and post2.get("owner") == pre.get("owner"):
                                    post_amt = int(post2.get("uiTokenAmount", {}).get("amount", "0"))
                                    if pre_amt > post_amt:
                                        sender = pre.get("owner")
                                        break
                            if sender != "unknown":
                                break
                    
                    amount_usdc = diff / (10 ** SOLANA_DECIMALS)
                    payments.append({
                        "tx_hash": tx_sig,
                        "chain": "solana",
                        "amount_usdc": amount_usdc,
                        "sender": sender
                    })
    return payments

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
    
    new_payments = []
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

def get_latest_base_block() -> Optional[int]:
    conn = get_conn()
    if not conn:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT MAX(block_number) FROM patchlab_payments WHERE chain = 'base'")
            row = cur.fetchone()
            return row[0] if row and row[0] else None
    finally:
        conn.close()

def main():
    if not _get_env("DATABASE_URL"):
        print("[error] DATABASE_URL not set", file=sys.stderr)
        return 1
    
    init_db()
    print("=== PatchLab Payment Watcher ===")
    
    all_new = []
    
    print("Checking Base mainnet...")
    since_block = get_latest_base_block()
    if since_block:
        since_block += 1
    base_payments = check_base_payments(since_block)
    new_base = save_payments(base_payments)
    print(f"  Base: {len(base_payments)} found, {len(new_base)} new")
    all_new.extend(new_base)
    
    print("Checking Solana mainnet...")
    solana_payments = check_solana_payments()
    new_solana = save_payments(solana_payments)
    print(f"  Solana: {len(solana_payments)} found, {len(new_solana)} new")
    all_new.extend(new_solana)
    
    for p in all_new:
        tier = classify_tier(p["amount_usdc"])
        msg = format_payment_alert(p["chain"], p["amount_usdc"], p["sender"], p["tx_hash"], tier)
        send_telegram_alert(msg)
        print(f"  🔔 Alert sent: {p['chain']} ${p['amount_usdc']:.0f} -> {tier}")
    
    print("Done.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
