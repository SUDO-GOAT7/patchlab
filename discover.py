#!/usr/bin/env python3
"""
PatchLab Discover - Automated lead discovery from DefiLlama + targets.txt + PSI audit.
Usage: python discover.py [--limit 15] [--threshold 65] [--min-tvl 5000] [--max-tvl 5000000] [--targets targets.txt] [--dry-run] [--alert-on-fast-lcp]
Env: DATABASE_URL (required), PSI_API_KEY (optional), TG_BOT_TOKEN (optional), TG_CHAT_ID (optional)
"""
import argparse
import json
import os
import sys
import time
import urllib.request
import urllib.error
from typing import Optional, List, Set
from urllib.parse import urlparse

# Import auditor helpers
sys.path.insert(0, os.path.dirname(__file__))
import auditor

# Skip hosts for DefiLlama filtering
SKIP_HOSTS = {
    "x.com", "twitter.com", "t.me", "discord.gg", "discord.com",
    "github.com", "defillama.com", "linktr.ee", "medium.com",
    "mirror.xyz", "youtube.com", "youtu.be", "notion.so",
}

# Shared/curator hosts where protocol team cannot edit frontend JS
SHARED_HOSTS = {
    "morpho.org", "app.morpho.org", "morpho.blue", "app.morpho.blue",
}

# Blocked frontend hosts - curator frontends where protocol team cannot edit frontend JS
BLOCKED_FRONTEND_HOSTS = {
    "app.morpho.org", "morpho.org", "app.euler.finance", "app.beefy.com",
    "yearn.fi", "jup.ag", "app.pendle.finance",
}

# Chains we care about
TARGET_CHAINS = {"base", "solana"}

def normalize_url(url: str) -> str:
    """Normalize URL to scheme://host/path (no trailing slash for root)."""
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return ""
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return ""
    host = parsed.netloc.lower()
    path = parsed.path.rstrip("/").lower()
    if not path:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}{path}"

def is_shared_host(url: str) -> bool:
    """Check if URL is on a shared/curator host where frontend edits aren't possible."""
    parsed = urlparse(url)
    if not parsed.netloc:
        return False
    host = parsed.netloc.lower()
    # Exact match or subdomain of shared host
    for shared in SHARED_HOSTS:
        if host == shared or host.endswith("." + shared):
            return True
    return False

def is_blocked_frontend(url: str) -> bool:
    """Check if URL is on a blocked frontend host (curator frontends)."""
    parsed = urlparse(url)
    if not parsed.netloc:
        return False
    host = parsed.netloc.lower()
    for blocked in BLOCKED_FRONTEND_HOSTS:
        if host == blocked or host.endswith("." + blocked):
            return True
    return False


def parse_lcp_ms(lcp_value) -> Optional[int]:
    """Parse LCP into milliseconds.

    Handles int ms, float seconds, "6.4s" strings, numeric strings.
    Returns None if unparseable or non-positive.
    """
    if lcp_value is None or isinstance(lcp_value, bool):
        return None
    if isinstance(lcp_value, (int, float)):
        val = float(lcp_value)
        if val <= 0:
            return None
        if val < 100:
            return int(val * 1000)
        return int(val)
    if isinstance(lcp_value, str):
        s = lcp_value.strip()
        if not s or s.lower() == "unknown":
            return None
        if s.lower().endswith("s"):
            try:
                val = float(s[:-1].strip())
            except ValueError:
                return None
            if val <= 0:
                return None
            return int(val * 1000)
        try:
            val = float(s)
        except ValueError:
            return None
        if val <= 0:
            return None
        if val < 100:
            return int(val * 1000)
        return int(val)
    return None


def load_targets(targets_file: str) -> List[str]:
    """Load URLs from targets.txt, ignoring comments and empty lines."""
    urls = []
    try:
        with open(targets_file, "r") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                norm = normalize_url(line)
                if norm:
                    urls.append(norm)
    except FileNotFoundError:
        pass
    return urls

def fetch_defillama_protocols() -> List[dict]:
    """Fetch protocols from DefiLlama public API."""
    url = "https://api.llama.fi/protocols"
    req = urllib.request.Request(url, headers={"User-Agent": "PatchLab/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except Exception as e:
        print(f"[warn] DefiLlama fetch failed: {e}", file=sys.stderr)
        return []

def filter_defillama(protocols: List[dict], min_tvl: float, max_tvl: float) -> List[dict]:
    """Filter and deduplicate DefiLlama protocols."""
    seen_hosts: Set[str] = set()
    candidates = []
    
    for p in protocols:
        # Skip dead
        if p.get("deadUrl") or p.get("deadFrom"):
            continue
        
        # Skip child sub-protocols (parentProtocol truthy)
        if p.get("parentProtocol"):
            continue
        
        # Skip CEX/chain categories
        category = p.get("category", "").lower()
        if category in ("cex", "chain"):
            continue
        
        # Check chains
        chains = p.get("chains", []) or p.get("chain", [])
        if isinstance(chains, str):
            chains = [chains]
        chain_match = any(c.lower() in TARGET_CHAINS for c in chains)
        if not chain_match:
            continue
        
        # Check TVL
        tvl = p.get("tvl", 0)
        try:
            tvl = float(tvl)
        except (TypeError, ValueError):
            continue
        if tvl < min_tvl or tvl > max_tvl:
            continue
        
        # Get URL
        url = p.get("url", "") or p.get("website", "") or p.get("homepage", "")
        norm = normalize_url(url)
        if not norm:
            continue
        
        # Skip social/docs hosts
        host = urlparse(norm).netloc.lower()
        if any(skip in host for skip in SKIP_HOSTS):
            continue
        
        # Skip shared/curator hosts (morpho.org etc.)
        if is_shared_host(norm):
            continue

        # Skip blocked frontend hosts (curator frontends)
        if is_blocked_frontend(norm):
            continue
        
        # Dedupe by host
        if host in seen_hosts:
            continue
        seen_hosts.add(host)
        
        # Add metadata
        candidates.append({
            "url": norm,
            "name": p.get("name", ""),
            "chains": [c.lower() for c in chains],
            "tvl": tvl,
            "listed_at": p.get("listedAt", 0),
            "twitter": p.get("twitter", ""),
        })
    
    # Sort by listedAt descending (newest first)
    candidates.sort(key=lambda x: x.get("listed_at", 0), reverse=True)
    return candidates

def get_audited_urls() -> Set[str]:
    """Load already-audited URLs from Neon."""
    conn = auditor.get_conn()
    if not conn:
        return set()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT url FROM patchlab_leads")
            rows = cur.fetchall()
            return {normalize_url(r[0]) for r in rows if r[0]}
    except Exception as e:
        print(f"[warn] Failed to load audited URLs: {e}", file=sys.stderr)
        return set()
    finally:
        conn.close()

def should_alert(score: int, lcp: int, threshold: int, alert_on_fast_lcp: bool) -> bool:
    """Determine if Telegram alert should be sent.
    
    Alert triggers when:
    - score < 50 (very poor), OR
    - (score < threshold AND lcp > 2500ms) - slow LCP for score below threshold
    - Unless --alert-on-fast-lcp flag is set (old behavior: any score < threshold)
    """
    if alert_on_fast_lcp:
        return score < threshold
    if score < 50:
        return True
    return score < threshold and lcp > 2500

def generate_dm_text(url: str, score: int, lcp: int, issue: str, project_name: str = "") -> str:
    """Generate the DM copy text for Telegram CopyTextButton.
    
    - Free 3-bullet teardown offer (mobile score, LCP, top blocker)
    - No "$199" upfront pitch
    - "Hey team" if project_name is Unknown/empty
    - Truncated to <= 256 chars on word boundary
    """
    greeting = f"Hey {project_name}," if project_name and project_name != "Unknown" else "Hey team,"
    
    lcp_s = f"{lcp/1000:.1f}s" if lcp else "unknown"
    
    # 3-bullet free teardown offer
    dm = (
        f"{greeting} free 3-bullet mobile teardown:\n"
        f"• Mobile Score: {score}/100\n"
        f"• LCP: {lcp_s}\n"
        f"• Top blocker: {issue}\n"
        f"Reply YES and I'll send the full audit — no cost, no commitment."
    )
    
    # Truncate to <= 256 chars on word boundary
    if len(dm) > 256:
        dm = dm[:256].rsplit(" ", 1)[0] + "…"
    
    return dm

def generate_outreach_tight(url: str, score: int, lcp: int, issue: str) -> str:
    """Generate outreach copy - tight, human, no-link.

    Mentions domain/host, mobile score, LCP (if slow), top blocker,
    48h PatchLab fix, and free 60-sec teardown CTA.
    Omits "$199", "flat", "USDC".
    """
    host = urlparse(url).netloc or url
    lcp_s = f" (LCP {lcp/1000:.1f}s)" if lcp and lcp > 2500 else ""

    tpl = (
        f"Hi {host} - mobile PageSpeed is {score}/100{lcp_s}. "
        f"Top blocker: {issue}. "
        f"PatchLab fixes this in 48h. "
        f"Want a free 60-sec teardown showing exact scripts and requests causing the delay?"
    )

    words = tpl.split()
    if len(words) > 85:
        tpl = " ".join(words[:85]) + "..."
    return tpl

def format_discover_alert(data: dict) -> str:
    """Format Telegram alert for discovered lead."""
    name = data.get("name", "")
    url = data["url"]
    score = data["score"]
    lcp = data["lcp"]
    issue = data["issue"]
    chains = ", ".join(data.get("chains", []))
    tvl = data.get("tvl", 0)
    twitter = data.get("twitter", "")
    
    lcp_s = f"{lcp/1000:.1f}s" if lcp else "unknown"
    tvl_str = f"${tvl:,.0f}" if tvl else "unknown"
    twitter_str = f"@{twitter}" if twitter else "no twitter"
    
    draft = generate_outreach_tight(url, score, lcp, issue)
    
    return (
        f"🎯 <b>New PatchLab Lead (Discover)</b>\n"
        f"📛 Project: <b>{name or 'Unknown'}</b>\n"
        f"🔗 <code>{url}</code>\n"
        f"⛓ Chains: {chains}\n"
        f"💰 TVL: {tvl_str}\n"
        f"🐦 Twitter: {twitter_str}\n"
        f"📊 Mobile Score: <b>{score}/100</b>\n"
        f"⚡ LCP: <b>{lcp_s}</b>\n"
        f"🔴 Top Issue: <code>{issue}</code>\n"
        f"📝 Outreach: <i>{draft}</i>"
    )

def main():
    parser = argparse.ArgumentParser(description="PatchLab Discover - automated lead discovery + audit")
    parser.add_argument("--limit", type=int, default=15, help="Max URLs to audit (default: 15)")
    parser.add_argument("--threshold", type=int, default=65, help="Score threshold for outreach (default: 65)")
    parser.add_argument("--min-tvl", type=float, default=5000, help="Min TVL filter (default: 5000)")
    parser.add_argument("--max-tvl", type=float, default=5000000, help="Max TVL filter (default: 5000000)")
    parser.add_argument("--targets", default="targets.txt", help="Targets file (default: targets.txt)")
    parser.add_argument("--dry-run", action="store_true", help="Print queue only, no PSI/Telegram/DB")
    parser.add_argument("--alert-on-fast-lcp", action="store_true", help="Alert on any score < threshold (old behavior)")
    args = parser.parse_args()

    # Initialize DB (creates tables if needed)
    auditor.init_db()

    # Load already-audited URLs
    audited = get_audited_urls()
    print(f"[info] Already audited: {len(audited)} URLs")

    # Load targets.txt first
    target_urls = load_targets(args.targets)
    print(f"[info] Loaded {len(target_urls)} URLs from {args.targets}")

    # Build queue: unseen targets.txt URLs first
    queue = []
    for url in target_urls:
        if url not in audited:
            queue.append({"url": url, "source": "targets"})

    # Fetch DefiLlama candidates if we need more
    if len(queue) < args.limit:
        print("[info] Fetching DefiLlama protocols...")
        protocols = fetch_defillama_protocols()
        if protocols:
            llama_candidates = filter_defillama(protocols, args.min_tvl, args.max_tvl)
            print(f"[info] DefiLlama filtered: {len(llama_candidates)} candidates")
            for c in llama_candidates:
                if c["url"] not in audited and c["url"] not in [q["url"] for q in queue]:
                    queue.append(c)
                    if len(queue) >= args.limit:
                        break

    # Trim to limit
    queue = queue[:args.limit]

    if args.dry_run:
        print("\n=== DRY RUN QUEUE ===")
        for i, item in enumerate(queue, 1):
            src = item.get("source", "defillama")
            meta = ""
            if src == "defillama":
                name = item.get("name", "")
                chains = item.get("chains", [])
                tvl = item.get("tvl", 0)
                twitter = item.get("twitter", "")
                meta = f" — {name} | chains={chains} | tvl=${tvl:,.0f} | twitter={twitter or 'none'}"
            print(f"  {i}. {item['url']}{meta}")
        print(f"\nTotal: {len(queue)} URLs")
        return 0

    if not queue:
        print("[info] No new URLs to audit")
        return 0

    print(f"\n=== Auditing {len(queue)} URLs ===")
    audited_count = 0
    errors = 0

    for i, item in enumerate(queue, 1):
        url = item["url"]
        print(f"\n[{i}/{len(queue)}] Auditing {url}...")
        
        data = auditor.fetch_psi(url)
        if not data:
            print("  [skip] PSI fetch failed")
            errors += 1
            continue
        
        score, lcp, issue = auditor.parse_psi(data)

        # Reject invalid/failed PSI audits
        if score is None or score <= 0:
            print("  [skip] Invalid mobile score (<= 0)")
            errors += 1
            continue

        lcp_ms = parse_lcp_ms(lcp)
        if lcp_ms is None:
            print("  [skip] Unparseable or missing LCP")
            errors += 1
            continue

        # Skip leads where LCP < 3.0 seconds
        if lcp_ms < 3000:
            print(f"  [skip] LCP {lcp_ms/1000:.1f}s < 3.0s")
            continue

        print(f"  Mobile Score: {score}")
        print(f"  LCP: {lcp_ms}ms ({lcp_ms/1000:.1f}s)")
        print(f"  Top Issue: {issue}")

        # Always upsert (empty draft for passing scores)
        draft = ""
        if score < args.threshold:
            draft = generate_outreach_tight(url, score, lcp_ms, issue)
            print(f"  OUTREACH ({len(draft.split())} words): {draft}")
        
        auditor.upsert_lead(url, score, lcp_ms, issue, draft)
        print("  [saved] Lead upserted to Neon")
        audited_count += 1

        # Send Telegram only for leads matching alert criteria
        if should_alert(score, lcp_ms, args.threshold, args.alert_on_fast_lcp):
            alert_data = {
                "url": url,
                "score": score,
                "lcp": lcp_ms,
                "issue": issue,
                "name": item.get("name", ""),
                "chains": item.get("chains", []),
                "tvl": item.get("tvl", 0),
                "twitter": item.get("twitter", ""),
            }
            auditor.send_telegram_alert(format_discover_alert(alert_data), alert_data)
            print("  [alert] Telegram sent")
        else:
            print("  [info] Score below threshold but LCP <= 2500ms - no alert")

        # Rate limit
        if i < len(queue):
            time.sleep(1)

    print(f"\nDone. Audited: {audited_count}, Errors: {errors}")
    
    # Exit with status 1 only if audited == 0 and errors > 0
    if audited_count == 0 and errors > 0:
        return 1
    return 0

if __name__ == "__main__":
    sys.exit(main())
