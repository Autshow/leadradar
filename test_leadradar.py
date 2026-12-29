#!/usr/bin/env python3
"""Offline tests for leadradar (stdlib unittest)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import leadradar  # noqa: E402

REMOTEOK_JSON = json.dumps([
    {"legal": "API terms"},
    {
        "id": "1", "position": "Python Automation Engineer", "company": "Acme",
        "location": "Worldwide", "tags": ["python", "n8n"],
        "url": "https://remoteok.com/remote-jobs/1",
        "apply_url": "https://acme.test/job",
        "date": "2026-12-28T10:00:00+00:00",
        "description": "<p>Build <b>automation</b> workflows with Python and n8n.</p>",
        "salary_min": "50000", "salary_max": "70000",
    },
    {
        "id": "2", "position": "Sales Engineer", "company": "BadCo",
        "location": "US Only", "tags": ["sales"],
        "url": "https://remoteok.com/remote-jobs/2", "apply_url": "",
        "date": "2026-12-27T10:00:00+00:00",
        "description": "Commission only role.", "salary_min": "0", "salary_max": "0",
    },
])

REMOTIVE_JSON = json.dumps({"jobs": [{
    "id": 9, "title": "Backend Developer", "company_name": "Beta",
    "url": "https://remotive.com/j/9", "candidate_required_location": "Anywhere",
    "tags": ["python", "api"], "category": "Software Development", "salary": "$60k",
    "publication_date": "2026-12-20T10:00:00",
    "description": "<div>Python backend APIs</div>",
}]})

WWR_XML = """<?xml version="1.0"?>
<rss version="2.0"><channel>
<item>
  <title>Gamma: AI Integrations Developer</title>
  <region>Anywhere in the World</region>
  <skills>Python, LLM, n8n</skills>
  <category>Programming</category>
  <description><![CDATA[<p>Build agents and workflows</p>]]></description>
  <pubDate>Mon, 28 Dec 2026 12:40:32 +0000</pubDate>
  <guid>https://weworkremotely.com/jobs/gamma</guid>
  <link>https://weworkremotely.com/jobs/gamma</link>
</item>
</channel></rss>"""


class MockDroxHandler(BaseHTTPRequestHandler):
    seen: list = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        MockDroxHandler.seen.append(body)
        payload = json.dumps({"choices": [{"message": {"content": "Mock LLM pitch: hello"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class LeadRadarTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "radar.db")
        self.cfg = leadradar.load_config(os.path.join(self.tmp.name, "missing.json"))
        self.cfg["db"] = self.db
        self.cfg["report"] = os.path.join(self.tmp.name, "report.html")
        self.conn = leadradar.connect(self.db)
        self.addCleanup(self.conn.close)

    def _lead(self, **overrides):
        base = {
            "source": "remotive", "external_id": "x1", "uid": leadradar.make_uid("remotive", "x1", None),
            "title": "Python Backend Engineer", "company": "Acme", "url": "https://example.test/job",
            "location": "Worldwide", "tags": "python, n8n", "category": "Engineering",
            "salary": "", "published_at": "2026-12-28T10:00:00+00:00",
            "description": "Build backend APIs and automation workflows.",
        }
        base.update(overrides)
        return base

    def test_strip_html(self):
        raw = "<div><p>Hello &amp; <b>world</b></p><script>evil()</script>Bye</div>"
        self.assertEqual(leadradar.strip_html(raw), "Hello & world\nBye")

    def test_parse_remoteok(self):
        leads = leadradar.parse_remoteok(REMOTEOK_JSON)
        self.assertEqual(len(leads), 2)
        self.assertEqual(leads[0]["title"], "Python Automation Engineer")
        self.assertEqual(leads[0]["url"], "https://acme.test/job")
        self.assertEqual(leads[0]["salary"], "$50,000 - $70,000")
        self.assertEqual(leads[0]["tags"], "python, n8n")
        self.assertNotIn("legal", leads[0])

    def test_parse_remotive(self):
        leads = leadradar.parse_remotive(REMOTIVE_JSON)
        self.assertEqual(len(leads), 1)
        self.assertEqual(leads[0]["company"], "Beta")
        self.assertEqual(leads[0]["location"], "Anywhere")
        self.assertIn("Python backend", leads[0]["description"])

    def test_parse_wwr(self):
        leads = leadradar.parse_wwr(WWR_XML)
        self.assertEqual(len(leads), 1)
        self.assertEqual(leads[0]["company"], "Gamma")
        self.assertEqual(leads[0]["title"], "AI Integrations Developer")
        self.assertEqual(leads[0]["location"], "Anywhere in the World")
        self.assertTrue(leads[0]["published_at"].startswith("2026-12-28T12:40:32"))
        self.assertIn("Build agents", leads[0]["description"])

    def test_score_strong_match(self):
        score, matched, reasons = leadradar.score_lead(self._lead(), self.cfg["profile"])
        self.assertGreaterEqual(score, 30)
        self.assertIn("python", matched)
        self.assertIn("n8n", matched)
        self.assertEqual(reasons, [])

    def test_score_exclusion(self):
        lead = self._lead(title="Sales Engineer", tags="sales", description="Commission only")
        score, matched, reasons = leadradar.score_lead(lead, self.cfg["profile"])
        self.assertTrue(any(r.startswith("excluded:") for r in reasons))

    def test_location_bonus_and_penalty(self):
        good = leadradar.score_lead(self._lead(location="Anywhere in the World"), self.cfg["profile"])[0]
        blocked = leadradar.score_lead(self._lead(location="US Only"), self.cfg["profile"])[0]
        self.assertGreater(good, blocked)

    def test_upsert_dedupe_preserves_status(self):
        lead = self._lead()
        state, lead_id = leadradar.upsert_lead(self.conn, lead, 40, ["python"])
        self.assertEqual(state, "new")
        leadradar.set_status(self.conn, lead_id, "applied", "sent proposal")
        state2, lead_id2 = leadradar.upsert_lead(self.conn, lead, 45, ["python"])
        self.assertEqual(state2, "updated")
        self.assertEqual(lead_id, lead_id2)
        row = leadradar.get_lead(self.conn, str(lead_id))
        self.assertEqual(row["status"], "applied")
        self.assertEqual(row["score"], 45)
        self.assertEqual(row["notes"], "sent proposal")

    def test_list_filters(self):
        for i, (title, score, status) in enumerate([
            ("Python Engineer", 50, "new"), ("Automation Dev", 30, "saved"), ("Marketing Lead", 5, "new"),
        ]):
            lead = self._lead(external_id=f"x{i}", uid=leadradar.make_uid("remotive", f"x{i}", None), title=title)
            _, lid = leadradar.upsert_lead(self.conn, lead, score, [])
            leadradar.set_status(self.conn, lid, status)
        rows = leadradar.list_leads(self.conn, min_score=20)
        self.assertEqual([r["score"] for r in rows], [50, 30])
        saved = leadradar.list_leads(self.conn, min_score=0, status="saved")
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["title"], "Automation Dev")

    def test_template_pitch(self):
        lead = self._lead()
        score, matched, _ = leadradar.score_lead(lead, self.cfg["profile"])
        lead["matched"] = matched
        text = leadradar.template_pitch(self.cfg["profile"], lead)
        self.assertIn("Acme", text)
        self.assertIn("Python Backend Engineer", text)
        self.assertIn("github.com/Autshow", text)

    def test_llm_pitch_with_mock_drox(self):
        MockDroxHandler.seen = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockDroxHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.cfg["drox_url"] = f"http://127.0.0.1:{server.server_address[1]}"
        lead = self._lead()
        text = leadradar.llm_pitch(self.cfg, self.cfg["profile"], lead)
        self.assertEqual(text, "Mock LLM pitch: hello")
        self.assertEqual(MockDroxHandler.seen[0]["model"], "flint")
        self.assertIn("Python Backend Engineer", MockDroxHandler.seen[0]["messages"][1]["content"])

    def test_draft_pitch_falls_back_when_drox_down(self):
        lead = self._lead()
        _, lid = leadradar.upsert_lead(self.conn, lead, 40, ["python"])
        self.cfg["drox_url"] = "http://127.0.0.1:1"
        self.cfg["drox_timeout_seconds"] = 2
        row = leadradar.get_lead(self.conn, str(lid))
        text, used_llm, error = leadradar.draft_pitch(self.cfg, self.conn, row)
        self.assertFalse(used_llm)
        self.assertIn("Acme", text)
        self.assertTrue(error)
        fresh = leadradar.get_lead(self.conn, str(lid))
        self.assertEqual(fresh["pitch"], text)

    def test_report_escapes_html(self):
        lead = self._lead(title='<script>alert("x")</script> Engineer', company="A & B")
        leadradar.upsert_lead(self.conn, lead, 55, ["python"])
        path = leadradar.write_report(self.cfg, self.conn)
        content = Path(path).read_text(encoding="utf-8")
        self.assertIn("&lt;script&gt;", content)
        self.assertNotIn("<script>alert", content)
        self.assertIn("Remote OK", content)
        self.assertIn("A &amp; B", content)

    def test_fetch_all_with_fixtures(self):
        def fake_fetch(url, cfg):
            if "remoteok" in url:
                return REMOTEOK_JSON.encode()
            if "remotive" in url:
                return REMOTIVE_JSON.encode()
            return WWR_XML.encode()

        with mock.patch.object(leadradar, "fetch_url", side_effect=fake_fetch):
            summary = leadradar.fetch_all(self.cfg, self.conn)
        self.assertTrue(all(info["ok"] for info in summary["sources"].values()))
        self.assertEqual(summary["sources"]["remoteok"]["excluded"], 1)
        self.assertEqual(summary["sources"]["remoteok"]["new"], 1)
        self.assertEqual(summary["sources"]["remotive"]["new"], 1)
        self.assertEqual(summary["sources"]["weworkremotely"]["new"], 1)
        data = leadradar.stats(self.conn)
        self.assertEqual(data["total"], 3)
        self.assertGreaterEqual(data["strong"], 2)

    def test_cli_list_status_and_report(self):
        lead = self._lead()
        _, lid = leadradar.upsert_lead(self.conn, lead, 44, ["python"])
        cfg_path = os.path.join(self.tmp.name, "cfg.json")
        leadradar.write_default_config(cfg_path)
        base = [sys.executable, str(HERE / "leadradar.py"), "--config", cfg_path, "--db", self.db]
        out = subprocess.run(base + ["list", "--min-score", "0"], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("Python Backend Engineer", out.stdout)
        out = subprocess.run(base + ["status", str(lid), "applied", "--note", "sent"], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("applied", out.stdout)
        row = leadradar.get_lead(self.conn, str(lid))
        self.assertEqual(row["status"], "applied")
        self.assertEqual(row["notes"], "sent")
        out = subprocess.run(base + ["report", "--out", os.path.join(self.tmp.name, "r.html")], capture_output=True, text=True, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "r.html")))


if __name__ == "__main__":
    unittest.main()
