#!/usr/bin/env python3
"""opp-axi — agent-ergonomic CLI over Salesforce + Google Workspace for SE pipeline work.

Built on AXI (Agent eXperience Interface) principles: token-efficient TOON output,
minimal default schemas, truncation with --full escape hatches, pre-computed
aggregates (no round trips), definitive empty states, structured exit codes,
content-first (no args = live data), and next-step disclosure.

The point is not that less data moves — it's that less data reaches the model's
context. The subprocess may pull 165KB; the agent sees 4KB.

Connectors are declared, not assumed. `opp-axi doctor` reports each one; a REQUIRED
connector that is down refuses the command, and an OPTIONAL one that is absent is
reported as UNAVAILABLE and exits E_PARTIAL — never as an empty result. "Nobody met
with them" and "I could not look" are different facts and must not share a rendering.

Env overrides: OPP_REPO, SF_ORG (spectrocloud), OPP_SE (CraigSmith), OPP_INITIALS (CS),
OPP_WISPR_DIR, OPP_WISPR (on|off), OPP_PATTERNS
"""
from __future__ import annotations


import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

from opp_axi import __version__, csfolder, gateway, guard, oppmd, rep

# Packaged as a zipapp, __file__ is inside the archive, so the old
# dirname(dirname(realpath(__file__))) trick cannot find the opp repo any more.
# The data repo is now named explicitly and `doctor` checks that it exists.
_DEFAULT_REPO = os.path.expanduser("~/code/customer-opportunities")


def _cwd_customer_opportunities_root(start=None):
    """The customer-opportunities checkout or worktree containing START
    (default: the real cwd), plus why it was trusted -- or (None, None).

    A customer-chief session running in its OWN git worktree (cos/W3) must
    have opp-axi write THERE, not into the shared primary checkout at
    ~/code/customer-opportunities -- crswd sessions cannot be given env vars
    and shell state does not persist between tool calls, so OPP_REPO cannot
    simply be exported for it. Detected two ways, either sufficient:

      * the git toplevel contains automation/checks.py AND at least one
        */.salesforce.json one level down -- the shape of a real checkout or
        worktree of this repo; or
      * the git toplevel's `origin` remote URL ends in
        customer-opportunities(.git) -- catches a freshly scaffolded
        worktree that has no opp dirs yet.

    Never raises: a `git` that is missing, times out, or answers "not a
    repo" all mean the same thing here -- fall through to the default.
    """
    try:
        p = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                           cwd=start or os.getcwd(), capture_output=True,
                           text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    top = p.stdout.strip() if p.returncode == 0 else ""
    if not top or not os.path.isdir(top):
        return None, None

    if os.path.isfile(os.path.join(top, "automation", "checks.py")) and \
            glob.glob(os.path.join(top, "*", ".salesforce.json")):
        return top, ("cwd is a worktree/checkout of customer-opportunities "
                     "(automation/checks.py + */.salesforce.json)")

    try:
        r = subprocess.run(["git", "-C", top, "remote", "get-url", "origin"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    origin = r.stdout.strip() if r.returncode == 0 else ""
    if origin and re.search(r"/customer-opportunities(\.git)?/?$", origin):
        return top, "cwd is a worktree/checkout of customer-opportunities (origin remote)"
    return None, None


def _resolve_repo():
    """(path, source) for REPO below. OPP_REPO always wins outright; otherwise
    a customer-opportunities checkout/worktree containing the cwd wins over
    the hardcoded default -- see _cwd_customer_opportunities_root()."""
    env = os.environ.get("OPP_REPO")
    if env:
        return env, "OPP_REPO env var"
    detected, why = _cwd_customer_opportunities_root()
    if detected:
        return detected, why
    return _DEFAULT_REPO, f"default {_DEFAULT_REPO} (cwd is not a customer-opportunities checkout)"


REPO, REPO_SOURCE = _resolve_repo()
ORG = os.environ.get("SF_ORG", "spectrocloud")
ME = os.environ.get("OPP_SE", "CraigSmith")
INITIALS = os.environ.get("OPP_INITIALS", "CS")
# The owner as the Wispr cache spells the name. OPP_SE is the Salesforce alias
# ("CraigSmith"); an attendee list says "Craig Smith". Split on the case change
# instead of carrying a second setting for the same person.
OWNER_NAME = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", ME).strip().lower()
API = "v67.0"

# THIS BOX RUNS Etc/UTC AND CRAIG READS PACIFIC. A date stamp has to be HIS calendar
# day, because that is what the stamp claims: `9/17/26 CS:` says Craig did this on the
# 17th. `datetime.now()` is naive local time, so from 17:00 Pacific onward it already
# reads as tomorrow.
#
# That window is not an edge case here, it is when the automation runs.
# lawnmower-dayclose fires at 18:00 Pacific, which is 01:00 UTC the next day, and every
# SE Activity entry the nightly chain writes lands inside it. Measured: the per-opp
# sessions dayclose queued on 9/16 Pacific wrote tesla and texas-instruments at
# 02:08-02:25 UTC, which is 19:08-19:25 Pacific on the 16th, and both entries carry
# `9/17/26`. Craig's own day was the 16th.
#
# It also breaks the sweep's completeness check. customer-opportunities'
# docs/se-activity.md says to count "open opps vs. opps carrying that date", and a
# stamp that rolls over mid-evening splits one sweep across two dates.
#
# Same reasoning and the same default as loop/dayclose.sh's DAYCLOSE_TZ and
# loop/backlog-now.sh's DISPLAY_TZ.
OPP_TZ = os.environ.get("OPP_TZ") or os.environ.get("LAWNMOWER_TZ") or "America/Los_Angeles"


def now_local():
    """`datetime.now()` in Craig's timezone, naive, so callers can .strftime() and
    subtract timedeltas exactly as before."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(OPP_TZ)).replace(tzinfo=None)
    except Exception:
        # An unknown zone name or a system with no tzdata must not stop a write.
        return datetime.now()


def today_stamp():
    """The `M/D/YY` an SE Activity entry is stamped with."""
    return now_local().strftime("%-m/%-d/%y")


def craig_day_bounds(day):
    """Local midnight -> next local midnight in Craig's timezone (OPP_TZ), as two
    RFC3339 timestamps carrying that day's real UTC offset -- e.g.
    2026-09-22T00:00:00-07:00 in PDT, -08:00 in PST. `cal`'s old `...Z` bounds were
    a UTC day, not Craig's: at 5:30am Pacific, "today" through midnight-to-midnight
    UTC was actually 5pm-yesterday..5pm-today Pacific. Same OPP_TZ source of truth
    as now_local()/today_stamp() (see 2ef6211). `day` is a date. Falls back to a
    naive UTC-labeled Z window on a system with no tzdata, same fallback as
    now_local()."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(OPP_TZ)
        lo = datetime(day.year, day.month, day.day, tzinfo=tz)
        hi = lo + timedelta(days=1)
        return lo.isoformat(timespec="seconds"), hi.isoformat(timespec="seconds")
    except Exception:
        lo = datetime(day.year, day.month, day.day)
        hi = lo + timedelta(days=1)
        return lo.strftime("%Y-%m-%dT00:00:00Z"), hi.strftime("%Y-%m-%dT00:00:00Z")
WISPR_DIR = os.environ.get("OPP_WISPR_DIR") or os.path.expanduser("~/.cache/opp-axi/wispr")
# Wispr is OPTIONAL. Three states, deliberately distinct:
#   off      — declared absent by the operator. Not a gap; exits clean.
#   on       — expected present. A missing cache is a GAP, never an empty table.
WISPR_ENABLED = (os.environ.get("OPP_WISPR", "on").strip().lower()
                 not in ("off", "0", "false", "no"))
WISPR_STALE_DAYS = 2
WISPR_GAP_HOURS = 6   # a same-day sync can still predate that day's meetings
# Our own email domains. A Wispr meeting whose every other participant is on one of these
# is an internal sync, whatever customer its summary talks about. OPP_INTERNAL_DOMAINS adds
# more (comma-separated).
INTERNAL_DOMAINS = tuple({"spectrocloud.com", *(d.strip().lower().lstrip("@") for d in
                          os.environ.get("OPP_INTERNAL_DOMAINS", "").split(",") if d.strip())})

from .axi import E_OK, E_ERR, E_USAGE, E_NOTFOUND, E_REFUSED, E_PARTIAL

# Sources that could not be consulted during this run. A command that finishes with a
# non-empty ledger exits E_PARTIAL: it did work, but something it was supposed to look
# at was not looked at, and the caller must be able to tell that from the exit code
# alone. Checking stdout for a warning string is not a contract anyone honours.
_GAPS: list[dict] = []


def gap(source, reason, fix=""):
    """Record that a declared source could not be consulted. Returns a render-ready line."""
    _GAPS.append({"source": source, "reason": reason, "fix": fix})
    return f"{source}: UNAVAILABLE — {reason}" + (f" | fix: {fix}" if fix else "")

OPEN_WHERE = f"IsClosed = false AND SA_Assignment_Oppty__c = '{ME}'"


# ── output ─────────────────────────────────────────────────────────────────
# toon, emit, nxt, die, size_hint (and toon's _tv helper) are vendored in
# opp_axi/axi.py — see that file's header. Imported by name (not `from . import
# axi`) so cli.die / cli.emit stay valid attributes for tests that monkeypatch them.
from .axi import die, emit, nxt, size_hint, toon


# ── subprocess plumbing ────────────────────────────────────────────────────
def _run(cmd, timeout=180):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        die(f"timeout after {timeout}s: {cmd[0]} {cmd[1] if len(cmd) > 1 else ''}")
    except FileNotFoundError:
        die(f"not found: {cmd[0]}")


def _parse_json(s, what="output"):
    """gws prints 'Using keyring backend: keyring' before its JSON. Skip any preamble."""
    i, j = s.find("{"), s.find("[")
    if i < 0 and j < 0:
        die(f"no JSON in {what}: {s.strip()[:200]}")
    start = j if (i < 0 or (0 <= j < i)) else i
    try:
        return json.loads(s[start:])
    except json.JSONDecodeError as e:
        die(f"bad JSON in {what}: {e}")


def sf_query(soql, timeout=180):
    """One SOQL SELECT, through the lm-42 tool gateway if one is configured.

    LAWNMOWER_GATEWAY unset is the local `sf` CLI, exactly as before -- that is
    what lets verbs move one at a time with nothing breaking. Set, the gateway
    is used and a gateway failure DIES; it does not quietly fall back to the
    local CLI, because a silent fallback means the gateway can be broken for a
    week while every call keeps using the credential that was supposed to have
    moved, and nothing says so.
    """
    if gateway.endpoint():
        try:
            return gateway.sf_query(soql, timeout)
        except gateway.GatewayError as exc:
            die(str(exc))

    p = _run(["sf", "data", "query", "-q", soql, "-o", ORG, "--json"], timeout)
    d = _parse_json(p.stdout or p.stderr, "sf query")
    if p.returncode != 0 or d.get("status") not in (0, None):
        die(f"sf query failed: {d.get('message', (p.stderr or '').strip())[:300]}")
    return d.get("result", {}).get("records", [])


def gcli():
    for c in ("gws", "gog"):
        if shutil.which(c):
            return c
    die("no Google CLI on PATH (need gws or gog)")


# ── repo index ─────────────────────────────────────────────────────────────
def _acct(d):
    """Tolerate both key styles gen-pipeline.py handles."""
    a = d.get("account") or {}
    return d.get("account_name") or a.get("name") or ""


def opp_index():
    idx = {}
    for p in sorted(glob.glob(os.path.join(REPO, "*", ".salesforce.json"))):
        slug = os.path.basename(os.path.dirname(p))
        try:
            idx[slug] = json.load(open(p))
        except Exception:
            continue
    return idx


def id_to_slug(idx):
    m = {}
    for slug, d in idx.items():
        for o in d.get("opportunities", []) or []:
            if o.get("id"):
                m[o["id"][:15]] = slug
    return m


def resolve(ref, idx):
    """slug | 15/18-char SF id | unique substring -> (slug, opp_id). Primary opp wins."""
    if re.fullmatch(r"006[A-Za-z0-9]{12,15}", ref or ""):
        return id_to_slug(idx).get(ref[:15], "?"), ref
    cands = [s for s in idx if s == ref] or [s for s in idx if ref.lower() in s.lower()]
    if not cands:
        die(f"no opp dir matching '{ref}'", E_NOTFOUND)
    if len(cands) > 1:
        die(f"ambiguous '{ref}': {', '.join(sorted(cands)[:8])}", E_USAGE)
    slug = cands[0]
    opps = idx[slug].get("opportunities", []) or []
    live = [o for o in opps if (o.get("status") or "open") == "open"]
    prim = next((o for o in opps if o.get("primary")), None) \
        or (max(live, key=lambda o: o.get("amount") or 0) if live else None)
    if not prim or not prim.get("id"):
        die(f"{slug} has no open/primary opp in .salesforce.json", E_NOTFOUND)
    return slug, prim["id"]


STOP = {"corp", "inc", "llc", "ltd", "the", "company", "corporation", "group",
        "technologies", "technology", "systems", "solutions", "north", "america",
        # generic across many accounts — matching on these produces wrong-deal evidence
        "international", "enterprise", "enterprises", "services", "service", "holdings",
        "industries", "global", "partners", "communications", "companies", "worldwide",
        "consulting", "software", "hardware", "digital", "platform", "spectro", "cloud",
        # a sales-negotiation word, not a claim about Discount Tire Centers. Measured
        # 9/24/26: "discount" (bare word, 9/21) and "discounting" (suffix match, 9/24)
        # each attributed a different customer's pricing call to Discount Tire — the
        # word was never evidence in the first place, same shape as quiktrip/"quick".
        "discount"}

# Not stop words — these are real evidence when the domain agrees. But as a bare Gmail
# `subject:` term they drag in every other account in the same industry, which is how
# MedImpact Healthcare's evidence filled up with GE HealthCare threads. Used only to rank
# subject search terms, never to block a match. Deliberately tight: "realty" and "travel"
# are NOT here, because they are the only distinguishing token some accounts have.
INDUSTRY = {"healthcare", "health", "medical", "insurance", "financial", "bank", "energy",
            "retail", "foods", "brands", "pharma", "labs", "media", "telecom", "wireless",
            "networks", "security", "analytics", "research", "logistics", "stores", "market"}


def match_tokens(slug, account, aliases=()):
    """Tokens that, found in a meeting title or summary, mean it is about this account.

    The slug and the account name ARE split into words -- "blue-yonder" has to match a
    meeting that says "Blue Yonder". An ALIAS is not split, because an alias is a phrase
    someone wrote on purpose and its individual words are not claims about the account.

    Measured 9/17/26: quiktrip carries the aliases "quik trip" and "quick trip".
    Splitting them put the bare word `quick` in its token set, and `quick` matched the
    Wispr meeting "shi/tesla quick precall" -- a Tesla call attributed to QuikTrip. That
    is the dangerous shape of this bug: not a missed match, but a real customer meeting
    filed against a different customer, where `meeting-without-record` would route a
    session to write SE Activity onto the wrong record.

    The INDUSTRY set already guards the same failure for words like "health" and
    "logistics". It cannot guard "quick", and the fix is not a longer stop-list: the
    word was never evidence in the first place.

    Checked against every account in the repo before shipping. Exactly one token set
    changes -- quiktrip loses `quick`, `quik` and `trip`, and keeps `quiktrip`,
    `quick trip`, `quik trip` and `qt`. No other account loses anything.
    """
    toks = set()
    for src in (slug.replace("-", " "), account or ""):
        for w in re.split(r"[^A-Za-z0-9]+", src.lower()):
            if len(w) >= 4 and w not in STOP:
                toks.add(w)
    # aliases are explicit, so honour short ones (AB, CD, 3xk) the length filter would drop
    for al in aliases:
        al = al.strip().lower()
        if al:
            toks.add(al)
    return toks


# Public suffixes seen on customer domains — used only to find the registrable label, so
# "gehealthcare.com" -> "gehealthcare" and a token can never match on "com".
_TLD1 = {"com", "net", "org", "io", "ai", "co", "us", "gov", "edu", "mil", "info", "biz"}
_TLD2 = {"co.uk", "com.au", "co.jp", "co.nz", "com.br", "co.in", "com.mx"}
_INFRA_LABELS = {"www", "mail", "smtp", "mx"}


def domain_labels(domains):
    """['connection.com;tom-is.com'] -> {'connection', 'tom-is', 'tomis'}.

    Public suffix dropped. Hyphenated labels are returned both ways, because account names
    lose the hyphen ("tom-is" vs "tomis")."""
    out = set()
    for chunk in re.split(r"[;,\s]+", " ".join(domains or []).lower()):
        chunk = chunk.strip().strip(".")
        if not chunk:
            continue
        parts = [p for p in chunk.split(".") if p]
        if len(parts) >= 3 and ".".join(parts[-2:]) in _TLD2:
            parts = parts[:-2]
        elif len(parts) >= 2 and (parts[-1] in _TLD1 or len(parts[-1]) <= 3):
            parts = parts[:-1]
        for lab in parts:
            if lab and lab not in _INFRA_LABELS:
                out.add(lab)
                out.add(lab.replace("-", ""))
    return out


def cover_vocab(slug, account, aliases=()):
    """Every word an account owns, including STOP words and 2-3 char fragments.

    Deliberately wider than match_tokens(): "ge" and "digital" are useless as standalone
    evidence but are exactly the pieces needed to account for a whole domain label."""
    out = set()
    for src in (slug.replace("-", " "), account or "", " ".join(aliases)):
        for w in re.split(r"[^A-Za-z0-9]+", (src or "").lower()):
            if len(w) >= 2:
                out.add(w)
    return out


def explicit_tokens(slug, aliases=()):
    """Tokens the repo declared on purpose. These carry a domain match at any length,
    so a short-but-real slug or alias (3xk, TI, GEHC) still matches its own domain."""
    out = {(slug or "").lower().replace("-", "")}
    out |= {w for w in re.split(r"[^A-Za-z0-9]+", (slug or "").lower()) if w}
    out |= {a.strip().lower() for a in aliases if a and a.strip()}
    return {t for t in out if t}


def segmentable(label, vocab):
    """Can `label` be built end-to-end out of this account's own words?

    This is what separates GE HealthCare from MedImpact Healthcare on gehealthcare.com:
    both own the word "healthcare", but only GE can also account for the leading "ge".
    A substring test cannot tell them apart, and the old one did not try."""
    n = len(label)
    reach = [False] * (n + 1)
    reach[0] = True
    for i in range(n):
        if not reach[i]:
            continue
        for j in range(i + 2, n + 1):          # no 1-char segments
            if label[i:j] in vocab:
                reach[j] = True
    return reach[n]


def norm_hay(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower())


def text_hit(tok, hay):
    """Short tokens/aliases must match as WHOLE words — a prefix rule makes 'ti' match
    'time' and 'by' match every sentence. Longer ones allow suffixes. `hay` must already
    be lowercased and punctuation-stripped by norm_hay()."""
    pat = r"\b" + re.escape(tok) + (r"\b" if len(tok) <= 4 else r"")
    return re.search(pat, hay) is not None


def domain_hits(toks, vocab, explicit, domains):
    """Tokens that legitimately match one of these domains.

    A hit requires the account to explain the WHOLE registrable label and to contribute a
    real token to it. The rule this replaces was `tok in " ".join(domains)` — an unanchored
    substring test — so the token "health" matched gehealthcare.com and GE HealthCare
    threads were served as evidence for MedImpact Healthcare, Elevance Health and Centauri
    Health. Because a domain hit outranks every text hit, the wrong account won outright."""
    hits = []
    for lab in domain_labels(domains):
        if not segmentable(lab, vocab):
            continue
        hits.extend(t for t in toks
                    if (len(t) >= 4 or t in explicit)
                    and (t == lab or lab.startswith(t) or lab.endswith(t)))
    return sorted(set(hits))


def build_matcher(idx):
    table = []
    for slug, d in idx.items():
        acct = _acct(d)
        aliases = d.get("aliases") or ()
        table.append((slug, match_tokens(slug, acct, aliases),
                      cover_vocab(slug, acct, aliases), explicit_tokens(slug, aliases)))

    def match(text, domains):
        """Best candidate, not first-in-dict-order. Domain evidence outranks text; among
        text matches, more distinct tokens wins, then the longest token."""
        hay = norm_hay(text)
        best, best_score = "", ()
        for slug, toks, vocab, expl in table:
            if not toks:
                continue
            dhits = domain_hits(toks, vocab, expl, domains)
            hhits = [t for t in toks if text_hit(t, hay)]
            if not (dhits or hhits):
                continue
            score = (1 if dhits else 0, len(dhits or hhits),
                     max(len(t) for t in (dhits or hhits)))
            if score > best_score:
                best, best_score = slug, score
        return best
    return match


# ── SE-activity dates ──────────────────────────────────────────────────────
def first_line(text):
    # The writes ledger stores checkbox fields as JSON booleans, so `text` can be
    # True/False. `False or ""` would also blank a real False, hence the None test.
    if text is None:
        return ""
    return str(text).strip().split("\n")[0].strip()


def entry_date(text):
    """Leading date of the newest SE Activity entry. Handles 8/25/26, 08/17/2026, 2026-03-20."""
    ln = first_line(text)
    m = re.match(r"^[-\s]*(\d{4})-(\d{1,2})-(\d{1,2})", ln)
    if m:
        y, mo, d = (int(x) for x in m.groups())
    else:
        m = re.match(r"^[-\s]*(\d{1,2})/(\d{1,2})/(\d{2,4})", ln)
        if not m:
            return None
        mo, d, y = (int(x) for x in m.groups())
        y += 2000 if y < 100 else 0
    try:
        return datetime(y, mo, d).date()
    except ValueError:
        return None


def latest_entry_by_slug(recs, i2s):
    """slug -> newest dated SE Activity entry across every open opp of that account."""
    out = {}
    for r in recs:
        slug = i2s.get(r["Id"][:15], "")
        d = entry_date(r.get("Sales_Engineer_Overview__c"))
        if slug and d and d > out.get(slug, d):
            out[slug] = d
        elif slug and d:
            out.setdefault(slug, d)
    return out


# The phrase must OPEN the entry body (after the date and initials). Searching the whole
# first line flagged 9/28/26's substantive Novus entry as a placeholder because it said
# "KubeVirt has no change block tracking".
PLACEHOLDER = re.compile(
    r"^(?:[-\u2013\u2014\s]*\d[\d/\-]*\s*[-\u2013\u2014]?\s*(?:[A-Z]{2,3}\s*:)?)?\s*"
    r"(?:no\s+(?:new\s+)?(?:activity|updates?|changes?|progress)\b|nothing\s+to\s+report\b)",
    re.I)


def entry_author(text):
    """Initials on the newest entry, or None. Style 2 ('2026-03-20 — ...') carries no
    initials and is a valid Craig entry, so absence must NOT be read as someone else."""
    ln = first_line(text)
    m = re.match(r"^[-\s]*(?:\d[\d/\-]*)\s*[-\u2013]?\s*([A-Z]{2,3})\s*:", ln)
    return m.group(1) if m else None


# A placeholder is the phrase and little else. "No new activity this week." followed by
# a paragraph of substance is a real entry (Montgomery 118 words, 9/19/26; issue #34).
PLACEHOLDER_TAIL_WORDS = 12


def is_placeholder(text):
    ln = first_line(text)
    m = PLACEHOLDER.search(ln)
    return bool(m) and len(ln[m.end():].split()) <= PLACEHOLDER_TAIL_WORDS


def money(n):
    return f"{int(n):,}" if n else "0"


def mdy(iso):
    """'YYYY-MM-DD' (or a longer SF datetime string) -> 'M/D/YY'. Empty in, empty out --
    an unknown date must never render as today's date."""
    if not iso:
        return ""
    try:
        d = datetime.strptime(iso[:10], "%Y-%m-%d").date()
    except ValueError:
        return iso
    return d.strftime("%-m/%-d/%y")


# ── followups: the "Next:" label inside the newest SE Activity entry ─────────
NEXT_LABEL = re.compile(r"\bnext(?:\s+steps?)?\s*:\s*", re.I)
_MINE_CS = re.compile(r"\bCS\b")
_MINE_CRAIG = re.compile(r"\bCraig\b", re.I)


def trim_word_boundary(text, limit=200):
    """TEXT cut to at most LIMIT chars, breaking at the last whitespace at or before
    the limit rather than mid-word. No whitespace in range -> hard cut at LIMIT."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text.rfind(" ", 0, limit)
    return text[:cut if cut > 0 else limit].rstrip()


def extract_next(entry_text):
    """The text after a `Next:` / `Next steps:` label (case-insensitive) inside
    ENTRY_TEXT -- the newest SE Activity entry ONLY, already isolated by the caller
    via guard.top_entry() -- trimmed to ~200 chars at a word boundary. '' when the
    entry names no next step. Requires the colon: "next meeting is Tuesday" is
    prose, not a label."""
    m = NEXT_LABEL.search(entry_text or "")
    if not m:
        return ""
    return trim_word_boundary(entry_text[m.end():], 200)


def next_names_me(next_text):
    """True when a `Next:` text names Craig by initials (CS, whole word) or by
    first name -- the two forms actually seen in SE Activity entries."""
    return bool(_MINE_CS.search(next_text or "") or _MINE_CRAIG.search(next_text or ""))


# ── commands ───────────────────────────────────────────────────────────────
def cmd_overview(a):
    """No args: live pipeline + aggregates. Principle 8 — content first, not help text."""
    recs = sf_query(
        "SELECT Id,Name,StageName,Amount,CloseDate,SE_Forecast__c,Tech_Risk_Status__c "
        f"FROM Opportunity WHERE {OPEN_WHERE} ORDER BY CloseDate")
    i2s = id_to_slug(opp_index())
    rows, total, risk = [], 0, 0
    for r in recs:
        amt = r.get("Amount") or 0
        total += amt
        fc = r.get("SE_Forecast__c") or ""
        if fc == "At Risk" or "High" in (r.get("Tech_Risk_Status__c") or ""):
            risk += 1
        rows.append({"id": r["Id"][:15], "slug": i2s.get(r["Id"][:15], "-"),
                     "stage": r.get("StageName"), "amt": money(amt),
                     "close": r.get("CloseDate"), "fc": fc})
    emit(f"pipeline se={ME} org={ORG}",
         toon("opps", ["id", "slug", "stage", "amt", "close", "fc"], rows),
         f"\nopen:{len(rows)} value:${money(total)} atRisk:{risk} "
         f"noDir:{sum(1 for r in rows if r['slug'] == '-')}",
         nxt("opp-axi sweep", "opp-axi opp <slug>", "opp-axi cal"))


def cmd_opps(a):
    where = OPEN_WHERE
    if a.at_risk:
        where += " AND (SE_Forecast__c = 'At Risk' OR Tech_Risk_Status__c LIKE '%High%')"
    recs = sf_query(f"SELECT Id,Name,StageName,Amount,CloseDate,SE_Forecast__c,Tech_Risk_Status__c "
                    f"FROM Opportunity WHERE {where} ORDER BY Amount DESC")
    i2s = id_to_slug(opp_index())
    rows = [{"id": r["Id"][:15], "slug": i2s.get(r["Id"][:15], "-"),
             "name": r["Name"] if a.full else r["Name"][:44],
             "stage": r.get("StageName"), "amt": money(r.get("Amount")),
             "close": r.get("CloseDate"), "fc": r.get("SE_Forecast__c"),
             "risk": r.get("Tech_Risk_Status__c")} for r in recs]
    emit(toon("opps", ["id", "slug", "name", "stage", "amt", "close", "fc", "risk"], rows),
         f"\ncount:{len(rows)} value:${money(sum(r.get('Amount') or 0 for r in recs))}",
         nxt("opp-axi opp <slug>", "opp-axi opps --full"))


def cmd_opp(a):
    idx = opp_index()
    slug, oid = resolve(a.ref, idx)
    recs = sf_query(
        "SELECT Id,Name,StageName,Amount,CloseDate,SE_Forecast__c,Tech_Risk_Status__c,"
        "POV_Pass__c,Solution_Validated__c,Hands_on_Eval_Required__c,"
        "Hands_on_Eval_EstStartDate__c,Hands_on_Eval_POV_URL__c,SA_Assignment_Oppty__c,"
        f"Sales_Engineer_Overview__c,Technical_Notes__c FROM Opportunity WHERE Id = '{oid}'")
    if not recs:
        die(f"opp {oid} not found in {ORG}", E_NOTFOUND)
    r = recs[0]
    mine = (r.get("SA_Assignment_Oppty__c") or "") == ME
    act = r.get("Sales_Engineer_Overview__c") or ""
    notes = r.get("Technical_Notes__c") or ""
    shown_act = act if a.full else first_line(act)
    shown_notes = notes if a.full else notes[:300]
    emit(
        toon("opp", ["id", "slug", "stage", "amt", "close", "fc", "risk", "se", "writable"],
             [{"id": r["Id"][:15], "slug": slug, "stage": r.get("StageName"),
               "amt": money(r.get("Amount")), "close": r.get("CloseDate"),
               "fc": r.get("SE_Forecast__c"), "risk": r.get("Tech_Risk_Status__c"),
               "se": r.get("SA_Assignment_Oppty__c"), "writable": mine}]),
        f"name: {r['Name']}",
        toon("pov", ["required", "techWin", "validated", "estStart", "planUrl"],
             [{"required": r.get("Hands_on_Eval_Required__c"), "techWin": r.get("POV_Pass__c"),
               "validated": r.get("Solution_Validated__c"),
               "estStart": r.get("Hands_on_Eval_EstStartDate__c"),
               "planUrl": r.get("Hands_on_Eval_POV_URL__c") or ""}]),
        f"\nactivity.latest: {shown_act or '(empty)'}{size_hint(act, shown_act)}",
        f"notes: {shown_notes or '(empty)'}{size_hint(notes, shown_notes)}",
        "" if mine else f"\nWARNING: SE is '{r.get('SA_Assignment_Oppty__c')}', not {ME} — read-only, do not write.",
        nxt(f"opp-axi opp {slug} --full", f"opp-axi activity {slug} --add \"...\"",
            f"opp-axi rep {slug}") if mine
        else nxt(f"opp-axi opp {slug} --full", f"opp-axi rep {slug}"))


def cmd_sweep(a):
    """Weekly-sweep completeness. Pulls 126KB of SE Activity; shows you ~2KB of first lines.

    Reports four distinct states rather than a single swept/missing flag, because a field
    that is merely non-empty is not the same as a week that was actually worked:
      stale      — newest entry predates the cutoff
      empty      — no parseable entry at all
      other-se   — newest entry carries another SE's initials, so it is not your report
      thin       — swept, but the entry is a placeholder with no substance
    """
    since = (datetime.strptime(a.since, "%Y-%m-%d").date() if a.since
             else (datetime.now().date() - timedelta(days=7)))
    recs = sf_query("SELECT Id,Name,Amount,CloseDate,Sales_Engineer_Overview__c "
                    f"FROM Opportunity WHERE {OPEN_WHERE} ORDER BY CloseDate")
    i2s = id_to_slug(opp_index())
    missing, thin, swept = [], [], 0
    for r in recs:
        act = r.get("Sales_Engineer_Overview__c")
        d, who = entry_date(act), entry_author(act)
        row = {"id": r["Id"][:15], "slug": i2s.get(r["Id"][:15], "-"),
               "amt": money(r.get("Amount")), "close": r.get("CloseDate"),
               "last": d.strftime("%-m/%-d/%y") if d else "none"}
        if not d:
            missing.append({**row, "why": "empty"})
        elif d < since:
            missing.append({**row, "why": "stale"})
        elif who and who != INITIALS:
            missing.append({**row, "why": f"other-se:{who}"})
        else:
            swept += 1
            if is_placeholder(act):
                thin.append({**row, "entry": first_line(act)[:64]})
    total = len(recs)
    cov = round(100 * swept / total) if total else 0
    stamp = today_stamp()

    blocks = [f"sweep since={since} se={ME}",
              toon("missing", ["id", "slug", "amt", "close", "last", "why"], missing),
              toon("thin", ["slug", "last", "entry"], thin)]

    if a.secondary:
        sec = sf_query("SELECT Id,Name,Amount,SA_Assignment_Oppty__c FROM Opportunity "
                       f"WHERE IsClosed=false AND Secondary_Solution_Architect_Assignment__c='{ME}' "
                       f"AND SA_Assignment_Oppty__c!='{ME}'")
        blocks.append(toon("secondary", ["slug", "se", "amt", "name"],
                           [{"slug": i2s.get(x["Id"][:15], "-"),
                             "se": x.get("SA_Assignment_Oppty__c"),
                             "amt": money(x.get("Amount")), "name": x["Name"][:40]}
                            for x in sec]))
        blocks.append("  ^ read-only: not your record. Keep context in OPP.md, never write.")

    if a.closed:
        cl = sf_query("SELECT Id,Name,StageName,CloseDate FROM Opportunity "
                      f"WHERE IsClosed=true AND SA_Assignment_Oppty__c='{ME}' "
                      f"AND CloseDate=LAST_N_DAYS:{a.closed_days} ORDER BY CloseDate DESC")
        blocks.append(toon("closed", ["slug", "stage", "close", "name"],
                           [{"slug": i2s.get(x["Id"][:15], "-"), "stage": x.get("StageName"),
                             "close": x.get("CloseDate"), "name": x["Name"][:40]} for x in cl]))
        blocks.append(f"  ^ closed in {a.closed_days}d — wins may need a tech-win entry, "
                      "losses a post-mortem line.")

    blocks += [f"\nopen:{total} swept:{swept} thin:{len(thin)} missing:{len(missing)} "
               f"coverage:{cov}%",
               nxt("opp-axi evidence <slug>",
                   f'opp-axi activity <slug> --add "..."  # auto-stamps {stamp} {INITIALS}:')
               if missing or thin else nxt("sweep complete")]
    emit(*blocks)


def cmd_activity(a):
    idx = opp_index()
    slug, oid = resolve(a.ref, idx)
    recs = sf_query("SELECT Id,Name,SA_Assignment_Oppty__c,Sales_Engineer_Overview__c "
                    f"FROM Opportunity WHERE Id = '{oid}'")
    if not recs:
        die(f"opp {oid} not found", E_NOTFOUND)
    r = recs[0]
    owner = r.get("SA_Assignment_Oppty__c") or ""
    if owner != ME:
        die(f"refusing write: SE on {slug} is '{owner}', not {ME}. "
            f"Secondary-SE assignment is not write access — keep context in OPP.md.", E_REFUSED)
    text = a.add.strip()
    if not re.match(r"^\d{1,2}/\d{1,2}/\d{2,4}|^\d{4}-\d{2}-\d{2}", text):
        text = f"{today_stamp()} {INITIALS}: {text}"
    existing = r.get("Sales_Engineer_Overview__c") or ""
    stamp = today_stamp()

    hits = guard.lint(text, allow=a.allow)
    if hits:
        die(f"lint blocked: {', '.join(hits)} — pass --allow <rule> to override "
            f"(recorded in the audit log)", E_REFUSED)

    dup = guard.dedupe_top_entry(existing, stamp, INITIALS)
    if dup and not a.amend:
        die(f"{slug} already has a {stamp} {INITIALS}: entry today — pass --amend to "
            f"fold today's entries into one.", E_REFUSED)
    if a.amend and dup:
        new = guard.amend_top_entry(existing, text)
    else:
        new = text + ("\n" + existing if existing else "")
    if len(new) > 100000:
        die("SE Activity would exceed the 100k field limit", E_ERR)

    rec = guard.guarded_patch(oid, slug, "Sales_Engineer_Overview__c", new, existing,
                              reason="activity" + (" --amend" if (a.amend and dup) else ""),
                              allow=a.allow, dry_run=a.dry_run)
    if a.dry_run:
        emit(f"dry-run {slug} {oid}",
             f"would {'amend' if (a.amend and dup) else 'prepend'}: {text}",
             f"len {len(existing)} -> {len(new)}", nxt("re-run without --dry-run"))
        return
    ok = rec["status"] == "verified"
    emit(toon("write", ["opp", "slug", "field", "status", "id"],
              [{"opp": oid[:15], "slug": slug, "field": "Sales_Engineer_Overview__c",
                "status": rec["status"], "id": rec["id"]}]),
         f"{'amended' if (a.amend and dup) else 'prepended'}: {text}",
         "" if ok else "WARNING: readback mismatch — inspect the record.",
         nxt(f"opp-axi opp {slug}", "opp-axi sweep", "opp-axi writes"))
    if not ok:
        sys.exit(E_ERR)


def _self_response(ev):
    """responseStatus of the caller's own attendee entry on EV ('self': true), or
    '' when EV has no attendees list at all (e.g. a solo hold Craig created)."""
    for x in (ev.get("attendees") or []):
        if x.get("self"):
            return x.get("responseStatus") or ""
    return ""


def cmd_cal(a):
    """Calendar normalized to what an SE needs. Raw Google API is ~1.5k tok/event."""
    g = gcli()
    if a.date and a.date not in ("today", "tomorrow"):
        day = datetime.strptime(a.date, "%Y-%m-%d").date()
    else:
        day = now_local().date() + timedelta(days=1 if a.date == "tomorrow" else 0)
    lo, hi = craig_day_bounds(day)
    if g == "gws":
        params = json.dumps({"calendarId": "primary", "timeMin": lo, "timeMax": hi,
                             "singleEvents": True, "orderBy": "startTime"})
        p = _run([g, "calendar", "events", "list", "--params", params])
        items = _parse_json(p.stdout, "calendar").get("items", [])
    else:
        p = _run([g, "calendar", "events", "--from", day.strftime("%Y-%m-%d"),
                  "--to", (day + timedelta(days=1)).strftime("%Y-%m-%d"), "-j"])
        d = _parse_json(p.stdout, "calendar")
        items = d.get("items", d) if isinstance(d, (dict, list)) else []
    match = build_matcher(opp_index())
    rows, jevents = [], []
    for ev in items:
        if (ev.get("status") or "") == "cancelled":
            continue
        my_resp = _self_response(ev)
        if my_resp == "declined":
            continue
        start, end = ev.get("start") or {}, ev.get("end") or {}
        st = start.get("dateTime") or start.get("date") or ""
        en = end.get("dateTime") or end.get("date") or ""
        all_day = "dateTime" not in start
        atts = [x.get("email", "") for x in (ev.get("attendees") or [])]
        ext = sorted({e.split("@")[-1] for e in atts
                      if "@" in e and not e.endswith("spectrocloud.com")})
        summary = ev.get("summary") or ""
        opp = match(summary, ext)
        rows.append({"time": st[11:16] if "T" in st else "all-day",
                     "summary": summary[:52],
                     "n": len(atts), "ext": ";".join(ext[:3]),
                     "opp": opp})
        jevents.append({"start": st, "end": en, "all_day": all_day, "summary": summary,
                        "attendees": len(atts), "ext_domains": ext, "opp": opp,
                        "my_response": my_resp})
    if a.json:
        print(json.dumps({"date": day.strftime("%Y-%m-%d"), "events": jevents}, indent=2))
        return
    ext_rows = [r for r in rows if r["ext"]]
    emit(f"calendar {day.strftime('%Y-%m-%d')}",
         toon("events", ["time", "summary", "n", "ext", "opp"], rows),
         f"\nevents:{len(rows)} customerFacing:{len(ext_rows)} "
         f"matched:{sum(1 for r in rows if r['opp'])}",
         nxt("opp-axi opp <slug>", 'opp-axi mail "subject:X newer_than:2d"'))


def cmd_followups(a):
    """Open opps ranked for a look today, deterministic and explainable.

    One SOQL query, no per-opp fan-out. Every point on the score is a fact an SE
    can check against the record -- this is a checklist, not a model's opinion.
    Only the NEWEST SE Activity entry is read for `next`/`next_mine`, isolated via
    guard.top_entry() (the same boundary `activity --amend` replaces); the rep's
    Next_Steps__c is read the same way rep.py reads it, through rep.parse_next_steps.
    """
    recs = sf_query(
        "SELECT Id,Name,StageName,Amount,CloseDate,SE_Forecast__c,Tech_Risk_Status__c,"
        f"Sales_Engineer_Overview__c,Next_Steps__c FROM Opportunity WHERE {OPEN_WHERE}")
    i2s = id_to_slug(opp_index())
    today = now_local().date()

    scored = []
    for r in recs:
        act = r.get("Sales_Engineer_Overview__c") or ""
        top = guard.top_entry(act) if act else ""
        next_text = extract_next(top)
        next_mine = next_names_me(next_text) if next_text else False
        last = entry_date(act)

        close_raw = r.get("CloseDate") or ""
        close_days = close_d = None
        if close_raw:
            close_d = datetime.strptime(close_raw[:10], "%Y-%m-%d").date()
            close_days = (close_d - today).days

        forecast = r.get("SE_Forecast__c") or ""
        tech_risk = r.get("Tech_Risk_Status__c") or ""

        score, reasons = 0, []
        if close_days is not None and close_days < 0:
            score += 4
            reasons.append(f"close date passed {close_d.strftime('%-m/%-d/%y')}")
        elif close_days is not None and 0 <= close_days <= 14:
            score += 3
            reasons.append(f"closes {close_d.strftime('%-m/%-d/%y')}")
        if next_mine:
            score += 3
            reasons.append("your next step")
        risk_bits = []
        if forecast in ("At Risk", "Needs Attention"):
            risk_bits.append(f"forecast {forecast}")
        if "High" in tech_risk:
            risk_bits.append("tech risk High")
        if risk_bits:
            score += 1
            reasons += risk_bits
        stale = (today - last).days if last else None
        if stale is None or stale > 10:
            score += 1
            reasons.append(f"no SE entry since {last.strftime('%-m/%-d/%y')}" if last
                           else "no SE entry logged")

        if score == 0:
            continue

        entries = rep.parse_next_steps(r.get("Next_Steps__c") or "", (), today)
        rep_next = trim_word_boundary(entries[0]["text"], 200) if entries else ""

        scored.append({
            "slug": i2s.get(r["Id"][:15], "-"), "name": r.get("Name") or "",
            "stage": r.get("StageName") or "", "amount": r.get("Amount") or 0,
            "close": close_raw, "close_days": close_days, "score": score,
            "reasons": reasons, "next": next_text, "next_mine": next_mine,
            "rep_next": rep_next, "last_entry": last.isoformat() if last else None,
        })

    scored.sort(key=lambda x: (-x["score"], -(x["amount"] or 0)))
    total = len(scored)
    shown = scored if a.limit == 0 else scored[:a.limit]

    if a.json:
        print(json.dumps({"today": today.isoformat(), "count": total,
                          "followups": shown}, indent=2))
        return

    rows = [{"slug": x["slug"], "score": x["score"], "close": mdy(x["close"]),
             "reasons": "; ".join(x["reasons"]), "next": x["next"]} for x in shown]
    emit(toon("followups", ["slug", "score", "close", "reasons", "next"], rows),
         f"\ntoday:{today.isoformat()} scored:{total} shown:{len(shown)}",
         nxt("opp-axi opp <slug>", "opp-axi rep <slug>", "opp-axi activity <slug> --add \"...\""))


def cmd_mail(a):
    """Search + headers in ONE shot. format=full is ~20k tok/message; metadata is ~235."""
    g = gcli()
    if g != "gws":
        p = _run([g, "gmail", "search", a.query, "-j"])
        emit(p.stdout.strip()[:4000], nxt("gog path: raw passthrough"))
        return
    p = _run([g, "gmail", "users", "messages", "list",
              "--params", json.dumps({"userId": "me", "q": a.query, "maxResults": a.limit})])
    msgs = _parse_json(p.stdout, "gmail list").get("messages", []) or []
    if not msgs:
        emit(toon("mail", ["date", "from", "subject"], []), f'\nquery: {a.query}',
             nxt("widen the query, e.g. newer_than:7d"))
        return
    fmt = "full" if a.full else "metadata"
    rows = []
    for m in msgs:
        params = {"userId": "me", "id": m["id"], "format": fmt}
        if not a.full:
            params["metadataHeaders"] = ["From", "Subject", "Date"]
        q = _run([g, "gmail", "users", "messages", "get", "--params", json.dumps(params)])
        d = _parse_json(q.stdout, "gmail get")
        h = {x["name"].lower(): x["value"] for x in (d.get("payload") or {}).get("headers", [])}
        # NOT truncated. Every other field on this row is a display string and shortening
        # it costs nothing; an id is an ADDRESS. A 12-character Gmail message id fetches
        # nothing, so a caller holding one has to go around opp-axi entirely -- which is
        # exactly what a session did on 8/28/26: "opp-axi truncates the message IDs. Let
        # me query Gmail directly for the thread." A tool that makes the caller bypass it
        # has failed at the one thing it is for.
        row = {"id": m["id"], "date": (h.get("date") or "")[:16],
               "from": (h.get("from") or "")[:38], "subject": (h.get("subject") or "")[:52],
               "snippet": (d.get("snippet") or "")[:90]}
        if a.full:
            row["snippet"] = (d.get("snippet") or "")[:400]
        rows.append(row)
    emit(toon("mail", ["id", "date", "from", "subject", "snippet"], rows),
         f"\ncount:{len(rows)} query:{a.query} format:{fmt}",
         nxt("opp-axi mail <query> --full", "opp-axi opp <slug>"))


SLUG_DROP = {"inc", "inc.", "llc", "ltd", "corp", "corporation", "co", "company", "companies",
             "holdings", "group", "the", "wholesale", "communications", "enterprise",
             "enterprises", "international", "technologies", "incorporated", "plc", "gmbh"}


def slugify(account):
    """Directory slug from an SF account name, matching the existing dirs' style."""
    words = [w for w in re.split(r"[^A-Za-z0-9']+", (account or "").lower()) if w]
    words = [w.replace("'", "") for w in words if w not in SLUG_DROP]
    return "-".join(words)[:40].strip("-") or "unknown"


def cmd_scaffold(a):
    """Create repo dirs for open opps that have none.

    An opp with no directory is invisible to OPP.md, PIPELINE.md, the domain harvesting in
    `evidence`, and every agent workflow — it exists only in Salesforce.
    """
    recs = sf_query(
        "SELECT Id,Name,AccountId,Account.Name,StageName,Amount,CloseDate,SE_Forecast__c,"
        f"Use_Case_Primary__c FROM Opportunity WHERE {OPEN_WHERE} ORDER BY Amount DESC")
    idx = opp_index()
    have = {o.get("id", "")[:15] for d in idx.values() for o in (d.get("opportunities") or [])}

    by_acct = {}
    for r in recs:
        if r["Id"][:15] in have:
            continue
        acct = (r.get("Account") or {}).get("Name") or re.split(r"\s+-\s+", r["Name"])[0]
        by_acct.setdefault((r.get("AccountId"), acct), []).append(r)

    # An account may already have a dir under a different slug (acme vs acme-health),
    # possibly with an empty opportunities list. Adopt it rather than fragmenting the account.
    by_id, by_name = {}, {}
    for sl, d in idx.items():
        if d.get("account_id"):
            by_id[d["account_id"][:15]] = sl
        an = re.sub(r"[^a-z0-9]", "", (_acct(d) or "").lower())
        if an:
            by_name[an] = sl

    made, updated, skipped = [], [], []
    template = note_template()
    today = datetime.now().strftime("%Y-%m-%d")

    for (acct_id, acct), opps in sorted(by_acct.items(), key=lambda kv: -sum(
            o.get("Amount") or 0 for o in kv[1])):
        prim = max(opps, key=lambda o: o.get("Amount") or 0)
        existing = (by_id.get((acct_id or "")[:15])
                    or by_name.get(re.sub(r"[^a-z0-9]", "", acct.lower())))
        if existing:
            # adopt: append these opps to the dir that already represents this account
            fp = os.path.join(REPO, existing, ".salesforce.json")
            try:
                cur = json.load(open(fp))
            except Exception:
                skipped.append({"slug": existing, "acct": acct[:34], "why": "unreadable json"})
                continue
            cur.setdefault("opportunities", [])
            cur.setdefault("account_id", acct_id)
            known = {o.get("id", "")[:15] for o in cur["opportunities"]}
            add = [o for o in opps if o["Id"][:15] not in known]
            if not add:
                skipped.append({"slug": existing, "acct": acct[:34], "why": "already tracked"})
                continue
            has_primary = any(o.get("primary") for o in cur["opportunities"])
            for o in sorted(add, key=lambda o: -(o.get("Amount") or 0)):
                cur["opportunities"].append({
                    "id": o["Id"], "name": o["Name"], "stage": o.get("StageName"),
                    "close_date": o.get("CloseDate"), "amount": o.get("Amount"),
                    "se_status_assessment": o.get("SE_Forecast__c"),
                    "use_case_primary": o.get("Use_Case_Primary__c"), "status": "open",
                    **({"primary": True} if (o is prim and not has_primary) else {})})
            updated.append({"slug": existing, "acct": acct[:30], "added": len(add),
                            "amt": money(sum(o.get("Amount") or 0 for o in add))})
            if not a.dry_run:
                with open(fp, "w") as f:
                    json.dump(cur, f, indent=2); f.write("\n")
            continue
        slug = slugify(acct)
        d = os.path.join(REPO, slug)
        if os.path.exists(d):
            skipped.append({"slug": slug, "acct": acct[:34], "why": "dir exists, account differs"})
            continue
        sf_json = {
            "account_name": acct, "account_id": acct_id,
            "opportunities": [{
                "id": o["Id"], "name": o["Name"], "stage": o.get("StageName"),
                "close_date": o.get("CloseDate"), "amount": o.get("Amount"),
                "se_status_assessment": o.get("SE_Forecast__c"),
                "use_case_primary": o.get("Use_Case_Primary__c"),
                "status": "open", **({"primary": True} if o is prim else {})}
                for o in sorted(opps, key=lambda o: -(o.get("Amount") or 0))],
        }
        rows = "\n".join(
            f"| {'⭐' if o is prim else ''} | {o['Name']} | {o['Id']} | {o.get('StageName') or ''} "
            f"| Active | {money(o.get('Amount'))} | {o.get('CloseDate') or ''} |"
            for o in sorted(opps, key=lambda o: -(o.get("Amount") or 0)))
        note = (template
                .replace("account:", f"account: {acct}", 1)
                .replace("opp_name:", f"opp_name: \"{prim['Name']}\"", 1)
                .replace("sf_opp_id:", f"sf_opp_id: {prim['Id']}", 1)
                .replace("stage:", f"stage: {prim.get('StageName') or ''}", 1)
                .replace("amount:", f"amount: {prim.get('Amount') or ''}", 1)
                .replace("close_date:", f"close_date: {prim.get('CloseDate') or ''}", 1)
                .replace("use_case:", f"use_case: {prim.get('Use_Case_Primary__c') or ''}", 1)
                .replace("se_status:", f"se_status: {prim.get('SE_Forecast__c') or ''}", 1)
                .replace("updated:", f"updated: {today}", 1)
                .replace("{{ACCOUNT}}", acct)
                .replace("| ⭐ |  |  |  | Active |  |  |", rows)
                .replace("_Current state in 2–3 sentences + the single next action._",
                         f"{acct}: {prim.get('Use_Case_Primary__c') or 'opportunity'}, "
                         f"{prim.get('StageName')}, {money(prim.get('Amount'))}, target close "
                         f"{prim.get('CloseDate')}. Scaffolded from Salesforce {today}; "
                         f"no local engagement docs yet."))
        made.append({"slug": slug, "acct": acct[:30], "opps": len(opps),
                     "amt": money(sum(o.get("Amount") or 0 for o in opps))})
        if a.dry_run:
            continue
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, ".salesforce.json"), "w") as f:
            json.dump(sf_json, f, indent=2); f.write("\n")
        open(os.path.join(d, "CLAUDE.md"), "w").write(
            f"Run `opp-axi brief {slug}` before any work on this account. "
            "Read [OPP.md](OPP.md) only when the brief isn't enough.")
        open(os.path.join(d, "OPP.md"), "w").write(note)

    emit(f"scaffold{' (dry-run)' if a.dry_run else ''} se={ME}",
         toon("created", ["slug", "acct", "opps", "amt"], made),
         toon("adopted", ["slug", "acct", "added", "amt"], updated),
         toon("skipped", ["slug", "acct", "why"], skipped),
         f"\ncreated:{len(made)} adopted:{len(updated)} skipped:{len(skipped)}",
         nxt("python3 automation/gen-pipeline.py", "opp-axi")
         if (made or updated) and not a.dry_run
         else nxt("re-run without --dry-run"))


# ── customer folder in the Customer Success shared drive ───────────────────
def _gws_json(args, params, body=None):
    """One Google CLI verb -> parsed JSON. csfolder calls this; tests fake it."""
    g = gcli()
    if g != "gws":
        die("this needs the gws CLI — gog has no Drive verbs", E_REFUSED)
    cmd = [g] + list(args) + ["--params", json.dumps(params)]
    if body is not None:
        cmd += ["--json", json.dumps(body)]
    d = _parse_json(_run(cmd).stdout, " ".join(args))
    if isinstance(d, dict) and d.get("error"):
        die(f"drive: {(d['error'] or {}).get('message', '')[:200]}")
    return d


def _acct_of(rec):
    return (rec.get("Account") or {}).get("Name") or re.split(r"\s+-\s+", rec.get("Name") or "")[0]


def cmd_folder(a):
    """Is there a customer folder for this opp yet, and what is missing from it.

    SEs are readers on the Customer Success drive, so the folder usually appears
    only after someone else makes it. A missing folder is reported as an ordinary
    state, never an error, so this is safe to re-run until it shows up — then
    --populate copies in just the artifacts that are not there yet.
    """
    if not a.all and not a.ref:
        die("give an opp ref, or --all", E_USAGE)
    if a.all and a.ref:
        die("--all takes no ref", E_USAGE)
    gws, idx = _gws_json, opp_index()
    try:
        customers = csfolder.resolve_customers(gws)
    except csfolder.DriveLayoutError as e:
        die(str(e), E_REFUSED)
    cols = "Id,Name,Account.Name,Hands_on_Eval_POV_URL__c"
    if a.all:
        recs = sf_query(f"SELECT {cols} FROM Opportunity WHERE {OPEN_WHERE} ORDER BY Amount DESC")
    else:
        _, oid = resolve(a.ref, idx)
        recs = sf_query(f"SELECT {cols} FROM Opportunity WHERE Id = '{oid}'")
    if not recs:
        die("no matching opportunity in Salesforce", E_NOTFOUND)

    kids = csfolder.ls(gws, customers)
    rows, actions, gaps = [], [], 0
    for rec in recs:
        acct = _acct_of(rec)
        match, folder = csfolder.folder_match(gws, acct, customers, children=kids)
        if not folder:
            gaps += 1
            rows.append({"acct": acct[:30],
                         "folder": "MISSING" if match == "none" else "AMBIGUOUS",
                         csfolder.VALIDATION_PLAN: "-", csfolder.SUCCESS_PLAN: "-"})
            if match == "ambiguous":
                actions.append({"acct": acct[:22], "kind": "folder", "do": "pick one",
                                "what": "two folders could be this account"})
            continue
        meta = csfolder.get(gws, folder["id"])
        contents = csfolder.ls(gws, folder["id"])
        state = csfolder.required_state(gws, acct, rec.get("Hands_on_Eval_POV_URL__c"),
                                        folder, contents=contents)
        row = {"acct": acct[:30], "folder": folder["name"][:24]}
        for s in state:
            row[s["kind"]] = s["state"]
            if s["state"] == "present":
                continue
            gaps += 1
            if s["state"] == "absent":
                actions.append({"acct": acct[:22], "kind": s["kind"],
                                "do": "write it", "what": s["name"][:46]})
                continue
            if not a.populate:
                actions.append({"acct": acct[:22], "kind": s["kind"],
                                "do": "copy in", "what": s["name"][:46]})
            elif not csfolder.can_write(gws, folder["id"], meta=meta):
                actions.append({"acct": acct[:22], "kind": s["kind"],
                                "do": "REFUSED", "what": "read-only on this folder"})
            else:
                new = csfolder.copy_into(gws, s["id"], folder["id"])
                actions.append({"acct": acct[:22], "kind": s["kind"],
                                "do": "copied", "what": new.get("id", "")[:46]})
        rows.append(row)

    unresolved = sum(1 for x in actions if x["do"] in ("write it", "REFUSED", "copy in"))
    unresolved += sum(1 for r in rows if r["folder"] in ("MISSING", "AMBIGUOUS"))
    emit(f"folder{' (populate)' if a.populate else ''} customers={customers}",
         toon("opps", ["acct", "folder", csfolder.VALIDATION_PLAN, csfolder.SUCCESS_PLAN], rows),
         toon("actions", ["acct", "kind", "do", "what"], actions),
         f"\nopps:{len(rows)} gaps:{gaps} unresolved:{unresolved}",
         nxt("opp-axi folder <ref> --populate") if gaps and not a.populate
         else nxt("opp-axi folder --all"))
    if unresolved:
        sys.exit(E_PARTIAL)


FREEMAIL = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com", "aol.com"}

# Resellers, SIs and alliance vendors. They sit on many unrelated opportunities at once, so
# their domain identifies a route to market, not an account — treating shi.com as Ivanti's
# own domain made every SHI meeting, including Tesla's, look like Ivanti evidence. These are
# never harvested from notes and never learned from a meeting.
#
# This only stops a partner domain standing in for an account's identity. An internal meeting
# about a customer still matches on the customer's name in the title, which is where it
# belongs. And if a partner is itself an opportunity, its own dir matches its own domain
# through the normal token path — this list does not block that.
#
# Override with OPP_PARTNER_DOMAINS (comma-separated) to add or replace.
PARTNER_DOMAINS = {
    # resellers / distributors
    "shi.com", "cdw.com", "softwareone.com", "wwt.com", "gdt.com", "insight.com",
    "connection.com", "presidio.com", "ahead.com", "sirius.com", "computacenter.com",
    "eplus.com", "trace3.com", "optiv.com", "carahsoft.com",
    # SIs / consultancies
    "deloitte.com", "accenture.com", "infosys.com", "wipro.com", "capgemini.com",
    "kyndryl.com", "hcltech.com", "tcs.com",
    # alliance / hardware / software vendors we co-sell with
    "purestorage.com", "portworx.com", "amd.com", "nvidia.com", "intel.com",
    "supermicro.com", "lenovo.com", "dell.com", "hpe.com", "netapp.com", "arista.com",
    "snuc.com", "everpuredata.com",
}
if os.environ.get("OPP_PARTNER_DOMAINS"):
    _p = {d.strip().lower() for d in os.environ["OPP_PARTNER_DOMAINS"].split(",") if d.strip()}
    PARTNER_DOMAINS = _p if os.environ.get("OPP_PARTNER_DOMAINS_REPLACE") else PARTNER_DOMAINS | _p
SKIP_DIRS = {".git", "node_modules", "site", ".terraform", "__pycache__", ".venv"}

# Where loop/mail-probe.py (ai-lawnmower) saves an attachment a customer emailed in.
# Gitignored in customer-opportunities: the raw file is theirs and carries their
# license keys and serials. Its one job here is to mark a file as CUSTOMER-sent,
# which the rest of the opp directory cannot tell you.
MAIL_INBOX = "mail-inbox"


def known_domains(slug):
    """Customer email domains harvested from the opp's own notes — catches domains
    that share no tokens with the account name (blue-widget -> bwtrading.com).

    Partner domains are skipped: a reseller's address in the notes means they are on the
    deal, not that the deal is theirs, and adopting it pulls in every other opportunity
    that partner touches."""
    doms = set()
    for fn in ("OPP.md", ".salesforce.json", "CLAUDE.md"):
        fp = os.path.join(REPO, slug, fn)
        if not os.path.exists(fp):
            continue
        try:
            txt = open(fp, errors="ignore").read()
        except OSError:
            continue
        for m in re.finditer(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})", txt):
            d = m.group(1).lower().rstrip(".")
            if d.endswith("spectrocloud.com") or d in FREEMAIL or d in PARTNER_DOMAINS:
                continue
            doms.add(d)
    return doms


def cal_range(g, lo, hi):
    """Calendar events across a date range in ONE call, not one per day."""
    if g == "gws":
        params = json.dumps({"calendarId": "primary", "timeMin": lo + "T00:00:00Z",
                             "timeMax": hi + "T00:00:00Z", "singleEvents": True,
                             "orderBy": "startTime"})
        p = _run([g, "calendar", "events", "list", "--params", params], 240)
        return _parse_json(p.stdout, "calendar").get("items", []) or []
    p = _run([g, "calendar", "events", "--from", lo, "--to", hi, "-j"], 240)
    d = _parse_json(p.stdout, "calendar")
    return (d.get("items", []) if isinstance(d, dict) else d) or []


def gmail_search(g, q, limit, snip=110):
    """One list + one metadata get per hit. Never format=full (~20k tok/message)."""
    p = _run([g, "gmail", "users", "messages", "list",
              "--params", json.dumps({"userId": "me", "q": q, "maxResults": limit})], 240)
    msgs = _parse_json(p.stdout, "gmail list").get("messages", []) or []
    out = []
    for m in msgs:
        gp = {"userId": "me", "id": m["id"], "format": "metadata",
              "metadataHeaders": ["From", "Subject", "Date"]}
        r = _run([g, "gmail", "users", "messages", "get", "--params", json.dumps(gp)], 240)
        d = _parse_json(r.stdout, "gmail get")
        h = {x["name"].lower(): x["value"] for x in (d.get("payload") or {}).get("headers", [])}
        try:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(h.get("date") or "").strftime("%m-%d")
        except Exception:
            dt = (h.get("date") or "")[5:11].strip()
        out.append({"id": m["id"][:12], "date": dt,
                    "from": (h.get("from") or "")[:38], "subject": (h.get("subject") or "")[:56],
                    "snippet": " ".join((d.get("snippet") or "").split())[:snip]})
    return out


def wispr_load():
    """Wispr meetings from the local cache. Wispr sunsetted API export, so the cache is
    filled by /wispr-sync (MCP, once) and read here over CLI — MCP never sits in the hot path.
    The cache lives OUTSIDE the repo: transcripts are verbatim customer speech."""
    fp = os.path.join(WISPR_DIR, "meetings.jsonl")
    recs = []
    if os.path.exists(fp):
        for ln in open(fp, errors="ignore"):
            ln = ln.strip()
            if not ln:
                continue
            try:
                recs.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
    meta = {}
    mp = os.path.join(WISPR_DIR, "meta.json")
    if os.path.exists(mp):
        try:
            meta = json.load(open(mp))
        except Exception:
            meta = {}
    return recs, meta


def note_template():
    """The OPP.md seed. Ships inside the package so the tool no longer needs a file
    in the data repo to scaffold one."""
    try:
        from importlib.resources import files
        return files("opp_axi").joinpath("templates/opp-note-template.md").read_text()
    except Exception:
        return ""


def wispr_state(recs, meta):
    """off | ok | stale | absent. `absent` and `ok`-with-no-matches are different facts."""
    if not WISPR_ENABLED:
        return "off"
    if not (meta or {}).get("last_sync"):
        return "absent"
    if wispr_sync_ts(meta)[0] is None:
        return "absent"
    return "stale" if wispr_staleness(meta) else "ok"


def wispr_line(recs, meta, window_end=None):
    """One line describing the wispr source, and a ledger entry when it is a real gap.

    Returns None when wispr is healthy and has nothing to say."""
    st = wispr_state(recs, meta)
    if st == "off":
        return "wispr: disabled (OPP_WISPR=off) — meetings were not searched"
    if st == "absent":
        return gap("wispr", "cache never synced — meetings were NOT searched",
                   "run /wispr-sync in a Claude session, or set OPP_WISPR=off")
    if st == "stale":
        w = wispr_staleness(meta, window_end)
        if w:
            _GAPS.append({"source": "wispr", "reason": "cache stale or partial",
                          "fix": "/wispr-sync"})
        return w
    return None


def wispr_sync_ts(meta):
    """last_sync as a datetime. Tolerates a bare YYYY-MM-DD (legacy) by treating it as
    that day's START — a date-only stamp cannot prove it covers that day's meetings."""
    ls = (meta or {}).get("last_sync")
    if not ls:
        return None, None
    try:
        if len(ls) <= 10:
            return datetime.strptime(ls[:10], "%Y-%m-%d"), True   # date-only: assume 00:00
        return datetime.fromisoformat(ls.replace("Z", "+00:00")).replace(tzinfo=None), False
    except ValueError:
        return None, None


def wispr_window_end(window_end, now):
    """The end of the window being asked about, as a naive datetime no later than now.

    Callers pass a `date` — `evidence` hands over its exclusive calendar bound (tomorrow) —
    and comparing that to a datetime raises TypeError, which crashed `evidence` exactly when
    the cache was partial. A date is that day's 00:00, same as a date-only last_sync."""
    end = window_end or now
    if not isinstance(end, datetime):
        end = datetime.combine(end, datetime.min.time())
    end = end.replace(tzinfo=None)
    return min(end, now)


def wispr_staleness(meta, window_end=None):
    """Loud warning beats a silent miss: a stale cache looks exactly like a quiet week.

    Day granularity is not enough. A sync at 12:00 and a meeting that ends at 20:30 the SAME
    day leaves the meeting uncached while the cache still reads "synced today" — which is
    exactly how a real meeting gets reported as having no record. So compare the sync
    TIMESTAMP against the end of the window being asked about, not calendar days.
    """
    ls = (meta or {}).get("last_sync")
    if not ls:
        return "wispr cache: NEVER SYNCED — run /wispr-sync (meetings not searched)"
    ts, date_only = wispr_sync_ts(meta)
    if ts is None:
        return "wispr cache: unreadable last_sync — run /wispr-sync"

    now = datetime.now()
    end = wispr_window_end(window_end, now)

    age_days = (now.date() - ts.date()).days
    if age_days > WISPR_STALE_DAYS:
        return (f"wispr cache: STALE ({age_days}d old, last sync {ts.date()}) — meetings since "
                f"then are MISSING. Run /wispr-sync before trusting a quiet result.")

    # The gap that day-granularity misses: the window extends past the sync instant.
    gap_h = (end - ts).total_seconds() / 3600.0
    if gap_h > WISPR_GAP_HOURS:
        stamp = ts.strftime("%Y-%m-%d") if date_only else ts.strftime("%Y-%m-%d %H:%M")
        hint = " (date-only stamp — treated as 00:00; re-sync to record the time)" if date_only else ""
        return (f"wispr cache: PARTIAL — synced {stamp}{hint}, but you are asking through "
                f"{end.strftime('%Y-%m-%d %H:%M')}, a {gap_h:.0f}h gap. Meetings that ENDED in "
                f"that gap are NOT cached. A miss here is NOT evidence a meeting went unrecorded "
                f"— run /wispr-sync first.")
    return None


def wispr_freshness(meta, window_end=None):
    """Cache freshness as a fixed enum a caller can branch on, instead of grepping a
    sentence: off | absent | stale | partial | ok. Same status vocabulary `doctor` already
    uses for this connector (see _probe_wispr), plus `partial` — the case wispr_state()
    collapses into "stale": the cache is fresh enough by whole days, but the window being
    asked about extends past the sync instant, same rule as wispr_staleness() above.

    Returns (status, detail) where `detail` is a short human reason, "" when status is ok.
    """
    if not WISPR_ENABLED:
        return "off", "OPP_WISPR=off — meetings deliberately not searched"
    ls = (meta or {}).get("last_sync")
    if not ls:
        return "absent", "cache never synced — meetings were NOT searched"
    ts, date_only = wispr_sync_ts(meta)
    if ts is None:
        return "absent", "unreadable last_sync — run /wispr-sync"

    now = datetime.now()
    end = wispr_window_end(window_end, now)

    age_days = (now.date() - ts.date()).days
    if age_days > WISPR_STALE_DAYS:
        return "stale", f"{age_days}d old, last sync {ts.date()}"

    gap_h = (end - ts).total_seconds() / 3600.0
    if gap_h > WISPR_GAP_HOURS:
        stamp = ts.strftime("%Y-%m-%d") if date_only else ts.strftime("%Y-%m-%d %H:%M")
        return "partial", f"synced {stamp}, asked through {end.strftime('%Y-%m-%d %H:%M')} ({gap_h:.0f}h gap)"
    return "ok", ""


def _internal_email(e):
    d = e.rsplit("@", 1)[-1].lower()
    return any(d == x or d.endswith("." + x) for x in INTERNAL_DOMAINS)


def wispr_internal_names(recs):
    """Names seen anywhere in the cache with an internal email. Wispr's Zoom-side
    participants often arrive as a bare name; a name we have seen on a spectrocloud.com
    calendar invite is a colleague."""
    out = set()
    for m in recs:
        for p in m.get("participants") or ():
            if any(_internal_email(e) for e in p.get("emails") or ()):
                out.add((p.get("name") or "").strip().lower())
    out.discard("")
    return out


def wispr_is_internal(m, known):
    """True only when the meeting is PROVABLY internal: at least one other participant,
    and every one of them either has only internal emails or is a name `known` to be a
    colleague. A participant with an external email, or an unknown name with no email,
    makes it not-internal.

    `participants` comes from /wispr-sync (get_meeting_participants_enriched). A record
    without the key predates that field; it is never called internal, so an old cache
    matches exactly as before. Wispr's own `relationship` is not used: Craig's Wispr login
    is a gmail.com address, so it labels every colleague `external`.

    Without this, matching on title + summary sent internal 1:1s to customer opps
    (Craig / Matt touchpoint -> optum, Brad / Craig sync -> blue-yonder) and
    `meeting-without-record` routed sessions to log a customer call that never happened."""
    ps = m.get("participants")
    if not ps:
        return False
    for p in ps:
        emails = [e for e in p.get("emails") or () if "@" in e]
        if emails:
            if not all(_internal_email(e) for e in emails):
                return False
        elif (p.get("name") or "").strip().lower() not in known:
            return False
    return True


# ── whose meeting is it ────────────────────────────────────────────────────
#
# One rule decides whether a Wispr meeting is about an account, and `evidence` and `triage`
# both go through it (wispr_match), so they cannot disagree.
#
# Measured 10/3/26: `triage --push` filed meeting-without-record for woven three times in 75
# minutes. "Woven by Toyota" and "Toyota Material Handling North America" both own the word
# "toyota", so every Toyota call matched toyota, tmhna AND woven. The woven session rejected
# it (the transcript never says Woven), wrote no SE Activity, and the finding came back 30
# minutes after the item closed. Sessions then started writing "not a Woven meeting" entries
# into Salesforce just to make it stop.
PORTFOLIO_ACCOUNTS = 3     # a meeting about this many accounts is a pipeline review


def _account_key(slug, d):
    """The unit "distinct accounts" is counted in: the normalized account name. Two slugs of
    one account are one account. An index entry with no account name stands alone."""
    return norm_hay(_acct(d)).strip() or slug


def ambiguous_tokens(idx):
    """Tokens in the match_tokens() of two or more DISTINCT accounts.

    "toyota" is one: Toyota North America, Toyota Material Handling and Woven by Toyota all
    carry it. A word several accounts own is not evidence for any one of them."""
    owners = {}
    for slug, d in idx.items():
        key = _account_key(slug, d)
        for t in match_tokens(slug, _acct(d), d.get("aliases") or ()):
            owners.setdefault(t, set()).add(key)
    return frozenset(t for t, accts in owners.items() if len(accts) > 1)


def colleague_only(m, known):
    """A record WITHOUT `participants` whose attendee names, the owner aside, are all names
    `known` to be colleagues.

    It cannot be called internal: a customer call with a colleague-only attendee list is
    ordinary (Teradata monthly, Emerson, Elo, the Aunalytics standup all read that way), and
    treating it as internal hid them. But its SUMMARY cannot speak for one account either,
    because an internal pipeline review names every deal it covered. So only the title does.
    Measured 10/5/26: "Craig/Team Speed Target Opp Weekly" (a pipeline review) was
    attributed to tesla, toyota and woven on its summary alone.

    An empty attendee list is a missing list, not a list of colleagues."""
    if m.get("participants"):
        return False
    others = {str(a).strip().lower() for a in (m.get("attendees") or ())}
    others.discard("")
    others.discard(OWNER_NAME)
    return bool(others) and others <= known


def owned_hits(hits, toks, ambiguous=frozenset(), explicit=frozenset()):
    """HITS, if they are evidence for the account owning TOKS; else empty.

    A hit needs a token no other account owns (`ambiguous`), or one the repo declared on
    purpose (`explicit`: slug or alias), or EVERY non-industry token of the account. The
    last clause keeps toyota = {toyota} matching a Toyota meeting, while tmhna = {tmhna,
    toyota, material, handling} needs more than the word "toyota" (issue #33)."""
    hits, toks = set(hits), set(toks)
    if hits - ambiguous or hits & explicit or (hits and toks - INDUSTRY <= hits):
        return hits
    return set()


def cal_matches(events, toks, vocab, expl, doms, ambiguous=frozenset()):
    """Calendar events that are about this account, and the domains they teach.

    Match on a known domain first, else on a name token in the title. Returns
    (rows, doms) where doms is the input set plus what domain-matched events taught."""
    doms = set(doms)
    rows = []
    for ev in events:
        if (ev.get("status") or "") == "cancelled":
            continue
        summary = ev.get("summary") or ""
        atts = [x.get("email", "") for x in (ev.get("attendees") or [])]
        ext = sorted({e.split("@")[-1].lower() for e in atts
                      if "@" in e and not e.split("@")[-1].lower().endswith("spectrocloud.com")})
        # A domain hit on a word another account also owns is not evidence. tmhna owns
        # "toyota" through its account name, so toyota.com matched, was learned, and pulled
        # every TMNA thread into tmhna's evidence (16 of 16 signals, 9/19/26; issue #33).
        by_dom = any(d in ext for d in doms) or bool(
            owned_hits(domain_hits(toks, vocab, expl, ext), toks, ambiguous, expl))
        # Title matching is anchored now (`t in summary` matched "health" inside
        # "HealthCare"), and a title hit on an industry word alone is not evidence: every
        # account in the sector owns it. "Centauri Health Solutions" is not an Elevance
        # Health meeting. Nor is a hit on a word another account owns.
        title_toks = {t for t in toks if text_hit(t, norm_hay(summary))} - INDUSTRY
        by_tok = bool(owned_hits(title_toks, toks, ambiguous))
        if not (by_dom or by_tok):
            continue
        # Learn ONLY from domain evidence. Learning from a title match is what turned one
        # loose row into a contaminated set: a single surname or industry word matched,
        # its attendees' domains were adopted as the account's own, and every later meeting
        # on those domains then matched by_dom — and the poisoned domains went on to drive
        # the Gmail query too.
        if by_dom:
            # Learn customer domains only. A partner on the invite is a route to market, not
            # the account — learning shi.com here is what made Tesla's SHI call read as Ivanti.
            doms |= {d for d in ext if d not in FREEMAIL and d not in PARTNER_DOMAINS}
        st = (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date") or ""
        rows.append({"date": st[5:10], "summary": summary[:50],
                     "n": len(atts), "ext": ";".join(ext[:3])})
    return rows, doms


def meeting_hits(m, toks, ambiguous=frozenset(), known=frozenset()):
    """The tokens that make Wispr meeting M about the account owning TOKS; empty when it is not.

    The one place the rule lives.
      * Text: title and summary, except a colleague-only record, which is read by its title.
      * An industry word alone is no evidence. Elevance Health matched a summary that said
        "running healthy" because "health" is >4 chars and the match is suffix-tolerant.
      * A hit needs a token no other account owns (`ambiguous`), unless EVERY non-industry
        token of the account hit. The second clause keeps toyota = {toyota} matching a Toyota
        meeting, while woven = {woven, toyota} needs the word "woven".
    """
    text = m.get("title") or ""
    if not colleague_only(m, known):
        text += " " + (m.get("summary") or "")
    hay = norm_hay(text)
    toks = set(toks)
    hits = {t for t in toks if text_hit(t, hay)} - INDUSTRY
    return owned_hits(hits, toks, ambiguous)


def meeting_key(m):
    """First 8 hex chars of a Wispr id: the handle OPP.md notes and findings cite, as in
    `Wispr 8f107d00`. A record with no usable id gets a stable stand-in, so two of them never
    share an empty key. Takes a cache record or a wispr_match row."""
    wid = (m.get("id") or "")[:8].lower()
    if re.fullmatch(r"[0-9a-f]{8}", wid):
        return wid
    seed = f"{m.get('title') or ''}|{m.get('start') or ''}"
    return hashlib.sha1(seed.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]


def wispr_match(recs, toks, since, limit, snip, ambiguous=frozenset()):
    """Cached meetings about the account that owns TOKS, newest first. `limit` None means all.
    Rows carry the record's full `id` and `start` beside the columns `evidence` prints."""
    rows = []
    lo = since.strftime("%Y-%m-%d")
    known = wispr_internal_names(recs)
    for m in recs:
        st = (m.get("start") or "")[:10]
        if not st or st < lo:
            continue
        if wispr_is_internal(m, known):
            continue
        if not meeting_hits(m, toks, ambiguous, known):
            continue
        rows.append({"date": st[5:], "title": (m.get("title") or "")[:44],
                     "n": len(m.get("attendees") or []),
                     "summary": " ".join((m.get("summary") or "").split())[:snip],
                     "id": m.get("id") or "", "start": m.get("start") or ""})
    rows.sort(key=lambda r: r["start"], reverse=True)
    return rows[:limit]


class Attribution:
    """Who each Wispr meeting is about, across the whole opp index. Built once per run."""

    def __init__(self, idx, recs):
        self.known = wispr_internal_names(recs)
        self.ambiguous = ambiguous_tokens(idx)
        self.by_id = {m["id"]: m for m in recs if m.get("id")}
        self._toks = {s: match_tokens(s, _acct(d), d.get("aliases") or ()) for s, d in idx.items()}
        self._key = {s: _account_key(s, d) for s, d in idx.items()}
        self._accounts = {}

    def accounts(self, m):
        """The distinct accounts meeting M is about. An internal meeting is about none."""
        k = m.get("id") or id(m)
        if k not in self._accounts:
            self._accounts[k] = set() if wispr_is_internal(m, self.known) else {
                self._key[s] for s, t in self._toks.items()
                if meeting_hits(m, t, self.ambiguous, self.known)}
        return self._accounts[k]


class OppNotes:
    """<slug>/OPP.md as the opp repo has it, to ask "was this meeting already looked at".

    The working tree is read AND origin/main (`git show`, never a fetch), unioned. The
    checkout triage runs from can lag the notes a session already merged, and a lagging
    checkout reads as "not handled" and re-files. A slug with no OPP.md has no handled
    meetings."""

    def __init__(self):
        self._text = {}
        self._has_ref = None

    def _origin_main(self):
        if self._has_ref is None:
            try:
                p = subprocess.run(["git", "-C", REPO, "rev-parse", "--verify", "--quiet", "origin/main"],
                                   capture_output=True, text=True, timeout=15)
                self._has_ref = p.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                self._has_ref = False
        return self._has_ref

    def text(self, slug):
        if slug not in self._text:
            parts = []
            try:
                with open(os.path.join(REPO, slug, "OPP.md"), encoding="utf-8", errors="replace") as fh:
                    parts.append(fh.read())
            except OSError:
                pass
            if self._origin_main():
                try:
                    p = subprocess.run(["git", "-C", REPO, "show", f"origin/main:./{slug}/OPP.md"],
                                       capture_output=True, text=True, errors="replace", timeout=15)
                    if p.returncode == 0:
                        parts.append(p.stdout)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            self._text[slug] = "\n".join(parts)
        return self._text[slug]

    def cites(self, slug, wid):
        """Does OPP.md name this meeting? Case-insensitive, whole-word: `Wispr 8f107d00`
        counts, a longer hex run that merely starts with it does not."""
        return re.search(r"\b" + re.escape(wid) + r"\b", self.text(slug), re.I) is not None


def unrecorded_meetings(rows, slug, attrib, notes):
    """Of the wispr_match ROWS attributed to SLUG, the ones that still call for a session.

    Dropped: a meeting attributed to PORTFOLIO_ACCOUNTS or more accounts (a pipeline review is
    not anyone's customer meeting), and one OPP.md already cites (a session looked at it).
    Both apply to meeting-without-record only; thin-sweep-entry keeps the full list."""
    out = []
    for r in rows:
        m = attrib.by_id.get(r["id"])
        if m is not None and len(attrib.accounts(m)) >= PORTFOLIO_ACCOUNTS:
            continue
        if notes.cites(slug, meeting_key(r)):
            continue
        out.append(r)
    return out


def meeting_detail(rows, limit=3):
    """`Wispr 8f107d00 9/28 <title>` for each of the newest LIMIT rows, joined by `; `."""
    out = []
    for r in rows[:limit]:
        try:
            d = datetime.strptime(r["start"][:10], "%Y-%m-%d")
            when = f"{d.month}/{d.day}"
        except ValueError:
            when = "?"
        out.append(f"Wispr {meeting_key(r)} {when}" + (f" {r['title']}" if r["title"] else ""))
    return "; ".join(out)


def detail_evidence(detail):
    """`detail:<12 hex>`: the evidence key of every finding that has no better one."""
    norm = " ".join((detail or "").split())
    return "detail:" + hashlib.sha1(norm.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]


def _cmd_wispr_json(a, recs, meta):
    """`wispr --json` — same gap/exit-code contract as the human path (wispr_line() below
    still records the ledger entry that drives E_PARTIAL in main()), machine-readable.

    FIELDS a caller can branch on instead of grepping a sentence:
      cache.status     — off | absent | stale | partial | ok  (see wispr_freshness())
      cache.last_sync  — raw last_sync string from the cache, or null if never synced
      window           — the query window this run asked over
    """
    wispr_line(recs, meta)          # side effect only: records the gap ledger entry
    st = wispr_state(recs, meta)
    since = (datetime.strptime(a.since, "%Y-%m-%d").date() if a.since
             else datetime.now().date() - timedelta(days=a.days))
    status, detail = wispr_freshness(meta)
    cache = {"status": status, "last_sync": (meta or {}).get("last_sync"),
             "cached_count": len(recs), "detail": detail}
    window = {"since": since.isoformat(), "days": a.days if not a.since else None}
    base = {"version": __version__, "window": window, "cache": cache}

    if st in ("off", "absent") or not recs:
        print(json.dumps({**base, "meetings": [],
                          "counts": {"meetings": 0, "matched": 0, "unmatched": 0}}, indent=2))
        return

    idx = opp_index()
    match = build_matcher(idx)
    known = wispr_internal_names(recs)
    rows, unmatched, internal = [], 0, 0
    for m in sorted(recs, key=lambda r: r.get("start") or "", reverse=True):
        mst = (m.get("start") or "")[:10]
        if not mst or mst < since.strftime("%Y-%m-%d"):
            continue
        is_int = wispr_is_internal(m, known)
        slug = None if is_int else match(
            (m.get("title") or "") + " " + (m.get("summary") or "")[:200], [])
        if is_int:
            internal += 1
        elif not slug:
            unmatched += 1
        rows.append({"date": mst, "title": m.get("title") or "",
                     "n": len(m.get("attendees") or []), "opp": slug, "internal": is_int})
    print(json.dumps({**base, "meetings": rows,
                      "counts": {"meetings": len(rows),
                                 "matched": len(rows) - unmatched - internal,
                                 "unmatched": unmatched, "internal": internal}}, indent=2))


def cmd_wispr(a):
    recs, meta = wispr_load()
    if getattr(a, "json", False):
        return _cmd_wispr_json(a, recs, meta)
    line = wispr_line(recs, meta)
    st = wispr_state(recs, meta)
    if st in ("off", "absent"):
        # NOT "wispr[0]: (none)". An empty table is a claim that there were no
        # meetings; this is an admission that nobody looked.
        emit(line, nxt("opp-axi doctor") if st == "off" else
             nxt("run /wispr-sync in a Claude session", "OPP_WISPR=off to stop asking"))
        return
    if not recs:
        emit("wispr[0]{date,title,opp}: (none)  # cache synced "
             f"{(meta or {}).get('last_sync', '?')[:10]}, genuinely empty",
             f"\n{line}" if line else "", nxt("opp-axi evidence <slug>"))
        return
    idx = opp_index()
    match = build_matcher(idx)
    since = (datetime.strptime(a.since, "%Y-%m-%d").date() if a.since
             else datetime.now().date() - timedelta(days=a.days))
    known = wispr_internal_names(recs)
    rows, unmatched, internal = [], 0, 0
    for m in sorted(recs, key=lambda r: r.get("start") or "", reverse=True):
        st = (m.get("start") or "")[:10]
        if not st or st < since.strftime("%Y-%m-%d"):
            continue
        if wispr_is_internal(m, known):
            internal += 1
            slug = "(internal)"
        else:
            slug = match((m.get("title") or "") + " " + (m.get("summary") or "")[:200], [])
            if not slug:
                unmatched += 1
        rows.append({"date": st[5:], "title": (m.get("title") or "")[:48],
                     "n": len(m.get("attendees") or []), "opp": slug or "-"})
    emit(f"wispr since={since} cached={len(recs)} last_sync={(meta or {}).get('last_sync','?')[:10]}",
         toon("meetings", ["date", "title", "n", "opp"], rows),
         f"\nmeetings:{len(rows)} matched:{len(rows) - unmatched - internal} "
         f"unmatched:{unmatched} internal:{internal}",
         f"\n{line}" if line else "",
         nxt("opp-axi evidence <slug>", "/wispr-sync to refresh"))


def cmd_evidence(a):
    """What actually happened on an opp — calendar + Zoom recaps + mail + repo activity.

    sweep says WHICH opps need an entry; this says WHAT it should say. Sources are all
    CLI-reachable (gws), so no MCP is involved. Slack and Wispr Flow are NOT covered.
    """
    idx = opp_index()
    slug, oid = resolve(a.ref, idx)
    since = (datetime.strptime(a.since, "%Y-%m-%d").date() if a.since
             else datetime.now().date() - timedelta(days=a.days))
    hi = datetime.now().date() + timedelta(days=1)
    g = gcli()
    if slug in idx:
        _al = idx[slug].get("aliases") or ()
        toks = match_tokens(slug, _acct(idx[slug]), _al)
        vocab = cover_vocab(slug, _acct(idx[slug]), _al)
        expl = explicit_tokens(slug, _al)
        doms = known_domains(slug)
    else:
        # no repo dir (18 of your open opps): fall back to the SF opp Name's account part
        recs = sf_query(f"SELECT Name FROM Opportunity WHERE Id = '{oid}'")
        nm = (recs[0]["Name"] if recs else "")
        slug = re.split(r"\s+-\s+", nm)[0].strip() or oid[:15]
        toks, doms = match_tokens("", slug), set()
        vocab, expl = cover_vocab("", slug), explicit_tokens(slug)
    if not toks and not doms:
        die(f"no name tokens or known domains for {a.ref} — cannot match evidence safely. "
            f"Scaffold a dir with /new-opp, or pass a slug.", E_NOTFOUND)

    # ── calendar: match on known domain first, else on a name token in the title.
    #    A domain-matched event teaches us new customer domains for the mail query below.
    amb = ambiguous_tokens(idx)
    cal_rows, doms = cal_matches(
        cal_range(g, since.strftime("%Y-%m-%d"), hi.strftime("%Y-%m-%d")),
        toks, vocab, expl, doms, amb)

    after = since.strftime("%Y/%m/%d")
    dl = sorted(doms)[:4]

    # ── Zoom AI Companion recaps: they arrive as email, so gws reaches them.
    zoom_rows = []
    for m in gmail_search(g, f'from:no-reply@zoom.us after:{after}', a.limit, snip=200):
        subj = m["subject"].lower()
        if not owned_hits({t for t in toks if text_hit(t, norm_hay(subj))}, toks, amb):
            continue
        zoom_rows.append({"date": m["date"], "subject": m["subject"], "recap": m["snippet"]})

    # ── customer mail
    mail_rows = []
    if dl or toks:
        # Search on distinctive tokens only. An industry word as a bare `subject:` term
        # returns every account in the sector — `subject:healthcare` is what filled
        # MedImpact's evidence with GE HealthCare threads. Fall back to one only if the
        # account genuinely has nothing else.
        # A word another account owns ("toyota" for woven and tmhna) is a poor subject
        # term for the same reason.
        distinct = ([t for t in toks if t not in INDUSTRY and t not in amb]
                    or [t for t in toks if t not in INDUSTRY])
        subj_toks = sorted(distinct or toks, key=lambda t: (-len(t), t))[:2]
        terms = [f"from:{d} OR to:{d}" for d in dl] +                 [f'subject:{t}' for t in subj_toks]
        q = (f'after:{after} ({" OR ".join(terms)}) -from:no-reply@zoom.us '
             '-subject:"Invitation:" -subject:"Canceled:" -subject:"Cancelled:" '
             '-subject:"Accepted:" -subject:"Declined:" -subject:"Updated invitation"')
        seen = set()
        for m in gmail_search(g, q, a.limit):
            k = (m["date"], m["from"], m["subject"], m["snippet"][:60])
            if k in seen:            # thread replies often share an identical snippet head
                continue
            seen.add(k)
            mail_rows.append({"date": m["date"], "from": m["from"],
                              "subject": m["subject"], "snippet": m["snippet"]})

    # ── repo activity
    repo_rows = []
    base = os.path.join(REPO, slug)
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            fp = os.path.join(root, fn)
            try:
                mt = datetime.fromtimestamp(os.path.getmtime(fp)).date()
            except OSError:
                continue
            if mt >= since:
                repo_rows.append({"mtime": mt.strftime("%m-%d"),
                                  "path": os.path.relpath(fp, REPO)})
    repo_rows.sort(key=lambda r: r["mtime"], reverse=True)
    repo_rows = repo_rows[:a.limit]

    ref = slug if slug in idx else a.ref
    wrecs, wmeta = wispr_load()
    wstate = wispr_state(wrecs, wmeta)
    wispr_rows = ([] if wstate in ("off", "absent")
                  else wispr_match(wrecs, toks, since, a.limit, 400 if a.full else 190,
                                   ambiguous=amb))
    wwarn = wispr_line(wrecs, wmeta, hi)

    n = (len(cal_rows) + len(zoom_rows) + len(mail_rows) + len(repo_rows) + len(wispr_rows))
    stamp = today_stamp()
    emit(
        f"evidence {slug} {since}..{hi - timedelta(days=1)} domains:{';'.join(dl) or '-'}",
        (f"wispr: {'disabled' if wstate == 'off' else 'UNAVAILABLE'} — not searched"
         if wstate in ("off", "absent")
         else toon("wispr", ["date", "title", "n", "summary"], wispr_rows)),
        toon("cal", ["date", "summary", "n", "ext"], cal_rows),
        toon("zoom", ["date", "subject", "recap"], zoom_rows),
        toon("mail", ["date", "from", "subject", "snippet"], mail_rows),
        toon("repo", ["mtime", "path"], repo_rows),
        f"\nsignals:{n} cal:{len(cal_rows)} zoom:{len(zoom_rows)} "
        f"mail:{len(mail_rows)} repo:{len(repo_rows)} wispr:{len(wispr_rows)}",
        f"\n{wwarn}" if wwarn else "",
        "\nNOTE: Slack is NOT searched (MCP-only, no CLI path)." if n else
        (f'\nNo signal in range — a genuine "{stamp} {INITIALS}: No new activity this week." '
         f"(Slack is not searched; check it before concluding.)" if not _GAPS else
         "\nNo signal found, but a source above was UNAVAILABLE — this is NOT evidence "
         "of a quiet week. Close the gap before writing 'no new activity'."),
        nxt(f'opp-axi activity {ref} --add "..."', f"opp-axi opp {ref}", f"opp-axi rep {ref}"))


PATTERNS_PATH = os.environ.get("OPP_PATTERNS") or os.path.expanduser(
    "~/code/ai-lawnmower/patterns/patterns.yaml")


def load_patterns():
    """Patterns are data, not code — adding one must never require editing this file."""
    try:
        import yaml
    except ImportError:
        die("pyyaml not installed; needed to read patterns.yaml", E_ERR)
    if not os.path.exists(PATTERNS_PATH):
        die(f"no patterns file at {PATTERNS_PATH} (set OPP_PATTERNS)", E_NOTFOUND)
    try:
        return yaml.safe_load(open(PATTERNS_PATH)) or []
    except Exception as e:
        die(f"unreadable patterns.yaml: {e}", E_ERR)


def suppression_for(pattern, slug, today):
    """Return the active `suppress` entry for `slug`, or None.

    Same patterns.yaml, same rules as ai-lawnmower's loop/triage.py, so one
    suppression governs both engines and they cannot drift apart. triage.py's
    targets are world paths (`accounts/<slug>`) and ours are bare slugs, so
    match on the trailing segment and both spellings agree.

    An entry whose `until` has passed is inert and the finding comes back --
    a suppression is a deferral, not a delete. PyYAML coerces an unquoted ISO
    date to datetime.date while triage.py's hand-rolled loader yields a str,
    so str() both; for ISO dates a lexical compare is a date compare.
    """
    for entry in (pattern.get("suppress") or []):
        if not isinstance(entry, dict):
            continue
        target = str(entry.get("target") or "")
        if target.rsplit("/", 1)[-1] != slug:
            continue
        if str(entry.get("until") or "") >= today:
            return entry
    return None


def _git_tracked_commit_dates(repo_root, pathspec):
    """{path-relative-to-repo_root: last-commit epoch seconds} for every
    tracked file git has ever committed under PATHSPEC, from ONE `git log`
    call -- never one subprocess per file.

    This is the fix for the class of bug, not just the one report: a
    filesystem mtime was trusted as a proxy for "a human touched this," and
    checkout is not a human touching anything. `git worktree add` (every
    dispatched triage session runs in one) and a plain `git clone` both stamp
    every tracked file with the moment it hit disk, so a file last committed
    months ago reads as modified today. Git's own history already has the
    true answer for anything it tracks, so a tracked file's date comes from
    here, full stop -- mtime is not blended in. Checkout time is always >=
    the last commit's committer date, so "take the newer of the two" can
    never fix this: it would still pick the checkout-stamped mtime every
    time and reproduce the exact bug this function exists to close.

    An untracked file (a customer's RVTools zip or docx dropped into
    mail-inbox, not yet committed by us) has no git history to fall back to.
    That is fine -- it is also exactly the case this pattern exists to catch,
    and mtime is the only signal that exists for it. Callers keep using
    mtime whenever a path is absent from the dict this returns.

    Returns {} -- never raises -- if `repo_root` is not a git repo, `git` is
    missing, or the call times out. Callers then treat every file as
    untracked, which is the pre-existing mtime-only behavior.
    """
    try:
        p = subprocess.run(
            ["git", "-C", repo_root, "log", "--name-only", "-z",
             "--pretty=format:%x01%ct", "--", pathspec],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if p.returncode != 0 or not p.stdout:
        return {}
    dates = {}
    ts = None
    for tok in p.stdout.split("\0"):
        if not tok:
            continue
        if tok[0] == "\x01":
            ts_str, _, tok = tok[1:].partition("\n")
            try:
                ts = int(ts_str)
            except ValueError:
                ts = None
        if tok and ts is not None:
            # git log lists newest commit first; the first date seen for a
            # path is its most recent, which is the one we want.
            dates.setdefault(tok, ts)
    return dates


def repo_touched_since(slug, since, subdir=None):
    """Files under the opp dir modified since `since`, excluding the notes we write ourselves —
    OPP.md changing is our own footprint, not a customer signal.

    `DRAFT-*.md` counts as our own footprint too: writing a draft for Craig to send is
    the SE working the opp, not the customer producing an artifact to review. Measured
    9/2/26 -- dropping a draft into an opp dir raised both an
    customer-artifact-awaiting-review and a thin-sweep-entry finding against an opp
    that has had no contact at all.

    For a TRACKED file, "touched" is git's last-commit date for it, not its
    mtime -- see `_git_tracked_commit_dates`. For an UNTRACKED file, mtime is
    still the signal, since git has nothing else to offer for it."""
    base = os.path.join(REPO, slug, subdir) if subdir else os.path.join(REPO, slug)
    rel_to = os.path.join(REPO, slug)
    out = []
    if not os.path.isdir(base):
        return out
    tracked = _git_tracked_commit_dates(REPO, os.path.relpath(base, REPO))
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            if fn in ("OPP.md", "CLAUDE.md", ".salesforce.json") or fn.startswith("DRAFT-"):
                continue
            fp = os.path.join(root, fn)
            commit_ts = tracked.get(os.path.relpath(fp, REPO))
            if commit_ts is not None:
                mt = datetime.fromtimestamp(commit_ts).date()
            else:
                try:
                    mt = datetime.fromtimestamp(os.path.getmtime(fp)).date()
                except OSError:
                    continue
            if mt >= since:
                out.append(os.path.relpath(fp, rel_to))
    return out


def unreviewed_artifacts(slug, arrived):
    """Of the customer files that arrived, the ones `<slug>/OPP.md` does not name.

    `repo_touched_since` answers "a customer file is here", which stays true for
    the whole `--since` window. Nothing answered "and we have already dealt with
    it", so the finding re-fired every run until the file aged out. Measured
    9/16/26 on toyota: the artifact was reviewed and logged at 19:52Z in
    customer-opportunities#75, and the same finding was filed four more times over
    the following five hours, routing a session each time.

    The evidence is the log entry the work itself produces. patterns.yaml's `work`
    tells the session to record the artifact with `opp-axi log <slug>` and to name
    its path; #75 wrote
    `toyota/mail-inbox/2026-09-16-Claude_Custom_LLM_Instructions.docx` into the
    entry, which is what this reads back. Matching on the basename, not on a word
    like "artifact" or "validated": those appear a dozen times in a long-lived
    OPP.md for unrelated reasons, and a done-check that broad would have marked
    every opp handled before anything arrived.

    Default-deny runs toward FIRING here, which is the opposite of the rest of
    this file and is deliberate: a customer is blocked on us, so an OPP.md that
    cannot be read means unreviewed, never handled.
    """
    try:
        with open(os.path.join(REPO, slug, "OPP.md"), encoding="utf-8", errors="replace") as fh:
            note = fh.read()
    except OSError:
        return list(arrived)
    return [p for p in arrived if os.path.basename(p) not in note]


# ── coverage: which SE-owned fields are expected by now, and are not filled ───
#
# The gap this closes: `sweep` answers "did every opp get an SE Activity entry",
# which is one field out of twenty. Nothing answered "is the rest of the SE
# section filled in", and the answer on 9/16/26 was mostly no -- Technical Risk
# empty on 37 of Craig's 46 open opps, $19.2M of a $22.7M pipeline.
#
# EXPECT is the whole policy, as data. Each row is (api, from_stage, why).
# `from_stage` is the earliest stage at which the field is expected; None means
# every open opp regardless of stage. Editing this table is how the policy
# changes -- no other code knows what is expected of what.
#
# Provenance is carried in `why`, and every row traces to something a person
# actually said rather than to an inferred best practice:
#   * Adam Kentosh, #saleseng-private 8/24/26, asking SAs for deal-review input:
#     "1. Are we in pov or not  2. Is there technical risk and if yes what is it
#     3. What would our forecast be based on what we know right now"
#   * JV in the same thread: "23 Q4 deals 'Not Assessed' = visibility gap; need
#     SEs to complete risk assessments"
#   * JV/Craig 1:1 8/25/26: "POVs -- Tech valid plan, start dates, tech risk fields"
#   * SA weekly sync 9/15/26: "update account notes weekly; use 'NSTR' (nothing
#     significant to report) if no activity"
#
# What is deliberately NOT here: a rule that a Technical Validation Plan must
# exist before an opp may LEAVE Alignment. Checked 9/16/26 -- the FY2026 sales
# process deck's own S2 exit criteria say "Success Criteria completed and
# shared" plus a MAP, and do NOT name a Technical Validation Plan. The gate
# exists only as one manager's enablement reminder (Colleen DePasquale,
# #sales-all 3/19/26) and as informal per-customer spreadsheets. So the plan is
# expected from Prove Value, which is what JV's 1:1 note supports, and no
# earlier.
#
# STAGE_ORDER is the real StageName picklist, open stages only, in order, from
# `sf sobject describe -s Opportunity`. It is NOT the training deck's narrative
# flow: that deck opens with "Pipeline Generation" and closes with "Signed &
# Closed", and neither is a StageName value. Putting a non-existent stage in
# this list is silent -- _stage_reached() treats an unknown stage as not
# reached -- so it would quietly stop gating instead of failing.
STAGE_ORDER = ["Qualification", "Alignment", "Prove Value",
               "Contract & Negotiation", "Pending Closure"]

EXPECT = [
    ("Sales_Engineer_Overview__c", None,
     "weekly note on every open opp; NSTR if nothing happened (SA sync 9/15/26)"),
    ("Technical_Risk__c", None,
     "'Not Assessed' is the visibility gap JV named 8/24/26"),
    ("Hands_on_Eval_POV_URL__c", "Prove Value",
     "the tech valid plan; JV 1:1 8/25/26"),
    ("Hands_on_Eval_ActStartDate__c", "Prove Value",
     "POV start date; JV 1:1 8/25/26"),
    # The only row here with a written, company-level source rather than a
    # manager's ask: the FY2026 sales process deck lists "Success Plan Criteria
    # Template completed" among Stage 4's exit criteria, and the template itself
    # ("Success Plan Criteria MASTER V2") says "to be completed by the AE/SA ...
    # prior to exiting Stage 4".
    ("Has_Technical_Success_Plan__c", "Contract & Negotiation",
     "S4 exit criterion in the FY2026 sales process; also JV's deal-inspection block"),
]

# Conditional rows: (api, predicate_field, why). Expected only where the
# predicate field is filled on that opp -- a reason is owed for a risk that was
# actually called, and a date for a win that was actually recorded.
EXPECT_IF = [
    ("Technical_Risk_Reasoning__c", "Technical_Risk__c",
     "a risk rating with no reasoning cannot be acted on in a deal review"),
    ("Technical_Win_Date__c", "POV_Pass__c",
     "Tech Win checked with no date"),
]

# The repo half. Salesforce is what leadership reads; these are where the work
# actually lives, and until 9/16/26 nothing checked them at all -- the field side
# had `sweep` and now `coverage`, and the collateral side had a paragraph of
# prose. Same shape as EXPECT: (path, from_stage, kind, why).
#
# Deliberately short. Only artifacts something already states are owed appear
# here:
#   OPP.md and CLAUDE.md -- required of every account directory by the data
#     repo's own AGENTS.md, and `checks.py` already fails CI on a malformed one.
#   docs-site/ -- from Prove Value, per docs/opp-collateral.md, and it is the
#     artifact that writes Hands_on_Eval_POV_URL__c back to Salesforce when
#     deploy-docs-site.sh publishes it.
#
# NOT here, on purpose: meeting-notes/. It is owed after a customer call, which
# is not a stage, and gating it by stage would invent a rule nobody stated. 13
# accounts keep one and they agree on the shape; that is a convention, not a
# gate.
EXPECT_ARTIFACT = [
    ("OPP.md", None, "file",
     "the per-account note; brief/log and every other tool assume it exists"),
    ("CLAUDE.md", None, "file",
     "the pointer that routes a session to `opp-axi brief` (AGENTS.md)"),
    ("docs-site", "Prove Value", "dir",
     "deploying it writes Hands_on_Eval_POV_URL__c back to SF"),
]

COVERAGE_FIELDS = sorted({api for api, _, _ in EXPECT} |
                         {api for api, _, _ in EXPECT_IF} |
                         {pred for _, pred, _ in EXPECT_IF})


def _stage_reached(stage, from_stage):
    """True when `stage` is at or past `from_stage`. An unrecognised stage counts
    as NOT reached: inventing a gap on a stage this table has never heard of
    would be a finding about our own list, not about the opp."""
    if from_stage is None:
        return True
    if stage not in STAGE_ORDER or from_stage not in STAGE_ORDER:
        return False
    return STAGE_ORDER.index(stage) >= STAGE_ORDER.index(from_stage)


def _filled(v):
    """Salesforce-empty, for coverage purposes. A checkbox is never null -- it is
    False -- so an unchecked box counts as not filled, which is the only reading
    that makes a checkbox gap visible at all."""
    return v not in (None, "", False)


def _has_artifact(slug, path, kind):
    """Does `slug` carry this artifact? A slug we cannot resolve to a directory
    returns None, not False -- an opp with no repo dir has not FAILED to produce
    collateral, nobody has scaffolded it, and reporting those as the same thing
    would bury the real gaps under accounts that do not exist yet."""
    if not slug or slug == "-":
        return None
    base = os.path.join(REPO, slug)
    if not os.path.isdir(base):
        return None
    target = os.path.join(base, path)
    return os.path.isdir(target) if kind == "dir" else os.path.isfile(target)


def _artifact_rows(recs, i2s):
    """(rates, gaps, unscaffolded) for the repo half."""
    rates, gaps, unscaffolded = [], [], []
    for path, from_stage, kind, why in EXPECT_ARTIFACT:
        due = have = 0
        for r in recs:
            if not _stage_reached(r.get("StageName") or "", from_stage):
                continue
            got = _has_artifact(i2s.get(r["Id"][:15], "-"), path, kind)
            if got is None:
                continue
            due += 1
            have += 1 if got else 0
        rates.append({"artifact": path, "due": due, "have": have,
                      "pct": f"{round(100 * have / due)}%" if due else "-",
                      "from": from_stage or "any stage", "why": why})

    for r in recs:
        slug = i2s.get(r["Id"][:15], "-")
        stage = r.get("StageName") or ""
        if _has_artifact(slug, "OPP.md", "file") is None:
            unscaffolded.append({"slug": slug, "opp": (r.get("Name") or "")[:46],
                                 "stage": stage, "amt": money(r.get("Amount"))})
            continue
        site = _has_artifact(slug, "docs-site", "dir")
        url = _filled(r.get("Hands_on_Eval_POV_URL__c"))
        miss = [path for path, from_stage, kind, _ in EXPECT_ARTIFACT
                if _stage_reached(stage, from_stage)
                and _has_artifact(slug, path, kind) is False
                # A filled POV URL means the plan EXISTS, on EvalForce or in a
                # Google Doc. Reporting a missing docs-site/ next to a URL that
                # points at the plan reads as two problems and is none: the
                # collateral is there, it just is not a site in this repo.
                and not (path == "docs-site" and url)]
        # The cross-check, and the reason the two halves share one report:
        # a site built here that never reached Salesforce. Neither half can see
        # it alone -- the field is empty and the directory is present.
        if site and not url:
            miss.append("docs-site/ built, POV URL empty")
        if miss:
            gaps.append({"slug": slug, "stage": stage, "amt": money(r.get("Amount")),
                         "missing": " | ".join(miss)})
    gaps.sort(key=lambda g: (-len(g["missing"].split("|")), -_amount(g["amt"])))
    return rates, gaps, unscaffolded


def cmd_coverage(a):
    """opp-axi coverage — which SE-owned fields are expected by now and are empty.

    Read-only; writes nothing. Two answers: the fill rate of every field in
    EXPECT across the open pipeline, and the per-opp list of gaps. `sweep` asks
    this of one field; `coverage` asks it of the SE section.
    """
    cols = ",".join(sorted(set(COVERAGE_FIELDS) |
                           {"Id", "Name", "StageName", "Amount", "CloseDate"}))
    recs = sf_query(f"SELECT {cols} FROM Opportunity WHERE {OPEN_WHERE} ORDER BY CloseDate")
    if a.stage:
        recs = [r for r in recs if (r.get("StageName") or "").lower() == a.stage.lower()]
    i2s = id_to_slug(opp_index())

    rates, gaps = [], []
    for api, from_stage, why in EXPECT:
        due = [r for r in recs if _stage_reached(r.get("StageName") or "", from_stage)]
        got = [r for r in due if _filled(r.get(api))]
        rates.append({"field": api, "due": len(due), "have": len(got),
                      "pct": f"{round(100 * len(got) / len(due))}%" if due else "-",
                      "from": from_stage or "any stage", "why": why})
    for api, pred, why in EXPECT_IF:
        due = [r for r in recs if _filled(r.get(pred))]
        got = [r for r in due if _filled(r.get(api))]
        rates.append({"field": api, "due": len(due), "have": len(got),
                      "pct": f"{round(100 * len(got) / len(due))}%" if due else "-",
                      "from": f"if {pred}", "why": why})

    for r in recs:
        stage = r.get("StageName") or ""
        miss = [api for api, from_stage, _ in EXPECT
                if _stage_reached(stage, from_stage) and not _filled(r.get(api))]
        miss += [api for api, pred, _ in EXPECT_IF
                 if _filled(r.get(pred)) and not _filled(r.get(api))]
        if miss:
            gaps.append({"slug": i2s.get(r["Id"][:15], "-"), "stage": stage,
                         "amt": money(r.get("Amount")), "close": r.get("CloseDate"),
                         "missing": " ".join(miss)})
    # Worst first: most gaps, then largest deal. A $3M opp missing one field and
    # a $10k opp missing five both belong above the tail.
    gaps.sort(key=lambda g: (-len(g["missing"].split()), -_amount(g["amt"])))
    shown = gaps[:a.limit] if a.limit else gaps

    arates, agaps, unscaffolded = _artifact_rows(recs, i2s)

    if a.json:
        print(json.dumps({"se": ME, "opps": len(recs),
                          "rates": rates, "gaps": gaps,
                          "artifactRates": arates, "artifactGaps": agaps,
                          "unscaffolded": unscaffolded}, indent=2))
        return
    ashown = agaps[:a.limit] if a.limit else agaps
    scaffolded = len(recs) - len(unscaffolded)
    parts = [f"coverage se={ME} opps={len(recs)}" + (f" stage={a.stage}" if a.stage else "")]

    if a.half in ("both", "fields"):
        parts += [
            toon("rates", ["field", "due", "have", "pct", "from"], rates),
            "",
            toon("gaps", ["slug", "stage", "amt", "close", "missing"], shown),
            f"\nclean on fields: {len(recs) - len(gaps)}/{len(recs)}" +
            (f"  [+{len(gaps) - len(shown)} more, --limit 0]" if len(shown) < len(gaps) else ""),
        ]
    if a.half in ("both", "artifacts"):
        parts += [
            "",
            toon("artifactRates", ["artifact", "due", "have", "pct", "from"], arates),
            "",
            toon("artifactGaps", ["slug", "stage", "amt", "missing"], ashown),
            # Denominator is the opps that HAVE a directory, never all of them.
            # Collateral is owed once the folder exists; an opp with no folder is
            # not behind on it. Scoring 3 scaffolded opps out of 46 printed
            # "0/46" and read as a pipeline-wide failure when 43 of those were
            # simply not applicable.
            f"\nclean on collateral: {scaffolded - len(agaps)}/{scaffolded}" +
            (f"  [+{len(agaps) - len(ashown)} more, --limit 0]" if len(ashown) < len(agaps) else ""),
        ]
        if unscaffolded:
            # Not a gap. No directory means nobody ran /new-opp, which is a
            # different job from an opp whose collateral is behind.
            ushown = unscaffolded[:a.limit] if a.limit else unscaffolded
            parts += ["",
                      toon("noRepoDir", ["opp", "stage", "amt"], ushown) +
                      (f"\n  [+{len(unscaffolded) - len(ushown)} more, --limit 0]"
                       if len(ushown) < len(unscaffolded) else ""),
                      "  (no directory -- run /new-opp; nothing is owed until one exists)"]
    # The citation travels with the rate. A coverage report that cannot say who
    # asked for a field is a scold, and gets ignored like one.
    shown_why = (rates if a.half in ("both", "fields") else []) + \
                (arates if a.half in ("both", "artifacts") else [])
    parts += ["\nwhy:\n" + "\n".join(
        f"  {r.get('field') or r.get('artifact')}: {r['why']}" for r in shown_why)]
    emit(*parts,
         nxt("opp-axi field <slug> <Field>=<value>",
             "automation/new-docs-site.sh <slug>",
             "opp-axi fields write")
         if (gaps or agaps) else nxt("nothing to fill"))


def _amount(s):
    """'$1.2M' / '$750K' / '-' back to a number, for sorting only."""
    if not s or s == "-":
        return 0.0
    t = str(s).lstrip("$").replace(",", "")
    mult = {"M": 1e6, "K": 1e3, "B": 1e9}.get(t[-1:].upper())
    try:
        return float(t[:-1]) * mult if mult else float(t)
    except ValueError:
        return 0.0


def cmd_triage(a):
    """Signal -> pattern -> proposed work. The middle piece the system was missing.

    Cost-aware by construction: one SOQL query establishes sweep state for every open opp, and
    the expensive per-opp evidence fan-out runs ONLY for opps a pattern already flagged.
    """
    since = (datetime.strptime(a.since, "%Y-%m-%d").date() if a.since
             else datetime.now().date() - timedelta(days=a.days))
    patterns = {p["id"]: p for p in load_patterns()}
    idx = opp_index()
    i2s = id_to_slug(idx)

    recs = sf_query(
        "SELECT Id,Name,Amount,CloseDate,StageName,Sales_Engineer_Overview__c,POV_Pass__c,"
        f"Hands_on_Eval_POV_URL__c FROM Opportunity WHERE {OPEN_WHERE} ORDER BY CloseDate")

    findings, scanned, deep, truncated = [], 0, 0, 0
    latest_entry = latest_entry_by_slug(recs, i2s)
    suppressed = []
    today_iso = datetime.now().date().isoformat()
    deep_done = set()

    seen = set()
    attrib = notes = None      # built on the first opp that earns a Wispr look

    def add(pid, slug, why, detail, evidence=None):
        # An account with several open opps is scanned once per opp; the finding is about the
        # account, so emit it once. Without this, a multi-opp account reported twice.
        if (pid, slug) in seen:
            return
        seen.add((pid, slug))
        p = patterns.get(pid, {})
        entry = suppression_for(p, slug, today_iso)
        if entry is not None:
            suppressed.append({"pattern": pid, "slug": slug,
                               "until": str(entry.get("until")),
                               "why": " ".join(str(entry.get("why") or "").split())[:120]})
            return
        # `work` is NOT truncated. It has exactly one consumer -- _push_to_inbox()
        # interpolates it into the item body -- and that body is the whole instruction
        # the routed session ever receives for this finding. Cutting it at 150
        # characters cut the instruction, mid-sentence, for every pattern.
        #
        # Measured on the items dayclose filed 9/17/26. patterns.yaml's
        # customer-artifact-awaiting-review `work` is ~700 characters and tells the
        # session to commit only what it DERIVES from the customer's file, to name the
        # artifact's path in the log entry (which is what the done-check reads back),
        # and to leave a draft rather than send. What the session actually got was:
        #
        #   "A customer sent an artifact and it is already saved in <slug>/mail-inbox/.
        #    That direct"
        #
        # None of the constraints survived. `why` and `detail` stay bounded because
        # they are generated strings that can run long; `work` is hand-written policy
        # whose length is deliberate.
        #
        # `evidence` is what the finding is ABOUT, so _push_to_inbox can tell "the same
        # thing, already handled" from "something new for the same account". The
        # meeting pattern names the meetings; every other pattern hashes its detail.
        findings.append({"pattern": pid, "slug": slug, "priority": p.get("priority", 3),
                         "why": why, "work": " ".join((p.get("work") or "").split()),
                         "detail": detail, "evidence": evidence or detail_evidence(detail)})

    for r in recs:
        scanned += 1
        slug = i2s.get(r["Id"][:15], "")
        act = r.get("Sales_Engineer_Overview__c")
        d, who = entry_date(act), entry_author(act)
        thin = bool(d and d >= since and is_placeholder(act))

        # --- cheap, SF-only patterns first -------------------------------
        if (r.get("StageName") or "") == "Prove Value" and not (r.get("Hands_on_Eval_POV_URL__c") or "").strip():
            add("entering-prove-value", slug or r["Id"][:15],
                "stage=Prove Value with no validation-plan URL", "Hands_on_Eval_POV_URL__c empty")

        # --- a customer's OWN artifact is not gated on our paperwork -----
        # Everything below the needs_look gate only runs for opps whose SE Activity
        # is stale, thin, or someone else's. That is the right ration for evidence
        # we have to go and fetch, and the wrong one for "a customer is blocked on
        # us": write an entry after a call, the customer sends the export next
        # morning, and the artifact never fires because the entry we just wrote made
        # the opp look handled. Measured 9/16/26 on Denali, whose RVTools export sat
        # in the opp dir under a same-day CS entry while triage reported nothing.
        #
        # Scoped to MAIL_INBOX rather than the whole directory on purpose. The broad
        # walk below counts every file WE create too -- running it ungated turned one
        # real finding into six, five of them our own assessments and terraform. What
        # loop/mail-probe.py saves here came from the customer's own mail, so the
        # pattern's name is true of it. Costs one os.walk of one subdirectory.
        if slug:
            # Only the ones OPP.md does not already name. Without this the finding
            # re-fires every run for the whole --since window -- 4 filings in 5
            # hours on toyota 9/16/26, all of them after the artifact had been
            # reviewed and logged.
            arrived = unreviewed_artifacts(slug, repo_touched_since(slug, since, subdir=MAIL_INBOX))
            if arrived:
                add("customer-artifact-awaiting-review", slug,
                    f"{len(arrived)} file(s) emailed in by the customer since {since}",
                    ", ".join(arrived[:3]))

        # --- narrow to opps worth spending evidence on -------------------
        needs_look = thin or not d or (d and d < since) or (who and who != INITIALS)
        if not (needs_look and slug):
            continue
        if slug in deep_done:
            continue
        # The cap is a runaway guard, not a ration, and when it bites it SAYS SO.
        # Measured 9/17/26: the default of 15 cut a 45-opp pipeline off at 15 and
        # printed nothing, so albertsons and tesla each had a real meeting with no SE
        # Activity entry and neither produced a finding. The nightly pass had been
        # examining a third of the board and reporting a clean result.
        if deep >= a.max_deep:
            truncated += 1
            continue
        deep_done.add(slug)
        deep += 1

        # `touched` still feeds thin-sweep-entry below as a signal COUNT. It does not
        # raise customer-artifact-awaiting-review any more.
        #
        # It used to. The broad walk asks "did any file under <slug>/ change", which on
        # a worked opp is almost always a file WE wrote, and filing that as "a customer
        # sent an artifact and is blocked on us" is simply a false statement about who
        # is waiting on whom. Measured 9/17/26, the three findings it produced that
        # night were toyota/roi/tx-automotive-instinct-coder-roi.pdf, aunalytics/gpu/*
        # and tesla/2026-09-17-shi-recap-coverage.md -- every one of them committed
        # hours earlier by our own sessions. Three of four findings false, and each one
        # routed a session that found nothing to do.
        #
        # The same reasoning is already written above the MAIL_INBOX call site, which
        # notes the ungated walk "turned one real finding into six, five of them our
        # own assessments and terraform". That fix scoped the NEW call site and left
        # this one, so the noise it describes kept shipping. This is that fix finished.
        #
        # What a customer actually sent arrives through loop/mail-probe.py into
        # <slug>/mail-inbox/, and the call site above fires on exactly that.
        touched = repo_touched_since(slug, since)

        wrecs, wmeta = wispr_load()
        if attrib is None:
            attrib, notes = Attribution(idx, wrecs), OppNotes()
        toks = match_tokens(slug, _acct(idx.get(slug, {})), (idx.get(slug) or {}).get("aliases") or ())
        found = wispr_match(wrecs, toks, since, None, 90, ambiguous=attrib.ambiguous) if toks else []
        # thin-sweep-entry counts the newest five, as it always did.
        meetings = found[:5]
        # A meeting matches the ACCOUNT, so the entry that answers it may sit on any of the
        # account's opps. `d` is this opp's alone: loves has five open opps and one of
        # them carries the 10/1/26 entry, so the empty and April ones re-fired this every
        # night after the entry was written (measured 10/2/26).
        acct_d = latest_entry.get(slug)
        if found and (not acct_d or acct_d < since):
            # What meeting-without-record is about is narrower than what the account met
            # about: a pipeline review naming three accounts is nobody's customer meeting,
            # and a meeting OPP.md already cites by id was looked at. Asked only here, so
            # the OPP.md reads happen for accounts that could actually file.
            unrecorded = unrecorded_meetings(found, slug, attrib, notes)
            if unrecorded:
                add("meeting-without-record", slug,
                    f"{len(unrecorded)} meeting(s) since {since} with no SE Activity entry after them",
                    meeting_detail(unrecorded),
                    "wispr:" + ",".join(sorted({meeting_key(r) for r in unrecorded})))

        if thin:
            sig = len(touched) + len(meetings)
            if sig:
                add("thin-sweep-entry", slug,
                    f"entry is a placeholder but {sig} signal(s) exist", first_line(act)[:60])

    findings.sort(key=lambda f: (f["priority"], f["slug"]))
    _wr, _wm = wispr_load()
    stale = wispr_line(_wr, _wm)

    if getattr(a, "json", False):
        # FIELDS a caller can branch on instead of regexing "suppressed X for Y until":
        # `suppressed[]` states WHAT is suppressed (pattern), for WHOM (slug), UNTIL when.
        wstatus, wdetail = wispr_freshness(_wm)
        print(json.dumps({
            "version": __version__, "since": since.isoformat(), "se": ME,
            "scanned": scanned, "deep": deep, "truncated": truncated,
            "findings": findings,
            "suppressed": suppressed,
            "wispr_cache": {"status": wstatus, "last_sync": (_wm or {}).get("last_sync"),
                            "detail": wdetail},
        }, indent=2))
    else:
        emit(f"triage since={since} se={ME} patterns={len(patterns)}",
             toon("findings", ["pattern", "slug", "why", "detail"], findings),
             f"\nscanned:{scanned} deep:{deep} findings:{len(findings)}"
             + (f" suppressed:{len(suppressed)}" if suppressed else "")
             + (f"\n  TRUNCATED: {truncated} opp(s) needed a look and did not get one "
                f"(--max-deep {a.max_deep}). Raise it or they go unexamined."
                if truncated else ""),
             # Withheld, never silent: a suppression nobody can see is indistinguishable
             # from a pattern that quietly stopped working.
             ("\n" + "\n".join(
                 f"  suppressed {f['pattern']} for {f['slug']} until {f['until']}: {f['why']}"
                 for f in suppressed) if suppressed else ""),
             f"\n{stale}" if stale else "",
             "\nNOTE: Slack is not searched. Patterns are data — edit patterns.yaml, not opp-axi.",
             nxt("opp-axi triage --push  # queue these to the inbox",
                 "opp-axi evidence <slug>") if findings else nxt("nothing to queue"))

    if a.push and findings:
        rc = _push_to_inbox(findings)
        if rc:
            # Non-zero so a nightly caller can branch on it. loop/dayclose.sh's brief
            # tells the session to re-run after sourcing ~/.config/dispatch/env.
            return rc


# ── the inbox: what is open, and what was already handled ─────────────────────
#
# A finding is skipped when an item for the same (pattern, slug) is still OPEN, or when a
# DONE item from the last 7 days carries the same evidence. Without the second half, a
# session that closes an item without changing the signal (the woven sessions: "match
# rejected", no SE Activity, nothing to write) is followed 30 minutes later by the same
# finding. Measured 10/3/26: woven filed at 20:53Z, 21:38Z and 22:08Z.
OPEN_STATUSES = ("new", "routing", "routed", "working", "needs-input")
HANDLED_HOURS = 168         # how far back a done item counts as "already handled"
INBOX_CAP = 500             # `dispatch ls --limit` ceiling
_FINDING_HEAD = re.compile(r"\s*\[([a-z-]+)\]\s*([a-z0-9-]+):")
_EVIDENCE_TAG = re.compile(r"\s\[evidence:([^\]\s]+)\]\s*$")


def _dispatch_items(cli, *flags):
    """Items from `dispatch ls <flags> --limit 500 --full --output json`, or None when the
    inbox could not be read. JSON is the server's own bytes; the TOON table it replaces was
    parsed with a regex that a comma in a body could break."""
    p = _run([cli, "ls", *flags, "--limit", str(INBOX_CAP), "--full", "--output", "json"], timeout=60)
    if p.returncode != 0:
        return None
    try:
        data = json.loads(p.stdout or "")
    except json.JSONDecodeError:
        return None
    items = data.get("items") if isinstance(data, dict) else data
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else None


def _legacy_details(f):
    """What the code before evidence tags put in the trailing `(...)` of this finding's body.

    For meeting-without-record that was the newest meeting's title cut to 44 characters (the
    row title), so it is read back out of the first `Wispr <id> <M/D> <title>` entry. Every
    other pattern wrote its detail unchanged. Items closed before this shipped carry no
    evidence tag; matching on this keeps them from being re-filed once more."""
    detail = f.get("detail") or ""
    if f.get("pattern") == "meeting-without-record":
        m = re.match(r"Wispr [0-9a-f]{8} \S+ (.*?)(?:; Wispr [0-9a-f]{8} |$)", detail, re.S)
        if m:
            return {t for t in (m.group(1)[:44], m.group(1)[:70], m.group(1).rstrip()) if t}
    return {detail} if detail else set()


def _handled(f, evidence, done_bodies):
    """Is there a done item (BODIES, all the same pattern and slug) for this evidence?"""
    legacy = _legacy_details(f)
    for body in done_bodies:
        tag = _EVIDENCE_TAG.search(body)
        if tag:
            if tag.group(1) == evidence:
                return True
        elif any(body.rstrip().endswith(f"({d})") for d in legacy):
            return True
    return False


def _parse_ts(text):
    """An RFC 3339 stamp as an aware datetime. dispatch trims trailing zeros off the fraction
    (`19.93Z`, `19.9Z`, none at all), which `fromisoformat` only accepts from Python 3.11."""
    s = re.sub(r"\.(\d+)", lambda m: "." + m.group(1).ljust(6, "0")[:6],
               str(text).strip().replace("Z", "+00:00"), count=1)
    ts = datetime.fromisoformat(s)
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _created_within(item, hours):
    """Was the item created in the last HOURS? An unreadable timestamp counts as inside: the
    server already filtered on --since, and a duplicate outlives a missed finding."""
    try:
        return datetime.now(timezone.utc) - _parse_ts(item["created_at"]) <= timedelta(hours=hours)
    except (KeyError, ValueError, TypeError):
        return True


def _push_to_inbox(findings):
    """Hand findings to the dispatch inbox. Each becomes one item, carrying its reasoning so the
    morning report can say WHY without re-deriving it."""
    cli = shutil.which("dispatch")
    if not cli:
        print("  (dispatch CLI not on PATH — not queued)", file=sys.stderr)
        return
    # What is already open, so a finding is not filed twice. Without this every nightly
    # run re-files everything it still sees: measured 8/28/26, 12 of 22 open items were
    # duplicates -- four findings sitting there four times each. Craig, reading the
    # board: "There are so many failed in flight issues... I can't imagine all the
    # backlog items actually failed." They had not failed. They were the same four
    # things, four times, and the noise made the board unreadable.
    recent = _dispatch_items(cli, "--since", f"{HANDLED_HOURS}h")
    if recent is None:
        # Could not read the inbox. File nothing rather than risk another round of
        # duplicates: a missed finding reappears tomorrow, a duplicate never leaves.
        #
        # The bail is right. Exiting 0 after it was not. `--push` was ASKED to queue
        # work and queued none, and the caller could not tell that from a quiet night.
        # Measured twice: the dayclose runs of 9/16 and 9/17/26 both lost their whole
        # push here -- `dispatch ls` returns secret_unavailable in a routed session
        # that has no DISPATCH_SECRET_FILE -- and both times the run carried on,
        # reported, and looked like it had worked. The 9/17 session only noticed
        # because it re-ran the command by hand.
        print("  (could not read the inbox — not queueing, to avoid duplicates)",
              file=sys.stderr)
        return E_PARTIAL
    if len(recent) >= INBOX_CAP:
        print(f"  (inbox read hit the {INBOX_CAP}-item cap — older handled items may be missing)",
              file=sys.stderr)
    # The window above is by creation date, so an item that is STILL OPEN after a week is
    # not in it, and a duplicate would be filed every half hour for as long as it stays
    # stuck. Measured 10/5/26: the live inbox held a `working` item 17 days old and a
    # `routed` one 30 days old, both invisible to the 168h read. Ask for the open ones by
    # status as well. (`routing` is left out of the filter: this daemon answers
    # invalid_status to it. An item in that state is still read as open when it shows up.)
    # Best effort: the call above is the one that must succeed.
    older = _dispatch_items(cli, *(a for s in ("new", "routed", "working", "needs-input")
                                   for a in ("--status", s)))
    if older is None:
        print("  (could not list open items older than 7d — a stale open duplicate may be missed)",
              file=sys.stderr)
        older = []

    open_keys, done = set(), {}
    for it in older + recent:
        head = _FINDING_HEAD.match(str(it.get("body") or ""))
        if not head:
            continue
        key = (head.group(1), head.group(2))
        status = it.get("status")
        # An item Craig has finished with is not a reason to stay silent when the signal
        # is NEW. Only something still open silences the pattern outright; a done item
        # silences it for the same evidence alone. `failed` silences nothing.
        if status in OPEN_STATUSES:
            open_keys.add(key)
        elif status == "done" and _created_within(it, HANDLED_HOURS):
            done.setdefault(key, []).append(str(it["body"]))

    ok = dup = handled = 0
    for f in findings:
        key = (f["pattern"], f["slug"])
        evidence = f.get("evidence") or detail_evidence(f.get("detail"))
        if key in open_keys:
            dup += 1
            continue
        if _handled(f, evidence, done.get(key, ())):
            handled += 1
            continue
        body = (f"[{f['pattern']}] {f['slug']}: {f['why']}. {f['work']}"
                + (f" ({f['detail']})" if f["detail"] else "")
                + f" [evidence:{evidence}]")
        p = _run([cli, "add", body], timeout=60)
        if p.returncode == 0:
            ok += 1
    print(f"\nqueued:{ok}/{len(findings)} to the inbox "
          f"({dup} already open, {handled} already handled in the last 7d)")
    # Queueing nothing because everything is ALREADY OPEN is a real, healthy outcome
    # and stays 0. Only an unreadable inbox is a failure.
    return E_OK


FIELDS = {
    "write": [
        ("SE Forecast", "SE_Forecast__c", "picklist", "Favorable|Needs Attention|At Risk"),
        ("SE Activity", "Sales_Engineer_Overview__c", "textarea 100k", "PREPEND; M/D/YY CS:"),
        ("Tech Risk Status", "Tech_Risk_Status__c", "picklist", "'\U0001f534 High'|'\U0001f7e2 Low' ONLY (emoji is the value)"),
        ("Tech Risk Rational", "Tech_Risk_Rational__c", "multipicklist", "semicolon-separated"),
        # The SECOND technical-risk pair. Opportunity carries two, under different API
        # names, and both are live and updateable. This one is the more used of the two
        # company-wide (57 open opps vs 39 for Tech_Risk_Status__c, measured 9/16/26) and
        # it is the pair leadership's deal reviews quote -- Adam Kentosh asked for
        # "is there technical risk and if yes what is it" on 8/24/26 and JV answered out
        # of these, reporting 23 Q4 deals "Not Assessed" as a visibility gap.
        # opp-axi knew neither field until 9/16/26, so the sanctioned write path could
        # not set them at all. WHICH pair is canonical is unsettled -- see
        # docs/two-risk-fields.md. Both are writable here; nothing writes either
        # implicitly.
        ("Technical Risk", "Technical_Risk__c", "picklist", "High|Low (plain text, no emoji)"),
        ("Technical Risk Reasoning", "Technical_Risk_Reasoning__c", "textarea 32k", "narrative; text, urls, images"),
        ("Tech Win", "POV_Pass__c", "boolean", "auto-stamps Technical_Win_Date__c"),
        ("Solution Validated", "Solution_Validated__c", "boolean", ""),
        ("POV Required", "Hands_on_Eval_Required__c", "boolean", ""),
        ("POV Start", "Hands_on_Eval_ActStartDate__c", "date", "YYYY-MM-DD"),
        ("POV Est Start", "Hands_on_Eval_EstStartDate__c", "date", "YYYY-MM-DD"),
        ("POV Est End", "Hands_on_Eval_EstEndDate__c", "date", "YYYY-MM-DD"),
        ("POV Actual End", "Hands_on_Eval_ActEndDate__c", "date", "YYYY-MM-DD; closes the POV opened by POV Start"),
        ("Hands-on Eval By", "Hands_on_Eval_By__c", "picklist", "Customer|Partner|Spectro Cloud"),
        ("Validation Plan URL", "Hands_on_Eval_POV_URL__c", "textarea 512", "docs-site URL"),
        ("Technical Notes", "Technical_Notes__c", "textarea 32k", "Lightning page only"),
        # Post-sales transition. Craig carries 8 opps at Contract & Negotiation and this
        # is set on 1 of them (9/16/26). It is one of the four fields in JV's
        # "Deal inspection" block (SE Notes / Tech valid plan / Post-sales transition /
        # Customer folder), SA weekly sync 9/15/26.
        ("Has Technical Success Plan", "Has_Technical_Success_Plan__c", "boolean", "post-sales transition plan exists"),
        # POV_Pass__c auto-stamps this to TODAY. Writable here only so a HISTORICAL win
        # date can be corrected -- set the flag first, then this on its own.
        ("Technical Win Date", "Technical_Win_Date__c", "date", "YYYY-MM-DD; POV_Pass__c auto-stamps today"),
        ("Integration Stack", "Integration_Stack__c", "textarea 100k", ""),
        ("Secondary Envs", "Secondary_Environment_s__c", "multipicklist", "AWS|Azure|GCP|Nutanix AHV|OpenStack|vCloud Director|VMware|Bare Metal|Other"),
    ],
    "never": [
        ("Next Steps", "Next_Steps__c", "AE-owned"),
        ("Stage", "StageName", "AE-owned"),
        ("Amount", "Amount", "AE-owned"),
        ("Close Date", "CloseDate", "AE-owned"),
        ("Current State", "Current_Technical_State__c", "AE-owned, read-only"),
        ("Future State", "Desired_Technical_State__c", "AE-owned, read-only"),
        ("Use Case Primary", "Use_Case_Primary__c", "AE-owned, read-only"),
    ],
    "dead": [
        ("SE Activity", "SE_Activity__c", "dead twin, 0 populated"),
        ("POV Required", "POV_Required__c", "dead twin, 0 populated"),
        ("POV Start Date", "POV_Start_Date__c", "dead twin, 0 populated"),
        ("Tech Win", "Tech_Approval__c", "dead twin, 0 populated"),
        ("Validation Plan", "Technical_Validation_Plan__c", "on NEITHER UI surface — invisible"),
    ],
    # Rep/AE-owned Opportunity data. opp-axi READS these (see `opp-axi rep`) and never
    # writes them — some (Next_Steps__c, StageName, Amount, CloseDate,
    # Current/Desired_Technical_State__c, Use_Case_Primary__c) are already refused above
    # via FIELDS["never"]; the rest are refused here with a pointer to `opp-axi rep`
    # instead of a bare "SE never writes this field".
    "rep": [
        # deal
        ("Stage", "StageName", "deal"),
        ("Amount", "Amount", "deal"),
        ("Close Date", "CloseDate", "deal"),
        ("Forecast Category", "ForecastCategoryName", "deal"),
        ("Forecast Status", "Forecast_Status__c", "deal"),
        ("Probability", "Probability__c", "deal"),
        ("Confidence", "Confidence__c", "deal"),
        ("Deal Qualification Health", "Deal_Qualification_Health__c", "deal"),
        ("Next Steps Last Updated", "Next_Steps_Last_Updated__c", "deal"),
        ("Days Since Next Steps Update", "Days_Since_Next_Steps_Update__c", "deal"),
        ("Account Executive", "Account_Executive__c", "deal"),
        ("Use Case Primary", "Use_Case_Primary__c", "deal"),
        ("Lead Source", "LeadSource", "deal"),
        # nextSteps
        ("Next Steps", "Next_Steps__c", "nextSteps"),
        # meddpicc
        ("Metrics", "Metrics__c", "meddpicc"),
        ("Economic Buyer", "Economic_Buyer__c", "meddpicc"),
        ("Economic Buyer Status", "Economic_Buyer_Status__c", "meddpicc"),
        ("Decision Criteria", "Decision_Criteria__c", "meddpicc"),
        ("Decision Process", "Decision_Process__c", "meddpicc"),
        ("Paper Process", "Paper_Process__c", "meddpicc"),
        ("Identified Pain", "Identified_Pain__c", "meddpicc"),
        ("Champion", "Champion__c", "meddpicc"),
        ("Champion Status", "Champion_Status__c", "meddpicc"),
        ("Last Time Testing Champion", "Last_Time_Testing_Champion__c", "meddpicc"),
        ("Competition", "Competition__c", "meddpicc"),
        ("Coach", "Coach__c", "meddpicc"),
        ("Coach Status", "Coach_Status__c", "meddpicc"),
        ("Compelling Event", "Compelling_Event__c", "meddpicc"),
        # qualification
        ("Why Anything", "Why_Anything__c", "qualification"),
        ("Why Now", "Why_Now__c", "qualification"),
        ("Why Us", "Why_Us__c", "qualification"),
        ("Budget Description", "Budget_Description__c", "qualification"),
        ("Authority Description", "Authority_Description__c", "qualification"),
        ("Need Description", "Need_Description__c", "qualification"),
        ("Timeline Description", "Timeline_Description__c", "qualification"),
        # narrative
        ("Description", "Description", "narrative"),
        ("Use Case Notes", "Use_Case_Notes__c", "narrative"),
        ("Executive Summary Narrative", "Executive_Summary_Narrative__c", "narrative"),
        ("Account Plan Narrative", "Account_Plan_Narrative__c", "narrative"),
        ("Mutual Action Plan Narrative", "Mutual_Action_Plan_Narrative__c", "narrative"),
        ("Value Hypothesis Narrative", "Value_Hypothesis_Narrative__c", "narrative"),
        ("Channel Notes", "Channel_Notes__c", "narrative"),
        ("Current Technical State", "Current_Technical_State__c", "narrative"),
        ("Desired Technical State", "Desired_Technical_State__c", "narrative"),
        # links
        ("Executive Summary Link", "Executive_Summary__c", "links"),
        ("Account Plan Link", "Account_Plan__c", "links"),
        ("Mutual Action Plan Link", "EW_Mutual_Action_Plan__c", "links"),
        ("Value Hypothesis Link", "Value_Hypothesis__c", "links"),
    ],
}


def cmd_fields(a):
    """The SE field reference, on demand — so it stops costing ~2.8k tok of always-on CLAUDE.md."""
    sec = a.section
    out = []
    if sec in (None, "write"):
        out.append(toon("writable", ["label", "api", "type", "values"],
                        [dict(zip(("label", "api", "type", "values"), f)) for f in FIELDS["write"]]))
    if sec in (None, "never"):
        out.append(toon("neverWrite", ["label", "api", "why"],
                        [dict(zip(("label", "api", "why"), f)) for f in FIELDS["never"]]))
    if sec in (None, "dead"):
        out.append(toon("deadTwins", ["label", "api", "why"],
                        [dict(zip(("label", "api", "why"), f)) for f in FIELDS["dead"]]))
    if sec in (None, "rep"):
        out.append(toon("repReadOnly", ["label", "api", "section"],
                        [dict(zip(("label", "api", "section"), f)) for f in FIELDS["rep"]]))
        out.append("\nrule: read-only: opp-axi reads rep fields, never writes them")
    if sec in (None, "write", "never", "dead"):
        out.append("\nrules: REST PATCH only (sf data update -v writes null for emoji, mangles newlines) "
                   "| prepend SE Activity, never overwrite | write only where "
                   f"SA_Assignment_Oppty__c='{ME}' | always verify after write")
    emit(*out, nxt("opp-axi fields write|never|dead|rep"))


def cmd_brief(a):
    """Thin: resolve the ref to a note path, hand off to oppmd. All parsing, section
    matching and budget trimming live in oppmd.py — this is registration + plumbing."""
    idx = opp_index()
    slug, _oid = resolve(a.ref, idx)
    path = os.path.join(REPO, slug, "OPP.md")
    if not os.path.exists(path):
        die(f"no OPP.md at {path}", E_NOTFOUND)
    try:
        print(oppmd.brief(path, slug, since=a.since, grep=a.grep, sections=a.section,
                          budget=a.budget, full=a.full, as_json=a.json))
    except (oppmd.BadDate, oppmd.BadRegex) as e:
        die(str(e), E_USAGE)


def cmd_log(a):
    """Thin: resolve, insert, print the inserted line. Never reads the note back out —
    that is the whole point of this command over editing OPP.md by hand."""
    idx = opp_index()
    slug, _oid = resolve(a.ref, idx)
    path = os.path.join(REPO, slug, "OPP.md")
    if not os.path.exists(path):
        die(f"no OPP.md at {path}", E_NOTFOUND)
    try:
        line = oppmd.insert_log_entry(path, slug, a.text, date_str=a.date)
    except oppmd.NoLogSection:
        die(f"no '## Log' heading in {path}", E_USAGE)
    except oppmd.BadDate as e:
        die(str(e), E_USAGE)
    emit(f"inserted: {line}", nxt(f"opp-axi brief {slug}"))


# ── cli ────────────────────────────────────────────────────────────────────
# ── connectors ───────────────────────────────────────────────
# The whole contract in one table. `need` is the only thing that decides what a
# failure means:
#   required — the tool cannot do its job. A command that needs it REFUSES (E_ERR).
#   optional — the tool works without it. A command that would have used it says
#              UNAVAILABLE and exits E_PARTIAL. It never renders as an empty result.
#
# This is the same rule loop/doctor.sh applies to the platform: a check that
# cannot run must refuse, never pass. "The gateway did not answer" must never
# render as "no results".

def _probe_sf():
    if not shutil.which("sf"):
        return "down", "sf not on PATH", "npm i -g @salesforce/cli"
    p = _run(["sf", "org", "display", "-o", ORG, "--json"], timeout=45)
    if p.returncode != 0:
        return "down", f"org {ORG} not authenticated", f"sf org login web --alias {ORG}"
    try:
        d = json.loads(p.stdout or "{}").get("result") or {}
    except json.JSONDecodeError:
        return "down", "sf returned non-JSON", f"sf org display -o {ORG}"
    who = d.get("username") or "?"
    if (d.get("connectedStatus") or "").lower() not in ("connected", ""):
        return "down", f"{who}: {d.get('connectedStatus')}", f"sf org login web --alias {ORG}"
    return "ok", f"{who} (org {ORG})", ""


def _probe_google():
    c = shutil.which("gws") or shutil.which("gog")
    if not c:
        return "down", "neither gws nor gog on PATH", "install gws, then: source ~/.profile"
    return "ok", f"{os.path.basename(c)} on PATH", ""


def _probe_wispr():
    if not WISPR_ENABLED:
        return "off", "OPP_WISPR=off — meetings deliberately not searched", ""
    recs, meta = wispr_load()
    st = wispr_state(recs, meta)
    if st == "absent":
        return "absent", f"no synced cache at {WISPR_DIR}", "/wispr-sync, or OPP_WISPR=off"
    if st == "stale":
        return "stale", (wispr_staleness(meta) or "stale")[:110], "/wispr-sync"
    return "ok", f"{len(recs)} meetings, last sync {(meta or {}).get('last_sync', '?')[:16]}", ""


def _probe_repo():
    if not os.path.isdir(REPO):
        return "down", f"no opp repo at {REPO}", "set OPP_REPO=/path/to/customer-opportunities"
    n = len(glob.glob(os.path.join(REPO, "*", ".salesforce.json")))
    if not n:
        return "down", f"{REPO} has no */.salesforce.json", "opp-axi scaffold"
    return "ok", f"{n} opp dirs at {REPO}", ""


def _probe_patterns():
    try:
        import yaml  # noqa: F401
    except ImportError:
        return "absent", "pyyaml not installed — triage cannot run", "pip install pyyaml"
    if not os.path.exists(PATTERNS_PATH):
        return "absent", f"no patterns file at {PATTERNS_PATH}", "set OPP_PATTERNS=<path>"
    return "ok", PATTERNS_PATH, ""


def _probe_dispatch():
    if not shutil.which("dispatch"):
        return "absent", "dispatch not on PATH — triage --push cannot queue", "install dispatch"
    return "ok", "dispatch on PATH", ""


CONNECTORS = [
    ("salesforce", "required", "opportunities, SE Activity, account data",   _probe_sf),
    ("google",     "required", "calendar, gmail and Drive evidence",          _probe_google),
    ("opp-repo",   "required", "the local opp folders and .salesforce.json", _probe_repo),
    ("wispr",      "optional", "meeting transcripts for evidence/triage",    _probe_wispr),
    ("patterns",   "optional", "triage rules (patterns.yaml + pyyaml)",      _probe_patterns),
    ("dispatch",   "optional", "queueing triage findings to the inbox",      _probe_dispatch),
]

OK_STATES = ("ok", "off")


def _src(name):
    return "env" if os.getenv(name) else "default"


def cmd_doctor(a):
    """What is configured, what is not, and exactly what fixes each gap.

    Exit 0 when every REQUIRED connector is ok, E_ERR when one is not. An optional
    connector that is absent is reported but does not fail the run — that is the
    difference between "you cannot use this tool" and "you will get less from it"."""
    rows, results = [], []
    for name, need, why, probe in CONNECTORS:
        try:
            status, detail, fix = probe()
        except Exception as e:                  # a probe must never crash the doctor
            status, detail, fix = "down", f"probe raised {type(e).__name__}: {e}"[:120], ""
        results.append({"name": name, "need": need, "status": status,
                        "detail": detail, "fix": fix, "why": why})
        rows.append({"name": name, "need": need, "status": status,
                     "detail": detail + (f" | fix: {fix}" if fix else "")})

    cfg = [
        # source is the actual reason REPO resolved the way it did -- an env
        # var, a detected worktree/checkout, or the hardcoded default -- not
        # merely "env" vs "default" the way every other row's _src() answers.
        {"var": "OPP_REPO",      "value": REPO,     "source": REPO_SOURCE},
        {"var": "SF_ORG",        "value": ORG,      "source": _src("SF_ORG")},
        {"var": "OPP_SE",        "value": ME,       "source": _src("OPP_SE")},
        {"var": "OPP_INITIALS",  "value": INITIALS, "source": _src("OPP_INITIALS")},
        {"var": "OPP_WISPR",     "value": "on" if WISPR_ENABLED else "off",
         "source": _src("OPP_WISPR")},
        {"var": "OPP_WISPR_DIR", "value": WISPR_DIR, "source": _src("OPP_WISPR_DIR")},
        {"var": "OPP_PATTERNS",  "value": PATTERNS_PATH, "source": _src("OPP_PATTERNS")},
    ]

    bad = [r for r in results if r["need"] == "required" and r["status"] not in OK_STATES]
    soft = [r for r in results if r["need"] == "optional" and r["status"] not in OK_STATES]

    if getattr(a, "json", False):
        print(json.dumps({"version": __version__, "connectors": results, "config": cfg,
                          "required_down": [r["name"] for r in bad],
                          "optional_degraded": [r["name"] for r in soft]}, indent=2))
        sys.exit(E_ERR if bad else E_OK)

    emit(
        f"opp-axi {__version__} doctor",
        toon("connectors", ["name", "need", "status", "detail"], rows),
        toon("config", ["var", "value", "source"], cfg),
        "\n" + (f"REFUSING: {len(bad)} required connector(s) down — "
                 + ", ".join(r["name"] for r in bad) if bad
                 else "all required connectors ok"),
        (f"degraded: {', '.join(r['name'] for r in soft)} — commands that would use "
         f"these report UNAVAILABLE and exit {E_PARTIAL}, never an empty result." if soft else ""),
        nxt("opp-axi opps", "opp-axi doctor --json"))
    sys.exit(E_ERR if bad else E_OK)


def main():
    p = argparse.ArgumentParser(prog="opp-axi", description=__doc__.split("\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("opps", help="list open opps (TOON)")
    s.add_argument("--at-risk", action="store_true")
    s.add_argument("--full", action="store_true", help="untruncated names")
    s.set_defaults(fn=cmd_opps)

    s = sub.add_parser("opp", help="one opp; activity truncated to latest entry")
    s.add_argument("ref", help="dir slug or SF opp id")
    s.add_argument("--full", action="store_true", help="full SE Activity + notes")
    s.set_defaults(fn=cmd_opp)

    s = sub.add_parser("sweep", help="weekly-sweep coverage: who is missing an entry")
    s.add_argument("--since", help="YYYY-MM-DD (default: 7 days ago)")
    s.add_argument("--secondary", action="store_true", help="also list opps where you are secondary SE (read-only)")
    s.add_argument("--closed", action="store_true", help="also list recently closed opps")
    s.add_argument("--closed-days", type=int, default=30)
    s.set_defaults(fn=cmd_sweep)

    s = sub.add_parser("coverage",
                       help="SE-field coverage: what is expected by now and is empty")
    s.add_argument("--stage", help="only this StageName")
    s.add_argument("--limit", type=int, default=15,
                   help="gap rows to print; 0 for all (default: 15)")
    s.add_argument("--fields", dest="half", action="store_const", const="fields",
                   help="Salesforce half only")
    s.add_argument("--artifacts", dest="half", action="store_const", const="artifacts",
                   help="repo-collateral half only")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_coverage, half="both")

    s = sub.add_parser("activity", help="prepend an SE Activity entry (guarded PATCH, verified)")
    s.add_argument("ref")
    s.add_argument("--add", required=True, help="entry text; date+initials auto-stamped")
    s.add_argument("--amend", action="store_true",
                  help="replace today's entry instead of refusing the same-day dupe")
    s.add_argument("--allow", action="append", default=[], metavar="RULE",
                  help="override a lint rule (repeatable); recorded in the audit log")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_activity)

    # Named `field` rather than the shorter, more obvious verb: a global shell
    # guard on this box blocks that bare word as a command.
    s = sub.add_parser("field", help="write one or more SE-owned fields (guarded PATCH, verified)")
    s.add_argument("ref")
    s.add_argument("fields", nargs="+", metavar="Field=value")
    s.add_argument("--if-empty", action="store_true",
                  help="write only where the field is currently empty")
    s.add_argument("--reason", help="short reason recorded in the audit log")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=guard.cmd_field)

    s = sub.add_parser("undo", help="restore a guarded write's prior value")
    s.add_argument("write_id")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=guard.cmd_undo)

    s = sub.add_parser("writes", help="audit log of guarded writes (latest status per id)")
    s.add_argument("--since", help="M/D/YY")
    s.add_argument("--opp", help="filter by slug")
    s.add_argument("--json", action="store_true")
    s.add_argument("--full", action="store_true",
                   help="friendly label + the WHOLE old and new values (needs --json)")
    s.set_defaults(fn=guard.cmd_writes)

    s = sub.add_parser("cal", help="calendar, normalized + opp-matched")
    s.add_argument("--date", default="today", help="today|tomorrow|YYYY-MM-DD")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_cal)

    s = sub.add_parser("followups", help="open opps ranked for a look today, with reasons")
    s.add_argument("--limit", type=int, default=5,
                   help="rows to print; 0 for every scored opp (default: 5)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_followups)

    s = sub.add_parser("mail", help="gmail search + headers in one shot")
    s.add_argument("query", help="gmail q: syntax, e.g. 'subject:<account> newer_than:2d'")
    s.add_argument("--limit", type=int, default=8)
    s.add_argument("--full", action="store_true", help="longer snippets")
    s.set_defaults(fn=cmd_mail)

    s = sub.add_parser("evidence", help="what happened on an opp: cal + zoom recaps + mail + repo")
    s.add_argument("ref")
    s.add_argument("--since", help="YYYY-MM-DD (default: --days ago)")
    s.add_argument("--days", type=int, default=7)
    s.add_argument("--limit", type=int, default=8, help="max rows per source")
    s.add_argument("--full", action="store_true", help="longer wispr summaries")
    s.set_defaults(fn=cmd_evidence)

    s = sub.add_parser("scaffold", help="create repo dirs for open opps that have none")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_scaffold)

    s = sub.add_parser("folder", help="CS customer-folder state; fill only what is missing")
    s.add_argument("ref", nargs="?", help="slug | SF id | substring (omit with --all)")
    s.add_argument("--all", action="store_true", help="every open opp")
    s.add_argument("--populate", action="store_true",
                   help="copy in the artifacts that exist elsewhere but are not in the folder")
    s.set_defaults(fn=cmd_folder)

    s = sub.add_parser("wispr", help="cached Wispr meetings, matched to opps")
    s.add_argument("--since", help="YYYY-MM-DD")
    s.add_argument("--days", type=int, default=7)
    s.add_argument("--json", action="store_true",
                  help="cache freshness (status enum, last_sync, window) as JSON")
    s.set_defaults(fn=cmd_wispr)

    s = sub.add_parser("triage", help="signal -> pattern -> proposed work")
    s.add_argument("--since", help="YYYY-MM-DD")
    s.add_argument("--days", type=int, default=7)
    # 60, not 15. The fan-out is a filesystem walk of one opp dir plus a match
    # against the already-loaded Wispr cache -- no API call, no network. Measured
    # 9/17/26 on the live 45-opp board: --max-deep 15 took 2s and found 1 finding,
    # --max-deep 60 took 3s and found 3. One second bought 22 more opps and two real
    # meetings that had no SE Activity entry. 15 was rationing something cheap.
    s.add_argument("--max-deep", type=int, default=60,
                   help="runaway guard on opps that get the evidence fan-out; "
                        "the run says so when it bites")
    s.add_argument("--push", action="store_true", help="queue findings to the dispatch inbox")
    s.add_argument("--json", action="store_true",
                  help="findings + suppression state (pattern, slug, until) as JSON")
    s.set_defaults(fn=cmd_triage)

    s = sub.add_parser("doctor", help="what is configured, what is missing, how to fix it")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("fields", help="SE field reference (on demand)")
    s.add_argument("section", nargs="?", choices=["write", "never", "dead", "rep"])
    s.set_defaults(fn=cmd_fields)

    s = sub.add_parser("rep", help="rep/AE-entered opp data, READ-ONLY (separate from SE fields)")
    s.add_argument("ref", nargs="?", help="dir slug or SF opp id; omit for the open-pipeline rollup")
    s.add_argument("--since", help="YYYY-MM-DD or M/D/YY")
    s.add_argument("--full", action="store_true", help="untruncated text, all rows")
    s.add_argument("--section", action="append",
                  choices=["deal", "nextSteps", "meddpicc", "qualification", "narrative",
                           "activity", "notes", "files", "changes", "contacts"],
                  help="repeatable; default is every section")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=rep.cmd_rep)

    s = sub.add_parser("brief", help="a budgeted slice of an opp's OPP.md, not the whole file")
    s.add_argument("ref")
    s.add_argument("--since", help="YYYY-MM-DD or M/D/YY — widen the Log window (default: 30d ago)")
    s.add_argument("--grep", help="regex over full Log entries; prints matching bodies, not headlines")
    s.add_argument("--section", action="append",
                  help="repeatable; replaces the default Snapshot/Decisions/Risks list")
    s.add_argument("--budget", type=int, default=oppmd.DEFAULT_BUDGET_TOKENS,
                  help=f"token cap, measured as bytes/4 (default {oppmd.DEFAULT_BUDGET_TOKENS})")
    s.add_argument("--full", action="store_true", help="print the raw file unchanged")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_brief)

    s = sub.add_parser("log", help="append a dated Log entry to an opp's OPP.md without reading it")
    s.add_argument("ref")
    s.add_argument("text", help="entry text; inserted above the newest existing entry")
    s.add_argument("--date", help="YYYY-MM-DD or M/D/YY (default: today)")
    s.set_defaults(fn=cmd_log)

    a = p.parse_args()
    if not a.cmd:
        rc = cmd_overview(a)
    else:
        rc = a.fn(a)
    # A command's return value is its exit code when it bothers to give one. Most
    # return None and mean 0. `triage --push` returns E_PARTIAL when it was asked to
    # queue work and could not read the inbox to do it -- before this, that return was
    # discarded here and the process exited 0, which is how two nightly day-closes
    # queued nothing and still looked like they had worked.
    #
    # Guarded on `isinstance(rc, int)` rather than truthiness: a command that returns
    # some other object is not declaring an exit code, and must not be read as one.
    if isinstance(rc, int) and rc:
        sys.stdout.flush()
        sys.exit(rc)
    # A command that finished while a declared source went unread did NOT do what it
    # was asked. Say so in the exit code, not only in stdout that nobody parses.
    if _GAPS:
        sys.stdout.flush()
        print("\nincomplete: " + "; ".join(
            f"{g['source']} ({g['reason']})" for g in _GAPS), file=sys.stderr)
        sys.exit(E_PARTIAL)


def run():
    """Console-script / zipapp entry point. Signal handling lives here so that both
    `python -m opp_axi` and the installed script behave identically."""
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:
        sys.exit(0)


if __name__ == "__main__":
    run()
