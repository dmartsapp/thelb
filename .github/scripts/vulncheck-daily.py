#!/usr/bin/env python3
"""The daily vulnerability check: thelb's main, its latest release binary, and go-net's latest check.

    python3 .github/scripts/vulncheck-daily.py

Run by .github/workflows/vulncheck-daily.yaml once a day and whenever started by hand.

  * govulncheck scans main's code, and the newest release's linux-amd64 binary
    (-mode=binary: the dependencies and the Go actually built into what people run).
    A vulnerability counts when the code calls the vulnerable function; one only
    imported is listed but needs nothing.
  * go-net's own daily check (dmartsapp/go-net, half an hour earlier) left its
    report as the artifact vulncheck-report: its result is part of this report,
    whatever thelb's own result is - with a warning when it is missing or old.
  * Each vulnerability thelb calls gets an issue assigned to the owner, unless an
    open issue already names it.
  * The report is added as a comment to the Discussion "Security status"
    (category Announcements; created on the first run), opening with "Status
    changed" when it has. A comment, not an edit of the post: the workflow's token
    may comment but not edit.
  * The report goes to Slack, passed or failed, and to the run's summary page.
  * The run fails when thelb calls a vulnerability or a scan could not run.

Environment:
  GH_TOKEN, GH_REPO    for gh (releases, issues, discussions, go-net's artifact)
  SLACK_WEBHOOK_URL    the Slack incoming webhook (optional; never printed)
  RUN_URL              a link to this run
  GOVULNCHECK          the govulncheck binary (default: govulncheck)
  ASSIGNEE             who the issues are assigned to (default: farhansabbir)
  GONET_REPO           where go-net's check runs (default: dmartsapp/go-net)
  DRY_RUN              set: report only - no issues, no Discussion, no Slack
  GITHUB_STEP_SUMMARY  the run's summary page (optional)

Standard library only, like the other scripts here.
"""

import calendar
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GOVULNCHECK = os.environ.get("GOVULNCHECK", "govulncheck")
ASSIGNEE = os.environ.get("ASSIGNEE", "farhansabbir")
GONET_REPO = os.environ.get("GONET_REPO", "dmartsapp/go-net")
LABELS = ["bug"]
TITLE_RE = re.compile(r"\b(GO-\d{4}-\d+)\b")
DISCUSSION_TITLE = "Security status"
DISCUSSION_CATEGORY = "announcements"
STATUS_RE = re.compile(r"<!-- security-status: (\w+) -->")
STALE_HOURS = 36
GREEN, RED, AMBER = "#2EB67D", "#E01E5A", "#ECB22E"


def run(cmd, cwd=None, env=None, check=True):
    p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError("%s: exit %d: %s" % (" ".join(cmd[:3]), p.returncode, (p.stderr or p.stdout).strip()[-600:]))
    return p


# ---- govulncheck

def parse_stream(text):
    """govulncheck -format json writes a stream of JSON objects, one after another."""
    dec, i, out = json.JSONDecoder(), 0, []
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            return out
        obj, i = dec.raw_decode(text, i)
        out.append(obj)


def symbol(frame):
    name = frame.get("function", "")
    if frame.get("receiver"):
        name = frame["receiver"].lstrip("*") + "." + name
    return "%s.%s" % (frame.get("package", ""), name) if name else frame.get("package", "")


def scan(args, cwd):
    """One govulncheck run: {"called": {id: info}, "imported": set, "osv": {id: osv}, "error": str|None}."""
    p = run([GOVULNCHECK, "-format", "json"] + args, cwd=cwd, env=dict(os.environ, GOWORK="off"), check=False)
    result = {"called": {}, "imported": set(), "osv": {}, "error": None}
    if p.returncode != 0:
        result["error"] = (p.stderr or p.stdout).strip()[-600:] or "exit %d" % p.returncode
        return result
    try:
        stream = parse_stream(p.stdout)
    except ValueError as e:
        result["error"] = "unreadable output (%s)" % e
        return result
    for obj in stream:
        if isinstance(obj.get("osv"), dict):
            result["osv"][obj["osv"]["id"]] = obj["osv"]
        f = obj.get("finding")
        if not f:
            continue
        trace, vid = f.get("trace") or [], f.get("osv")
        if trace and trace[0].get("function"):
            info = result["called"].setdefault(vid, {"fixed": f.get("fixed_version", ""), "module": "", "symbols": set(), "from": set()})
            info["module"] = "%s@%s" % (trace[0].get("module", ""), trace[0].get("version", "") or "?")
            info["symbols"].add(symbol(trace[0]))
            if len(trace) > 1:
                info["from"].add(symbol(trace[-1]))
        elif vid:
            result["imported"].add(vid)
    result["imported"] -= set(result["called"])
    return result


def latest_release():
    """The newest published release (a pre-release counts: thelb has no other yet): its tag, or None."""
    p = run(["gh", "release", "list", "--limit", "20", "--json", "tagName,isDraft,publishedAt"])
    rels = [r for r in json.loads(p.stdout or "[]") if not r.get("isDraft")]
    rels.sort(key=lambda r: r.get("publishedAt") or "", reverse=True)
    return rels[0]["tagName"] if rels else None


def check_thelb(work):
    """Scan main's code and the newest release's linux-amd64 binary. Returns (targets, vulns, imported, errors)."""
    places = [("main", ["./..."], ROOT)]
    errors = []
    try:
        tag = latest_release()
    except RuntimeError as e:
        tag = None
        errors.append(("the latest release", str(e)))
    if tag:
        d = os.path.join(work, "release")
        os.makedirs(d, exist_ok=True)
        name = "thelb-%s-linux-amd64" % tag.lstrip("v")
        try:
            run(["gh", "release", "download", tag, "--pattern", name, "--dir", d, "--clobber"])
            places.append(("%s (linux-amd64 binary)" % tag, ["-mode", "binary", os.path.join(d, name)], ROOT))
        except RuntimeError as e:
            errors.append(("%s binary" % tag, str(e)))
    targets, vulns, imported = [], {}, {}
    for label, args, cwd in places:
        targets.append(label)
        r = scan(args, cwd)
        if r["error"]:
            errors.append((label, r["error"]))
        for vid, info in r["called"].items():
            v = vulns.setdefault(vid, {"osv": r["osv"].get(vid, {}), "fixed": info["fixed"], "module": info["module"],
                                       "symbols": set(), "from": set(), "where": []})
            v["symbols"] |= info["symbols"]
            v["from"] |= info["from"]
            v["where"].append(label)
        for vid in r["imported"]:
            imported.setdefault(vid, []).append(label)
    return targets, vulns, imported, errors


# ---- go-net's latest check

def gonet_report(work, now=None):
    """go-net's newest finished daily check: {"status", "headline", "lines", "url", "age_hours", ...}."""
    now = now or time.time()
    out = {"status": "missing", "url": "https://github.com/%s/actions/workflows/vulncheck-daily.yaml" % GONET_REPO,
           "vulns": [], "errors": [], "age_hours": None, "generated_at": ""}
    try:
        runs = json.loads(run(["gh", "run", "list", "-R", GONET_REPO, "--workflow", "vulncheck-daily.yaml", "--status",
                               "completed", "--limit", "1", "--json", "databaseId,conclusion,url"]).stdout or "[]")
    except RuntimeError as e:
        out["problem"] = "its runs could not be read: %s" % e
        return out
    if not runs:
        out["problem"] = "it has not run yet"
        return out
    out["url"] = runs[0]["url"]
    d = os.path.join(work, "gonet")
    try:
        run(["gh", "run", "download", str(runs[0]["databaseId"]), "-R", GONET_REPO, "-n", "vulncheck-report", "-D", d])
        with open(os.path.join(d, "vulncheck-report.json")) as f:
            data = json.load(f)
    except (RuntimeError, OSError, ValueError) as e:
        out["problem"] = "its latest run (%s) left no readable report: %s" % (runs[0].get("conclusion"), str(e)[-200:])
        return out
    out.update({k: data.get(k) for k in ("status", "vulns", "errors", "generated_at", "targets", "tool")})
    try:
        out["age_hours"] = (now - calendar.timegm(time.strptime(data["generated_at"], "%Y-%m-%dT%H:%M:%SZ"))) / 3600
    except (KeyError, ValueError, TypeError):
        pass
    if out["age_hours"] is not None and out["age_hours"] > STALE_HOURS:
        out["problem"] = "its latest report is %d hours old" % out["age_hours"]
    return out


# ---- issues

def summary_of(v):
    return (v["osv"].get("summary") or v["osv"].get("details", "").split("\n")[0] or "").strip()


def aliases_of(v):
    return [a for a in v["osv"].get("aliases", []) if a.startswith("CVE-")]


def issue_body(vid, v, run_url):
    lines = [
        "govulncheck's daily check found thelb calling a vulnerable function.",
        "",
        "- **Vulnerability**: [%s](https://pkg.go.dev/vuln/%s)%s" % (vid, vid, (" (" + ", ".join(aliases_of(v)) + ")") if aliases_of(v) else ""),
        "- **What**: %s" % (summary_of(v) or "see the advisory"),
        "- **In**: `%s`" % v["module"],
        "- **Fixed in**: %s" % ("`%s`" % v["fixed"] if v["fixed"] else "no fixed version yet"),
        "- **Found in**: %s" % ", ".join(v["where"]),
        "- **Vulnerable function**: %s" % ", ".join("`%s`" % s for s in sorted(v["symbols"])),
    ]
    if v["from"]:
        lines.append("- **Called from**: %s" % ", ".join("`%s`" % s for s in sorted(v["from"])))
    lines += ["", "Move the dependency (or the `go` line, for the standard library) to the fixed version, check, and release."]
    if run_url:
        lines += ["", "Run: %s" % run_url]
    return "\n".join(lines) + "\n"


def file_issues(vulns, run_url):
    """One issue per vulnerability not already open. Returns ({id: (number, new)}, stale [(number, id)], problems)."""
    p = run(["gh", "issue", "list", "--state", "open", "--limit", "200", "--json", "number,title"])
    existing = {}
    for issue in json.loads(p.stdout or "[]"):
        for vid in TITLE_RE.findall(issue["title"]):
            existing.setdefault(vid, issue["number"])
    made, problems = {}, []
    for vid in sorted(vulns):
        if vid in existing:
            made[vid] = (existing[vid], False)
            continue
        v = vulns[vid]
        title = "Vulnerability %s in %s: %s" % (vid, v["module"].split("@")[0], summary_of(v) or "see the advisory")
        cmd = ["gh", "issue", "create", "--title", title[:250], "--body", issue_body(vid, v, run_url), "--assignee", ASSIGNEE]
        for label in LABELS:
            cmd += ["--label", label]
        try:
            url = run(cmd).stdout.strip().splitlines()[-1]
            made[vid] = (int(url.rstrip("/").rsplit("/", 1)[-1]), True)
        except (RuntimeError, ValueError, IndexError) as e:
            problems.append("issue for %s not opened: %s" % (vid, e))
    stale = sorted((n, vid) for vid, n in existing.items() if vid not in vulns)
    return made, stale, problems


# ---- the report

def status_of(vulns, errors):
    return "findings" if vulns else ("error" if errors else "clean")


def headline(vulns, errors):
    parts = []
    if vulns:
        parts.append("%d vulnerabilit%s called" % (len(vulns), "y" if len(vulns) == 1 else "ies"))
    if errors:
        parts.append("%d scan error%s" % (len(errors), "" if len(errors) == 1 else "s"))
    return ", ".join(parts) or "clean"


def gonet_line(g):
    """go-net's result in one line of Markdown: (text, ok)."""
    when = (" (checked %s)" % g["generated_at"].replace("T", " ").replace("Z", " UTC")) if g.get("generated_at") else ""
    if g.get("problem") and g["status"] == "missing":
        return "go-net: no report - %s. [Its checks](%s)" % (g["problem"], g["url"]), False
    if g["status"] == "clean":
        text, ok = "go-net: clean%s" % when, True
    elif g["status"] == "findings":
        ids = ", ".join("[%s](https://pkg.go.dev/vuln/%s)%s" % (v["id"], v["id"], (" (go-net #%d)" % v["issue"]) if v.get("issue") else "")
                        for v in g["vulns"])
        text, ok = "go-net: %d vulnerabilit%s called%s - %s" % (len(g["vulns"]), "y" if len(g["vulns"]) == 1 else "ies", when, ids), False
    else:
        text, ok = "go-net: its check could not scan everything%s" % when, False
    if g.get("problem"):
        text, ok = text + " - warning: " + g["problem"], False
    return text + ". [The run](%s)" % g["url"], ok


def markdown_report(targets, vulns, imported, errors, issues, stale, problems, g, run_url, tool):
    m = ["## thelb daily vulnerability check: " + headline(vulns, errors), "",
         "Scanned: %s - %s" % (", ".join(targets), tool), ""]
    for vid in sorted(vulns):
        v = vulns[vid]
        num, new = issues.get(vid, (None, False))
        fixed = ("fixed in `%s`" % v["fixed"]) if v["fixed"] else "no fix yet"
        m.append("- [%s](https://pkg.go.dev/vuln/%s) %s in `%s`, %s - %s%s" % (
            vid, vid, summary_of(v), v["module"], fixed, ", ".join(v["where"]), (" - #%d%s" % (num, " (new)" if new else "")) if num else ""))
    for label, err in errors:
        m.append("- scan error, %s: %s" % (label, (err.splitlines() or [""])[-1][:300]))
    if imported:
        m += ["", "Imported but never called (nothing to do): " + ", ".join(sorted(imported))]
    if stale:
        m += ["", "Open issues no longer found - close them if fixed: " + ", ".join("#%d %s" % (n, vid) for n, vid in stale)]
    for p in problems:
        m.append("- " + p)
    m += ["", "### go-net", "", gonet_line(g)[0]]
    if run_url:
        m += ["", "[This run](%s)" % run_url]
    return "\n".join(m) + "\n"


def md_to_slack(text):
    """[label](url) -> <url|label>, `code` stays, & < > escaped outside links."""
    out, i = [], 0
    for m in re.finditer(r"\[([^\]]+)\]\(([^)]+)\)", text):
        out.append(text[i:m.start()].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
        out.append("<%s|%s>" % (m.group(2), m.group(1).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")))
        i = m.end()
    out.append(text[i:].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    return "".join(out)


def slack_payload(markdown, vulns, errors, g, repo):
    gtext, gok = gonet_line(g)
    ok = not vulns and not errors
    color = GREEN if ok and gok else (RED if not ok else AMBER)
    head = "%s  *thelb daily vulnerability check: %s*" % (":white_check_mark:" if ok else ":rotating_light:", headline(vulns, errors))
    body = [l for l in markdown.splitlines()[1:] if l and not l.startswith("### ")]
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": head}},
              {"type": "section", "text": {"type": "mrkdwn", "text": md_to_slack("\n".join(body))[:2900]}}]
    return {"text": "thelb daily vulnerability check: %s; %s" % (headline(vulns, errors), gtext.split(" [")[0]),
            "attachments": [{"color": color, "blocks": blocks}]}


def post_slack(webhook, payload):
    req = urllib.request.Request(webhook, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


# ---- the Discussion

def gql(query, **variables):
    cmd = ["gh", "api", "graphql", "-f", "query=" + query]
    for k, v in variables.items():
        cmd += ["-f", "%s=%s" % (k, v)]
    return json.loads(run(cmd).stdout)["data"]


def intro(repo):
    return ("The daily [vulnerability check](https://github.com/%s/actions/workflows/vulncheck-daily.yaml) posts its report "
            "below after every run: govulncheck over thelb's `main` and its newest release binary, and go-net's own daily check. "
            "A comment that opens with **Status changed** marks a change. Watch this discussion to be told of each report; "
            "a vulnerability thelb calls also opens an issue.\n" % repo)


def update_discussion(repo, status, markdown):
    """Add this run's report to the Security status Discussion (created on the first run). Returns (url, changed).

    The report goes in a comment, not into the post: the workflow's token may create a discussion and
    comment on it, but GitHub refuses it editing one ("Resource not accessible by integration")."""
    owner, name = repo.split("/", 1)
    data = gql("""query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) {
        id hasDiscussionsEnabled
        discussionCategories(first: 25) { nodes { id slug } }
        discussions(first: 50, orderBy: {field: CREATED_AT, direction: DESC}) { nodes { id title body url category { slug }
            comments(last: 5) { nodes { body } } } } } }""", owner=owner, name=name)["repository"]
    if not data["hasDiscussionsEnabled"]:
        raise RuntimeError("Discussions are not enabled on %s" % repo)
    found = next((d for d in data["discussions"]["nodes"]
                  if d["title"] == DISCUSSION_TITLE and d["category"]["slug"] == DISCUSSION_CATEGORY), None)
    if not found:
        cat = next((c["id"] for c in data["discussionCategories"]["nodes"] if c["slug"] == DISCUSSION_CATEGORY), None)
        if not cat:
            raise RuntimeError("no %s category" % DISCUSSION_CATEGORY)
        made = gql("""mutation($repo: ID!, $cat: ID!, $title: String!, $body: String!) {
            createDiscussion(input: {repositoryId: $repo, categoryId: $cat, title: $title, body: $body}) { discussion { id url } } }""",
                   repo=data["id"], cat=cat, title=DISCUSSION_TITLE, body=intro(repo))["createDiscussion"]["discussion"]
        found, before = made, None
    else:
        before = None
        for text in [c["body"] for c in reversed(found["comments"]["nodes"])] + [found.get("body") or ""]:
            m = STATUS_RE.search(text or "")
            if m:
                before = m.group(1)
                break
    changed = before is not None and before != status
    lead = ("**Status changed: %s -> %s.**\n\n" % (before, status)) if changed else ""
    gql("""mutation($id: ID!, $body: String!) { addDiscussionComment(input: {discussionId: $id, body: $body}) { comment { id } } }""",
        id=found["id"], body="<!-- security-status: %s -->\n%s%s" % (status, lead, markdown))
    return found["url"], changed


def main():
    repo = os.environ.get("GH_REPO", "dmartsapp/thelb")
    run_url = os.environ.get("RUN_URL", "")
    dry = bool(os.environ.get("DRY_RUN"))
    v = run([GOVULNCHECK, "-version"], check=False).stdout
    tool = " ".join(re.findall(r"(Go: \S+|Scanner: \S+)", v)) or "govulncheck"

    work = tempfile.mkdtemp(prefix="vulncheck-")
    try:
        targets, vulns, imported, errors = check_thelb(work)
        g = gonet_report(work)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    issues, stale, problems = {}, [], []
    if dry:
        print("DRY_RUN: no issues, no Discussion, no Slack.")
    else:
        try:
            issues, stale, problems = file_issues(vulns, run_url)
        except RuntimeError as e:
            problems.append("issues not checked: %s" % e)

    markdown = markdown_report(targets, vulns, imported, errors, issues, stale, problems, g, run_url, tool)

    if not dry:
        try:
            url, changed = update_discussion(repo, status_of(vulns, errors), markdown)
            print("Report added to the discussion: %s%s" % (url, " (status changed)" if changed else ""))
        except (RuntimeError, KeyError, TypeError, ValueError) as e:
            why = str(e)[-300:].replace("\n", " ")
            problems.append("the Security status discussion was not updated: %s" % why)
            print("::warning title=Discussion::not updated: %s" % why)
            markdown += "- the Security status discussion was not updated: %s\n" % why

    print(markdown)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(markdown)

    webhook = os.environ.get("SLACK_WEBHOOK_URL", "")
    if dry:
        pass
    elif webhook:
        try:
            post_slack(webhook, slack_payload(markdown, vulns, errors, g, repo))
            print("Posted the report to Slack.")
        except Exception as e:  # never print the webhook; the report is on the summary page anyway
            print("::warning title=Slack::the report was not posted (%s)" % type(e).__name__)
            problems.append("slack")
    else:
        print("::notice title=Slack::no SLACK_WEBHOOK_URL secret, so the report was not posted")

    return 1 if vulns or errors or problems else 0


if __name__ == "__main__":
    sys.exit(main())
