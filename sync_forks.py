"""Fork sync agent: keeps every fork you own up to date with its upstream.

Inspect -> act -> verify -> report:
  1. Inspect: list your forks and check how far each is behind upstream.
  2. Act: ask GitHub to merge upstream into each fork's default branch.
  3. Verify: re-check that each synced fork is no longer behind.
  4. Report: write a job summary, and open (or close) a tracking issue
     for forks that need a human, such as merge conflicts.

Standard library only. Configuration comes from environment variables:
  GH_TOKEN      token with Contents + Workflows write on your forks (required)
  DRY_RUN       "true" to inspect and report without syncing
  EXCLUDE       comma-separated repo names to skip
  REPORT_REPO   owner/name to file the tracking issue in (optional)
  VERIFY_TRIES  times to re-check a synced fork before flagging it (default 3)
  VERIFY_DELAY  seconds between those re-checks (default 5)
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
TOKEN = os.environ.get("GH_TOKEN", "")
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() == "true"
EXCLUDE = {n.strip().lower() for n in os.environ.get("EXCLUDE", "").split(",") if n.strip()}
REPORT_REPO = os.environ.get("REPORT_REPO", "")
ISSUE_TITLE = "Fork sync: forks need attention"
VERIFY_TRIES = max(1, int(os.environ.get("VERIFY_TRIES", "3")))
VERIFY_DELAY = float(os.environ.get("VERIFY_DELAY", "5"))
HTTP_TIMEOUT = 30
HTTP_RETRIES = 3


def api(method, path, body=None):
    """Call the GitHub API. Retries network errors and 5xx; returns (status, payload, headers)."""
    req = urllib.request.Request(
        path if path.startswith("http") else API + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    for attempt in range(HTTP_RETRIES):
        last = attempt == HTTP_RETRIES - 1
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                data = resp.read()
                return resp.status, json.loads(data) if data else {}, resp.headers
        except urllib.error.HTTPError as e:
            data = e.read()
            try:
                payload = json.loads(data) if data else {}
            except ValueError:
                payload = {"message": data.decode(errors="replace")}
            if e.code >= 500 and not last:
                time.sleep(2 ** attempt)
                continue
            return e.code, payload, e.headers
        except (urllib.error.URLError, TimeoutError) as e:
            if last:
                return 0, {"message": f"network error: {e}"}, {}
            time.sleep(2 ** attempt)
    return 0, {"message": "unreachable"}, {}


def list_forks():
    forks, url = [], "/user/repos?affiliation=owner&per_page=100"
    while url:
        status, page, headers = api("GET", url)
        if status != 200:
            sys.exit(f"Could not list repos ({status}): {page.get('message')}")
        forks += [r for r in page if r["fork"] and not r["archived"]]
        url = next(
            (p.split(";")[0].strip(" <>") for p in (headers.get("Link") or "").split(",") if 'rel="next"' in p),
            None,
        )
    return [f for f in forks if f["name"].lower() not in EXCLUDE]


def upstream_branch(fork, parent):
    """Upstream branch the fork's default branch tracks.

    GitHub's merge-upstream syncs from the upstream branch with the same name, so compare
    against that one. Only fall back to upstream's default if that branch doesn't exist.

    A renamed branch still answers under its old name (GitHub redirects to the new one),
    but compare does not follow that redirect. So the branch only counts as existing if
    the name that comes back is the one asked for.
    """
    branch = fork["default_branch"]
    if branch == parent["default_branch"]:
        return branch
    status, found, _ = api("GET", f"/repos/{parent['full_name']}/branches/{urllib.parse.quote(branch, safe='')}")
    exists = status == 200 and found.get("name") == branch
    return branch if exists else parent["default_branch"]


def behind_by(fork):
    """Return (commits behind or None, parent repo or None, upstream branch compared, reason if unknown)."""
    status, repo, _ = api("GET", f"/repos/{fork['full_name']}")
    parent = repo.get("parent") if status == 200 else None
    if not parent:
        return None, None, None, "upstream not found (deleted or private)"
    target = upstream_branch(fork, parent)
    # compare/BASE...HEAD: ahead_by counts upstream commits the fork doesn't have yet.
    fork_branch = f"{fork['owner']['login']}:{fork['default_branch']}"
    status, cmp, _ = api("GET", f"/repos/{parent['full_name']}/compare/{fork_branch}...{target}")
    if status != 200:
        return None, parent, target, f"compare failed ({status}: {cmp.get('message', '')})"
    return cmp.get("ahead_by"), parent, target, None


def verify(fork):
    """Re-check a just-synced fork, allowing for GitHub's compare cache to catch up."""
    after, reason = None, None
    for attempt in range(VERIFY_TRIES):
        if attempt:
            time.sleep(VERIFY_DELAY)
        after, _, _, reason = behind_by(fork)
        if after == 0:
            return 0, None
    return after, reason


def sync(fork):
    status, body, _ = api("POST", f"/repos/{fork['full_name']}/merge-upstream", {"branch": fork["default_branch"]})
    if status == 200:
        return "synced", body
    if status == 409:
        return "conflict", body.get("message", "merge conflict")
    return "error", f"{status}: {body.get('message', '')}"


def file_report(needs_attention):
    if not REPORT_REPO:
        return
    status, issues, _ = api("GET", f"/repos/{REPORT_REPO}/issues?state=open&per_page=100")
    existing = next((i for i in issues if i["title"] == ISSUE_TITLE), None) if status == 200 else None
    if needs_attention:
        body = "These forks could not be synced automatically and need a look:\n\n" + "\n".join(
            f"- [{name}](https://github.com/{name}): {why}" for name, why in needs_attention
        )
        if existing:
            api("PATCH", f"/repos/{REPORT_REPO}/issues/{existing['number']}", {"body": body})
        else:
            api("POST", f"/repos/{REPORT_REPO}/issues", {"title": ISSUE_TITLE, "body": body})
    elif existing:
        api("PATCH", f"/repos/{REPORT_REPO}/issues/{existing['number']}", {"state": "closed"})


def main():
    if not TOKEN:
        sys.exit("GH_TOKEN is not set.")
    forks = list_forks()
    rows, needs_attention = [], []
    counts = {"up to date": 0, "synced": 0, "would sync": 0, "needs attention": 0}

    def flag(name, detail):
        rows.append((name, "needs attention", detail))
        needs_attention.append((name, detail))
        counts["needs attention"] += 1

    for fork in forks:
        name = fork["full_name"]
        behind, parent, target, reason = behind_by(fork)
        if parent is None:
            flag(name, reason)
            continue
        if behind == 0:
            counts["up to date"] += 1
            continue
        branch_note = (
            f"upstream has no '{fork['default_branch']}' branch, compared against its default '{target}'"
            if target != fork["default_branch"]
            else ""
        )
        detail = f"{behind} commits behind" if behind is not None else f"behind count unknown, {reason}"
        if DRY_RUN:
            rows.append((name, "would sync", "; ".join(filter(None, [detail, branch_note]))))
            counts["would sync"] += 1
            continue

        result, info = sync(fork)
        if result != "synced":
            flag(name, "; ".join(filter(None, [info, branch_note])))
            continue

        merge_type = info.get("merge_type") or "none"
        if merge_type == "none" and behind is None:
            # Compare couldn't give a count, and GitHub says there is nothing to merge.
            rows.append((name, "up to date", f"{reason}; merge-upstream reports nothing to merge"))
            counts["up to date"] += 1
            continue

        after, after_reason = verify(fork)
        if after == 0:
            rows.append((name, "synced", f"{detail}, {merge_type}, verified"))
            counts["synced"] += 1
            continue

        still = f"still {after} behind" if after is not None else f"could not verify ({after_reason})"
        base = info.get("base_branch")
        flag(
            name,
            "; ".join(filter(None, [
                f"sync returned {merge_type} but {still}",
                f"merged from {base}" if base else "",
                branch_note,
            ])),
        )

    mode = "DRY RUN" if DRY_RUN else "LIVE"
    summary = [f"## Fork sync ({mode})", "", f"Checked **{len(forks)}** forks.", ""]
    summary += [f"- {k}: **{v}**" for k, v in counts.items() if v]
    if rows:
        summary += ["", "| Fork | Result | Details |", "|---|---|---|"]
        summary += [f"| {n} | {r} | {d} |" for n, r, d in rows]
    text = "\n".join(summary)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")

    if not DRY_RUN:
        file_report(needs_attention)


if __name__ == "__main__":
    main()
