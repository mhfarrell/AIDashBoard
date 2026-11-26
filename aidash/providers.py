"""Direct upstream fetchers - one function per platform.

Every fetcher returns a normalized dict:
  {
    "plan": str | None,
    "account": str | None,
    "windows":  [{"key","label","used_pct","resets_at"(unix s|None),"window_s"(int|None),
                  "pool"(optional: model family with its own allowance, e.g. "Gemini Models")}],
    "balances": [{"key","label","amount","currency"}],
    "metrics":  {...provider specific numbers used by the cost engine...},
    "notes":    [str],
  }
and raises net.UpstreamError / oauth.AuthError on failure (the poller turns those into tile errors).

Endpoints and response shapes are the ones the official CLIs/apps use for their own usage displays.
"""
import random
import string
import time

from . import net
from .util import clamp, num, parse_time, rec, now_ts

PLATFORMS = [
    # id, display name, auth kind
    ("claude", "Claude", "oauth"),
    ("codex", "ChatGPT / Codex", "oauth"),
    ("antigravity", "Antigravity", "oauth"),
    ("gemini", "Gemini", "key"),
    ("opencode", "OpenCode Go", "key"),
    ("openrouter", "OpenRouter", "key"),
    ("moonshot", "Kimi (Moonshot API)", "key"),
    ("kimi_code", "Kimi Code", "key"),
    ("grok", "Grok Build", "oauth"),
]
# Rows that only take manual entries (no API to poll).
MANUAL_PLATFORMS = [("anthropic_api", "Anthropic API (console)"), ("other", "Other")]
PLATFORM_NAMES = dict((p[0], p[1]) for p in PLATFORMS)
PLATFORM_NAMES.update(dict(MANUAL_PLATFORMS))

FIVE_H = 5 * 3600
WEEK = 7 * 86400


def _window(key, label, used_pct, resets_at=None, window_s=None):
    u = num(used_pct)
    return {
        "key": key,
        "label": label,
        "used_pct": None if u is None else round(clamp(u, 0.0, 100.0), 2),
        "resets_at": parse_time(resets_at),
        "window_s": window_s,
    }


def _idle_window(key, label, window_s):
    """A window the provider tracks but hasn't started (nothing used yet, so no reset time).
    Shown as 0% "not started" instead of disappearing until the first request."""
    w = _window(key, label, 0.0, None, window_s)
    w["idle"] = True
    return w


def _result(**kw):
    out = {"plan": None, "account": None, "windows": [], "balances": [], "metrics": {}, "notes": []}
    out.update(kw)
    return out


# ============================================================================ Claude
CLAUDE_USAGE = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_PROFILE = "https://api.anthropic.com/api/oauth/profile"

_LEGACY_MODEL_NAMES = {"omelette": "designer"}
CLAUDE_NO_SESSION_NOTE = "Anthropic isn't reporting a 5-hour limit for this account right now."
CLAUDE_ULTRA_NOTE = "No 5-hour limit on Ultra: only the weekly limit applies."


def _claude_plan_label(*cands):
    for c in cands:
        if isinstance(c, str) and c.strip() and c.strip().lower() not in ("claude code", "unknown"):
            s = c.strip()
            pretty = {
                "default_claude_max_20x": "Max 20x", "default_claude_max_5x": "Max 5x",
                "claude_max": "Max", "claude_pro": "Pro", "max": "Max", "pro": "Pro",
                "default_claude_ultra": "Ultra", "claude_ultra": "Ultra", "ultra": "Ultra",
            }
            return pretty.get(s.lower(), s.replace("_", " "))
    return None


def parse_claude_usage(data):
    data = rec(data)
    windows = []
    seen = set()
    # Newer shape: limits[] with kind/percent/resetsAt/scope.
    for i, lim in enumerate(data.get("limits") or []):
        lim = rec(lim)
        kind = lim.get("kind")
        if kind not in ("session", "weekly_all", "weekly_scoped"):
            continue
        pct = num(lim.get("percent"), num(lim.get("utilization"), num(lim.get("percentage"))))
        reset = lim.get("resetsAt") or lim.get("resets_at") or lim.get("resetAt") or lim.get("reset_at")
        scope = rec(lim.get("scope"))
        model = scope.get("model")
        mname = model if isinstance(model, str) else (rec(model).get("display_name") or rec(model).get("displayName") or rec(model).get("id"))
        if kind == "session":
            key, label, ws = "session", "5-hour session", FIVE_H
        elif kind == "weekly_all":
            key, label, ws = "weekly", "Weekly (all models)", WEEK
        else:
            key, label, ws = "weekly_%s" % (mname or i), "Weekly %s" % (mname or "scoped"), WEEK
        w = _window(key, label, pct, reset, ws)
        if kind == "weekly_scoped":
            w["pool"] = mname or "scoped"
        windows.append(w)
        seen.add(key)
    # Older shape: five_hour / seven_day / seven_day_<model> with utilization + resets_at.
    if "session" not in seen and isinstance(data.get("five_hour"), dict):
        w = data["five_hour"]
        windows.append(_window("session", "5-hour session", w.get("utilization"), w.get("resets_at"), FIVE_H))
    no_session = "session" not in seen and "five_hour" in data and data["five_hour"] is None
    if "weekly" not in seen and isinstance(data.get("seven_day"), dict):
        w = data["seven_day"]
        windows.append(_window("weekly", "Weekly (all models)", w.get("utilization"), w.get("resets_at"), WEEK))
    for k, v in data.items():
        if k.startswith("seven_day_") and isinstance(v, dict) and v.get("utilization") is not None:
            name = k[len("seven_day_"):]
            name = _LEGACY_MODEL_NAMES.get(name, name).replace("_", " ").title()
            key = "weekly_" + name.lower()
            if key not in seen:
                w = _window(key, "Weekly %s" % name, v.get("utilization"), v.get("resets_at"), WEEK)
                w["pool"] = name
                windows.append(w)
    metrics, notes, balances = {}, [], []
    if no_session:
        # five_hour: null with no session limit. Seen 2026-11-26 during heavy use, with claude.ai
        # showing no 5-hour usage either: Anthropic dropped the 5-hour limit for verified Ultra
        # accounts (Max 20x was renamed Ultra on 2026-10-30). fetch_claude words it for Ultra.
        notes.append(CLAUDE_NO_SESSION_NOTE)
    extra = rec(data.get("extra_usage"))
    spend = rec(data.get("spend"))
    used_m = rec(spend.get("used"))
    # Amounts are in MINOR units of the account's billing currency (e.g. pence for GBP).
    cur = (extra.get("currency") or used_m.get("currency") or "USD").upper()
    exp = int(num(extra.get("decimal_places"), num(used_m.get("exponent"), 2)))

    def major(v):
        if isinstance(v, dict):  # newer {"amount_minor", "currency", "exponent"} shape
            amt = num(v.get("amount_minor"))
            return None if amt is None else amt / (10 ** int(num(v.get("exponent"), exp)))
        amt = num(v)
        return None if amt is None else amt / (10 ** exp)

    if extra or spend:
        used = major(spend["used"]) if used_m else major(extra.get("used_credits"))
        limit = major(spend.get("limit")) if spend.get("limit") is not None else major(extra.get("monthly_limit"))
        enabled = bool(extra.get("is_enabled") or spend.get("enabled"))
        ever = enabled or extra.get("credits_ever_enabled") or (used or 0) > 0
        if ever:
            metrics["extra_usage_amount"] = round(used or 0.0, 2)
            metrics["extra_usage_currency"] = cur
            if limit:
                metrics["extra_usage_limit"] = round(limit, 2)
            bal = major(spend.get("balance")) if spend.get("balance") is not None else None
            if bal is not None:
                balances.append({"key": "credits", "label": "Extra-usage credit", "amount": round(bal, 2), "currency": cur})
            reason = extra.get("disabled_reason") or spend.get("disabled_reason")
            if enabled:
                notes.append("Extra (pay-as-you-go) usage is on.")
            elif reason == "out_of_credits":
                notes.append("Extra usage paused - out of credits. Past extra-usage spend isn't reported by the API; add it under Manual entries.")
            elif reason:
                notes.append("Extra usage off (%s)." % str(reason).replace("_", " "))
    metrics["_balances"] = balances
    plan = _claude_plan_label(data.get("tier"), data.get("plan"), data.get("subscription_type"))
    return windows, metrics, notes, plan


def fetch_claude(ctx):
    token, tinfo = ctx.oauth.access_token("claude")
    ua = ctx.ua("claude")
    hdrs = {
        "Authorization": "Bearer " + token,
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": ua,
        "Accept": "application/json, text/plain, */*",
    }
    data = net.get_json(CLAUDE_USAGE, headers=hdrs)
    windows, metrics, notes, plan = parse_claude_usage(data)
    balances = metrics.pop("_balances", [])
    # Plan label from the profile endpoint (cached for 6h - it rarely changes).
    cache = ctx.cache.setdefault("claude_profile", {})
    if now_ts() - cache.get("at", 0) > 6 * 3600:
        try:
            prof = net.get_json(CLAUDE_PROFILE, headers=hdrs)
            acct, org = rec(prof.get("account")), rec(prof.get("organization"))
            label = None
            if acct.get("has_claude_max"):
                # plan_display_name is Anthropic's own name ("Ultra" since Max 20x was renamed);
                # rate_limit_tier still says default_claude_max_20x.
                label = _claude_plan_label(org.get("plan_display_name"), org.get("rate_limit_tier")) or "Max"
            elif acct.get("has_claude_pro"):
                label = "Pro"
            cache.update(at=now_ts(), plan=label, email=acct.get("email") or acct.get("email_address"))
        except net.UpstreamError:
            cache["at"] = now_ts() - 5 * 3600  # retry in ~1h
    plan = plan or cache.get("plan")
    if CLAUDE_NO_SESSION_NOTE in notes and plan:
        notes = [n for n in notes if n != CLAUDE_NO_SESSION_NOTE]
        if "ultra" in plan.lower():
            # Verified Ultra accounts have no 5-hour limit, only the weekly one.
            notes.insert(0, CLAUDE_ULTRA_NOTE)
        else:
            # Pro and Max still have a 5-hour limit: five_hour null there means no session has
            # started yet, so show the meter at 0% "not started" instead of hiding it.
            windows.insert(0, _idle_window("session", "5-hour session", FIVE_H))
    return _result(
        plan=plan,
        account=cache.get("email") or tinfo.get("account"),
        windows=windows, metrics=metrics, notes=notes, balances=balances,
    )


# ============================================================================ ChatGPT / Codex
CODEX_USAGE = "https://chatgpt.com/backend-api/wham/usage"


def _codex_window(raw, fallback_key):
    raw = rec(raw)
    pct = num(raw.get("used_percent"), num(raw.get("usedPercent")))
    if pct is None:
        return None
    ws = num(raw.get("limit_window_seconds"), num(raw.get("window_seconds")))
    reset = parse_time(raw.get("reset_at") or raw.get("resetAt"))
    if reset is None:
        after = num(raw.get("reset_after_seconds"), num(raw.get("resetAfterSeconds")))
        if after is not None:
            reset = now_ts() + after
    ws = int(ws) if ws else None
    if ws and ws <= 6 * 3600:
        key, label = "session", "%d-hour window" % round(ws / 3600.0)
    elif ws and ws >= 6 * 86400:
        key, label = "weekly", "Weekly"
    else:
        key, label = fallback_key, ("5-hour window" if fallback_key == "session" else "Weekly")
    return _window(key, label, pct, reset, ws)


def parse_codex_usage(data):
    data = rec(data)
    rl = rec(data.get("rate_limit") or data.get("rateLimit"))
    windows = []
    for raw, fb in ((rl.get("primary_window") or rl.get("primaryWindow"), "session"),
                    (rl.get("secondary_window") or rl.get("secondaryWindow"), "weekly")):
        w = _codex_window(raw, fb)
        if w:
            windows.append(w)
    for extra in data.get("additional_rate_limits") or []:
        extra = rec(extra)
        name = extra.get("limit_name") or extra.get("metered_feature") or extra.get("name") or "extra"
        erl = rec(extra.get("rate_limit"))
        for raw, fb in ((erl.get("primary_window"), "session"), (erl.get("secondary_window"), "weekly")):
            w = _codex_window(raw, fb)
            if w:
                w["key"] = "%s_%s" % (name, w["key"])
                w["label"] = "%s · %s" % (name, w["label"])
                w["pool"] = name
                windows.append(w)
    balances, notes = [], []
    credits = rec(data.get("credits"))
    if credits:
        bal = num(credits.get("balance"))
        if credits.get("unlimited"):
            notes.append("Unlimited Codex credits.")
        elif bal is not None and (credits.get("has_credits") or bal > 0):
            balances.append({"key": "codex_credits", "label": "Codex credits (units)", "amount": bal, "currency": None})
    plan = data.get("plan_type") or data.get("planType")
    if rl.get("limit_reached") or rl.get("allowed") is False:
        notes.append("Rate limit currently reached.")
    return windows, balances, notes, plan


def fetch_codex(ctx):
    token, tinfo = ctx.oauth.access_token("codex")
    hdrs = {
        "Authorization": "Bearer " + token,
        "User-Agent": ctx.ua("codex"),
        "originator": "codex_cli_rs",
        "Version": ctx.ua("codex_version"),
    }
    if tinfo.get("account_id"):
        hdrs["chatgpt-account-id"] = tinfo["account_id"]
    try:
        data = net.get_json(CODEX_USAGE, headers=hdrs)
    except net.UpstreamError as e:
        if e.status == 403 and "<html" in (e.body or "").lower():
            raise net.UpstreamError(
                "chatgpt.com blocked the request (Cloudflare challenge) - HTTP 403", 403, "")
        raise
    windows, balances, notes, plan = parse_codex_usage(data)
    plan = plan or tinfo.get("plan")
    return _result(plan=(plan or "").title() or None, account=tinfo.get("account"),
                   windows=windows, balances=balances, notes=notes)


# ============================================================================ Antigravity
AG_BOOTSTRAP = "https://cloudcode-pa.googleapis.com"
AG_RUNTIME = ("https://daily-cloudcode-pa.googleapis.com", "https://cloudcode-pa.googleapis.com")


def _ag_post(path, body, hdrs):
    last = None
    for base in AG_RUNTIME:
        try:
            return net.post_json(base + path, body, headers=hdrs)
        except net.UpstreamError as e:
            last = e
            if e.status in (401, 403):
                raise
    raise last


def _ag_window_name(bucket):
    explicit = str(bucket.get("window") or "").strip().lower()
    if explicit in ("5h", "session"):
        return "session"
    if explicit in ("weekly", "7d"):
        return "weekly"
    text = ("%s %s" % (bucket.get("bucketId") or "", bucket.get("displayName") or "")).lower()
    if "5h" in text or "five" in text or "session" in text:
        return "session"
    if "weekly" in text or "7d" in text or "seven" in text:
        return "weekly"
    return None


def parse_ag_summary(data):
    root = rec(data)
    groups = root.get("groups")
    if not isinstance(groups, list):
        groups = rec(root.get("quotaSummary")).get("groups") or []
    windows = []
    for g in groups:
        g = rec(g)
        gname = str(g.get("displayName") or g.get("groupId") or g.get("id") or "Models").strip()
        for b in g.get("buckets") or []:
            b = rec(b)
            if b.get("disabled") is True:
                continue
            wn = _ag_window_name(b)
            if not wn:
                continue
            remaining = rec(b.get("remaining"))
            frac = num(remaining.get("remainingFraction"), num(b.get("remainingFraction")))
            if frac is None or frac < 0:
                continue
            reset = remaining.get("resetTime") or b.get("resetTime")
            used = (1 - clamp(frac, 0.0, 1.0)) * 100
            label = "%s · %s" % (gname, "5-hour" if wn == "session" else "Weekly")
            key = "%s_%s" % (gname.lower().replace(" ", "_"), wn)
            ws = FIVE_H if wn == "session" else WEEK
            if not reset and frac >= 1:
                # Full with no reset time = this window hasn't started yet (nothing used since the
                # last reset), not an unlimited bucket. Seen live 2026-11-26 on "Claude and GPT models".
                w = _idle_window(key, label, ws)
            else:
                w = _window(key, label, used, reset, ws)
            w["pool"] = gname  # model groups are independent allowances
            windows.append(w)
    return windows


def parse_ag_models(data):
    """Fallback: per-model quotaInfo from fetchAvailableModels (deduped by identical buckets)."""
    windows, seen = [], set()
    for mid, info in rec(rec(data).get("models")).items():
        info = rec(info)
        qi = rec(info.get("quotaInfo"))
        frac = num(qi.get("remainingFraction"))
        reset = qi.get("resetTime")
        if frac is None or not reset or info.get("isInternal"):
            continue
        sig = (round(frac, 4), reset)
        name = info.get("displayName") or mid
        if sig in seen:
            continue
        seen.add(sig)
        w = _window("model_" + mid, name, (1 - clamp(frac, 0.0, 1.0)) * 100, reset, None)
        w["pool"] = name
        windows.append(w)
    return windows[:8]


def fetch_antigravity(ctx):
    token, tinfo = ctx.oauth.access_token("antigravity")
    hdrs = {"Authorization": "Bearer " + token, "User-Agent": ctx.ua("antigravity")}
    project, plan = tinfo.get("project_id"), tinfo.get("plan")
    if not project or now_ts() - (tinfo.get("project_checked_at") or 0) > 6 * 3600:
        lca = net.post_json(AG_BOOTSTRAP + "/v1internal:loadCodeAssist",
                            {"metadata": {"ideType": "ANTIGRAVITY"}}, headers=hdrs)
        proj = lca.get("cloudaicompanionProject")
        if isinstance(proj, dict):
            proj = proj.get("id")
        tier = rec(lca.get("paidTier")) or rec(lca.get("currentTier"))
        plan = tier.get("name") or tier.get("id") or plan
        project = proj or project
        ctx.oauth.update_extra("antigravity", project_id=project, plan=plan, project_checked_at=now_ts())
    if not project:
        raise net.UpstreamError("Antigravity: this Google account has no Code Assist project (open Antigravity once to onboard).")
    windows, notes = [], []
    try:
        windows = parse_ag_summary(_ag_post("/v1internal:retrieveUserQuotaSummary", {"project": project}, hdrs))
    except net.UpstreamError as e:
        if e.status in (401, 403):
            raise
        notes.append("Quota summary unavailable (%s); showing per-model quotas." % e.short())
    if not windows:
        windows = parse_ag_models(_ag_post("/v1internal:fetchAvailableModels", {"project": project}, hdrs))
    return _result(plan=plan, account=tinfo.get("account"), windows=windows, notes=notes)


# ============================================================================ OpenCode Go
OPENCODE_USAGE = "https://opencode.ai/zen/go/v1/usage"
OPENCODE_CAPS = {"rolling": ("session", "5-hour ($12)", FIVE_H), "weekly": ("weekly", "Weekly ($30)", WEEK),
                 "monthly": ("monthly", "Monthly ($60)", 31 * 86400)}


def opencode_session_id(seed_store):
    """Stable 'ses_' id in the canonical shape OpenCode expects on background calls."""
    sid = seed_store.get("opencode_session_id")
    if sid:
        return sid
    hexd = "0123456789abcdef"
    rnd = random.SystemRandom()
    time_part = "".join(rnd.choice(hexd) for _ in range(9)) + "f" + rnd.choice("cdef") + rnd.choice(hexd)
    tail = "".join(rnd.choice(string.ascii_letters + string.digits) for _ in range(14))
    sid = "ses_" + time_part + tail
    seed_store.set_config_value("opencode_session_id", sid)
    return sid


def parse_opencode(data):
    usage = rec(rec(data).get("usage"))
    windows = []
    for k, (key, label, ws) in OPENCODE_CAPS.items():
        w = rec(usage.get(k))
        pct = num(w.get("percent"))
        if pct is None:
            continue
        if w.get("status") == "rate-limited":
            pct = 100.0
        windows.append(_window(key, label, pct, w.get("resetsAt"), ws))
    return windows


def fetch_opencode(ctx):
    key = ctx.store.secret("opencode_api_key")
    if not key:
        raise net.UpstreamError("Add your OpenCode API key in Settings.")
    data = net.get_json(OPENCODE_USAGE, headers={
        "Authorization": "Bearer " + key.strip(),
        "User-Agent": ctx.ua("opencode"),
        "x-opencode-session": opencode_session_id(ctx.store),
        "x-opencode-client": "desktop",
        "x-opencode-project": "global",
    })
    windows = parse_opencode(data)
    if not windows:
        raise net.UpstreamError("OpenCode usage response had no windows", 200, str(data)[:200])
    # The usage endpoint reports no plan name or price (only windows), so base Go is assumed.
    # Go Plus users: type your amount in Settings (it always overrides the list price).
    plan = "OpenCode Go Plus" if "plus" in str(data.get("plan") or data.get("planName") or "").lower() else "OpenCode Go"
    return _result(plan=plan, windows=windows)


# ============================================================================ OpenRouter
OPENROUTER = "https://openrouter.ai/api/v1"


def fetch_openrouter(ctx):
    key = ctx.store.secret("openrouter_api_key")
    if not key:
        raise net.UpstreamError("Add your OpenRouter API key in Settings.")
    hdrs = {"Authorization": "Bearer " + key.strip()}
    metrics, balances, windows, notes = {}, [], [], []
    errors = []
    try:
        k = rec(net.get_json(OPENROUTER + "/key", headers=hdrs).get("data"))
        metrics.update(
            key_usage_day=num(k.get("usage_daily"), 0.0),
            key_usage_week=num(k.get("usage_weekly"), 0.0),
            key_usage_month=num(k.get("usage_monthly"), 0.0),
            key_usage_total=num(k.get("usage"), 0.0),
        )
        limit, rem = num(k.get("limit")), num(k.get("limit_remaining"))
        if limit:
            windows.append(_window("key_limit", "Key spend cap ($%.0f)" % limit,
                                   100.0 * (limit - (rem if rem is not None else limit)) / limit,
                                   k.get("limit_reset"), None))
        if k.get("is_free_tier"):
            notes.append("Free tier (no credits purchased).")
    except net.UpstreamError as e:
        errors.append(e)
    try:
        c = rec(net.get_json(OPENROUTER + "/credits", headers=hdrs).get("data"))
        tc, tu = num(c.get("total_credits")), num(c.get("total_usage"))
        if tc is not None and tu is not None:
            metrics.update(credits_total=tc, credits_used=tu)
            balances.append({"key": "credits", "label": "Credit balance", "amount": round(tc - tu, 4), "currency": "USD"})
            if tc > 0:
                windows.append(_window("credits", "Credits used (lifetime)", 100.0 * tu / tc, None, None))
    except net.UpstreamError as e:
        errors.append(e)
    if len(errors) == 2:
        raise errors[0]
    return _result(plan="Pay-as-you-go", windows=windows, balances=balances, metrics=metrics, notes=notes)


# ============================================================================ Moonshot (Kimi API)
def fetch_moonshot(ctx):
    key = ctx.store.secret("moonshot_api_key")
    if not key:
        raise net.UpstreamError("Add your Moonshot (platform.moonshot.ai) API key in Settings.")
    base = (ctx.store.get("moonshot_base_url") or "https://api.moonshot.ai/v1").rstrip("/")
    data = net.get_json(base + "/users/me/balance", headers={"Authorization": "Bearer " + key.strip()})
    if data.get("code") not in (0, None):
        raise net.UpstreamError("Moonshot error code %s" % data.get("code"), 200, str(data)[:200])
    d = rec(data.get("data"))
    cur = "CNY" if "moonshot.cn" in base else "USD"
    avail = num(d.get("available_balance"), 0.0)
    balances = [
        {"key": "available", "label": "Available", "amount": avail, "currency": cur},
        {"key": "cash", "label": "Cash", "amount": num(d.get("cash_balance"), 0.0), "currency": cur},
        {"key": "voucher", "label": "Voucher", "amount": num(d.get("voucher_balance"), 0.0), "currency": cur},
    ]
    notes = ["Balance exhausted - API calls will fail."] if avail <= 0 else []
    return _result(plan="Prepaid", balances=balances, metrics={"balance": avail, "balance_currency": cur}, notes=notes)


# ============================================================================ Kimi Code (subscription)
_KIMI_UNITS = {"TIME_UNIT_MINUTE": 60, "TIME_UNIT_HOUR": 3600, "TIME_UNIT_DAY": 86400, "TIME_UNIT_WEEK": 7 * 86400}


def _kimi_count(detail):
    d = rec(detail)
    limit = num(d.get("limit"), num(d.get("Limit")))
    if not limit or limit <= 0:
        return None
    used = num(d.get("used"), num(d.get("Used")))
    if used is None:
        rem = num(d.get("remaining"), num(d.get("Remaining")))
        used = limit - rem if rem is not None else 0.0
    return 100.0 * used / limit, d.get("resetTime") or d.get("reset_at") or d.get("resetAt")


def parse_kimi_code(data):
    data = rec(data)
    windows, seen = [], set()
    for i, item in enumerate(data.get("limits") or []):
        item = rec(item)
        c = _kimi_count(item.get("detail"))
        if not c:
            continue
        w = rec(item.get("window"))
        dur, unit = num(w.get("duration")), w.get("timeUnit")
        ws = int(dur * _KIMI_UNITS.get(unit, 0)) if dur else None
        if ws and ws % 86400 == 0:
            label = "%d-day" % (ws // 86400)
        elif ws and ws % 3600 == 0:
            label = "%d-hour" % (ws // 3600)
        else:
            label = item.get("name") or "Limit %d" % (i + 1)
        key = "kimi_%s" % (ws or i)
        seen.add(ws)
        windows.append(_window(key, label, c[0], c[1], ws))
    usages = rec(data.get("usages"))
    # 5h / 7d entries duplicate the limits[] windows (dedupe by length); the monthly ones are
    # distinct allowances that share a length (total vs code), so they dedupe by name.
    for src, label, ws, dedupe in (("limit_5h", "5-hour", FIVE_H, FIVE_H), ("limit_7d", "7-day", WEEK, WEEK),
                                   ("limit_month_total", "Monthly", 30 * 86400, "month_total"),
                                   ("limit_month_code", "Monthly (code)", 30 * 86400, "month_code")):
        u = rec(usages.get(src))
        ratio = num(u.get("used_ratio"), num(u.get("usedRatio")))
        if ratio is None or dedupe in seen:
            continue
        seen.add(dedupe)
        windows.append(_window("kimi_%s" % src, label, ratio * 100.0, u.get("reset_time") or u.get("resetTime"), ws))
    if WEEK not in seen:
        c = _kimi_count(data.get("usage"))
        if c:
            windows.append(_window("kimi_7d", "7-day", c[0], c[1], WEEK))
    return windows


KIMI_HOSTS = ("https://api.kimi.com", "https://api.kimi.ai")  # kimi.com (China/global) and kimi.ai (international)


def fetch_kimi_code(ctx):
    key = ctx.store.secret("kimi_code_api_key")
    if not key:
        raise net.UpstreamError("Add your Kimi Code API key in Settings.")
    key = key.strip()
    cache = ctx.cache.setdefault("kimi_profile", {})
    # Keys are tied to the account's region: try the host that worked last, then the other one.
    hosts = sorted(KIMI_HOSTS, key=lambda h: h != cache.get("host"))
    data, last = None, None
    for host in hosts:
        try:
            data = net.get_json(host + "/coding/v1/usages", headers={"x-api-key": key, "Authorization": "Bearer " + key,
                                                                    "User-Agent": ctx.ua("kimi_code")})
            cache["host"] = host
            break
        except net.UpstreamError as e:
            last = e
            if e.status not in (401, 403, 404):
                raise
    if data is None:
        raise net.UpstreamError("Kimi Code rejected the key on both api.kimi.com and api.kimi.ai - it must be a Kimi Code "
                                "console key (kimi.com/code/console), not a platform.moonshot.ai key. Last: %s" % last.short(),
                                last.status, last.body)
    windows = parse_kimi_code(data)
    plan = None
    if now_ts() - cache.get("at", 0) > 6 * 3600:
        try:
            prof = net.get_json(cache["host"] + "/coding/v1/me", headers={"x-api-key": key, "Authorization": "Bearer " + key})
            cache.update(at=now_ts(), plan=(prof.get("user_level_name") or "").strip() or None)
        except net.UpstreamError:
            cache["at"] = now_ts() - 5 * 3600
    plan = cache.get("plan") or "Kimi Code"
    return _result(plan=plan, windows=windows)


# ============================================================================ Grok Build (xAI)
GROK_PROXY = "https://cli-chat-proxy.grok.com/v1"


def _grok_headers(ctx, token, user_id=None):
    h = {
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
        "User-Agent": ctx.ua("grok"),
        "x-grok-client-version": ctx.ua("grok_version"),
        "x-grok-client-identifier": "grok-shell",
        "x-grok-client-mode": "headless",
        "X-XAI-Token-Auth": "xai-grok-cli",
    }
    if user_id:
        h["x-userid"] = user_id
    return h


def parse_grok_billing(data):
    """GET /billing?format=credits -> (windows, balances, notes).

    xAI bills Grok (chat, Build, API...) from one shared credit pool per period. What
    `productUsage` percentages mean exactly isn't documented, so they're shown as notes only."""
    cfg = data.get("config") if isinstance(data, dict) else None
    if not isinstance(cfg, dict):
        raise net.UpstreamError("Grok billing response had no credit config", 200, str(data)[:200])
    period = rec(cfg.get("currentPeriod"))
    start, end = parse_time(period.get("start")), parse_time(period.get("end"))
    ws = int(end - start) if start and end and end > start else None
    kind = (period.get("type") or "").lower()
    label = "Weekly credits" if (ws and 6 * 86400 <= ws <= 8 * 86400) or "week" in kind else (
        "Monthly credits" if (ws and ws >= 27 * 86400) or "month" in kind else "Credit pool")
    # proto3/JSON omits zero values: a present config with no percent means 0% used.
    pct = num(cfg.get("creditUsagePercent"), 0.0)
    windows = [_window("grok_credits", label, pct, end, ws)]
    notes = []
    for p in cfg.get("productUsage") or []:
        p = rec(p)
        u = num(p.get("usagePercent"))
        if p.get("product") and u is not None:
            notes.append("%s: %.0f%% used" % (str(p["product"]).replace("_", " ").strip().title(), u))
    balances = []
    prepaid = rec(cfg.get("prepaidBalance"))
    if prepaid.get("val") is not None:
        balances.append({"key": "credits", "label": "Prepaid credits", "amount": round(abs(num(prepaid["val"], 0.0)) / 100.0, 2),
                         "currency": "USD"})
    return windows, balances, notes


def fetch_grok(ctx):
    token, tinfo = ctx.oauth.access_token("grok")
    cache = ctx.cache.setdefault("grok_user", {})
    if now_ts() - cache.get("at", 0) > 6 * 3600:
        try:
            u = rec(net.get_json(GROK_PROXY + "/user?include=subscription", headers=_grok_headers(ctx, token)))
            cache.update(at=now_ts(), user_id=u.get("userId"), tier=u.get("subscriptionTier"))
        except net.UpstreamError as e:
            if e.status in (401, 403):
                raise
            cache["at"] = now_ts() - 5 * 3600
    data = net.get_json(GROK_PROXY + "/billing?format=credits", headers=_grok_headers(ctx, token, cache.get("user_id")))
    windows, balances, notes = parse_grok_billing(data)
    tier = (cache.get("tier") or "").strip()
    plan = tier.replace("SUBSCRIPTION_TIER_", "").replace("_", " ").title() if tier else "Grok"
    return _result(plan=plan, account=tinfo.get("account"), windows=windows, balances=balances, notes=notes)


# ============================================================================ Gemini API key
GEMINI_MODELS = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000"


GEMINI_GENERATE = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent"
GEMINI_PROBE_OK_EVERY = 5 * 3600     # a working key is re-tested every 5 h
GEMINI_PROBE_FAIL_EVERY = 3600       # a failing one hourly (failed calls aren't billed), so a fix shows up soon


def _gemini_probe_model(models, preferred):
    """The configured model if the key can use it, else the cheapest-looking flash model."""
    names = [str(m.get("name") or "").replace("models/", "") for m in models
             if "generateContent" in (m.get("supportedGenerationMethods") or ["generateContent"])]
    if preferred and (preferred in names or not names):
        return preferred
    for want in ("flash-lite", "flash"):
        for n in names:
            if want in n and "preview" not in n and "exp" not in n:
                return n
    return names[0] if names else preferred


def classify_gemini_probe(err):
    """UpstreamError from a test generateContent call -> (state, detail)."""
    body = (err.body or "").lower()
    if err.status == 402 or any(s in body for s in ("billing", "prepay", "credits are depleted", "payment")):
        return "payment", "Google refused the test call: payment required (billing / prepaid credit) - HTTP %s" % err.status
    if err.status == 429:
        return "rate_limited", "Test call rate-limited (429) - quota for now is used up"
    if err.status in (400, 401, 403) and ("api key" in body or "api_key" in body or "permission" in body):
        return "key", "Key rejected by the test call - %s" % err.short()
    if err.status is None:
        return "unknown", "Test call didn't get through (network) - %s" % err
    return "error", "Test call failed - %s" % err.short()


def fetch_gemini(ctx):
    key = ctx.store.secret("gemini_api_key")
    if not key:
        raise net.UpstreamError("Add your Gemini API key in Settings (optional).")
    hdr = {"x-goog-api-key": key.strip()}
    data = net.get_json(GEMINI_MODELS, headers=hdr)
    models = [rec(m) for m in data.get("models") or []]
    # Google has no usage/billing API for keys, so listing models only proves the key exists. A
    # 1-token generateContent call proves requests actually go through (billing ok, not throttled).
    probe = ctx.cache.setdefault("gemini_probe", {})
    every = GEMINI_PROBE_OK_EVERY if probe.get("state") == "ok" else GEMINI_PROBE_FAIL_EVERY
    if now_ts() - probe.get("at", 0) >= every:
        preferred = (ctx.store.get("gemini_probe_model") or "").strip()
        first, fallback = _gemini_probe_model(models, preferred), _gemini_probe_model(models, "")
        for model in [first] + ([fallback] if fallback and fallback != first else []):
            try:
                net.post_json(GEMINI_GENERATE % model, {
                    "contents": [{"role": "user", "parts": [{"text": "ping"}]}],
                    "generationConfig": {"maxOutputTokens": 1},
                }, headers=hdr, timeout=30)
                probe.update(state="ok", detail="Test call to %s went through" % model)
            except net.UpstreamError as e:
                if e.status == 404:  # configured model retired: try the automatic pick once
                    probe.update(state="error", detail="Test model %s not found" % model)
                    continue
                state, detail = classify_gemini_probe(e)
                probe.update(state=state, detail=detail)
            break
        probe.update(at=now_ts(), model=model)
    notes = []
    if probe.get("at"):
        notes.append("%s (%s)." % (probe["detail"], time.strftime("%d %b %H:%M", time.localtime(probe["at"]))))
    notes.append("Google has no usage/spend API for keys: add Gemini API spend as a manual entry under Costs.")
    return _result(
        plan="API key",
        metrics={"models_available": len(models), "probe_state": probe.get("state"), "probe_detail": probe.get("detail"),
                 "probe_at": probe.get("at"), "probe_next": (probe.get("at") or now_ts()) + (
                     GEMINI_PROBE_OK_EVERY if probe.get("state") == "ok" else GEMINI_PROBE_FAIL_EVERY)},
        notes=notes,
    )


FETCHERS = {
    "claude": fetch_claude,
    "codex": fetch_codex,
    "antigravity": fetch_antigravity,
    "opencode": fetch_opencode,
    "openrouter": fetch_openrouter,
    "moonshot": fetch_moonshot,
    "kimi_code": fetch_kimi_code,
    "gemini": fetch_gemini,
    "grok": fetch_grok,
}
