"""
Pulls recently-active bills from Congress.gov, asks Claude to classify
industry impact, and writes the result to data/bills.json for the
static dashboard to read.

Bill coverage = your hand-picked WATCHED_BILLS (always included) PLUS
the AUTO_FETCH_LIMIT most recently-updated bills from Congress.gov
(auto-discovered every run) PLUS every bill tracked in a PREVIOUS run
(carried forward automatically). Coverage is CUMULATIVE - once a bill
is discovered, it stays tracked and keeps getting checked for status
changes, even after it's no longer among the most-recently-updated
bills. (Earlier versions of this script only kept whichever bills
happened to be in that run's auto-fetch window, so bills would quietly
disappear from tracking once they stopped being "recent" - fixed here.)

Note: since coverage only grows, the daily Congress.gov call volume
(free, generous limit) and the theoretical Claude re-classification
surface both grow slowly over time too, though caching keeps actual
Claude calls limited to bills whose status has changed. Worth revisiting
with a pruning rule later (e.g. stop tracking bills that became law or
failed months ago) if the tracked count grows large enough to matter.

Classification is CACHED: if a bill was already classified in a
previous run and its latest action hasn't changed since then, we reuse
the cached classification instead of calling Claude again. This keeps
cost roughly proportional to *new* bills and *changed* bills only, not
your total tracked bill count.

Each bill also stores its cosponsors by NAME (not just a count), fetched
from Congress.gov's separate cosponsors endpoint - needed to answer
questions like "what bills is Senator X cosponsoring" or "what bills
has Senator Y sponsored that aren't moving."

Run once daily via .github/workflows/update-bills.yml

Required environment variables (set as GitHub Actions secrets):
  CONGRESS_API_KEY   - from https://api.congress.gov/sign-up/
  ANTHROPIC_API_KEY  - from console.anthropic.com
"""

import os
import json
import time
import datetime
import requests
import anthropic

import re

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from company_registry import resolve_company

# .get() rather than [] so offline helpers (recompute_derived_fields.py,
# fix_* scripts) can import constants from this module without API keys.
# Anything that actually calls Congress.gov checks for the key itself.
CONGRESS_API_KEY = os.environ.get("CONGRESS_API_KEY", "")
CONGRESS_BASE = "https://api.congress.gov/v3"
PIPELINE_STATE_JSON_PATH = "data/pipeline-state.json"

# --- Per-run budgets -------------------------------------------------
# Congress.gov allows roughly 5,000 requests/hour per key. A full daily
# re-check of every tracked bill (18k+ bills x 2-3 calls each) blew far
# past that, which is what stalled this pipeline in Oct 2026. The run is
# now INCREMENTAL: it asks Congress.gov which bills changed since the
# last run (cheap, 250 bills per list call) and only fetches detail for
# those. These caps bound a single run; anything left over is picked up
# next run, because the saved watermark only advances past bills that
# were actually processed.
MAX_CONGRESS_CALLS_PER_RUN = 4500
MAX_CLASSIFICATIONS_PER_RUN = 150   # Claude calls - the main cost driver (~1 cent each before caching)
LIST_PAGE_SIZE = 250                # Congress.gov's max page size
FIRST_RUN_LOOKBACK_DAYS = 3         # only used if there's no watermark AND no previous data


class CallBudgetExceeded(Exception):
    """Raised once this run has spent its Congress.gov call budget."""


_congress_calls = 0
# Only the daily incremental run (main()) enforces the call budget; the
# one-off backfill scripts that import these helpers manage their own pacing.
_budget_enforced = False


def _build_session():
    """One shared session with automatic retries + backoff for transient
    failures (timeouts, 429 rate-limits, 5xx). Retry honors Retry-After.
    Before this, a single 30s read timeout on one summary fetch crashed
    the whole run (Oct 6 2026 failure)."""
    s = requests.Session()
    retry = Retry(
        total=4, connect=4, read=4, status=4,
        backoff_factor=2,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


_session = _build_session()


def congress_get(path_or_url, params=None, timeout=45):
    """GET against Congress.gov with the shared retrying session and the
    per-run call budget. Raises CallBudgetExceeded when the budget is
    spent, requests.RequestException on any other failure."""
    global _congress_calls
    if not CONGRESS_API_KEY:
        raise RuntimeError("CONGRESS_API_KEY is not set")
    if _budget_enforced and _congress_calls >= MAX_CONGRESS_CALLS_PER_RUN:
        raise CallBudgetExceeded()
    _congress_calls += 1
    url = path_or_url if path_or_url.startswith("http") else f"{CONGRESS_BASE}{path_or_url}"
    merged = {"api_key": CONGRESS_API_KEY, "format": "json"}
    merged.update(params or {})
    resp = _session.get(url, params=merged, timeout=timeout)
    resp.raise_for_status()
    return resp.json()
BILLS_JSON_PATH = "data/bills.json"
STATS_HISTORY_JSON_PATH = "data/stats-history.json"
STATS_HISTORY_RETENTION_DAYS = 14  # only need last week + a little slack for the dashboard's week-over-week delta

# Bump this any time the CLASSIFY_PROMPT changes in a way that should
# force every bill to be re-classified (new field, reworded guidance,
# etc.) rather than reusing stale cached values. A cached record only
# gets reused if its own schema_version matches this one.
CLASSIFICATION_SCHEMA_VERSION = 4  # v4: impact_score replaced with a 7-factor weighted rubric (see CLASSIFY_PROMPT); impact_score/market_relevance now computed deterministically by this script, never asked of Claude

# Only constructed when a key is present, so offline scripts can import
# this module. Anything that classifies must run with ANTHROPIC_API_KEY.
client = anthropic.Anthropic() if os.environ.get("ANTHROPIC_API_KEY") else None

# Reserved for bills you specifically want tracked even though
# auto-discovery structurally can't find them -- e.g. a genuinely
# dormant bill (no recent action means it never appears in the
# "recently updated" sort auto-fetch relies on). NOT for hand-picking
# bills because they make a good demo; that undermines the "everything
# here is real, unbiased tracked activity" premise the dashboard relies
# on. Empty at launch -- everything is discovered organically via
# fetch_recent_bill_refs() below.
WATCHED_BILLS = []

# How many additional, auto-discovered "recently updated" bills to pull
# each run, on top of WATCHED_BILLS above. Raise this over time as you
# confirm cost stays reasonable (check the Cost page in the Claude
# Console after a few runs).
AUTO_FETCH_LIMIT = 15

CURRENT_CONGRESS = 119


def _ref_from_list_item(b):
    return {
        "congress": b["congress"],
        "type": b["type"].lower(),
        "number": int(b["number"]),
    }


def fetch_recent_bill_refs(limit):
    """Pulls the `limit` most recently-updated bills across the current
    Congress, regardless of subject. Returns a list of
    {"congress", "type", "number"} refs in the same shape as
    WATCHED_BILLS entries. (Kept for the backfill/one-off scripts; the
    daily run uses fetch_changed_bill_refs() instead.)"""
    data = congress_get(f"/bill/{CURRENT_CONGRESS}",
                        {"sort": "updateDate+desc", "limit": limit})
    return [_ref_from_list_item(b) for b in data.get("bills", [])]


def fetch_changed_bill_refs(since_iso):
    """Every bill in the current Congress whose Congress.gov updateDate
    is at/after `since_iso`, oldest change first. Paged at 250 per call,
    so even a multi-month catch-up is a few dozen calls. Returns a list
    of (ref, update_date) tuples.

    updateDate moves whenever Congress.gov touches the bill record -
    new actions, cosponsors, a newly published CRS summary, text, etc.
    That's exactly the set of bills worth re-checking."""
    since = since_iso.replace("+00:00", "Z")
    since = since.split(".")[0].rstrip("Z") + "Z"   # API wants YYYY-MM-DDTHH:MM:SSZ
    out = []
    offset = 0
    while True:
        data = congress_get(f"/bill/{CURRENT_CONGRESS}", {
            "fromDateTime": since,
            "sort": "updateDate+asc",
            "limit": LIST_PAGE_SIZE,
            "offset": offset,
        })
        bills = data.get("bills", [])
        for b in bills:
            out.append((_ref_from_list_item(b), b.get("updateDate") or ""))
        if len(bills) < LIST_PAGE_SIZE:
            break
        offset += LIST_PAGE_SIZE
    # Belt and braces: make sure it really is oldest-first, since the
    # watermark logic in main() depends on that ordering.
    out.sort(key=lambda pair: pair[1])
    return out


def fetch_bill(congress, bill_type, number):
    return congress_get(f"/bill/{congress}/{bill_type}/{number}")["bill"]


def fetch_bill_cosponsors(congress, bill_type, number):
    """Congress.gov's bill detail response only includes a cosponsor
    COUNT - the actual names (and bioguideIds, for joining against the
    lawmakers directory) live on this separate endpoint.

    limit=250: the endpoint defaults to 20 per page, which silently
    truncated cosponsor lists on popular bills before this was set.

    Returns a list of {"name", "bioguide_id"} dicts."""
    data = congress_get(f"/bill/{congress}/{bill_type}/{number}/cosponsors",
                        {"limit": 250})
    return [
        {"name": c.get("fullName", "Unknown"), "bioguide_id": c.get("bioguideId")}
        for c in data.get("cosponsors", [])
    ]


def fetch_bill_summary(congress, bill_type, number):
    """Latest CRS summary text, or "" if none has been published yet.
    A bill can have several versions (Introduced, Reported, Passed...);
    pick the most recent by actionDate/updateDate rather than relying
    on the API's ordering."""
    data = congress_get(f"/bill/{congress}/{bill_type}/{number}/summaries")
    summaries = data.get("summaries", [])
    if not summaries:
        return ""
    latest = max(summaries, key=lambda s: (s.get("actionDate") or "", s.get("updateDate") or ""))
    return latest.get("text", "")


def cbo_context_from_bill(bill):
    """Prompt-ready CBO sentence from an already-fetched bill object, or
    "". Used to be a separate fetch of the SAME bill endpoint - reading
    it off the bill we already have saves one API call per classified
    bill."""
    cbo = bill.get("cboCostEstimates") or []
    if not cbo:
        return ""
    description = cbo[0].get("description", "")
    if not description:
        return ""
    return f"CBO estimate: {description} Weigh this directly in your fiscal score."


def fetch_bill_cbo_estimate(congress, bill_type, number):
    """Kept for backward compatibility with older one-off scripts."""
    return cbo_context_from_bill(fetch_bill(congress, bill_type, number))


# Fixed taxonomy for community impact categories. This MUST stay a
# closed list (not freely generated by Claude, unlike `industry`),
# because the Community page needs to show every category - including
# ones with zero bills right now - and that only works if the set of
# possible categories is known ahead of time rather than discovered
# from whatever labels happen to show up in the data.
COMMUNITY_CATEGORIES = [
    "healthcare_access",
    "housing",
    "wages_labor",
    "consumer_protection",
    "safety",
    "education",
    "civil_rights",
    "environment",
    "veterans",
    "immigration",
]

COMMUNITY_CATEGORY_LABELS = {
    "healthcare_access": "Healthcare Access",
    "housing": "Housing",
    "wages_labor": "Wages & Labor",
    "consumer_protection": "Consumer Protection",
    "safety": "Safety",
    "education": "Education",
    "civil_rights": "Civil Rights",
    "environment": "Environment",
    "veterans": "Veterans",
    "immigration": "Immigration",
    "none": "None",
}

# Fixed taxonomy for the "industry" field. Same reasoning as
# COMMUNITY_CATEGORIES above - this MUST stay a closed list so the
# Companies and Industries pages can group bills reliably instead of
# splintering into thousands of one-off free-text variants (e.g.
# "Aerospace & Defense" vs "Defense & Aerospace" vs "Defense & National
# Security" all meaning the same thing).
INDUSTRY_TAXONOMY = [
    "Healthcare & Pharmaceuticals",
    "Education",
    "Defense & Aerospace",
    "Agriculture & Food",
    "Government & Public Administration",
    "Financial Services & Banking",
    "Insurance",
    "Telecommunications & Media",
    "Energy & Utilities",
    "Transportation & Infrastructure",
    "Real Estate & Housing",
    "Immigration & Legal Services",
    "Technology",
    "Environmental Protection & Natural Resources",
    "Manufacturing & Industrial",
    "Retail & Consumer Goods",
    "Tourism, Sports & Entertainment",
    "Labor & Employment",
    "Criminal Justice & Law Enforcement",
    "Veterans Affairs",
    "International Affairs & Trade",
    "Nonprofit & Philanthropy",
    "Social Services & Welfare",
    "Civil Rights & Social Justice",
    "Science & Research",
    "Other / Cross-Sector",
]

CLASSIFY_PROMPT = """You are a legislative impact analyst. Given a bill's
title, status, and summary, respond with ONLY a JSON object (no markdown
fences, no preamble) matching this schema:

{{
  "industry": "primary industry affected - MUST be exactly one string from
    this fixed list, copied verbatim, no variations: {industry_list}",
  "secondary_industries": ["0-3 additional industries from the same list
    that are also meaningfully affected, excluding the primary industry.
    Empty array if nothing else is meaningfully affected - most bills
    should have 0 or 1, not 3."],
  "direction": "positive" | "negative" | "mixed",
  "confidence": integer 0-100,
  "summary": "one sentence, plain language, under 30 words",
  "impact_breakdown": {{
    "economic": integer 0-30,
    "reach": integer 0-20,
    "fiscal": integer 0-15,
    "regulatory": integer 0-15,
    "industry_exposure": integer 0-10,
    "state_local": integer 0-5,
    "duration": integer 0-5
  }},
  "impact_rationale": "one sentence explaining what's actually driving the
    score - name the specific factor(s) that pushed it up or kept it down.
    If the summary field below is empty/unavailable, say so explicitly
    here and explain the score is speculative as a result.",
  "companies": [
    {{"name": "Company Name", "effect": "positive"|"negative"|"mixed", "exposure": integer 0-100}}
  ]
}}

Score each of the 7 impact_breakdown factors independently against the
band definitions below. Do not anchor to what a "typical" bill might
score - most bills tracked here are narrow and procedural and should
score low on most factors. A bill that only does one modest thing (funds
a small program, tweaks a filing deadline) should score near 0 on most
factors even if its title sounds significant. If there is no summary
text available, do not guess a moderate score from the title alone -
score every factor near the floor and say why in impact_rationale.

ECONOMIC & MARKET IMPACT (0-30) - effect on companies, industries,
employment, investment, prices, trade, markets:
  0-4   no measurable economic effect
  5-10  small/localized effect (single company or narrow niche)
  11-15 meaningful effect on a niche industry or several companies
  16-21 significant effect on a major industry or broad economic activity
  22-26 broad multi-industry/economy-wide implications
  27-30 major national economic/market restructuring

POPULATION & BUSINESS REACH (0-20) - how many people, businesses, states,
agencies, or sectors are affected:
  0-2   a single entity or tiny group
  3-6   narrow - one locality, a handful of companies
  7-10  moderate - one state, one full industry, or one federal agency's
        user base
  11-14 broad - multiple states, most of a sector, or several agencies
  15-17 very broad - a nationwide industry or large population segment
  18-20 mass reach - most of the U.S. population, economy, or businesses
        generally

FEDERAL FISCAL IMPACT (0-15) - spending, revenue, deficit, taxes, fees,
federal financial exposure. {cbo_context}
  0-2   no meaningful federal spending/revenue effect
  3-5   small appropriation, fee, or minor tax change
  6-8   moderate program funding or tax/fee change (tens of millions to
        low billions)
  9-11  substantial spending/revenue change (billions), real budget
        footprint
  12-13 major deficit/spending/tax impact (tens of billions+)
  14-15 transformative fiscal impact - hundreds of billions or a
        structural entitlement-scale change

REGULATORY & LEGAL CHANGE (0-15) - how substantially the bill changes
regulations, requirements, rights, or restrictions in existing law:
  0-2   no real change to existing law/regulation
  3-5   minor clarification or narrow technical amendment
  6-8   meaningful new requirement, restriction, or right within an
        existing framework
  9-11  substantial rewrite of the rules governing an activity or sector
  12-13 sweeping change to a major regulatory framework or body of law
  14-15 creates or abolishes an entire regulatory regime/agency, or
        fundamentally alters statutory/constitutional rights

INDUSTRY/COMPANY EXPOSURE CONCENTRATION (0-10) - whether particular
industries/companies see unusually large effects relative to the
economy as a whole:
  0-1   effects spread evenly, no concentration
  2-3   slightly concentrated in a handful of firms
  4-5   a recognizable subset of an industry bears most of the effect
  6-7   a few major players absorb most of the impact
  8-10  one or two companies, or a narrow segment, bear the overwhelming
        majority of the effect

STATE & LOCAL IMPACT (0-5) - costs, mandates, funding changes, or
responsibilities imposed on states/local governments:
  0     no state/local involvement
  1     minor reporting or coordination requirement
  2-3   real funding or mandate shift for states/localities
  4     substantial unfunded mandate or major funding change
  5     fundamental change to state/local responsibilities or the
        federal-state balance

DURATION/STRUCTURAL IMPACT (0-5) - temporary program vs. long-term or
permanent structural change:
  0     sunsets immediately / one-time only
  1     short-term (pilot program, temporary authorization)
  2-3   multi-year but not permanent
  4     long-term/quasi-permanent
  5     permanent structural change to law or policy

List at most 4 companies, only ones with real, explainable exposure.

Bill title: {title}
Status: {status}
Summary: {summary}
"""

# --- Prompt caching ---------------------------------------------------
# Everything in CLASSIFY_PROMPT above the "Bill title:" line is identical
# for every bill (~1,800 tokens: schema + scoring rubric). Sending it as a
# cached system block means repeat calls in a run pay the cache-read rate
# (10% of normal input price) for it, instead of full price every time.
# Only the bill's own title/status/summary/CBO line go in the user turn.
# Derived from CLASSIFY_PROMPT (still used as-is by the backfill script)
# so the two wordings can't drift apart.
_CLASSIFY_STATIC, _ = CLASSIFY_PROMPT.split("Bill title: {title}", 1)
CLASSIFY_SYSTEM = _CLASSIFY_STATIC.replace(
    "{cbo_context}",
    "If a CBO estimate is given with the bill below, weigh it directly in "
    "your fiscal score.",
).format(industry_list=", ".join(f'"{i}"' for i in INDUSTRY_TAXONOMY)).rstrip()

CLASSIFY_USER = """Bill title: {title}
Status: {status}
Summary: {summary}
{cbo_context}"""

# Very long CRS summaries (omnibus bills) can run 10k+ tokens. The rubric
# only needs the gist; the opening of a CRS summary carries it.
MAX_SUMMARY_CHARS = 15000

CLASSIFY_MODEL = "claude-sonnet-4-6"
# USD per 1M tokens, for the cost estimate printed at the end of each run.
_PRICE = {"input": 3.00, "output": 15.00, "cache_write": 3.75, "cache_read": 0.30}
usage_totals = {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "calls": 0}


def estimated_cost_usd():
    return round(sum(usage_totals[k] * _PRICE[k] for k in _PRICE) / 1_000_000, 4)


# Any factor total is capped by these maxes - used to validate Claude's
# response and to compute market_relevance bands consistently with the
# dashboard's "High impact bills" stat and the Bills page filter.
IMPACT_FACTOR_MAX = {
    "economic": 30, "reach": 20, "fiscal": 15, "regulatory": 15,
    "industry_exposure": 10, "state_local": 5, "duration": 5,
}


def extract_json_object(text):
    """Finds and returns the first balanced {...} object in text, using
    bracket-depth counting rather than assuming the whole string is
    clean JSON. More robust than a plain json.loads() when Claude's
    response has stray text, an extra trailing comma, or anything else
    slightly off around the actual JSON object."""
    start = text.find("{")
    if start == -1:
        raise ValueError("No '{' found in response text")
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise ValueError("No balanced '}' found to close the JSON object")


FALLBACK_CLASSIFICATION = {
    "industry": "Unknown (classification failed)",
    "secondary_industries": [],
    "direction": "mixed",
    "confidence": 0,
    "summary": "Classification failed for this bill this run - will retry next run.",
    "impact_breakdown": {k: 0 for k in IMPACT_FACTOR_MAX},
    "impact_rationale": "Classification failed for this bill this run - will retry next run.",
    "companies": [],
    "_classification_failed": True,  # never cache this - see main() loop
}


def resolve_companies(companies):
    """Runs each Claude-named company through the deterministic SEC
    resolver, replacing the free-recalled ticker with a canonical one.
    Companies that don't confidently resolve are dropped rather than
    kept with an unverified guess -- see the ticker cleanup plan's
    "Open decision" section; flip this to keep-with-a-flag instead if
    that tradeoff gets revisited."""
    resolved = []
    for c in companies or []:
        match = resolve_company(c.get("name"))
        if match is None:
            continue
        ticker, canonical_name = match
        resolved.append({
            "ticker": ticker,
            "name": canonical_name,
            "effect": c.get("effect"),
            "exposure": c.get("exposure"),
        })
    return resolved


CLASSIFY_REQUIRED_KEYS = (
    "industry", "secondary_industries", "direction", "confidence",
    "summary", "impact_breakdown", "impact_rationale", "companies",
)


def classify(title, status, summary, cbo_context="", bill_id="unknown"):
    if client is None:
        raise RuntimeError("ANTHROPIC_API_KEY is not set")
    summary = (summary or "").strip()
    if len(summary) > MAX_SUMMARY_CHARS:
        summary = summary[:MAX_SUMMARY_CHARS] + " [summary truncated]"
    message = client.messages.create(
        model=CLASSIFY_MODEL,
        max_tokens=700,  # impact_breakdown + impact_rationale + secondary_industries need the room
        system=[{
            "type": "text",
            "text": CLASSIFY_SYSTEM,
            "cache_control": {"type": "ephemeral"},
        }],
        messages=[{
            "role": "user",
            "content": CLASSIFY_USER.format(
                title=title, status=status, summary=summary or "No summary available.",
                cbo_context=cbo_context,
            ).rstrip(),
        }],
    )
    u = getattr(message, "usage", None)
    if u is not None:
        usage_totals["calls"] += 1
        usage_totals["input"] += getattr(u, "input_tokens", 0) or 0
        usage_totals["output"] += getattr(u, "output_tokens", 0) or 0
        usage_totals["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0
        usage_totals["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
    text = message.content[0].text.strip()
    text = text.replace("```json", "").replace("```", "").strip()

    try:
        json_str = extract_json_object(text)
        result = json.loads(json_str)
        # Valid JSON isn't enough - Claude occasionally returns a
        # parseable object that's missing fields (e.g. no
        # impact_breakdown), which used to crash main() with a
        # KeyError and kill the whole run. Treat that the same as a
        # parse failure: log it, fall back, retry next run.
        missing = [k for k in CLASSIFY_REQUIRED_KEYS if k not in result]
        if missing:
            raise ValueError(f"response missing required keys: {missing}")
        if not isinstance(result["impact_breakdown"], dict):
            raise ValueError("impact_breakdown is not an object")
        return result
    except (ValueError, json.JSONDecodeError) as e:
        # Don't let one malformed response take down the entire run -
        # log enough to debug later, fall back to a placeholder for
        # this bill, and let every other bill still get processed.
        # Since this fallback doesn't count as a "real" classification,
        # next run's cache check will naturally retry it (the fallback
        # summary text differs from whatever a real classification
        # would produce, so status-based caching won't accidentally
        # treat this as settled).
        print(f"WARNING: failed to parse classification JSON for {bill_id}: {e}")
        print(f"  Raw response (first 300 chars): {text[:300]!r}")
        return dict(FALLBACK_CLASSIFICATION)


def compute_impact_score_and_relevance(impact_breakdown, has_summary):
    """The total and the relevance label are ALWAYS computed here, never
    trusted from Claude's own arithmetic - this guarantees the number
    shown on the dashboard, the Bills page filter, and a bill's own
    scorecard can never drift apart from each other.

    market_relevance is a data-confidence axis, not just a magnitude
    one: WATCH overrides whatever the score says, because a score
    computed with no summary text is close to a guess. HIGH is reserved
    for bills that are BOTH scored 70+ AND backed by a real summary -
    that's what makes "High Impact Bills" mean something a person can
    trust rather than just "the biggest number we happened to produce
    from a title alone." See the 2026-08-20 impact rubric discussion
    for why this split exists.
    """
    # Clamp each factor to its allowed max in case Claude returns
    # something out of range - keeps one bad response from silently
    # inflating the total past 100.
    score = sum(
        max(0, min(int(impact_breakdown.get(factor, 0)), max_val))
        for factor, max_val in IMPACT_FACTOR_MAX.items()
    )
    if not has_summary:
        relevance = "WATCH"
    elif score >= 70:
        relevance = "HIGH"
    elif score >= 40:
        relevance = "MEDIUM"
    else:
        relevance = "LOW"
    return score, relevance


def is_on_calendar(latest_action_text):
    """A bill placed on the House Union Calendar or the Senate
    Legislative Calendar is queued for a floor vote -- Congress.gov
    doesn't expose a clean "scheduled floor votes" API, but this
    calendar-placement language reliably precedes one, and it's free:
    it comes from the same latest-action text already fetched for
    every bill, no new API calls. Used as the "upcoming votes" signal
    on the homepage's Alphoptic Signals panel."""
    text = (latest_action_text or "").lower()
    return "placed on" in text and "calendar" in text


# Phrases are matched against Congress.gov's latestAction text, lowercased.
# Order of the checks in bill_stage() matters: most-advanced stage first.
_PASSED_ONE_CHAMBER_PHRASES = (
    "passed house", "passed senate",
    "passed/agreed to in house", "passed/agreed to in senate",
    "on passage passed", "agreed to without amendment", "agreed to with an amendment",
    # The OTHER chamber logging receipt means the first one passed it.
    # These were previously caught by the bare "committee" keyword below
    # (because the text continues "...and referred to the Committee
    # on X") and showed up as "Committee action" - 437 bills as of
    # Aug 2026 that had actually passed the House.
    "received in the senate", "received in the house",
    "message on senate action sent to the house",
    "message on house action received in senate",
    "held at the desk",
    "resolution agreed to in",
    # The House logs this right after a successful passage vote.
    "motion to reconsider laid on the table",
    "directed the clerk to notify the senate",
)

_COMMITTEE_ACTION_PHRASES = (
    "reported", "ordered to be reported", "markup",
    "hearings held", "hearing held",
    "committee consideration", "subcommittee consideration",
    "discharged", "forwarded by subcommittee", "written report",
    # Calendar placement only happens after a committee reports a bill
    # (or it's discharged / placed directly by the leadership).
    "placed on the union calendar", "placed on the house calendar",
    "placed on senate legislative calendar", "placed on the senate legislative calendar",
)


def bill_stage(latest_action_text):
    """Buckets a bill into one of six stages based on its latest action
    text. Most-advanced stages are checked first, since a bill that
    "became law" also passed both chambers on the way.

    "Committee action" means a committee actually DID something -
    hearing, markup, reported, discharged. A bill that was merely
    referred to a committee (which happens to almost every bill the day
    it's introduced) stays "introduced". Before Dec 2026 any text
    containing the word "committee" counted, which put ~15,000 freshly
    referred bills in the committee bucket and made it meaningless."""
    text = (latest_action_text or "").lower()

    if "vetoed" in text or "failed of passage" in text or "failed passage" in text \
            or "failed by" in text or "rejected" in text or "indefinitely postponed" in text:
        return "failed_vetoed"
    if "became public law" in text or "became private law" in text or "signed by president" in text:
        return "became_law"
    if "presented to president" in text or "enrolled" in text or "cleared for white house" in text \
            or "resolving differences" in text:
        return "passed_both"
    if any(p in text for p in _PASSED_ONE_CHAMBER_PHRASES):
        return "passed_one_chamber"
    if any(p in text for p in _COMMITTEE_ACTION_PHRASES):
        return "committee"
    return "introduced"


STAGE_LABELS = {
    "introduced": "Introduced / referred",
    "committee": "Committee action",
    "passed_one_chamber": "Passed one chamber",
    "passed_both": "Passed both chambers",
    "became_law": "Became law",
    "failed_vetoed": "Failed / vetoed",
}


def fetch_total_bill_count():
    """A lightweight call (limit=1) purely to read the total bill count
    for the current Congress from the response's pagination info. This
    is the honest denominator for the 'Introduced' bucket - most bills
    never advance past introduced, so this total is a reasonable stand-in
    for 'how many are sitting at introduced' even though a small number
    of them have moved further."""
    data = congress_get(f"/bill/{CURRENT_CONGRESS}", {"limit": 1})
    return data.get("pagination", {}).get("count")


def derive_community_category(policy_area_name, title=None):
    """Maps Congress.gov's own official policyArea term (assigned by
    CRS, one of ~32 controlled terms, returned for free on every bill
    detail response) to our fixed community category taxonomy.

    This is DETERMINISTIC - not a Claude judgment call - since
    policyArea is authoritative government metadata, not a guess. This
    also sidesteps the earlier problem where asking Claude to infer
    community relevance came back overly conservative (everything
    landed on "none").

    The exact wording of all ~32 official policy area terms isn't
    memorized with full confidence here, so this uses substring
    matching on lowercased text rather than exact string equality -
    more forgiving of minor wording variance. Any policyArea that
    doesn't match anything below falls through to "none" and gets
    logged, so real unmapped values show up in the Action logs and the
    mapping can be refined from actual data over time.

    Veterans and Consumer Protection are special cases: neither is an
    actual term in Congress.gov's controlled policyArea vocabulary.
    Veterans' issues are folded into the broad "Armed Forces and
    National Security" area; consumer affairs is folded into the
    broad "Commerce" area. policyArea alone can never distinguish
    either one (both were silently broken, stuck at 0 bills, until
    caught by inspection), so a title check is used instead - checked
    first, ahead of and independent from the policyArea checks below.
    """
    title_lower = (title or "").lower()
    if "veteran" in title_lower:
        return "veterans"
    if "consumer" in title_lower:
        return "consumer_protection"

    name = (policy_area_name or "").lower()
    if not name:
        return "none"

    checks = [
        ("healthcare_access", ["health"]),
        ("housing", ["housing", "community development"]),
        ("wages_labor", ["labor", "employment"]),
        ("safety", ["crime and law enforcement", "law enforcement"]),
        ("education", ["education"]),
        ("civil_rights", ["civil rights", "civil liberties"]),
        ("environment", ["environmental protection", "public lands", "natural resources"]),
        ("immigration", ["immigration"]),
    ]
    for category, keywords in checks:
        if any(kw in name for kw in keywords):
            return category

    print(f"NOTE: policyArea '{policy_area_name}' didn't match any community "
          f"category mapping - defaulting to 'none'. Consider adding a keyword "
          f"for it in derive_community_category() if this looks like it should map somewhere.")
    return "none"


COMMUNITY_SCAN_BATCH = 60   # how many recently-updated bills to scan for policyArea when looking for new community-relevant bills
COMMUNITY_FETCH_LIMIT = 20  # stop once we've found this many NEW community-relevant bills not already tracked


def find_community_candidate_refs(existing_bill_ids, bill_cache):
    """Scans a batch of recently-updated bills (separate from the main
    WATCHED_BILLS/AUTO_FETCH_LIMIT pool, which is built around
    industry/stock relevance) purely to find bills with a
    community-relevant policyArea that aren't already being tracked.

    Populates `bill_cache` with every full bill object fetched during
    the scan, so the main loop in main() can reuse them instead of
    re-fetching the same bill from Congress.gov twice.

    Returns a dict of {bill_id: ref} for newly-found community bills,
    in the same shape as WATCHED_BILLS entries.
    """
    found = {}
    try:
        candidates = fetch_recent_bill_refs(COMMUNITY_SCAN_BATCH)
    except requests.HTTPError as e:
        print(f"WARNING: community candidate scan failed to fetch recent bills ({e}); skipping scan.")
        return found

    for ref in candidates:
        if len(found) >= COMMUNITY_FETCH_LIMIT:
            break
        bill_id = f"{ref['type'].upper()}{ref['number']}"
        if bill_id in existing_bill_ids or bill_id in found:
            continue
        try:
            bill = fetch_bill(ref["congress"], ref["type"], ref["number"])
        except requests.HTTPError:
            continue
        bill_cache[bill_id] = bill
        policy_area = bill.get("policyArea", {}).get("name")
        if derive_community_category(policy_area, bill.get("title")) != "none":
            found[bill_id] = ref

    return found


def passage_probability_from_count(stage, cosponsor_count):
    # Derived from the SAME stage bucketing as bill_stage(), so the
    # displayed stage and the passage odds can never disagree.
    stage_base = {
        "introduced": 10,
        "committee": 35,
        "passed_one_chamber": 65,
        "passed_both": 90,
        "became_law": 100,
        "failed_vetoed": 2,
    }
    if stage == "became_law":
        return 100
    if stage == "failed_vetoed":
        return 2
    base = stage_base.get(stage, 25)
    bump = min((cosponsor_count or 0) // 5, 20)
    return min(base + bump, 97)


def passage_probability(bill, stage):
    """Wrapper kept for callers that have a raw Congress.gov bill object."""
    return passage_probability_from_count(stage, bill.get("cosponsors", {}).get("count", 0))


BILL_ID_RE = re.compile(r"^([A-Z]+)(\d+)$")


def ref_from_previous_signal(signal):
    """Reconstructs a fetchable {congress, type, number} ref from a
    previous run's signal record, so previously-tracked bills can stay
    in the pool going forward instead of dropping out once they're no
    longer 'recently updated'. Uses the signal's own stored `congress`
    field when present; falls back to CURRENT_CONGRESS for older
    records written before that field existed."""
    match = BILL_ID_RE.match(signal["bill_id"])
    if not match:
        return None
    bill_type, number = match.groups()
    return {
        "congress": signal.get("congress", CURRENT_CONGRESS),
        "type": bill_type.lower(),
        "number": int(number),
    }


def load_previous_signals():
    """Returns {bill_id: signal_dict} from the last run's output, or an
    empty dict if there's no previous file yet (first run ever)."""
    try:
        with open(BILLS_JSON_PATH) as f:
            previous = json.load(f)
    except FileNotFoundError:
        return {}
    return {s["bill_id"]: s for s in previous.get("signals", [])}


# Slim, page-specific exports so browser pages stop needing to fetch and
# parse the full bills.json (23MB+ and growing) just to render a list.
# Called from both the daily update (main(), below) and the backfill
# script's rebuild_and_save_bills_json(), so the two write paths can't
# drift out of sync with each other.
BILLS_INDEX_JSON_PATH = "data/bills-index.json"
COMPANIES_JSON_PATH = "data/companies.json"
COMPANY_SEARCH_JSON_PATH = "data/company-search.json"
BILLS_CHUNKS_DIR = "data/bills-chunks"
NUM_BILL_CHUNKS = 40


def bill_chunk_index(bill_id, num_chunks=NUM_BILL_CHUNKS):
    """Deterministic partition of a bill_id into one of num_chunks buckets.
    Must produce identical results here and in the matching JS function on
    the bill detail page - same simple char-code-sum-mod-N approach in
    both places, so the browser can compute which chunk file to fetch
    without needing a separate lookup index."""
    return sum(ord(c) for c in bill_id) % num_chunks


def write_bill_chunks(signals, updated_at=None):
    """Partitions full bill detail into a fixed number of chunk files so
    the bill detail page can fetch ~1/40th of the archive instead of all
    23MB+ just to show one bill. Full signal dicts (every field) go in
    here, unlike the slim exports above - the detail page needs
    everything (summary, companies, cosponsor_names, etc.)."""
    updated_at = updated_at or utc_now_iso()
    os.makedirs(BILLS_CHUNKS_DIR, exist_ok=True)

    chunks = [{} for _ in range(NUM_BILL_CHUNKS)]
    for s in signals:
        idx = bill_chunk_index(s["bill_id"])
        chunks[idx][s["bill_id"]] = s

    for i, chunk in enumerate(chunks):
        path = f"{BILLS_CHUNKS_DIR}/chunk-{i}.json"
        with open(path, "w") as f:
            json.dump({"updated_at": updated_at, "bills": chunk}, f, separators=(",", ":"))

    print(f"Wrote {NUM_BILL_CHUNKS} bill detail chunks to {BILLS_CHUNKS_DIR}/.")


BILLS_LOOKUP_JSON_PATH = "data/bills-lookup.json"


def write_bills_lookup(signals, updated_at=None):
    """A much smaller companion to bills-index.json, carrying only what
    a page needs to resolve a bare bill_id into something displayable
    (title/stage/date) without loading every other field on every bill.
    First consumer: the lawmakers directory page, which only needs to
    label a list of bill_ids, not analyze them.

    Values are arrays [title, stage, last_action_date] rather than
    {"title": ..., "stage": ..., ...} objects -- skipping the repeated
    key names across 14,000+ bills is most of the size difference from
    bills-index.json. Small tradeoff: any future consumer has to know
    the array's field order (see the comment below) rather than reading
    self-describing keys."""
    updated_at = updated_at or utc_now_iso()
    # Array order: [title, stage, last_action_date]
    lookup = {
        s.get("bill_id"): [s.get("title"), s.get("stage"), s.get("last_action_date")]
        for s in signals
    }
    with open(BILLS_LOOKUP_JSON_PATH, "w") as f:
        json.dump({"updated_at": updated_at, "bills": lookup}, f, separators=(",", ":"))
    print(f"Wrote {BILLS_LOOKUP_JSON_PATH} ({len(lookup)} bills).")


def update_stats_history(summary):
    """Appends today's headline stats to a small rolling log so the
    dashboard can show week-over-week deltas (e.g. "+38 this week" on
    Bills tracked). Overwrites any existing entry for today, since this
    script can be re-run same-day. Returns the stat values from exactly
    7 days ago, or None per stat if that far back isn't in the log yet
    (e.g. the first week after this was added)."""
    today_str = datetime.datetime.utcnow().date().isoformat()
    try:
        with open(STATS_HISTORY_JSON_PATH) as f:
            history = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        history = []

    history = [h for h in history if h.get("date") != today_str]
    history.append({
        "date": today_str,
        "bills_tracked": summary["bills_tracked"],
        "high_impact": summary["high_impact"],
        "industries_affected": summary["industries_affected"],
        "watch_list": summary["watch_list"],
    })

    cutoff = (datetime.datetime.utcnow().date()
              - datetime.timedelta(days=STATS_HISTORY_RETENTION_DAYS)).isoformat()
    history = [h for h in history if h.get("date", "") >= cutoff]
    history.sort(key=lambda h: h["date"])

    os.makedirs("data", exist_ok=True)
    with open(STATS_HISTORY_JSON_PATH, "w") as f:
        json.dump(history, f, separators=(",", ":"))

    week_ago_str = (datetime.datetime.utcnow().date() - datetime.timedelta(days=7)).isoformat()
    week_ago_entry = next((h for h in history if h["date"] == week_ago_str), None)
    return week_ago_entry


def write_slim_data_files(signals, summary=None, updated_at=None):
    updated_at = updated_at or utc_now_iso()

    index_rows = [
        {
            "bill_id": s.get("bill_id"),
            "title": s.get("title"),
            "industry": s.get("industry"),
            "direction": s.get("direction"),
            "stage": s.get("stage"),
            "on_calendar": s.get("on_calendar", False),
            "status": s.get("status"),
            "impact_score": s.get("impact_score"),
            # The Bills page's High Impact / Watch List tabs filter on
            # this, not on impact_score directly - see
            # compute_impact_score_and_relevance() for why a raw score
            # threshold alone isn't enough to call something "high impact."
            "market_relevance": s.get("market_relevance"),
            "passage_probability": s.get("passage_probability"),
            "sponsor": s.get("sponsor"),
            "community_category": s.get("community_category"),
            "community_category_label": s.get("community_category_label"),
            "last_action_date": s.get("last_action_date"),
            # For the Signals page, which used to load the full 35MB
            # bills.json just to show these two fields.
            "confidence": s.get("confidence"),
            "tickers": [c.get("ticker") for c in (s.get("companies") or [])
                        if isinstance(c, dict) and c.get("ticker")],
        }
        for s in signals
    ]
    with open(BILLS_INDEX_JSON_PATH, "w") as f:
        json.dump(
            {"updated_at": updated_at, "summary": summary, "bills": index_rows},
            f, separators=(",", ":"),
        )

    company_rows = []
    for s in signals:
        companies = s.get("companies")
        # Defensive: at least one existing signal had "companies"
        # stored as a raw string instead of a list (see the
        # sanitize_classification fix in backfill_bills_history.py),
        # which iterates character-by-character and crashes the next
        # line on `.get`. Skip anything that isn't actually a list of
        # dicts rather than let one bad record take down this rebuild.
        if not isinstance(companies, list):
            continue
        for c in companies:
            if not isinstance(c, dict):
                continue
            company_rows.append({
                "ticker": c.get("ticker"),
                "name": c.get("name"),
                "effect": c.get("effect"),
                "exposure": c.get("exposure"),
                "bill_id": s.get("bill_id"),
                "bill_title": s.get("title"),
                "industry": s.get("industry"),
            })
    with open(COMPANIES_JSON_PATH, "w") as f:
        json.dump({"updated_at": updated_at, "companies": company_rows}, f, separators=(",", ":"))

    # Tiny ticker list for the header search box: [ticker, name, bill_count].
    # companies.json is 5MB+; search only needs one row per company.
    by_ticker = {}
    for row in company_rows:
        tk = row.get("ticker")
        if not tk:
            continue
        entry = by_ticker.setdefault(tk, [tk, row.get("name") or "", 0])
        entry[2] += 1
    with open(COMPANY_SEARCH_JSON_PATH, "w") as f:
        json.dump({"updated_at": updated_at,
                   "companies": sorted(by_ticker.values(), key=lambda r: -r[2])},
                  f, separators=(",", ":"))

    print(f"Wrote {BILLS_INDEX_JSON_PATH} ({len(index_rows)} rows) and "
          f"{COMPANIES_JSON_PATH} ({len(company_rows)} rows).")


def load_pipeline_state():
    try:
        with open(PIPELINE_STATE_JSON_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_pipeline_state(state):
    os.makedirs("data", exist_ok=True)
    with open(PIPELINE_STATE_JSON_PATH, "w") as f:
        json.dump(state, f, indent=2)


def utc_now_iso():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def apply_derived_fields(signal):
    """Fields computed deterministically from data already on the
    record. Re-applied to EVERY tracked bill on every run (cheap, no API
    calls), so a logic change here - like the Dec 2026 stage fix -
    reaches all 18k bills immediately instead of only the ones that
    happen to change."""
    status = signal.get("status") or ""
    stage = bill_stage(status)
    signal["stage"] = stage
    signal["on_calendar"] = is_on_calendar(status)
    signal["passage_probability"] = passage_probability_from_count(stage, signal.get("cosponsors", 0))
    cat = signal.get("community_category") or "none"
    signal["community_category_label"] = COMMUNITY_CATEGORY_LABELS.get(cat, "None")
    signal.setdefault("next_event", "TBD")
    return signal


REQUIRED_CACHE_FIELDS = (
    "industry", "secondary_industries", "direction", "confidence",
    "summary", "impact_breakdown", "impact_rationale", "companies",
    "has_summary", "market_relevance",
)


def cache_is_usable(cached):
    return bool(cached
                and cached.get("schema_version") == CLASSIFICATION_SCHEMA_VERSION
                and all(field in cached for field in REQUIRED_CACHE_FIELDS))


class NeedsClassificationBudget(Exception):
    """This bill needs a Claude call but the run's classification budget is spent."""


def process_bill(bill_id, ref, cached, budget):
    """Fetches one changed bill and returns its new signal record.

    Claude is only called when something meaningful changed:
      - the bill is new, or its cached record is incomplete / older schema
      - its latest action (status) changed
      - it was WATCH (no CRS summary) and a summary has now been published
    Unlike the old daily run, WATCH bills are NOT reclassified just for
    being WATCH - that alone was ~7,500 Claude calls a day."""
    bill = fetch_bill(ref["congress"], ref["type"], ref["number"])
    title = bill.get("title", "")
    status = bill.get("latestAction", {}).get("text", "")
    status_date = bill.get("latestAction", {}).get("actionDate", "")

    try:
        cosponsors = fetch_bill_cosponsors(ref["congress"], ref["type"], ref["number"])
    except CallBudgetExceeded:
        raise
    except requests.exceptions.RequestException as e:
        print(f"WARNING: cosponsor fetch failed for {bill_id} ({e}); keeping previous list.")
        cosponsors = None

    summary_text = None
    if not cache_is_usable(cached) or cached.get("status") != status:
        need_classify = True
    elif cached.get("market_relevance") == "WATCH":
        summary_text = fetch_bill_summary(ref["congress"], ref["type"], ref["number"])
        need_classify = bool(summary_text)
    else:
        need_classify = False

    if need_classify:
        if budget["classified"] >= MAX_CLASSIFICATIONS_PER_RUN:
            raise NeedsClassificationBudget()
        if summary_text is None:
            summary_text = fetch_bill_summary(ref["congress"], ref["type"], ref["number"])
        classification = classify(title, status, summary_text, cbo_context_from_bill(bill), bill_id=bill_id)
        classification["companies"] = resolve_companies(classification["companies"])
        has_summary = bool(summary_text)
        impact_score, market_relevance = compute_impact_score_and_relevance(
            classification["impact_breakdown"], has_summary)
        classification["has_summary"] = has_summary
        classification["market_relevance"] = market_relevance
        budget["classified"] += 1
        failed = classification.get("_classification_failed", False)
        schema_version = None if failed else CLASSIFICATION_SCHEMA_VERSION
        if failed:
            budget["retry"][bill_id] = ref
    else:
        classification = {field: cached[field] for field in REQUIRED_CACHE_FIELDS}
        impact_score = cached["impact_score"]
        schema_version = cached.get("schema_version")
        budget["reused"] += 1

    if cosponsors is None:
        cosponsor_names = (cached or {}).get("cosponsor_names", [])
        cosponsor_ids = (cached or {}).get("cosponsor_ids", [])
    else:
        cosponsor_names = [c["name"] for c in cosponsors]
        cosponsor_ids = [c.get("bioguide_id") for c in cosponsors]

    community_category = derive_community_category(bill.get("policyArea", {}).get("name"), title)
    sponsor = (bill.get("sponsors") or [{}])[0]

    record = {
        "bill_id": bill_id,
        "congress": ref["congress"],
        "title": title,
        "industry": classification["industry"],
        "secondary_industries": classification["secondary_industries"],
        "direction": classification["direction"],
        "impact_score": impact_score,
        "impact_breakdown": classification["impact_breakdown"],
        "impact_rationale": classification["impact_rationale"],
        "has_summary": classification["has_summary"],
        "market_relevance": classification["market_relevance"],
        "confidence": classification["confidence"],
        "status": status,
        "schema_version": schema_version,
        "community_category": community_category,
        "sponsor": sponsor.get("fullName", "Unknown"),
        "sponsor_bioguide_id": sponsor.get("bioguideId"),
        "cosponsors": bill.get("cosponsors", {}).get("count", 0),
        "cosponsor_names": cosponsor_names,
        "cosponsor_ids": cosponsor_ids,
        "last_action": status,
        "last_action_date": status_date,
        "next_event": (cached or {}).get("next_event", "TBD"),
        "summary": classification["summary"],
        "companies": classification["companies"],
    }
    return apply_derived_fields(record)


def build_summary(signals, classified_this_run, total_bills_this_congress, week_ago):
    stage_counts = {stage: 0 for stage in STAGE_LABELS}
    for s in signals:
        stage_counts[s["stage"]] = stage_counts.get(s["stage"], 0) + 1

    community_counts = {cat: 0 for cat in COMMUNITY_CATEGORIES}
    for s in signals:
        cat = s.get("community_category")
        if cat in community_counts:
            community_counts[cat] += 1

    summary_core = {
        "bills_tracked": len(signals),
        # HIGH requires a real published summary too - see
        # compute_impact_score_and_relevance().
        "high_impact": sum(1 for s in signals if s.get("market_relevance") == "HIGH"),
        "watch_list": sum(1 for s in signals if s.get("market_relevance") == "WATCH"),
        "industries_affected": len({s.get("industry") for s in signals}),
    }
    if week_ago is None:
        week_ago = update_stats_history(summary_core)
    week_over_week = {
        k: (summary_core[k] - week_ago[k]) if week_ago and k in week_ago else None
        for k in ("bills_tracked", "high_impact", "industries_affected", "watch_list")
    }

    # Small preview for the dashboard's Watchlist panel, so the homepage
    # doesn't need the full 35MB bills.json just to show six tickers.
    preview, seen = [], set()
    ranked = sorted(signals, key=lambda s: (s.get("impact_score") or 0), reverse=True)
    for s in ranked:
        for c in s.get("companies") or []:
            if not isinstance(c, dict) or not c.get("ticker") or c["ticker"] in seen:
                continue
            seen.add(c["ticker"])
            preview.append({"ticker": c["ticker"], "name": c.get("name"),
                            "effect": c.get("effect"), "exposure": c.get("exposure"),
                            "industry": s.get("industry")})
        if len(preview) >= 6:
            break

    return {
        **summary_core,
        "new_signals_today": classified_this_run,
        "week_over_week": week_over_week,
        "total_bills_this_congress": total_bills_this_congress,
        "stage_breakdown": [
            {
                "stage": stage,
                "label": STAGE_LABELS[stage],
                "count": stage_counts.get(stage, 0),
                # Only "introduced" is a sample of a larger population.
                "full_coverage": stage != "introduced",
            }
            for stage in STAGE_LABELS
        ],
        "community_categories": [
            {"category": cat, "label": COMMUNITY_CATEGORY_LABELS[cat], "count": community_counts[cat]}
            for cat in COMMUNITY_CATEGORIES
        ],
        "watchlist_preview": preview,
    }


def write_all_outputs(signals, summary, updated_at):
    output = {"updated_at": updated_at, "summary": summary, "signals": signals}
    os.makedirs("data", exist_ok=True)
    with open(BILLS_JSON_PATH, "w") as f:
        json.dump(output, f, indent=2)
    write_slim_data_files(signals, summary=summary, updated_at=updated_at)
    write_bill_chunks(signals, updated_at=updated_at)
    write_bills_lookup(signals, updated_at=updated_at)


def main():
    global _budget_enforced
    _budget_enforced = True
    run_started = utc_now_iso()
    previous_by_id = load_previous_signals()
    state = load_pipeline_state()

    # Where to resume: the saved watermark, else the existing data's
    # timestamp (first run after this rewrite - catches up from Aug 22
    # 2026), else a short lookback for a brand-new install.
    since = state.get("watermark")
    if not since and os.path.exists(BILLS_JSON_PATH):
        with open(BILLS_JSON_PATH) as f:
            since = json.load(f).get("updated_at")
    if not since:
        since = (datetime.datetime.now(datetime.timezone.utc)
                 - datetime.timedelta(days=FIRST_RUN_LOOKBACK_DAYS)).isoformat()
    print(f"Checking for bills updated since {since}")

    changed = fetch_changed_bill_refs(since)
    print(f"Congress.gov reports {len(changed)} bills changed since then.")

    # Queue: earlier failures first, then hand-picked bills, then changes.
    queue, queued = [], set()

    def enqueue(bill_id, ref, update_date):
        if bill_id not in queued:
            queued.add(bill_id)
            queue.append((bill_id, ref, update_date))

    for item in state.get("retry", []):
        if item.get("bill_id") and item.get("type") and item.get("number"):
            enqueue(item["bill_id"], {"congress": item.get("congress", CURRENT_CONGRESS),
                                      "type": item["type"], "number": int(item["number"])}, None)
    for ref in WATCHED_BILLS:
        enqueue(f"{ref['type'].upper()}{ref['number']}", ref, None)
    for ref, update_date in changed:
        enqueue(f"{ref['type'].upper()}{ref['number']}", ref, update_date)

    budget = {"classified": 0, "reused": 0, "retry": {}}
    updated = {}
    stopped_reason = None
    new_watermark = run_started
    leftover_retries = {}

    for i, (bill_id, ref, update_date) in enumerate(queue):
        try:
            updated[bill_id] = process_bill(bill_id, ref, previous_by_id.get(bill_id), budget)
        except (CallBudgetExceeded, NeedsClassificationBudget) as e:
            stopped_reason = ("Congress.gov call budget" if isinstance(e, CallBudgetExceeded)
                              else "classification budget")
            # Resume from the first unprocessed CHANGED bill next run.
            # Unprocessed retry/watched entries go back on the retry list.
            rest = queue[i:]
            leftover_retries.update({b: r for b, r, u in rest if u is None})
            first_changed = next((u for _, _, u in rest if u), None)
            new_watermark = first_changed or run_started
            break
        except requests.exceptions.RequestException as e:
            print(f"WARNING: fetch failed for {bill_id} ({e}); will retry next run.")
            budget["retry"][bill_id] = ref
        except Exception as e:  # never let one bad bill kill the run
            print(f"WARNING: unexpected error on {bill_id} ({type(e).__name__}: {e}); will retry next run.")
            budget["retry"][bill_id] = ref

    if stopped_reason:
        print(f"Stopped early: hit the {stopped_reason}. "
              f"{len(queue) - len(updated)} bills left for the next run.")

    merged = dict(previous_by_id)
    merged.update(updated)
    signals = [apply_derived_fields(s) for s in merged.values()]

    try:
        total_bills_this_congress = fetch_total_bill_count()
    except (requests.exceptions.RequestException, CallBudgetExceeded) as e:
        print(f"WARNING: couldn't fetch total bill count ({e}); omitting from output.")
        total_bills_this_congress = None

    summary = build_summary(signals, budget["classified"], total_bills_this_congress, None)
    updated_at = utc_now_iso()
    write_all_outputs(signals, summary, updated_at)

    save_pipeline_state({
        "watermark": new_watermark,
        "retry": [
            {"bill_id": b, "congress": r["congress"], "type": r["type"], "number": r["number"]}
            for b, r in sorted({**leftover_retries, **budget["retry"]}.items())
        ],
        "last_run": {
            "finished_at": updated_at,
            "changed_reported": len(changed),
            "processed": len(updated),
            "classified": budget["classified"],
            "reused": budget["reused"],
            "congress_calls": _congress_calls,
            "claude_tokens": dict(usage_totals),
            "estimated_claude_cost_usd": estimated_cost_usd(),
            "caught_up": stopped_reason is None,
            "stopped_reason": stopped_reason,
        },
    })

    print(f"Wrote {len(signals)} signals ({len(updated)} refreshed, "
          f"{budget['classified']} newly classified, {budget['reused']} reused, "
          f"{_congress_calls} Congress.gov calls). Caught up: {stopped_reason is None}.")
    print(f"Claude usage: {usage_totals} -> estimated cost ${estimated_cost_usd():.2f}")


if __name__ == "__main__":
    main()
