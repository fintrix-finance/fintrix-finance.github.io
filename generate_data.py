#!/usr/bin/env python3
"""
FINTRIX daily content generator.

Regenerates EVERY daily section of the magazine once a day: the cover lines,
the Big Story, Finnexus Explains, Venture Vault, Market Watch, the Daily Brief
and the Geopolitics page. Only the Credits / authors page stays fixed.
The website (index.html) reads data.json when it loads.

On days the Indian market is shut (weekends and NSE trading holidays - see
trading_calendar.py) the issue still publishes with that day's date: every
news section refreshes as usual and the market sections carry the last
session's close, labelled with that session's date so nothing reads as stale
or as a live quote.

Where the content comes from (all free, no paid tiers):
  * Market Watch NUMBERS come straight from Yahoo Finance's public chart feed
    and are computed here in Python. The AI never writes a number on that page.
  * STORIES are written by Gemini (free tier), but only from today's real news
    headlines pulled from Google News RSS. Every story must name the headline
    numbers it is based on, and any figure in the text must appear in those
    headlines or in the market data - otherwise the answer is thrown away.
    (Google Search grounding is not free on the Gemini 3.x models, so it is
    deliberately not used - it would bill if billing were ever turned on.)

Four steps run in sequence:
  1. market data  - index levels, commodities, Nifty 50 gainers/losers, sectors
  2. "features"    - Big Story + Explains + Venture Vault + their cover teasers
  3. "markets"     - Daily Brief (3 stories + quick briefs) + IPO desk + cover lines
  4. "geopolitics" - Geopolitics page + cover In Brief item 01 (same answer, so
                     the cover teaser always matches the story)

Story IMAGES change daily too: Gemini names a photo subject per lead story
(image_query) and this script resolves it against Wikimedia Commons (free
licence, stable hotlinks), checking the thumbnail URL actually answers with
image bytes before writing it into data.json. A story whose image cannot be
verified simply gets no image (the page hides the slot - never a broken icon);
if NO image can be resolved at all, the script exits without touching
data.json, same as any other failure.

If anything goes wrong - the news feeds are down, Gemini fails or answers
with an unsupported figure - the script exits with an error WITHOUT touching
data.json, so the site keeps showing the previous day. One exception: a single
market series whose feed fails or looks stale no longer kills the run - the
series is carried from the previous issue with an explicit "as of" label on
the page, exactly like whole market sections are carried on holidays. A number
is never invented: a carried number is always a real close from an earlier
issue.
Needs one environment variable:
  GEMINI_API_KEY   a free key from https://aistudio.google.com/apikey

Optional:
  GEMINI_MODELS    comma-separated model fallbacks
                   (default: gemini-3.6-flash,gemini-3.5-flash-lite)

Runs on Python 3.9+ with no extra packages to install.
"""

import glob
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

from trading_calendar import (indian_trading_day, last_trading_day,
                            asof_close_label)

IST = timezone(timedelta(hours=5, minutes=30))
TODAY = datetime.now(IST)
NOW_UTC = datetime.now(timezone.utc)
DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.json")
UA = {"User-Agent": "Mozilla/5.0 (compatible; FINTRIX-daily/1.0)"}

DEFAULT_MODELS = "gemini-3.6-flash,gemini-3.5-flash,gemini-3.5-flash-lite"
MODELS = [m.strip() for m in os.environ.get("GEMINI_MODELS", DEFAULT_MODELS).split(",") if m.strip()]

# Nifty 50 members (NSE symbols). NSE reshuffles the index twice a year
# (March and September) - update this list when that happens.
NIFTY50 = {
    "ADANIENT": "Adani Enterprises", "ADANIPORTS": "Adani Ports", "APOLLOHOSP": "Apollo Hospitals",
    "ASIANPAINT": "Asian Paints", "AXISBANK": "Axis Bank", "BAJAJ-AUTO": "Bajaj Auto",
    "BAJFINANCE": "Bajaj Finance", "BAJAJFINSV": "Bajaj Finserv", "BEL": "Bharat Electronics",
    "BHARTIARTL": "Bharti Airtel", "CIPLA": "Cipla", "COALINDIA": "Coal India",
    "DRREDDY": "Dr. Reddy's", "EICHERMOT": "Eicher Motors", "ETERNAL": "Eternal",
    "GRASIM": "Grasim", "HCLTECH": "HCLTech", "HDFCBANK": "HDFC Bank", "HDFCLIFE": "HDFC Life",
    "HINDALCO": "Hindalco", "HINDUNILVR": "Hindustan Unilever", "ICICIBANK": "ICICI Bank",
    "INDIGO": "InterGlobe Aviation", "INFY": "Infosys", "ITC": "ITC", "JIOFIN": "Jio Financial",
    "JSWSTEEL": "JSW Steel", "KOTAKBANK": "Kotak Mahindra Bank", "LT": "Larsen & Toubro",
    "M&M": "Mahindra & Mahindra", "MARUTI": "Maruti Suzuki", "MAXHEALTH": "Max Healthcare",
    "NESTLEIND": "Nestle India", "NTPC": "NTPC", "ONGC": "ONGC", "POWERGRID": "Power Grid",
    "RELIANCE": "Reliance Industries", "SBILIFE": "SBI Life", "SHRIRAMFIN": "Shriram Finance",
    "SBIN": "State Bank of India", "SUNPHARMA": "Sun Pharma", "TCS": "TCS",
    "TATACONSUM": "Tata Consumer", "TMPV": "Tata Motors PV", "TATASTEEL": "Tata Steel",
    "TECHM": "Tech Mahindra", "TITAN": "Titan", "TRENT": "Trent", "ULTRACEMCO": "UltraTech Cement",
    "WIPRO": "Wipro",
}

SECTORS = {"^CNXIT": "IT", "^CNXAUTO": "Auto", "^CNXFMCG": "FMCG", "^CNXPHARMA": "Pharma",
           "^CNXREALTY": "Realty", "^CNXMETAL": "Metal", "^CNXENERGY": "Energy",
           "^NSEBANK": "Banks", "^CNXPSUBANK": "PSU Banks", "^CNXMEDIA": "Media"}

# ---------------- Data Desk: commodities, alternatives, cap race, funds ----------------
# Every number in these sections is computed from free live feeds - Yahoo
# Finance for market prices and api.mfapi.in (an AMFI NAV mirror) for mutual
# fund NAVs. The AI never sees or writes any of them.

COMMODITIES = [
    ("Gold", "GC=F", "$/oz", "{:,.0f}"),
    ("Silver", "SI=F", "$/oz", "{:,.2f}"),
    ("Brent Crude", "BZ=F", "$/bbl", "{:.2f}"),
    ("WTI Crude", "CL=F", "$/bbl", "{:.2f}"),
]

# Indian REITs and InvITs listed on the NSE (Yahoo Finance symbols).
ALTERNATIVES = [
    ("Embassy REIT", "EMBASSY.NS"),
    ("Nexus Select REIT", "NXST.NS"),
    ("Mindspace REIT", "MINDSPACE.NS"),
    ("Brookfield REIT", "BIRET.NS"),
    ("PowerGrid InvIT", "PGINVIT.NS"),
]

# The market-cap race: large vs mid vs small.
CAP_INDICES = [
    ("Nifty 50", "Large cap", "^NSEI"),
    ("Nifty Midcap 150", "Mid cap", "NIFTYMIDCAP150.NS"),
    ("Nifty Smallcap 250", "Small cap", "NIFTYSMLCAP250.NS"),
]

# Mutual funds: AMFI scheme codes for direct-plan growth options, one per
# category. NAV history comes from api.mfapi.in (free, no key needed).
MF_SCHEMES = [
    ("ICICI Pru Large Cap", "Large cap", 120586),
    ("MO Midcap 150 Index", "Mid cap", 147622),
    ("Nippon Small Cap", "Small cap", 118778),
    ("Parag Parikh Flexi Cap", "Flexi cap", 122639),
]

NEWS_QUERIES = {
    "india_business": "India economy OR RBI OR Sensex OR Nifty when:1d",
    "india_corporate": "India company results OR acquisition OR deal crore when:1d",
    "startups": "Indian startup raises funding when:2d",
    "ipo": "IPO India subscription OR listing OR price band when:2d",
    # Big tech and AI business news (earnings, chips, models, big moves) -
    # the stories a young audience is actually talking about.
    "tech_ai": "Nvidia OR OpenAI OR artificial intelligence OR Big Tech OR semiconductor when:1d",
    "geopolitics": "India foreign policy OR trade OR tariffs OR summit OR sanctions when:1d",
    "global": "global markets OR Wall Street OR Nasdaq OR Federal Reserve OR oil prices OR gold prices when:1d",
}

HEADLINE_BLOCK_NOTE = """Today's real news headlines (numbered; source outlet and publish time in brackets):
{headlines}

HARD RULES about facts:
- Write ONLY about stories that appear in the headlines above. Do not invent companies,
  people, deals, funding rounds, events or dates.
- Every figure you write (amounts, percentages, index levels, counts) must appear in the
  headlines or market data above. If a figure is not there, describe it without a number.
- You may add general background knowledge to explain concepts, but no new specific facts.
- Each story object has a "sources" list: the headline numbers it is based on.
"""

FEATURES_PROMPT = """You are the features editor of FINTRIX, a college finance club magazine in India.
Today is {today} (India time).

Verified market data for the last completed session (already on the page - do not change it):
{market_summary}

{headline_block}
{rotation}Pick ONE big-story topic from the headlines: the most interesting business, finance
or markets story for a young reader new to finance - Indian or global. Policy, a sector shift,
a major corporate move, a consumer trend, or a big tech/AI story with a money angle (the kind
everyone is talking about, like a chip giant's earnings shock or a major AI launch) all qualify.
Prefer a story that broke in the last 24 hours over a slow-moving continuing saga.

Reply with ONLY a JSON object (no markdown fences, no commentary) in exactly this shape:

{{
  "cover": {{
    "big_story_teaser": "one line, max 90 characters, cover teaser for the big story",
    "venture_teaser": "one line, max 90 characters, cover teaser for the venture story"
  }},
  "big_story": {{
    "sources": [1, 2],
    "image_query": "2-4 words naming a concrete, photographable subject central to the story (a building, institution, product, place or person), e.g. Reserve Bank of India or Boeing 787 - not an abstract concept",
    "headline": "max 40 characters, short punchy magazine headline",
    "subhead": "max 90 characters, ALL CAPS standfirst expanding on the headline",
    "paragraphs": [
      "paragraph 1, 3-4 sentences, sets the scene with the real detail from the headlines",
      "paragraph 2, 3-4 sentences, the context and why it is happening",
      "paragraph 3, 3-4 sentences, what it means and what to watch"
    ],
    "pullbox": "max 220 characters, one sharp 'big idea' takeaway from the story"
  }},
  "explains": {{
    "title": "max 45 characters, 'What is X?' style title for the key concept in the big story",
    "paragraphs": [
      "paragraph 1, 2-3 sentences, plain-English origin/definition of the concept",
      "paragraph 2, 2-3 sentences, how it plays out in practice"
    ]
  }},
  "venture_vault": {{
    "sources": [3],
    "paragraphs": [
      "paragraph 1, 2-3 sentences, a REAL startup funding or growth story from the headlines (prefer Indian startups): who, how much, what they do",
      "paragraph 2, 2-3 sentences, the backers, the founders' bet, why it matters"
    ]
  }}
}}

Rules:
- big_story.image_query names the subject used to find a real photograph for the story - pick
  something a photo archive is likely to have (e.g. a named bank, company HQ, currency, city).
- The explains box must explain the central concept of THIS big story (they appear side by side).
- Venture Vault must be a different story from the big story, about a real named startup in the headlines.
- cover.big_story_teaser must describe THIS big story, and cover.venture_teaser must name the SAME
  startup as the venture_vault paragraphs - they appear together.
- If the big story mentions how an index such as the Sensex or Nifty moved (headline, subhead,
  teaser or pullbox), the direction and any figure MUST match the verified market data above -
  never write up when it closed down or down when it closed up. If the headlines describe an
  index move that contradicts the verified data, write the story without that move or pick a
  different topic.
- Tone: a smart college finance magazine - plain English, no jargon dumps, Indian-market focus.
- Every string must be plain text. No HTML tags, no markdown, no links.
- Use the actual ₹ character (not HTML entities) where a rupee amount appears.
"""

MARKETS_PROMPT = """You are the markets editor of FINTRIX, a college finance club magazine in India.
Today is {today} (India time).

Verified market data for the last completed session (already on the page - do not change it):
{market_summary}

{headline_block}
Reply with ONLY a JSON object (no markdown fences, no commentary) in exactly this shape:

{{
  "cover": {{
    "market_watch_teaser": "one line, max 90 characters, cover teaser for the market page, consistent with the market data (up/down direction must match)",
    "daily_brief_teaser": "one line, max 90 characters, mentions the lead daily brief stories",
    "inbrief_2": "max 35 characters, ultra-short label for story_1 below",
    "inbrief_3": "max 35 characters, ultra-short label for story_2 below",
    "inbrief_4": "max 35 characters, ultra-short label for story_3 below"
  }},
  "ipo_desk": [
    {{"name": "Company", "note": "max 45 chars, e.g. ₹680 cr issue closes Friday", "sources": [4]}}
  ],
  "daily_brief": {{
    "story_1": {{
      "sources": [5],
      "image_query": "2-4 words naming a concrete, photographable subject central to story_1 (a building, institution, product, place or person) - not an abstract concept",
      "kicker": "India | Monetary Policy style label, max 35 chars",
      "headline": "max 60 chars, magazine headline",
      "paragraphs": ["paragraph 1, 3-4 sentences", "paragraph 2, 2-3 sentences"]
    }},
    "story_2": {{
      "sources": [6],
      "kicker": "Global | Markets style label, max 35 chars",
      "headline": "max 60 chars",
      "paragraphs": ["paragraph 1", "paragraph 2"]
    }},
    "story_3": {{
      "sources": [7],
      "kicker": "section label, max 35 chars",
      "headline": "max 60 chars",
      "paragraphs": ["one paragraph, 2-3 sentences"]
    }},
    "also_today": {{
      "items": [
        "max 100 characters, one-line finance/business brief, different from every story above",
        "another one, max 100 characters",
        "another one, max 100 characters",
        "another one, max 100 characters"
      ],
      "sources": [8, 9]
    }}
  }}
}}

Rules:
- "ipo_desk": 1 to 3 live or upcoming Indian IPOs named in the headlines. If none are in the
  headlines, return exactly one item: {{"name": "IPO desk", "note": "No major issues open today", "sources": []}}.
- daily_brief: three short finance/business stories of the day, each a DIFFERENT real story,
  at least two India-focused (RBI, policy, Indian corporate, tax, markets); one can be global
  (AI, US markets, oil, geopolitics). story_3 is the shortest.
- also_today: four more one-line briefs from OTHER headlines, none repeating a story used
  anywhere in today's issue.
- story_1.image_query names the subject used to find a real photograph for story_1.
- cover.inbrief_2, inbrief_3 and inbrief_4 sit on the cover and link to story_1, story_2 and
  story_3 RESPECTIVELY. Each label MUST be about that exact story and MUST reuse at least one
  distinctive content word (not "India", "trade", "deal" etc.) from that story's own headline
  or kicker - e.g. for a story headlined "Sebi clears NSE listing", a good label is
  "NSE listing gets Sebi nod", NOT "Markets at a record high".
- If any daily_brief story, also_today item or cover label mentions how an index such as
  the Sensex or Nifty moved, the direction and any figure MUST match the verified market data
  above. When the day's market headlines contradict that data (e.g. an intraday move after the
  published close), prefer non-market stories for the brief.
- Avoid the big story already chosen for today: {avoid}
- {rotation}story_1 is the lead brief on the cover. It MUST be a different story AND a different
  theme from every headline listed above (e.g. if a trade pact led recently, do not lead with
  it again). Use story_2 or story_3 for a recurring theme only if there is a genuinely new
  development, and only after a fresh story_1.
- Tone: a smart college finance magazine - plain English, no jargon dumps.
- Use the actual ₹ character, not HTML entities. Plain text only - no HTML, markdown or links.
"""

GEOPOLITICS_PROMPT = """You are the geopolitics editor of FINTRIX, a college finance club magazine in India.
Today is {today} (India time).

{headline_block}
{rotation}Pick ONE geopolitical story from the headlines that matters for India's economy, trade or
markets: power, trade and strategic relationships shaping business (India's ties with China,
the US, Russia, the Gulf or the EU; trade deals and tariffs; sanctions; conflicts affecting oil
or shipping; summits). A trade negotiation with no genuinely new development today is a weak
lead - prefer a fresher story when the list has one.
{avoid}
Reply with ONLY a JSON object (no markdown fences, no commentary) in exactly this shape:

{{
  "cover": {{
    "inbrief_1": "max 35 characters, ultra-short cover label teasing THIS geopolitics story"
  }},
  "geopolitics": {{
    "sources": [7],
    "image_query": "2-4 words naming a concrete, photographable subject central to the story (a leader, place, border, port, summit venue), e.g. Nathu La pass - not an abstract concept",
    "kicker": "max 30 characters, e.g. India x China or India | Trade",
    "headline": "max 60 characters, magazine headline for the story",
    "paragraphs": [
      "paragraph 1, 3-4 sentences, what is happening, with the real names and details from the headlines",
      "paragraph 2, 3-4 sentences, what is still unsettled and why it matters for business"
    ],
    "world_60": [
      "max 110 characters, one-line world headline with a money angle and a figure if the headline has one",
      "max 110 characters, another one",
      "max 110 characters, another one",
      "max 110 characters, another one",
      "max 110 characters, another one"
    ],
    "world_60_sources": [8, 9, 10, 11, 12]
  }}
}}

Rules:
- geopolitics.image_query names the subject used to find a real photograph for the story.
- cover.inbrief_1 sits on the cover and links to this page, so it MUST be about the SAME
  story as the geopolitics headline and paragraphs - name the same country, leader or deal,
  and reuse at least one distinctive content word from the geopolitics headline or kicker.
- Be dense: pack in concrete names, figures, dates and places from the headlines, and cut filler.
- "world_60" is a quick 4-5 item round-up of OTHER real global headlines from the list
  (oil, gold, bonds, central banks, global markets, conflicts), different from the main story.
- Tone: a smart college finance magazine - plain English, no jargon dumps, Indian angle.
- Every string must be plain text. No HTML tags, no markdown, no links.
"""

MORE_PROMPT = """You are the news editor of FINTRIX, a college finance club magazine in India.
Today is {today} (India time).

Each section below already has a lead story. Add up to 2 more FULL short stories per section.
Pick ONLY from that section's own numbered headlines (listed under it, with source and time).
For each, write a magazine headline (max 70 characters) and a 2-3 sentence paragraph
(200-420 characters): what happened, the real names, and why it matters for India.

{sections}
Lead stories to avoid (do not retell them): {avoid}
Rules:
- Use only headline numbers listed under that section; never reuse a number. If a section has
  fewer good candidates, return fewer stories (at least 1).
- Every figure must appear in the headlines; otherwise leave it out.
- Company results: say whether a profit figure is standalone or consolidated, exactly as the headline
  says. If the headline does not say, do not quote a profit figure. Never mix the two bases.
- Plain text only.

Reply with ONLY a JSON object (no markdown) in this shape:
{{
  "big_story": [{{"id": 1, "headline": "...", "text": "..."}}],
  "venture_vault": [{{"id": 2, "headline": "...", "text": "..."}}],
  "geopolitics": [{{"id": 3, "headline": "...", "text": "..."}}]
}}
"""

MORE_SECTION_TOPICS = {
    "big_story": ("india_business", "india_corporate", "tech_ai"),
    "venture_vault": ("startups", "ipo"),
    "geopolitics": ("geopolitics",),
}
MORE_SECTION_TITLES = {
    "big_story": "BIG STORY section - Indian business, economy, markets, companies",
    "venture_vault": "VENTURE VAULT section - startups, funding rounds, IPOs",
    "geopolitics": "GEOPOLITICS section - trade deals between countries, foreign policy, conflicts, sanctions, summits (NOT domestic economic data)",
}


def _more_row_problem(r, sec, allowed, seen, fact_check):
    """Why one extra story is unusable, or None. Only this story is dropped."""
    if not isinstance(r, dict) or not isinstance(r.get("id"), int) or r["id"] not in allowed.get(sec, ()):
        return "id not in its section list"
    if r["id"] in seen:
        return "repeated id"
    if not is_str(r.get("headline"), 8, 90) or not is_str(r.get("text"), 120, 520):
        return "headline/text length"
    t = r["text"].lower()
    if re.search(r"profit", t) and re.search(r"crore|lakh|billion|million", t) \
            and not re.search(r"standalone|consolidated", t):
        return "profit figure without standalone/consolidated basis"
    if fact_check:
        p = fact_check({"headline": r["headline"], "text": r["text"]})
        if p:
            return p
    return None


def clean_more_pkg(pkg, allowed, fact_check=None):
    """Keep every valid extra story and drop only the bad ones.
    Returns ({section: [rows]}, [dropped reasons])."""
    out, dropped = {}, []
    if not isinstance(pkg, dict):
        return out, ["not an object"]
    seen = set()
    for sec in ("big_story", "venture_vault", "geopolitics"):
        rows = pkg.get(sec)
        if not isinstance(rows, list):
            continue
        for r in rows[:3]:
            why = _more_row_problem(r, sec, allowed, seen, fact_check)
            if why:
                dropped.append("%s: %s" % (sec, why))
                continue
            seen.add(r["id"])
            out.setdefault(sec, []).append(r)
    return out, dropped


def check_more_pkg(allowed, fact_check=None):
    """Accept an answer when at least one story survives; bad stories are dropped later."""
    def check(pkg):
        kept, dropped = clean_more_pkg(pkg, allowed, fact_check)
        if not kept:
            return "no usable extra stories (%s)" % "; ".join(dropped[:3] or ["empty"])
        return None
    return check


def gpkg_for_more(geo):
    g = (geo or {}).get("geopolitics")
    return g if isinstance(g, dict) else {}


STOPWORDS = {"with", "from", "that", "this", "into", "over", "amid", "after", "about",
             "their", "they", "what", "will", "than", "more", "near", "nears", "talks",
             "deal", "visit", "india", "indian", "india's", "global", "world", "trade"}


def fail(msg):
    print("ERROR: " + msg, file=sys.stderr)
    print("data.json was NOT changed - the site keeps yesterday's content.", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------- HTTP helpers

def http_get(url, timeout=30, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError("GET failed for %s: %s" % (url, last))


# ---------------------------------------------------------------- market data

# ------------------------------------------------ per-series feed carry-forward
# One flaky feed must not kill the whole issue: a series whose live fetch
# fails (or looks stale) is carried from the previous issue with an explicit
# as-of label, exactly like whole market sections are carried on holidays.
# Nothing is invented - the number shown is a real close from the previous
# data.json. Only when there is no previous value at all (the very first run)
# does the caller still fail() and keep the previous issue.

_MONTH_NAMES = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN",
                "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def _prev_session_date(prev):
    """The session date the previous issue's market numbers belong to."""
    for section in ("market_watch", "data_desk"):
        sec = (prev or {}).get(section) or {}
        try:
            return datetime.strptime(str(sec.get("session_date")), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            pass
        m = re.search(r"([A-Z]{3}) ([0-9]{1,2})$", str(sec.get("close_label") or ""))
        if m and m.group(1) in _MONTH_NAMES:
            mon = _MONTH_NAMES.index(m.group(1)) + 1
            d = datetime(TODAY.year, mon, int(m.group(2))).date()
            if d > TODAY.date():  # year boundary: a carried DEC date in January
                d = datetime(TODAY.year - 1, mon, int(m.group(2))).date()
            return d
    return None


def _strip_asof(text):
    """Remove a previous carry suffix so re-carries never stack labels."""
    return re.sub(r"( [(]as of [A-Z][a-z]{2} [0-9]{1,2}[)]| · [A-Z][a-z]{2} [0-9]{1,2})$",
                  "", text or "")


def _asof_tag(d):
    return "%s %d" % (d.strftime("%b"), d.day)


def carry_mw_row(prev, group, name, err, carried):
    """The previous issue's Market Watch row for a series whose feed failed."""
    session = _prev_session_date(prev)
    if session is None:
        return None
    for row in (((prev or {}).get("market_watch") or {}).get(group) or []):
        if isinstance(row, dict) and row.get("name") == name and row.get("value"):
            out = dict(row)
            if out.get("live"):
                return None  # an intraday snapshot is never a completed close
            out.pop("live", None)
            out["session_date"] = out.get("session_date") or session.isoformat()
            out["value"] = "%s (as of %s)" % (_strip_asof(out["value"]),
                                              _asof_tag(datetime.strptime(out["session_date"], "%Y-%m-%d").date()))
            print("  carrying %s from the previous issue (feed failed: %s)" % (name, err))
            carried.append(name)
            return out
    return None


def carry_mw_lists(prev, carried):
    """The previous winners/losers when too few Nifty quotes come back."""
    mw = (prev or {}).get("market_watch") or {}
    losers, winners = mw.get("losers"), mw.get("winners")
    if (isinstance(losers, list) and len(losers) == 3
            and isinstance(winners, list) and len(winners) == 3):
        print("  carrying top winners/losers from the previous issue")
        carried.append("top winners/losers")
        return list(losers), list(winners)
    return None


def carry_desk_row(prev, key, name, price_field, err, carried):
    """The previous issue's Data Desk / Fund Watch row for a failed series."""
    try:
        session = datetime.strptime(str((prev or {}).get("data_desk", {}).get("session_date")), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        session = _prev_session_date(prev)
    if session is None:
        return None
    for row in (((prev or {}).get("data_desk") or {}).get(key) or []):
        if isinstance(row, dict) and row.get("name") == name and row.get(price_field):
            out = dict(row)
            out["session_date"] = out.get("session_date") or session.isoformat()
            out[price_field] = "%s · %s" % (_strip_asof(out[price_field]),
                                            _asof_tag(datetime.strptime(out["session_date"], "%Y-%m-%d").date()))
            print("  carrying %s (%s) from the previous issue (feed failed: %s)"
                  % (name, key, err))
            carried.append(name)
            return out
    return None


def _chart(symbol, rng, interval="1d"):
    enc = urllib.parse.quote(symbol, safe="")
    last_err = None
    for host in ("query1", "query2"):
        url = "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=%s&interval=%s" % (host, enc, rng, interval)
        try:
            return json.loads(http_get(url, tries=2).decode("utf-8"))["chart"]["result"][0]
        except Exception as e:  # noqa: BLE001 - any feed problem means try the other host
            last_err = e
    raise RuntimeError("%s: %s" % (symbol, last_err))


def in_indian_session(now=None):
    """True during the Indian equity session: 09:15-15:30 IST on a trading day."""
    now = now or datetime.now(IST)
    if not indian_trading_day(now.date())[0]:
        return False
    mins = now.hour * 60 + now.minute
    return 9 * 60 + 15 <= mins <= 15 * 60 + 30


def quote_intraday(symbol):
    """Latest traded price mid-session for a Yahoo Finance symbol.
    Returns dict(last, prev, pct, date, time) or raises RuntimeError."""
    r = _chart(symbol, "1d", interval="1m")
    meta = r.get("meta") or {}
    gmtoff = meta.get("gmtoffset") or 0
    rmp, rmt = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
    prev = meta.get("chartPreviousClose")
    if not isinstance(rmp, (int, float)) or not isinstance(rmt, int):
        raise RuntimeError("%s: no live price" % symbol)
    if not isinstance(prev, (int, float)) or prev <= 0:
        raise RuntimeError("%s: no previous close for the live price" % symbol)
    when = datetime.fromtimestamp(rmt + gmtoff, timezone.utc)
    if when.date() != datetime.now(IST).date():
        raise RuntimeError("%s: live price is not from today's session" % symbol)
    last = float(rmp)
    return {"last": last, "prev": prev, "pct": (last - prev) / prev * 100.0,
            "date": when.date(), "time": when.strftime("%I:%M %p").lstrip("0")}


def quote(symbol):
    """Last completed session for a Yahoo Finance symbol.
    Returns dict(last, prev, pct, date) or raises RuntimeError."""
    r = _chart(symbol, "15d")
    meta = r.get("meta") or {}
    gmtoff = meta.get("gmtoffset") or 0

    def local_date(t):
        return datetime.fromtimestamp(t + gmtoff, timezone.utc).date()

    ts = r.get("timestamp") or []
    closes = (((r.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
    bars = [[t, c] for t, c in zip(ts, closes)]
    # Yahoo sometimes leaves the latest daily close empty and only reports it as
    # regularMarketPrice - use that for its session day
    rmp, rmt = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
    if isinstance(rmp, (int, float)) and isinstance(rmt, int):
        if not bars or local_date(rmt) > local_date(bars[-1][0]):
            bars.append([rmt, float(rmp)])
        elif local_date(rmt) == local_date(bars[-1][0]):
            bars[-1][1] = float(rmp)
    # drop today's bar until that market has closed (pre-open or live prices
    # are not a close yet)
    reg = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    now = int(time.time())
    dropped = False
    if bars and reg.get("end") and now < reg["end"] and local_date(bars[-1][0]) >= local_date(now):
        bars = bars[:-1]
        dropped = True
    bars = [b for b in bars if isinstance(b[1], (int, float))]
    if not bars:
        raise RuntimeError("%s: no usable latest close" % symbol)
    t1, last = bars[-1]
    prev = bars[-2][1] if len(bars) >= 2 else None
    if prev is None:
        # previous day's close missing from the daily bars: ask for the 1-day
        # chart, whose chartPreviousClose is the prior session's close
        if dropped:
            # market is mid-session: fall back to the nearest earlier close
            earlier = [c for _, c in bars[:-1] if c is not None]
            if not earlier:
                raise RuntimeError("%s: previous close missing" % symbol)
            prev = earlier[-1]
            return {"last": last, "prev": prev, "pct": (last - prev) / prev * 100.0,
                    "date": local_date(t1)}
        r1 = _chart(symbol, "1d")
        m1 = r1.get("meta") or {}
        if m1.get("regularMarketTime") and local_date(m1["regularMarketTime"]) == local_date(t1):
            prev = m1.get("chartPreviousClose")
        if not isinstance(prev, (int, float)) or prev <= 0:
            raise RuntimeError("%s: previous close missing" % symbol)
    return {"last": last, "prev": prev, "pct": (last - prev) / prev * 100.0, "date": local_date(t1)}


def arrow(pct):
    return "\u25b2" if pct >= 0 else "\u25bc"


def dir_of(pct):
    return "up" if pct >= 0 else "down"


def fmt_level(q):
    return "%s %s %.2f%%" % ("{:,.2f}".format(q["last"]), arrow(q["pct"]), abs(q["pct"]))


def fmt_yield(g):
    bp = (g["last"] - g["prev"]) * 100.0 if g.get("prev") else 0.0
    return "%.2f%% %s %.1f bp" % (g["last"], arrow(bp), abs(bp))


def market_data(prev=None):
    """Everything numeric on the Market Watch page, computed from real quotes.

    A series whose feed fails is carried from the previous issue with an
    explicit as-of label instead of failing the whole run; only having neither
    live data nor a previous issue to carry from still fails."""
    indices = {
        "indian": [("Sensex", "^BSESN"), ("Nifty 50", "^NSEI"), ("Nifty Bank", "^NSEBANK")],
        "asian": [("Nikkei 225", "^N225"), ("Hang Seng", "^HSI"), ("Shanghai Comp.", "000001.SS")],
        "european": [("FTSE 100", "^FTSE"), ("DAX", "^GDAXI"), ("CAC 40", "^FCHI")],
        "us": [("S&P 500", "^GSPC"), ("Nasdaq", "^IXIC"), ("Dow Jones", "^DJI")],
    }
    mw = {}
    q = {}
    carried = []
    intraday = in_indian_session()
    live_at = None
    for group, rows in indices.items():
        out = []
        for name, sym in rows:
            if group == "indian" and intraday:
                try:
                    q[sym] = quote_intraday(sym)
                    live_at = q[sym]["time"]
                    out.append({"name": name, "value": fmt_level(q[sym]),
                                "dir": dir_of(q[sym]["pct"]), "live": True})
                    continue
                except RuntimeError as e:
                    print("  live quote failed for %s (%s) - using last close" % (name, e))
            try:
                q[sym] = quote(sym)
            except RuntimeError as e:
                row = carry_mw_row(prev, group, name, e, carried)
                if row is None:
                    fail("market feed: %s (and no previous issue to carry it from)" % e)
                out.append(row)
                continue
            out.append({"name": name, "value": fmt_level(q[sym]), "dir": dir_of(q[sym]["pct"]),
                        "session_date": q[sym]["date"].isoformat()})
        mw[group] = out

    # Global snapshot: dollar index, oil, gold. Each series carries on its own
    # failure - a single dead symbol (e.g. DX-Y.NYB) must not kill the issue.
    global_specs = [
        ("Dollar Index", "DX-Y.NYB",
         lambda g: "%.2f %s %.2f%%" % (g["last"], arrow(g["pct"]), abs(g["pct"]))),
        ("Brent Crude", "BZ=F", lambda g: "$%.2f/bbl" % g["last"]),
        ("Gold", "GC=F", lambda g: "${:,.0f}/oz".format(g["last"])),
        # ^TNX is a yield level in percent, not a price: show it as a yield
        # with the change in basis points.
        ("US 10Y Yield", "^TNX", fmt_yield),
    ]
    gq = {}
    grow = []
    for name, sym, fmt in global_specs:
        try:
            gq[sym] = quote(sym)
        except RuntimeError as e:
            row = carry_mw_row(prev, "global", name, e, carried)
            if row is None:
                fail("market feed: %s (and no previous issue to carry it from)" % e)
            grow.append(row)
            continue
        grow.append({"name": name, "value": fmt(gq[sym]), "dir": dir_of(gq[sym]["pct"]),
                     "session_date": gq[sym]["date"].isoformat()})
    mw["global"] = grow

    # freshness: the Indian close must be from the last few days, or the feed is stale
    if "^BSESN" in q:
        india_date = q["^BSESN"]["date"]
        if (TODAY.date() - india_date).days > 5:
            fail("market feed looks stale (last Sensex close %s)" % india_date)
    else:
        india_date = _prev_session_date(prev)
        if india_date is None:
            fail("market feed: Sensex is down and no previous session dates the page")
        print("  Sensex carried - dating the page by the previous session %s" % india_date)

    # When the indices are live, stocks/sector moves stay keyed to the last
    # completed session (their quotes are closes); one extra close lookup dates them.
    stock_date = india_date
    if live_at:
        try:
            stock_date = quote("^BSESN")["date"]
        except RuntimeError:
            stock_date = india_date

    # Nifty 50 gainers / losers
    moves = []
    for sym, name in NIFTY50.items():
        try:
            s = quote(sym + ".NS")
            if s["date"] == stock_date:
                moves.append((s["pct"], name))
        except RuntimeError as e:
            print("  skipping %s: %s" % (sym, e))
    if len(moves) >= 40:
        moves.sort()
        mw["losers"] = [n for _, n in moves[:3]]
        mw["winners"] = [n for _, n in moves[::-1][:3]]
    else:
        carried_lists = carry_mw_lists(prev, carried)
        if carried_lists is None:
            fail("only %d of 50 Nifty stocks returned data - not enough for gainers/losers"
                 % len(moves))
        mw["losers"], mw["winners"] = carried_lists

    # sector leaders / laggards for the snapshot strip
    secs = []
    for sym, label in SECTORS.items():
        try:
            s = quote(sym)
            if s["date"] == stock_date:
                secs.append((s["pct"], label))
        except RuntimeError as e:
            print("  skipping sector %s: %s" % (sym, e))
    nifty = q.get("^NSEI")
    if nifty is not None and len(secs) >= 4:
        secs.sort()
        up = [l for p, l in secs[::-1][:2] if p > 0]
        down = [l for p, l in secs[:2] if p < 0]
        parts = []
        if up:
            parts.append(" and ".join(up) + " led")
        if down:
            parts.append(" and ".join(down) + " lagged")
        strip = "; ".join(parts) or "Sectors moved in a narrow range"
        strip += " as the Nifty %s %.2f%%" % ("rose" if nifty["pct"] >= 0 else "fell",
                                              abs(nifty["pct"]))
    elif nifty is not None:
        when = "today's session so far" if live_at else "the last session"
        strip = "The Nifty %s %.2f%% in %s" % ("rose" if nifty["pct"] >= 0
                                               else "fell", abs(nifty["pct"]), when)
    else:
        strip = ((prev or {}).get("market_watch") or {}).get("snapshot_strip")
        if not strip:
            fail("sector feeds are down and no previous snapshot strip to carry")
        carried.append("snapshot strip")
        print("  carrying the snapshot strip from the previous issue")
    mw["snapshot_strip"] = strip[:130]

    mw["date_label"] = india_date.strftime("%b %Y").upper()
    if live_at:
        mw["close_label"] = "LIVE AS OF %s IST" % live_at
        mw["live"] = True
    else:
        mw["close_label"] = "CLOSE OF %s %d" % (india_date.strftime("%b").upper(), india_date.day)
    mw["session_date"] = india_date.isoformat()

    summary_lines = ["Session date: %s" % india_date.isoformat()]
    if live_at:
        summary_lines.append(
            "NOTE: the Indian index values are LIVE intraday prices as of %s IST - "
            "current-session moves versus the previous close, not closing values. "
            "Stories must agree with these live moves and must describe them as moves "
            "in today's session so far - never 'in the last session' or as closes." % live_at)
    if carried:
        summary_lines.append(
            "NOTE: these series are carried from the previous issue because their live "
            "feeds failed today: %s. Present them as last available closes (as labelled "
            "on the page), never as fresh moves." % ", ".join(carried))
    for group in ("indian", "asian", "european", "us", "global"):
        for row in mw[group]:
            summary_lines.append("%s: %s (%s)" % (row["name"], row["value"], row["dir"]))
    if "BZ=F" in gq and "GC=F" in gq:
        summary_lines.append("Brent change: %s %.2f%%; Gold change: %s %.2f%%"
                             % (arrow(gq["BZ=F"]["pct"]), abs(gq["BZ=F"]["pct"]),
                                arrow(gq["GC=F"]["pct"]), abs(gq["GC=F"]["pct"])))
    summary_lines.append("Top Nifty gainers: " + ", ".join(mw["winners"]))
    summary_lines.append("Top Nifty losers: " + ", ".join(mw["losers"]))
    summary_lines.append("Sectors: " + mw["snapshot_strip"])
    return mw, chr(10).join(summary_lines)


# ---------------------------------------------------------------- data desk

def closes_series(symbol, rng="3mo"):
    """Recent daily closes [(date, close)] oldest -> newest for a Yahoo symbol.
    Same session rules as quote(): an incomplete current session is dropped.
    Raises RuntimeError on any feed problem."""
    r = _chart(symbol, rng)
    meta = r.get("meta") or {}
    gmtoff = meta.get("gmtoffset") or 0

    def local_date(t):
        return datetime.fromtimestamp(t + gmtoff, timezone.utc).date()

    ts = r.get("timestamp") or []
    closes = (((r.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
    bars = [[t, c] for t, c in zip(ts, closes) if c is not None]
    rmp, rmt = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
    if isinstance(rmp, (int, float)) and isinstance(rmt, int):
        if not bars or local_date(rmt) > local_date(bars[-1][0]):
            bars.append([rmt, float(rmp)])
        elif local_date(rmt) == local_date(bars[-1][0]):
            bars[-1][1] = float(rmp)
    reg = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    now = int(time.time())
    if bars and reg.get("end") and now < reg["end"] and local_date(bars[-1][0]) >= local_date(now):
        bars = bars[:-1]
    if len(bars) < 22:
        raise RuntimeError("%s: not enough history (%d bars)" % (symbol, len(bars)))
    return [(local_date(t), float(c)) for t, c in bars]


def _pct(now, then):
    if not then:
        raise RuntimeError("cannot compute a return from a zero base")
    return (now - then) / then * 100.0


def _ret_txt(pct):
    return "%s %.2f%%" % (arrow(pct), abs(pct))


def sparkline_svg(values, width=120, height=30):
    """Inline SVG sparkline for a price series (oldest -> newest), coloured by
    the direction over the window. Built here so the page needs no chart library."""
    vals = [v for v in values if v is not None]
    if len(vals) < 5:
        raise RuntimeError("sparkline needs at least 5 points")
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or (abs(hi) or 1.0)
    pad = 3.0
    pts = []
    for i, v in enumerate(vals):
        x = i * width / (len(vals) - 1)
        y = height - pad - (v - lo) / span * (height - 2 * pad)
        pts.append("%.1f,%.1f" % (x, y))
    color = "#4c7a2e" if vals[-1] >= vals[0] else "#c1541f"
    ex, ey = pts[-1].split(",")
    return ('<svg viewBox="0 0 %d %d" xmlns="http://www.w3.org/2000/svg" preserveAspectRatio="none">'
            '<polyline points="%s" fill="none" stroke="%s" stroke-width="2" '
            'stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>'
            '<circle cx="%s" cy="%s" r="2.4" fill="%s"/></svg>'
            % (width, height, " ".join(pts), color, ex, ey, color))


def cap_chart_svg(caps):
    """Grouped bar chart comparing 1D / 1W / 1M returns of the large, mid and
    small cap indices. Pure inline SVG, computed here from the same numbers
    shown in the table."""
    W, H = 360, 200
    base_y = 100.0
    max_h = 62.0
    vals = [c[k] for c in caps for k in ("day", "week", "month")]
    max_abs = max([abs(v) for v in vals] + [0.4])  # keep flat days readable
    scale = max_h / max_abs
    bar_w, gap = 22, 6
    group_w = 3 * bar_w + 2 * gap
    margin_x = 20
    stride = (W - 2 * margin_x) / len(caps)
    pcolors = [("#4a2e1a", "day"), ("#c1541f", "week"), ("#d9a05b", "month")]
    parts = ['<svg viewBox="0 0 %d %d" xmlns="http://www.w3.org/2000/svg">' % (W, H)]
    parts.append('<line x1="8" y1="%.1f" x2="%d" y2="%.1f" stroke="#4a2e1a" stroke-width="1.2"/>'
                 % (base_y, W - 8, base_y))
    for gi, c in enumerate(caps):
        gx = margin_x + gi * stride + (stride - group_w) / 2
        for bi, (color, key) in enumerate(pcolors):
            v = c[key]
            h = max(abs(v) * scale, 0.8)
            x = gx + bi * (bar_w + gap)
            y = base_y - h if v >= 0 else base_y
            parts.append('<rect x="%.1f" y="%.1f" width="%d" height="%.1f" fill="%s" rx="1.5"/>'
                         % (x, y, bar_w, h, color))
            ly = y - 5 if v >= 0 else y + h + 12
            parts.append('<text x="%.1f" y="%.1f" font-family="Oswald, sans-serif" font-size="10" '
                         'fill="#4a2e1a" text-anchor="middle">%s%.1f</text>'
                         % (x + bar_w / 2, ly, "+" if v >= 0 else "-", abs(v)))
        parts.append('<text x="%.1f" y="%d" font-family="Oswald, sans-serif" font-size="11" '
                     'letter-spacing="1" fill="#4a2e1a" text-anchor="middle">%s</text>'
                     % (gx + group_w / 2, H - 12, c["tag"].upper().replace(" CAP", "")))
    parts.append('</svg>')
    return "".join(parts)


def mf_navs(code):
    """Recent NAV history [(date, nav)] newest-first for one mutual fund scheme,
    from api.mfapi.in (free AMFI NAV mirror, no key)."""
    body = json.loads(http_get("https://api.mfapi.in/mf/%d" % code, timeout=60, tries=3).decode("utf-8"))
    rows = body.get("data") or []
    out = []
    for r in rows[:45]:
        try:
            d = datetime.strptime(str(r.get("date", "")), "%d-%m-%Y").date()
            nav = float(r.get("nav"))
        except (TypeError, ValueError):
            continue
        out.append((d, nav))
    out.sort(key=lambda x: x[0], reverse=True)
    if len(out) < 6:
        raise RuntimeError("mfapi scheme %s: too little NAV history (%d rows)" % (code, len(out)))
    return out


def data_desk(prev=None):
    """All numbers for the Data Desk and Fund Watch pages: commodities,
    REITs/InvITs, the large/mid/small-cap race and mutual fund NAVs.
    Computed from live feeds only. A series whose feed fails (or looks stale)
    is carried from the previous issue with an explicit as-of label on its
    price - the run only fails when there is no previous value to carry."""
    desk = {}
    carried = []

    def fresh(series, sym):
        if (TODAY.date() - series[-1][0]).days > 5:
            raise RuntimeError("%s: feed looks stale (last close %s)"
                               % (sym, series[-1][0]))

    commodities = []
    for name, sym, unit, fmt in COMMODITIES:
        try:
            s = closes_series(sym)
            fresh(s, sym)
        except RuntimeError as e:
            row = carry_desk_row(prev, "commodities", name, "price", e, carried)
            if row is None:
                fail("data desk feed: %s (and no previous issue to carry it from)" % e)
            commodities.append(row)
            continue
        last = s[-1][1]
        day_pct = _pct(last, s[-2][1])
        week_pct = _pct(last, s[-6][1])
        commodities.append({"name": name, "unit": unit, "price": fmt.format(last),
                            "day": _ret_txt(day_pct), "week": _ret_txt(week_pct),
                            "dir": dir_of(day_pct), "dir_week": dir_of(week_pct),
                            "spark": sparkline_svg([c for _, c in s[-30:]]),
                            "session_date": s[-1][0].isoformat()})
    desk["commodities"] = commodities

    alts = []
    for name, sym in ALTERNATIVES:
        try:
            s = closes_series(sym)
            fresh(s, sym)
        except RuntimeError as e:
            row = carry_desk_row(prev, "alternatives", name, "price", e, carried)
            if row is None:
                fail("data desk feed: %s (and no previous issue to carry it from)" % e)
            alts.append(row)
            continue
        last = s[-1][1]
        day_pct = _pct(last, s[-2][1])
        week_pct = _pct(last, s[-6][1])
        alts.append({"name": name, "price": "₹{:,.2f}".format(last),
                     "day": _ret_txt(day_pct), "week": _ret_txt(week_pct),
                     "dir": dir_of(day_pct), "dir_week": dir_of(week_pct),
                     "session_date": s[-1][0].isoformat()})
    desk["alternatives"] = alts

    caps = []
    nifty_date = None
    for name, tag, sym in CAP_INDICES:
        try:
            s = closes_series(sym)
            fresh(s, sym)
        except RuntimeError as e:
            row = carry_desk_row(prev, "caps", name, "level", e, carried)
            if row is None:
                fail("data desk feed: %s (and no previous issue to carry it from)" % e)
            caps.append(row)
            continue
        if sym == "^NSEI":
            nifty_date = s[-1][0]
        closes = [c for _, c in s]
        last = closes[-1]
        day_pct = _pct(last, closes[-2])
        week_pct = _pct(last, closes[-6])
        month_pct = _pct(last, closes[-22])
        caps.append({"name": name, "tag": tag, "level": "{:,.2f}".format(last),
                     "day": round(day_pct, 2), "week": round(week_pct, 2),
                     "month": round(month_pct, 2),
                     "day_txt": _ret_txt(day_pct), "week_txt": _ret_txt(week_pct),
                     "month_txt": _ret_txt(month_pct),
                     "dir": dir_of(day_pct), "dir_week": dir_of(week_pct),
                     "dir_month": dir_of(month_pct), "session_date": s[-1][0].isoformat()})
    desk["caps"] = caps
    desk["caps_chart"] = cap_chart_svg(caps)

    funds = []
    nav_dates = []
    for name, cat, code in MF_SCHEMES:
        time.sleep(1.5)  # be polite to the free NAV mirror
        try:
            navs = mf_navs(code)
        except RuntimeError as e:
            row = carry_desk_row(prev, "funds", name, "nav", e, carried)
            if row is None:
                fail("mutual fund feed: %s (and no previous issue to carry it from)" % e)
            funds.append(row)
            continue
        nav_dates.append(navs[0][0])
        day_pct = _pct(navs[0][1], navs[1][1])
        week_pct = _pct(navs[0][1], navs[5][1])
        funds.append({"name": name, "cat": cat, "nav": "₹{:,.2f}".format(navs[0][1]),
                      "day": _ret_txt(day_pct), "week": _ret_txt(week_pct),
                      "dir": dir_of(day_pct), "dir_week": dir_of(week_pct),
                      "session_date": navs[0][0].isoformat()})
    if nav_dates:
        latest_nav = min(nav_dates)
        if (TODAY.date() - latest_nav).days > 10:
            fail("mutual fund NAVs look stale (latest %s)" % latest_nav.isoformat())
        nav_label = "NAVS AS OF %s %d" % (latest_nav.strftime("%b").upper(),
                                          latest_nav.day)
    else:
        nav_label = ((prev or {}).get("data_desk") or {}).get("nav_label")
        if not nav_label:
            fail("mutual fund feeds are down and no previous NAV label to carry")
        carried.append("fund NAVs")
    desk["funds"] = funds
    cd = nifty_date or _prev_session_date(prev) or TODAY.date()
    desk["date_label"] = cd.strftime("%b %Y").upper()
    desk["close_label"] = "CLOSE OF %s %d" % (cd.strftime("%b").upper(), cd.day)
    desk["session_date"] = cd.isoformat()
    desk["nav_label"] = nav_label
    return desk


# ---------------------------------------------------------------- news headlines

def headlines():
    """Recent real headlines from Google News RSS, de-duplicated and numbered."""
    items, seen = [], set()
    cutoff = NOW_UTC - timedelta(hours=48)
    failures = 0
    for topic, q in NEWS_QUERIES.items():
        url = ("https://news.google.com/rss/search?q=%s&hl=en-IN&gl=IN&ceid=IN:en"
               % urllib.parse.quote(q))
        try:
            root = ET.fromstring(http_get(url))
        except (RuntimeError, ET.ParseError) as e:
            print("  news feed '%s' failed: %s" % (topic, e))
            failures += 1
            continue
        for it in list(root.iter("item"))[:12]:
            title = (it.findtext("title") or "").strip()
            source = (it.findtext("source") or "").strip()
            try:
                pub = parsedate_to_datetime(it.findtext("pubDate") or "")
            except (TypeError, ValueError):
                continue
            if pub.tzinfo is None:
                pub = pub.replace(tzinfo=timezone.utc)
            if not title or pub < cutoff:
                continue
            if source and title.endswith(" - " + source):
                title = title[: -len(" - " + source)]
            link = (it.findtext("link") or "").strip()
            key = re.sub(r"\W+", " ", title.lower()).strip()[:80]
            if key in seen:
                continue
            seen.add(key)
            items.append({"topic": topic, "title": title, "source": source,
                          "link": link,
                          "published": pub.astimezone(IST).strftime("%d %b %H:%M IST")})
    if failures > 2 or len(items) < 15:
        fail("news feed returned too little (%d headlines, %d feeds failed)" % (len(items), failures))
    for i, it in enumerate(items, 1):
        it["id"] = i
    return items


def recent_leads_note(limit=3):
    """What the last few issues led with, so today's leads rotate to fresh themes.

    The editor prompts get this as a do-not-repeat list: the same theme (e.g. a
    trade negotiation) should not lead day after day unless today's headlines
    carry a genuinely new major development in it."""
    leads = []
    for path in sorted(glob.glob("archive/????-??-??.json"))[-limit:]:
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        day = os.path.basename(path)[:10]
        bits = []
        for key, label in (("big_story", "Big Story"), ("geopolitics", "Geopolitics")):
            obj = d.get(key) or {}
            if isinstance(obj, dict) and obj.get("headline"):
                bits.append("%s: %s" % (label, obj["headline"]))
        db = d.get("daily_brief") or {}
        if isinstance(db, dict):
            for sk in ("story_1", "story_2", "story_3"):
                obj = db.get(sk) or {}
                if isinstance(obj, dict) and obj.get("headline"):
                    bits.append("Daily Brief %s: %s" % (sk[-1], obj["headline"]))
        if bits:
            leads.append("- %s: %s" % (day, " | ".join(bits)))
    if not leads:
        return ""
    return ("Recent issues already led with these stories. Do NOT lead with the same theme or "
            "storyline again today unless today's headlines carry a genuinely NEW major "
            "development in it:\n" + "\n".join(leads) + "\n\n")


def recent_headlines(limit=3):
    """Every lead-type headline (big story, geopolitics, daily brief 1-3) from the last
    few archived issues, for the Daily Brief repeat check."""
    out = []
    for path in sorted(glob.glob("archive/????-??-??.json"))[-limit:]:
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        for key in ("big_story", "geopolitics"):
            obj = d.get(key) or {}
            if isinstance(obj, dict) and isinstance(obj.get("headline"), str):
                out.append(obj["headline"])
        db = d.get("daily_brief") or {}
        if isinstance(db, dict):
            for sk in ("story_1", "story_2", "story_3"):
                obj = db.get(sk) or {}
                if isinstance(obj, dict) and isinstance(obj.get("headline"), str):
                    out.append(obj["headline"])
    return out


THEME_GENERIC = {"the", "and", "for", "with", "from", "after", "amid", "over", "into", "near",
                 "nears", "set", "gets", "new", "says", "may", "could", "will", "its", "as",
                 "india", "indian", "inr", "crore", "rises", "falls", "surges", "slides"}
THEME_SYNONYMS = {"fta": "free trade pact", "agreement": "pact", "deal": "pact",
                  "accord": "pact", "treaty": "pact", "signing": "pact", "signed": "pact"}


def theme_words(text):
    """Distinctive words of a headline, with deal/agreement/FTA wording normalised so
    'India-EU FTA' and 'India-EU Free Trade Pact' count as the same storyline."""
    words = set()
    for w in re.split(r"[^a-z0-9&]+", (text or "").lower().replace("\u2019s", "")):
        w = THEME_SYNONYMS.get(w, w)
        for part in w.split():
            if len(part) >= 2 and part not in THEME_GENERIC:
                words.add(part)
    return words


def repeats_recent(headline, recent, min_shared=2):
    """The earlier headline this one repeats (shares >= min_shared theme words), or None."""
    mine = theme_words(headline)
    for old in recent:
        if len(mine & theme_words(old)) >= min_shared:
            return old
    return None


def check_brief_fresh(recent, max_rejects=2):
    """Daily Brief story_1 (the lead brief, linked from the cover) must not repeat a
    story or theme from the last issues. Rejects an answer at most max_rejects times
    per run, so an overloaded model can never turn this into a failed issue."""
    state = {"rejects": 0}

    def check(pkg):
        if not recent or state["rejects"] >= max_rejects or not isinstance(pkg, dict):
            return None
        s1 = ((pkg.get("daily_brief") or {}).get("story_1") or {})
        old = repeats_recent(s1.get("headline", "") if isinstance(s1, dict) else "", recent)
        if old:
            state["rejects"] += 1
            return "daily_brief.story_1 repeats a recent storyline (%r); pick a different story" % old
        return None
    return check


def headline_block(items):
    lines = ["[%d] %s (%s, %s)" % (it["id"], it["title"], it["source"] or "unknown", it["published"])
             for it in items]
    return HEADLINE_BLOCK_NOTE.format(headlines="\n".join(lines))


# ---------------------------------------------------------------- Gemini

# The free tier answers a burst of load with the same 503/429 for minutes at a
# time, so repeated attempts are spaced out (exponential, capped) and jittered -
# two runs retrying the same outage never land on the same moment. A rejected
# answer is retried with the rejection fed back to the model, never by
# re-sending the identical prompt. The checks themselves are never relaxed:
# they still decide what gets published.
RETRY_BASE_SECONDS = 4.0
RETRY_MAX_SECONDS = 60.0
TRIES_PER_MODEL = 3

# One generateContent call can sit in a free-tier queue for minutes before it
# answers: a trivial prompt has taken 23-75s, so a real story prompt needs far
# more than the old 180s. The whole writing stage is capped instead, so the
# morning run still lands well before the 09:17 IST backstop even when every
# attempt is slow. Worst case: the budget plus one last call in flight.
CALL_TIMEOUT_SECONDS = 240
GEMINI_BUDGET_SECONDS = 720
MIN_ATTEMPT_SECONDS = 45   # no point starting a call with less than this left
_BUDGET = {"start": None}


def start_writing_budget():
    """Start the wall-clock budget for everything the writing stage may spend."""
    _BUDGET["start"] = time.monotonic()


def writing_budget_left():
    """Seconds left in the writing stage's budget (starts the clock on first use)."""
    if _BUDGET["start"] is None:
        start_writing_budget()
    return GEMINI_BUDGET_SECONDS - (time.monotonic() - _BUDGET["start"])

CORRECTION_TEMPLATE = (
    "\n\nCORRECTION - the answer you just gave was rejected by the data check "
    "that runs on every answer: {problem}\n"
    "Answer the whole request again from the top, as JSON only. Every number, "
    "price, percentage and date you state must appear in the headlines or the "
    "verified market summary supplied above, copied exactly as written there. "
    "If a number is not in that material, write it in words instead of "
    "inventing, rounding or estimating it. Keep the required structure and "
    "every required field."
)


def backoff_delay(attempt, retry_after=None):
    """Seconds to wait before the next attempt: exponential, capped, jittered.

    A Retry-After from the server wins (still capped), because that is the wait
    the API itself asked for. Otherwise the delay doubles per attempt and is
    drawn from the top half of that window, so retries spread out instead of
    hammering in lockstep but never fire instantly."""
    wait = 0.0
    if retry_after:
        try:
            wait = float(retry_after)
        except (TypeError, ValueError):
            wait = 0.0
    if wait > 0:
        return min(wait, RETRY_MAX_SECONDS)
    ceiling = min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * (2 ** max(0, attempt - 1)))
    return random.uniform(ceiling / 2.0, ceiling)


class AnswerRejected(ValueError):
    """The answer arrived but our own check refused it (not an API failure)."""


def call_gemini(api_key, model, prompt, timeout=CALL_TIMEOUT_SECONDS):
    """One generateContent call (no Search grounding - not free on Gemini 3.x).
    Returns parsed JSON dict or raises."""
    url = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % model
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        # No temperature (or any sampling parameter): the newest Gemini models
        # reject them with 400 INVALID_ARGUMENT. The checks in generate(), not
        # the sampler, are what keep the figures honest.
        "generationConfig": {"response_mime_type": "application/json"},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    candidates = body.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini returned no candidates: %s" % json.dumps(body)[:400])
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts).strip()
    if not text:
        raise RuntimeError("Gemini returned empty text (finish reason: %s)"
                           % candidates[0].get("finishReason"))
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    return json.loads(text)


def generate(api_key, prompt, label, check=None, share=1.0):
    """Run one prompt through the model fallbacks (TRIES_PER_MODEL tries per model).

    API failures (503/429) are retried after backoff_delay(). An answer our check
    rejects is retried with the reason fed back to the model, so the next attempt
    fixes the figure instead of repeating it. A call that times out moves to the
    next model instead of re-queuing on the same one: a queue that long means the
    model is busy, and another model is often free. `share` is the fraction of the
    remaining budget this prompt may spend, so one hung prompt cannot starve the
    rest of the issue. Returns parsed JSON dict, or None if every try failed."""
    call_start = time.monotonic()
    call_cap = max(MIN_ATTEMPT_SECONDS, writing_budget_left() * share)
    last_err = None
    correction = ""
    retries = 0  # counts every retry in this call, across models: one outage
                 # that hits every model must still space its attempts out
    out_of_time = False

    def call_left():
        """Seconds this prompt may still spend, inside the run's own budget."""
        return min(writing_budget_left(), call_cap - (time.monotonic() - call_start))

    def wait_or_stop(delay):
        """Sleep before the next attempt unless that would overrun the budget."""
        if delay > call_left() - MIN_ATTEMPT_SECONDS:
            return False
        print("  waiting %.1fs before the next attempt" % delay)
        time.sleep(delay)
        return True

    for model in MODELS:
        if out_of_time:
            break
        for attempt in range(1, TRIES_PER_MODEL + 1):
            left = call_left()
            if left < MIN_ATTEMPT_SECONDS:
                print("  writing budget spent (%.0fs left) - %s stops here" % (left, label))
                out_of_time = True
                break
            try:
                print("Trying %s with model %s (try %d, %.0fs of budget left)..."
                      % (label, model, attempt, left))
                result = call_gemini(api_key, model, prompt + correction,
                                     timeout=min(CALL_TIMEOUT_SECONDS, int(left / 2)))
                problem = check(result) if check else None
                if problem:
                    raise AnswerRejected(problem)
                return result
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")[:300]
                last_err = "HTTP %s from %s: %s" % (e.code, model, detail)
                print("  " + last_err)
                if e.code in (401, 403):
                    print("  Gemini rejected the API key - the writing pipeline is "
                          "unavailable, so this run publishes a lite issue.")
                    return None
                if e.code in (400, 404):
                    break  # this model will not answer this key/request - next model
                if attempt == TRIES_PER_MODEL:
                    break
                retry_after = e.headers.get("Retry-After") if e.headers else None
                retries += 1
                delay = backoff_delay(retries, retry_after)
                if not wait_or_stop(delay):
                    out_of_time = True
                    break
            except AnswerRejected as e:
                last_err = "%s rejected the answer: %s" % (model, e)
                print("  " + last_err)
                correction = CORRECTION_TEMPLATE.format(problem=str(e)[:400])
                if attempt == TRIES_PER_MODEL:
                    break
                retries += 1
                delay = backoff_delay(retries)
                if not wait_or_stop(delay):
                    out_of_time = True
                    break
            except json.JSONDecodeError as e:
                last_err = "%s returned invalid JSON: %s" % (model, e)
                print("  " + last_err)
                correction = ("\n\nCORRECTION - your previous reply was not valid JSON "
                              "(%s). Reply with one JSON object only: no prose, no code "
                              "fences, no commentary." % str(e)[:200])
                if attempt == TRIES_PER_MODEL:
                    break
                retries += 1
                delay = backoff_delay(retries)
                if not wait_or_stop(delay):
                    out_of_time = True
                    break
            except ValueError as e:
                # a check raised instead of returning a message: treat as rejected
                last_err = "%s rejected the answer: %s" % (model, e)
                print("  " + last_err)
                correction = CORRECTION_TEMPLATE.format(problem=str(e)[:400])
                if attempt == TRIES_PER_MODEL:
                    break
                retries += 1
                delay = backoff_delay(retries)
                if not wait_or_stop(delay):
                    out_of_time = True
                    break
            except TimeoutError as e:
                last_err = "%s timed out: %s" % (model, e)
                print("  " + last_err)
                break  # a queue that long is this model being busy - try the next one
            except (RuntimeError, urllib.error.URLError) as e:
                last_err = "%s: %s" % (model, e)
                print("  " + last_err)
                if attempt == TRIES_PER_MODEL:
                    break
                retries += 1
                delay = backoff_delay(retries)
                if not wait_or_stop(delay):
                    out_of_time = True
                    break
    print("All Gemini attempts for %s failed. Last error: %s" % (label, last_err))
    return None


# ---------------------------------------------------------------- story images
# A daily photo per lead story. Primary source: the English Wikipedia lead image
# for the story's subject (stable hotlinks on Wikimedia's CDN, free licences).
# Fallback: a Wikimedia Commons search. Every URL is HEAD-checked before it is
# written - a story without a verified image simply gets none, and the page
# hides the slot. If NO image verifies at all, the run fails like any other
# failure and data.json keeps yesterday.

WIKI_UA = {"User-Agent": "FINTRIX-daily/1.0 (https://fintrix-finance.github.io/; mahleenkw@gmail.com)"}
WIKI_REST = "https://en.wikipedia.org/api/rest_v1/page/summary/"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
WIKI_IMG_HOSTS = ("https://upload.wikimedia.org/", "https://thumb.wikimedia.org/")
BITMAP = re.compile(r"\.(jpe?g|png|webp)$", re.I)
TOPIC_IMG_QUERY = {
    "india_business": "Reserve Bank of India",
    "india_corporate": "Mumbai",
    "startups": "Bengaluru",
    "ipo": "Bombay Stock Exchange",
    "geopolitics": "New Delhi",
    "global": "New York Stock Exchange",
}


def _wiki_summary_image(title):
    """Lead image candidates from the English Wikipedia article for a subject."""
    url = WIKI_REST + urllib.parse.quote(title.strip().replace(" ", "_"))
    try:
        req = urllib.request.Request(url, headers=WIKI_UA)
        with urllib.request.urlopen(req, timeout=20) as r:
            body = json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001 - images are decorative
        print("  wikipedia lookup failed for %r: %s" % (title, e))
        return []
    if body.get("type") != "standard":
        return []
    page_title = body.get("title") or title
    out = []
    oi = body.get("originalimage") or {}
    osrc = (oi.get("source") or "").split("?")[0]
    if osrc.startswith(WIKI_IMG_HOSTS) and BITMAP.search(osrc) and (oi.get("width") or 0) >= 500:
        out.append({"url": osrc, "alt": page_title,
                    "landscape": (oi.get("width") or 0) > (oi.get("height") or 0)})
    th = body.get("thumbnail") or {}
    tsrc = (th.get("source") or "").split("?")[0]
    if tsrc.startswith(WIKI_IMG_HOSTS) and (th.get("width") or 0) >= 300:
        out.append({"url": tsrc, "alt": page_title,
                    "landscape": (th.get("width") or 0) > (th.get("height") or 0)})
    return out


def _commons_search(query):
    """Candidate thumbnail URLs from a Wikimedia Commons search."""
    params = {
        "action": "query", "format": "json",
        "generator": "search", "gsrsearch": query + " filetype:bitmap",
        "gsrnamespace": "6", "gsrlimit": "10",
        "prop": "imageinfo", "iiprop": "url|size", "iiurlwidth": "800",
    }
    url = COMMONS_API + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=WIKI_UA)
    with urllib.request.urlopen(req, timeout=25) as r:
        body = json.loads(r.read().decode("utf-8"))
    pages = ((body.get("query") or {}).get("pages") or {})
    out = []
    for p in sorted(pages.values(), key=lambda x: x.get("index", 99)):
        info = (p.get("imageinfo") or [{}])[0]
        thumb, w, h = info.get("thumburl"), info.get("width") or 0, info.get("height") or 0
        if not thumb or w < 600 or not thumb.startswith(WIKI_IMG_HOSTS):
            continue
        title = (p.get("title") or "").replace("File:", "").rsplit(".", 1)[0].replace("_", " ")
        out.append({"url": thumb, "alt": title.strip()[:150], "landscape": w > h})
    return out


def _url_is_image(url):
    try:
        req = urllib.request.Request(url, headers=WIKI_UA, method="HEAD")
        with urllib.request.urlopen(req, timeout=15) as r:
            ctype = (r.headers.get("Content-Type") or "").lower()
            size = int(r.headers.get("Content-Length") or 0)
            return r.status == 200 and ctype.startswith("image/") and size < 4 * 1024 * 1024
    except Exception:
        return False


def story_image(image_query, fallback_query, used):
    """Best-effort daily photo for one story. Returns {"url","alt"} or None.
    Decorative only - a failure here must never kill the run."""
    queries = []
    if isinstance(image_query, str) and image_query.strip():
        q = image_query.strip()
        queries.append(q)
        words = q.split()
        if len(words) > 2:
            queries.append(" ".join(words[:2]))
    if fallback_query:
        queries.append(fallback_query)
    def take(cands):
        for c in cands:
            if c["url"] in used:
                continue
            if _url_is_image(c["url"]):
                used.add(c["url"])
                return {"url": c["url"], "alt": c["alt"][:150]}
        return None

    # pass 1: Wikipedia lead images - most relevant to the subject
    for q in queries:
        hit = take(_wiki_summary_image(q))
        if hit:
            return hit
        time.sleep(0.5)  # be polite to the wikis
    # pass 2: Commons search - more choice, looser relevance
    for q in queries:
        try:
            cands = _commons_search(q)
        except Exception as e:  # noqa: BLE001 - Commons is only a fallback
            print("  commons search failed for %r: %s" % (q, e))
            continue
        cands.sort(key=lambda c: not c["landscape"])  # landscape first
        hit = take(cands)
        if hit:
            return hit
        time.sleep(1)
    return None


# ---------------------------------------------------------------- fact checks

YEAR = re.compile(r"^(19|20)\d\d$")


def numbers_in(text):
    """Figures worth checking: stand-alone numbers with 2+ digits (commas removed).
    Skips years, labels glued to letters (FY27, G20, Q2) and phrases like
    '10-year', and small whole numbers up to 31."""
    out = set()
    for m in re.finditer(r"(?<![A-Za-z\d.])\d[\d,]*(?:\.\d+)?(?![A-Za-z\d])", text):
        t = m.group(0).replace(",", "").rstrip(".")
        if re.match(r"-[A-Za-z]", text[m.end():m.end() + 2]):
            continue
        if len(re.sub(r"\D", "", t)) < 2 or YEAR.match(t):
            continue
        if t.isdigit() and int(t) <= 31:
            continue
        out.add(t)
    return out


def strings_in(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k not in ("sources", "world_60_sources"):
                yield from strings_in(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from strings_in(v)


def make_fact_check(allowed_text, n_items):
    allowed = numbers_in(allowed_text)
    # also allow decimals written without trailing zeros, e.g. 0.50 -> 0.5
    allowed |= {a.rstrip("0").rstrip(".") for a in allowed if "." in a}

    def check(pkg):
        if not isinstance(pkg, dict):
            return "not a JSON object"
        bad = set()
        for s in strings_in(pkg):
            for n in numbers_in(s):
                if n not in allowed and n.rstrip("0").rstrip(".") not in allowed:
                    bad.add(n)
        if bad:
            return "figures not found in the headlines/market data: %s" % ", ".join(sorted(bad)[:8])
        for srcs in _source_lists(pkg):
            if not isinstance(srcs, list) or not all(isinstance(i, int) and 1 <= i <= n_items for i in srcs):
                return "a story has an invalid 'sources' list"
        return None
    return check


def _source_lists(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("sources", "world_60_sources"):
                yield v
            else:
                yield from _source_lists(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _source_lists(v)


def keywords(text):
    words = []
    for w in text.lower().replace("\u2019", "'").split():
        w = w.strip(".,:;!?\"'()[]-|")
        if w.endswith("'s"):
            w = w[:-2]
        if len(w) >= 3 and w not in STOPWORDS:
            words.append(w)
    return set(words)


def check_geopolitics_pkg(pkg):
    """Schema for the geopolitics package. Whether cover.inbrief_1 actually matches the
    story is enforced once, centrally, in main()/validate() - not per model attempt:
    a paraphrased teaser used to discard whole answers and kill the run."""
    if not isinstance(pkg, dict):
        return "not a JSON object"
    teaser = (pkg.get("cover") or {}).get("inbrief_1")
    g = pkg.get("geopolitics")
    if not is_str(teaser, 3, 40) or not isinstance(g, dict):
        return "missing or bad cover.inbrief_1 or geopolitics"
    if not is_str(g.get("image_query"), 3, 60):
        return "geopolitics.image_query missing or bad"
    return None


# The big story sits on the cover next to the market data, so it can never
# contradict it: a headline that says "Sensex crashes" while the published
# data shows the Sensex rose is sent back and the story is regenerated.
# The cover-visible texts (headline, subhead, pullbox, cover teaser) are
# scanned clause by clause; when a clause names a published index and carries
# direction words of only one polarity, that polarity must match the index's
# published direction. No regex here so the check stays easy to audit.
DIR_DOWN_EXACT = {"fell", "fall", "falls", "falling", "drop", "drops", "dropped",
                  "dropping", "sink", "sinks", "sank", "sinking", "down", "lower",
                  "red", "lose", "loses", "lost", "losing", "loss", "losses",
                  "selloff", "tank", "tanks", "tanked", "tanking",
                  "dip", "dips", "dipped"}
DIR_DOWN_STEM = ("crash", "plung", "slid", "slump", "declin", "tumbl", "slip")
DIR_DOWN_PHRASE = ("sell-off", "sell off", "week low", "month low", "year low", "record low")
DIR_UP_EXACT = {"rise", "rises", "rose", "rising", "up", "higher", "green",
                "rally", "rallies", "rallied"}
DIR_UP_STEM = ("gain", "surg", "jump", "climb", "soar", "advanc", "rebound")
DIR_UP_PHRASE = ("record high", "all-time high", "lifetime high", "week high", "month high", "year high")
PAST_MARKERS = ("last week", "last month", "last year", " ago")
CLAUSE_BREAKS = (",", ";", ".", "!", "?", " - ", " as ", " while ", " amid ", " despite ")
WORD_PUNCT = "'" + '"()[]{}:;,.!?%&/|' 


def _has_dir(words, padded, exact, stems, phrases):
    for p in phrases:
        if (p + " ") in padded:  # substring: "5-month low" must match "month low"
            return True
    for w in words:
        if w in exact:
            return True
        for s in stems:
            if w.startswith(s):
                return True
    return False


def _index_direction_claims(mw):
    """Build claim_in(text): the index-direction claim a text makes, or None.
    A clause naming a published index with direction words of only one
    polarity claims that polarity for that index. Clauses mixing both
    polarities ("Sensex up as rupee falls"), carrying a past-time marker or an
    old year, or naming no published index make no checkable claim."""
    indices = {}
    for group in ("indian", "asian", "european", "us"):
        for row in mw.get(group) or []:
            if not isinstance(row, dict) or row.get("dir") not in ("up", "down"):
                continue
            name = str(row.get("name") or "").lower()
            if "sensex" in name:
                aliases = ["sensex"]
            elif "nifty bank" in name or "bank nifty" in name:
                aliases = ["nifty bank", "bank nifty"]
            elif "nifty" in name:
                aliases = ["nifty"]
            else:
                aliases = [name]
            for a in aliases:
                indices[a] = row["dir"]

    def claim_in(text):
        t = text.lower()
        # keep digit-grouping commas (1,000) from splitting clauses
        out = []
        for i, ch in enumerate(t):
            if ch == "," and i > 0 and i + 1 < len(t) and t[i - 1].isdigit() and t[i + 1].isdigit():
                continue
            out.append(ch)
        t = "".join(out)
        for sep in CLAUSE_BREAKS:
            t = t.replace(sep, "|")
        def evaluate(clause):
            for p in WORD_PUNCT:
                clause = clause.replace(p, " ")
            words = clause.split()
            padded = " " + " ".join(words) + " "
            named = [a for a in indices if " " + a + " " in padded]
            # longest alias wins: "nifty bank tanks" is a Nifty Bank claim, not Nifty 50
            named = [a for a in named if not any(a != b and a in b for b in named)]
            if not named:
                return None, False
            if any(m in padded for m in PAST_MARKERS):
                return None, False
            if any(len(w) == 4 and w.isdigit() and (w.startswith("19") or w.startswith("20"))
                   and int(w) != TODAY.year for w in words):
                return None, False
            has_up = _has_dir(words, padded, DIR_UP_EXACT, DIR_UP_STEM, DIR_UP_PHRASE)
            has_down = _has_dir(words, padded, DIR_DOWN_EXACT, DIR_DOWN_STEM, DIR_DOWN_PHRASE)
            if has_up == has_down:
                return None, has_up and has_down  # no claim, or mixed - retry split on "and"
            claimed = "up" if has_up else "down"
            for a in named:
                if indices[a] != claimed:
                    return "claims %s moved %s but the published data has it %s: %r" % (
                        a, claimed, indices[a], text.strip()[:60]), False
            return None, False
        for clause in t.split("|"):
            problem, mixed = evaluate(clause)
            if problem:
                return problem
            if mixed:
                # "oil rises and NIFTY falls": the "and" hid an index claim
                for sub in clause.replace(" & ", " and ").split(" and "):
                    problem, _mixed = evaluate(sub)
                    if problem:
                        return problem
        return None
    return claim_in


def check_big_story_direction(mw):
    """Reject a big story whose cover-visible text claims an index moved the
    other way than the market data being published, so generate() regenerates it."""
    claim_in = _index_direction_claims(mw)

    def check(pkg):
        if not isinstance(pkg, dict):
            return None  # shape problems are reported by the other checks
        bs = pkg.get("big_story") or {}
        cov = pkg.get("cover") or {}
        for obj, key in ((bs, "headline"), (bs, "subhead"), (bs, "pullbox"),
                         (cov, "big_story_teaser")):
            if isinstance(obj, dict) and isinstance(obj.get(key), str):
                problem = claim_in(obj[key])
                if problem:
                    return problem
        return None
    return check


def check_markets_direction(mw):
    """The same rule for the markets package: the daily brief headlines, the
    also_today one-liners and the cover labels teasing them sit next to the
    market data on the cover, so their index-move claims must match it too."""
    claim_in = _index_direction_claims(mw)

    def check(pkg):
        if not isinstance(pkg, dict):
            return None
        texts = []
        cov = pkg.get("cover") or {}
        if isinstance(cov, dict):
            for key in ("market_watch_teaser", "daily_brief_teaser",
                        "inbrief_2", "inbrief_3", "inbrief_4"):
                if isinstance(cov.get(key), str):
                    texts.append(cov[key])
        db = pkg.get("daily_brief") or {}
        if isinstance(db, dict):
            for sk in ("story_1", "story_2", "story_3"):
                s = db.get(sk) or {}
                if isinstance(s, dict):
                    for key in ("headline", "kicker"):
                        if isinstance(s.get(key), str):
                            texts.append(s[key])
            at = db.get("also_today") or {}
            if isinstance(at, dict):
                for item in at.get("items") or []:
                    if isinstance(item, str):
                        texts.append(item)
        for t in texts:
            problem = claim_in(t)
            if problem:
                return problem
        return None
    return check

def check_features_pkg(pkg):
    if not isinstance(pkg, dict):
        return "not a JSON object"
    bs = pkg.get("big_story")
    if not isinstance(bs, dict) or not is_str(bs.get("image_query"), 3, 60):
        return "big_story.image_query missing or bad"
    return None


def check_markets_pkg(pkg):
    """Schema for the markets package. Whether the cover inbrief labels match their
    stories is enforced once, centrally, in main()/validate() - not per model attempt:
    a paraphrased label used to discard whole answers and kill the run."""
    if not isinstance(pkg, dict):
        return "not a JSON object"
    db = pkg.get("daily_brief")
    if not isinstance(db, dict):
        return "missing daily_brief"
    s1, s3 = db.get("story_1"), db.get("story_3")
    if not isinstance(s1, dict) or not is_str(s1.get("image_query"), 3, 60):
        return "daily_brief.story_1.image_query missing or bad"
    if not isinstance(s3, dict) or not is_str(s3.get("headline"), 5, 80):
        return "daily_brief.story_3 missing or bad"
    at = db.get("also_today")
    if not isinstance(at, dict) or not isinstance(at.get("items"), list) \
            or not (3 <= len(at["items"]) <= 4) or not all(is_str(x, 10, 110) for x in at["items"]):
        return "daily_brief.also_today must have 3-4 one-liners of 10-110 chars"
    cover = pkg.get("cover") or {}
    for key in ("inbrief_2", "inbrief_3", "inbrief_4"):
        if not is_str(cover.get(key), 3, 40):
            return "missing or bad cover.%s" % key
    return None


DANGLING = {"for", "of", "the", "a", "an", "to", "in", "on", "as", "and", "or",
            "at", "by", "with", "from", "after", "amid", "over", "into", "vs"}


def inbrief_story_text(story):
    """The text a cover In Brief label is allowed to tease: kicker + headline + body."""
    if not isinstance(story, dict):
        return ""
    return " ".join([str(story.get("kicker", "")), str(story.get("headline", ""))]
                    + [str(p) for p in (story.get("paragraphs") or [])])


def inbrief_matches(teaser, story):
    """A cover label matches its story when they share at least one real keyword."""
    return isinstance(teaser, str) and bool(keywords(teaser) & keywords(inbrief_story_text(story)))


def derive_inbrief(story, hi=35):
    """Cover label taken straight from the story itself, so the cover can never
    disagree with the story it links to. Prefers the longest word-boundary prefix
    of the headline that shares a keyword with the story; falls back to the kicker,
    then to the story's first content word."""
    story_kw = keywords(inbrief_story_text(story))
    headline = str(story.get("headline", "")).strip() if isinstance(story, dict) else ""
    label = ""
    for w in headline.split():
        cand = (label + " " + w).strip()
        if len(cand) > hi:
            break
        label = cand
    # don't leave a dangling connector at the cut ("... GDP Growth for")
    words = label.split()
    while len(words) > 1 and words[-1].strip(".,:;!?\"'()[]-|").lower() in DANGLING:
        words.pop()
    label = " ".join(words)
    if label and keywords(label) & story_kw:
        return label
    # headline prefix was empty or all generic words - try the kicker instead
    kicker = str(story.get("kicker", "")).strip()[:hi].strip() if isinstance(story, dict) else ""
    if kicker and keywords(kicker) & story_kw:
        return kicker
    # last resort: the story's first content word on its own
    for w in sorted(story_kw, key=len, reverse=True):
        if len(w) <= hi:
            return w.capitalize()
    return (headline or "Today")[:hi]


def both(*checks):
    def run(pkg):
        for c in checks:
            p = c(pkg)
            if p:
                return p
        return None
    return run


# ---------------------------------------------------------------- validation

def is_str(x, lo=1, hi=600):
    return isinstance(x, str) and lo <= len(x.strip()) <= hi


def check_stat(row, what):
    if not isinstance(row, dict):
        fail("%s: not an object" % what)
    if not is_str(row.get("value"), 1, 80):
        fail("%s: bad 'value'" % what)
    if row.get("dir", "") not in ("up", "down", ""):
        fail("%s: dir must be up/down/empty" % what)


def check_story(s, what):
    if not isinstance(s, dict):
        fail("%s: not an object" % what)
    if not is_str(s.get("kicker"), 1, 45):
        fail("%s: bad kicker" % what)
    if not is_str(s.get("headline"), 5, 80):
        fail("%s: bad headline" % what)
    ps = s.get("paragraphs")
    if not isinstance(ps, list) or not (1 <= len(ps) <= 3) or not all(is_str(p, 40, 900) for p in ps):
        fail("%s: needs 1-3 paragraphs of plain text" % what)


def check_paragraphs(s, what, count, lo, hi):
    if not isinstance(s, dict):
        fail("%s: not an object" % what)
    ps = s.get("paragraphs")
    if not isinstance(ps, list) or len(ps) != count or not all(is_str(p, lo, hi) for p in ps):
        fail("%s: needs exactly %d paragraphs of %d-%d chars" % (what, count, lo, hi))


def validate(d):
    """Hard-fail on anything that would break the page layout."""
    if not isinstance(d, dict):
        fail("top level is not a JSON object")
    cover = d.get("cover")
    if not isinstance(cover, dict):
        fail("missing 'cover'")
    for key, hi in (("big_story_teaser", 100), ("venture_teaser", 100),
                    ("market_watch_teaser", 100), ("daily_brief_teaser", 100),
                    ("inbrief_1", 40), ("inbrief_2", 40), ("inbrief_3", 40), ("inbrief_4", 40)):
        if not is_str(cover.get(key), 3, hi):
            fail("cover.%s missing or too long (max %d chars)" % (key, hi))
    bs = d.get("big_story")
    if not isinstance(bs, dict):
        fail("missing 'big_story'")
    if not is_str(bs.get("headline"), 3, 60):
        fail("big_story.headline bad (max 60 chars)")
    if not is_str(bs.get("subhead"), 5, 110):
        fail("big_story.subhead bad (max 110 chars)")
    check_paragraphs(bs, "big_story", 3, 100, 900)
    if not is_str(bs.get("pullbox"), 20, 260):
        fail("big_story.pullbox bad (max 260 chars)")
    ex = d.get("explains")
    if not isinstance(ex, dict):
        fail("missing 'explains'")
    if not is_str(ex.get("title"), 3, 60):
        fail("explains.title bad (max 60 chars)")
    check_paragraphs(ex, "explains", 2, 80, 900)
    vv = d.get("venture_vault")
    check_paragraphs(vv, "venture_vault", 2, 80, 900)
    mw = d.get("market_watch")
    if not isinstance(mw, dict):
        fail("missing 'market_watch'")
    if not is_str(mw.get("date_label"), 3, 20):
        fail("market_watch.date_label bad")
    if not is_str(mw.get("close_label"), 3, 35):
        fail("market_watch.close_label bad")
    for group in ("indian", "asian", "european", "us", "global"):
        rows = mw.get(group)
        want = 4 if group == "global" else 3
        if not isinstance(rows, list) or len(rows) != want:
            fail("market_watch.%s must have exactly %d rows" % (group, want))
        for i, row in enumerate(rows):
            check_stat(row, "market_watch.%s[%d]" % (group, i))
    for key in ("losers", "winners"):
        lst = mw.get(key)
        if not isinstance(lst, list) or len(lst) != 3 or not all(is_str(x, 2, 40) for x in lst):
            fail("market_watch.%s must be 3 short names" % key)
    if not is_str(mw.get("snapshot_strip"), 10, 130):
        fail("market_watch.snapshot_strip bad")
    ipo = mw.get("ipo_desk")
    if not isinstance(ipo, list) or not (1 <= len(ipo) <= 3):
        fail("market_watch.ipo_desk must have 1-3 items")
    for i, item in enumerate(ipo):
        if not isinstance(item, dict) or not is_str(item.get("name"), 2, 40) or not is_str(item.get("note"), 2, 60):
            fail("market_watch.ipo_desk[%d] bad" % i)
    db = d.get("daily_brief")
    if not isinstance(db, dict):
        fail("missing 'daily_brief'")
    check_story(db.get("story_1"), "daily_brief.story_1")
    check_story(db.get("story_2"), "daily_brief.story_2")
    check_story(db.get("story_3"), "daily_brief.story_3")
    at = db.get("also_today")
    if not isinstance(at, dict) or not isinstance(at.get("items"), list) \
            or not (3 <= len(at["items"]) <= 4) or not all(is_str(x, 10, 110) for x in at["items"]):
        fail("daily_brief.also_today must have 3-4 one-liners of 10-110 chars")
    for sec_name, sec in (("big_story", bs), ("daily_brief.story_1", db.get("story_1")),
                          ("geopolitics", d.get("geopolitics") or {})):
        img = sec.get("image")
        if img is None:
            continue
        if not isinstance(img, dict) or not is_str(img.get("url"), 20, 500) \
                or not img["url"].startswith(WIKI_IMG_HOSTS) \
                or not is_str(img.get("alt"), 1, 160):
            fail("%s.image is malformed" % sec_name)
    geo = d.get("geopolitics")
    if not isinstance(geo, dict):
        fail("missing 'geopolitics'")
    if not is_str(geo.get("kicker"), 2, 40):
        fail("geopolitics.kicker bad (max 40 chars)")
    if not is_str(geo.get("headline"), 5, 80):
        fail("geopolitics.headline bad (max 80 chars)")
    check_paragraphs(geo, "geopolitics", 2, 100, 900)
    w60 = geo.get("world_60")
    if not isinstance(w60, list) or not (3 <= len(w60) <= 5) or not all(is_str(x, 10, 110) for x in w60):
        fail("geopolitics.world_60 must be 3-4 one-liners of 10-110 chars")
    dd = d.get("data_desk")
    if not isinstance(dd, dict):
        fail("missing 'data_desk'")
    if not is_str(dd.get("date_label"), 3, 20):
        fail("data_desk.date_label bad")
    if not is_str(dd.get("close_label"), 3, 35):
        fail("data_desk.close_label bad")
    if not is_str(dd.get("nav_label"), 3, 30):
        fail("data_desk.nav_label bad")
    for key, need in (("commodities", 4), ("alternatives", 5), ("funds", 4)):
        rows = dd.get(key)
        if not isinstance(rows, list) or len(rows) != need:
            fail("data_desk.%s must have exactly %d rows" % (key, need))
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                fail("data_desk.%s[%d]: not an object" % (key, i))
            for f in ("name", "day", "week"):
                if not is_str(row.get(f), 1, 60):
                    fail("data_desk.%s[%d].%s bad" % (key, i, f))
            if row.get("dir", "") not in ("up", "down"):
                fail("data_desk.%s[%d].dir must be up/down" % (key, i))
    rows = dd.get("caps")
    if not isinstance(rows, list) or len(rows) != 3:
        fail("data_desk.caps must have exactly 3 rows")
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            fail("data_desk.caps[%d]: not an object" % i)
        for f in ("name", "day_txt", "week_txt"):
            if not is_str(row.get(f), 1, 60):
                fail("data_desk.caps[%d].%s bad" % (i, f))
    for i, row in enumerate(dd["commodities"]):
        for f in ("unit", "price"):
            if not is_str(row.get(f), 1, 20):
                fail("data_desk.commodities[%d].%s bad" % (i, f))
        sp = row.get("spark")
        if not is_str(sp, 40, 4000) or not sp.startswith("<svg") or not sp.rstrip().endswith("</svg>"):
            fail("data_desk.commodities[%d].spark bad" % i)
    for i, row in enumerate(dd["alternatives"]):
        if not is_str(row.get("price"), 1, 20):
            fail("data_desk.alternatives[%d].price bad" % i)
    for i, row in enumerate(dd["caps"]):
        for f in ("tag", "level", "month_txt"):
            if not is_str(row.get(f), 1, 30):
                fail("data_desk.caps[%d].%s bad" % (i, f))
        for f in ("day", "week", "month"):
            if not isinstance(row.get(f), (int, float)):
                fail("data_desk.caps[%d].%s must be a number" % (i, f))
    for i, row in enumerate(dd["funds"]):
        for f in ("cat", "nav"):
            if not is_str(row.get(f), 1, 30):
                fail("data_desk.funds[%d].%s bad" % (i, f))
    chart = dd.get("caps_chart")
    if not is_str(chart, 100, 6000) or not chart.startswith("<svg") or not chart.rstrip().endswith("</svg>"):
        fail("data_desk.caps_chart bad")
    problem = check_geopolitics_pkg({"cover": cover, "geopolitics": geo})
    if problem:
        fail(problem)
    # final consistency gate: every cover In Brief label must share a real keyword
    # with the story it links to. main() repairs mismatches before this runs, so a
    # failure here means the repair logic itself is broken - fail loudly.
    for key, sk in (("inbrief_2", "story_1"), ("inbrief_3", "story_2"), ("inbrief_4", "story_3")):
        if not inbrief_matches(cover.get(key), db.get(sk)):
            fail("cover.%s (%r) does not match daily brief %s" % (key, cover.get(key), sk))
    if not inbrief_matches(cover.get("inbrief_1"), geo):
        fail("cover.inbrief_1 (%r) does not match the geopolitics story" % cover.get("inbrief_1"))


# ------------------------------------------------ non-trading-day carry-forward

def load_previous_data():
    """The existing data.json, if it exists and has the market sections."""
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("market_watch"), dict) \
                and isinstance(d.get("data_desk"), dict):
            return d
    except (OSError, ValueError):
        pass
    return None


def market_cover_teaser(mw):
    rows = [r for r in mw.get("indian", []) if r.get("name") == "Nifty 50"]
    if not rows:
        return mw["close_label"]
    row = rows[0]
    label = mw["close_label"] if row.get("live") else "As of %s close" % (
        row.get("session_date") or mw["session_date"])
    return "%s: Nifty 50 %s" % (label, row["value"])


def carried_market_summary(mw, session_date, reason):
    """Market figures Gemini may cite on a closed day, with a shut-today note."""
    lines = ["NOTE: Indian markets are CLOSED today (%s). The figures below are "
             "the last completed trading session (%s), and the page labels them "
             "exactly that way. The market_watch_teaser must present them as "
             "that session's close (markets shut today), never as today's live "
             "trading." % (reason, session_date.strftime("%A, %d %B %Y"))]
    for group in ("indian", "asian", "european", "us", "global"):
        for row in mw.get(group) or []:
            if isinstance(row, dict):
                lines.append("%s: %s (%s)" % (row.get("name"), row.get("value"),
                                              row.get("dir")))
    lines.append("Top Nifty gainers: " + ", ".join(mw.get("winners") or []))
    lines.append("Top Nifty losers: " + ", ".join(mw.get("losers") or []))
    lines.append("Sectors: " + str(mw.get("snapshot_strip") or ""))
    return "\n".join(lines)


# ---------------------------------------------------------------- main


# ---------------------------------------------------------------- lite issue
# Fallback for days the writing pipeline (Gemini) fails: publish a shorter
# issue with only feed numbers and real, linked headlines - no AI-written
# text at all. Full issues stay the primary output; lite only replaces the
# three hard fail() points where a required package could not be generated.

LITE_TOPIC_LABELS = [
    ("india_business", "India Business"),
    ("india_corporate", "Corporate & Deals"),
    ("startups", "Startups"),
    ("ipo", "IPO Desk"),
    ("tech_ai", "Tech & AI"),
    ("geopolitics", "Geopolitics"),
    ("global", "Global Markets"),
]
# Titles that arrive visibly cut off by the feed must not be published:
# trailing ellipsis, or ending on a stop word.
LITE_BAD_END = re.compile(
    r"(\.\.\.|\u2026|\s(b|to|the|a|an|of|for|in|on|at|as|by|and|or|but|with|after|over|under|from|into|says|per|rs)\W*)$",
    re.I)
# Outlets we do not surface on lite days: known AI-content aggregators,
# trading-tool feeds, grey-market tip sheets and broker blogs. Additive list -
# extend here when a source proves unqualified.
LITE_SOURCE_BLOCK = {"multibagg ai", "scanx.trade", "indiaipo", "hdfc sky", "linkedin"}


def lite_clean_title(title):
    """Strip a trailing outlet suffix the feed left in the title (' | Outlet')."""
    if " | " in title:
        head, _, tail = title.rpartition(" | ")
        if head and 2 <= len(tail) <= 40 and re.search(r"[A-Za-z]", tail):
            return head.strip()
    return title.strip()


def lite_headlines(items, per_topic=6):
    """Grouped, linked, hygiene-filtered headlines for a lite issue."""
    out = []
    for topic, label in LITE_TOPIC_LABELS:
        seen_keys = set()
        group = []
        for it in items:
            if it.get("topic") != topic:
                continue
            title = lite_clean_title(it.get("title") or "")
            source = (it.get("source") or "").strip()
            if not title or LITE_BAD_END.search(title):
                continue
            if not source or source.lower() in LITE_SOURCE_BLOCK or source.startswith(("http://", "https://")):
                continue
            k = re.sub(r"\W+", " ", title.lower()).strip()[:60]
            if k in seen_keys:
                continue
            seen_keys.add(k)
            group.append({"title": title, "source": it.get("source") or "",
                          "published": it.get("published") or "",
                          "link": it.get("link") or ""})
            if len(group) >= per_topic:
                break
        if group:
            out.append({"label": label, "items": group})
    return out


def build_lite_issue(mw, desk, items, reason):
    """The shorter, sourced fallback issue: numbers and linked headlines only."""
    groups = lite_headlines(items)
    if not groups:
        fail("lite issue needs headlines, but none survived filtering")
    print("lite issue reason: %s" % reason)
    note = ("Lite issue. FINTRIX's AI writing pipeline was unavailable today, so "
            "instead of risking unverified text this issue carries only numbers "
            "retrieved from live market feeds and the day's real headlines with "
            "direct links. No story text was generated.")
    return {
        "updated_ist": TODAY.strftime("%Y-%m-%d"),
        "lite": True,
        "lite_note": note,
        "market_watch": mw,
        "data_desk": desk,
        "lite_headlines": groups,
        "sources": {
            "market_data": "Yahoo Finance (computed, session %s)" % (mw.get("session_date") or mw["close_label"]),
            "data_desk": "Yahoo Finance (computed) + AMFI NAVs via api.mfapi.in",
            "headlines": "Google News RSS, linking to the named publishers",
        },
    }


def publish_lite(mw, desk, items, reason):
    """Write today's lite issue through the same safe path as a full issue."""
    out = build_lite_issue(mw, desk, items, reason)
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, DATA_FILE)
    print("Wrote LITE issue to %s for %s (%s)" % (DATA_FILE, out["updated_ist"], reason))


def main():
    start_writing_budget()  # the whole run, feeds included, lives inside this budget
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        fail("GEMINI_API_KEY is not set. Add it as a repository secret (see README step 4).")
    today_str = TODAY.strftime("%A, %d %B %Y")

    trading, closed_reason = indian_trading_day(TODAY.date())
    prev = load_previous_data()  # carry-forward source for any failed series
    # Always obtain completed closes on shut days. A previous issue may have
    # been published during trading, so copying it cannot establish a close.
    print("Fetching market data...")
    mw, market_summary = market_data(prev)
    print("Fetching data desk numbers...")
    desk = data_desk(prev)
    if not trading:
        for section in (mw, desk):
            section.pop("live", None)
            session_date = datetime.strptime(section["session_date"], "%Y-%m-%d").date()
            section["close_label"] = asof_close_label(session_date)
        market_summary = carried_market_summary(
            mw, datetime.strptime(mw["session_date"], "%Y-%m-%d").date(), closed_reason)
    print(market_summary)

    print("Fetching news headlines...")
    items = headlines()
    print("  %d headlines" % len(items))
    block = headline_block(items)
    rotation = recent_leads_note()
    if rotation:
        print("  theme rotation active:\n" + "\n".join("    " + l for l in rotation.splitlines() if l.startswith("- ")))
    all_headline_text = "\n".join(it["title"] for it in items)
    fact_check = make_fact_check(all_headline_text + "\n" + market_summary, len(items))

    features = generate(api_key, FEATURES_PROMPT.format(today=today_str, market_summary=market_summary,
                                                        headline_block=block, rotation=rotation),
                        "features (big story, explains, venture vault)",
                        check=both(fact_check, check_features_pkg, check_big_story_direction(mw)),
                        share=0.40)
    if features is None:
        return publish_lite(mw, desk, items, "the features package failed its checks")

    bs = features.get("big_story") or {}
    avoid_bs = bs.get("headline", "") if isinstance(bs, dict) else ""
    markets = generate(api_key, MARKETS_PROMPT.format(today=today_str, headline_block=block,
                                                      market_summary=market_summary,
                                                      avoid=avoid_bs or "none", rotation=rotation),
                       "markets (daily brief, ipo desk, cover lines)",
                       check=both(fact_check, check_markets_pkg, check_markets_direction(mw),
                                  check_brief_fresh(recent_headlines())),
                       share=0.55)
    if markets is None:
        return publish_lite(mw, desk, items, "the markets package failed its checks")

    taken = [t for t in [avoid_bs] if t]
    for s in ((markets.get("daily_brief") or {}).get("story_1"),
              (markets.get("daily_brief") or {}).get("story_2"),
              (markets.get("daily_brief") or {}).get("story_3")):
        if isinstance(s, dict) and isinstance(s.get("headline"), str):
            taken.append(s["headline"])
    avoid = ""
    if taken:
        avoid = ("\nOther pages of today's issue already cover these stories - pick a DIFFERENT one:\n"
                 + "\n".join("- " + t for t in taken) + "\n")
    geo = generate(api_key, GEOPOLITICS_PROMPT.format(today=today_str, headline_block=block, avoid=avoid,
                                                      rotation=rotation),
                   "geopolitics (geopolitics page, in brief 01)",
                   check=both(fact_check, check_geopolitics_pkg),
                   share=0.75)
    if geo is None:
        return publish_lite(mw, desk, items, "the geopolitics package failed its checks")

    # "Also in this section" briefs: optional extra. If it fails the sections just show one story.
    more_out = {}
    try:
        used_ids = set()
        gp = gpkg_for_more(geo)
        for src_obj in (features.get("big_story"), features.get("venture_vault"), gp):
            if isinstance(src_obj, dict):
                used_ids.update(i for i in (src_obj.get("sources") or []) if isinstance(i, int))
        used_ids.update(i for i in (gp.get("world_60_sources") or []) if isinstance(i, int))
        mdb_m = (markets.get("daily_brief") or {})
        for k in ("story_1", "story_2", "story_3", "also_today"):
            o = mdb_m.get(k)
            if isinstance(o, dict):
                used_ids.update(i for i in (o.get("sources") or []) if isinstance(i, int))
        for o in (markets.get("ipo_desk") or []):
            if isinstance(o, dict):
                used_ids.update(i for i in (o.get("sources") or []) if isinstance(i, int))
        lead_titles = "; ".join(t for t in (avoid_bs, (features.get("venture_vault") or {}).get("headline", ""),
                                            gp.get("headline", "")) if t) or "none"
        allowed, parts = {}, []
        for sec, topics in MORE_SECTION_TOPICS.items():
            cand = [it for it in items if it["topic"] in topics and it["id"] not in used_ids]
            allowed[sec] = {it["id"] for it in cand}
            parts.append("%s (key: %s):\n%s\n" % (MORE_SECTION_TITLES[sec], sec, "\n".join(
                "[%d] %s (%s, %s)" % (it["id"], it["title"], it["source"] or "unknown", it["published"]) for it in cand)))
        more = generate(api_key, MORE_PROMPT.format(today=today_str, sections="\n".join(parts), avoid=lead_titles),
                        "more briefs (also-in-section lists)",
                        check=check_more_pkg(allowed, make_fact_check(all_headline_text, len(items))))
        if more:
            by_id_m = {it["id"]: it for it in items}
            kept, dropped = clean_more_pkg(more, allowed, make_fact_check(all_headline_text, len(items)))
            if dropped:
                print("more briefs: dropped %d bad stor%s, kept the rest: %s"
                      % (len(dropped), "y" if len(dropped) == 1 else "ies", "; ".join(dropped)))
            for sec, rows in kept.items():
                more_out[sec] = [{"headline": r["headline"], "text": r["text"], "source": by_id_m[r["id"]]["source"] or "",
                                  "published": by_id_m[r["id"]]["published"]}
                                 for r in rows if r["id"] not in used_ids]
    except Exception as e:  # never block the issue for the extras
        print("more briefs skipped: %s" % e)
        more_out = {}

    # The cover In Brief labels and the stories they link to come from ONE answer
    # each (markets, geopolitics), but the model sometimes paraphrases a label past
    # recognition or teases the wrong story. Keep its label only when it verifiably
    # matches its story; otherwise replace it with one derived from the story's own
    # headline/kicker - one source of truth, so a mismatched cover can never publish.
    mcov = markets.get("cover") or {}
    mdb = markets.get("daily_brief") or {}
    for key, sk in (("inbrief_2", "story_1"), ("inbrief_3", "story_2"), ("inbrief_4", "story_3")):
        story = mdb.get(sk) or {}
        if not inbrief_matches(mcov.get(key), story):
            fixed = derive_inbrief(story)
            print("cover.%s (%r) did not match %s - using a label from the story itself: %r"
                  % (key, mcov.get(key), sk, fixed))
            mcov[key] = fixed
    gcov = geo.get("cover") or {}
    gpkg = geo.get("geopolitics") or {}
    if not inbrief_matches(gcov.get("inbrief_1"), gpkg):
        fixed = derive_inbrief(gpkg)
        print("cover.inbrief_1 (%r) did not match the geopolitics story - using a label from the story itself: %r"
              % (gcov.get("inbrief_1"), fixed))
        gcov["inbrief_1"] = fixed

    mw["ipo_desk"] = [{"name": i.get("name"), "note": i.get("note")}
                      for i in (markets.get("ipo_desk") or []) if isinstance(i, dict)]
    data = {
        "cover": {},
        "big_story": features.get("big_story"),
        "explains": features.get("explains"),
        "venture_vault": features.get("venture_vault"),
        "market_watch": mw,
        "data_desk": desk,
        "daily_brief": markets.get("daily_brief"),
        "geopolitics": geo.get("geopolitics"),
    }
    for src in (features, markets, geo):
        c = src.get("cover")
        if isinstance(c, dict):
            data["cover"].update(c)

    data["cover"]["market_watch_teaser"] = market_cover_teaser(mw)

    # daily story photos (decorative: per-story failures just mean no photo;
    # but if NONE resolve at all, treat it as a broad failure and keep yesterday)
    used_img_urls = set()

    def topic_fallback(section):
        for hid in (section.get("sources") or []):
            if isinstance(hid, int) and hid in by_id_pre:
                return TOPIC_IMG_QUERY.get(by_id_pre[hid]["topic"])
        return None

    by_id_pre = {it["id"]: it for it in items}
    img_count = 0
    for section in (data["big_story"], (data["daily_brief"] or {}).get("story_1"),
                    data["geopolitics"]):
        if not isinstance(section, dict):
            continue
        q = section.get("image_query")
        img = story_image(q, topic_fallback(section), used_img_urls)
        if img:
            section["image"] = img
            img_count += 1
        else:
            print("  no verified image for a story - that slot stays hidden")
    if img_count == 0:
        fail("could not resolve any story images - leaving data.json untouched.")

    validate(data)

    # record which real headlines each story was written from (not shown on the page)
    by_id = {it["id"]: it for it in items}

    def cite(ids):
        return [{"title": by_id[i]["title"], "source": by_id[i]["source"]}
                for i in (ids or []) if isinstance(i, int) and i in by_id]
    g = data["geopolitics"]
    data["big_story"].pop("image_query", None)
    data["daily_brief"]["story_1"].pop("image_query", None)
    g.pop("image_query", None)
    sources = {
        "big_story": cite(data["big_story"].pop("sources", [])),
        "venture_vault": cite(data["venture_vault"].pop("sources", [])),
        "daily_brief_1": cite(data["daily_brief"]["story_1"].pop("sources", [])),
        "daily_brief_2": cite(data["daily_brief"]["story_2"].pop("sources", [])),
        "daily_brief_3": cite(data["daily_brief"]["story_3"].pop("sources", [])),
        "also_today": cite(data["daily_brief"]["also_today"].pop("sources", [])),
        "geopolitics": cite(g.pop("sources", [])),
        "world_60": cite(g.pop("world_60_sources", [])),
        "ipo_desk": [x for i in (markets.get("ipo_desk") or []) if isinstance(i, dict)
                     for x in cite(i.get("sources"))],
        "market_data": "Yahoo Finance (computed, session %s)" % (mw.get("session_date") or mw["close_label"]),
        "data_desk": "Yahoo Finance (computed) + AMFI NAVs via api.mfapi.in",
    }
    print("Sources used:")
    print(json.dumps(sources, ensure_ascii=False, indent=1))

    out = {"updated_ist": TODAY.strftime("%Y-%m-%d")}
    out.update(data)
    out["more"] = {k: v for k, v in more_out.items() if v}
    out["sources"] = sources
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, DATA_FILE)
    print("Wrote %s for %s" % (DATA_FILE, out["updated_ist"]))


if __name__ == "__main__":
    main()
