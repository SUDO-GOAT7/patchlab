#!/usr/bin/env python3
"""
PatchLab Auditor - PageSpeed Insights mobile audit + Neon lead upsert + Telegram alerts.
Usage: python auditor.py <url> [url2 ...]
Env: PSI_API_KEY (optional), DATABASE_URL (optional), TG_BOT_TOKEN (optional), TG_CHAT_ID (optional)
"""
import argparse
import json
import os
import sys
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime
from typing import Optional

try:
    import psycopg
except Exception:
    psycopg = None

def _get_env(name: str) -> Optional[str]:
    return os.environ.get(name)

def get_conn():
    database_url = _get_env("DATABASE_URL")
    if not database_url or psycopg is None:
        return None
    try:
        return psycopg.connect(database_url)
    except Exception:
        return None

def init_db():
    conn = get_conn()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS patchlab_leads (
                    url TEXT PRIMARY KEY,
                    mobile_score INT,
                    lcp_ms INT,
                    top_issue TEXT,
                    outreach_draft TEXT,
                    status TEXT DEFAULT 'new',
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
            """)
            # Payments table for payment_watcher.py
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

def upsert_lead(url: str, score: int, lcp: int, issue: str, draft: str):
    conn = get_conn()
    if not conn:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO patchlab_leads (url, mobile_score, lcp_ms, top_issue, outreach_draft, status, created_at)
                VALUES (%s, %s, %s, %s, %s, 'new', %s)
                ON CONFLICT (url) DO UPDATE SET
                    mobile_score = EXCLUDED.mobile_score,
                    lcp_ms = EXCLUDED.lcp_ms,
                    top_issue = EXCLUDED.top_issue,
                    outreach_draft = EXCLUDED.outreach_draft,
                    status = 'new'
            """, (url, score, lcp, issue, draft, datetime.now()))
        conn.commit()
    finally:
        conn.close()

def send_telegram_alert(message: str) -> bool:
    """Send a Telegram alert. Returns True on success, False on failure. Safe no-op if env vars unset."""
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

def format_lead_alert(url: str, score: int, lcp: int, issue: str, draft: str) -> str:
    lcp_s = f"{lcp/1000:.1f}s" if lcp else "unknown"
    return (
        f"🚨 <b>New PatchLab Lead</b>\n"
        f"🔗 <code>{url}</code>\n"
        f"📊 Mobile Score: <b>{score}/100</b>\n"
        f"⚡ LCP: <b>{lcp_s}</b>\n"
        f"🔴 Top Issue: <code>{issue}</code>\n"
        f"📝 Outreach: <i>{draft}</i>"
    )

def fetch_psi(url: str) -> Optional[dict]:
    api = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"
    params = f"?url={urllib.parse.quote(url)}&strategy=mobile"
    psi_key = _get_env("PSI_API_KEY")
    if psi_key:
        params += f"&key={psi_key}"
    req = urllib.request.Request(api + params, headers={"User-Agent": "PatchLab/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        print(f"[warn] PSI API error for {url}: {e.code}", file=sys.stderr)
    except Exception as e:
        print(f"[warn] PSI fetch failed for {url}: {e}", file=sys.stderr)
    return None

# Lighthouse 13 insight IDs to prioritize
INSIGHT_IDS = {
    "render-blocking-insight",
    "lcp-discovery-insight",
    "lcp-phases-insight",
    "image-delivery-insight",
    "legacy-javascript-insight",
    "duplicated-javascript-insight",
    "network-dependency-tree-insight",
    "document-latency-insight",
    "third-parties-insight",
    "use-cache-insight",
    "font-display-insight",
    "dom-size-insight",
    "cls-culprits-insight",
    "interaction-to-next-paint-insight",
    "modern-http-insight",
    "viewport-insight",
}

# Core metric IDs to skip (not actionable insights)
CORE_METRIC_IDS = {
    "first-contentful-paint",
    "largest-contentful-paint",
    "speed-index",
    "total-blocking-time",
    "cumulative-layout-shift",
    "interactive",
    "max-potential-fid",
    "final-screenshot",
    "screenshot-thumbnails",
}

# Score display modes to exclude
EXCLUDED_SCORE_MODES = {"notApplicable", "manual", "informative", "error"}

def parse_psi(data: dict) -> tuple[int, int, str]:
    try:
        score = int(data["lighthouseResult"]["categories"]["performance"]["score"] * 100)
    except Exception:
        score = 0
    try:
        lcp_ms = int(data["lighthouseResult"]["audits"]["largest-contentful-paint"]["numericValue"])
    except Exception:
        lcp_ms = 0
    
    top_issue = "no major insight flagged"
    try:
        audits = data["lighthouseResult"]["audits"]
        
        # Collect candidates: failing/opportunity audits with savings
        candidates = []
        for audit_id, audit in audits.items():
            if not isinstance(audit, dict):
                continue
            
            # Skip core metrics
            if audit_id in CORE_METRIC_IDS:
                continue
            
            # Skip excluded score display modes
            score_display = audit.get("scoreDisplayMode", "")
            if score_display in EXCLUDED_SCORE_MODES:
                continue
            
            score_val = audit.get("score", 1)
            # Only consider failing (score < 1) or opportunity audits
            if score_val >= 1:
                continue
            
            # Get metric savings (LCP/FCP/TBT)
            details = audit.get("details", {})
            savings_ms = 0
            if details.get("type") == "opportunity":
                # opportunity savings in ms
                savings_ms = details.get("overallSavingsMs", 0)
            elif details.get("type") == "diagnostic":
                # some diagnostics have savings
                savings_ms = details.get("overallSavingsMs", 0)
            
            # Title/description
            title = audit.get("title", "")
            description = audit.get("description", "")
            
            # Determine if this is an insight ID (LH13)
            is_insight = audit_id in INSIGHT_IDS
            
            candidates.append({
                "id": audit_id,
                "score": score_val,
                "savings_ms": savings_ms,
                "title": title,
                "description": description,
                "is_insight": is_insight,
            })
        
        if candidates:
            # Sort by: savings descending, then insight IDs first, then by score ascending
            candidates.sort(key=lambda x: (-x["savings_ms"], not x["is_insight"], x["score"]))
            best = candidates[0]
            top_issue = best["title"] or best["description"][:80] or best["id"]
    
    except Exception:
        pass
    
    return score, lcp_ms, top_issue

def generate_outreach(url: str, score: int, lcp: int, issue: str) -> str:
    lcp_s = f"{lcp/1000:.1f}s" if lcp else "unknown"
    tpl = (
        f"Hi - your mobile PageSpeed is {score}/100 (LCP {lcp_s}). "
        f"Top blocker: {issue}. "
        f"PatchLab fixes this in 48h for $199 flat - USDC (Base/Solana). "
        f"Want a free 60-sec teardown showing exact fixes?"
    )
    words = tpl.split()
    if len(words) > 85:
        tpl = " ".join(words[:85]) + "..."
    return tpl

def main():
    parser = argparse.ArgumentParser(description="PatchLab Auditor - mobile PageSpeed audit + lead capture + Telegram alerts")
    parser.add_argument("urls", nargs="+", help="Target URL(s) to audit")
    parser.add_argument("--dry-run", action="store_true", help="Print results without DB upsert")
    args = parser.parse_args()

    init_db()

    for url in args.urls:
        print(f"=== Auditing {url} ===")
        data = fetch_psi(url)
        if not data:
            print("  [skip] PSI fetch failed")
            continue
        score, lcp, issue = parse_psi(data)
        print(f"  Mobile Score: {score}")
        print(f"  LCP: {lcp}ms ({lcp/1000:.1f}s)")
        print(f"  Top Issue: {issue}")

        if score < 65:
            draft = generate_outreach(url, score, lcp, issue)
            print(f"  OUTREACH ({len(draft.split())} words): {draft}")
            if not args.dry_run:
                upsert_lead(url, score, lcp, issue, draft)
                print("  [saved] Lead upserted to Neon")
                send_telegram_alert(format_lead_alert(url, score, lcp, issue, draft))
        else:
            print("  [pass] Score >= 65 - no outreach needed")

    print("\nDone.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
