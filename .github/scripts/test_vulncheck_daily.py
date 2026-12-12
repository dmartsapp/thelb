#!/usr/bin/env python3
"""Tests for vulncheck-daily.py:  python3 .github/scripts/test_vulncheck_daily.py

A fake govulncheck answers for main's code and for the release binary, a fake gh
plays GitHub (releases, go-net's last run and its report, issues, the Discussion
through GraphQL) and records what it was asked, and a local HTTP server stands in
for Slack.
"""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "vulncheck-daily.py")

OSV = {"osv": {"id": "GO-2099-0001", "summary": "Crash in Parse", "aliases": ["CVE-2099-1234"]}}
CALLED = {"finding": {"osv": "GO-2099-0001", "fixed_version": "v0.99.0", "trace": [
    {"module": "golang.org/x/net", "version": "v0.64.0", "package": "golang.org/x/net/html", "function": "Parse"},
    {"module": "github.com/dmartsapp/thelb", "package": "github.com/dmartsapp/thelb/internal/web", "function": "Serve"}]}}
STDLIB = {"osv": {"id": "GO-2099-0002", "summary": "net/http leak"}}
STDLIB_CALLED = {"finding": {"osv": "GO-2099-0002", "fixed_version": "v1.27.5", "trace": [
    {"module": "stdlib", "version": "v1.27.4", "package": "net/http", "receiver": "*Client", "function": "Do"}]}}

FAKE_GOVULNCHECK = r'''#!/usr/bin/env python3
import json, os, sys
if sys.argv[1:] == ["-version"]:
    print("Go: go1.27.4\nScanner: govulncheck@v1.11.0"); sys.exit(0)
fx = json.load(open(os.environ["FIXTURES"]))
key = "binary" if "binary" in sys.argv else "source"
if fx.get("fail") == key:
    sys.stderr.write("govulncheck: boom\n"); sys.exit(1)
for obj in fx.get(key, []):
    print(json.dumps(obj, indent=2))
'''

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
st = json.load(open(os.environ["GH_STATE"]))
args = sys.argv[1:]
with open(os.environ["GH_LOG"], "a") as f: f.write(json.dumps(args) + "\n")
def arg(name):
    return args[args.index(name) + 1]
if args[:2] == ["release", "list"]:
    print(json.dumps(st.get("releases", [])))
elif args[:2] == ["release", "download"]:
    open(os.path.join(arg("--dir"), arg("--pattern")), "w").write("binary")
elif args[:2] == ["run", "list"]:
    print(json.dumps(st.get("gonet_runs", [])))
elif args[:2] == ["run", "download"]:
    if "gonet_report" not in st:
        sys.stderr.write("no artifact matches"); sys.exit(1)
    d = arg("-D"); os.makedirs(d, exist_ok=True)
    json.dump(st["gonet_report"], open(os.path.join(d, "vulncheck-report.json"), "w"))
elif args[:2] == ["issue", "list"]:
    print(json.dumps(st.get("issues", [])))
elif args[:2] == ["issue", "create"]:
    print("https://github.com/dmartsapp/thelb/issues/77")
elif args[:2] == ["api", "graphql"]:
    q = arg("-f")
    if q.startswith("query=query"):
        print(json.dumps({"data": {"repository": {"id": "R1", "hasDiscussionsEnabled": st.get("discussions_on", True),
            "discussionCategories": {"nodes": [{"id": "C1", "slug": "general"}, {"id": "C2", "slug": "announcements"}]},
            "discussions": {"nodes": st.get("discussions", [])}}}}))
    elif "createDiscussion" in q:
        print(json.dumps({"data": {"createDiscussion": {"discussion": {"id": "DNEW", "url": "https://github.com/dmartsapp/thelb/discussions/1"}}}}))
    else:
        print(json.dumps({"data": {}}))
'''


class Slack(http.server.BaseHTTPRequestHandler):
    posts = []

    def do_POST(self):
        Slack.posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


def now_utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


GONET_CLEAN = {"schema": 1, "status": "clean", "generated_at": None, "vulns": [], "errors": [], "targets": ["ping (main)"]}
RUNS = [{"databaseId": 5, "conclusion": "success", "url": "https://github.com/dmartsapp/go-net/actions/runs/5"}]
RELEASES = [{"tagName": "v0.1.0-alpha.3", "isDraft": False, "publishedAt": "2026-11-20T00:00:00Z"},
            {"tagName": "v0.1.0-beta.1", "isDraft": False, "publishedAt": "2026-11-27T00:00:00Z"},
            {"tagName": "v0.2.0", "isDraft": True, "publishedAt": ""}]


class VulncheckDaily(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.bin = os.path.join(cls.tmp, "bin")
        os.makedirs(cls.bin)
        for name, body in (("govulncheck", FAKE_GOVULNCHECK), ("gh", FAKE_GH)):
            p = os.path.join(cls.bin, name)
            with open(p, "w") as f:
                f.write(body)
            os.chmod(p, 0o755)
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), Slack)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def go(self, fixtures, state=None, **env):
        Slack.posts.clear()
        paths = {}
        for name, data in (("fixtures", fixtures), ("state", state or {})):
            paths[name] = os.path.join(self.tmp, name + ".json")
            with open(paths[name], "w") as f:
                json.dump(data, f)
        log, summary = os.path.join(self.tmp, "gh.log"), os.path.join(self.tmp, "summary.md")
        for p in (log, summary):
            open(p, "w").close()
        e = dict(os.environ, PATH=self.bin + os.pathsep + os.environ["PATH"], FIXTURES=paths["fixtures"], GH_STATE=paths["state"],
                 GH_LOG=log, GITHUB_STEP_SUMMARY=summary, GH_REPO="dmartsapp/thelb", RUN_URL="https://example.invalid/run/9",
                 SLACK_WEBHOOK_URL="http://127.0.0.1:%d/hook" % self.server.server_port)
        e.update(env)
        p = subprocess.run([sys.executable, "-B", SCRIPT], env=e, capture_output=True, text=True)
        with open(log) as f:
            calls = [json.loads(l) for l in f if l.strip()]
        with open(summary) as f:
            return p, calls, f.read()

    def state(self, **kw):
        report = dict(GONET_CLEAN, generated_at=now_utc())
        s = {"releases": RELEASES, "gonet_runs": RUNS, "gonet_report": report, "issues": [], "discussions": []}
        s.update(kw)
        return s

    def slack_text(self):
        self.assertEqual(len(Slack.posts), 1)
        p = Slack.posts[0]
        return p["text"] + "\n" + "\n".join(b["text"]["text"] for b in p["attachments"][0]["blocks"]), p["attachments"][0]["color"]

    def test_clean_with_clean_gonet_is_green_and_creates_the_discussion(self):
        p, calls, summary = self.go({}, self.state())
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        text, color = self.slack_text()
        self.assertEqual(color, "#2EB67D")
        self.assertIn("thelb daily vulnerability check: clean", text)
        self.assertIn("go-net: clean (checked ", text)
        self.assertIn("main, v0.1.0-beta.1 (linux-amd64 binary)", summary)   # newest release, drafts skipped
        dl = [c for c in calls if c[:2] == ["release", "download"]][0]
        self.assertEqual(dl[dl.index("--pattern") + 1], "thelb-0.1.0-beta.1-linux-amd64")
        create = [c for c in calls if c[:2] == ["api", "graphql"] and "createDiscussion" in c[3]]
        self.assertEqual(len(create), 1)
        self.assertIn("cat=C2", create[0])                                    # Announcements
        self.assertIn("posts its report", " ".join(create[0]))
        comment = [c for c in calls if c[:2] == ["api", "graphql"] and "addDiscussionComment" in c[3]]
        self.assertEqual(len(comment), 1)
        body = [a for a in comment[0] if a.startswith("body=")][0]
        self.assertIn("<!-- security-status: clean -->", body)
        self.assertIn("### go-net", body)
        self.assertNotIn("Status changed", body)                              # nothing to compare on the first run

    def test_findings_open_issues_fail_and_still_include_gonet(self):
        p, calls, summary = self.go({"source": [OSV, CALLED, STDLIB, STDLIB_CALLED], "binary": [STDLIB, STDLIB_CALLED]}, self.state())
        self.assertEqual(p.returncode, 1)
        creates = [c for c in calls if c[:2] == ["issue", "create"]]
        self.assertEqual(len(creates), 2)
        titles = sorted(c[c.index("--title") + 1] for c in creates)
        self.assertIn("Vulnerability GO-2099-0001 in golang.org/x/net: Crash in Parse", titles)
        self.assertIn("Vulnerability GO-2099-0002 in stdlib: net/http leak", titles)
        for c in creates:
            self.assertEqual(c[c.index("--assignee") + 1], "farhansabbir")
            self.assertEqual(c[c.index("--label") + 1], "bug")
        stdlib = [c for c in creates if "GO-2099-0002" in c[c.index("--title") + 1]][0]
        body = stdlib[stdlib.index("--body") + 1]
        self.assertIn("main, v0.1.0-beta.1 (linux-amd64 binary)", body)
        self.assertIn("`net/http.Client.Do`", body)
        text, color = self.slack_text()
        self.assertEqual(color, "#E01E5A")
        self.assertIn("2 vulnerabilities called", text)
        self.assertIn("go-net: clean", text)
        self.assertIn("go-net: clean", summary)

    def test_gonet_findings_make_it_amber_but_not_failed(self):
        report = dict(GONET_CLEAN, generated_at=now_utc(), status="findings",
                      vulns=[{"id": "GO-2099-0009", "issue": 3, "summary": "x"}])
        p, _, _ = self.go({}, self.state(gonet_report=report))
        self.assertEqual(p.returncode, 0)
        text, color = self.slack_text()
        self.assertEqual(color, "#ECB22E")
        self.assertIn("thelb daily vulnerability check: clean", text)
        self.assertIn("go-net: 1 vulnerability called", text)
        self.assertIn("<https://pkg.go.dev/vuln/GO-2099-0009|GO-2099-0009> (go-net #3)", text)

    def test_missing_or_stale_gonet_report_is_said(self):
        st = self.state()
        del st["gonet_report"]
        self.go({}, st)
        text, color = self.slack_text()
        self.assertEqual(color, "#ECB22E")
        self.assertIn("go-net: no report - its latest run (success) left no readable report", text)
        old = dict(GONET_CLEAN, generated_at="2026-01-01T00:00:00Z")
        self.go({}, self.state(gonet_report=old))
        text, _ = self.slack_text()
        self.assertIn("go-net: clean (checked 2026-01-01 00:00:00 UTC) - warning: its latest report is", text)
        self.go({}, self.state(gonet_runs=[]))
        text, _ = self.slack_text()
        self.assertIn("go-net: no report - it has not run yet", text)

    def test_report_is_a_comment_marked_when_the_status_changed(self):
        d = [{"id": "D1", "title": "Security status", "body": "intro", "url": "u", "category": {"slug": "announcements"},
              "comments": {"nodes": [{"body": "<!-- security-status: clean -->\nold"}, {"body": "<!-- security-status: findings -->\nnewer"}]}}]
        p, calls, _ = self.go({}, self.state(discussions=d))
        muts = [c for c in calls if c[:2] == ["api", "graphql"] and not c[3].startswith("query=query")]
        self.assertEqual(len(muts), 1)
        self.assertIn("addDiscussionComment", muts[0][3])
        body = [a for a in muts[0] if a.startswith("body=")][0]
        self.assertTrue(body.startswith("body=<!-- security-status: clean -->\n**Status changed: findings -> clean.**"), body[:120])
        self.assertIn("status changed", p.stdout)

    def test_unchanged_status_comment_has_no_lead(self):
        d = [{"id": "D1", "title": "Security status", "body": "intro", "url": "u", "category": {"slug": "announcements"},
              "comments": {"nodes": [{"body": "<!-- security-status: clean -->\nold"}]}}]
        _, calls, _ = self.go({}, self.state(discussions=d))
        muts = [c for c in calls if c[:2] == ["api", "graphql"] and not c[3].startswith("query=query")]
        self.assertEqual(len(muts), 1)
        self.assertNotIn("Status changed", " ".join(muts[0]))
        self.assertFalse([c for c in calls if "updateDiscussion" in " ".join(c)])   # never edits the post

    def test_old_post_with_the_report_in_its_body_still_gives_the_status(self):
        d = [{"id": "D1", "title": "Security status", "body": "<!-- security-status: findings -->\nold", "url": "u",
              "category": {"slug": "announcements"}, "comments": {"nodes": []}}]
        _, calls, _ = self.go({}, self.state(discussions=d))
        self.assertIn("Status changed: findings -> clean", " ".join(calls[-1] if calls else []) + " ".join(" ".join(c) for c in calls))

    def test_discussions_off_is_a_problem_not_a_crash(self):
        p, _, summary = self.go({}, self.state(discussions_on=False))
        self.assertEqual(p.returncode, 1)
        self.assertIn("the Security status discussion was not updated", summary)
        self.slack_text()                                                      # Slack still sent

    def test_existing_issue_not_duplicated_and_stale_listed(self):
        issues = [{"number": 12, "title": "Vulnerability GO-2099-0001 in golang.org/x/net: Crash"},
                  {"number": 13, "title": "Vulnerability GO-2098-0007 in x: gone"}]
        _, calls, summary = self.go({"source": [OSV, CALLED]}, self.state(issues=issues))
        self.assertFalse([c for c in calls if c[:2] == ["issue", "create"]])
        self.assertIn("#12", summary)
        self.assertIn("Open issues no longer found - close them if fixed: #13 GO-2098-0007", summary)

    def test_scan_error_fails(self):
        p, _, summary = self.go({"fail": "binary"}, self.state())
        self.assertEqual(p.returncode, 1)
        self.assertIn("scan error, v0.1.0-beta.1 (linux-amd64 binary): govulncheck: boom", summary)

    def test_dry_run_touches_nothing(self):
        p, calls, _ = self.go({"source": [OSV, CALLED]}, self.state(), DRY_RUN="1")
        self.assertEqual(p.returncode, 1)
        self.assertEqual(Slack.posts, [])
        self.assertFalse([c for c in calls if c[0] in ("issue",) or c[:2] == ["api", "graphql"]])

    def test_webhook_never_printed(self):
        p, _, _ = self.go({}, self.state(), SLACK_WEBHOOK_URL="http://127.0.0.1:1/secret-token-abc")
        self.assertNotIn("secret-token-abc", p.stdout + p.stderr)
        self.assertIn("the report was not posted", p.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
