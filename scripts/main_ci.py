#!/usr/bin/env python3
"""The state of CI and deploys on main, so a red main is seen and handled the same hour.

A failed workflow on main is easy to miss: nobody watches main after a merge, and a failed build job makes the
deploy job of the same run end as "skipped", which looks harmless (2026-12-10: Ember's page check failed on
ludens-playground main and its Pages deploy was skipped for five hours; ludens-engine's android workflow was red on
three main commits in a row). Three ways in, all through `gh api`:

  report   every failed run on main in the last --hours, per repository, and whether the workflow is still red
           (its newest run on main failed) or green again. Exit 1 if any workflow is still red.
               python3 main_ci.py report --repos Hundo1018/ludens-engine,Hundo1018/ludens-playground --hours 24
  watch    wait for every run on main for one commit (the merge commit of a train) to finish; with --rerun, rerun the
           failed jobs of a run once and wait again. Exit 0 green, 1 still red, 2 still running at --timeout-min.
               python3 main_ci.py watch --slug Hundo1018/ludens-engine --sha 0323a86... --rerun
  on-run   for .github/workflows/main-watch.yml, after a workflow run on main completes: a failed run opens (or
           comments on) an issue labelled `main-red` for that workflow, so the owner is notified at once, and its
           failed jobs are rerun once (attempt 1 only); a successful run closes that workflow's open issue.
               python3 main_ci.py on-run --slug "$GITHUB_REPOSITORY" --run-id 123

  --selftest runs the checks of the parts that need no network.
"""
import argparse
import datetime
import json
import re
import subprocess
import sys
import time

MAIN_EVENTS = {"push", "schedule", "workflow_dispatch", "dynamic", "workflow_run", "merge_group"}
BAD = {"failure", "timed_out", "startup_failure", "action_required"}
LABEL = "main-red"


def gh(*args, check=True, data=None):
    p = subprocess.run(["gh", "api", *args], capture_output=True, text=True, check=False, input=data)
    if check and p.returncode != 0:
        raise SystemExit(f"gh api {' '.join(args)} failed:\n{p.stdout}\n{p.stderr}")
    return p


def gh_json(*args):
    out = gh(*args).stdout
    return json.loads(out) if out.strip() else None


def utc(s):
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---------------------------------------------------------------- pure parts (selftest)

def on_main(run):
    return run.get("head_branch") == "main" and run.get("event") in MAIN_EVENTS


def newest_per_workflow(runs):
    """{workflow name: newest completed run on main}; a newer run still in progress does not hide a red one."""
    out = {}
    for r in runs:
        if not on_main(r) or r.get("status") != "completed":
            continue
        name = r["name"]
        if name not in out or utc(r["created_at"]) > utc(out[name]["created_at"]):
            out[name] = r
    return out


def job_summary(jobs):
    """(failed job names, deploy jobs skipped) from a run's jobs."""
    failed = [j["name"] for j in jobs if j.get("conclusion") in BAD or j.get("conclusion") == "cancelled"]
    skipped_deploys = [j["name"] for j in jobs if "deploy" in j["name"].lower() and j.get("conclusion") == "skipped"]
    return failed, skipped_deploys


def classify(runs):
    """Failed runs on main and, per workflow, whether it is still red. Returns (failed runs, red workflow names)."""
    failed = [r for r in runs if on_main(r) and r.get("status") == "completed" and r.get("conclusion") in BAD]
    newest = newest_per_workflow(runs)
    red = sorted(n for n, r in newest.items() if r.get("conclusion") in BAD)
    return failed, red


def issue_title(workflow):
    return f"main CI red: {workflow}"


def named_failures(texts):
    """Job names an issue recorded as failed ("failed: a, b" lines in its body and comments)."""
    names = set()
    for t in texts:
        for m in re.finditer(r"failed: ([^\n`]+)", t or ""):
            names |= {n.strip() for n in m.group(1).split(", ") if n.strip()}
    return names


def unverified(names, jobs):
    """Failed job names that did not pass in this run (skipped, missing or not a success): a green
    run that skipped them (a push that does not run the macOS job, say) does not show they are fixed."""
    passed = {j["name"] for j in jobs if j.get("conclusion") == "success"}
    return sorted(n for n in names if n not in passed)


def selftest():
    def run(i, name, concl, t, event="push", branch="main", status="completed"):
        return {"id": i, "name": name, "conclusion": concl, "created_at": t, "event": event, "head_branch": branch,
                "status": status, "head_sha": f"{i:07d}", "run_attempt": 1}
    runs = [run(1, "pages", "failure", "2026-12-10T01:51:04Z"),
            run(2, "pages", "success", "2026-12-10T07:12:27Z"),
            run(3, "android", "failure", "2026-12-10T00:57:40Z"),
            run(4, "android", "success", "2026-12-10T01:31:14Z"),
            run(5, "android", "failure", "2026-12-10T02:20:38Z"),
            run(6, "android", None, "2026-12-10T03:00:00Z", status="in_progress"),
            run(7, "parity", "failure", "2026-12-10T04:00:00Z", event="pull_request", branch="feature/x"),
            run(8, "features", "cancelled", "2026-12-10T04:00:00Z")]
    failed, red = classify(runs)
    ok = True

    def check(cond, what):
        nonlocal ok
        print(f"  [{'PASS' if cond else 'FAIL'}] {what}")
        ok = ok and cond
    check([r["id"] for r in failed] == [1, 3, 5], "failed runs on main only, pull requests left out")
    check(red == ["android"], "pages is green again; android's newest completed run is red")
    check(newest_per_workflow(runs)["android"]["id"] == 5, "a run still in progress does not hide a red one")
    f, d = job_summary([{"name": "build the page", "conclusion": "failure"},
                        {"name": "deploy to GitHub Pages", "conclusion": "skipped"},
                        {"name": "fresh", "conclusion": "success"}])
    check(f == ["build the page"] and d == ["deploy to GitHub Pages"], "failed jobs and the skipped deploy are named")
    check("cancelled" not in BAD, "a cancelled run (superseded) is not red")
    names = named_failures(["```\nci failure at 5beb526 ...\n      failed: portability (macos-15)\n```",
                            "x\n      failed: gate, checks\n      deploy skipped: d"])
    check(names == {"portability (macos-15)", "gate", "checks"}, "failed job names are read from issue texts")
    push = [{"name": "gate", "conclusion": "success"}, {"name": "checks", "conclusion": "success"},
            {"name": "portability (macos-15)", "conclusion": "skipped"}]
    check(unverified(names, push) == ["portability (macos-15)"], "a green run that skipped the failed job keeps the issue open")
    check(unverified(names, push[:2] + [{"name": "portability (macos-15)", "conclusion": "success"}]) == [],
          "the issue closes once every failed job passed")
    print("main_ci selftest:", "ok" if ok else "FAILED")
    return 0 if ok else 1


# ---------------------------------------------------------------- GitHub

def main_runs(slug, since=None, sha=None, pages=3):
    q = "branch=main&per_page=100"
    if since:
        q += f"&created=>={since.strftime('%Y-%m-%dT%H:%M:%SZ')}"
    if sha:
        q += f"&head_sha={sha}"
    runs = []
    for page in range(1, pages + 1):
        d = gh_json(f"repos/{slug}/actions/runs?{q}&page={page}") or {}
        got = d.get("workflow_runs", [])
        runs += got
        if len(got) < 100:
            break
    return runs


def run_jobs(slug, run_id):
    return (gh_json(f"repos/{slug}/actions/runs/{run_id}/jobs?per_page=100") or {}).get("jobs", [])


def describe(slug, r):
    failed, deploys = job_summary(run_jobs(slug, r["id"]))
    line = (f"{r['name']} {r['conclusion']} at {r['head_sha'][:7]} ({r['created_at']}, attempt {r.get('run_attempt', 1)})"
            f" {r['html_url']}")
    if failed:
        line += f"\n      failed: {', '.join(failed)}"
    if deploys:
        line += f"\n      deploy skipped: {', '.join(deploys)}"
    return line


def report(a):
    since = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=a.hours)
    out, any_red = {}, False
    for slug in a.repos.split(","):
        runs = main_runs(slug, since=since)
        failed, red = classify(runs)
        any_red = any_red or bool(red)
        out[slug] = {"failed": [r["html_url"] for r in failed], "still_red": red}
        print(f"== {slug}: {len(runs)} runs on main since {since:%Y-%m-%d %H:%M} UTC, {len(failed)} failed, "
              f"still red: {', '.join(red) or 'none'}")
        for r in failed:
            print("   ", describe(slug, r))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(out, f, indent=1)
    return 1 if any_red else 0


def watch(a):
    """Wait for the runs of one main commit; rerun failed jobs once with --rerun."""
    if len(a.sha) < 40:  # the runs API matches head_sha on the full hash only
        a.sha = gh_json(f"repos/{a.slug}/commits/{a.sha}")["sha"]
    end = time.time() + a.timeout_min * 60
    rerun = set()
    appear_by = time.time() + 180  # runs appear a few seconds after the push; give them three minutes
    while True:
        runs = [r for r in main_runs(a.slug, sha=a.sha, pages=1) if on_main(r)]
        if not runs and time.time() < appear_by:
            time.sleep(15)
            continue
        if not runs:
            print(f"{a.slug} {a.sha[:7]}: no workflow run on main for this commit after 3 min")
            return 2
        latest = {}
        for r in runs:  # one entry per workflow: its newest attempt
            if r["name"] not in latest or r["id"] > latest[r["name"]]["id"]:
                latest[r["name"]] = r
        running = [r for r in latest.values() if r["status"] != "completed"]
        red = [r for r in latest.values() if r["status"] == "completed" and r["conclusion"] in BAD]
        if not running:
            todo = [r for r in red if a.rerun and r["id"] not in rerun and r.get("run_attempt", 1) == 1]
            if not todo:
                break
            for r in todo:
                print("rerun failed jobs:", describe(a.slug, r))
                gh(f"repos/{a.slug}/actions/runs/{r['id']}/rerun-failed-jobs", "-X", "POST")
                rerun.add(r["id"])
            time.sleep(30)
            continue
        if time.time() > end:
            print(f"{a.slug} {a.sha[:7]}: still running after {a.timeout_min} min:",
                  ", ".join(r["name"] for r in running))
            return 2
        time.sleep(a.poll_s)
    print(f"{a.slug} {a.sha[:7]}: {len(latest)} workflows, {len(red)} red")
    for r in red:
        print("   ", describe(a.slug, r))
    return 1 if red else 0


def find_issue(slug, workflow):
    issues = gh_json(f"repos/{slug}/issues?state=open&labels={LABEL}&per_page=100") or []
    for i in issues:
        if i["title"] == issue_title(workflow):
            return i
    return None


def ensure_label(slug):
    gh(f"repos/{slug}/labels", "-X", "POST", "-f", f"name={LABEL}", "-f", "color=d73a4a",
       "-f", "description=A workflow on main failed (scripts/main_ci.py on-run)", check=False)


def on_run(a):
    r = gh_json(f"repos/{a.slug}/actions/runs/{a.run_id}")
    if not on_main(r) or r["status"] != "completed":
        print("not a completed run on main; nothing to do")
        return 0
    issue = find_issue(a.slug, r["name"])
    if r["conclusion"] == "success":
        if issue:
            texts = [issue.get("body") or ""] + [c["body"] for c in
                                                 gh_json(f"repos/{a.slug}/issues/{issue['number']}/comments?per_page=100") or []]
            left = unverified(named_failures(texts), run_jobs(a.slug, r["id"]))
            if left:
                print(f"#{issue['number']} stays open: {', '.join(left)} did not pass in this run")
                return 0
            gh(f"repos/{a.slug}/issues/{issue['number']}/comments", "-X", "POST",
               "-f", f"body=Green again: {r['html_url']} ({r['head_sha'][:7]}, attempt {r.get('run_attempt', 1)}).")
            gh(f"repos/{a.slug}/issues/{issue['number']}", "-X", "PATCH", "-f", "state=closed")
            print(f"closed #{issue['number']}")
        return 0
    if r["conclusion"] not in BAD:
        print(f"{r['name']} {r['conclusion']}: nothing to do")
        return 0
    attempt = r.get("run_attempt", 1)
    text = describe(a.slug, r)
    if attempt == 1:
        gh(f"repos/{a.slug}/actions/runs/{r['id']}/rerun-failed-jobs", "-X", "POST", check=False)
        text += "\n\nThe failed jobs were rerun once (attempt 2). A second failure is not rerun again: find the cause."
    else:
        text += "\n\nThis was a rerun and it failed again: not rerun again."
    body = "```\n" + text + "\n```"
    if issue:
        gh(f"repos/{a.slug}/issues/{issue['number']}/comments", "-X", "POST", "-f", f"body={body}")
        print(f"commented on #{issue['number']}")
    else:
        ensure_label(a.slug)
        i = gh_json(f"repos/{a.slug}/issues", "-X", "POST", "-f", f"title={issue_title(r['name'])}",
                    "-f", f"body={body}\n\nOpened by `scripts/main_ci.py on-run`; closed when {r['name']} is green "
                          "on main again.", "-f", f"labels[]={LABEL}")
        print(f"opened #{i['number']}")
    return 0


def main():
    if "--selftest" in sys.argv:
        return selftest()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("report")
    p.add_argument("--repos", required=True, help="comma-separated owner/name")
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--json", help="also write the result here")
    w = sub.add_parser("watch")
    w.add_argument("--slug", required=True)
    w.add_argument("--sha", required=True)
    w.add_argument("--rerun", action="store_true", help="rerun a failed run's failed jobs once")
    w.add_argument("--timeout-min", type=float, default=90)
    w.add_argument("--poll-s", type=float, default=60)
    o = sub.add_parser("on-run")
    o.add_argument("--slug", required=True)
    o.add_argument("--run-id", required=True)
    a = ap.parse_args()
    return {"report": report, "watch": watch, "on-run": on_run}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
