#!/usr/bin/env python3
"""
PatchLab Auditor - PageSpeed Insights mobile audit + Neon lead upsert.
Usage: python auditor.py <url> [url2 ...]
Env: PSI_API_KEY (optional), DATABASE_URL (optional)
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

DATABASE_URL = os.environ.get("DATABASE_URL")
PSI_API_KEY = os.environ.get("PSI_API_KEY")

def get_conn():
    if not DATABASE_URL or psycopg is None:
        return None
    try:
        return psycopg.connect(DATABASE_URL)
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

def fetch_psi(url: str) -> Optional[dict]:
    api = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"
    params = f"?url={urllib.parse.quote(url)}&strategy=mobile"
    if PSI_API_KEY:
        params += f"&key={PSI_API_KEY}"
    req = urllib.request.Request(api + params, headers={"User-Agent": "PatchLab/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        print(f"[warn] PSI API error for {url}: {e.code}", file=sys.stderr)
    except Exception as e:
        print(f"[warn] PSI fetch failed for {url}: {e}", file=sys.stderr)
    return None

def parse_psi(data: dict) -> tuple[int, int, str]:
    try:
        score = int(data["lighthouseResult"]["categories"]["performance"]["score"] * 100)
    except Exception:
        score = 0
    try:
        lcp_ms = int(data["lighthouseResult"]["audits"]["largest-contentful-paint"]["numericValue"])
    except Exception:
        lcp_ms = 0
    top_issue = "unknown"
    try:
        audits = data["lighthouseResult"]["audits"]
        failing = [(a.get("score", 1), a.get("title", ""), a.get("description", ""))
                   for a in audits.values() if isinstance(a, dict) and a.get("score", 1) < 1]
        if failing:
            failing.sort(key=lambda x: x[0])
            top_issue = failing[0][1] or failing[0][2][:80]
    except Exception:
        pass
    return score, lcp_ms, top_issue

def generate_outreach(url: str, score: int, lcp: int, issue: str) -> str:
    lcp_s = f"{lcp/1000:.1f}s" if lcp else "unknown"
    tpl = (
        f"Hi - your mobile PageSpeed is {score}/100 (LCP {lcp_s}). "
        f"Top blocker: {issue}. "
        f"PatchLab fixes this in 48h for $199 flat - card or USDC. "
        f"Want a free 60-sec teardown showing exact fixes?"
    )
    words = tpl.split()
    if len(words) > 85:
        tpl = " ".join(words[:85]) + "..."
    return tpl

def main():
    parser = argparse.ArgumentParser(description="PatchLab Auditor - mobile PageSpeed audit + lead capture")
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
        else:
            print("  [pass] Score >= 65 - no outreach needed")

    print("\nDone.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
