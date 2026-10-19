#!/usr/bin/env python3
"""
Daily Report Bot
- Fetches today's GitHub activity (commits, PRs, issues, reviews) for the
  configured GitHub user.
- Summarizes into a CEO-friendly "Today:" list (LLM-rewritten if available,
  mechanical otherwise).
- Posts to a Slack channel/DM via an incoming webhook.

Scheduled by launchd: weekdays at 16:50 local time. See README.md.

Config: reads ./config.json (same directory as this script)
  {
    "github_token":      "ghp_...",
    "github_user":       "your-github-login",
    "github_org":        "your-org-name",  // optional: restrict GitHub activity
                                           //           to this org (string or
                                           //           list). Omit for all repos.
    "slack_webhook_url": "https://hooks.slack.com/services/T.../B.../...",
    "slack_channel":     "Dxxxxxxxxx",

    // Optional. If present, search.messages is called with `from:@me on:TODAY`
    // and the user's own Slack messages are added to the LLM context so the
    // daily report can also cover non-coding work (decisions, discussions).
    "slack_user_token":  "xoxp-...",

    // LLM rewrite backend(s): "codex", "anthropic", "gemini", or "none".
    // A list is a fallback chain — each backend is tried in order until one
    // succeeds (e.g. ["codex", "gemini"]). Defaults to "codex" if a codex CLI
    // is available, else "anthropic"/"gemini" if the matching key is set,
    // else "none".
    "llm_backend":       ["codex", "gemini"],

    // Only used when the chain includes "anthropic" / "gemini"
    "anthropic_api_key": "sk-ant-...",
    "gemini_api_key":    "AIza..."
  }

CLI flags:
  --dry-run     Print the post to stdout instead of sending to Slack.
  --test        Prefix the post with [TEST]. Still posts to Slack unless --dry-run.
  --no-llm      Skip the LLM rewrite entirely.
  --no-github   Skip GitHub fetching this run (overrides config.sources).
  --no-slack    Skip Slack message fetching this run (overrides config.sources).

Config:
  "sources": ["github", "slack"]    # default if missing — use both
  "sources": ["github"]             # GitHub only
  "sources": ["slack"]              # Slack only

The launchd schedule fires at exactly 16:50 Mon–Fri (America/Toronto).
"""

from __future__ import annotations
import datetime as _dt
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
import urllib.error
import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
LOG_PATH = ROOT / "daily_report.log"
TZ = ZoneInfo("America/Toronto")

# ---------- helpers ----------

def log(msg: str) -> None:
    line = f"[{_dt.datetime.now(TZ).isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    try:
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def log_block(title: str, body: str) -> None:
    """Display a multi-line block for verification when running interactively.

    Intentionally does NOT write to daily_report.log — these blocks are noisy
    and useful only for manual confirmation. Skipped entirely under launchd
    (no TTY), so the run stays quiet in unattended mode.
    """
    if not sys.stdout.isatty():
        return
    ts = _dt.datetime.now(TZ).isoformat(timespec="seconds")
    print(f"[{ts}] ----- BEGIN {title} -----", flush=True)
    print(body, flush=True)
    print(f"[{ts}] ----- END   {title} -----", flush=True)


def log_summary_counts(act: dict) -> None:
    """One-line tally of each source category for at-a-glance scanning."""
    parts = [
        f"GitHub: merged={len(act.get('prs_merged') or [])}",
        f"opened={len(act.get('prs_opened') or [])}",
        f"reviewed={len(act.get('prs_reviewed') or [])}",
        f"issues_opened={len(act.get('issues_opened') or [])}",
        f"commented={len(act.get('issue_comments') or [])}",
        f"commits={len(act.get('commits') or [])}",
        f"linked_issues={len(act.get('linked_issues') or [])}",
        f"| Slack messages={len(act.get('slack_messages') or [])}",
    ]
    log("source counts: " + ", ".join(parts))


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise SystemExit(f"config.json not found at {CONFIG_PATH}")
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def http_json(url: str, headers: dict, method: str = "GET", body: bytes | None = None,
               timeout: int = 30) -> tuple[int, dict | list | str]:
    req = urllib.request.Request(url, headers=headers, method=method, data=body)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            ct = resp.headers.get("Content-Type", "")
            if "json" in ct:
                return resp.status, json.loads(raw.decode("utf-8") or "null")
            return resp.status, raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            data = json.loads(raw.decode("utf-8") or "null")
        except Exception:
            data = raw.decode("utf-8", errors="replace")
        return e.code, data


# ---------- GitHub ----------

def gh_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "daily-report-bot/1.0",
    }


def _normalize_orgs(org_cfg) -> list[str]:
    """Accept a string, list, or None; return a lowercased list (may be empty)."""
    if not org_cfg:
        return []
    if isinstance(org_cfg, str):
        return [org_cfg.strip().lower()] if org_cfg.strip() else []
    if isinstance(org_cfg, list):
        return [str(o).strip().lower() for o in org_cfg if str(o).strip()]
    return []


def _repo_in_orgs(repo_full: str, orgs: list[str]) -> bool:
    """`repo_full` looks like 'owner/name'. Returns True if `orgs` is empty
    (no filter) or if the repo's owner matches one of the orgs."""
    if not orgs:
        return True
    owner = repo_full.split("/", 1)[0].lower() if "/" in repo_full else ""
    return owner in orgs


def fetch_today_activity(token: str, user: str, orgs: list[str] | None = None) -> dict:
    """Returns dict with lists for commits, prs_opened, prs_merged, prs_reviewed, issues_opened, issue_comments.

    If `orgs` is non-empty, activity is restricted to repos owned by one of
    those GitHub orgs/users. GitHub search's `org:` qualifier ANDs together,
    so multiple orgs are fetched as separate queries and merged.
    """
    orgs = orgs or []
    now_local = _dt.datetime.now(TZ)
    today_start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    today_start_utc = today_start_local.astimezone(_dt.timezone.utc)

    result = {
        "commits":           [],  # (repo, message, sha)
        "prs_opened":        [],  # (repo, number, title, url)
        "prs_merged":        [],  # (repo, number, title, url)
        "prs_reviewed":      [],  # (repo, number, title, url)
        "issues_opened":     [],  # (repo, number, title, url)
        "issue_comments":    [],  # (repo, number, title, url)
        "repos_touched":     set(),
    }

    # 1) Search API: PRs authored, updated today
    # Use search/issues which covers both issues and PRs
    today_str = today_start_local.strftime("%Y-%m-%d")
    base_queries = {
        "prs_authored":  f"author:{user}+type:pr+updated:>={today_str}",
        "issues_authored": f"author:{user}+type:issue+updated:>={today_str}",
        "prs_reviewed":  f"reviewed-by:{user}+type:pr+updated:>={today_str}",
        "issue_commented": f"commenter:{user}+updated:>={today_str}",
    }
    # Scope each query to the configured orgs. GitHub AND's multiple `org:`
    # qualifiers together, so we fan out one search per org.
    query_variants: list[tuple[str, str]] = []
    for label, q in base_queries.items():
        if orgs:
            for o in orgs:
                query_variants.append((label, f"{q}+org:{o}"))
        else:
            query_variants.append((label, q))

    seen_search_keys: set[tuple[str, str, int]] = set()  # (label, repo, number)
    for label, q in query_variants:
        url = f"https://api.github.com/search/issues?q={q}&per_page=50"
        status, data = http_json(url, gh_headers(token))
        if status != 200 or not isinstance(data, dict):
            log(f"search {label} ({q}) failed: {status} {data!r}")
            continue
        for item in data.get("items", []):
            updated = _dt.datetime.fromisoformat(item["updated_at"].replace("Z", "+00:00"))
            if updated < today_start_utc:
                continue
            repo = "/".join(item["repository_url"].split("/")[-2:])
            if not _repo_in_orgs(repo, orgs):
                continue
            number = item["number"]
            dedup_key = (label, repo, number)
            if dedup_key in seen_search_keys:
                continue
            seen_search_keys.add(dedup_key)
            title = item["title"]
            html_url = item["html_url"]
            result["repos_touched"].add(repo)
            is_pr = "pull_request" in item
            if label == "prs_authored" and is_pr:
                # check merged
                pr_info = item.get("pull_request", {})
                if pr_info.get("merged_at"):
                    merged_at = _dt.datetime.fromisoformat(pr_info["merged_at"].replace("Z", "+00:00"))
                    if merged_at >= today_start_utc:
                        result["prs_merged"].append((repo, number, title, html_url))
                        continue
                created = _dt.datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
                if created >= today_start_utc:
                    result["prs_opened"].append((repo, number, title, html_url))
            elif label == "issues_authored" and not is_pr:
                created = _dt.datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
                if created >= today_start_utc:
                    result["issues_opened"].append((repo, number, title, html_url))
            elif label == "prs_reviewed" and is_pr:
                result["prs_reviewed"].append((repo, number, title, html_url))
            elif label == "issue_commented":
                result["issue_comments"].append((repo, number, title, html_url))

    # 2) Events API for commits (pushes today)
    page = 1
    while page <= 3:
        url = f"https://api.github.com/users/{user}/events?per_page=100&page={page}"
        status, data = http_json(url, gh_headers(token))
        if status != 200 or not isinstance(data, list):
            log(f"events page {page} failed: {status}")
            break
        if not data:
            break
        stop = False
        for ev in data:
            created = _dt.datetime.fromisoformat(ev["created_at"].replace("Z", "+00:00"))
            if created < today_start_utc:
                stop = True
                break
            if ev.get("type") == "PushEvent":
                repo = ev["repo"]["name"]
                if not _repo_in_orgs(repo, orgs):
                    continue
                result["repos_touched"].add(repo)
                for c in ev.get("payload", {}).get("commits", []) or []:
                    msg = (c.get("message") or "").splitlines()[0][:140]
                    result["commits"].append((repo, msg, c.get("sha", "")[:7]))
        if stop:
            break
        page += 1

    # dedupe PR review entries against PR-authored entries
    authored_pr_keys = {(r, n) for r, n, *_ in result["prs_opened"] + result["prs_merged"]}
    result["prs_reviewed"] = [t for t in result["prs_reviewed"] if (t[0], t[1]) not in authored_pr_keys]

    # dedupe issue/PR comments against anything already surfaced (own PRs, reviews, own issues)
    already_surfaced = (
        authored_pr_keys
        | {(r, n) for r, n, *_ in result["issues_opened"]}
        | {(r, n) for r, n, *_ in result["prs_reviewed"]}
    )
    result["issue_comments"] = [t for t in result["issue_comments"] if (t[0], t[1]) not in already_surfaced]

    return result


# ---------- gh CLI enrichment ----------

def _gh_json(args: list[str], timeout: int = 20) -> dict | list | None:
    """Run a gh CLI command and return the parsed JSON (or None on failure)."""
    gh = _which("gh")
    if not gh:
        return None
    try:
        proc = subprocess.run([gh] + args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        log(f"gh {' '.join(args[:2])} timed out")
        return None
    except Exception as e:
        log(f"gh {' '.join(args[:2])} error: {e}")
        return None
    if proc.returncode != 0:
        log(f"gh {' '.join(args[:2])} rc={proc.returncode}: {proc.stderr[:200]}")
        return None
    out = proc.stdout.strip()
    if not out:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def _truncate(s: str | None, n: int) -> str:
    if not s:
        return ""
    s = s.strip()
    if len(s) <= n:
        return s
    return s[:n].rstrip() + "…"


_ISSUE_REF_RE = re.compile(
    r"(?:\bcloses?|\bfix(?:es)?|\bresolves?|\bsee|\bref(?:erences?|s)?|\bcf\.?)?"
    r"[^\w\d#]*?#(\d+)\b",
    re.IGNORECASE,
)


def _extract_issue_refs(text: str | None) -> set[int]:
    """Pull #NNN references out of a body/title."""
    if not text:
        return set()
    return {int(m) for m in _ISSUE_REF_RE.findall(text)}


def enrich_with_gh(act: dict, max_items_per_kind: int = 10,
                    max_commits: int = 20,
                    max_linked_issues: int = 8) -> dict:
    """Add PR/issue bodies, commit file lists, and bodies for linked issues.

    Mutates and returns `act` with extra fields:
      - PR/issue tuples gain a trailing dict {"body":..., "files":..., ...}
      - act["linked_issues"] = issues referenced from today's PR bodies
    """
    if not _which("gh"):
        act["linked_issues"] = []
        return act

    log("enriching activity via gh CLI")

    # --- PRs: fetch body + stats + files ---
    for kind in ("prs_merged", "prs_opened", "prs_reviewed"):
        enriched = []
        for idx, item in enumerate(act.get(kind, [])):
            r, n, t, u = item
            if idx >= max_items_per_kind:
                enriched.append((r, n, t, u, {}))
                continue
            data = _gh_json(["api", f"/repos/{r}/pulls/{n}"])
            meta = {}
            if isinstance(data, dict):
                meta = {
                    "body":      _truncate(data.get("body"), 1200),
                    "state":     data.get("state"),
                    "merged":    data.get("merged"),
                    "additions": data.get("additions", 0),
                    "deletions": data.get("deletions", 0),
                    "changed_files": data.get("changed_files", 0),
                    "labels":    [l.get("name") for l in (data.get("labels") or [])],
                }
                # Linked issues (gh adds these via .closing_issues_references on GraphQL only;
                # body text often mentions issue#N which is enough for the LLM)
            enriched.append((r, n, t, u, meta))
        act[kind] = enriched

    # --- Issues authored today: body + labels ---
    enriched_issues = []
    for idx, item in enumerate(act.get("issues_opened", [])):
        r, n, t, u = item
        if idx >= max_items_per_kind:
            enriched_issues.append((r, n, t, u, {}))
            continue
        data = _gh_json(["api", f"/repos/{r}/issues/{n}"])
        meta = {}
        if isinstance(data, dict):
            meta = {
                "body":   _truncate(data.get("body"), 1000),
                "state":  data.get("state"),
                "labels": [l.get("name") for l in (data.get("labels") or [])],
            }
        enriched_issues.append((r, n, t, u, meta))
    act["issues_opened"] = enriched_issues

    # --- Comments: pull thread context (title body + labels, since the comment
    #     itself isn't easily attributable by API without traversing) ---
    enriched_comments = []
    for idx, item in enumerate(act.get("issue_comments", [])):
        r, n, t, u = item
        if idx >= max_items_per_kind:
            enriched_comments.append((r, n, t, u, {}))
            continue
        data = _gh_json(["api", f"/repos/{r}/issues/{n}"])
        meta = {}
        if isinstance(data, dict):
            meta = {
                "body":   _truncate(data.get("body"), 600),
                "state":  data.get("state"),
                "labels": [l.get("name") for l in (data.get("labels") or [])],
            }
        enriched_comments.append((r, n, t, u, meta))
    act["issue_comments"] = enriched_comments

    # --- Commits: full message + files + stats ---
    enriched_commits = []
    for idx, c in enumerate(act.get("commits", [])):
        r, msg, sha = c
        if idx >= max_commits or not sha:
            enriched_commits.append((r, msg, sha, {}))
            continue
        data = _gh_json(["api", f"/repos/{r}/commits/{sha}"])
        meta = {}
        if isinstance(data, dict):
            full_msg = (data.get("commit") or {}).get("message") or msg
            files = data.get("files") or []
            meta = {
                "full_message": _truncate(full_msg, 800),
                "stats":        data.get("stats") or {},
                "files":        [f.get("filename") for f in files[:10]],
                "n_files":      len(files),
            }
        enriched_commits.append((r, msg, sha, meta))
    act["commits"] = enriched_commits

    # --- Linked issues: pull #N references out of every PR/issue body we
    #     enriched above, scoped to each item's repo, and fetch those issues.
    already_touched: set[tuple[str, int]] = set()
    for kind in ("prs_merged", "prs_opened", "prs_reviewed", "issues_opened", "issue_comments"):
        for item in act.get(kind, []):
            already_touched.add((item[0], item[1]))

    refs_by_repo: dict[str, set[int]] = defaultdict(set)
    for kind in ("prs_merged", "prs_opened", "prs_reviewed",
                  "issues_opened", "issue_comments"):
        for item in act.get(kind, []):
            r = item[0]
            meta = item[4] if len(item) == 5 else {}
            body = meta.get("body") or ""
            title = item[2]
            for n in _extract_issue_refs(body) | _extract_issue_refs(title):
                if (r, n) not in already_touched:
                    refs_by_repo[r].add(n)

    linked: list[dict] = []
    count = 0
    for r, nums in refs_by_repo.items():
        for n in sorted(nums):
            if count >= max_linked_issues:
                break
            data = _gh_json(["api", f"/repos/{r}/issues/{n}"])
            if not isinstance(data, dict):
                continue
            linked.append({
                "repo":    r,
                "number":  n,
                "title":   data.get("title") or "",
                "body":    _truncate(data.get("body"), 800),
                "url":     data.get("html_url") or f"https://github.com/{r}/issues/{n}",
                "state":   data.get("state"),
                "labels":  [l.get("name") for l in (data.get("labels") or [])],
                "is_pull": "pull_request" in data,
            })
            count += 1
        if count >= max_linked_issues:
            break
    act["linked_issues"] = linked

    log(f"gh enrichment done: {len(linked)} linked issues found via cross-references")
    return act


# ---------- Slack: fetch today's own messages ----------

def fetch_today_slack_messages(token: str, max_total: int = 80) -> list[dict]:
    """Use search.messages to pull today's messages authored by the user.

    Returns a list of dicts: {channel_id, channel_name, channel_kind, text, ts, permalink}.
    Returns [] (and logs) on failure rather than raising — Slack context is
    best-effort, not required.
    """
    today_str = _dt.datetime.now(TZ).strftime("%Y-%m-%d")
    query = f"from:@me on:{today_str}"
    headers = {"Authorization": f"Bearer {token}"}

    all_matches: list[dict] = []
    page = 1
    while True:
        params = urllib.parse.urlencode({
            "query":    query,
            "count":    50,
            "page":     page,
            "sort":     "timestamp",
            "sort_dir": "asc",
        })
        url = f"https://slack.com/api/search.messages?{params}"
        status, data = http_json(url, headers, timeout=20)
        if status != 200 or not isinstance(data, dict) or not data.get("ok"):
            log(f"Slack search failed (page {page}): status={status} "
                f"resp={(data if isinstance(data, dict) else str(data))[:300]!r}")
            break
        messages = (data.get("messages") or {})
        batch = messages.get("matches") or []
        all_matches.extend(batch)
        if len(all_matches) >= max_total:
            all_matches = all_matches[:max_total]
            break
        pagination = messages.get("pagination") or {}
        if page >= pagination.get("page_count", page):
            break
        page += 1

    out: list[dict] = []
    for m in all_matches:
        ch = m.get("channel") or {}
        kind = "channel"
        if ch.get("is_im"):
            kind = "DM"
        elif ch.get("is_mpim"):
            kind = "group DM"
        elif ch.get("is_private"):
            kind = "private channel"
        out.append({
            "channel_id":   ch.get("id"),
            "channel_name": ch.get("name") or "(direct message)",
            "channel_kind": kind,
            "text":         m.get("text") or "",
            "ts":           m.get("ts"),
            "permalink":    m.get("permalink"),
        })
    log(f"Slack: fetched {len(out)} messages for {today_str}")
    return out


# ---------- summarisation ----------

def short_repo(full: str) -> str:
    """Show only the repo name (drop owner)."""
    return full.split("/", 1)[-1] if "/" in full else full


def _link(url: str, label: str) -> str:
    """Standard Markdown link — copy-pasteable, also displays acceptably in Slack."""
    return f"[{label}]({url})"


def build_bullets(act: dict) -> list[str]:
    """Mechanical fallback formatter (used when LLM is unavailable).
    Tolerates both 4-tuple and 5-tuple (enriched) entries.
    """
    bullets: list[str] = []

    def _unpack4(item):
        return item[:4]

    for item in act.get("prs_merged", []):
        r, n, t, u = _unpack4(item)
        bullets.append(f"Merged PR: {t} ({_link(u, f'#{n}')})")

    for item in act.get("prs_opened", []):
        r, n, t, u = _unpack4(item)
        bullets.append(f"Created PR: {t} ({_link(u, f'#{n}')})")

    if act.get("commits"):
        commits_by_repo: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for c in act["commits"]:
            repo = c[0]
            msg = c[1]
            commits_by_repo[short_repo(repo)].append((msg, c[2]))
        for repo, commits in commits_by_repo.items():
            n_c = len(commits)
            sample = commits[0][0].splitlines()[0]
            if n_c == 1:
                bullets.append(f"Pushed 1 commit to `{repo}` — \"{sample}\"")
            else:
                bullets.append(f"Pushed {n_c} commits to `{repo}` — e.g. \"{sample}\"")

    for item in act.get("prs_reviewed", []):
        r, n, t, u = _unpack4(item)
        bullets.append(f"Reviewed PR: {t} ({_link(u, f'#{n}')})")

    for item in act.get("issues_opened", []):
        r, n, t, u = _unpack4(item)
        bullets.append(f"Opened issue: {t} ({_link(u, f'#{n}')})")

    for item in act.get("issue_comments", []):
        r, n, t, u = _unpack4(item)
        bullets.append(f"Commented on: {t} ({_link(u, f'#{n}')})")

    return bullets


# ---------- LLM rewrite ----------

def serialize_activity_for_llm(act: dict) -> str:
    """Render raw activity (including gh-enriched bodies) as a Markdown brief."""
    out: list[str] = []

    def section(title: str, items: list[str]):
        if items:
            out.append(f"### {title}")
            out.extend(items)
            out.append("")

    def _pr_block(item) -> list[str]:
        # Tuple may be 4-element (no enrichment) or 5-element with meta dict
        if len(item) == 5:
            r, n, t, u, meta = item
        else:
            r, n, t, u = item
            meta = {}
        lines = [f"- **{t}** ([#{n}]({u})) in `{short_repo(r)}`"]
        if meta.get("merged"):
            lines.append(f"    - status: merged")
        elif meta.get("state"):
            lines.append(f"    - status: {meta['state']}")
        if meta.get("labels"):
            lines.append(f"    - labels: {', '.join(meta['labels'])}")
        stats_bits = []
        if meta.get("additions") or meta.get("deletions"):
            stats_bits.append(f"+{meta.get('additions',0)} / -{meta.get('deletions',0)}")
        if meta.get("changed_files"):
            stats_bits.append(f"{meta['changed_files']} files")
        if stats_bits:
            lines.append(f"    - size: {' · '.join(stats_bits)}")
        if meta.get("body"):
            body_preview = meta["body"].replace("\n", " ")
            lines.append(f"    - description: {body_preview}")
        return lines

    def _issue_block(item) -> list[str]:
        if len(item) == 5:
            r, n, t, u, meta = item
        else:
            r, n, t, u = item
            meta = {}
        lines = [f"- **{t}** ([#{n}]({u})) in `{short_repo(r)}`"]
        if meta.get("state"):
            lines.append(f"    - state: {meta['state']}")
        if meta.get("labels"):
            lines.append(f"    - labels: {', '.join(meta['labels'])}")
        if meta.get("body"):
            lines.append(f"    - description: {meta['body'].replace(chr(10), ' ')}")
        return lines

    if act.get("prs_merged"):
        out.append("### Merged PRs (shipped today)")
        for item in act["prs_merged"]:
            out.extend(_pr_block(item))
        out.append("")

    if act.get("prs_opened"):
        out.append("### Opened PRs (in flight)")
        for item in act["prs_opened"]:
            out.extend(_pr_block(item))
        out.append("")

    if act.get("prs_reviewed"):
        out.append("### Reviewed PRs (reviewed others' work)")
        for item in act["prs_reviewed"]:
            out.extend(_pr_block(item))
        out.append("")

    if act.get("issues_opened"):
        out.append("### Opened issues today")
        for item in act["issues_opened"]:
            out.extend(_issue_block(item))
        out.append("")

    if act.get("issue_comments"):
        out.append("### Commented on threads")
        for item in act["issue_comments"]:
            out.extend(_issue_block(item))
        out.append("")

    # Commits — include full message + files when enriched
    if act.get("commits"):
        commits_by_repo: dict[str, list] = defaultdict(list)
        for c in act["commits"]:
            repo = c[0]
            commits_by_repo[short_repo(repo)].append(c)
        out.append("### Commits pushed today")
        for repo, commits in commits_by_repo.items():
            out.append(f"- `{repo}` ({len(commits)} commits):")
            for c in commits[:12]:
                if len(c) == 4:
                    r, msg, sha, meta = c
                else:
                    r, msg, sha = c
                    meta = {}
                full = (meta.get("full_message") or msg).splitlines()
                first = full[0] if full else msg
                out.append(f"    - {sha}: {first}")
                if meta.get("stats"):
                    s = meta["stats"]
                    out.append(
                        f"        stats: +{s.get('additions',0)} / -{s.get('deletions',0)} lines, "
                        f"{meta.get('n_files', 0)} files"
                    )
                if meta.get("files"):
                    out.append(f"        files: {', '.join(meta['files'][:8])}")
                # secondary lines of commit body
                if len(full) > 1:
                    body_extra = " ".join(full[1:])[:300].strip()
                    if body_extra:
                        out.append(f"        body: {body_extra}")
            if len(commits) > 12:
                out.append(f"    - …and {len(commits)-12} more")
        out.append("")

    # Slack messages I authored today — non-coding work signal
    if act.get("slack_messages"):
        by_ch: dict[str, list[dict]] = defaultdict(list)
        for m in act["slack_messages"]:
            label = f"{m['channel_kind']}: {m['channel_name']}"
            by_ch[label].append(m)
        out.append("### My Slack messages today (decisions, discussions, non-coding work)")
        for label, msgs in by_ch.items():
            out.append(f"- {label} ({len(msgs)} messages):")
            for m in msgs[:10]:
                txt = (m["text"] or "").replace("\n", " ").strip()
                txt = _truncate(txt, 280)
                if txt:
                    out.append(f"    - {txt}")
            if len(msgs) > 10:
                out.append(f"    - …and {len(msgs)-10} more")
        out.append("")

    # Linked issues — extra context about issues today's PRs reference
    if act.get("linked_issues"):
        out.append("### Linked issues (referenced by today's PRs / comments)")
        for it in act["linked_issues"]:
            url = it.get("url") or ""
            num = it.get("number")
            title = it.get("title") or ""
            repo = short_repo(it.get("repo") or "")
            labels = ", ".join(it.get("labels") or [])
            state = it.get("state") or ""
            kind = "PR" if it.get("is_pull") else "issue"
            out.append(
                f"- **{title}** ([#{num}]({url})) — {kind}, state: {state} in `{repo}`"
                + (f" [labels: {labels}]" if labels else "")
            )
            body = it.get("body") or ""
            if body:
                out.append(f"    - description: {body.replace(chr(10), ' ')}")
        out.append("")

    if not out:
        return "(no activity today)"
    return "\n".join(out).rstrip()


LLM_SYSTEM_PROMPT = """You convert today's GitHub and Slack activity into a daily report aimed at a NON-ENGINEERING reader — specifically the CEO. Your job is to translate today's work (technical AND discussion-based) into a clear, business-oriented "what I worked on today" list.

AUDIENCE: A founder / CEO who understands the product but not the code. They care about: what's shipping, what's getting fixed, what's safer or faster, what's still in progress, and what decisions / discussions happened.

ONLY DESCRIBE WORK FROM TODAY:
- Report ONLY on PRs, issues, comments, commits, and Slack messages that show up in the input as today's activity.
- The input may include a "Linked issues" section — those are issues that today's PRs or comments REFERENCE. Use them ONLY for context (to understand WHY today's work was done). Do NOT list a linked issue as its own item unless the user actually touched it today.
- The input may include a "My Slack messages today" section — these capture non-coding work (decisions, design discussions, async reviews, planning, meetings recapped in writing). Combine these with the GitHub signals into a unified picture of today.
- IGNORE Slack noise: pure reactions, one-word replies ("ok", "thanks", "lol"), social chatter ("good morning"), short questions to others, status pings. Only surface Slack content that represents real work or a real decision/discussion the user drove or contributed to.
- Do NOT mention anything from a backlog, roadmap, or "ongoing" item the user did not actually touch today.

OUTPUT RULES (follow exactly):
- Start with the literal line `Today:` then one blank line.
- Then 2 to 5 top-level bullets, each prefixed with `- ` (hyphen + space). DO NOT use `*` for bullets — Slack interprets `*` as bold, not as a list marker.
- Each bullet describes ONE meaningful accomplishment from today, in plain English a non-engineer can understand.
- TRANSLATE technical work into business meaning:
    - Instead of "Merged PR #471: fix(recap-config): strip trailing slash from RECAP_PAGE_BASE_URL"
      → "Fixed a small URL bug so recap page links work correctly again (PR #471)"
    - Instead of "Added RLS policies to ai-news tables"
      → "Tightened access controls on the AI news database to prevent unauthorized data access"
    - Instead of "Refactored waitForBatchCompletion to async poll cycle"
      → "Reworked how we wait for batch jobs to finish so it survives long-running tasks without hanging"
- For SLACK messages, summarise the topic or decision, not the literal text. Drop user mentions like `<@U12345>` and channel refs like `<#C12345>` — describe the conversation naturally.
    - Instead of "wrote 6 messages in #ai-pipeline about the batch timeout"
      → "Discussed and aligned with the team on how to handle long-running AI batch timeouts"
    - Instead of literally quoting messages, paraphrase the takeaway.
- When a piece of TODAY'S work is clearly still in flight (PR opened but not merged today, commit body says "still need to test tomorrow", etc.), tag it inline with the word "ongoing:" — e.g. `- ongoing: reworking the SnapTrade onboarding flow to handle disconnected portfolios more reliably`.
- GROUP related items: a PR + its commits + comments on the same thread are ONE bullet, not three. Use PR bodies (and the Linked issues section for context) to understand what's connected.
- SOURCE REFERENCES: when a bullet is based on GitHub activity, append the reference(s) in plain text at the END of the bullet, like `(PR #471)`, `(Issue #440)`, or `(PR #471, Issue #440)` for multiple. Do NOT use Markdown links or URLs — plain `PR #XXX` / `Issue #XXX` text only. Bullets based purely on Slack conversations get NO reference suffix.
- Use sub-bullets (4-space indent + `- `) only when ONE thread of today's work has multiple noteworthy aspects worth calling out separately to the CEO.
- Be specific about the product area (e.g. "SnapTrade onboarding", "AI news pipeline", "recap pages") when the input makes it clear. Skip code-level terms like RLS, refactor, async, polling, state machine UNLESS you have rephrased them in business terms.
- Aim for ~12–30 words per bullet. Concise but informative.
- Do NOT add greetings, preambles, headers, or trailing commentary. Output only `Today:` plus the bullets.
- Do NOT invent work that isn't in the input. If a commit message is too cryptic to translate confidently, describe it generally ("made small fixes to the X module") rather than guessing details.
"""


def llm_rewrite_anthropic(api_key: str, raw_summary: str) -> str:
    """Call Anthropic Messages API to rewrite raw activity into a polished report."""
    url = "https://api.anthropic.com/v1/messages"
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    body = json.dumps({
        "model": "claude-sonnet-4-6",
        "max_tokens": 1024,
        "system": LLM_SYSTEM_PROMPT,
        "messages": [{
            "role": "user",
            "content": f"Raw GitHub activity for today:\n\n{raw_summary}\n\n"
                       "Produce the daily standup report now."
        }],
    }).encode("utf-8")
    status, data = http_json(url, headers, method="POST", body=body, timeout=60)
    if status != 200 or not isinstance(data, dict):
        raise RuntimeError(f"Anthropic API failed: status={status} resp={data!r}")
    parts = data.get("content", [])
    text = "".join(p.get("text", "") for p in parts if p.get("type") == "text").strip()
    if not text:
        raise RuntimeError(f"Anthropic API returned empty content: {data!r}")
    return text


def llm_rewrite_gemini(api_key: str, raw_summary: str) -> str:
    """Call the Gemini API to rewrite raw activity into a polished report."""
    url = ("https://generativelanguage.googleapis.com/v1beta/models/"
           "gemini-2.5-flash:generateContent")
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    body = json.dumps({
        "systemInstruction": {"parts": [{"text": LLM_SYSTEM_PROMPT}]},
        "contents": [{
            "role": "user",
            "parts": [{"text": f"Raw GitHub activity for today:\n\n{raw_summary}\n\n"
                               "Produce the daily standup report now."}],
        }],
        # thinkingBudget 0: 2.5 models spend maxOutputTokens on thinking otherwise
        "generationConfig": {"maxOutputTokens": 1024,
                             "thinkingConfig": {"thinkingBudget": 0}},
    }).encode("utf-8")
    status, data = http_json(url, headers, method="POST", body=body, timeout=60)
    if status != 200 or not isinstance(data, dict):
        raise RuntimeError(f"Gemini API failed: status={status} resp={data!r}")
    try:
        parts = data["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError):
        parts = []
    text = "".join(p.get("text", "") for p in parts).strip()
    if not text:
        raise RuntimeError(f"Gemini API returned empty content: {data!r}")
    return text


def _which(cmd: str) -> str | None:
    """Look up `cmd` in PATH plus common Homebrew locations launchd may not see."""
    extra = [
        "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
        f"{os.path.expanduser('~')}/.local/bin",
        "/Applications/Codex.app/Contents/Resources",
    ]
    paths = os.environ.get("PATH", "").split(":") + extra
    for d in paths:
        p = os.path.join(d, cmd)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def llm_rewrite_codex(raw_summary: str, codex_path: str | None = None) -> str:
    """Run `codex exec` to rewrite raw activity. Uses the user's local codex auth."""
    codex = codex_path or _which("codex")
    if not codex:
        raise RuntimeError("codex CLI not found on PATH")

    full_prompt = (
        LLM_SYSTEM_PROMPT
        + "\n\nRaw GitHub activity for today:\n\n"
        + raw_summary
        + "\n\nProduce the daily standup report now. "
          "Respond with ONLY the report text — do NOT call any tools, "
          "do NOT read or write any files."
    )

    with tempfile.NamedTemporaryFile("w+", suffix=".txt", delete=False) as f:
        out_path = f.name

    try:
        proc = subprocess.run(
            [codex, "exec",
             "-s", "read-only",
             "--skip-git-repo-check",
             "--ephemeral",
             "--color", "never",
             "-o", out_path,
             full_prompt],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"codex exec failed (rc={proc.returncode}). "
                f"stderr: {proc.stderr[-800:]!r}"
            )

        text = Path(out_path).read_text(encoding="utf-8").strip()
        if not text:
            # Fallback: codex prints to stdout too
            text = proc.stdout.strip()
        if not text:
            raise RuntimeError(
                f"codex exec produced no output. stderr: {proc.stderr[-400:]!r}"
            )
        return text
    finally:
        try:
            os.unlink(out_path)
        except OSError:
            pass


def resolve_backends(cfg: dict) -> list[str]:
    """Normalize config llm_backend (string or list) into a fallback chain."""
    raw = cfg.get("llm_backend")
    if isinstance(raw, str):
        raw = [raw]
    backends = [str(b).strip().lower() for b in (raw or []) if str(b).strip()]
    if backends:
        return backends
    # auto-detect
    if _which("codex"):
        return ["codex"]
    if cfg.get("anthropic_api_key"):
        return ["anthropic"]
    if cfg.get("gemini_api_key"):
        return ["gemini"]
    return ["none"]


def llm_rewrite(cfg: dict, raw_summary: str) -> tuple[str, str]:
    """Try each configured LLM backend in order. Returns (text, backend_name)."""
    last_err: Exception = RuntimeError("no LLM backend configured")
    for backend in resolve_backends(cfg):
        try:
            if backend == "codex":
                return llm_rewrite_codex(raw_summary), "codex"
            if backend == "anthropic":
                key = cfg.get("anthropic_api_key") or ""
                if not key:
                    raise RuntimeError("llm_backend=anthropic but no anthropic_api_key set")
                return llm_rewrite_anthropic(key, raw_summary), "anthropic"
            if backend == "gemini":
                key = cfg.get("gemini_api_key") or ""
                if not key:
                    raise RuntimeError("llm_backend=gemini but no gemini_api_key set")
                return llm_rewrite_gemini(key, raw_summary), "gemini"
            if backend == "none":
                raise RuntimeError("llm_backend=none — caller should fall back to mechanical")
            raise RuntimeError(f"unknown llm_backend: {backend!r}")
        except Exception as e:
            last_err = e
            log(f"LLM backend {backend} failed: {e}")
    raise last_err


# ---------- Slack ----------

def slack_post(webhook_url: str, channel: str, text: str,
               blocks: list | None = None) -> dict:
    payload = {"channel": channel, "text": text}
    if blocks:
        payload["blocks"] = blocks
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    status, data = http_json(webhook_url, headers, method="POST", body=body)
    # Slack webhooks return plain text "ok" on success
    if status != 200 or (isinstance(data, str) and data.strip() != "ok") \
       or (isinstance(data, dict) and not data.get("ok", True)):
        raise RuntimeError(f"Slack post failed: status={status} resp={data!r}")
    return {"status": status, "resp": data}


def _build_ref_url_map(act: dict) -> dict[tuple[str, int], str]:
    """Map ('pr'|'issue', number) -> html URL from today's activity.
    Numbers that resolve to more than one URL (same number in two repos)
    are dropped so we never link to the wrong item.
    """
    urls: dict[tuple[str, int], set[str]] = defaultdict(set)
    for key, kind in (("prs_merged", "pr"), ("prs_opened", "pr"),
                      ("prs_reviewed", "pr"), ("issues_opened", "issue"),
                      ("issue_comments", "issue")):
        for item in act.get(key, []):
            _, n, _, u = item[:4]
            if n and u:
                urls[(kind, int(n))].add(u)
    for li in act.get("linked_issues", []):
        n, u = li.get("number"), li.get("url")
        if n and u:
            urls[("issue", int(n))].add(u)
    return {k: next(iter(v)) for k, v in urls.items() if len(v) == 1}


def linkify_refs(text: str, act: dict) -> str:
    """Wrap plain `PR #123` / `Issue #45` mentions in Slack's <url|label>
    link syntax when the number matches one of today's activity items.
    Unknown numbers are left as plain text.
    """
    ref_urls = _build_ref_url_map(act)
    if not ref_urls:
        return text

    def _sub(m: re.Match) -> str:
        kind = "pr" if m.group(1).lower() == "pr" else "issue"
        n = int(m.group(2))
        # Fall back to the other kind: the LLM may call a PR an issue
        # (and issue_comments can sit on PRs), but the number still
        # identifies exactly one of today's items.
        other = "issue" if kind == "pr" else "pr"
        url = ref_urls.get((kind, n)) or ref_urls.get((other, n))
        return f"<{url}|{m.group(0)}>" if url else m.group(0)

    return re.sub(r"\b(PR|Issue)\s+#(\d+)\b", _sub, text, flags=re.IGNORECASE)


# ---------- main ----------

def main() -> int:
    test_mode = "--test" in sys.argv
    dry_run = "--dry-run" in sys.argv
    no_llm = "--no-llm" in sys.argv
    cli_no_github = "--no-github" in sys.argv
    cli_no_slack = "--no-slack" in sys.argv

    cfg = load_config()
    gh_token = cfg["github_token"]
    gh_user = cfg["github_user"]
    gh_orgs = _normalize_orgs(cfg.get("github_org"))
    sl_webhook = cfg["slack_webhook_url"]
    sl_dest = cfg["slack_channel"]
    backends = resolve_backends(cfg)

    # Resolve enabled sources: config.sources (default both) minus CLI overrides
    configured_sources = cfg.get("sources")
    if configured_sources is None:
        enabled_sources = {"github", "slack"}
    else:
        enabled_sources = {str(s).strip().lower() for s in configured_sources}
    if cli_no_github:
        enabled_sources.discard("github")
    if cli_no_slack:
        enabled_sources.discard("slack")
    if not enabled_sources:
        log("no sources enabled — nothing to report. exiting.")
        return 1
    log(f"enabled sources: {sorted(enabled_sources)}")

    # Empty activity skeleton (each branch below may populate it)
    act: dict = {
        "prs_merged": [], "prs_opened": [], "prs_reviewed": [],
        "issues_opened": [], "issue_comments": [], "commits": [],
        "repos_touched": set(), "linked_issues": [], "slack_messages": [],
    }

    try:
        if "github" in enabled_sources:
            if gh_orgs:
                log(f"fetching GitHub activity for {gh_user} (orgs: {gh_orgs})")
            else:
                log(f"fetching GitHub activity for {gh_user} (all repos — no org filter)")
            act = fetch_today_activity(gh_token, gh_user, gh_orgs)
            # Enrich with PR/issue bodies, commit details, linked issues
            if _which("gh"):
                try:
                    act = enrich_with_gh(act)
                except Exception as e:
                    log(f"gh enrichment failed (continuing without): {e}")
                    act.setdefault("linked_issues", [])
            else:
                log("gh CLI not available — skipping enrichment")
                act.setdefault("linked_issues", [])
            act.setdefault("slack_messages", [])
        else:
            log("GitHub source disabled — skipping")

        if "slack" in enabled_sources:
            slack_user_token = cfg.get("slack_user_token") or ""
            if slack_user_token and slack_user_token.startswith("xoxp-"):
                try:
                    act["slack_messages"] = fetch_today_slack_messages(slack_user_token)
                except Exception as e:
                    log(f"Slack message fetch failed (continuing without): {e}")
                    act["slack_messages"] = []
            else:
                log("Slack source enabled but no valid slack_user_token in config — skipping")
                act["slack_messages"] = []
        else:
            log("Slack source disabled — skipping")
            act["slack_messages"] = []
    except Exception as e:
        log(f"source fetch error: {e}")
        msg = f":warning: Daily report — source fetch failed: {e}"
        if dry_run:
            print("\n--- DRY RUN: would have posted ---")
            print(msg)
            print("--- END DRY RUN ---\n")
            return 1
        slack_post(sl_webhook, sl_dest, msg)
        return 1

    # Always serialize the activity so we can record exactly what the final
    # output is derived from, regardless of which formatter we end up using.
    raw_summary = serialize_activity_for_llm(act)
    log_summary_counts(act)
    log_block("SOURCES (raw activity used for today's report)", raw_summary)

    use_llm = backends != ["none"] and not no_llm
    backend_used = "mechanical"
    text: str

    if use_llm:
        log(f"sending {len(raw_summary)} chars of sources -> LLM backends={backends}")
        try:
            text, backend_used = llm_rewrite(cfg, raw_summary)
            # Strip stray code fences a model might add
            if text.startswith("```"):
                text = "\n".join(line for line in text.splitlines()
                                  if not line.strip().startswith("```")).strip()
            # Force hyphen bullets — Slack treats `*` as bold, not as a list.
            text = re.sub(r"(?m)^(\s*)\* ", r"\1- ", text)
            # Turn `PR #123` / `Issue #45` mentions into Slack links.
            text = linkify_refs(text, act)
        except Exception as e:
            log(f"all LLM backends {backends} failed, falling back to mechanical: {e}")
            use_llm = False

    if not use_llm:
        bullets = build_bullets(act)
        if not bullets:
            text = "Today:\n\n- No GitHub activity today."
        else:
            text = "Today:\n\n" + "\n".join(f"- {b}" for b in bullets)

    # Record the final post text we're about to send.
    log_block("FINAL POST TEXT", text)

    if test_mode:
        text = "[TEST]\n" + text

    if dry_run:
        print("\n--- DRY RUN: would have posted to Slack ---")
        print(f"channel: {sl_dest}")
        print(f"webhook: {sl_webhook[:50]}...")
        print(f"llm-backend: {backend_used}")
        print()
        print(text)
        print("--- END DRY RUN ---\n")
        log("dry-run complete; nothing posted")
        return 0

    log(f"posting to Slack channel {sl_dest} (backend={backend_used})")
    resp = slack_post(sl_webhook, sl_dest, text)
    log(f"posted: {resp}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
