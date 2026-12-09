"""Insygna packaging for PR-Agent: poll GitHub for pull requests and review each one with the PR-Agent CLI.

PR-Agent itself is not changed. This loop is the only addition: every POLL_SECONDS it lists the open
pull requests of each repository in REPOS and runs, once per new head commit,

    python pr_agent/cli.py --pr_url <url> review

in its own process. One run is one unit of work (one reviewed pull request at one commit).

Why polling: the platform puts an agent's public address behind single sign-on, so a GitHub webhook
cannot reach it, and PR-Agent's own github_polling server answers only @mentions. Polling needs no
inbound path and no GitHub App, only a token that can read the repositories and comment on them.

A small HTTP server on PORT answers GET /healthz (readiness) and GET / (the loop's state as JSON).
Standard library only.
"""

import datetime as dt
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API = os.environ.get("GITHUB_API", "https://api.github.com").rstrip("/")
REPOS = [r.strip() for r in os.environ.get("REPOS", "").split(",") if r.strip()]
POLL_SECONDS = max(15, int(os.environ.get("POLL_SECONDS", "60")))
COMMAND = os.environ.get("PR_AGENT_COMMAND", "review").split()
RUN_TIMEOUT = int(os.environ.get("RUN_TIMEOUT_SECONDS", "900"))
REVIEW_DRAFTS = os.environ.get("REVIEW_DRAFTS", "false").lower() == "true"
PORT = int(os.environ.get("PORT", "8080"))
REVIEW_MARKER = "## PR Reviewer Guide"
DEFAULT_MODEL = "claude-haiku-4-5-20251001"

state = {
    "started_at": None,
    "repos": REPOS,
    "last_poll_at": None,
    "last_poll_error": None,
    "running": None,
    "units": [],  # the last 50 runs, newest last
}
seen = {}  # pr html_url -> head sha already reviewed
lock = threading.Lock()


def log(event, **fields):
    print(json.dumps({"ts": now(), "event": event, **fields}), flush=True)


def now():
    return dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")


def github_token():
    return os.environ.get("GITHUB_TOKEN", "")


def gh(path):
    """GET a GitHub API path and return (json, next_url)."""
    req = urllib.request.Request(path if path.startswith("http") else API + path, headers={
        "Authorization": f"Bearer {github_token()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "insygna-pr-agent-poller",
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read().decode())
        nxt = None
        for part in (resp.headers.get("Link") or "").split(","):
            if 'rel="next"' in part:
                nxt = part[part.find("<") + 1:part.find(">")]
        return body, nxt


def gh_all(path):
    items, url = [], path
    while url:
        page, url = gh(url)
        items.extend(page)
    return items


def already_reviewed(login, repo, pr):
    """At start-up: was this head commit reviewed before the restart? A review comment of ours
    edited after the head commit was committed is taken as yes."""
    try:
        commit, _ = gh(f"/repos/{repo}/commits/{pr['head']['sha']}")
        committed = commit["commit"]["committer"]["date"]
        for c in gh_all(f"/repos/{repo}/issues/{pr['number']}/comments?per_page=100"):
            if (c.get("user") or {}).get("login") == login and (c.get("body") or "").lstrip().startswith(REVIEW_MARKER):
                if c["updated_at"] >= committed:
                    return True
    except Exception as e:  # unknown: review it rather than skip it
        log("startup_check_failed", repo=repo, pr=pr["number"], error=str(e))
    return False


def review(repo, pr):
    url, sha = pr["html_url"], pr["head"]["sha"]
    unit = {"repo": repo, "pr": pr["number"], "pr_url": url, "head_sha": sha, "started_at": now()}
    with lock:
        state["running"] = unit
    log("unit_started", **unit)
    t0 = time.monotonic()
    try:
        proc = subprocess.run([sys.executable, "pr_agent/cli.py", f"--pr_url={url}", *COMMAND],
                              cwd="/app", timeout=RUN_TIMEOUT)
        unit["exit_code"] = proc.returncode
    except subprocess.TimeoutExpired:
        unit["exit_code"] = None
        unit["error"] = f"timed out after {RUN_TIMEOUT} s"
    unit["finished_at"] = now()
    unit["seconds"] = round(time.monotonic() - t0, 1)
    log("unit_finished", **unit)
    with lock:
        state["running"] = None
        state["units"] = (state["units"] + [unit])[-50:]
    seen[url] = sha


def poll(login, first):
    for repo in REPOS:
        for pr in gh_all(f"/repos/{repo}/pulls?state=open&per_page=100"):
            if pr.get("draft") and not REVIEW_DRAFTS:
                continue
            url, sha = pr["html_url"], pr["head"]["sha"]
            if seen.get(url) == sha:
                continue
            if first and already_reviewed(login, repo, pr):
                seen[url] = sha
                log("skipped_already_reviewed", repo=repo, pr=pr["number"], head_sha=sha)
                continue
            review(repo, pr)


def loop():
    login, first = None, True
    while True:
        try:
            if not github_token():
                raise RuntimeError("GITHUB_TOKEN is not set")
            if login is None:
                login = gh("/user")[0]["login"]
            poll(login, first)
            first = False
            with lock:
                state["last_poll_at"], state["last_poll_error"] = now(), None
        except Exception as e:  # keep polling whatever went wrong; the error is on / and in the log
            with lock:
                state["last_poll_at"], state["last_poll_error"] = now(), str(e)
            log("poll_failed", error=str(e))
        time.sleep(POLL_SECONDS)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            body, code = b"ok", 200
        elif self.path in ("/", "/status"):
            with lock:
                body, code = json.dumps(state, indent=2).encode(), 200
        else:
            body, code = b"not found", 404
        self.send_response(code)
        self.send_header("Content-Type", "application/json" if code == 200 and self.path != "/healthz" else "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    # PR-Agent reads its settings from the environment as SECTION__KEY (Dynaconf); the platform delivers
    # the two secrets under their ordinary names.
    os.environ.setdefault("GITHUB__USER_TOKEN", github_token())
    os.environ.setdefault("GITHUB__DEPLOYMENT_TYPE", "user")
    # The model comes from PR_AGENT_MODEL (the platform's model choice, e.g. claude-haiku-4-5-20251001);
    # PR-Agent wants LiteLLM's provider prefix on it. An explicit CONFIG__MODEL wins.
    model = os.environ.get("PR_AGENT_MODEL", "").strip() or DEFAULT_MODEL
    os.environ.setdefault("CONFIG__MODEL", model if "/" in model else f"anthropic/{model}")
    os.environ.setdefault("CONFIG__FALLBACK_MODELS", "[]")
    if os.environ.get("ANTHROPIC_API_KEY"):
        os.environ.setdefault("ANTHROPIC__KEY", os.environ["ANTHROPIC_API_KEY"])
    state["started_at"] = now()
    log("started", repos=REPOS, poll_seconds=POLL_SECONDS, command=COMMAND, model=os.environ["CONFIG__MODEL"])
    threading.Thread(target=loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
