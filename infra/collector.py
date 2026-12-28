#!/usr/bin/env python3
"""Collector: runs on the machine where the AI tools are logged in, pushes to the aggregator.

Sources that only the collector machine can reach:
  * Claude   - this machine's Claude Code stays logged in, so its access token works.
  * Antigravity - its quota RPC is served by a local language_server on loopback.
  * Codex    - the ChatGPT plan quota, read with the Codex CLI's stored access token.
  * Muse     - Muse Code (Meta) 5-hour and weekly windows, from the Muse CLI's login
    handshake, with dev.meta.ai as the fallback while no 5-hour window is active.
  * tokens   - Claude Code token history from the local session logs, with a costing.
  * codex_tokens - Codex CLI token history from its local session rollouts, priced at
    OpenAI's published list rates.
  * grok_tokens - Grok CLI token history from its session update logs, with the cost the
    CLI itself records per turn.
  * agy_tokens - agy (Antigravity CLI) and Antigravity IDE token history, decoded from
    the protobuf step metadata in their conversation SQLite files.

Only computed percentages are pushed. No credentials leave this machine.
Read-only with respect to Claude's credential file: if the access token has expired we
report it and let Claude Code refresh on its own, rather than racing it for a write.

Config lives in ~/.ai-usage-collector/config.json:
  {"aggregator": "http://100.x.x.x:8756", "token": "shared secret",
   "providers": ["claude", "antigravity", "codex", "tokens"], "currency": "AUD",
   "ntfy_url": "https://ntfy.sh/your-topic"}   # optional, aggregator-down alert
Leave a provider out of the list and its key is never pushed, so the phone shows no
row for it rather than an error.
"""
import datetime, glob, json, os, re, ssl, subprocess, sys, time, urllib.request, urllib.error

STATE_DIR = os.path.expanduser("~/.ai-usage-collector")
os.makedirs(STATE_DIR, exist_ok=True)
try:
    CFG = json.load(open(os.path.join(STATE_DIR, "config.json")))
except Exception:
    CFG = {}
AGG = CFG.get("aggregator", "http://100.x.x.x:8756").rstrip("/") + "/push"
TOKEN = CFG.get("token", "REPLACE_ME")
PROVIDERS = CFG.get("providers", ["claude", "antigravity", "codex", "tokens", "codex_tokens",
                                  "grok_tokens", "agy_tokens"])
CURRENCY = CFG.get("currency", "USD")
ACTIVITY_RULES = CFG.get("activity_rules", [])
NTFY_URL = CFG.get("ntfy_url")
AGG_WATCH = os.path.join(STATE_DIR, "aggregator-watch.json")
UNPRICED_SEEN = os.path.join(STATE_DIR, "unpriced-seen.json")
AGG_ALERT_H = 2      # the aggregator watches the collector the same way, so match its threshold
AGG_GAP = 2700       # a longer gap between runs is the M5 asleep, not a continuous outage
CREDS = os.path.expanduser("~/.claude/.credentials.json")
CLAUDE_BIN = os.path.expanduser("~/.local/bin/claude")
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"

_noverify = ssl.create_default_context()
_noverify.check_hostname = False
_noverify.verify_mode = ssl.CERT_NONE


def _read_claude_oauth():
    blob = json.load(open(CREDS))
    return blob.get("claudeAiOauth", blob)


def _refresh_claude_cli():
    """The desktop app does not refresh the CLI's token, so with no terminal session it lapses
    (2026-11-19). A one-turn Haiku prompt makes the CLI refresh and write its own file."""
    try:
        subprocess.run([CLAUDE_BIN, "-p", "reply ok", "--model", "haiku", "--max-turns", "1"],
                       cwd=STATE_DIR, capture_output=True, timeout=120)
    except Exception:
        pass


def fetch_claude():
    try:
        o = _read_claude_oauth()
    except Exception:
        return {"error": "no_credentials_file"}
    if o.get("accessToken") and (o.get("expiresAt") or 0) <= time.time() * 1000:
        _refresh_claude_cli()
        try:
            o = _read_claude_oauth()
        except Exception:
            return {"error": "no_credentials_file"}
    tok = o.get("accessToken")
    if not tok:
        return {"error": "no_access_token"}
    if (o.get("expiresAt") or 0) <= time.time() * 1000:
        return {"error": "access_token_expired"}

    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": "Bearer " + tok,
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "claude-cli/1.0"})
    try:
        b = json.loads(urllib.request.urlopen(req, timeout=20).read())
    except urllib.error.HTTPError as e:
        return {"error": "http_%s" % e.code}
    except Exception as e:
        return {"error": type(e).__name__}

    limits = {}
    for L in b.get("limits") or []:
        model = ((L.get("scope") or {}).get("model") or {}).get("display_name")
        limits[L.get("kind")] = {"percent": L.get("percent"),
                                 "resets_at": L.get("resets_at"), "model": model}
    return {"ok": True,
            "five_hour": (b.get("five_hour") or {}).get("utilization"),
            "seven_day": (b.get("seven_day") or {}).get("utilization"),
            "limits": limits, "limit_reset": _claude_limit_reset(tok)}


def _claude_limit_reset(tok):
    """Promotional usage-limit resets (e.g. the Opus 5.5 launch grant). Only reported to a
    caller that identifies as the CLI: anything else gets eligible false, reason "surface",
    and an empty list, which would read as "no reset" when one is held."""
    req = urllib.request.Request(USAGE_URL + "?cedar_ember=1&skip_spend=1", headers={
        "Authorization": "Bearer " + tok,
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "claude-cli/2.1.280 (external, cli)"})
    try:
        c = json.loads(urllib.request.urlopen(req, timeout=20).read()).get("cedar_ember") or {}
    except Exception:
        return None
    grants = [g for g in c.get("grants") or [] if (g.get("resets_left") or 0) > 0]
    if not grants:
        return {"left": 0}
    grants.sort(key=lambda g: g.get("ends_at") or "9")
    g = grants[0]
    # Each grant has its own expiry and scope: a Fable-only reset good until March must not
    # look as if it lapses with a full reset that ends this week.
    return {"left": sum(x["resets_left"] for x in grants), "label": g.get("label"),
            "expires_at": g.get("ends_at"), "usable_now": bool(g.get("usable_now")),
            "grants": [{"left": x["resets_left"], "expires_at": x.get("ends_at"),
                        "all_models": "seven_day" in (x.get("clears") or [])} for x in grants]}


AG_DAEMON_DIR = os.path.expanduser("~/.gemini/antigravity/daemon")


def _antigravity_daemon(pid):
    """Antigravity 2.34 no longer passes --csrf_token; it writes one hub_<port>.json per
    launch and leaves the old ones behind, so match on the live pid. 2.42 serves plain
    HTTP only and writes httpsPort 0."""
    for f in glob.glob(os.path.join(AG_DAEMON_DIR, "hub_*.json")):
        try:
            d = json.load(open(f))
        except Exception:
            continue
        if str(d.get("pid")) != str(pid) or not d.get("csrfToken"):
            continue
        if d.get("httpsPort"):
            return "https://127.0.0.1:%s" % d["httpsPort"], d["csrfToken"]
        if d.get("httpPort"):
            return "http://127.0.0.1:%s" % d["httpPort"], d["csrfToken"]
    return None, "no_endpoint"


def _antigravity_endpoint():
    """(base url, csrf token), or (None, reason). The language server picks a fresh port
    and token on every launch, and Antigravity updates keep moving where it says so: that
    is `no_endpoint`, a collector fault, not `not_running`."""
    pid = subprocess.run(["pgrep", "-f", "language_server --standalone"],
                         capture_output=True, text=True).stdout.split()
    if not pid:
        return None, "not_running"
    pid = pid[0]
    cmd = subprocess.run(["ps", "-p", pid, "-o", "command="],
                         capture_output=True, text=True).stdout
    m = re.search(r"--csrf_token\s+(\S+)", cmd)
    if not m:
        return _antigravity_daemon(pid)
    ports = subprocess.run(["lsof", "-nP", "-a", "-p", pid, "-iTCP", "-sTCP:LISTEN"],
                           capture_output=True, text=True).stdout
    p = re.findall(r"127\.0\.0\.1:(\d+)", ports)
    return ("https://127.0.0.1:%s" % p[0], m.group(1)) if p else (None, "no_endpoint")


AG_CACHE = os.path.join(STATE_DIR, "antigravity.json")


def _antigravity_last_good(error):
    """Quitting Antigravity used to blank the rows on the phone, which reads the same as
    'you have plenty left'. Keep serving the last reading, labelled with its age."""
    try:
        c = json.load(open(AG_CACHE))
    except Exception:
        return {"error": error}
    return {"ok": True, "groups": c["groups"], "error": error,
            "reading_age": int(time.time()) - c["at"]}


def fetch_antigravity():
    base, csrf = _antigravity_endpoint()
    if not base:
        return _antigravity_last_good(csrf)
    url = base + "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
    req = urllib.request.Request(url, data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json",
                                          "x-codeium-csrf-token": csrf})
    try:
        d = json.loads(urllib.request.urlopen(req, timeout=15, context=_noverify).read())
    except urllib.error.HTTPError as e:
        return _antigravity_last_good("http_%s" % e.code)
    except Exception as e:
        return _antigravity_last_good(type(e).__name__)

    groups = []
    for g in (d.get("response") or {}).get("groups") or []:
        entry = {"name": g.get("displayName")}
        for b in g.get("buckets") or []:
            frac = b.get("remainingFraction")
            # The API reports what is LEFT; everything else in this widget reports
            # what has been USED, so invert here rather than at display time.
            used = None if frac is None else round(100 * (1 - frac))
            key = "weekly" if b.get("window") == "weekly" else "five_hour"
            entry[key + "_used"] = used
            entry[key + "_resets_at"] = b.get("resetTime")
        groups.append(entry)
    if not groups:
        return _antigravity_last_good("no_groups")
    try:
        json.dump({"at": int(time.time()), "groups": groups}, open(AG_CACHE, "w"))
    except Exception:
        pass
    return {"ok": True, "groups": groups}


CODEX_AUTH = os.path.expanduser("~/.codex/auth.json")
# wham/usage is the CLI's current path and Cloudflare passes even Apple python's LibreSSL
# there; codex/usage 403s LibreSSL on every call. Same payload on both, so try them in order.
CODEX_URLS = ("https://chatgpt.com/backend-api/wham/usage",
              "https://chatgpt.com/backend-api/codex/usage")
CODEX_CREDITS_URL = "https://chatgpt.com/backend-api/codex/rate-limit-reset-credits"
CODEX_CACHE = os.path.join(STATE_DIR, "codex.json")


def _num(v):
    """The balance arrives as a decimal string."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _codex_last_good(error):
    """Same hazard as Antigravity: an empty row looks exactly like 0% used."""
    try:
        c = json.load(open(CODEX_CACHE))
    except Exception:
        return {"error": error}
    return {"ok": True, "plan": c.get("plan"), "windows": c["windows"],
            "credits": c.get("credits"), "reset_credits": c.get("reset_credits"),
            "reset_credits_applicable": c.get("reset_credits_applicable"),
            "reset_credit_expires_at": c.get("reset_credit_expires_at"),
            "error": error, "reading_age": int(time.time()) - c["at"]}


def fetch_codex():
    """ChatGPT plan quota behind Codex, from the endpoint the CLI's own status uses.

    Read-only on the credential file: the Codex CLI refreshes its own token (10-day
    life), so an expired one is reported rather than raced for a write.
    """
    try:
        a = json.load(open(CODEX_AUTH))["tokens"]
    except Exception:
        return _codex_last_good("no_credentials_file")
    headers = {"Authorization": "Bearer " + a["access_token"],
               "chatgpt-account-id": a.get("account_id", ""),
               "User-Agent": "codex-cli", "Accept": "application/json"}
    # chatgpt.com's Cloudflare edge answers about 1 request in 10 with a 403 challenge page,
    # in bursts that clear within seconds (measured 2026-10-09), so retry before freezing.
    for attempt in range(4):
        try:
            d = json.loads(urllib.request.urlopen(urllib.request.Request(
                CODEX_URLS[attempt % 2], headers=headers), timeout=20).read())
            break
        except urllib.error.HTTPError as e:
            if e.code == 403 and attempt < 3:
                time.sleep(5)
                continue
            return _codex_last_good("auth_expired" if e.code == 401 else "http_%s" % e.code)
        except Exception as e:
            return _codex_last_good(type(e).__name__)

    rl = d.get("rate_limit") or {}
    windows = []
    for key in ("primary_window", "secondary_window"):
        w = rl.get(key)
        if not w:
            continue
        secs = w.get("limit_window_seconds") or 0
        resets = w.get("reset_at")
        windows.append({
            # Which window is primary varies by plan, so label from its length.
            "label": "weekly" if secs >= 86400 else "5-hour",
            "percent": w.get("used_percent"),
            "window_seconds": secs,
            "resets_at": None if not resets else time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(resets))})
    if not windows:
        return _codex_last_good("no_windows")

    # Credits and reset credits are the two levers left once a window is spent, and the
    # ChatGPT app shows them alongside the bar, so carry them rather than only the bar.
    cr = d.get("credits") or {}
    _rlrc = d.get("rate_limit_reset_credits") or {}
    out = {"ok": True, "plan": d.get("plan_type"), "windows": windows,
           "credits": {"balance": _num(cr.get("balance")),
                       "unlimited": bool(cr.get("unlimited")),
                       "overage_limit_reached": bool(cr.get("overage_limit_reached"))},
           # Two counts, and they mean different things: how many resets are held, and
           # how many can be applied right now. Held-but-not-applicable is the normal
           # state until a window is actually exhausted, which is why ChatGPT's own
           # screen shows nothing while one sits on the account.
           "reset_credits": _rlrc.get("available_count"),
           "reset_credits_applicable": _rlrc.get("applicable_available_count"),
           "reset_credit_expires_at": None}
    # A credit expires about 30 days after it is granted, so the soonest expiry is what
    # decides whether banking one is still safe. Only asked for when one is held.
    if _rlrc.get("available_count"):
        try:
            rc = json.loads(urllib.request.urlopen(
                urllib.request.Request(CODEX_CREDITS_URL, headers=headers), timeout=20).read())
            exp = sorted(c["expires_at"][:19] + "Z" for c in rc.get("credits") or []
                         if c.get("status") == "available" and c.get("expires_at"))
            out["reset_credit_expires_at"] = exp[0] if exp else None
        except Exception:
            pass
    try:
        json.dump({"at": int(time.time()), **out}, open(CODEX_CACHE, "w"))
    except Exception:
        pass
    return out


# USD per million tokens, list price. Cache write is 1.25x input for a 5-minute entry
# and 2x for a 1-hour one; cache read is 0.1x input except where
# CACHE_READ_MULT_OVERRIDE says otherwise.
PRICING = {
    # OpenAI standard tier, short context, verified 2026-09-06 at
    # developers.openai.com/api/docs/pricing. Cached input is 0.1x and cache writes
    # 1.25x for these too, so the same multipliers apply. gpt-5.6-sol and gpt-5.5
    # corrected 2026-12-22 to the page's 5/30.
    "gpt-6-astra":       (10.0, 50.0),
    # gpt-6.2-astra verified 2026-11-29 at the same page: 8/40, cached input 0.40,
    # 30-minute cache write 10.00. Its cached input is 0.05x, hence the override below.
    "gpt-6.2-astra":     (8.0, 40.0),
    # gpt-6.3-astra and gpt-6.2-sol verified 2026-12-18 at the same page: 8/40 and
    # 2/10, cached input 0.40 and 0.10 (0.05x, overrides below).
    "gpt-6.3-astra":     (8.0, 40.0),
    "gpt-6.2-sol":       (2.0, 10.0),
    # gpt-6.1-sol verified 2026-12-22 at the same page: 2/10, cached input 0.10.
    "gpt-6.1-sol":       (2.0, 10.0),
    # gpt-6-sol and gpt-6-luna verified 2026-09-28 at the same page.
    "gpt-6-sol":         (2.0, 10.0),
    "gpt-6-luna":        (0.1, 0.5),
    "gpt-5.6-sol":       (5.0, 30.0),
    "gpt-5.6-terra":     (2.0, 12.0),
    "gpt-5.6-luna":      (0.2, 1.2),
    "gpt-5.5":           (5.0, 30.0),
    # Gemini API paid tier, verified 2026-09-06 at ai.google.dev/gemini-api/docs/pricing.
    # The Flash rows are the rate to 2026-12-31; PRICE_CHANGES has the next one. Cached
    # input is 0.1x here too. Gemini bills no cache-write premium (storage per hour
    # instead), and agy records no cache-write field, so that term is always zero.
    "gemini-3.8-flash":  (0.75, 3.75),
    "gemini-3.7-flash":  (0.75, 3.75),
    "gemini-3.6-flash":  (0.75, 3.75),
    "gemini-3.1-pro":    (2.0, 12.0),
    # Neon verified 2026-12-28 at the same page: 3/15, cached input 0.15 (0.05x, override
    # below). Argon is withdrawn; its introductory 2/10 ended 2026-11-30 (Gemini API
    # changelog), so PRICE_CHANGES has its 4/20, cached input 0.20.
    "gemini-4-neon":     (3.0, 15.0),
    "gemini-4-argon":    (2.0, 10.0),
    # Claude rows verified 2026-11-08 at platform.claude.com/docs/en/about-claude/pricing.
    # Every version needs its own row: _lookup will not lend claude-opus-5's row to
    # claude-opus-5-5.
    # Fable 5.2 verified 2026-11-29 at the same page: 8/40, cache hits 0.20.
    "claude-fable-5-2":  (8.0, 40.0),
    "claude-fable-5-1":  (10.0, 50.0),
    "claude-fable-5":    (10.0, 50.0),
    # Opus 5.6 and Sonnet 5.6 verified 2026-12-22: same rates as 5.5, cache hits 0.05x.
    "claude-opus-5-6":   (4.0, 20.0),
    "claude-opus-5-5":   (4.0, 20.0),
    "claude-opus-5":     (5.0, 25.0),
    "claude-opus-4-8":   (5.0, 25.0),
    "claude-opus-4-7":   (5.0, 25.0),
    "claude-opus-4-6":   (5.0, 25.0),
    "claude-sonnet-5-6": (2.0, 10.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-sonnet-5":   (2.0, 10.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    # Haiku 5.5 is tiered by prompt size (0.50/2.50 over 100K tokens). The scan
    # records no per-request prompt size, and Claude Code's Haiku calls are short
    # auxiliary ones, so the up-to-100K rate is used.
    "claude-haiku-5-5":  (0.10, 0.50),
    "claude-haiku-4-5":  (1.0, 5.0),
}
# Published price changes: model -> (first day of the new rate, new row). Usage from that
# day on takes the new row; earlier usage keeps its PRICING row. 3.6 and 3.8 Flash
# re-verified 2026-12-28. 3.7 Flash has left Google's page; its change is as read there
# on 2026-09-06.
PRICE_CHANGES = {
    "gemini-4-argon":    ("2026-12-01", (4.0, 20.0)),
    "gemini-3.8-flash":  ("2027-01-01", (1.5, 7.5)),
    "gemini-3.7-flash":  ("2027-01-01", (1.5, 7.5)),
    "gemini-3.6-flash":  ("2027-01-01", (1.5, 7.5)),
}
CACHE_WRITE_MULT = 1.25       # 5-minute writes
CACHE_WRITE_1H_MULT = 2.0     # 1-hour writes, which are most of Claude Code's
CACHE_READ_MULT = 0.1
# Models whose cache hits are priced below the usual 0.1x of base input.
CACHE_READ_MULT_OVERRIDE = {
    "claude-opus-5-6":   0.05,
    "claude-opus-5-5":   0.05,
    "claude-sonnet-5-6": 0.05,
    "claude-sonnet-5-5": 0.05,
    "gemini-4-neon":     0.05,
    "gemini-4-argon":    0.05,
    "gpt-6.2-astra":     0.05,
    "gpt-6.3-astra":     0.05,
    "gpt-6.2-sol":       0.05,
    "gpt-6.1-sol":       0.05,
    "claude-fable-5-2":  0.025,
    "claude-fable-5-1":  0.025,
    "claude-mythos-5-1": 0.025,
}


FX_CACHE = os.path.join(STATE_DIR, "fx.json")
FX_URL = "https://open.er-api.com/v6/latest/USD"
FX_TTL = 86400


def fx_rate():
    """Live USD -> CURRENCY, cached daily. API prices are USD.

    Falls back to the cached rate (even if stale) rather than silently emitting
    USD figures under another currency's label.
    """
    if CURRENCY == "USD":
        return 1.0, None, False
    try:
        c = json.load(open(FX_CACHE))
        if time.time() - c.get("at", 0) < FX_TTL and c.get("currency") == CURRENCY:
            return c["rate"], c["as_of"], False
    except Exception:
        pass
    try:
        d = json.loads(urllib.request.urlopen(FX_URL, timeout=15).read())
        rate, as_of = d["rates"][CURRENCY], d.get("time_last_update_utc")
        json.dump({"at": int(time.time()), "rate": rate, "as_of": as_of,
                   "currency": CURRENCY}, open(FX_CACHE, "w"))
        return rate, as_of, False
    except Exception:
        try:
            c = json.load(open(FX_CACHE))
            return c["rate"], c["as_of"], True      # stale, but flagged
        except Exception:
            return None, None, False


def _lookup(table, model):
    """A model's own row, else its base model's when the last segment is a snapshot date
    or a variant tag (-20251001, -thinking, -high). A short numeric last segment is a
    version, and a new version has its own prices: lending claude-fable-5's row to
    claude-fable-5-2 overcharged it 2.4x, the third release mispriced that way. Such a
    model stays unpriced, and _watch_unpriced says so, until it has a row."""
    if model in table:
        return table[model]
    base, _, tail = model.rpartition("-")
    if tail.isdigit() and len(tail) != 8:
        return None
    return table.get(base)


CACHE_1H = "cache_creation_1h_input_tokens"


def _usd_parts(model, c, day=""):
    """USD at list rates for one model's token counter, split by type. None if unpriced.
    Without a day, the PRICING row applies."""
    base = _lookup(PRICING, model)
    if not base:
        return None
    change = _lookup(PRICE_CHANGES, model)
    if change and day >= change[0]:
        base = change[1]
    inp, outp = base
    read_mult = _lookup(CACHE_READ_MULT_OVERRIDE, model) or CACHE_READ_MULT
    hour = c.get(CACHE_1H, 0)     # a subset of cache_creation_input_tokens
    return {
        "input": c["input_tokens"] / 1e6 * inp,
        "output": c["output_tokens"] / 1e6 * outp,
        "cache_write": ((c["cache_creation_input_tokens"] - hour) * CACHE_WRITE_MULT
                        + hour * CACHE_WRITE_1H_MULT) / 1e6 * inp,
        "cache_read": c["cache_read_input_tokens"] / 1e6 * inp * read_mult,
    }


def price(bymodel):
    """What this usage would have cost at list API rates, had it not been on a plan.
    Keys are a model, or (model, day) where a dated price change can apply."""
    per_type = {"input": 0.0, "output": 0.0, "cache_write": 0.0, "cache_read": 0.0}
    costs, unpriced = {}, {}
    for key, c in bymodel.items():
        model, day = key if isinstance(key, tuple) else (key, "")
        parts = _usd_parts(model, c, day)
        if not parts:
            unpriced[model] = unpriced.get(model, 0) + sum(
                c.get(k, 0) for k in ("input_tokens", "output_tokens",
                                     "cache_creation_input_tokens", "cache_read_input_tokens"))
            continue
        row = costs.setdefault(model, dict.fromkeys(per_type, 0.0))
        for k, v in parts.items():
            per_type[k] += v
            row[k] += v
    for model, tokens in unpriced.items():
        print("WARNING: Unpriced model %s (%d tokens)" % (model, tokens), file=sys.stderr)
    rows = [{"model": model,
             "cost": round(sum(parts.values()), 2),
             "by_type": {k: round(v, 2) for k, v in parts.items()}}
            for model, parts in costs.items()]
    fx, as_of, stale = fx_rate()
    if not fx:
        return {"error": "no_fx_rate"}

    for r in rows:
        r["cost"] = round(r["cost"] * fx, 2)
        r["by_type"] = {k: round(v * fx, 2) for k, v in r["by_type"].items()}
    rows.sort(key=lambda r: -r["cost"])

    if CURRENCY == "USD":
        basis = ("list API rates in USD; cache write 1.25x input (5-minute) or 2x (1-hour), "
                 "cache read 0.1x (0.05x Opus/Sonnet 5.5 and 5.6, GPT-6.1 to 6.3, Gemini 4, 0.025x Fable 5.1 and 5.2)")
    else:
        basis = ("list API rates converted at %.4f USD/%s (%s); "
                 "cache write 1.25x input (5-minute) or 2x (1-hour), cache read 0.1x "
                 "(0.05x Opus/Sonnet 5.5 and 5.6, GPT-6.1 to 6.3, Gemini 4, 0.025x Fable 5.1 and 5.2)"
                 % (fx, CURRENCY, as_of or "unknown"))
    if stale:
        basis = "STALE RATE - " + basis
    return {"currency": CURRENCY,
            "total": round(sum(per_type.values()) * fx, 2),
            "by_type": {k: round(v * fx, 2) for k, v in per_type.items()},
            "by_model": rows,
            "unpriced": list(unpriced),
            "fx_rate": fx,
            "fx_as_of": as_of,
            "fx_stale": stale,
            "basis": basis}


MUSE_BIN = os.path.expanduser("~/.local/bin/muse")
MUSE_WEB = "https://dev.meta.ai"
MUSE_COOKIE = os.path.join(STATE_DIR, "muse-cookie.txt")   # dev.meta.ai session, chmod 600
MUSE_CACHE = os.path.join(STATE_DIR, "muse.json")


def _muse_usage():
    """`muse usage --json`, which costs no quota. Returns (reply, error).

    The CLI reads its own Keychain item. Reading that item with `security` instead raised a
    macOS password prompt again and again: an Always Allow grant did not outlast the CLI's
    next token refresh.
    """
    try:
        r = subprocess.run([MUSE_BIN, "usage", "--json"], capture_output=True, text=True, timeout=30,
                           env={**os.environ, "MUSE_NO_AUTO_UPDATE": "1"})
    except subprocess.TimeoutExpired:
        return None, "cli_timeout"
    except OSError:
        return None, "no_cli"
    try:
        d = json.loads(r.stdout)
    except ValueError:
        return None, "cli_exit_%s" % r.returncode
    return (d, None) if isinstance(d, dict) else (None, "cli_bad_shape")


def _muse_iso(v):
    """Reset stamps arrive as epoch seconds, epoch milliseconds or ISO text."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(v / 1000 if v > 1e11 else v))
    return str(v)


def _muse_web(tier):
    """dev.meta.ai team quota, for when the login omits usage because no 5-hour window is active.

    Uses the browser session cookie Campbell pastes into muse-cookie.txt. The team comes from
    config `muse_team_id`, else the only team the session can see.
    """
    try:
        cookie = open(MUSE_COOKIE).read().strip()
    except Exception:
        return None, "no_web_cookie"
    if "=" not in cookie:
        cookie = "llama_dev_sess=" + cookie
    headers = {"Cookie": cookie, "Accept": "application/json", "User-Agent": "ai-usage-collector"}

    def get(path):
        return json.loads(urllib.request.urlopen(urllib.request.Request(
            MUSE_WEB + path, headers=headers), timeout=15).read())
    try:
        team = CFG.get("muse_team_id")
        if not team:
            teams = get("/api/portal/teams")
            if isinstance(teams, dict):
                teams = teams.get("teams") or teams.get("data") or []
            if len(teams) != 1:
                return None, "web_team_ambiguous"
            team = teams[0].get("id") or teams[0].get("team_id")
        q = get("/api/portal/teams/%s/subscription-quota" % team)
        q = q.get("subscription_quota") or q
    except urllib.error.HTTPError as e:
        return None, "web_auth_expired" if e.code in (401, 403) else "web_http_%s" % e.code
    except Exception as e:
        return None, "web_" + type(e).__name__
    if tier and q.get("tier") and q["tier"] != tier:
        return None, "web_tier_mismatch"

    def pct(used, limit):
        try:
            return round(100.0 * float(used) / float(limit), 1)
        except (TypeError, ValueError, ZeroDivisionError):
            return None
    weekly = pct(q.get("weekly_weighted_used"), q.get("weekly_weighted_limit"))
    if weekly is None:
        return None, "web_bad_shape"
    reset = _muse_iso(q.get("window_resets_at"))
    active = reset is not None and reset > time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return [{"label": "5-hour", "percent": pct(q.get("window_weighted_used"),
                                               q.get("window_weighted_limit")) if active else 0,
             "resets_at": reset if active else None},
            {"label": "weekly", "percent": weekly,
             "resets_at": _muse_iso(q.get("weekly_resets_at"))}], None


def _muse_last_good(error):
    """Same hazard as Antigravity and Codex: an empty row looks exactly like 0% used."""
    try:
        c = json.load(open(MUSE_CACHE))
    except Exception:
        return {"error": error}
    return {"ok": True, "plan": c.get("plan"), "source": c.get("source"),
            "windows": c["windows"], "error": error, "reading_age": int(time.time()) - c["at"]}


def fetch_muse():
    """Muse Code subscription windows from the CLI's own usage command.

    Meta omits the allowance while no 5-hour window is active, so dev.meta.ai fills that gap.
    """
    d, err = _muse_usage()
    if not d:
        return _muse_last_good(err)
    u = d.get("allowance")
    if u:
        def window(p):
            p = p or {}
            return (p.get("usedPercent", p.get("used_percent")),
                    _muse_iso(p.get("resetsAtMs", p.get("resets_at_ms"))))
        (w_pct, w_reset), (wk_pct, wk_reset) = window(u.get("window")), window(u.get("weekly"))
        if w_pct is None and wk_pct is None:
            return _muse_last_good("cli_bad_shape")
        plan = u.get("tier")
        windows = [{"label": "5-hour", "percent": w_pct, "resets_at": w_reset},
                   {"label": "weekly", "percent": wk_pct, "resets_at": wk_reset}]
        source = "login"
    elif d.get("reason") == "server_sent_no_usage":
        try:
            plan = json.load(open(MUSE_CACHE)).get("plan")
        except Exception:
            plan = None
        windows, err = _muse_web(plan)
        if not windows:
            return _muse_last_good("idle_" + err)
        source = "web"
    else:
        return _muse_last_good(str(d.get("reason") or "no_allowance"))
    out = {"ok": True, "plan": plan, "source": source, "windows": windows}
    try:
        json.dump({"at": int(time.time()), **out}, open(MUSE_CACHE, "w"))
    except Exception:
        pass
    return out


TOKEN_CACHE = os.path.join(STATE_DIR, "tokens.json")
TOKEN_TTL = 3600          # daily buckets do not need 20-minute granularity
TOKEN_DAYS = 60
PROJECTS = os.path.expanduser("~/.claude/projects")


def _week_start(now=None):
    """Start of the current weekly plan window as a transcript-comparable UTC string,
    from the reset time the last Claude reading recorded. None without a reading."""
    try:
        c = json.load(open(os.path.join(STATE_DIR, "claude.json")))
        reset = datetime.datetime.fromisoformat(c["limits"]["weekly_all"]["resets_at"])
    except Exception:
        return None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    # A reset already in the past is a reading from the old window: the new one began there.
    start = reset if reset <= now else reset - datetime.timedelta(days=7)
    return start.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _note_session(line, info):
    """Keep a session's title and opening prompt, the two things that say what it was for."""
    try:
        d = json.loads(line)
    except Exception:
        return False
    sid = d.get("sessionId")
    if not sid:
        return False
    if d.get("type") == "custom-title":
        info.setdefault(sid, {})["title"] = d.get("customTitle")
        return False
    if d.get("type") != "user" or d.get("isSidechain"):
        return False
    text = (d.get("message") or {}).get("content")
    if isinstance(text, list):
        text = " ".join(b.get("text", "") for b in text
                        if isinstance(b, dict) and b.get("type") == "text")
    text = (text or "").strip() if isinstance(text, str) else ""
    text = re.sub(r"^(\[Image[^\]]*\]\s*)+", "", text)       # pasted-image size notes
    # Harness-injected openers say nothing about the work, a slash command does.
    if not text or (text.startswith("<") and "<command-name>" not in text):
        return False
    info.setdefault(sid, {}).setdefault("prompt", text[:300])
    return True


def _session_kind(prompt, label):
    """What a session was for. The working directory alone hides most of it: scheduled
    and chained runs all start from the home directory. config.json may name activities
    with "activity_rules": [[regex, name], ...], tried against the directory label and
    the opening prompt."""
    prompt = prompt or ""
    for pattern, name in ACTIVITY_RULES:
        if re.search(pattern, label + "\n" + prompt, re.I):
            return name
    m = (re.search(r"<command-name>/([\w:-]+)", prompt)
         or re.match(r"Base directory for this skill: \S*/skills/([\w-]+)", prompt)
         or re.match(r"(?:Run )?/([a-z][\w:-]+)", prompt))
    return "skill: " + m.group(1) if m else label


def _week_split(week, info, start):
    """Share of this week's list-rate cost per model, per activity and for the largest
    sessions. `week` maps (session id, model) -> token counter; `info` maps session id
    -> {label, title, prompt}. Shares, not dollars: the plan's own weighting is not
    published, so list price is the proxy. A model with no price row cannot have a share,
    so it is listed under `unpriced` with its billed tokens instead of vanishing."""
    by_model, by_kind, by_sess, unpriced = {}, {}, {}, {}
    for (sid, model), c in week.items():
        parts = _usd_parts(model, c)
        if not parts:
            if not model.startswith("<"):
                unpriced[model] = unpriced.get(model, 0) + (
                    c["input_tokens"] + c["output_tokens"] + c["cache_creation_input_tokens"])
            continue
        usd = sum(parts.values())
        i = info.get(sid) or {}
        kind = _session_kind(i.get("prompt"), i.get("label") or "unknown")
        by_model[model] = by_model.get(model, 0.0) + usd
        by_kind[kind] = by_kind.get(kind, 0.0) + usd
        by_sess[sid] = by_sess.get(sid, 0.0) + usd
    total = sum(by_model.values())
    top = lambda d, n: sorted(d.items(), key=lambda kv: -kv[1])[:n]
    out = {"start": start + "Z", "by_model": [], "by_activity": [], "sessions": [],
           "unpriced": [{"name": k, "tokens": v} for k, v in top(unpriced, 8)]}
    if not total:
        return out
    out["by_model"] = [{"name": k, "share": round(v / total, 4)} for k, v in top(by_model, 8)]
    out["by_activity"] = [{"name": k, "share": round(v / total, 4)} for k, v in top(by_kind, 10)]
    for sid, v in top(by_sess, 8):
        i = info.get(sid) or {}
        kind = _session_kind(i.get("prompt"), i.get("label") or "unknown")
        out["sessions"].append({"id": sid[:8], "share": round(v / total, 4), "activity": kind,
                                "name": i.get("title") or (
                                    kind if kind != i.get("label") else (i.get("prompt") or kind)[:60])})
    return out


def fetch_tokens():
    """Lifetime + daily Claude Code token usage, read from local session logs.

    A full rescan of the whole corpus takes ~5s, so it just rescans rather than
    keeping an incremental index -- resumed sessions can copy earlier messages into
    new files, and a full pass with global de-duplication by message id is the only
    way to avoid double counting them.
    """
    try:
        cached = json.load(open(TOKEN_CACHE))
        if time.time() - cached.get("at", 0) < TOKEN_TTL:
            return cached["data"]
    except Exception:
        pass

    import collections
    tot = collections.Counter()
    byday = collections.defaultdict(collections.Counter)
    models = collections.Counter()
    bymodel = collections.defaultdict(collections.Counter)   # tokens per model, for costing
    seen = set()
    msgs = 0
    msgs_raw = 0        # every logged assistant entry, matching Claude Code's own counter
    keys = ("input_tokens", "output_tokens",
            "cache_creation_input_tokens", "cache_read_input_tokens")
    byproj = collections.Counter()
    wk_start = _week_start()
    wk_epoch = wk_start and datetime.datetime.fromisoformat(wk_start + "+00:00").timestamp()
    week = collections.defaultdict(collections.Counter)      # (session id, model) -> tokens
    info = {}                                                # session id -> label, title, prompt

    for root, _dirs, files in os.walk(PROJECTS):
        rel = os.path.relpath(root, PROJECTS).split(os.sep)[0]
        label = _activity(_claude_project_path(rel)) if rel != "." else "unknown"
        for fn in files:
            if not fn.endswith(".jsonl"):
                continue
            path = os.path.join(root, fn)
            try:
                # Only this week's main transcripts are read for what the session was for.
                recent = bool(wk_epoch) and os.path.getmtime(path) >= wk_epoch
                want_prompt = recent and "subagents" not in root
                for line in open(path, "r", errors="replace"):
                    if '"usage"' not in line:
                        if recent and '"custom-title"' in line:
                            _note_session(line, info)
                        elif want_prompt and '"type":"user"' in line:
                            want_prompt = not _note_session(line, info)
                        continue
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    m = d.get("message") or {}
                    u = m.get("usage") or d.get("usage")
                    if not isinstance(u, dict):
                        continue
                    if (m.get("role") or d.get("role")) == "assistant":
                        msgs_raw += 1
                    mid = m.get("id")
                    if mid:
                        # One API message can span several logged lines (text + tool_use
                        # blocks). Tokens must be counted once, or they inflate ~2.3x.
                        if mid in seen:
                            continue
                        seen.add(mid)
                    hour = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
                    day = (d.get("timestamp") or "")[:10]
                    for k in keys:
                        v = u.get(k, 0) or 0
                        tot[k] += v
                        if day:
                            byday[day][k] += v
                    if day:
                        byday[day]["messages"] += 1
                    byproj[label] += ((u.get("input_tokens", 0) or 0) + (u.get("output_tokens", 0) or 0)
                                      + (u.get("cache_creation_input_tokens", 0) or 0))
                    if m.get("model"):
                        models[m["model"]] += 1
                        for k in keys:
                            bymodel[m["model"]][k] += u.get(k, 0) or 0
                        bymodel[m["model"]][CACHE_1H] += hour
                        if wk_start and (d.get("timestamp") or "") >= wk_start:
                            sid = d.get("sessionId") or fn[:-6]
                            info.setdefault(sid, {}).setdefault("label", label)
                            for k in keys:
                                week[(sid, m["model"])][k] += u.get(k, 0) or 0
                            week[(sid, m["model"])][CACHE_1H] += hour
                    msgs += 1
            except Exception:
                pass

    if not msgs:
        return {"error": "no_sessions"}

    billed = tot["input_tokens"] + tot["output_tokens"] + tot["cache_creation_input_tokens"]
    days = sorted(byday)[-TOKEN_DAYS:]
    data = {
        "ok": True,
        "messages": msgs_raw or msgs,
        "api_messages": msgs,
        "billed": billed,
        "cache_read": tot["cache_read_input_tokens"],
        "input": tot["input_tokens"],
        "output": tot["output_tokens"],
        "cache_creation": tot["cache_creation_input_tokens"],
        "models": dict(models.most_common(8)),
        "cost": price(bymodel),
        "by_project": _top_projects(byproj),
        "week": _week_split(week, info, wk_start) if wk_start else None,
        "days": [{"d": d,
                  "billed": (byday[d]["input_tokens"] + byday[d]["output_tokens"]
                             + byday[d]["cache_creation_input_tokens"]),
                  "msgs": byday[d]["messages"]} for d in days],
    }
    try:
        json.dump({"at": int(time.time()), "data": data}, open(TOKEN_CACHE, "w"))
    except Exception:
        pass
    return data


CODEX_SESSIONS = os.path.expanduser("~/.codex/sessions")
CODEX_TOKEN_INDEX = os.path.join(STATE_DIR, "codex-tokens-index.json")
CODEX_TOKEN_CACHE = os.path.join(STATE_DIR, "codex-tokens.json")


def _codex_session_totals(path):
    """(day, model, cumulative usage dict, turns) for one rollout file.

    Every token_count event carries the session's running total, so the last one with
    an `info` block is the session's final figure. The model comes from the last
    turn_context seen, which is what the CLI was actually configured with."""
    day = os.path.basename(path)[8:18]     # rollout-YYYY-MM-DD...
    model, usage, turns, cwd = None, None, 0, None
    if path.endswith(".zst"):
        from compression import zstd      # python 3.14+; older fallbacks keep the index
        opener = zstd.open
    else:
        opener = open
    with opener(path, "rt", errors="replace") as fh:
        for line in fh:
            if cwd is None and '"session_meta"' in line:
                m = re.search(r'"cwd":"([^"]+)"', line)
                cwd = m.group(1) if m else ""
            if '"turn_context"' in line:
                m = re.search(r'"model":"([^"]+)"', line)
                if m:
                    model = m.group(1)
            elif '"total_token_usage"' in line:
                try:
                    info = json.loads(line)["payload"]["info"]
                except Exception:
                    continue
                if info and info.get("total_token_usage"):
                    usage = info["total_token_usage"]
                    turns += 1
    return day, model, usage, turns, cwd


def fetch_codex_tokens():
    """Lifetime + daily Codex CLI token usage from ~/.codex/sessions.

    The corpus is 20 GB, so unlike the Claude scan this keeps a per-file index
    (size + mtime) and only re-reads files that changed. Codex compresses a rollout to
    .jsonl.zst once it goes idle, so entries are keyed by the uncompressed name, and an
    entry outlives its file: a pruned log is still usage that happened."""
    try:
        cached = json.load(open(CODEX_TOKEN_CACHE))
        if time.time() - cached.get("at", 0) < TOKEN_TTL:
            return cached["data"]
    except Exception:
        pass
    try:
        index = json.load(open(CODEX_TOKEN_INDEX))
    except Exception:
        index = {}

    import collections
    for root, _dirs, files in os.walk(CODEX_SESSIONS):
        for fn in files:
            if not fn.endswith((".jsonl", ".jsonl.zst")):
                continue
            p = os.path.join(root, fn)
            name = p.removesuffix(".zst")
            try:
                st = os.stat(p)
            except OSError:
                continue
            key = "v2:%d:%d" % (st.st_size, int(st.st_mtime))
            ent = index.get(name)
            if not ent or ent.get("key") != key:
                try:
                    day, model, usage, turns, cwd = _codex_session_totals(p)
                except Exception:
                    continue
                ent = {"key": key, "day": day, "model": model, "usage": usage, "turns": turns,
                       "cwd": cwd}
                index[name] = ent
    try:
        json.dump(index, open(CODEX_TOKEN_INDEX, "w"))
    except Exception:
        pass

    tot = collections.Counter()
    byday = collections.defaultdict(collections.Counter)
    models = collections.Counter()
    bymodel = collections.defaultdict(collections.Counter)
    byproj = collections.Counter()
    sessions = turns = 0
    for ent in index.values():
        u = ent.get("usage")
        if not u:
            continue
        sessions += 1
        turns += ent.get("turns", 0)
        inp, out = u.get("input_tokens", 0) or 0, u.get("output_tokens", 0) or 0
        cached_in = u.get("cached_input_tokens", 0) or 0
        cache_w = u.get("cache_write_input_tokens", 0) or 0
        tot["input"] += inp; tot["output"] += out; tot["cache_read"] += cached_in
        tot["cache_write"] += cache_w
        byproj[_activity(ent.get("cwd"))] += inp - cached_in + out
        day = ent.get("day") or ""
        if day:
            byday[day]["billed"] += inp - cached_in + out
            byday[day]["msgs"] += ent.get("turns", 0)
        if ent.get("model"):
            models[ent["model"]] += ent.get("turns", 0) or 1
            # Same key names price() expects for Claude; OpenAI's input_tokens includes
            # the cached part, so split it out here.
            bm = bymodel[ent["model"]]
            bm["input_tokens"] += inp - cached_in
            bm["cache_read_input_tokens"] += cached_in
            bm["cache_creation_input_tokens"] += cache_w
            bm["output_tokens"] += out
    if not sessions:
        return {"error": "no_sessions"}
    days = sorted(byday)[-TOKEN_DAYS:]
    data = {
        "ok": True,
        "messages": turns,
        "api_messages": sessions,
        # OpenAI counts cached input inside input_tokens. "billed" follows the Claude
        # convention used elsewhere in this app: cache reads excluded.
        "billed": tot["input"] - tot["cache_read"] + tot["output"],
        "cache_read": tot["cache_read"],
        "input": tot["input"],
        "output": tot["output"],
        "cache_creation": tot["cache_write"],
        "models": dict(models.most_common(8)),
        "cost": price(bymodel),
        "by_project": _top_projects(byproj),
        "days": [{"d": d, "billed": byday[d]["billed"], "msgs": byday[d]["msgs"]} for d in days],
    }
    try:
        json.dump({"at": int(time.time()), "data": data}, open(CODEX_TOKEN_CACHE, "w"))
    except Exception:
        pass
    return data


GROK_SESSIONS = os.path.expanduser("~/.grok/sessions")
GROK_TOKEN_CACHE = os.path.join(STATE_DIR, "grok-tokens.json")


def fetch_grok_tokens():
    """Lifetime + daily Grok CLI token usage from ~/.grok/sessions/*/*/updates.jsonl.

    Every completed turn logs a `usage` block with per-model tokens and the CLI's own
    cost in `costUsdTicks` (nano-dollars: a 2.7M-token turn logged 3.81e9 ticks against
    $3.68 by list price, so 1e9 ticks = US$1). That figure is used as the cost rather
    than a pricing table of our own."""
    try:
        cached = json.load(open(GROK_TOKEN_CACHE))
        if time.time() - cached.get("at", 0) < TOKEN_TTL:
            return cached["data"]
    except Exception:
        pass
    import collections, datetime, glob
    tot = collections.Counter()
    byday = collections.defaultdict(collections.Counter)
    models = collections.Counter()
    bymodel = collections.defaultdict(collections.Counter)
    turns = calls = 0
    sessions = set()
    byproj = collections.Counter()
    import urllib.parse
    for f in glob.glob(os.path.join(GROK_SESSIONS, "*", "*", "updates.jsonl")):
        label = _activity(urllib.parse.unquote(os.path.basename(os.path.dirname(os.path.dirname(f)))))
        try:
            for line in open(f, errors="replace"):
                if '"turn_completed"' not in line or '"usage"' not in line:
                    continue
                try:
                    d = json.loads(line)
                    u = d["params"]["update"]["usage"]
                except Exception:
                    continue
                turns += 1
                sessions.add(f)
                calls += u.get("modelCalls", 0) or 0
                inp = u.get("inputTokens", 0) or 0
                out = u.get("outputTokens", 0) or 0
                cached_in = u.get("cachedReadTokens", 0) or 0
                tot["input"] += inp; tot["output"] += out; tot["cache_read"] += cached_in
                tot["cache_write"] += u.get("cacheCreationTokens", 0) or 0
                tot["ticks"] += u.get("costUsdTicks", 0) or 0
                day = datetime.datetime.fromtimestamp(
                    d.get("timestamp", 0), datetime.timezone.utc).date().isoformat()
                byday[day]["billed"] += inp - cached_in + out
                byday[day]["msgs"] += 1
                byproj[label] += inp - cached_in + out
                for m, mu in (u.get("modelUsage") or {}).items():
                    models[m] += mu.get("modelCalls", 0) or 1
                    bymodel[m]["ticks"] += mu.get("costUsdTicks", 0) or 0
        except Exception:
            pass
    if not turns:
        return {"error": "no_sessions"}
    fx, as_of, stale = fx_rate()
    if not fx:
        cost = {"error": "no_fx_rate"}
    else:
        rows = sorted(({"model": m, "cost": round(c["ticks"] / 1e9 * fx, 2)}
                       for m, c in bymodel.items()), key=lambda r: -r["cost"])
        basis = "cost as reported by the Grok CLI itself (costUsdTicks, 1e9 = US$1)"
        if CURRENCY != "USD":
            basis += ", converted at %.4f USD/%s (%s)" % (fx, CURRENCY, as_of or "unknown")
        if stale:
            basis = "STALE RATE - " + basis
        cost = {"currency": CURRENCY, "total": round(tot["ticks"] / 1e9 * fx, 2),
                "by_model": rows, "fx_rate": fx, "fx_as_of": as_of, "fx_stale": stale,
                "basis": basis}
    days = sorted(byday)[-TOKEN_DAYS:]
    data = {
        "ok": True,
        "messages": turns,
        "api_messages": len(sessions),
        "billed": tot["input"] - tot["cache_read"] + tot["output"],
        "cache_read": tot["cache_read"],
        "input": tot["input"],
        "output": tot["output"],
        "cache_creation": tot["cache_write"],
        "models": dict(models.most_common(8)),
        "cost": cost,
        "by_project": _top_projects(byproj),
        "days": [{"d": d, "billed": byday[d]["billed"], "msgs": byday[d]["msgs"]} for d in days],
    }
    try:
        json.dump({"at": int(time.time()), "data": data}, open(GROK_TOKEN_CACHE, "w"))
    except Exception:
        pass
    return data


AGY_CONVERSATION_DIRS = [os.path.expanduser("~/.gemini/antigravity-cli/conversations"),
                         os.path.expanduser("~/.gemini/antigravity/conversations")]
AGY_TOKEN_INDEX = os.path.join(STATE_DIR, "agy-tokens-index.json")
AGY_TOKEN_CACHE = os.path.join(STATE_DIR, "agy-tokens.json")
# Model code -> id, established 2026-09-06 by running one-word prompts with a known
# --model and reading the code back. Anything else is reported by number, unpriced.
AGY_MODELS = {1318: "gemini-3.8-flash-high", 1319: "gemini-3.8-flash-medium",
              1320: "gemini-3.8-flash-low",
              1298: "gemini-3.7-flash-high", 1299: "gemini-3.7-flash-medium",
              1300: "gemini-3.7-flash-low",
              1071: "gemini-3.6-flash-high", 1072: "gemini-3.6-flash-medium",
              1073: "gemini-3.6-flash-low",
              1016: "gemini-3.1-pro-high", 1036: "gemini-3.1-pro-low",
              1035: "claude-sonnet-4-6", 1026: "claude-opus-4-6-thinking",
              342: "gpt-oss-120b-medium",
              # Neon codes established the same way, 2026-12-28.
              1532: "gemini-4-neon-high", 1533: "gemini-4-neon-medium",
              1534: "gemini-4-neon-low", 1535: "gemini-4-neon-xhigh",
              # Read from the model name stored in every conversation that has the code.
              1417: "gemini-4-argon-high", 1402: "claude-opus-5-5-high",
              # One IDE call on 2026-06-27 on a Gemini-family model (family code 24)
              # that the CLI no longer offers, so it cannot be test-mapped.
              1050: "gemini-retired-code-1050"}


def _activity(path):
    """Working directory -> a short activity label for the by-activity breakdown.
    A proxy, not a truth: interactive sessions started from the home directory all
    land in one bucket, while fleet and project work separates cleanly."""
    if not path:
        return "unknown"
    home = os.path.expanduser("~")
    p = path.rstrip("/")
    if p == home:
        return "home (interactive)"
    vault = "/Documents/karpathy-vault"
    if vault in p:
        rest = p.split(vault, 1)[1].strip("/")
        return "vault" if not rest else "vault: " + rest.split("/")[-1]
    if p.startswith(home + "/code/"):
        return "code: " + p[len(home) + 6:].split("/")[0]
    if p.startswith("/private/tmp") or p.startswith("/tmp"):
        parts = p.split("/")
        return "scratch: " + parts[3] if len(parts) > 3 else "scratch"
    if p.startswith(home + "/"):
        return "home: " + p[len(home) + 1:].split("/")[0]
    return p.split("/")[-1] or p


def _claude_project_path(dirname):
    """~/.claude/projects encodes the cwd by replacing every '/' with '-', which is
    ambiguous for names containing hyphens. Resolve the vault and home prefixes,
    which is enough for the activity label."""
    home = os.path.expanduser("~")
    enc_home = home.replace("/", "-")
    # '~' and ' ' are encoded as '-' as well, so the vault prefix has none of them.
    for enc_vault in (enc_home + "-Library-Mobile-Documents-iCloud-md-obsidian-Documents-karpathy-vault",
                      enc_home + "-Library-Mobile-Documents-com-apple-CloudDocs-Documents-karpathy-vault"):
        if dirname.startswith(enc_vault):
            return home + "/Documents/karpathy-vault" + dirname[len(enc_vault):].replace("-", "/", 1)
    if dirname.startswith(enc_home):
        return home + dirname[len(enc_home):].replace("-", "/", 1)
    return dirname.replace("-", "/")


def _top_projects(counter, n=8):
    rows = sorted(counter.items(), key=lambda kv: -kv[1])
    return [{"name": k, "billed": v} for k, v in rows[:n]]


def _pb_top(b):
    """(field, wire_type, value) for one protobuf message; stops at the first oddity."""
    out, i = [], 0
    while i < len(b):
        try:
            key, i = _varint(b, i)
        except Exception:
            break
        fn, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(b, i); out.append((fn, 0, v))
        elif wt == 1:
            i += 8
        elif wt == 5:
            i += 4
        elif wt == 2:
            ln, i = _varint(b, i); out.append((fn, 2, b[i:i + ln])); i += ln
        else:
            break
    return out


def _varint(buf, i):
    val = shift = 0
    while i < len(buf):
        b = buf[i]; i += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, i
        shift += 7
    raise ValueError("truncated varint")


def _agy_conversation_totals(path):
    """Per-day token totals, and per-model ones within each day, for one conversation SQLite file.

    Each step's `metadata` blob carries, at field 9, a usage message: 1 = model code,
    2 = uncached input, 3 = output, 5 = cached input, 9 = thinking, 10 = text, with
    3 == 9 + 10 on every record checked. Field 1 of the same blob holds a Timestamp
    (sub-field 1 = epoch seconds) used for the day bucket."""
    import sqlite3, datetime
    byday, bydaymodel, calls = {}, {}, 0
    db = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    try:
        rows = db.execute("select metadata from steps").fetchall()
    finally:
        db.close()
    for (blob,) in rows:
        if not blob:
            continue
        top = _pb_top(bytes(blob))
        usage = next((v for fn, wt, v in top if fn == 9 and wt == 2), None)
        if usage is None:
            continue
        u = {k: v for k, w, v in _pb_top(usage) if w == 0}
        if 2 not in u or 3 not in u:
            continue
        ts = next((v for fn, wt, v in top if fn == 1 and wt == 2), None)
        epoch = next((v for k, w, v in _pb_top(ts) if k == 1 and w == 0), 0) if ts else 0
        day = datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).date().isoformat() if epoch else ""
        model = AGY_MODELS.get(u.get(1), "agy-model-%s" % u.get(1))
        inp, out, cached = u.get(2, 0), u.get(3, 0), u.get(5, 0)
        calls += 1
        d = byday.setdefault(day, {"billed": 0, "msgs": 0})
        d["billed"] += inp + out; d["msgs"] += 1
        m = bydaymodel.setdefault(day, {}).setdefault(model, {"input_tokens": 0, "output_tokens": 0,
                                                              "cache_read_input_tokens": 0,
                                                              "cache_creation_input_tokens": 0,
                                                              "calls": 0})
        m["input_tokens"] += inp; m["output_tokens"] += out
        m["cache_read_input_tokens"] += cached; m["calls"] += 1
    return {"byday": byday, "bydaymodel": bydaymodel, "calls": calls}


def fetch_agy_tokens():
    """Lifetime + daily agy / Antigravity token usage. Per-file index like Codex, and like
    it an entry outlives its file."""
    try:
        cached = json.load(open(AGY_TOKEN_CACHE))
        if time.time() - cached.get("at", 0) < TOKEN_TTL:
            return cached["data"]
    except Exception:
        pass
    try:
        index = json.load(open(AGY_TOKEN_INDEX))
    except Exception:
        index = {}
    # A v2 entry whose file is gone cannot be rescanned: keep its totals, undated.
    for ent in index.values():
        if "bydaymodel" not in ent:
            ent["bydaymodel"] = {"": ent.pop("bymodel")}
    import collections
    for d in AGY_CONVERSATION_DIRS:
        for fn in (os.listdir(d) if os.path.isdir(d) else []):
            if not fn.endswith(".db"):
                continue
            p = os.path.join(d, fn)
            try:
                st = os.stat(p)
            except OSError:
                continue
            # The version tag forces a rescan when AGY_MODELS gains a mapping, since
            # model names are resolved at scan time.
            key = "v4:%d:%d" % (st.st_size, int(st.st_mtime))
            ent = index.get(p)
            if not ent or ent.get("key") != key:
                try:
                    index[p] = {"key": key, **_agy_conversation_totals(p)}
                except Exception:
                    continue
    try:
        json.dump(index, open(AGY_TOKEN_INDEX, "w"))
    except Exception:
        pass

    tot = collections.Counter()
    byday = collections.defaultdict(collections.Counter)
    models = collections.Counter()
    bymodel = collections.defaultdict(collections.Counter)
    calls = convs = 0
    for ent in index.values():
        if not ent.get("calls"):
            continue
        convs += 1; calls += ent["calls"]
        for day, v in ent["byday"].items():
            if day:
                byday[day]["billed"] += v["billed"]; byday[day]["msgs"] += v["msgs"]
        for day, per in ent["bydaymodel"].items():
            for m, v in per.items():
                models[m] += v["calls"]
                for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                          "cache_creation_input_tokens"):
                    bymodel[m, day][k] += v[k]; tot[k] += v[k]
    if not calls:
        return {"error": "no_sessions"}
    days = sorted(byday)[-TOKEN_DAYS:]
    data = {
        "ok": True,
        "messages": calls,
        "api_messages": convs,
        # agy already reports uncached and cached input separately, so billed is in + out.
        "billed": tot["input_tokens"] + tot["output_tokens"],
        "cache_read": tot["cache_read_input_tokens"],
        "input": tot["input_tokens"] + tot["cache_read_input_tokens"],
        "output": tot["output_tokens"],
        "cache_creation": 0,
        "models": dict(models.most_common(8)),
        "cost": price(bymodel),
        "days": [{"d": d, "billed": byday[d]["billed"], "msgs": byday[d]["msgs"]} for d in days],
    }
    try:
        json.dump({"at": int(time.time()), "data": data}, open(AGY_TOKEN_CACHE, "w"))
    except Exception:
        pass
    return data


def _ntfy(title, msg):
    if not NTFY_URL:
        return False
    try:
        # A hung notifier would otherwise stop every later push.
        return subprocess.run([os.path.expanduser("~/.local/bin/notify"), "-g", "warning", title, msg],
                              timeout=30).returncode == 0
    except Exception:
        return False


def _watch_aggregator(error):
    """The aggregator alerts on everything except its own death, so the collector does that:
    one push after AGG_ALERT_H of failed pushes, one on recovery."""
    now = time.time()
    try:
        st = json.load(open(AGG_WATCH))
    except Exception:
        st = {}
    if error:
        since = st.get("since") if now - st.get("last", 0) < AGG_GAP else None
        since = since or now
        alerted = st.get("alerted", False) and since == st.get("since")
        if not alerted and now - since >= AGG_ALERT_H * 3600:
            alerted = _ntfy("AI usage aggregator down",
                            "The mini aggregator has refused every push for %.1f h (%s). "
                            "The widget is frozen." % ((now - since) / 3600, error))
        st = {"since": since, "last": now, "alerted": alerted, "error": error}
    else:
        if st.get("alerted"):
            _ntfy("AI usage aggregator back",
                  "Pushes accepted again after %.1f h." % ((now - st["since"]) / 3600))
        st = {"last": now}
    try:
        json.dump(st, open(AGG_WATCH, "w"))
    except Exception:
        pass


def _watch_unpriced(payload):
    """One push per model that turns up with no price row. Its tokens are left out of
    every cost figure, and a missing number reads as nothing spent. The first run records
    what is already unpriced without alerting."""
    names = sorted({m for key in ("tokens", "codex_tokens", "agy_tokens")
                    for m in ((payload.get(key) or {}).get("cost") or {}).get("unpriced") or []
                    if not m.startswith("<")})
    try:
        seen = json.load(open(UNPRICED_SEEN))
    except Exception:
        seen = None
    if seen is None:
        seen = names
    else:
        for m in names:
            if m not in seen and _ntfy("AI usage: no price for " + m,
                                       "%s has no row in the collector's PRICING table, so its "
                                       "tokens are left out of the cost and weekly split." % m):
                seen.append(m)
    try:
        json.dump(seen, open(UNPRICED_SEEN, "w"))
    except Exception:
        pass


def main():
    fetchers = {"claude": fetch_claude, "antigravity": fetch_antigravity,
                "codex": fetch_codex, "tokens": fetch_tokens,
                "codex_tokens": fetch_codex_tokens, "grok_tokens": fetch_grok_tokens,
                "agy_tokens": fetch_agy_tokens, "muse": fetch_muse}
    payload = {name: fetchers[name]() for name in PROVIDERS if name in fetchers}
    payload["at"] = int(time.time())
    _watch_unpriced(payload)
    # 2026-09-15: local copy of the Claude plan percentages (no credentials) for the family-tree
    # loop's weekly budget gate (~/.claude/scripts/ftr-claude-budget.sh).
    c = payload.get("claude") or {}
    if c.get("ok"):
        try:
            json.dump({"at": int(time.time()), **c}, open(os.path.join(STATE_DIR, "claude.json"), "w"))
        except Exception:
            pass
    body = json.dumps(payload).encode()
    req = urllib.request.Request(AGG + "?k=" + TOKEN, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        print(urllib.request.urlopen(req, timeout=20).read().decode()[:200])
        _watch_aggregator(None)
    except Exception as e:
        print("push failed:", type(e).__name__, e)
        print(json.dumps(payload)[:400])
        _watch_aggregator(type(e).__name__)


if __name__ == "__main__":
    main()
