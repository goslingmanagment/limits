#!/usr/bin/env python3
"""Единый экран лимитов: Claude (через claude-swap) + Codex (через CodexBar) + Antigravity (как в T3 Code).

Единый список cswap, CodexBar и профилей Codex из Orca.
Даты подписок: данные входа Codex и отдельно подтверждённые даты Claude и Antigravity.

  python3 watch.py            # ↑↓ Enter — переключить Claude или Codex в T3, + — добавить Codex
  python3 watch.py --once     # один кадр и выход (годится для скриптов)
  python3 watch.py --stats    # статистика: сколько стоят 1% и 100% окон Claude, по неделям

Частота опроса: Claude раз в 60 с, Codex и Antigravity раз в 300 с (их чтение дороже).
"""

import argparse
import http.client
import json
import math
import os
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import codex_t3
from metadata import (
    antigravity_signins,
    claude_plans,
    discover_codex,
    load_subscriptions,
    parse_date,
    save_subscription,
)
from stats import TABS, as_json, report, screen
from worth import cache_dir, measure, observe

CSWAP = os.path.expanduser("~/.local/bin/cswap")
CODEXBAR = "/opt/homebrew/bin/codexbar"
CLAUDE_EVERY = 60
CODEX_EVERY = 300
ANTIGRAVITY_EVERY = 300
# The tier rarely changes; a failed check waits as long as a good one.
PLAN_EVERY = timedelta(hours=12)
PLAN_FIELDS = ("plan", "plan_id", "plan_checked_at", "plan_attempted_at")
STATS_EVERY = 300
BAR_WIDTH = 24
# cswap caches usage of inactive accounts for several minutes; only older data is news.
STALE_AFTER = 15 * 60
SOON_DAYS = 5
WEEK = timedelta(days=7)

RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
ORANGE = "\033[38;5;214m"
CYAN = "\033[36m"
SELECT = "\033[48;5;237m"
ACTIVE = "  ● активный"
ACTIVE_T3 = "  ● T3"
CODEX_DOWN = "CodexBar не отвечает (codexbar usage)"
KEYS = {"\x1b[A": "up", "\x1bOA": "up", "\x1b[B": "down", "\x1bOB": "down",
        "\x1b[C": "right", "\x1bOC": "right", "\x1b[D": "left", "\x1bOD": "left",
        "s": "stats", "S": "stats", "ы": "stats", "Ы": "stats",
        "+": "add", "c": "codex", "C": "codex", "с": "codex", "С": "codex",
        "\r": "enter", "\n": "enter", "\x1b": "escape",
        "r": "refresh", "R": "refresh", "к": "refresh", "К": "refresh",
        "q": "quit", "Q": "quit", "й": "quit", "Й": "quit"}


class FetchError(Exception):
    """A source gave no usable data; the message says why."""


def run(cmd, timeout=180, env=None):
    try:
        # No stdin: a child must never read the keys meant for the live screen.
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env,
                           stdin=subprocess.DEVNULL)
        # CodexBar returns useful per-account JSON even on a partial failure.
        return p.stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def binary(path, name):
    return path if os.path.exists(path) else (shutil.which(name) or path)


def color_for(pct):
    if pct >= 85:
        return RED
    if pct >= 60:
        return ORANGE
    return GREEN


def percentage(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def span(seconds):
    """'1d 10h' / '3h 33m' / '12m'."""
    d, rem = divmod(max(0, int(seconds)), 86400)
    h, m = rem // 3600, rem % 3600 // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def countdown(resets_at, now=None):
    moment = parse_date(resets_at)
    if not moment:
        return ""
    delta = (moment - (now or datetime.now(timezone.utc))).total_seconds()
    return span(delta) if delta > 0 else "сейчас"


def local_clock(resets_at):
    try:
        s = str(resets_at).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%d.%m %H:%M")
    except Exception:
        return ""


def fetch_claude():
    out = run([binary(CSWAP, "cswap"), "list", "--json"], timeout=120)
    try:
        data = json.loads(out)
    except ValueError:
        data = None
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        raise FetchError("claude-swap: " + str(data["error"].get("message") or "ошибка"))
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), list):
        raise FetchError("claude-swap не отвечает (cswap list --json)")
    accounts = []
    plans = claude_plans()
    for acc in data.get("accounts", []):
        windows = []
        fresh = acc.get("usage")
        # When a fetch fails cswap still reports the last good usage for display.
        u = fresh if isinstance(fresh, dict) else acc.get("lastGoodUsage")
        u = u if isinstance(u, dict) else {}
        named = [(u.get(key), label) for key, label in (("fiveHour", "5h"), ("sevenDay", "7d"))]
        named += [(sc, (sc.get("name") or "scoped")[:6]) for sc in u.get("scoped") or []
                  if isinstance(sc, dict)]
        for w, label in named:
            if not isinstance(w, dict) or percentage(w.get("pct")) is None:
                continue
            windows.append(
                {
                    "label": label,
                    "pct": float(w["pct"]),
                    "resets_at": w.get("resetsAt"),
                    "clock": local_clock(w.get("resetsAt")) or w.get("clock", ""),
                    "ahead": bool(w.get("aheadOfPace")),
                    "runs_out_at": (w.get("projectedExhaustionAt")
                                    if w.get("willLastToReset") is False else None),
                }
            )
        accounts.append(
            {
                "provider": "claude",
                "email": acc.get("email", "?"),
                "note": acc.get("organizationName", ""),
                "org": acc.get("organizationUuid"),
                "active": bool(acc.get("active")),
                "slot": acc.get("number"),
                "plan": plans.get(acc.get("email", "").casefold(), ""),
                "fetched_at": acc.get("usageFetchedAt" if isinstance(fresh, dict) else "lastGoodFetchedAt"),
                "error": "" if isinstance(fresh, dict) and windows else usage_error(acc.get("usageStatus")),
                "windows": windows,
            }
        )
    return accounts


def usage_error(status):
    return {
        "token_expired": "сессия истекла", "relogin_required": "нужен повторный вход",
        "keychain_unavailable": "хранилище входа недоступно",
        "foreign_credential": "данные входа другого аккаунта",
        "no_credentials": "нет данных входа", "api_key": "API-ключ: подписочных лимитов нет",
        "unavailable": "не удалось обновить",
    }.get(status, "лимиты не получены")


def codex_error(error):
    if not error:
        return ""
    message = str(error.get("message", "") if isinstance(error, dict) else error).lower()
    if any(word in message for word in ("login", "auth", "token", "credential", "401")):
        return "нужен повторный вход"
    return "CodexBar: не удалось получить лимиты"


def codex_key(account):
    workspace = account.get("account_id")
    return account["email"].casefold(), workspace if isinstance(workspace, str) else None


def mark_codex(accounts, profiles):
    """Reconcile the selected T3 login independently of cached quota and row order."""
    known = {p.key: p.active for p in profiles}
    seen = set()
    for acc in accounts or []:
        key = codex_key(acc)
        acc["switchable"] = key in known and key not in seen
        acc["active"] = acc["switchable"] and known[key]
        seen.add(key)
    return accounts


def local_codex(accounts):
    """Allow selection immediately, including while CodexBar is still polling."""
    profiles = codex_t3.profiles()
    rows = list(accounts or [])
    for p in profiles:
        if any(codex_key(a) == p.key for a in rows):
            continue
        ambiguous = any(a["email"].casefold() == p.email.casefold() for a in rows)
        rows.append({"provider": "codex", "email": p.email, "account_id": p.account_id,
                     "label": f"{p.email} · {p.account_id[-6:]}" if ambiguous else p.email,
                     "windows": [], "fetched_at": None,
                     "error": "лимиты по workspace не определены" if ambiguous else "загружаю лимиты…"})
    return mark_codex(rows or None, profiles)


def fetch_codex():
    inventory, homes = discover_codex(p.home for p in codex_t3.profiles())
    # A private per-invocation config adds profile homes without changing
    # CodexBar preferences or the login of any running application.
    with tempfile.TemporaryDirectory(prefix="limits-") as directory:
        config = Path(directory) / "codexbar.json"
        config.write_text(json.dumps({"version": 1, "providers": [{
            "id": "codex", "enabled": True, "codexProfileHomePaths": homes,
        }]}))
        out = run(
            [binary(CODEXBAR, "codexbar"), "usage", "--provider", "codex",
             "--all-accounts", "--source", "oauth", "--json", "--no-credits"],
            timeout=120, env=dict(os.environ, CODEXBAR_CONFIG=str(config)),
        )
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        data = []
    accounts = []
    for entry in data if isinstance(data, list) else [data]:
        if not isinstance(entry, dict):
            continue
        u = entry.get("usage") or {}
        pace = entry.get("pace") or {}
        windows = []
        for key, label in (("primary", "5h"), ("secondary", "7d")):
            w = u.get(key)
            if not isinstance(w, dict) or percentage(w.get("usedPercent")) is None:
                continue
            p = pace.get(key) or {}
            eta = percentage(p.get("etaSeconds"))
            windows.append(
                {
                    "label": label,
                    "pct": float(w["usedPercent"]),
                    "resets_at": w.get("resetsAt"),
                    "clock": local_clock(w.get("resetsAt")) or w.get("resetDescription", ""),
                    "ahead": p.get("stage") in ("ahead", "farAhead"),
                    # CodexBar reports the ETA relative to this fetch.
                    "runs_out_at": ((datetime.now(timezone.utc) + timedelta(seconds=eta)).isoformat()
                                    if eta is not None and p.get("willLastToReset") is False else None),
                }
            )
        label = entry.get("account") or ""
        email = u.get("accountEmail") or label.split(" — ")[0] or "codex"
        matches = [a for a in inventory if a["email"].casefold() == email.casefold()]
        # Same email can own several workspaces. Do not attach ambiguous billing
        # dates or combine their usage just because the email matches.
        metadata = matches[0] if len(matches) == 1 else {}
        accounts.append(
            {
                **metadata,
                "provider": "codex",
                "email": email,
                "label": label if len(matches) > 1 else email,
                "note": (u.get("loginMethod") or "").upper(),
                "plan": u.get("loginMethod") or metadata.get("plan", ""),
                "active": False,
                "fetched_at": u.get("updatedAt"),
                "error": codex_error(entry.get("error")) or ("" if windows else "лимиты не получены"),
                "windows": windows,
            }
        )
    seen = {a["email"].casefold() for a in accounts}
    for item in inventory:
        if item["email"].casefold() not in seen:
            accounts.append(dict(item, provider="codex", active=False, windows=[],
                                 fetched_at=None, error="аккаунт не вернулся из CodexBar"))
    return mark_codex(accounts or None, codex_t3.profiles())


QUOTA_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary"
TIER_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist"
# Antigravity's own client, as T3 Code sends it.
AGENT = "antigravity/hub/2.24.0 (aidev_client; os_type=darwin; arch=arm64; cl=963137146)"
EXPIRED = "вход истёк — открой Antigravity, чтобы обновить"
PERIODS = {"weekly": ("7d", WEEK), "5h": ("5h", timedelta(hours=5))}


def google(url, token, body):
    """One POST to Antigravity's backend, as T3 Code makes it; the token goes to this host and nowhere else."""
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json", "User-Agent": AGENT})
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read())


def google_error(error):
    """A short phrase for a failed request; the error itself is never shown."""
    if isinstance(error, urllib.error.HTTPError):
        return ("Antigravity: вход отклонён, войди заново" if error.code in (401, 403)
                else f"Antigravity не отвечает (HTTP {error.code})")
    return "Antigravity: формат ответа не распознан" if isinstance(error, ValueError) else "Antigravity не отвечает"


def antigravity_windows(groups, asked):
    """Windows of Antigravity's quota summary, Gemini first and the week before 5h; labels of those without a number.

    T3 Code's rule: a full window without a description whose reset lies one window after the request
    has not been used, and that reset is no moment to count down to.
    """
    windows, missing, amounts = [], [], {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        for bucket in group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            ident, name = str(bucket.get("bucketId") or ""), str(group.get("displayName") or "")
            pool = ("Gemini" if ident.startswith("gemini-") else "Cl/GPT" if ident.startswith("3p-")
                    else re.sub(r"(?i)\s*\bmodels\b", "", name).strip()[:6] or "?")
            period, length = PERIODS.get(bucket.get("window"), (str(bucket.get("window") or "?"), None))
            # Gemini is the section's own limit and reads like Claude's and Codex's rows; other pools get a short tag.
            tag = "" if pool == "Gemini" else "C+G" if pool == "Cl/GPT" else pool[:3]
            label, fraction = f"{tag} {period}".strip(), bucket.get("remainingFraction")
            # A disabled pool, a count without a fraction or junk is a gap, never 0% or 100%.
            if bucket.get("disabled") is True or type(fraction) not in (int, float) or not 0 <= fraction <= 1:
                missing.append(label)
                if "remainingAmount" in bucket:
                    amounts[label] = bucket["remainingAmount"]
                continue
            resets = parse_date(bucket.get("resetTime"))
            untouched = (fraction == 1 and not bucket.get("description") and length and resets
                         and abs((resets - asked - length).total_seconds()) <= 60)
            resets_at = resets.isoformat() if resets and not untouched else None
            windows.append({"label": label, "pct": 100.0 * (1 - fraction), "resets_at": resets_at,
                            "clock": local_clock(resets_at), "ahead": False, "runs_out_at": None,
                            "pool": pool, "period": period, "id": ident or None})
    order = list(dict.fromkeys(w["pool"] for w in windows))
    windows.sort(key=lambda w: (w["pool"] != "Gemini", order.index(w["pool"]), w["period"] != "7d"))
    return windows, missing, amounts


def antigravity_tier(token):
    """The paid tier, else the current one, as Antigravity's backend names it; {} when it cannot tell."""
    try:
        answer = google(TIER_URL, token, {"metadata": {"ideType": "ANTIGRAVITY", "platform": "PLATFORM_UNSPECIFIED",
                                                       "pluginType": "GEMINI"}})
    except (OSError, ValueError, http.client.HTTPException):
        return {}
    tiers = [answer.get(key) for key in ("paidTier", "currentTier")] if isinstance(answer, dict) else []
    tier = next((t for t in tiers if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"]), None)
    return {"plan": tier["name"].removeprefix("Google "), "plan_id": tier.get("id")} if tier else {}


def fetch_antigravity(previous=None):
    """Google Antigravity accounts signed in on this Mac, read the way T3 Code does; None when there are none.

    Sign-ins come from the keychain and T3 Code profiles into memory, and their tokens go only to Google:
    `limits` never refreshes, stores or shows them. A failure stays on the account with its last numbers.
    """
    signins = antigravity_signins()
    if not signins and not previous:
        return None
    cached = {acc["email"].casefold(): acc for acc in previous or []}
    accounts = []
    for signin in signins:
        before = cached.pop(signin["email"].casefold(), {})
        acc = {"provider": "antigravity", "email": signin["email"], "active": False, "fetched_at": None,
               "error": "", "windows": [], **{field: before[field] for field in PLAN_FIELDS if field in before}}
        accounts.append(acc)
        asked = datetime.now(timezone.utc)
        if signin["method"] != "consumer":
            acc["error"] = "тип входа не поддерживается"
            continue
        # Like T3 Code, never refresh a personal sign-in: Antigravity renews it on its next turn.
        if not signin["token"] or not signin["expires"] or (signin["expires"] - asked).total_seconds() <= 60:
            acc["error"] = EXPIRED
            continue
        try:
            answer = google(QUOTA_URL, signin["token"], {})  # an empty body: with a project Google leaves out Gemini
        except (OSError, ValueError, http.client.HTTPException) as error:
            acc["error"] = google_error(error)
            continue
        groups = answer.get("groups") if isinstance(answer, dict) else None
        if not isinstance(groups, list) and isinstance(answer, dict) and isinstance(answer.get("buckets"), list):
            groups = [{"buckets": answer["buckets"]}]
        if not isinstance(groups, list):
            acc["error"] = "Antigravity: формат ответа не распознан"
            continue
        acc["windows"], acc["missing"], amounts = antigravity_windows(groups, asked)
        acc["fetched_at"] = asked.isoformat(timespec="seconds")
        if amounts:
            acc["remaining_amount"] = amounts
        attempted = parse_date(acc.get("plan_attempted_at"))
        if not (attempted and asked - attempted < PLAN_EVERY):
            acc["plan_attempted_at"] = acc["fetched_at"]
            tier = antigravity_tier(signin["token"])
            if tier:
                acc.update(tier, plan_checked_at=acc["fetched_at"])
    # An account whose sign-in is gone keeps its last numbers and says why.
    return accounts + [{"provider": "antigravity", "email": acc["email"], "active": False, "fetched_at": None,
                        "error": "вход не найден", "windows": []} for acc in cached.values()]


def merge_last_good(old, fresh):
    if fresh is None:
        return old
    def key(acc):
        return (acc["email"], acc.get("account_id") or acc.get("label", ""))
    previous = {key(a): a for a in old or []}
    for acc in fresh:
        before = previous.get(key(acc))
        if acc.get("error") and not acc["windows"] and before:
            acc["windows"] = before["windows"]
            acc["fetched_at"] = before.get("fetched_at")
            # Antigravity's gaps and tier come with the same reading; a source's own fields are never replaced.
            for field in ("missing", *PLAN_FIELDS):
                if field in before:
                    acc.setdefault(field, before[field])
    return fresh


def cache_path(provider="codex"):
    return cache_dir() / f"{provider}.json"


def load_cache(provider):
    """A slow source's accounts from the previous run, so the screen need not wait for it."""
    try:
        accounts = json.loads(cache_path(provider).read_text()).get("accounts")
    except (OSError, ValueError, AttributeError):
        return None
    def valid(acc):
        return (isinstance(acc, dict) and acc.get("provider") == provider and isinstance(acc.get("email"), str)
                and isinstance(acc.get("windows"), list)
                and all(isinstance(w, dict) and isinstance(w.get("label"), str)
                        and percentage(w.get("pct")) is not None for w in acc["windows"]))
    return accounts if isinstance(accounts, list) and accounts and all(map(valid, accounts)) else None


def save_cache(provider, accounts):
    path = cache_path(provider)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
            json.dump({"accounts": accounts}, stream, ensure_ascii=False)
        os.replace(stream.name, path)
    except OSError:
        pass


def load_codex_cache():
    return load_cache("codex")


def save_codex_cache(accounts):
    save_cache("codex", accounts)


def save_antigravity_cache(accounts):
    """Each account's last clean reading; a failed poll never replaces one on disk. Tokens are never in it."""
    kept = {acc["email"].casefold(): acc for acc in load_cache("antigravity") or []}
    for acc in accounts or []:
        if not acc.get("error") and acc["windows"]:
            kept[acc["email"].casefold()] = acc
    if kept:
        save_cache("antigravity", list(kept.values()))


def switch_account(slot):
    out = run([binary(CSWAP, "cswap"), "switch", str(slot), "--json"], timeout=60)
    try:
        data = json.loads(out)
    except ValueError:
        data = None
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        raise FetchError("cswap: " + str(data["error"].get("message") or "ошибка"))
    if not isinstance(data, dict) or "switched" not in data:
        raise FetchError("cswap switch не ответил")
    return data


def rolled(window, provider, now):
    """The window as it is now if its reset has already passed.

    Claude weekly limits keep a fixed 7-day cadence (cswap's menu bar rolls them
    the same way). A 5h window, like any Codex window, starts again on first use.
    """
    moment = parse_date(window.get("resets_at"))
    if not moment or moment > now:
        return window
    weekly = provider == "claude" and window["label"] != "5h"
    following = moment + WEEK * ((now - moment) // WEEK + 1) if weekly else None
    return dict(window, pct=0.0, ahead=False, runs_out_at=None,
                resets_at=following and following.isoformat(),
                clock=following and local_clock(following.isoformat()) or "")


def roll_over(accounts, now):
    if accounts is None:
        return None
    return [dict(acc, windows=[rolled(w, acc["provider"], now) for w in acc["windows"]]) for acc in accounts]


def subscription_text(subscription, now=None):
    """Short paid-through date and whether it needs a look; never inferred from limits."""
    until = parse_date((subscription or {}).get("until"))
    if not until:
        return "нет даты подписки", False
    now = now or datetime.now(timezone.utc)
    date_only = len(subscription["until"]) == 10
    day = until.date() if date_only else until.astimezone().date()
    today = now.astimezone().date()
    word = "продление" if subscription.get("kind") == "renews" else "оплачено до"
    text = f"{word} {day.strftime('%d.%m' if day.year == today.year else '%d.%m.%Y')}"
    if (day < today) if date_only else (until <= now):
        return text + " — проверь", True
    days = (day - today).days
    if days > SOON_DAYS:
        return text, False
    return text + (" (сегодня)" if days == 0 else " (завтра)" if days == 1 else f" ({days} дн.)"), True


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def clip_line(line, width):
    """Clip visible cells, preserving whole SGR sequences and a final reset."""
    parts, used = [], 0
    for part in re.split(r"(\x1b\[[0-9;]*m)", line):
        if ANSI.fullmatch(part):
            parts.append(part)
        elif used < width:
            parts.append(part[:width - used])
            used += len(part[:width - used])
    return "".join(parts) + RESET


def visible(text):
    return len(ANSI.sub("", text))


def pad(text, width):
    return text + " " * (width - visible(text))


def shared_domain(accounts):
    """The email domain every account has, so the screen can leave it out."""
    domains = {a["email"].casefold().rpartition("@")[2] if "@" in a["email"] else None for a in accounts}
    return domains.pop() if len(domains) == 1 and None not in domains else ""


def pace_alert(w, now, forecast=True):
    if w["pct"] >= 100:
        return f"{RED}■ исчерпан{RESET}"
    if not forecast:
        return ""
    runs_out = parse_date(w.get("runs_out_at"))
    if runs_out:
        left = (runs_out - now).total_seconds()
        return f"{ORANGE}▲ {'кончится через ~' + span(left) if left > 0 else 'на исходе'}{RESET}"
    if w.get("ahead"):
        return f"{ORANGE}▲ быстрее нормы{RESET}"
    return ""


def notice_text(acc, age, now):
    # A window the source gave no number for is named, not left out without a word.
    gaps = "нет данных: " + ", ".join(acc["missing"]) if acc.get("missing") else ""
    if not acc["windows"]:
        return acc.get("error") or gaps or "лимиты не получены"
    observed = parse_date(acc.get("fetched_at"))
    if observed:
        age = (now - observed).total_seconds()
    if acc.get("error"):
        return acc["error"] + " · последние данные" + (f" {span(age)} назад" if age is not None else "")
    stale = f"данные {span(age)} назад" if age is not None and age > STALE_AFTER else ""
    return " · ".join(text for text in (stale, gaps) if text)


def identity(acc, domain, subscription, now):
    """Rows of the account column: name, plan, paid-through date."""
    name = acc.get("label") or acc["email"]
    if domain:
        name = re.sub("@" + re.escape(domain), "", name, flags=re.IGNORECASE)
    badge = ACTIVE_T3 if acc["provider"] == "codex" else ACTIVE
    rows = [f"{BOLD}{name}{RESET}" + (f"{CYAN}{badge}{RESET}" if acc["active"] else "")]
    plan = acc.get("plan") or ""
    if plan:
        rows.append(f"{DIM}{plan[0].upper() + plan[1:]}{RESET}")
    text, warn = subscription_text(subscription, now)
    return rows + [f"{YELLOW if warn else DIM}{text}{RESET}"]


def weekly_left(accounts, now, pool=None):
    """Weekly percent the accounts of one provider (one Antigravity pool) still have until the first of them resets.

    An account without a weekly reading is left out and counted, never taken as unused.
    """
    weekly = [next((w for w in acc["windows"] if w.get("period", w["label"]) == "7d" and w.get("pool") == pool),
                   None) for acc in accounts]
    known = [w for w in weekly if w]
    if not known:
        return ""
    left = sum(max(0.0, 100 - w["pct"]) for w in known)
    text = f"осталось {BOLD}{left:.0f}%{RESET}"
    resets = [m for m in (parse_date(w.get("resets_at")) for w in known) if m and m > now]
    if resets:
        seconds = (min(resets) - now).total_seconds()
        text += f" на {span(seconds)}"
        # Under a day the whole remainder is the budget; a daily rate would only inflate it.
        if seconds >= 86400:
            text += f" · ≈{BOLD}{left * 86400 / seconds:.0f}%{RESET} в день"
    missing = len(weekly) - len(known)
    return text + (f" · {YELLOW}без данных: {missing}{RESET}" if missing else "")


def window_row(w, label_w, bar_w, reset_w, now):
    pct = w["pct"]
    col = color_for(pct)
    filled = max(0, min(bar_w, round(bar_w * pct / 100)))
    bar = col + "━" * filled + RESET + DIM + "─" * (bar_w - filled) + RESET
    number = f"{DIM if pct == 0 else BOLD + col}{pct:>3.0f}%{RESET}"
    return (f"{w['label']:<{label_w}}  {number}  {bar}"
            f"   {DIM}{countdown(w.get('resets_at'), now):>{reset_w}}{RESET}")


def in_use(acc):
    """Gemini rows always; another Antigravity pool once it has been used. `--json` keeps every window."""
    used = {w.get("pool") for w in acc["windows"] if w["pct"] > 0 or w.get("resets_at")}
    return dict(acc, windows=[w for w in acc["windows"] if w.get("pool") in (None, "Gemini") or w["pool"] in used])


def render(claude, codex, claude_age, codex_age, errors, subscriptions=None, now=None,
           cursor=None, status="", interactive=False, antigravity=None, antigravity_age=None):
    size = shutil.get_terminal_size((120, 40))
    width = max(1, size.columns - 1)
    now = now or datetime.now(timezone.utc)
    subscriptions = subscriptions or {}
    antigravity = [in_use(acc) for acc in antigravity or []]
    groups = [(title, group, age) for title, group, age in
              (("CLAUDE", claude, claude_age), ("CODEX", codex, codex_age),
               ("ANTIGRAVITY", antigravity, antigravity_age)) if group]
    accounts = [(acc, age) for _, group, age in groups for acc in group]
    # An account whose email is unknown has no domain to share or to break the sharing.
    domain = shared_domain([acc for acc, _ in accounts if "@" in acc["email"]])
    idents = [identity(acc, domain, subscriptions.get(acc["provider"] + ":" + acc["email"].casefold(),
                                                     acc.get("subscription")), now)
              for acc, _ in accounts]
    windows = [w for acc, _ in accounts for w in acc["windows"]]
    # Providers project from the average pace since the window opened. On an idle
    # account that never counts down, so only the active Claude account gets it.
    alerts = [[pace_alert(w, now, acc["provider"] == "claude" and acc["active"]) for w in acc["windows"]]
              for acc, _ in accounts]

    # Columns: slot | account | window label, percent, bar, time to reset | alert.
    # Reserve badge space so the usage bars stay still on a switch.
    name_w = max([visible(row) for rows in idents for row in rows]
                 + [visible(rows[0]) + (len(ACTIVE) if acc["provider"] == "claude" else len(ACTIVE_T3))
                    for (acc, _), rows in zip(accounts, idents) if not acc["active"] and choice(acc)], default=0)
    label_w = max((len(w["label"]) for w in windows), default=2)
    reset_w = max((len(countdown(w.get("resets_at"), now)) for w in windows), default=0)
    alert_w = max((visible(alert) for row in alerts for alert in row), default=0)
    left_w = 5 + name_w + 3
    fixed = left_w + label_w + 2 + 4 + 2 + 3 + reset_w + (3 + alert_w if alert_w else 0)
    bar_w = max(10, min(BAR_WIDTH, width - fixed))
    alerts_inline = fixed + bar_w <= width

    blocks: list[list[str]] = []
    chosen = None
    for (acc, age), rows, account_alerts in zip(accounts, idents, alerts):
        right = []
        for w, alert in zip(acc["windows"], account_alerts):
            right.append(window_row(w, label_w, bar_w, reset_w, now))
            if alert and alerts_inline:
                right[-1] += "   " + alert
            elif alert:
                right.append(" " * (label_w + 8) + alert)
        notice = notice_text(acc, age, now)
        if notice:
            right.append(f"{YELLOW}{notice}{RESET}")
        slot = str(acc.get("slot") or "") if acc["provider"] == "claude" else ""
        if cursor is not None and choice(acc) == cursor:
            chosen = len(blocks)
        mark = "▶ " if chosen == len(blocks) else "  "
        blocks.append([
            (f"{BOLD}{mark}{slot:<2}{RESET} " if i == 0 else " " * 5)
            + pad(rows[i] if i < len(rows) else "", name_w) + "   " + (right[i] if i < len(right) else "")
            for i in range(max(len(rows), len(right)))
        ])

    if chosen is not None:
        # The selected account sits on a band as wide as the table.
        table_w = max(visible(line) for block in blocks for line in block)
        blocks[chosen] = [SELECT + line.replace(RESET, RESET + SELECT) + " " * (table_w - visible(line)) + RESET
                          for line in blocks[chosen]]

    reset_end = left_w + label_w + 2 + 4 + 2 + bar_w + 3 + reset_w
    def title_line(title, group):
        line = f"  {BOLD}{title}{RESET}"
        # Antigravity pools are separate limits, never summed: Gemini leads, another pool only with its rows.
        pool = "Gemini" if group[0]["provider"] == "antigravity" else None
        others = [w for acc in group for w in acc["windows"] if w.get("pool", pool) != pool and w.get("period") == "7d"]
        parts = [weekly_left(group, now, pool)] + [
            f"{name} {BOLD}{sum(max(0.0, 100 - w['pct']) for w in others if w['pool'] == name):.0f}%{RESET}"
            for name in dict.fromkeys(w["pool"] for w in others)]
        left = " · ".join(part for part in parts if part)
        if left:
            line += "   " + left
        gap = reset_end - 11 - visible(line)
        # The column title goes whole or not at all: a long header on a narrow screen leaves it out.
        if not reset_w or gap < 2 or reset_end > width:
            return line
        return line + " " * gap + f"{DIM}сброс через{RESET}"

    hint = ("↑↓ выбрать · Enter переключить · c Codex · + добавить · s статистика · r обновить · q выход"
            if interactive else "переключить Claude: cswap switch <номер> · добавить Codex: limits --add-codex")
    if interactive and len(hint) + 2 > width:
        hint = "↑↓ выбрать · Enter сменить · c Codex · + добавить · s стат · r ↻ · q выход"
    stamp = f"   ·   обновлено {now.astimezone():%H:%M}"
    if len(hint) + len(stamp) + 2 > width:
        stamp = ""
    footer = [""] + [f"  {RED}{e}{RESET}" for e in errors] + ([f"  {status}"] if status else []) + [
        f"  {DIM}{hint}{stamp}{RESET}"]
    # A blank line before every account only when everything still fits on the screen.
    tight = 2 * len(groups) - 1 + sum(map(len, blocks)) + len(footer)
    spacious = tight + len(blocks) < size.lines
    lines: list[str] = []
    i = 0
    for title, group, _ in groups:
        if lines:
            lines.append("")
        lines.append(title_line(title, group))
        for block in blocks[i:i + len(group)]:
            if spacious:
                lines.append("")
            lines += block
        i += len(group)
    if not accounts:
        lines.append(f"  {RED}нет данных{RESET}")
    return "\n".join(clip_line(line, width) for line in lines + footer)


def short_name(acc):
    return acc["email"].split("@")[0]


def tab_title(claude, now=None):
    active = next((a for a in claude or [] if a["active"] and a["windows"]), None)
    if not active:
        return "limits"
    now = now or datetime.now(timezone.utc)
    top = max(w["pct"] for w in active["windows"])
    alarm = any(pace_alert(w, now) for w in active["windows"])
    return f"limits · {short_name(active)} {top:.0f}%" + (" ▲" if alarm else "")


def keys(data):
    """Key names in one read from the terminal; digits stay digits, the rest is dropped."""
    text, found = data.decode("utf-8", "ignore"), []
    while text:
        chunk = next((text[:size] for size in (3, 1) if text[:size] in KEYS), None)
        if chunk:
            found.append(KEYS[chunk])
        elif text[0].isdigit():
            found.append(text[0])
        text = text[len(chunk or text[0]):]
    return found


def choice(acc):
    if acc["provider"] == "claude":
        return acc.get("slot")
    if acc["provider"] == "codex" and acc.get("switchable"):
        return codex_key(acc)
    return None


def move(cursor, key, claude, codex=None):
    """Claude keeps numeric slots. A Codex selection follows the identity across refreshes."""
    accounts = (claude or []) + (codex or [])
    slots = [choice(acc) for acc in accounts if choice(acc)]
    if key == "codex":
        options = [choice(a) for a in codex or [] if choice(a)]
        if not options:
            return None
        current = next((choice(a) for a in codex or [] if a["active"]), None)
        start = cursor if cursor in options else current
        return options[(options.index(start) + 1) % len(options)] if start in options else options[0]
    if key == "escape" or not slots:
        return None
    if key.isdigit():
        return int(key) if int(key) in slots else cursor
    # The first arrow press steps away from the active account.
    start = cursor if cursor in slots else next((choice(a) for a in accounts if a["active"] and choice(a)), None)
    if start is None:
        return slots[0]
    step = slots.index(start) + (1 if key == "down" else -1)
    return slots[max(0, min(len(slots) - 1, step))]


def background(job):
    """Run a job in a daemon thread: quitting never waits for a slow CLI."""
    box = {}
    def work():
        try:
            box["result"] = job()
        except Exception as error:
            box["error"] = error
    box["thread"] = threading.Thread(target=work, daemon=True)
    box["thread"].start()
    return box


def switch_note(result, error):
    if error is not None:
        return f"{RED}✗ {error}{RESET}"
    to = result.get("to") or {}
    if result.get("switched"):
        return f"{GREEN}✓ Переключено на {to.get('number', '')} {str(to.get('email', '')).split('@')[0]}{RESET}"
    return f"{DIM}{result.get('message') or 'без изменений'}{RESET}"


def snapshot(args, subscriptions, color):
    try:
        claude, claude_error = fetch_claude(), ""
    except FetchError as error:
        claude, claude_error = None, str(error)
    codex = fetch_codex()
    if codex is not None:
        save_codex_cache(codex)
    # Cached accounts keep their last numbers through a failure and spare a tier check on every run.
    previous = load_cache("antigravity")
    antigravity = merge_last_good(previous, fetch_antigravity(previous))
    save_antigravity_cache(antigravity)
    errors = [message for message in (claude_error, "" if codex is not None else CODEX_DOWN) if message]
    moment = datetime.now(timezone.utc)
    claude, codex, antigravity = (roll_over(group, moment) for group in (claude, codex, antigravity))
    accounts = (claude or []) + (codex or []) + (antigravity or [])
    if args.json:
        for acc in accounts:
            acc["subscription"] = subscriptions.get(
                acc["provider"] + ":" + acc["email"].casefold(), acc.get("subscription"))
        print(json.dumps({"accounts": accounts, "errors": errors}, ensure_ascii=False, indent=2))
    else:
        frame = render(claude, codex, 0.0, 0.0, errors, subscriptions, antigravity=antigravity, antigravity_age=0.0)
        print(frame if color else ANSI.sub("", frame))
    return 0 if any(a["windows"] for a in accounts) else 1


def poll_claude(failed):
    """Claude's limits; what they show now is also kept for the statistics, which cannot ask again later."""
    accounts = fetch_claude()
    try:
        observe(accounts)
        failed["observe"] = ""
    except Exception as error:  # the limits themselves must show whatever happens to the statistics
        failed["observe"] = f"наблюдения для статистики не записаны: {error}"
    return accounts


def statistics(args, color):
    """`--observe` keeps what the statistics need and leaves; `--stats` also measures and prints."""
    try:
        claude = fetch_claude()
        observe(claude)
        if not args.stats:
            return 0
        result = measure(claude)
    except FetchError as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error) as error:
        print(f"статистика не посчитана: {error}", file=sys.stderr)
        return 1
    text = as_json(result) if args.json else report(result)
    print(text if color or args.json else ANSI.sub("", text))
    return 0


def live(subscriptions, color):
    """Keep usage polling independent of T3 login and account selection."""
    fd = sys.stdin.fileno() if sys.stdin.isatty() else None
    saved = termios.tcgetattr(fd) if fd is not None else None
    if fd is not None:
        tty.setcbreak(fd)
    # Like any full-screen tool: own screen, no cursor; the shell's screen returns on exit.
    sys.stdout.write("\033[?1049h\033[?25l")
    jobs = {}
    cancel_login = threading.Event()
    try:
        failed = {"claude": "", "codex": "", "antigravity": "", "observe": "", "stats": ""}
        data = {"claude": None, "codex": local_codex(load_codex_cache()), "antigravity": load_cache("antigravity")}
        sources = {"claude": (lambda: poll_claude(failed), CLAUDE_EVERY), "codex": (fetch_codex, CODEX_EVERY),
                   "antigravity": (lambda: fetch_antigravity(data["antigravity"]), ANTIGRAVITY_EVERY)}
        fetched = {"claude": 0.0, "codex": 0.0, "antigravity": 0.0}
        cursor, note, note_until, refreshing = None, "", 0.0, False
        pending = None
        retry_at, refresh_after_poll = 0.0, False

        def selected():
            return next((a for name in ("claude", "codex") for a in data[name] or []
                         if cursor is not None and choice(a) == cursor), None)

        # The statistics screen: measured on entry and every few minutes while it is open.
        view, tab, scroll, measured, measured_at = "limits", 0, 0, None, 0.0
        began, drawn_at, drawn_size = time.time(), 0.0, None
        while True:
            changed = False
            for name, (fetch, every) in sources.items():
                if name not in jobs and time.time() - fetched[name] >= every:
                    jobs[name] = background(fetch)
            if view == "stats" and data["claude"] and "stats" not in jobs and time.time() - measured_at >= STATS_EVERY:
                jobs["stats"] = background(lambda accounts=data["claude"]: measure(accounts))
            for name in [name for name, job in jobs.items() if not job["thread"].is_alive()]:
                job, changed = jobs.pop(name), True
                result, error = job.get("result"), job.get("error")
                if name == "add":
                    note_until = time.time() + 10
                    if error:
                        note = f"{YELLOW}{error}{RESET}"
                    else:
                        data["codex"] = local_codex(data["codex"])
                        cursor = result.key
                        fetched["codex"], refresh_after_poll = 0.0, "codex" in jobs
                        note = f"Добавлен {result.email}"
                    continue
                if name == "switch":
                    # Move the active marker now; asking cswap again at once confirms it.
                    if result and result.get("switched"):
                        slot = (result.get("to") or {}).get("number")
                        data["claude"] = [dict(a, active=a.get("slot") == slot) for a in data["claude"] or []]
                    cursor, fetched["claude"] = None, 0.0
                    note, note_until = switch_note(result, error), time.time() + 8
                    continue
                if name == "stats":
                    measured_at, measured = time.time(), measured if error else result
                    failed[name] = f"статистика не посчитана: {error}" if error else ""
                    continue
                fetched[name] = time.time()
                if name == "codex":
                    failed[name] = "" if result is not None else f"CodexBar: {error}" if error else CODEX_DOWN
                else:
                    # Antigravity without a sign-in or a cache returns None: no section and no error.
                    failed[name] = "" if error is None else str(error) if isinstance(error, FetchError) \
                        else f"{'claude-swap' if name == 'claude' else 'Antigravity'}: {error}"
                data[name] = merge_last_good(data[name], result)
                if name == "codex":
                    data[name] = local_codex(data[name])
                    if refresh_after_poll:
                        fetched[name], refresh_after_poll = 0.0, False
                    if result is not None:
                        save_codex_cache(data["codex"])
                if name == "antigravity" and result is not None:
                    save_antigravity_cache(data["antigravity"])
            refreshing = refreshing and any(name in jobs for name in sources)

            ready = select.select([fd] if fd is not None else [], [], [], 0.2)[0]
            pressed = os.read(ready[0], 64) if ready else None
            if pressed == b"":
                return 0  # the terminal is gone
            for key in keys(pressed) if pressed else []:
                changed = True
                target = selected()
                if key == "quit":
                    return 0
                if pending or "add" in jobs:
                    if key == "escape":
                        if "add" in jobs:
                            cancel_login.set()
                        pending = None
                        cursor, note, note_until = None, "Отменено", time.time() + 4
                    continue
                if view == "stats":
                    if key in ("stats", "escape"):
                        view = "limits"
                    elif key == "refresh":
                        measured_at = 0.0
                    elif key in ("left", "right"):
                        tab, scroll = (tab + (1 if key == "right" else -1)) % len(TABS), 0
                    elif key in ("up", "down"):
                        scroll = max(0, scroll + (1 if key == "down" else -1))
                    elif key.isdigit() and 1 <= int(key) <= len(TABS):
                        tab, scroll = int(key) - 1, 0
                    continue
                if key == "stats":
                    view = "stats"
                elif key in ("left", "right"):
                    continue
                elif key == "refresh":
                    fetched, refreshing = dict.fromkeys(fetched, 0.0), True
                    data["codex"] = local_codex(data["codex"])
                elif key == "add" and "switch" not in jobs:
                    cancel_login.clear()
                    jobs["add"] = background(lambda: codex_t3.add(cancel_login))
                    cursor, note, note_until = None, "Выбери другой аккаунт в браузере · Esc — отмена", float("inf")
                elif key == "enter" and target and "switch" not in jobs:
                    if target["active"]:
                        cursor, note, note_until = None, f"{short_name(target)} уже активный", time.time() + 5
                    elif target["provider"] == "codex":
                        previous = next((choice(a) for a in data["codex"] if a["active"]), None)
                        pending, retry_at, cursor = (codex_key(target), previous), 0.0, None
                    else:
                        jobs["switch"] = background(lambda slot=cursor: switch_account(slot))
                        note, note_until = f"переключаю на {cursor} {short_name(target)}…", float("inf")
                elif key != "enter":
                    cursor = move(cursor, key, data["claude"], data["codex"])
                    if key == "codex" and cursor is None:
                        note, note_until = "Нет входов Codex для T3 · + добавить", time.time() + 6

            if pending and time.monotonic() >= retry_at:
                changed = True
                try:
                    switched = codex_t3.switch(*pending)
                except codex_t3.Busy as error:
                    note = f"{error} · Esc — отмена · затем T3 → {pending[0][0]}"
                    retry_at, note_until = time.monotonic() + 1, float("inf")
                except (OSError, codex_t3.ProfileError) as error:
                    pending, note, note_until = None, f"{RED}{error}{RESET}", time.time() + 10
                else:
                    pending, note, note_until = None, f"{GREEN}✓ T3 → {switched.email}{RESET}", time.time() + 8

            size = shutil.get_terminal_size()
            if data["claude"] is None and "claude" in jobs and time.time() - began < 1:
                continue  # cswap answers in a moment; do not flash an empty screen
            if not (changed or size != drawn_size or time.time() - drawn_at >= 10):
                continue
            # A second limits window or T3 itself may have selected a different login.
            data["codex"] = local_codex(data["codex"])
            target = selected()
            loading = [title for name, title in (("codex", "Codex"), ("antigravity", "Antigravity"))
                       if data[name] is None and name in jobs]
            if target and "switch" not in jobs:
                switch_to = (f"T3 → {target.get('label') or target['email']}" if target["provider"] == "codex" else
                             f"переключиться на {cursor} {short_name(target)}")
                status = (f"{short_name(target)} уже активный · Esc — отмена" if target["active"] else
                          f"Enter — {switch_to} · Esc — отмена")
            elif note and time.time() < note_until:
                status = note
            elif refreshing:
                status = f"{DIM}обновляю…{RESET}"
            elif loading:
                status = f"{DIM}{', '.join(loading)}: загрузка…{RESET}"
            else:
                status = ""
            moment = datetime.now(timezone.utc)
            claude, codex, antigravity = (roll_over(data[name], moment) for name in ("claude", "codex", "antigravity"))
            ages = {name: time.time() - fetched[name] if fetched[name] else None for name in fetched}
            if view == "stats":
                waiting = ("считаю расход по транскриптам… первый раз около минуты" if measured is None
                           else "пересчитываю…") if "stats" in jobs else ""
                status = f"{RED}{failed['stats'] or failed['observe']}{RESET}" if failed["stats"] or failed["observe"] \
                    else f"{DIM}{waiting}{RESET}" if waiting else ""
                frame, scroll = screen(measured, tab, scroll, size.columns, size.lines, status)
            else:
                frame = render(claude, codex, ages["claude"], ages["codex"], [m for m in failed.values() if m],
                               subscriptions, cursor=cursor, status=status, interactive=fd is not None,
                               antigravity=antigravity, antigravity_age=ages["antigravity"])
            if not color:
                frame = ANSI.sub("", frame)
            # Overwrite in place inside a synchronized update instead of clearing: no flicker.
            body = "\n".join(line + "\033[K" for line in frame.split("\n"))
            sys.stdout.write(f"\033]2;{tab_title(claude)}\007\033[?2026h\033[H{body}\033[J\033[?2026l")
            sys.stdout.flush()
            drawn_at, drawn_size = time.time(), size
    finally:
        if "add" in jobs:
            cancel_login.set()
            jobs["add"]["thread"].join(timeout=2)
        if fd is not None and saved is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        # An empty title hands the tab back to the shell's own title.
        sys.stdout.write("\033[?25h\033[?1049l\033]2;\007")
        sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(description="Лимиты и подписки Claude + Codex (включая профили Orca) + Antigravity")
    codex = parser.add_mutually_exclusive_group()
    codex.add_argument("--add-codex", action="store_true", help="войти в новый аккаунт Codex для T3 через браузер")
    codex.add_argument("--switch-codex", metavar="EMAIL", help="переключить свободный T3 на указанный аккаунт Codex")
    parser.add_argument("--once", action="store_true", help="один кадр и выход")
    parser.add_argument("--json", action="store_true", help="один снимок JSON")
    parser.add_argument("--no-color", action="store_true", help="без ANSI-цветов")
    parser.add_argument("--stats", action="store_true",
                        help="статистика Claude: сколько стоят 1%% и 100%% окон, по неделям (с --json — данными)")
    parser.add_argument("--observe", action="store_true",
                        help="записать текущие проценты Claude для статистики и выйти (для запуска по расписанию)")
    parser.add_argument("--set-subscription", nargs=3, metavar=("PROVIDER", "EMAIL", "YYYY-MM-DD"),
                        help="запомнить подтверждённую дату; не продлевает подписку")
    parser.add_argument("--renews", action="store_true", help="дата означает автопродление")
    parser.add_argument("--subscription-source", default="вручную", help="источник подтверждённой даты")
    parser.add_argument("--history", action="store_true",
                        help="собрать токены Claude и Codex по дням за всё время в ~/.local/share/limits/history "
                             "(запускать перед тем, как уносить старые стенограммы)")
    args = parser.parse_args()
    if args.add_codex or args.switch_codex is not None:
        if args.once or args.json or args.stats or args.observe or args.history or args.set_subscription:
            parser.error("Вход и переключение Codex запускаются отдельной командой")
        try:
            if args.add_codex:
                print("Выбери другой аккаунт в браузере. Ctrl+C — отмена.", flush=True)
                profile = codex_t3.add()
                print(f"Добавлен {profile.email}. В limits нажми c и Enter для переключения.")
            else:
                profiles = codex_t3.Settings.load().profiles()
                matches = [p for p in profiles if p.email.casefold() == args.switch_codex.casefold()]
                if len(matches) != 1:
                    raise codex_t3.ProfileError("Нужен один профиль с таким адресом. Добавить — limits --add-codex")
                previous = next((p.key for p in profiles if p.active), None)
                selected = codex_t3.switch(matches[0].key, previous)
                print(f"Codex в T3 → {selected.email}")
            return 0
        except (codex_t3.ProfileError, OSError) as exc:
            print(exc, file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
    if args.history:
        from history import build
        return build()
    try:
        if args.set_subscription:
            save_subscription(*args.set_subscription, renews=args.renews, source=args.subscription_source)
            print("Дата подписки сохранена.")
            return 0
        subscriptions = load_subscriptions()
    except (OSError, ValueError) as error:
        print(f"Не удалось прочитать/сохранить даты подписок: {error}", file=sys.stderr)
        return 2
    once = args.once or args.json or not sys.stdout.isatty()
    color = sys.stdout.isatty() and not args.no_color and "NO_COLOR" not in os.environ
    if args.stats or args.observe:
        return statistics(args, color)
    try:
        return snapshot(args, subscriptions, color) if once else live(subscriptions, color)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
