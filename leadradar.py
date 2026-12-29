#!/usr/bin/env python3
"""leadradar — local job-lead radar with scoring, CRM status, and pitch drafts.

Zero dependencies: Python stdlib + SQLite. Fetches public remote-job feeds
(Remote OK, Remotive, We Work Remotely), scores each lead against your skill
profile, tracks application status, generates tailored pitches with Drox (or
a deterministic template fallback), and renders a static HTML dashboard.
"""

from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

VERSION = "1.0.0"
DEFAULT_CONFIG_PATH = "~/.config/leadradar/leadradar.json"
VALID_STATUSES = ("new", "saved", "applied", "rejected", "ignored")

DEFAULTS: dict = {
    "db": "~/.local/share/leadradar/leadradar.db",
    "report": "~/.local/share/leadradar/report.html",
    "drox_url": "http://127.0.0.1:8787",
    "drox_model": "flint",
    "drox_timeout_seconds": 120,
    "timeout_seconds": 15,
    "fetch_limit": 100,
    "user_agent": "leadradar/1.0 (+https://github.com/Autshow/leadradar)",
    "sources": {
        "remoteok": True,
        "remotive": True,
        "weworkremotely": True,
    },
    "profile": {
        "name": "Autshow",
        "headline": "Backend & automation engineer — Python, AI gateways, n8n",
        "portfolio": "https://github.com/Autshow",
        "skills": [
            "Python", "FastAPI", "SQLite", "REST APIs", "LLM", "AI", "OpenAI",
            "n8n", "automation", "workflow", "backend", "scraping", "Git",
            "Linux", "Docker", "JavaScript", "Node.js", "cloud", "CI/CD",
            "data pipeline", "integrations", "Zapier",
        ],
        "weights": {
            "python": 5, "n8n": 6, "automation": 5, "llm": 5, "ai": 3,
            "backend": 5, "api": 3, "sqlite": 4, "docker": 3, "fastapi": 5,
            "scraping": 4, "workflow": 5, "openai": 4, "chatbot": 4,
            "agent": 4, "integrations": 4, "zapier": 3, "make.com": 2,
        },
        "exclude": [
            "unpaid", "commission only", "equity only", "intern",
            "sales engineer", "account executive", "sales representative",
        ],
        "title_boost": {
            "engineer": 6, "developer": 6, "automation": 8, "ai": 6,
            "backend": 6, "python": 8, "integrations": 5, "platform": 4,
            "software": 4,
        },
        "location_allow": ["anywhere", "worldwide", "remote", "emea", "europe", "asia", "utc"],
        "location_block": ["us only", "usa only", "us-only", "united states only", "canada only", "onsite"],
    },
}


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def expand(path: str) -> str:
    return os.path.expanduser(path)


def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], val)
        else:
            out[key] = val
    return out


def load_config(path: str | None = None) -> dict:
    path = path or os.environ.get("LEADRADAR_CONFIG") or DEFAULT_CONFIG_PATH
    p = Path(expand(path))
    cfg = json.loads(json.dumps(DEFAULTS))
    if p.exists():
        try:
            user = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SystemExit(f"leadradar: bad config {p}: {exc}")
        if not isinstance(user, dict):
            raise SystemExit(f"leadradar: config {p} must be a JSON object")
        cfg = deep_merge(cfg, user)
    cfg["db"] = expand(cfg["db"])
    cfg["report"] = expand(cfg["report"])
    return cfg


def write_default_config(path: str) -> Path:
    p = Path(expand(path))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(DEFAULTS, indent=2) + "\n", encoding="utf-8")
    return p


# --------------------------------------------------------------------------
# Text / scoring
# --------------------------------------------------------------------------

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
SCRIPT_RE = re.compile(r"(?is)<(script|style)[^>]*>.*?</\1>")
BREAK_RE = re.compile(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h[1-6]>")


def strip_html(value: str | None) -> str:
    if not value:
        return ""
    text = SCRIPT_RE.sub(" ", value)
    text = BREAK_RE.sub("\n", text)
    text = TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = [WS_RE.sub(" ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def make_uid(source: str, external_id: str | None, url: str | None) -> str:
    key = f"{source}|{external_id or url or ''}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def score_lead(lead: dict, profile: dict) -> tuple[int, list[str], list[str]]:
    """Return (0-100 score, matched terms, exclusion reasons)."""
    title = (lead.get("title") or "").lower()
    tags = (lead.get("tags") or "").lower()
    location = (lead.get("location") or "").lower()
    desc = (lead.get("description") or "").lower()[:6000]
    head = f"{title} {tags} {desc[:1500]}"

    reasons: list[str] = []
    for bad in profile.get("exclude", []):
        if bad and bad.lower() in head:
            reasons.append(f"excluded: {bad}")

    weights: dict[str, float] = {}
    for term, weight in (profile.get("weights") or {}).items():
        weights[str(term).lower()] = float(weight)

    points = 0.0
    matched: list[str] = []

    for term, weight in weights.items():
        if term in title:
            points += weight * 2.0
            matched.append(term)
        elif term in tags:
            points += weight * 1.4
            matched.append(term)
        elif term in desc:
            points += weight * 0.8
            matched.append(term)

    for term in profile.get("skills", []):
        t = str(term).lower()
        if not t or t in weights or t in matched:
            continue
        if t in title:
            points += 1.5
            matched.append(t)
        elif t in tags:
            points += 1.0
            matched.append(t)
        elif t in desc:
            points += 0.5
            matched.append(t)

    for term, bonus in (profile.get("title_boost") or {}).items():
        if term and str(term).lower() in title:
            points += float(bonus)

    if location:
        for allow in profile.get("location_allow", []):
            if allow and str(allow).lower() in location:
                points += 3.0
                matched.append(f"location:{allow}")
                break
        for block in profile.get("location_block", []):
            if block and str(block).lower() in location:
                points -= 6.0
                break

    score = max(0, min(100, round(points)))
    deduped: list[str] = []
    for item in matched:
        if item not in deduped:
            deduped.append(item)
    return score, deduped[:10], reasons


# --------------------------------------------------------------------------
# Source parsers
# --------------------------------------------------------------------------

def parse_remoteok(payload) -> list[dict]:
    data = json.loads(payload) if isinstance(payload, (str, bytes)) else payload
    leads: list[dict] = []
    if not isinstance(data, list):
        return leads
    for raw in data[1:]:
        if not isinstance(raw, dict) or not raw.get("position") or not raw.get("id"):
            continue
        url = raw.get("apply_url") or raw.get("url") or f"https://remoteok.com/remote-jobs/{raw.get('slug', '')}"
        tags = raw.get("tags") or []
        leads.append({
            "source": "remoteok",
            "external_id": str(raw.get("id")),
            "uid": make_uid("remoteok", str(raw.get("id")), None),
            "title": strip_html(str(raw.get("position"))).strip(),
            "company": strip_html(str(raw.get("company") or "")),
            "url": str(url),
            "location": str(raw.get("location") or "Remote"),
            "tags": ", ".join(str(t) for t in tags) if isinstance(tags, list) else str(tags),
            "category": "",
            "salary": _salary(raw.get("salary_min"), raw.get("salary_max")),
            "published_at": str(raw.get("date") or ""),
            "description": strip_html(str(raw.get("description") or ""))[:12000],
        })
    return leads


def parse_remotive(payload) -> list[dict]:
    data = json.loads(payload) if isinstance(payload, (str, bytes)) else payload
    jobs = data.get("jobs", []) if isinstance(data, dict) else []
    leads: list[dict] = []
    for raw in jobs:
        if not isinstance(raw, dict) or not raw.get("title"):
            continue
        ext = str(raw.get("id") or raw.get("url") or "")
        tags = raw.get("tags") or []
        leads.append({
            "source": "remotive",
            "external_id": ext,
            "uid": make_uid("remotive", ext, raw.get("url")),
            "title": strip_html(str(raw.get("title"))).strip(),
            "company": strip_html(str(raw.get("company_name") or "")),
            "url": str(raw.get("url") or ""),
            "location": str(raw.get("candidate_required_location") or "Remote"),
            "tags": ", ".join(str(t) for t in tags) if isinstance(tags, list) else str(tags),
            "category": str(raw.get("category") or ""),
            "salary": str(raw.get("salary") or ""),
            "published_at": str(raw.get("publication_date") or ""),
            "description": strip_html(str(raw.get("description") or ""))[:12000],
        })
    return leads


def _rfc822_to_iso(value: str | None) -> str:
    if not value:
        return ""
    try:
        parsed = email.utils.parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).isoformat()
    except (TypeError, ValueError):
        return value


def parse_wwr(payload) -> list[dict]:
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return []
    leads: list[dict] = []

    def text(parent, tag: str) -> str:
        node = parent.find(tag)
        return (node.text or "").strip() if node is not None and node.text else ""

    for item in root.findall(".//item"):
        raw_title = text(item, "title")
        if not raw_title:
            continue
        company = ""
        title = raw_title
        if ":" in raw_title:
            company, title = raw_title.split(":", 1)
            company, title = company.strip(), title.strip()
        link = text(item, "link") or text(item, "guid")
        ext = text(item, "guid") or link
        leads.append({
            "source": "weworkremotely",
            "external_id": ext,
            "uid": make_uid("weworkremotely", ext, link),
            "title": title,
            "company": company,
            "url": link,
            "location": text(item, "region") or "Remote",
            "tags": text(item, "skills") or text(item, "category"),
            "category": text(item, "category"),
            "salary": "",
            "published_at": _rfc822_to_iso(text(item, "pubDate")),
            "description": strip_html(text(item, "description"))[:12000],
        })
    return leads


def _salary(low, high) -> str:
    try:
        lo, hi = int(float(low or 0)), int(float(high or 0))
    except (TypeError, ValueError):
        return ""
    if lo <= 0 and hi <= 0:
        return ""
    if lo > 0 and hi > 0:
        return f"${lo:,} - ${hi:,}"
    return f"${max(lo, hi):,}"


SOURCES = [
    ("remoteok", "https://remoteok.com/api", "json", parse_remoteok),
    ("remotive", "https://remotive.com/api/remote-jobs?limit=100", "json", parse_remotive),
    ("weworkremotely", "https://weworkremotely.com/remote-jobs.rss", "xml", parse_wwr),
]


def fetch_url(url: str, cfg: dict) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": cfg.get("user_agent", "leadradar/1.0"),
        "Accept": "application/json, application/rss+xml, application/xml, */*",
    })
    with urllib.request.urlopen(req, timeout=cfg.get("timeout_seconds", 15)) as resp:
        return resp.read()


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    external_id TEXT,
    title TEXT NOT NULL,
    company TEXT,
    url TEXT,
    location TEXT,
    tags TEXT,
    category TEXT,
    salary TEXT,
    published_at TEXT,
    description TEXT,
    fetched_at TEXT NOT NULL,
    score INTEGER NOT NULL DEFAULT 0,
    matched TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'new',
    notes TEXT NOT NULL DEFAULT '',
    pitch TEXT NOT NULL DEFAULT '',
    pitched_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_leads_score ON leads(score DESC);
CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);
"""


def connect(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def upsert_lead(conn: sqlite3.Connection, lead: dict, score: int, matched: list[str]) -> tuple[str, int]:
    existing = conn.execute("SELECT id FROM leads WHERE uid = ?", (lead["uid"],)).fetchone()
    matched_json = json.dumps(matched)
    if existing:
        conn.execute(
            """UPDATE leads SET source=?, external_id=?, title=?, company=?, url=?, location=?,
               tags=?, category=?, salary=?, published_at=?, description=?, fetched_at=?,
               score=?, matched=? WHERE id=?""",
            (lead["source"], lead.get("external_id"), lead["title"], lead.get("company"),
             lead.get("url"), lead.get("location"), lead.get("tags"), lead.get("category"),
             lead.get("salary"), lead.get("published_at"), lead.get("description"),
             now_iso(), score, matched_json, existing["id"]),
        )
        conn.commit()
        return "updated", int(existing["id"])
    cur = conn.execute(
        """INSERT INTO leads (uid, source, external_id, title, company, url, location, tags,
           category, salary, published_at, description, fetched_at, score, matched)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (lead["uid"], lead["source"], lead.get("external_id"), lead["title"], lead.get("company"),
         lead.get("url"), lead.get("location"), lead.get("tags"), lead.get("category"),
         lead.get("salary"), lead.get("published_at"), lead.get("description"), now_iso(),
         score, matched_json),
    )
    conn.commit()
    return "new", int(cur.lastrowid)


def fetch_all(cfg: dict, conn: sqlite3.Connection, only_source: str | None = None,
              limit: int | None = None) -> dict:
    profile = cfg.get("profile", {})
    limit = limit if limit is not None else int(cfg.get("fetch_limit", 100))
    summary: dict = {"sources": {}, "leads": []}
    enabled = cfg.get("sources", {})
    for name, url, fmt, parser in SOURCES:
        if only_source and name != only_source:
            continue
        if not only_source and not enabled.get(name, True):
            continue
        started = time.time()
        info = {"ok": False, "fetched": 0, "new": 0, "updated": 0, "excluded": 0, "error": ""}
        try:
            raw = fetch_url(url, cfg)
            parsed = parser(raw)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError,
                json.JSONDecodeError, ValueError, ET.ParseError) as exc:
            info["error"] = f"{type(exc).__name__}: {exc}"
            info["seconds"] = round(time.time() - started, 2)
            summary["sources"][name] = info
            continue
        parsed = parsed[:limit]
        info["fetched"] = len(parsed)
        for lead in parsed:
            score, matched, reasons = score_lead(lead, profile)
            if reasons:
                info["excluded"] += 1
                continue
            state, lead_id = upsert_lead(conn, lead, score, matched)
            info[state] += 1
            lead["id"] = lead_id
            lead["score"] = score
            lead["matched"] = matched
            summary["leads"].append(lead)
        info["ok"] = True
        info["seconds"] = round(time.time() - started, 2)
        summary["sources"][name] = info
    return summary


# --------------------------------------------------------------------------
# Queries / commands
# --------------------------------------------------------------------------

def get_lead(conn: sqlite3.Connection, ident: str) -> sqlite3.Row | None:
    ident = str(ident)
    if ident.isdigit():
        row = conn.execute("SELECT * FROM leads WHERE id = ?", (int(ident),)).fetchone()
        if row:
            return row
    return conn.execute(
        "SELECT * FROM leads WHERE uid LIKE ? ORDER BY id LIMIT 1", (ident + "%",)
    ).fetchone()


def list_leads(conn: sqlite3.Connection, min_score: int = 0, status: str | None = None,
               source: str | None = None, limit: int = 20) -> list[sqlite3.Row]:
    clauses = ["score >= ?"]
    params: list = [min_score]
    if status:
        clauses.append("status = ?")
        params.append(status)
    if source:
        clauses.append("source = ?")
        params.append(source)
    sql = (
        "SELECT * FROM leads WHERE " + " AND ".join(clauses)
        + " ORDER BY score DESC, published_at DESC, id DESC LIMIT ?"
    )
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def set_status(conn: sqlite3.Connection, lead_id: int, status: str, note: str | None = None) -> None:
    if status not in VALID_STATUSES:
        raise ValueError(f"unknown status {status!r}; choose from {', '.join(VALID_STATUSES)}")
    if note is not None:
        conn.execute("UPDATE leads SET status = ?, notes = ? WHERE id = ?", (status, note, lead_id))
    else:
        conn.execute("UPDATE leads SET status = ? WHERE id = ?", (status, lead_id))
    conn.commit()


def stats(conn: sqlite3.Connection) -> dict:
    total = conn.execute("SELECT COUNT(*) AS n FROM leads").fetchone()["n"]
    by_status = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) AS n FROM leads GROUP BY status")}
    by_source = {r["source"]: r["n"] for r in conn.execute(
        "SELECT source, COUNT(*) AS n FROM leads GROUP BY source")}
    row = conn.execute("SELECT AVG(score) AS avg_score, MAX(score) AS max_score FROM leads").fetchone()
    strong = conn.execute("SELECT COUNT(*) AS n FROM leads WHERE score >= 30").fetchone()["n"]
    return {
        "total": total,
        "by_status": by_status,
        "by_source": by_source,
        "strong": strong,
        "avg_score": round(row["avg_score"] or 0, 1),
        "max_score": row["max_score"] or 0,
    }


# --------------------------------------------------------------------------
# Pitch drafting
# --------------------------------------------------------------------------

def template_pitch(profile: dict, lead: dict) -> str:
    matched = lead.get("matched") or []
    if isinstance(matched, str):
        try:
            matched = json.loads(matched)
        except json.JSONDecodeError:
            matched = []
    skills = [m for m in matched if not str(m).startswith("location:")][:4]
    skills_line = ", ".join(skills) if skills else "Python, automation, and AI integrations"
    company = lead.get("company") or "your team"
    title = lead.get("title") or "this role"
    portfolio = profile.get("portfolio") or ""
    return (
        f"Hi {company} team,\n\n"
        f"I saw your {title} role and it lines up with the work I do — {skills_line}. "
        "Recently I've built an OpenAI-compatible LLM gateway with failover and cost tracking, "
        "a dependency-free evaluation harness for comparing model routes, and full-text search "
        f"over my own chat archive — all small Python services with tests and docs ({portfolio}). "
        "I also build n8n automation workflows for clients.\n\n"
        f"I'd like to hear what a strong first month looks like for this {title} role. "
        "Is there a specific problem you'd want solved first?\n\n"
        f"Best,\n{profile.get('name', 'Autshow')}\n{portfolio}"
    )


def llm_pitch(cfg: dict, profile: dict, lead: dict) -> str:
    matched = lead.get("matched") or []
    if isinstance(matched, str):
        try:
            matched = json.loads(matched)
        except json.JSONDecodeError:
            matched = []
    prompt = (
        "Write a short freelance proposal for this job posting. "
        "Tone: direct, specific, no fluff, no invented experience. 90-140 words. "
        "Use only these facts about the candidate: "
        f"{profile.get('headline', '')}. Recent projects: an OpenAI-compatible LLM gateway "
        "(drox) with failover and cost ledger; a dependency-free LLM eval harness (evalbench); "
        "a full-text archive search tool over chat history (recall); n8n automation workflows. "
        f"Portfolio: {profile.get('portfolio', '')}. "
        f"Matched skills: {', '.join(str(m) for m in matched[:8])}.\n\n"
        f"Job: {lead.get('title', '')} at {lead.get('company') or 'unknown'} "
        f"({lead.get('location') or 'remote'}).\n"
        f"Tags: {lead.get('tags') or ''}\n"
        f"Description: {(lead.get('description') or '')[:2500]}"
    )
    body = {
        "model": cfg.get("drox_model", "flint"),
        "stream": False,
        "messages": [
            {"role": "system", "content": "You write short, honest freelance proposals."},
            {"role": "user", "content": prompt},
        ],
    }
    req = urllib.request.Request(
        cfg.get("drox_url", "http://127.0.0.1:8787").rstrip("/") + "/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    api_key = os.environ.get("DROX_API_KEY", "")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    with urllib.request.urlopen(req, timeout=cfg.get("drox_timeout_seconds", 120)) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = (data["choices"][0]["message"].get("content") or "").strip()
    if not content:
        raise ValueError("empty completion")
    return content


def draft_pitch(cfg: dict, conn: sqlite3.Connection, lead: sqlite3.Row,
                use_llm: bool = True) -> tuple[str, bool, str]:
    profile = cfg.get("profile", {})
    lead_dict = dict(lead)
    used_llm = False
    error = ""
    text = ""
    if use_llm:
        try:
            text = llm_pitch(cfg, profile, lead_dict)
            used_llm = True
        except Exception as exc:  # fall back to deterministic template
            error = f"{type(exc).__name__}: {exc}"
    if not text:
        text = template_pitch(profile, lead_dict)
    conn.execute("UPDATE leads SET pitch = ?, pitched_at = ? WHERE id = ?",
                 (text, now_iso(), lead["id"]))
    conn.commit()
    return text, used_llm, error


# --------------------------------------------------------------------------
# Report HTML
# --------------------------------------------------------------------------

def esc(value) -> str:
    return html.escape(str(value or ""), quote=True)


def safe_url(url: str | None) -> str:
    url = (url or "").strip()
    if url.startswith("http://") or url.startswith("https://"):
        return html.escape(url, quote=True)
    return "#"


def render_report_html(leads: list[sqlite3.Row], summary: dict, generated_at: str | None = None) -> str:
    generated_at = generated_at or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    rows = []
    for lead in leads:
        try:
            matched = json.loads(lead["matched"] or "[]")
        except json.JSONDecodeError:
            matched = []
        chips = "".join(f'<span class="chip">{esc(m)}</span>' for m in matched[:6])
        status = lead["status"]
        rows.append(f"""
        <article class="lead" data-status="{esc(status)}" data-text="{esc((lead['title'] or '') + ' ' + (lead['company'] or '') + ' ' + (lead['tags'] or ''))}">
          <div class="score">{int(lead['score'])}</div>
          <div class="body">
            <div class="topline">
              <span class="status s-{esc(status)}">{esc(status)}</span>
              <span class="source">{esc(lead['source'])}</span>
              <span class="when">{esc(lead['published_at'][:10] if lead['published_at'] else '')}</span>
            </div>
            <h2><a href="{safe_url(lead['url'])}" target="_blank" rel="noopener">{esc(lead['title'])}</a></h2>
            <div class="meta">{esc(lead['company'] or 'Unknown company')} &middot; {esc(lead['location'] or 'Remote')}{(' &middot; ' + esc(lead['salary'])) if lead['salary'] else ''}</div>
            <div class="chips">{chips}</div>
            <details><summary>Description</summary><pre>{esc((lead['description'] or '')[:3000])}</pre></details>
            {('<details><summary>Pitch</summary><pre>' + esc(lead['pitch']) + '</pre></details>') if lead['pitch'] else ''}
            {('<div class="notes">Note: ' + esc(lead['notes']) + '</div>') if lead['notes'] else ''}
          </div>
          <div class="id">#{int(lead['id'])}</div>
        </article>""")

    status_opts = "".join(
        f'<option value="{esc(s)}">{esc(s)}</option>' for s in VALID_STATUSES
    )
    by_status = summary.get("by_status", {})
    stat_cards = [
        ("Total leads", summary.get("total", len(leads))),
        ("Strong (30+)", summary.get("strong", 0)),
        ("New", by_status.get("new", 0)),
        ("Saved", by_status.get("saved", 0)),
        ("Applied", by_status.get("applied", 0)),
    ]
    cards_html = "".join(
        f'<div class="card"><div class="num">{esc(v)}</div><div class="lbl">{esc(k)}</div></div>'
        for k, v in stat_cards
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lead Radar — {esc(generated_at)}</title>
<style>
  :root {{ color-scheme: dark; --bg:#0e1116; --panel:#161b22; --line:#2b313b; --text:#e6edf3; --dim:#8b949e; --accent:#58a6ff; --good:#3fb950; --warn:#d29922; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--text); font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }}
  header {{ padding:22px 24px 10px; max-width:1100px; margin:0 auto; }}
  h1 {{ margin:0 0 4px; font-size:24px; }}
  .sub {{ color:var(--dim); font-size:13px; }}
  .cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(120px,1fr)); gap:10px; margin:16px 0; }}
  .card {{ background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:12px; }}
  .card .num {{ font-size:22px; font-weight:700; }}
  .card .lbl {{ color:var(--dim); font-size:12px; }}
  .filters {{ display:flex; flex-wrap:wrap; gap:8px; margin:12px 0 16px; align-items:center; }}
  input, select {{ background:var(--panel); color:var(--text); border:1px solid var(--line); border-radius:6px; padding:8px 10px; font:inherit; }}
  input {{ flex:1; min-width:180px; }}
  main {{ max-width:1100px; margin:0 auto; padding:0 24px 40px; }}
  .lead {{ display:grid; grid-template-columns:52px 1fr 44px; gap:12px; background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:14px; margin:10px 0; }}
  .score {{ font-size:22px; font-weight:700; color:var(--accent); text-align:center; }}
  h2 {{ margin:2px 0 4px; font-size:17px; }}
  h2 a {{ color:var(--text); text-decoration:none; }}
  h2 a:hover {{ color:var(--accent); }}
  .meta, .when, .source {{ color:var(--dim); font-size:13px; }}
  .topline {{ display:flex; gap:10px; align-items:center; flex-wrap:wrap; }}
  .status {{ font-size:11px; text-transform:uppercase; letter-spacing:.04em; padding:1px 7px; border-radius:10px; border:1px solid var(--line); }}
  .s-new {{ color:var(--accent); border-color:#1f6feb; }}
  .s-saved {{ color:var(--good); border-color:#238636; }}
  .s-applied {{ color:var(--warn); border-color:#9e6a03; }}
  .s-rejected, .s-ignored {{ color:var(--dim); }}
  .chips {{ margin:8px 0 4px; }}
  .chip {{ display:inline-block; font-size:12px; background:#21262d; border:1px solid var(--line); border-radius:10px; padding:1px 8px; margin:2px 4px 2px 0; }}
  details {{ margin-top:6px; }}
  summary {{ cursor:pointer; color:var(--dim); font-size:13px; }}
  pre {{ white-space:pre-wrap; word-wrap:break-word; font:13px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace; color:#c9d1d9; background:#0d1117; padding:10px; border-radius:6px; max-height:300px; overflow:auto; }}
  .notes {{ margin-top:6px; font-size:13px; color:var(--warn); }}
  .id {{ color:var(--dim); font-size:12px; text-align:right; }}
  footer {{ max-width:1100px; margin:0 auto; padding:0 24px 30px; color:var(--dim); font-size:12px; }}
  footer a {{ color:var(--accent); }}
  .empty {{ color:var(--dim); padding:24px 0; }}
</style>
</head>
<body>
<header>
  <h1>Lead Radar</h1>
  <div class="sub">Generated {esc(generated_at)} &middot; scored against your profile</div>
  <div class="cards">{cards_html}</div>
  <div class="filters">
    <input id="q" type="search" placeholder="Filter by title, company, tag…">
    <select id="st"><option value="">All statuses</option>{status_opts}</select>
  </div>
</header>
<main id="list">
{''.join(rows) if rows else '<div class="empty">No leads yet. Run <code>leadradar fetch</code>.</div>'}
</main>
<footer>
  Sources: <a href="https://remoteok.com" target="_blank" rel="noopener">Remote OK</a>,
  <a href="https://remotive.com" target="_blank" rel="noopener">Remotive</a>,
  <a href="https://weworkremotely.com" target="_blank" rel="noopener">We Work Remotely</a>.
  Job links point to the original postings.
</footer>
<script>
(function() {{
  var q = document.getElementById('q'), st = document.getElementById('st');
  var items = Array.prototype.slice.call(document.querySelectorAll('.lead'));
  function apply() {{
    var term = (q.value || '').toLowerCase(), status = st.value;
    items.forEach(function(el) {{
      var okText = !term || (el.dataset.text || '').toLowerCase().indexOf(term) !== -1;
      var okStatus = !status || el.dataset.status === status;
      el.style.display = (okText && okStatus) ? '' : 'none';
    }});
  }}
  q.addEventListener('input', apply);
  st.addEventListener('change', apply);
}})();
</script>
</body>
</html>"""


def write_report(cfg: dict, conn: sqlite3.Connection, out: str | None = None,
                 limit: int = 200, open_browser: bool = False) -> Path:
    leads = list_leads(conn, min_score=0, limit=limit)
    out_path = Path(expand(out or cfg["report"]))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_report_html(leads, stats(conn)), encoding="utf-8")
    if open_browser:
        import webbrowser
        webbrowser.open(out_path.resolve().as_uri())
    return out_path


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def fmt_row(row: sqlite3.Row, width: int = 62) -> str:
    title = row["title"] or ""
    if len(title) > width:
        title = title[: width - 1] + "…"
    company = row["company"] or "?"
    if len(company) > 22:
        company = company[:21] + "…"
    return f"{row['id']:>4}  {row['score']:>3}  {row['status']:<8} {row['source']:<14} {title}  @ {company}"


def print_lead(row: sqlite3.Row, full: bool = False) -> None:
    try:
        matched = json.loads(row["matched"] or "[]")
    except json.JSONDecodeError:
        matched = []
    print(f"#{row['id']}  score {row['score']}  [{row['status']}]  {row['source']}")
    print(f"{row['title']} — {row['company'] or 'Unknown company'}")
    print(f"Location: {row['location'] or 'Remote'}" + (f"  |  Salary: {row['salary']}" if row["salary"] else ""))
    print(f"URL: {row['url']}")
    print(f"Published: {row['published_at'] or '?'}  |  Fetched: {row['fetched_at']}")
    if row["tags"]:
        print(f"Tags: {row['tags']}")
    if matched:
        print(f"Matched: {', '.join(str(m) for m in matched)}")
    if row["notes"]:
        print(f"Notes: {row['notes']}")
    desc = row["description"] or ""
    limit = len(desc) if full else 1200
    if desc:
        print("\n" + desc[:limit] + ("…" if len(desc) > limit else ""))
    if row["pitch"]:
        print("\n--- Pitch ---\n" + row["pitch"])


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="leadradar",
        description="Local job-lead radar: fetch public remote-job feeds, score against your skills, track status, draft pitches.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    p.add_argument("--config", default=os.environ.get("LEADRADAR_CONFIG", DEFAULT_CONFIG_PATH),
                   help=f"config file (default {DEFAULT_CONFIG_PATH})")
    p.add_argument("--db", default=None, help="override ledger path")
    sub = p.add_subparsers(dest="cmd", required=True)

    init = sub.add_parser("init", help="write default config and create the database")
    init.add_argument("--force", action="store_true", help="overwrite existing config")

    fetch = sub.add_parser("fetch", help="fetch leads from enabled sources")
    fetch.add_argument("--source", choices=[s[0] for s in SOURCES], help="only this source")
    fetch.add_argument("--limit", type=int, help="max leads per source")
    fetch.add_argument("--json", action="store_true")

    ls = sub.add_parser("list", help="list leads")
    ls.add_argument("--min-score", type=int, default=15)
    ls.add_argument("--status", choices=VALID_STATUSES)
    ls.add_argument("--source", choices=[s[0] for s in SOURCES])
    ls.add_argument("--limit", type=int, default=20)
    ls.add_argument("--json", action="store_true")

    show = sub.add_parser("show", help="show one lead in detail")
    show.add_argument("id")
    show.add_argument("--full", action="store_true", help="full description, no clip")

    st = sub.add_parser("status", help="set lead status")
    st.add_argument("id")
    st.add_argument("status", choices=VALID_STATUSES)
    st.add_argument("--note", help="replace the note on the lead")

    pitch = sub.add_parser("pitch", help="draft and save a proposal pitch for a lead")
    pitch.add_argument("id")
    pitch.add_argument("--no-llm", action="store_true", help="use the local template instead of Drox")

    rep = sub.add_parser("report", help="render the static HTML dashboard")
    rep.add_argument("--out", help="output path (default from config)")
    rep.add_argument("--limit", type=int, default=200)
    rep.add_argument("--open", action="store_true", dest="open_browser")

    stats_cmd = sub.add_parser("stats", help="show summary counts")
    stats_cmd.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg_path = expand(args.config)
    cfg = load_config(args.config)
    if args.db:
        cfg["db"] = expand(args.db)

    if args.cmd == "init":
        target = Path(cfg_path)
        if target.exists() and not args.force:
            print(f"leadradar: config already exists at {target} (use --force to overwrite)")
        else:
            write_default_config(args.config)
            print(f"leadradar: wrote {target}")
        conn = connect(cfg["db"])
        conn.close()
        print(f"leadradar: database ready at {cfg['db']}")
        print("Next: leadradar fetch && leadradar list")
        return 0

    conn = connect(cfg["db"])

    if args.cmd == "fetch":
        summary = fetch_all(cfg, conn, only_source=args.source, limit=args.limit)
        if args.json:
            print(json.dumps(summary["sources"], indent=2))
        else:
            for name, info in summary["sources"].items():
                if info["ok"]:
                    print(f"{name:<14} fetched {info['fetched']:>3}  new {info['new']:>3}  updated {info['updated']:>3}  excluded {info['excluded']:>2}  ({info['seconds']}s)")
                else:
                    print(f"{name:<14} FAILED  {info['error']}")
            stored = list_leads(conn, min_score=0, limit=10000)
            strong = sum(1 for r in stored if r["score"] >= 30)
            print(f"\n{len(stored)} leads in radar, {strong} strong (30+).  Run: leadradar list")
        ok_any = any(info["ok"] for info in summary["sources"].values())
        return 0 if ok_any else 1

    if args.cmd == "list":
        rows = list_leads(conn, args.min_score, args.status, args.source, args.limit)
        if args.json:
            print(json.dumps([dict(r) for r in rows], indent=2))
        elif not rows:
            print("No leads match. Try: leadradar fetch, or --min-score 0")
        else:
            print(f"{'ID':>4}  {'SCR':>3}  {'STATUS':<8} {'SOURCE':<14} TITLE")
            for row in rows:
                print(fmt_row(row))
            print(f"\n{len(rows)} shown (min score {args.min_score}).  Details: leadradar show <id>")
        return 0

    if args.cmd == "show":
        row = get_lead(conn, args.id)
        if not row:
            print(f"leadradar: no lead matching {args.id!r}", file=sys.stderr)
            return 1
        print_lead(row, full=args.full)
        return 0

    if args.cmd == "status":
        row = get_lead(conn, args.id)
        if not row:
            print(f"leadradar: no lead matching {args.id!r}", file=sys.stderr)
            return 1
        set_status(conn, row["id"], args.status, args.note)
        print(f"#{row['id']} -> {args.status}" + (f" ({args.note})" if args.note else ""))
        return 0

    if args.cmd == "pitch":
        row = get_lead(conn, args.id)
        if not row:
            print(f"leadradar: no lead matching {args.id!r}", file=sys.stderr)
            return 1
        text, used_llm, error = draft_pitch(cfg, conn, row, use_llm=not args.no_llm)
        if used_llm:
            print(f"# draft via Drox ({cfg.get('drox_model', 'flint')}) — saved on lead #{row['id']}\n")
        else:
            note = f" (Drox unavailable: {error})" if error else ""
            print(f"# template pitch{note} — saved on lead #{row['id']}\n")
        print(text)
        return 0

    if args.cmd == "report":
        path = write_report(cfg, conn, out=args.out, limit=args.limit, open_browser=args.open_browser)
        print(f"report written: {path}")
        return 0

    if args.cmd == "stats":
        data = stats(conn)
        if args.json:
            print(json.dumps(data, indent=2))
        else:
            print(f"leads: {data['total']}  strong(30+): {data['strong']}  avg score: {data['avg_score']}  max: {data['max_score']}")
            print("status: " + "  ".join(f"{k}={v}" for k, v in sorted(data["by_status"].items())))
            print("source: " + "  ".join(f"{k}={v}" for k, v in sorted(data["by_source"].items())))
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
