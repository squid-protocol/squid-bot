#!/usr/bin/env python3
"""Fleet CI report: what an agent fleet costs and congests in GitHub Actions, per unit of output.

Counted exactly (GitHub API):
  merged PRs per day      GraphQL search, each PR classed agent / automation / other (see classify_pr)
  Actions runs per day     actions/runs?created=DAY, total and per conclusion
  bot workflow runs        per configured bot workflow (an orchestrator's own bookkeeping), if any
  CI changes merged        PR merges to the default branch that touched .github/workflows (chart markers)
  open PRs right now       search API
Sampled (about --sample-runs runs a day, spread over the day; labelled "sampled" / "est." wherever shown):
  job queue wait           job created -> picked up by a runner, median and p90
  runner minutes           mean job minutes per run x the day's runs, split by workflow and by origin
                           (agent PR / other PR / automation PR / default branch and schedules)

History accumulates in <out>/metrics.json: a finished day is fetched once, the last REFRESH_DAYS days are
re-fetched on every run, and older days get the sampled detail a few per run (--detail-backfill).
Writes <out>/dashboard.svg (light/dark) and, with --summary, a Markdown report (the Action points it at
$GITHUB_STEP_SUMMARY). Needs `gh`, authenticated or with GH_TOKEN set.

Usage:
    python fleet_report.py --repo owner/repo [--out dashboard] [--summary report.md]
    python fleet_report.py --render-only --out dashboard     # redraw from metrics.json
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import random
import re
import subprocess
import statistics
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape

REFRESH_DAYS = 3  # today, yesterday and the day before can still change
# Owner 2026-12-05: Nov 28's "100% of runs failed" was ONE judged run (the fleet was stopped: 5 runs that day, 4 of them
# the bot's own), and it stretched the Efficiency panel to 100%. A day with fewer judged runs is no rate: it neither
# joins the line nor sets the axis, and is marked at the top with its count instead.
FAILED_MIN_RUNS = 20
OUTCOMES = ("success", "failure", "cancelled", "skipped")
DETAIL_BACKFILL = 4  # older days missing the sampled detail, filled a few per run (API budget)
# Runner time, 2026-10-24 rework. A fixed 24 runs a day, from page 1 of four 6-hour windows, was mostly noise: run cost
# is heavy-tailed (gitgalaxy 2026-10-23: median 0.5 runner-min, the top 5% of runs carry 58% of the minutes, CV 3.5), so
# 24 runs put the day anywhere in 124-1,088 h (the pool's ceiling was 480), and page 1 only covers the last minutes of
# each window. Now: a FRACTION of the day's runs, stratified by workflow across the whole day, priced with a ratio
# estimator on each run's wall time (known for every run from the listing), with a 95% interval; and, when an
# occupancy sampler runs, runner hours from time-sampled running jobs, which cannot exceed the pool.
EST_METHOD = "ratio-v2"
OCC_FILE = "occupancy.jsonl"  # one reading per line, appended by --occupancy-sample (the occupancy workflow)
# Readings from before the sampler covered a day, read as well as OCC_FILE and never written here: an orchestrator's own
# per-tick job counts (owner 2026-10-30; within 0.13 jobs of the sampler on average over 299 paired readings).
OCC_BACKFILL_FILE = "occupancy_backfill.jsonl"
# Runner time measured from every job's own start and end (scripts/backfill_exact_runner_time.py, 2026-10-31), read as
# well and never written here. A day in it is measured, not sampled or read off the pool: it comes first. Its per-minute
# counts also correct the readings taken before 2026-10-31, which left out jobs running inside runs GitHub still lists
# as `queued` (14.75 read while 19.25 ran).
EXACT_FILE = "runner_exact.json"
WAITING_RUNS = 10  # a queue this long means work is waiting, so a free runner should be in use
OCC_MAX_GAP_MIN = 45  # readings further apart than this leave the gap uncovered
OCC_MIN_COVERAGE = 0.75  # a day's occupancy figure is used when its readings cover this share of the day
OCC_KEEP_DAYS = 35
SAMPLE_KEEP_DAYS = 14  # per-run sample detail kept this long (later days keep only their estimates)
# a day's detail fields that come from the run sample (the rest are exact counts, re-read on every refresh)
SAMPLE_KEYS = ("wait_median", "wait_p90", "est_method", "runner_min_est", "runner_min_ci", "sampled_runs",
               "sampled_min_by_workflow", "sampled_min_by_origin", "sample")
DEFAULT_AGENT_PREFIXES = "claude/,codex/,copilot/,cursor/,devin/"
DEFAULT_AGENT_MARKERS = (r"Generated with \[?Claude Code|Co-Authored-By: Claude|Co-authored-by: Copilot|"
                         r"agy-authored|Devin AI|Cursor Agent|OpenAI Codex|Gemini CLI")
CLASSES = ("bot", "agent", "other", "automation")
SHOW_BEFORE = 14  # days before the bot started kept on the charts and used as its "before" baseline
MAX_DAYS = 366  # a safety bound only: the left edge is pinned to the bot start (shown_days), it never slides


def _csv(s: str) -> list[str]:
    return [x.strip() for x in s.split(",") if x.strip()]


def _events(s: str) -> list[tuple[str, str]]:
    """'2026-10-10: shepherd on; 2026-10-12: paused' -> [(day, label), ...]"""
    out = []
    for item in s.split(";"):
        day, _, label = item.partition(":")
        if day.strip() and label.strip():
            out.append((day.strip(), label.strip()))
    return out


def _pool_changes(s: str) -> list[tuple[str, int]]:
    """'2026-11-22: 40; 2027-02-01: 60' -> [(day, runners), ...] sorted by day"""
    out = []
    for day, label in _events(s):
        out.append((day, int(label)))
    return sorted(out)


def pool_on(cfg: "Config", day: str) -> int | None:
    """The runner limit in force on `day`: the base --runner-pool, replaced by each change dated on or before it."""
    pool = cfg.runner_pool
    for changed, runners in cfg.pool_changes:
        if changed <= day:
            pool = runners
    return pool


@dataclass
class Config:
    repo: str
    title: str = ""
    bot_workflows: list[str] = field(default_factory=list)
    agent_prefixes: list[str] = field(default_factory=lambda: _csv(DEFAULT_AGENT_PREFIXES))
    agent_markers: str = DEFAULT_AGENT_MARKERS
    sample_fraction: float = 0.05  # share of the day's completed runs measured (so precision holds as volume grows)
    sample_min: int = 30  # ...but never fewer runs than this
    sample_budget: int = 400  # new run lookups per invocation, across all days (API budget); the rest come next run
    runner_pool: int | None = None  # concurrent runners available; a day's estimate above pool x 24 h is flagged
    pool_changes: list[tuple[str, int]] = field(default_factory=list)  # (day, runners) from that UTC day on (a plan upgrade)
    bot_prefixes: list[str] = field(default_factory=list)
    bot_name: str = "bot"
    bot_start: str = ""
    events: list[tuple[str, str]] = field(default_factory=list)
    cost_max: float | None = None  # top of the cost-per-PR axis; days above it are drawn at the top and marked
    red_main_label: str = ""  # the issue label a main-watch workflow opens when a check fails on main (change failure)
    # "org": merged PRs of every repository of the owner (owner 2026-11-13: runner time is counted across all of them,
    # since they share the pool, so the PRs it is divided by must be too); "repo": `repo` only
    merged_scope: str = "org"

    @property
    def heading(self) -> str:
        return self.title or f"{self.repo}: CI activity"


# ---------------------------------------------------------------- GitHub API

def _gh(cmd: list[str], tries: int = 3) -> str:
    """Runs a gh call, retrying transient failures (a 5xx or a dropped connection) with a short backoff."""
    for attempt in range(tries):
        out = subprocess.run(cmd, capture_output=True, text=True)
        if out.returncode == 0:
            return out.stdout
        if attempt < tries - 1:
            time.sleep(2 * 3 ** attempt)
    raise RuntimeError(f"{' '.join(cmd[:3])} {cmd[-1][:120]} failed: {out.stderr.strip()[:200]}")


def gh_json(path: str):
    return json.loads(_gh(["gh", "api", "-H", "Accept: application/vnd.github+json", path]))


def gh_count(path: str) -> int:
    return int(gh_json(path)["total_count"])


def gh_graphql(query: str, **variables: str) -> dict:
    cmd = ["gh", "api", "graphql"]
    for k, v in variables.items():
        cmd += ["-f", f"{k}={v}"]
    return json.loads(_gh(cmd + ["-f", f"query={query}"]))["data"]


def _iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else 0.0


# ---------------------------------------------------------------- classification

def classify_pr(pr: dict, cfg: Config) -> str:
    """bot: one of the bot's own branch prefixes (the orchestrator this dashboard follows); agent: an agent branch
    prefix or an agent marker in the body; automation: any other bot account (dependabot, renovate, release bots);
    other: everything else (people, or agents that leave no trace)."""
    branch = pr.get("headRefName") or ""
    if any(branch.startswith(p) for p in cfg.bot_prefixes):
        return "bot"
    if any(branch.startswith(p) for p in cfg.agent_prefixes):
        return "agent"
    if cfg.agent_markers and re.search(cfg.agent_markers, pr.get("bodyText") or "", re.I):
        return "agent"
    author = pr.get("author") or {}
    if author.get("__typename") == "Bot" or str(author.get("login", "")).endswith("[bot]"):
        return "automation"
    return "other"


SEARCH_PRS = """query($q: String!, $after: String) {
  search(query: $q, type: ISSUE, first: 100, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest { number headRefName bodyText author { login __typename } repository { nameWithOwner } } }
  }
}"""


MERGED_BACKFILL = 20  # older days recounted under a new merged-scope each run (one search query a day), newest first


def merged_prs(repo: str, day: str, scope: str = "repo") -> list[dict]:
    """The PRs merged that day in `repo`, or (scope "org") in every repository of its owner the token can see.
    `user:` matches an organization's repositories as well as a user's."""
    where = f"user:{repo.split('/')[0]}" if scope == "org" else f"repo:{repo}"
    prs, after = [], None
    while True:
        vars_ = {"q": f"{where} is:pr is:merged merged:{day}"}
        if after:
            vars_["after"] = after
        s = gh_graphql(SEARCH_PRS, **vars_)["search"]
        prs += [n for n in s["nodes"] if n]
        if not s["pageInfo"]["hasNextPage"]:
            return prs
        after = s["pageInfo"]["endCursor"]


def merged_counts(repo: str, day: str, cfg: Config) -> dict:
    prs = merged_prs(repo, day, cfg.merged_scope)
    c = Counter(classify_pr(p, cfg) for p in prs)
    out = {"merged": sum(c.values()), "merged_by_class": {k: c.get(k, 0) for k in CLASSES}, "merged_scope": cfg.merged_scope}
    if cfg.merged_scope == "org":
        by_repo = Counter((p.get("repository") or {}).get("nameWithOwner") or repo for p in prs)
        out["merged_by_repo"] = dict(by_repo.most_common())
    return out


def merged_stale(row: dict, cfg: Config | None) -> bool:
    """The day's merged count is of `repo` alone while the report now counts the owner's repositories: not yet recounted."""
    return bool(cfg) and cfg.merged_scope == "org" and row.get("merged_scope", "repo") != "org"


class RunOrigin:
    """Which kind of PR a workflow run worked for: one PR lookup per PR number, cached for the whole collect."""

    def __init__(self, repo: str, cfg: Config):
        self.repo, self.cfg, self.cache = repo, cfg, {}
        self.owner = repo.split("/")[0]
        self.default_branch = gh_json(f"repos/{repo}")["default_branch"]

    def _classify(self, p: dict) -> str:
        return classify_pr({"headRefName": p["head"]["ref"], "bodyText": p.get("body") or "",
                            "author": {"login": p["user"]["login"],
                                       "__typename": "Bot" if p["user"]["type"] == "Bot" else "User"}}, self.cfg)

    def __call__(self, run: dict) -> str:
        branch = run.get("head_branch") or ""
        if branch == self.default_branch or run.get("event") in ("schedule", "dynamic") or branch.startswith("gh-pages"):
            return "main"
        prs = run.get("pull_requests") or []
        # GitHub often leaves pull_requests empty even on PR runs: then find the PR by its head branch
        key = f"#{prs[0]['number']}" if prs else f"branch:{branch}"
        if key not in self.cache:
            if prs:
                found = [gh_json(f"repos/{self.repo}/pulls/{prs[0]['number']}")]
            else:
                found = gh_json(f"repos/{self.repo}/pulls?head={self.owner}:{branch}&state=all&per_page=1")
            self.cache[key] = self._classify(found[0]) if found else classify_pr({"headRefName": branch}, self.cfg)
        return self.cache[key]


# ---------------------------------------------------------------- fetching

def bot_workflow_ids(repo: str, cfg: Config) -> dict[str, int]:
    if not cfg.bot_workflows:
        return {}
    wfs = gh_json(f"repos/{repo}/actions/workflows?per_page=100")["workflows"]
    return {w["name"]: w["id"] for w in wfs if w["name"] in cfg.bot_workflows}


LIST_CAP = 1000  # a run listing stops here, whatever total_count says
COUNT_CAP = 2500  # a run listing's total_count stops here
MIN_WINDOW_S = 300  # windows are split no finer than this


def _span(day: str, start_s: int, end_s: int) -> str:
    """created= range for [start_s, end_s) seconds into the UTC day."""
    t0 = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    fmt = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    return f"{fmt(t0 + timedelta(seconds=start_s))}..{fmt(t0 + timedelta(seconds=end_s - 1))}"


def _halves(start_s: int, end_s: int) -> list[tuple[int, int]]:
    mid = (start_s + end_s) // 2
    return [(start_s, mid), (mid, end_s)]


def day_runs(repo: str, day: str) -> list[dict]:
    """Every workflow run created on the day. A listing stops at 1,000 runs, so each 2-hour window whose total_count
    reaches that is split in half until it doesn't (on 2026-10-24, six 2-hour windows passed 1,000 and about 1,000
    runs were silently missing)."""
    out = []
    todo = [(h * 3600, (h + 2) * 3600) for h in range(0, 24, 2)]
    while todo:
        start_s, end_s = todo.pop(0)
        span = _span(day, start_s, end_s)
        first = gh_json(f"repos/{repo}/actions/runs?created={span}&per_page=100&page=1")
        if first.get("total_count", 0) >= LIST_CAP and end_s - start_s > MIN_WINDOW_S:
            todo[:0] = _halves(start_s, end_s)
            continue
        runs = first["workflow_runs"]
        out += runs
        page = 1
        while len(runs) == 100 and page < LIST_CAP // 100:
            page += 1
            runs = gh_json(f"repos/{repo}/actions/runs?created={span}&per_page=100&page={page}")["workflow_runs"]
            out += runs
    return out


def rerun_counts(repo: str, day: str, runs: list[dict] | None = None) -> dict:
    """Exact: the day's runs that were rerun (run_attempt > 1) and how their latest attempt ended, per workflow.
    A rerun that failed again usually retried a real failure; one that passed was a flake or an outage."""
    by_wf: dict[str, list[int]] = {}
    attempts = 0
    for r in day_runs(repo, day) if runs is None else runs:
        if (r.get("run_attempt") or 1) > 1 and r.get("status") == "completed":
            attempts += r["run_attempt"] - 1
            c = by_wf.setdefault(r["name"], [0, 0, 0])
            c[{"success": 0, "failure": 1}.get(r.get("conclusion"), 2)] += 1
    return {"runs": sum(sum(c) for c in by_wf.values()), "attempts": attempts,
            "passed": sum(c[0] for c in by_wf.values()), "failed_again": sum(c[1] for c in by_wf.values()),
            "by_workflow": by_wf}


def minutes_saved(runs: list[dict], skip: set[str]) -> dict:
    """Estimated run minutes that early cancellation saved, in run wall time (start to finish). A cancelled run would
    have taken about as long as the day's median successful run of the same workflow; what it saved is that minus what
    it ran. Workflows in `skip` (an orchestrator's bookkeeping) are left out of both sides. Cancelled runs of a workflow
    with no successful run that day can't be priced and are counted as `unpriced`."""
    def wall(r: dict) -> float:
        return max(0.0, (_iso(r["updated_at"]) - _iso(r["run_started_at"])).total_seconds() / 60)
    done = [r for r in runs if r.get("status") == "completed" and r.get("conclusion") != "skipped"
            and r.get("run_started_at") and r.get("updated_at") and r.get("name") not in skip]
    full: dict[str, list[float]] = {}
    for r in done:
        if r.get("conclusion") == "success":
            full.setdefault(r["name"], []).append(wall(r))
    saved, unpriced, cancelled = 0.0, 0, 0
    for r in done:
        if r.get("conclusion") == "cancelled":
            cancelled += 1
            if r["name"] in full:
                saved += max(0.0, _pct(full[r["name"]], 0.5) - wall(r))
            else:
                unpriced += 1
    return {"wall_min": round(sum(wall(r) for r in done)), "saved_min_est": round(saved),
            "cancelled": cancelled, "unpriced": unpriced}


def run_wall(r: dict) -> float | None:
    """A run's wall minutes, start to last update (from the listing, no extra call)."""
    if not (r.get("run_started_at") and r.get("updated_at")):
        return None
    return max(0.0, (_iso(r["updated_at"]) - _iso(r["run_started_at"])).total_seconds() / 60)


def sample_population(runs: list[dict]) -> list[dict]:
    """The runs runner time is estimated over: completed, not skipped, with a wall time."""
    return [{"id": r["id"], "name": r.get("name") or "?", "wall": w} for r in runs
            if r.get("status") == "completed" and r.get("conclusion") != "skipped" and (w := run_wall(r)) is not None]


def sample_plan(pop: list[dict], have, cfg: Config, seed: str) -> list[dict]:
    """The runs still to measure: target max(sample_min, sample_fraction x N), allocated to workflows in proportion to
    their run counts with at least one per workflow, drawn by a per-day seeded shuffle (a re-run keeps its picks), and
    ordered round-robin across workflows so a partial budget still covers every workflow."""
    n_target = min(len(pop), max(cfg.sample_min, math.ceil(cfg.sample_fraction * len(pop))))
    by: dict[str, list[dict]] = {}
    for r in pop:
        by.setdefault(r["name"], []).append(r)
    # largest remainder, so the shares add up to the target; then at least one per workflow
    quota = {wf: n_target * len(rs) / max(1, len(pop)) for wf, rs in by.items()}
    alloc = {wf: math.floor(q) for wf, q in quota.items()}
    for wf in sorted(quota, key=lambda w: (alloc[w] - quota[w], w))[: n_target - sum(alloc.values())]:
        alloc[wf] += 1
    queues = []
    for wf in sorted(by):
        rs = sorted(by[wf], key=lambda r: r["id"])
        random.Random(f"{seed}:{wf}").shuffle(rs)
        n_w = min(len(rs), max(1, alloc[wf]))
        queues.append([r for r in rs[:n_w] if str(r["id"]) not in have])
    out = []
    while any(queues):
        for q in queues:
            if q:
                out.append(q.pop(0))
    return out


def ratio_estimate(pop: list[dict], measured: dict) -> dict:
    """Runner minutes for the whole population from the measured runs ({id: {"m": minutes, ...}}): per workflow, the
    measured runner-min per wall-min times the workflow's total wall time (a separate ratio where >= 3 runs are
    measured, one combined ratio over the rest, including workflows with none measured). Returns the total, the 95%
    half-width, per-workflow totals and a weight per measured run (so any split of the runs sums to the total)."""
    by: dict[str, list[dict]] = {}
    for r in pop:
        by.setdefault(r["name"], []).append(r)
    sep, small = {}, []
    for wf, rs in by.items():
        got = [(r, float(measured[str(r["id"])]["m"])) for r in rs if str(r["id"]) in measured]
        (sep.__setitem__(wf, got) if len(got) >= 3 else small.append(wf))
    total, var, by_wf, weights = 0.0, 0.0, {}, {}

    def group(wfs: list[str], got: list[tuple[dict, float]]) -> None:
        nonlocal total, var
        n_pop = sum(len(by[w]) for w in wfs)
        x_pop = sum(r["wall"] for w in wfs for r in by[w])
        n, xs, ys = len(got), sum(r["wall"] for r, _ in got), sum(y for _, y in got)
        if not n:
            return
        if xs > 0:
            ratio, wt = ys / xs, x_pop / xs
            resid = [y - ratio * r["wall"] for r, y in got]
        else:  # no wall time to scale by: the mean per run
            ratio, wt = None, n_pop / n
            resid = [y - ys / n for _, y in got]
        for w in wfs:
            by_wf[w] = (ratio * sum(r["wall"] for r in by[w])) if ratio is not None else ys / n * len(by[w])
        total += ys * wt
        for r, _ in got:
            weights[str(r["id"])] = wt
        if n > 1:
            mean_r = sum(resid) / n
            s2 = sum((d - mean_r) ** 2 for d in resid) / (n - 1)
            var += n_pop ** 2 * (1 - n / n_pop) * s2 / n

    for wf, got in sep.items():
        group([wf], got)
    group(small, [(r, float(measured[str(r["id"])]["m"])) for w in small for r in by[w] if str(r["id"]) in measured])
    return {"total": total, "half_width": 1.96 * math.sqrt(var), "by_workflow": by_wf, "weights": weights}


def measure_run(repo: str, run_id: int) -> dict:
    """One run's runner minutes and its jobs' queue waits (one API call)."""
    minutes, waits = 0.0, []
    for j in gh_json(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")["jobs"]:
        if j.get("conclusion") not in ("success", "skipped") and not j.get("runner_id"):
            continue  # cancelled or failed while it waited: GitHub still gives it a start and an end, but no runner
        if j.get("started_at") and j.get("completed_at") and j.get("conclusion") != "skipped":
            m = (_iso(j["completed_at"]) - _iso(j["started_at"])).total_seconds() / 60
            if m > 0.05:  # a job that never really ran held no runner
                minutes += m
                waits.append(round(max(0.0, (_iso(j["started_at"]) - _iso(j["created_at"])).total_seconds() / 60), 2))
    return {"m": round(minutes, 2), "w": waits}


def fetch_detail(repo: str, day: str, bots: dict[str, int], origin, cfg: Config, prev: dict | None = None,
                 budget: list[int] | None = None) -> dict:
    """Bot-run count and CI-change PRs (exact); job queue wait and runner minutes (a stratified sample of
    sample_fraction of the day's runs, kept in `sample` and topped up while the day is refreshed, so each run is
    measured once; `budget` is the lookups left this invocation); minutes saved by early cancellation (estimated from
    every run of the day)."""
    everything = day_runs(repo, day)
    by_id = {x["id"]: x for x in everything}
    ids = set(bots.values())  # from the day's full listing: a per-workflow total_count stops at 2,500 too
    bot_runs = sum(r.get("workflow_id") in ids for r in everything)
    bot_outcomes = Counter(r.get("conclusion") for r in everything if r.get("workflow_id") in ids)
    changes: dict[int, str] = {}
    for c in gh_json(f"repos/{repo}/commits?path=.github/workflows&since={day}T00:00:00Z&until={day}T23:59:59Z&per_page=100"):
        title = c["commit"]["message"].splitlines()[0]
        m = re.search(r"\(#(\d+)\)\s*$", title)
        if m:  # squash merges of PRs; direct bot commits carry no PR number
            changes[int(m.group(1))] = title
    pop = sample_population(everything)
    prev = prev or {}
    measured = dict(prev.get("sample") or {}) if prev.get("est_method") == EST_METHOD else {}
    budget = budget if budget is not None else [cfg.sample_budget]
    for r in sample_plan(pop, measured, cfg, seed=day):
        if budget[0] <= 0:
            break
        try:
            measured[str(r["id"])] = {**measure_run(repo, r["id"]), "o": origin(by_id[r["id"]])}
        except RuntimeError as e:  # one unreadable run shrinks the sample, it doesn't stop the report
            print(f"::notice::skipped run {r['id']} in the sample: {e}", file=sys.stderr)
        budget[0] -= 1
    alive = {str(r["id"]) for r in pop}
    measured = {k: v for k, v in measured.items() if k in alive}
    est = ratio_estimate(pop, measured)
    waits = [w for v in measured.values() for w in v.get("w", [])]
    by_origin: Counter[str] = Counter()
    for k, v in measured.items():
        by_origin[v.get("o", "?")] += float(v["m"]) * est["weights"].get(k, 0.0)
    target = min(len(pop), max(cfg.sample_min, math.ceil(cfg.sample_fraction * len(pop))))
    return {
        "bot_runs": bot_runs,
        "ci_changes": [{"pr": n, "title": t} for n, t in sorted(changes.items())],
        "wait_median": round(_pct(waits, 0.5), 2),
        "wait_p90": round(_pct(waits, 0.9), 2),
        "est_method": EST_METHOD,
        "runner_min_est": round(est["total"]) if measured else None,
        "runner_min_ci": round(est["half_width"]) if measured else None,
        "population": len(pop),
        "sampled_runs": len(measured),
        "sample_target": target,
        "sampled_min_by_workflow": {k: round(v, 1) for k, v in est["by_workflow"].items()},
        "sampled_min_by_origin": {k: round(v, 1) for k, v in by_origin.items()},
        "sample": measured,
        "reruns": rerun_counts(repo, day, everything),
        "bot_outcomes": {k: bot_outcomes.get(k, 0) for k in ("success", "failure")},
        "cancel_savings": minutes_saved(everything, set(bots)),
    }


def count_runs(repo: str, day: str, query: str = "") -> int:
    """Runs created on the day (matching `query`). total_count stops at 2,500 per query and a busy 6-hour window
    passes that (2026-10-24 read exactly 10,000 of 11,870), so a window at the cap is split in half until it isn't."""
    total, todo = 0, [(h * 3600, (h + 6) * 3600) for h in (0, 6, 12, 18)]
    while todo:
        start_s, end_s = todo.pop(0)
        n = gh_count(f"repos/{repo}/actions/runs?created={_span(day, start_s, end_s)}{query}&per_page=1")
        if n >= COUNT_CAP and end_s - start_s > MIN_WINDOW_S:
            todo[:0] = _halves(start_s, end_s)
        else:
            total += n
    return total


def fetch_day(repo: str, day: str, cfg: Config) -> dict:
    runs = {"total": count_runs(repo, day)}
    for outcome in OUTCOMES:
        runs[outcome] = count_runs(repo, day, f"&status={outcome}")
    return {**merged_counts(repo, day, cfg), "runs": runs}


def days_to_fetch(have: dict, today: date, days: int) -> list[str]:
    window = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    fresh = {(today - timedelta(days=i)).isoformat() for i in range(REFRESH_DAYS)}
    return [d for d in window if d not in have or d in fresh]


def collect(cfg: Config, days: int, data: dict, today: date, backfill: int = DETAIL_BACKFILL) -> dict:
    repo = cfg.repo
    if data.get("repo") != repo:
        data = {"repo": repo, "days": {}}
    days = shown_days(data, cfg, days, today)
    fresh = days_to_fetch(data["days"], today, days)
    for d in fresh:  # the exact counts are re-read; the sampled detail is kept, so its sample is topped up, not redone
        prev = data["days"].get(d, {}).get("detail")
        data["days"][d] = fetch_day(repo, d, cfg) | ({"detail": prev} if prev else {})
    window = [(today - timedelta(days=i)).isoformat() for i in range(days)]
    for d in window:  # history from before PR classing (or before the bot class): one GraphQL query a day fills it in
        classes = data["days"].get(d, {}).get("merged_by_class")
        if d in data["days"] and (classes is None or (cfg.bot_prefixes and "bot" not in classes)):
            data["days"][d].update(merged_counts(repo, d, cfg))
    # days counted under another merged-scope (history from before the owner-wide count): recounted newest first, a
    # capped number each run; the ones still waiting are drawn grey
    rescoped = [d for d in window if d in data["days"]
                and data["days"][d].get("merged_scope", "repo") != cfg.merged_scope][:MERGED_BACKFILL]
    for d in rescoped:
        try:
            data["days"][d].update(merged_counts(repo, d, cfg))
        except RuntimeError as e:  # the day keeps its old count; the next run tries again
            print(f"::warning::merged PRs of {d} not recounted: {e}", file=sys.stderr)
            break
    bots = bot_workflow_ids(repo, cfg)
    origin = RunOrigin(repo, cfg)
    def incomplete(det: dict) -> bool:  # missing, from the old 24-run estimator, or short of its sample target
        return (not {"sampled_min_by_origin", "reruns", "cancel_savings"} <= det.keys()
                or det.get("est_method") != EST_METHOD or det.get("sampled_runs", 0) < det.get("sample_target", 0))
    missing = [d for d in window if d not in fresh and d in data["days"] and incomplete(data["days"][d].get("detail", {}))]
    budget = [cfg.sample_budget]
    for d in fresh + missing[:backfill]:
        if d not in fresh and budget[0] <= 0:  # the fresh days took the budget: an older day waits for the next run
            break
        old = data["days"][d].get("detail") or {}
        try:
            new = fetch_detail(repo, d, bots, origin, cfg, old, budget)
        except RuntimeError as e:  # keep the day's previous detail (if any); the next run tries again
            print(f"::warning::sampled detail for {d} not refreshed: {e}", file=sys.stderr)
            continue
        if not new["sampled_runs"] and old.get("runner_min_est") is not None:
            # nothing measured (budget spent, or every lookup failed): keep the estimate the day already had, never
            # an empty one -- on 2026-10-24 that blanked Oct 14-17's runner time and queue wait
            new = {k: v for k, v in new.items() if k not in SAMPLE_KEYS} | {k: old[k] for k in SAMPLE_KEYS if k in old}
        data["days"][d]["detail"] = new
    keep = (today - timedelta(days=SAMPLE_KEEP_DAYS)).isoformat()
    for d, row in data["days"].items():  # old days keep their estimates, not the per-run detail
        if d < keep:
            row.get("detail", {}).pop("sample", None)
    try:
        data["scorecard"] = collect_scorecard(cfg, data, today, days)
    except RuntimeError as e:  # keep the previous issue counts; the next run tries again
        print(f"::warning::issue counts not refreshed: {e}", file=sys.stderr)
    data["open_prs"] = gh_count(f"search/issues?q=repo:{repo}+is:pr+is:open&per_page=1")
    data["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    return data


# ---------------------------------------------------------------- occupancy (time-sampled runner use)

def org_repos(owner: str) -> list[str]:
    """The owner's repositories the token can see (archived and disabled ones left out): an org, else a user."""
    out: list[str] = []
    for base in (f"orgs/{owner}/repos", f"users/{owner}/repos"):
        try:
            for page in range(1, 11):
                got = gh_json(f"{base}?per_page=100&page={page}&type=all")
                out += [r["full_name"] for r in got if not r.get("archived") and not r.get("disabled")]
                if len(got) < 100:
                    break
            return out
        except RuntimeError:
            out = []
    return out


def occupancy_reading(repo: str, scope: str = "org") -> dict:
    """Jobs holding a runner right now, and jobs waiting for one. Owner policy 2026-10-24: the hosted-runner pool is
    shared by every repository of the owner, so scope "org" counts them all (two calls per repo: its in-progress and
    its queued runs; one per run for its jobs); "repo" counts `repo` only. by_repo keeps each repository's share.
    2026-10-31: GitHub keeps a run `queued` while some of its jobs run and others wait for a runner, for minutes. Reading
    in-progress runs alone saw 14.75 jobs on average while 19.25 ran, so queued runs' jobs are read too. Their running
    jobs count in `running` and, to tell readings from before this apart, in `running_in_queued_runs`."""
    repos = org_repos(repo.split("/")[0]) if scope == "org" else [repo]
    if repo not in repos:
        repos.append(repo)
    by_repo: dict[str, dict] = {}
    unread = 0
    for name in repos:
        try:  # by status, not the newest N: on a busy repo the newest runs are all freshly queued (2026-10-24 reading)
            live = []
            for page in range(1, 4):
                got = gh_json(f"repos/{name}/actions/runs?status=in_progress&per_page=100&page={page}")["workflow_runs"]
                live += got
                if len(got) < 100:
                    break
            waiting, queued_runs = [], 0
            for page in range(1, 4):
                got = gh_json(f"repos/{name}/actions/runs?status=queued&per_page=100&page={page}")
                waiting += got["workflow_runs"]
                queued_runs = max(queued_runs, int(got.get("total_count", 0)))
                if len(got["workflow_runs"]) < 100:
                    break
        except RuntimeError:
            unread += 1
            continue
        running = queued = held = 0
        in_progress = {r.get("id") for r in live}
        for r in live + waiting:
            if str(r.get("id")) == os.environ.get("GITHUB_RUN_ID"):  # a reading taken from a workflow: not its own job
                continue
            try:
                jobs = gh_json(f"repos/{name}/actions/runs/{r['id']}/jobs?per_page=100&filter=latest")["jobs"]
            except RuntimeError:
                continue
            on_runner = sum(j.get("status") == "in_progress" for j in jobs)
            running += on_runner
            queued += sum(j.get("status") in ("queued", "waiting", "pending") for j in jobs)
            if r.get("id") not in in_progress:
                held += on_runner
        if running or queued or queued_runs:
            by_repo[name] = {"running": running, "queued": queued, "queued_runs": queued_runs,
                             "running_in_queued_runs": held}
    return {"t": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": scope,
            "running": sum(v["running"] for v in by_repo.values()), "queued": sum(v["queued"] for v in by_repo.values()),
            "queued_runs": sum(v["queued_runs"] for v in by_repo.values()),
            "running_in_queued_runs": sum(v["running_in_queued_runs"] for v in by_repo.values()),
            "repos_read": len(repos) - unread,
            **({"repos_unread": unread} if unread else {}), "by_repo": by_repo}


def read_occupancy(path: Path) -> list[dict]:
    out = []
    for line in path.read_text().splitlines() if path.exists() else []:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def read_exact(path: Path) -> dict:
    """runner_exact.json: {"repo", "days": {day: {"runner_min" (every repo), "by_repo", "peak", "min_at_pool", "jobs"}},
    "minutes": {day: {"org": [1440], "repo": [1440]}}} (running jobs in each UTC minute, the whole pool and "repo")."""
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except ValueError as e:
        print(f"::warning title=Fleet CI report::{path.name} unreadable: {e}", file=sys.stderr)
        return {}


def exact_detail(exact: dict, day: str, repo: str) -> dict | None:
    """The fields a day's detail carries from runner_exact.json: this repo's and every repo's runner minutes."""
    d = (exact.get("days") or {}).get(day)
    if not d or d.get("runner_min") is None:
        return None
    return {"runner_min": (d.get("by_repo") or {}).get(repo, 0), "org_runner_min": d["runner_min"],
            "peak": d.get("peak"), "min_at_pool": d.get("min_at_pool"), "jobs": d.get("jobs")}


def correct_readings(readings: list[dict], exact: dict) -> list[dict]:
    """Readings from before 2026-10-31 (no `running_in_queued_runs`) left out jobs running inside runs GitHub still
    lists as queued. Where job times cover the reading's minute, its running count becomes the measured one (the whole
    pool for an org reading, `exact["repo"]`'s share for a repo reading); the queue counts stay as read."""
    minutes, repo = exact.get("minutes") or {}, exact.get("repo")
    out = []
    for r in readings:
        t = str(r.get("t", ""))
        mins = minutes.get(t[:10]) or {}
        if "running_in_queued_runs" in r or len(t) < 16 or r.get("running") is None:
            out.append(r)
            continue
        i = int(t[11:13]) * 60 + int(t[14:16])
        if r.get("scope") == "org":
            series = mins.get("org")
        elif set(r.get("by_repo") or {}) <= {repo}:  # a repo reading of the report's repo
            series = mins.get("repo")
        else:
            series = None
        if not series or i >= len(series):
            out.append(r)
            continue
        fixed = {**r, "running": series[i], "running_read": r["running"]}
        if repo and repo in (r.get("by_repo") or {}) and mins.get("repo"):
            fixed["by_repo"] = {**r["by_repo"], repo: {**r["by_repo"][repo], "running": mins["repo"][i]}}
        out.append(fixed)
    return out


def occupancy_day(readings: list[dict], day: str, now: datetime | None = None, repo: str | None = None) -> dict | None:
    """Runner minutes for one UTC day from occupancy readings: the running-jobs count integrated over time (trapezoid
    between readings at most OCC_MAX_GAP_MIN apart; each reading also holds half a gap on its open sides), the share of
    the day (so far, for today) those readings cover, and the minutes scaled up from the covered part. None without
    readings. Bounded by construction: a reading can't show more jobs than there are runners."""
    t0 = _iso(f"{day}T00:00:00Z")
    t1 = min(t0 + timedelta(days=1), now or datetime.now(timezone.utc))
    def value(r: dict) -> float | None:  # the whole pool, or one repository's share (a repo-scope reading is that repo)
        if repo is None or "by_repo" not in r:
            return r.get("running")
        return float((r["by_repo"].get(repo) or {}).get("running", 0))
    pts = sorted((_iso(r["t"]), float(v)) for r in readings
                 if r.get("t") and t0 <= _iso(r["t"]) < t1 and (v := value(r)) is not None)
    if not pts or t1 <= t0:
        return None
    covered = integral = 0.0
    half = OCC_MAX_GAP_MIN / 2
    for (ta, a), (tb, b) in itertools.pairwise(pts):
        gap = (tb - ta).total_seconds() / 60
        if gap <= OCC_MAX_GAP_MIN:
            covered += gap
            integral += gap * (a + b) / 2
        else:  # a long gap: each side keeps half a max gap
            covered += 2 * half
            integral += half * (a + b)
    for t, v, edge in ((pts[0][0], pts[0][1], t0), (pts[-1][0], pts[-1][1], t1)):
        m = min(half, abs((t - edge).total_seconds()) / 60)
        covered += m
        integral += m * v
    span = (t1 - t0).total_seconds() / 60
    coverage = min(1.0, covered / span)
    return {"runner_min": round(integral / covered * span) if covered else None, "coverage": round(coverage, 3),
            "readings": len(pts), "running_mean": round(integral / covered, 1) if covered else None}


def runner_minutes(detail: dict, pool: int | None = None) -> float | None:
    """The day's best runner-minute figure: time-sampled occupancy when its readings cover enough of the day, else the
    stratified sample's estimate. With `pool`, never more than the pool can run in a day: an estimate above that is a
    sampling overshoot (Oct 24 read 520 h ±85 on a 20-runner pool, 480 h), so the charts use the ceiling; the alert
    reads the raw figure (no pool) and still flags it. A day measured from job times beats both."""
    occ = detail.get("occupancy") or {}
    if (exact := detail.get("exact") or {}).get("runner_min") is not None:
        m = exact["runner_min"]
    elif occ.get("runner_min") is not None and occ.get("coverage", 0) >= OCC_MIN_COVERAGE:
        m = occ["runner_min"]
    else:
        m = detail.get("runner_min_est")
    if exact.get("runner_min") is not None:  # measured, never capped: over the pool would be a counting fault to see
        return m
    return min(m, pool * 1440) if pool and m is not None else m


def org_runner_minutes(detail: dict, pool: int | None = None) -> float | None:
    """The whole owner's runner minutes for the day, from org-scope occupancy; None when its readings don't cover the
    day (there's no org figure before the sampler started, and the run sample only reads this repo). Job times measure
    every repo, so a measured day has one however old."""
    if (exact := detail.get("exact") or {}).get("org_runner_min") is not None:
        # measured, so never capped: with rerun copies and runnerless jobs left out, every day 2026-09-15..10-30 peaks at
        # exactly 20, so a day over the pool points at the counting, not at a bigger pool
        return exact["org_runner_min"]
    occ = detail.get("occupancy_org") or {}
    if occ.get("runner_min") is None or occ.get("coverage", 0) < OCC_MIN_COVERAGE:
        return None
    return min(occ["runner_min"], pool * 1440) if pool else occ["runner_min"]


def busy_while_waiting(readings: list[dict], day: str, pool: int | None) -> dict | None:
    """How many runners were in use while WAITING_RUNS or more runs waited: the median, and the share of those readings
    at the pool's limit. A ceiling under the limit shows up here, however long the queue gets."""
    busy = [float(r["running"]) for r in readings if str(r.get("t", "")).startswith(day)
            and r.get("running") is not None and (r.get("queued_runs") or 0) >= WAITING_RUNS]
    if not busy:
        return None
    return {"median": statistics.median(busy), "readings": len(busy), "peak": max(busy),
            "at_limit": round(sum(b >= pool for b in busy) / len(busy), 3) if pool else None}


def runner_method(detail: dict) -> tuple[str, str]:
    """(css, words) for how a day's CI hours were found: job times, occupancy readings, sampled, or the old fixed
    sample, darkest first."""
    if (detail.get("exact") or {}).get("runner_min") is not None:
        return "hexact", "measured (job times)"
    occ = detail.get("occupancy_org") or detail.get("occupancy") or {}
    if occ.get("runner_min") is not None and occ.get("coverage", 0) >= OCC_MIN_COVERAGE:
        return "hmeasured", f"measured ({occ['coverage']:.0%} of the day)"
    if detail.get("est_method") == EST_METHOD:
        return "hsampled", "sampled estimate"
    return "hold", "old small sample, least reliable"


def runner_source(detail: dict) -> str:
    if (exact := detail.get("exact") or {}).get("runner_min") is not None:
        return f"job times ({exact.get('jobs', '?')} jobs, every repo)"
    occ = detail.get("occupancy") or {}
    if occ.get("runner_min") is not None and occ.get("coverage", 0) >= OCC_MIN_COVERAGE:
        return f"occupancy ({occ['coverage']:.0%} of the day)"
    if detail.get("runner_min_est") is None:
        return "no data"
    if detail.get("est_method") != EST_METHOD:
        return f"old fixed sample of {detail.get('sampled_runs', '?')} runs, no interval (re-sampled on a later run)"
    ci = detail.get("runner_min_ci")
    pct = f" ±{ci / detail['runner_min_est']:.0%}" if ci and detail["runner_min_est"] else ""
    return f"sample of {detail.get('sampled_runs', 0)}/{detail.get('population', '?')} runs{pct}"


def judged_runs(row: dict) -> tuple[int, int]:
    """(passed, failed) workflow runs of the day, leaving out the bot's own bookkeeping workflows (as minutes saved
    does): on Oct 22, 381 of 443 failed runs were CI shepherd failing for 8 hours, not a check failing on a change."""
    r, bot = row["runs"], (row.get("detail") or {}).get("bot_outcomes") or {}
    return max(0, r["success"] - bot.get("success", 0)), max(0, r["failure"] - bot.get("failure", 0))


def over_ceiling(detail: dict, pool: int | None, minutes_in_day: float = 1440) -> bool:
    """Above what `pool` runners can do in a day: this repo's figure, or the whole owner's when it was measured."""
    m = runner_minutes(detail)
    org = (detail.get("exact") or {}).get("org_runner_min") or (detail.get("occupancy_org") or {}).get("runner_min")
    return bool(pool) and any(x is not None and x > pool * minutes_in_day for x in (m, org))


# ---------------------------------------------------------------- aggregation

def bot_start(data: dict, cfg: Config) -> str | None:
    """The day the bot went live: configured, else the first day with a bot-made merge."""
    if cfg.bot_start:
        return cfg.bot_start
    live = sorted(d for d, r in data.get("days", {}).items() if (r.get("merged_by_class") or {}).get("bot"))
    return live[0] if live else None


def shown_days(data: dict, cfg: Config, days: int, today: date) -> int:
    """Days on the charts: the configured window, stretched so the bot's start and SHOW_BEFORE days before it stay in view.
    With a bot the left edge is therefore PINNED at SHOW_BEFORE days before its start and the charts only grow to the
    right as time passes (owner 2026-11-18); it used to be capped at 90 days, after which the edge would have slid."""
    start = bot_start(data, cfg)
    if not start or start > today.isoformat():
        return days
    return min(MAX_DAYS, max(days, (today - date.fromisoformat(start)).days + SHOW_BEFORE + 1))


def compare(data: dict, cfg: Config, days: int, today: date) -> dict:
    """The two periods the cards and the report compare: with the bot vs the SHOW_BEFORE days before it, or (no bot)
    the last 7 finished days vs the 7 before."""
    start = bot_start(data, cfg)
    if start and start <= today.isoformat():
        rows = sorted(data["days"].items())
        first = (date.fromisoformat(start) - timedelta(days=SHOW_BEFORE)).isoformat()
        before = [(d, r) for d, r in rows if first <= d < start]
        with_bot = [(d, r) for d, r in rows if start <= d < today.isoformat()]
        if before or with_bot:
            return {"start": start, "cur": week_stats([r for _, r in with_bot], cfg.runner_pool),
                    "prev": week_stats([r for _, r in before], cfg.runner_pool),
                    "cur_days": [d for d, _ in with_bot], "prev_days": [d for d, _ in before],
                    "cur_label": f"with {cfg.bot_name}", "prev_label": f"before {cfg.bot_name}"}
    done = [(d, r) for d, r in window_rows(data, days, today) if d != today.isoformat()]
    return {"start": None, "cur": week_stats([r for _, r in done[-7:]], cfg.runner_pool),
            "prev": week_stats([r for _, r in done[-14:-7]], cfg.runner_pool),
            "cur_days": [d for d, _ in done[-7:]], "prev_days": [d for d, _ in done[-14:-7]],
            "cur_label": "last 7 days", "prev_label": "previous 7 days"}


def last_two_days(data: dict, today: date) -> tuple[str | None, str | None]:
    """The last finished UTC day with data and the one before it: the cards' figures (the fleet changes too fast for
    a period average to describe today)."""
    done = sorted(d for d in data.get("days", {}) if d < today.isoformat())
    return (done[-1] if done else None), (done[-2] if len(done) > 1 else None)


def window_rows(data: dict, days: int, today: date) -> list[tuple[str, dict]]:
    window = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    return [(d, data["days"][d]) for d in window if d in data["days"]]


def finished(rows: list[tuple[str, dict]], today: date) -> list[dict]:
    return [r for d, r in rows if d != today.isoformat()]


def week_stats(rows: list[dict], pool: int | None = None) -> dict:
    """Aggregates over finished days; None where a figure has no data."""
    n = len(rows)
    if not n:
        return {}
    merged = sum(r["merged"] for r in rows)
    classed = [r for r in rows if "merged_by_class" in r]
    agent = sum(r["merged_by_class"].get("agent", 0) + r["merged_by_class"].get("bot", 0) for r in classed)
    bot = sum(r["merged_by_class"].get("bot", 0) for r in classed)
    runs = sum(r["runs"]["total"] for r in rows)
    ok = sum(judged_runs(r)[0] for r in rows)
    bad = sum(judged_runs(r)[1] for r in rows)
    det = [r["detail"] for r in rows if "detail" in r]
    est = [(runner_minutes(r["detail"], pool), r["merged"]) for r in rows if runner_minutes(r.get("detail", {})) is not None]
    return {
        "days": n,
        "merged_per_day": merged / n,
        "agent_share": agent / max(1, sum(r["merged"] for r in classed)) if classed else None,
        "bot_merged": bot,
        "bot_merge_share": bot / max(1, sum(r["merged"] for r in classed)) if classed else None,
        "runs_per_day": runs / n,
        "pass_rate": ok / (ok + bad) if ok + bad else None,
        "fail_rate": bad / (ok + bad) if ok + bad else None,
        **saved_stats([x["cancel_savings"] for x in det if "cancel_savings" in x]),
        "wait_median": sum(x["wait_median"] for x in det) / len(det) if det else None,
        "wait_p90": sum(x["wait_p90"] for x in det) / len(det) if det else None,
        "runner_h_per_pr": sum(m for m, _ in est) / max(1, sum(k for _, k in est)) / 60 if est else None,
        "bot_share": sum(x["bot_runs"] for x in det) / max(1, sum(r["runs"]["total"] for r in rows if "detail" in r)) if det else None,
        "ci_changes": [c for x in det for c in x["ci_changes"]],
        **rerun_stats(det),
    }


def saved_share(c: dict) -> float | None:
    """Share of the minutes the runs would have taken that early cancellation saved (estimated)."""
    total = c["wall_min"] + c["saved_min_est"]
    return c["saved_min_est"] / total if total else None


def saved_stats(cs: list[dict]) -> dict:
    if not cs:
        return {}
    merged = {"wall_min": sum(c["wall_min"] for c in cs), "saved_min_est": sum(c["saved_min_est"] for c in cs)}
    return {"saved_share": saved_share(merged), "saved_min_per_day": merged["saved_min_est"] / len(cs)}


def rerun_stats(det: list[dict]) -> dict:
    """Reruns per day and the share whose latest attempt passed, over the days that counted them."""
    rr = [x["reruns"] for x in det if "reruns" in x]
    if not rr:
        return {"reruns_per_day": None, "rerun_pass_rate": None}
    passed, failed = sum(x["passed"] for x in rr), sum(x["failed_again"] for x in rr)
    return {"reruns_per_day": sum(x["runs"] for x in rr) / len(rr),
            "rerun_pass_rate": passed / (passed + failed) if passed + failed else None}


def rerun_split(rows: list[dict]) -> list[tuple[str, int, int, int]]:
    """(workflow, reruns, passed, failed again) over the rows, most rerun first."""
    c: dict[str, list[int]] = {}
    for r in rows:
        for k, v in r.get("detail", {}).get("reruns", {}).get("by_workflow", {}).items():
            s = c.setdefault(k, [0, 0, 0])
            for i in range(3):
                s[i] += v[i]
    return sorted(((k, sum(v), v[0], v[1]) for k, v in c.items()), key=lambda t: (-t[1], t[0]))


def factory_rows(data: dict, today: date, n: int = 7) -> list[tuple[str, dict]]:
    """The last n finished days of the agent factory's own numbers (factory.json, published beside metrics.json by an
    orchestrator such as churn): worker-hours by kind, slot use, fix loops, pauses, idle ticks."""
    days = (data.get("factory") or {}).get("days") or {}
    return [(d, days[d]) for d in sorted(days)
            if d < today.isoformat() and sum((days[d].get("worker_hours") or {}).values())][-n:]  # no runs: no data yet


def factory_stats(rows: list[tuple[str, dict]]) -> dict:
    """Averages per day over the rows (worker-hour shares weighted by hours)."""
    if not rows:
        return {}
    wh = Counter()
    for _, r in rows:
        wh.update(r.get("worker_hours") or {})
    worked = sum(wh.values())
    loops, merged = sum(r.get("loop_runs") or 0 for _, r in rows), sum(r.get("churn_merged") or 0 for _, r in rows)
    avg = lambda k: sum(r.get(k) or 0 for _, r in rows) / len(rows)
    slots = [r["slot_use"] for _, r in rows if r.get("slot_use") is not None]
    return {
        "days": len(rows), "new_work_share": wh["new_work"] / worked if worked else None,
        "fix_h": (wh["pr_fix"]) / len(rows), "sendback_h": (wh["send_back"] + wh["precheck_retry"]) / len(rows),
        "slot_use": sum(slots) / len(slots) if slots else None, "max_workers": rows[-1][1].get("max_workers"),
        "loops_per_pr": loops / merged if merged else None, "paused_h": avg("paused_hours"), "ci_busy_h": avg("ci_busy_hours"),
        "idle_h": avg("idle_ticks") * 10 / 60,  # one gate tick every ~10 min
        "precheck_sent_back": sum((r.get("precheck") or {}).get("sent_back", 0) for _, r in rows),
        "precheck_failed_again": sum((r.get("precheck") or {}).get("failed_again", 0) for _, r in rows),
    }


def runner_split(rows: list[dict], key: str) -> list[tuple[str, float]]:
    """Share of sampled runner minutes by workflow or by origin, largest first."""
    c: Counter[str] = Counter()
    for r in rows:
        for k, v in r.get("detail", {}).get(key, {}).items():
            c[k] += v
    tot = sum(c.values())
    return [(k, v / tot) for k, v in c.most_common()] if tot else []


# ---------------------------------------------------------------- Markdown summary and alerts

def _fmt(v, kind: str) -> str:
    if v is None:
        return "–"
    return {"pct": f"{100 * v:.1f}%", "min": f"{v:.1f} min", "h": f"{v:.1f} h", "n": f"{v:,.1f}"}[kind]


def _md(s: str) -> str:
    return s.replace("|", "\\|")


def summary_md(data: dict, cfg: Config, days: int, today: date, alerts: list[str]) -> str:
    days = shown_days(data, cfg, days, today)
    done = finished(window_rows(data, days, today), today)
    cmp = compare(data, cfg, days, today)
    cur, prev = cmp["cur"], cmp["prev"]
    span = lambda ds: f"{ds[0]} to {ds[-1]}, {len(ds)} days" if ds else "no days"  # noqa: E731
    period = (f"{cfg.bot_name} live since {cmp['start']}: {cmp['cur_label']} ({span(cmp['cur_days'])}) vs "
              f"{cmp['prev_label']} ({span(cmp['prev_days'])})." if cmp["start"] else "Last 7 finished days vs the 7 before.")
    out = [f"## {cfg.heading}", "",
           f"Updated {data['updated'].replace('T', ' ').replace('Z', ' UTC')}. {period} "
           f"Days are UTC; {sampling_note(cfg)}.", ""]
    if alerts:
        out += ["> [!WARNING]", *[f"> {a}" for a in alerts], ""]
    out += [f"| Measure | {cmp['cur_label'].capitalize()} | {cmp['prev_label'].capitalize()} |", "|---|---|---|"]
    lines = [("Delivery · merged PRs / day", "merged_per_day", "n"),
             *([(f"Delivery · {cfg.bot_name}-made share", "bot_merge_share", "pct")] if cmp["start"] else []),
             ("Delivery · agent-classified share", "agent_share", "pct"),
             ("Proof · CI workflow-run pass rate", "pass_rate", "pct"),
             ("Proof · failed runs", "fail_rate", "pct"),
             ("Efficiency · run minutes saved by early cancellation (est.)", "saved_share", "pct"),
             ("Reruns / day", "reruns_per_day", "n"),
             ("Reruns whose latest attempt passed", "rerun_pass_rate", "pct"),
             ("Capacity · queue wait median (sampled)", "wait_median", "min"),
             ("Capacity · queue wait p90 (sampled)", "wait_p90", "min"),
             ("Capacity · runner hours per merged PR (est.)", "runner_h_per_pr", "h")]
    if cfg.bot_workflows:
        lines.append(("Context · configured bot workflow share", "bot_share", "pct"))
    for label, k, kind in lines:
        out.append(f"| {label} | {_fmt(cur.get(k), kind)} | {_fmt(prev.get(k), kind)} |")
    out.append(f"| Context · CI changes merged | {len(cur.get('ci_changes', []))} | {len(prev.get('ci_changes', []))} |")
    if cfg.bot_workflows:
        out += ["", f"Configured bot workflow share of runs (last 7 days): {_fmt(cur.get('bot_share'), 'pct')}."]
    wf = runner_split(done[-7:], "sampled_min_by_workflow")
    if wf:
        out += ["", "### Runner time by workflow (sampled, last 7 days)", "", "| Workflow | Share |", "|---|---|"]
        out += [f"| {_md(k)} | {100 * v:.1f}% |" for k, v in wf[:12]]
    rr = rerun_split(done[-7:])
    if rr:
        out += ["", "### Reruns by workflow (last 7 days)", "",
                "A rerun that failed again usually retried a real failure: runner time spent learning nothing.", "",
                "| Workflow | Reruns | Passed | Failed again |", "|---|---|---|---|"]
        out += [f"| {_md(k)} | {n} | {p} | {f} |" for k, n, p, f in rr[:12]]
    fr = factory_rows(data, today)
    if fr:
        out += ["", "### Agent factory (from the orchestrator's own logs)", "",
                "Where the agents' time went. New work makes PRs; PR fixes and send-backs are loops. Idle = a free worker "
                "slot with nothing launchable.", "",
                "| Day | Worker-h | New work | Fix loops / merged PR | Slots used | Paused h | CI-busy h | Idle h |",
                "|---|---|---|---|---|---|---|---|"]
        for d, r in fr:
            w = r.get("worker_hours") or {}
            out.append(f"| {d} | {sum(w.values()):.1f} | {_fmt(r.get('new_work_share'), 'pct')} | "
                       f"{_fmt(r.get('loops_per_merged_pr'), 'n')} | {_fmt(r.get('slot_use'), 'pct')} | "
                       f"{r.get('paused_hours', 0):.1f} | {r.get('ci_busy_hours', 0):.1f} | {(r.get('idle_ticks') or 0) / 6:.1f} |")
    org = runner_split(done[-7:], "sampled_min_by_origin")
    if org:
        names = {"bot": f"{cfg.bot_name} PRs", "agent": "Agent PRs", "other": "Other PRs", "automation": "Automation PRs",
                 "main": "Default branch & schedules"}
        out += ["", "### Runner time by origin (sampled, last 7 days)", "", "| Origin | Share |", "|---|---|"]
        out += [f"| {names.get(k, k)} | {100 * v:.1f}% |" for k, v in org]
    if cur.get("ci_changes"):
        out += ["", "### CI changes merged (last 7 days)", ""]
        out += [f"- #{c['pr']}: {c['title']}" for c in cur["ci_changes"][-25:]]
        if len(cur["ci_changes"]) > 25:
            out.append(f"- …and {len(cur['ci_changes']) - 25} earlier in the week")
    out += quality_md(data, today)
    out += ["", "<sub>Exact: merged PRs, run counts and outcomes, bot runs, CI changes, reruns. Sampled: queue wait and runner "
            "time. Agent PRs (bot PRs included): an agent branch prefix or an agent marker in the PR body.</sub>", ""]
    return "\n".join(out)


def sampling_note(cfg: Config) -> str:
    return (f"queue wait is sampled from {cfg.sample_fraction:.0%} of each day's runs (at least {cfg.sample_min}); runner "
            "time is runner occupancy where its readings cover the day, else that sample's estimate (± 95%)")


def check_alerts(data: dict, days: int, today: date, max_wait_p90: float | None, max_h_per_pr: float | None,
                 pool: int | None = None, cfg: "Config | None" = None) -> list[str]:
    dated = [(d, r) for d, r in window_rows(data, days, today) if d != today.isoformat()][-7:]
    cur = week_stats([r for _, r in dated])
    out = []
    for day, r in dated:  # an estimate the runners could not have produced is an estimator fault, not a busy day
        det = r.get("detail", {})
        pool = pool_on(cfg, day) if cfg else pool  # the limit in force that day, not today's
        if over_ceiling(det, pool) and (ex := det.get("exact") or {}).get("org_runner_min") is not None:
            out.append(f"{day}: measured runner time {ex['org_runner_min'] / 60:.0f} h (job times, peak "
                       f"{ex.get('peak')} jobs at once) is over the pool's {pool * 24} h: check runner-pool, or jobs counted "
                       "that never held a runner (rerun copies, jobs cancelled or failed while waiting).")
        elif over_ceiling(det, pool):
            out.append(f"{day}: runner time {runner_minutes(det) / 60:.0f} h is over the pool's {pool * 24} h "
                       f"({runner_source(det)}): treat it as an estimate fault.")
    if max_wait_p90 is not None and cur.get("wait_p90") is not None and cur["wait_p90"] > max_wait_p90:
        out.append(f"Job queue wait p90 averaged {cur['wait_p90']:.1f} min over the last 7 days (limit {max_wait_p90:g}).")
    if max_h_per_pr is not None and cur.get("runner_h_per_pr") is not None and cur["runner_h_per_pr"] > max_h_per_pr:
        out.append(f"Runner time per merged PR was {cur['runner_h_per_pr']:.1f} h over the last 7 days (limit {max_h_per_pr:g}).")
    return out


# ---------------------------------------------------------------- SVG rendering

STYLE = """
  .root { --surface:#fcfcfb; --ink:#0b0b0b; --ink2:#52514e; --muted:#898781; --grid:#e1e0d9;
          --axis:#c3c2b7; --border:rgba(11,11,11,0.10); --tile:#f4f3f0; --s1:#2a78d6; --s2:#eb6834; --s3:#1baf7a;
          --s4:#eda100; --s5:#e87ba4; --s6:#008300; --unused:#e5e4de;
          --neutral:#c3c2b7; --failed:#d03b3b; --good:#0ca30c; }
  @media (prefers-color-scheme: dark) {
    .root { --surface:#1a1a19; --ink:#f0efec; --ink2:#c3c2b7; --muted:#898781; --grid:#2c2c2a;
            --axis:#383835; --border:rgba(255,255,255,0.10); --tile:#232322; --s1:#3987e5; --s2:#d95926; --s3:#199e70;
            --s4:#c98500; --s5:#d55181; --s6:#008300; --unused:#2f2f2c;
            --neutral:#5c5c58; }
  }
  text { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; fill: var(--ink); }
  .bg { fill: var(--surface); stroke: var(--border); }
  .tile { fill: var(--tile); }
  .h1 { font-size: 16px; font-weight: 650; }
  .lead { font-size: 12.5px; fill: var(--ink2); }
  .h2 { font-size: 12.5px; font-weight: 600; }
  .meta, .tick, .lbl { font-size: 10.5px; fill: var(--muted); }
  .tick { font-variant-numeric: tabular-nums; }
  .k { font-size: 10.5px; font-weight: 600; letter-spacing: 0.04em; fill: var(--ink2); }
  .v { font-size: 22px; font-weight: 650; font-variant-numeric: tabular-nums; }
  .sub { font-size: 10.5px; fill: var(--ink2); }
  .grid { stroke: var(--grid); stroke-width: 1; }
  .base { stroke: var(--axis); stroke-width: 1; }
  .start { stroke: var(--s1); stroke-width: 1.5; }
  .startl { font-size: 11px; font-weight: 650; fill: var(--ink); }
  .mark { stroke: var(--ink2); stroke-width: 1.5; } .markd { fill: var(--muted); }
  .evl { font-size: 10.5px; fill: var(--ink2); }
  .seg { stroke: var(--surface); stroke-width: 1; }
  .hours { fill: var(--ink2); opacity: 0.55; } .hexact { fill: var(--ink2); opacity: 0.95; }
  .hmeasured { fill: var(--ink2); opacity: 0.72; }
  .hsampled { fill: var(--ink2); opacity: 0.45; } .hold { fill: var(--ink2); opacity: 0.22; }
  .sect { font-size: 11.5px; font-weight: 700; letter-spacing: 0.06em; fill: var(--ink2); }
  .ls1 { fill: var(--s1); } .ls2 { fill: var(--s2); } .ls3 { fill: var(--s3); } .ls4 { fill: var(--s4); } .ls5 { fill: var(--s5); }
  .ls6 { fill: var(--s6); } .lunk { fill: var(--neutral); } .unused { fill: var(--unused); } .inkkey { fill: var(--ink); }
  .maxline { fill: none; stroke: var(--ink); stroke-width: 2; }
  .biglbl { font-size: 13px; font-weight: 600; }
  .bot { fill: var(--s1); } .agent { fill: var(--s2); } .other { fill: var(--s3); } .automation, .unknown { fill: var(--neutral); }
  .failed { fill: var(--failed); } .saved { fill: var(--good); }
  .line.saved { fill: none; stroke: var(--good); } .dot.saved { fill: var(--good); }
  .line.failedl { fill: none; stroke: var(--failed); } .dot.failedl { fill: var(--failed); }
  .partial { opacity: 0.5; }
  .stale .seg { fill: var(--neutral); opacity: 0.6; }
  .line.cum { stroke: var(--s1); stroke-width: 2.5; } .dot.cum { fill: var(--s1); } .area { fill: var(--s1); opacity: 0.12; }
  .endl { font-size: 13px; font-weight: 650; fill: var(--s1); font-variant-numeric: tabular-nums; }
  .upg { stroke: var(--s1); stroke-width: 1.5; stroke-dasharray: 2 3; }
  .avg { stroke: var(--ink2); stroke-width: 1.5; stroke-dasharray: 5 4; } .avgl { font-size: 10.5px; font-weight: 600; fill: var(--ink2);
    paint-order: stroke; stroke: var(--surface); stroke-width: 4px; stroke-linejoin: round; }
  .clip { font-size: 9.5px; fill: var(--ink2); } .vl { font-size: 9.5px; fill: var(--ink2); font-variant-numeric: tabular-nums; }
  .line { fill: none; stroke: var(--ink2); stroke-width: 2; } .dot { fill: var(--ink2); stroke: var(--surface); stroke-width: 2; }
  .people { fill: #8b5cf6; } .agents { fill: var(--s1); } .bots { fill: var(--neutral); } .closed { fill: var(--good); }
  .dayband { fill: var(--tile); } .band { fill: var(--s1); opacity: 0.13; }
  .daily { fill: var(--surface); stroke: var(--ink2); stroke-width: 1.5; }
  .noissue { font-size: 10.5px; font-weight: 650; fill: var(--failed); }
"""


# factory.json `limits` (owner 2026-10-30): the limit in force each minute, the first thing that, if removed, would
# start another worker. (key, label, css), in stacking order.
LIMITS = (("code-gen", "Code generation at max", "ls1"), ("ci", "CI", "ls2"), ("box", "Box", "ls3"), ("tokens", "Tokens", "ls4"),
          ("no-work", "No ready work", "ls5"), ("unknown", "Unknown", "lunk"))


def limit_counts(counts: dict) -> dict:
    """`owner` minutes count as no ready work (owner 2026-10-30): the logged items were mostly parked ones the owner had
    already ruled on, so a separate color blamed a wait that wasn't there. The log can't tell the two apart."""
    return {k: v for k, v in {**counts, "no-work": counts.get("no-work", 0) + counts.get("owner", 0)}.items() if k != "owner"}


def _nice_axis(v: float) -> tuple[float, float]:
    """(top, step) of the tightest axis with a round step (1, 2, 2.5 or 5 x 10^k) and at most 5 intervals: 26 -> (30, 10)."""
    v = max(v, 1e-9)
    for k in range(-2, 7):
        for m in (1, 2, 2.5, 5):
            step = m * 10 ** k
            if math.ceil(v / step - 1e-9) <= 5:
                return math.ceil(v / step - 1e-9) * step, step
    return v, v / 4


def _bar_path(x: float, y: float, w: float, h: float, r: float) -> str:
    """Bar with rounded top corners only (the data end), square at the baseline."""
    r = min(r, w / 2, h)
    return (f"M{x:.1f},{y + h:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} "
            f"H{x + w - r:.1f} Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} V{y + h:.1f} Z")


def _short(name: str, n: int = 22) -> str:
    return name if len(name) <= n else name[: n - 1] + "…"


def _fmt_day(d: str) -> str:
    return date.fromisoformat(d).strftime("%b %-d")


def _delta(cur: float | None, prev: float | None) -> str:
    if cur is None or prev is None or not prev:
        return ""
    return f" · {100 * (cur - prev) / prev:+.0f}%"


def _origin_parts(row: dict) -> dict[str, float]:
    counts = row.get("merged_by_class")
    if counts is None:
        return {"bot": 0, "agent": 0, "other": 0, "automation": 0, "unknown": row["merged"]}
    parts = {kind: counts.get(kind, 0) for kind in CLASSES}
    parts["unknown"] = max(0, row["merged"] - sum(parts.values()))
    return parts


def render(data: dict, days: int, today: date, cfg: Config | None = None, view: str = "dashboard") -> str | None:
    """The dashboard: one UTC day per mark. When a bot is configured (or found), a line marks the day it started
    through every panel. The cards show the last finished day against the day before it. view="limits" returns the
    limit and bot panels as their own sheet instead (limits.svg, None without data): they tell one story, and the
    dashboard was getting long (owner 2026-10-30)."""
    cfg = cfg or Config(repo=data["repo"])
    rows = window_rows(data, shown_days(data, cfg, days, today), today)
    if not rows:
        raise SystemExit("no data to render")
    today_s = today.isoformat()
    width, pad = 920, 24
    left, right = pad + 42, width - pad
    slot = (right - left) / len(rows)
    bar_w = max(2.0, slot - 2)
    x_left = lambda i: left + i * slot
    x_mid = lambda i: left + i * slot + slot / 2
    index = {day: i for i, (day, _) in enumerate(rows)}
    start = bot_start(data, cfg)
    start = start if start and start <= today_s else None
    last, before = last_two_days(data, today)
    cur = week_stats([data["days"][last]], pool_on(cfg, last)) if last else {}
    prev = week_stats([data["days"][before]], pool_on(cfg, before)) if before else {}
    start_i = next((i for i, (day, _) in enumerate(rows) if day >= start), None) if start else None
    out: list[str] = []

    def settled(values: list) -> list:
        """A day still in progress is never drawn in a ratio chart (owner 2026-11-18): 1 h into a UTC day a share of
        runs or of PRs swings from 0 to 35% on a handful of events and reads as the system breaking. Counts, hours and
        dollars keep their faded "today so far" marks; rates, percentages, p90s and per-PR figures wait for the day to end."""
        return [None if day == today_s else v for (day, _), v in zip(rows, values)]

    # Heading and the one-sentence story
    out.append(f'<text class="h1" x="{pad}" y="34">{escape(cfg.heading)}</text>')
    out.append(f'<text class="meta" x="{width - pad}" y="34" text-anchor="end">last {len(rows)} days · '
               f'updated {escape(data["updated"].replace("T", " ").replace("Z", " UTC"))}</text>')
    today_row = data["days"].get(today_s)
    today_note = f' Today so far: {today_row["merged"]} merged.' if today_row else ""
    if start:
        since = [r for d, r in data["days"].items() if d >= start]
        merged_since = sum(r["merged"] for r in since)
        bot_since = sum((r.get("merged_by_class") or {}).get("bot", 0) for r in since)
        share = f" ({100 * bot_since / merged_since:.0f}%)" if merged_since else ""
        lead = (f"{cfg.bot_name} has run since {_fmt_day(start)}: {bot_since:,} of the {merged_since:,} PRs merged since "
                f"then were its own{share}.{today_note}")
    else:
        lead = f"Each mark is one UTC day; the cards show the last finished day against the day before.{today_note}"
    out.append(f'<text class="lead" x="{pad}" y="54">{escape(lead)}</text>')

    # Cards: the last finished day vs the day before it
    factory = factory_stats(factory_rows(data, today))
    factory_detail = []
    if factory:
        factory_detail = [
            f"Agent time on new work ({factory['days']}d): {_fmt(factory.get('new_work_share'), 'pct')}",
            f"Fixes {factory['fix_h']:.1f}h/day; send-backs {factory['sendback_h']:.1f}h/day",
            f"Worker slots used: {_fmt(factory.get('slot_use'), 'pct')} of {factory.get('max_workers') or '?'}",
            f"Fix loops per merged PR: {_fmt(factory.get('loops_per_pr'), 'n')}",
            f"Idle with a free slot: {factory['idle_h']:.1f}h/day",
        ]
    was = f"{_fmt_day(before)}:" if before else "day before:"
    if start:
        share_card = (f"{cfg.bot_name.upper()}-MADE SHARE", _fmt(cur.get("bot_merge_share"), "pct"),
                      f'{cur.get("bot_merged", 0):,} PRs · all agents {_fmt(cur.get("agent_share"), "pct")}')
    else:
        share_card = ("AGENT-MADE SHARE", _fmt(cur.get("agent_share"), "pct"),
                      f'{was} {_fmt(prev.get("agent_share"), "pct")}')
    count = lambda st: f"{st['merged_per_day']:,.0f}" if st else "–"
    cards = [
        ("MERGED PRs", count(cur),
         f'{was} {count(prev)}{_delta(cur.get("merged_per_day"), prev.get("merged_per_day"))}', []),
        (*share_card, factory_detail),
        ("RUNNER HOURS / MERGED PR", _fmt(cur.get("runner_h_per_pr"), "h"),
         f'{was} {_fmt(prev.get("runner_h_per_pr"), "h")}{_delta(cur.get("runner_h_per_pr"), prev.get("runner_h_per_pr"))}', []),
        ("QUEUE WAIT P90", _fmt(cur.get("wait_p90"), "min"),
         f'{was} {_fmt(prev.get("wait_p90"), "min")}{_delta(cur.get("wait_p90"), prev.get("wait_p90"))}', []),
    ]
    card_y, card_h, card_gap = 68, 74, 12
    card_w = (width - 2 * pad - 3 * card_gap) / 4
    for i, (label, value, sub, detail) in enumerate(cards):
        x = pad + i * (card_w + card_gap)
        out.append("<g>" + (f"<title>{escape('. '.join(detail))}</title>" if detail else ""))
        if i == 1:
            out.append("<desc>Merged PRs per day, by origin. Agent share of merged PRs</desc>")
        out.append(f'<rect class="tile" x="{x:.1f}" y="{card_y}" width="{card_w:.1f}" height="{card_h}" rx="8"/>')
        out.append(f'<text class="k" x="{x + 14:.1f}" y="{card_y + 20}">{escape(label)}</text>')
        out.append(f'<text class="v" x="{x + 14:.1f}" y="{card_y + 46}">{escape(value)}</text>')
        out.append(f'<text class="sub" x="{x + 14:.1f}" y="{card_y + 63}">{escape(sub)}</text>')
        out.append("</g>")
    out.append(f'<text class="meta" x="{pad}" y="{card_y + card_h + 18}">Cards: '
               + escape(f"{_fmt_day(last)}, the last finished UTC day" + (f", vs {_fmt_day(before)}" if before else "")
                        if last else "no finished day yet") + ".</text>")

    # Shared furniture for every panel
    events = [(d, label) for d, label in cfg.events if d in index]
    # a runner-limit change inside the window: a dotted line on every panel, labelled in the lane above the first chart
    upgrades = [(d, runners, pool_on(cfg, (date.fromisoformat(d) - timedelta(days=1)).isoformat()))
                for d, runners in cfg.pool_changes if d in index]

    title_end = [0.0]  # where the last panel title ends, so a legend that would run into it drops to its own row

    def frame(top: int, chart_h: int, axis: tuple[float, float], title: str, formatter, title_detail: str = "") -> None:
        maximum, step = axis
        title_end[0] = pad + 6.6 * len(title)
        intervals = round(maximum / step)
        tip = f"<title>{escape(title_detail)}</title>" if title_detail else ""
        out.append(f'<g>{tip}<text class="h2" x="{pad}" y="{top - 30}">{escape(title)}</text></g>')
        for tick in range(intervals + 1):
            value = step * tick
            y = top + chart_h - chart_h * tick / intervals
            cls = "base" if tick == 0 else "grid"
            out.append(f'<line class="{cls}" x1="{left}" x2="{right}" y1="{y:.1f}" y2="{y:.1f}"/>')
            out.append(f'<text class="tick" x="{left - 8}" y="{y + 3.5:.1f}" text-anchor="end">{formatter(value)}</text>')
        for idx, (day, _) in enumerate(rows):
            if (len(rows) - 1 - idx) % 7 == 0:
                out.append(f'<text class="tick" x="{x_mid(idx):.1f}" y="{top + chart_h + 16}" '
                           f'text-anchor="middle">{_fmt_day(day)}</text>')
        for day, label in events:
            x = x_left(index[day])
            out.append(f'<g><title>{_fmt_day(day)}: {escape(label)}</title><line class="mark" x1="{x:.1f}" x2="{x:.1f}" '
                       f'y1="{top - 4}" y2="{top + chart_h}"/></g>')
        if start_i is not None:
            x = x_left(start_i)
            out.append(f'<line class="start" x1="{x:.1f}" x2="{x:.1f}" y1="{top - 4}" y2="{top + chart_h}"/>')
        for day, runners, was in upgrades:
            x = x_left(index[day])
            out.append(f'<g><title>{_fmt_day(day)}: runner limit {was or "?"} to {runners}</title><line class="upg" '
                       f'x1="{x:.1f}" x2="{x:.1f}" y1="{top - 4}" y2="{top + chart_h}"/></g>')

    def annotate(top: int) -> None:
        """Labels for the bot's start and the events, in the lane above the first chart (two rows, no overlaps)."""
        labels = [(x_left(index[d]), f"{_fmt_day(d)} · {label}", d < (start or "9999")) for d, label in events]
        if start_i is not None:
            labels.append((x_left(start_i), f"{cfg.bot_name} live · {_fmt_day(start)}", False))
        labels += [(x_left(index[d]), f"{_fmt_day(d)} · {was or '?'} → {n} runners", False) for d, n, was in upgrades]
        taken: list[list[tuple[float, float]]] = [[], []]
        for x, text, before in sorted(labels, key=lambda item: item[2]):
            w = 6.2 * len(text)
            x0, x1 = (x - 5 - w, x - 5) if before else (x + 5, x + 5 + w)
            if x1 > right:
                x0, x1 = x - 5 - w, x - 5
                before = True
            row = next((r for r in (0, 1) if all(x1 < a or x0 > b for a, b in taken[r])), 1)
            taken[row].append((x0, x1))
            cls = "startl" if text.startswith(f"{cfg.bot_name} live") or "runners" in text else "evl"
            anchor = "end" if before else "start"
            out.append(f'<text class="{cls}" x="{(x - 5 if before else x + 5):.1f}" y="{top - 8 - 13 * row}" '
                       f'text-anchor="{anchor}">{escape(text)}</text>')

    def line_series(top: int, chart_h: int, values: list[float | None], maximum: float, formatter=None, detail: str = "",
                    tips: list[str] | None = None, cls: str = "") -> None:
        y_at = lambda value: top + chart_h - chart_h * value / maximum
        segment: list[str] = []
        dots = []
        for i, ((day, _), value) in enumerate(zip(rows, values)):
            if value is None:
                if len(segment) > 1:
                    out.append(f'<polyline class="line {cls}" points="{" ".join(segment)}"/>')
                segment = []
                continue
            segment.append(f"{x_mid(i):.1f},{y_at(value):.1f}")
            partial = day == today_s
            text = tips[i] if tips else f"{formatter(value)} {detail}"
            dots.append(f'<circle class="dot {cls}{" partial" if partial else ""}" cx="{x_mid(i):.1f}" cy="{y_at(value):.1f}" '
                        f'r="4"><title>{_fmt_day(day)}: {escape(text)}'
                        f'{" (today so far)" if partial else ""}</title></circle>')
        if len(segment) > 1:
            out.append(f'<polyline class="line {cls}" points="{" ".join(segment)}"/>')
        out.extend(dots)

    def legend(y: int, items: list[tuple[str, str]]) -> None:
        x = right
        if right - sum(6.2 * len(label) + 22 for label, _ in items) < title_end[0] + 16:
            y += 17  # no room beside the title: a row of its own between the title and the chart
        for label, css in reversed(items):
            x -= 6.2 * len(label) + 22
            out.append(f'<rect class="{css}" x="{x:.1f}" y="{y - 8}" width="9" height="9" rx="2"/>')
            out.append(f'<text class="lbl" x="{x + 13:.1f}" y="{y}">{escape(label)}</text>')

    def limit_line(top: int, chart_h: int, axis_max: float, per_day: list[int | None]) -> None:
        """The runner limit as a dotted step line: level through each stretch of days, stepping where it changed."""
        y_at = lambda value: top + chart_h - chart_h * value / axis_max
        pts: list[str] = []
        prev_n = None
        for i, n in enumerate(per_day):
            if not n:
                continue
            if prev_n is not None and n != prev_n:
                pts.append(f"{x_left(i):.1f},{y_at(prev_n):.1f}")
            pts.append(f"{x_left(i):.1f},{y_at(n):.1f}")
            pts.append(f"{x_left(i) + slot:.1f},{y_at(n):.1f}")
            prev_n = n
        if len(pts) > 1:
            out.append(f'<polyline class="avg" fill="none" points="{" ".join(pts)}"/>')

    def limit_label(text: str, yl: float, hit: list[int]) -> None:
        """The label of a limit line, on the side of the chart where no mark reaches the line: the right end, or the
        left end when a day up against the limit sits there (a "5×0" over the last bar was printed through "limit
        5,000/h"). Marks at both ends: the right end, one row higher."""
        w = 6.2 * len(text) + 14
        if all(x_mid(i) < right - w for i in hit):
            x, anchor, dy = right, "end", 5
        elif all(x_mid(i) > left + w for i in hit):
            x, anchor, dy = left + 4, "start", 5
        else:
            x, anchor, dy = right, "end", 18
        out.append(f'<text class="avgl" x="{x:.1f}" y="{yl - dy:.1f}" text-anchor="{anchor}">{escape(text)}</text>')

    # The panels run as a story under four headings (owner 2026-10-30): what came out (delivery, issues), was it good
    # (first pass, change failure), what did it cost (spend, per PR, per issue), and how close the limits are (CI hours,
    # queue wait, CI load, efficiency, GitHub API and writes). A panel with no data drops out and the rest renumber.
    sections: list[tuple[int, int, int]] = []  # (where in out, y, panel) at each heading

    def section(title: str) -> None:
        """Start a section with its heading, taking the last one back off if no panel followed it. An empty title
        closes the last section."""
        nonlocal y
        if sections and sections[-1][2] == panel:
            at, y, _ = sections.pop()
            del out[at:]
        if title:
            sections.append((len(out), y, panel))
            out.append(f'<line class="base" x1="{pad}" x2="{right}" y1="{y - 40}" y2="{y - 40}"/>'
                       f'<text class="sect" x="{pad}" y="{y - 24}">{escape(title.upper())}</text>')
            y += 34

    # 1 · Delivery: merged PRs each day, by origin
    y, panel = card_y + card_h + 18 + 62, 1
    section("What came out?")
    top, chart_h = y, 195
    delivery = [_origin_parts(row) for _, row in rows]
    delivery_axis = _nice_axis(max(1.0, max(sum(parts.values()) for parts in delivery)))
    delivery_max = delivery_axis[0]
    org_wide = bool(cfg) and cfg.merged_scope == "org"
    stale_days = {day for day, row in rows if merged_stale(row, cfg)}
    frame(top, chart_h, delivery_axis, "1 · Delivery — merged PRs per day, by origin"
          + (", across all of the owner's repositories" if org_wide else "")
          + (" (grey: this repository only, not yet recounted)" if stale_days else ""), lambda v: f"{v:g}")
    origins = [("bot", cfg.bot_name), ("agent", "other agents"), ("other", "other"), ("automation", "automation"),
               ("unknown", "unclassified")]
    if not start and not any(parts["bot"] for parts in delivery):
        origins = origins[1:]
    for i, ((day, _), parts) in enumerate(zip(rows, delivery)):
        x, base = x_left(i) + (slot - bar_w) / 2, top + chart_h
        shown = [(kind, parts[kind]) for kind, _ in origins if parts[kind] > 0]
        elements = []
        for n, (kind, value) in enumerate(shown):
            h = chart_h * value / delivery_max
            if n == len(shown) - 1:
                elements.append(f'<path class="{kind} seg" d="{_bar_path(x, base - h, bar_w, h, 4)}"/>')
            else:
                elements.append(f'<rect class="{kind} seg" x="{x:.1f}" y="{base - h:.1f}" width="{bar_w:.1f}" height="{h:.1f}"/>')
            base -= h
        total = sum(parts.values())
        tip = escape(f'{_fmt_day(day)} · {total:.0f} merged PRs{" (today so far)" if day == today_s else ""} · '
                     + ", ".join(f"{label} {parts[kind]:.0f}" for kind, label in origins))
        by_repo = rows[i][1].get("merged_by_repo") or {}
        if len(by_repo) > 1:
            tip += escape(" · " + ", ".join(f"{name.split('/')[-1]} {n}" for name, n in by_repo.items()))
        if day in stale_days:
            tip += escape(" · this repository only: the other repositories' PRs are not counted yet")
        fade = ' class="stale"' if day in stale_days else ' class="partial"' if day == today_s else ""
        out.append(f'<g{fade}><title>{tip}</title>{"".join(elements)}</g>')
    annotate(top)
    legend(top - 30, [(label, kind) for kind, label in origins if kind != "unknown" or any(p["unknown"] for p in delivery)])
    y = top + chart_h + 70
    panel += 1

    def running_total(top: int, per_day: dict[str, float], title: str, axis_fmt, end_fmt, tip_fmt, note: str = "") -> int:
        """A running total of per_day from the bot's start, as a filled line ending in its total; days past the last one
        with data are left off. Returns the y of the next panel."""
        last = max(per_day, default="")
        values, tips, total = [], [], 0.0
        for day, _ in rows:
            if day < start or day > last:
                values.append(None)
                tips.append("")
                continue
            total += per_day.get(day, 0)
            values.append(total)
            tips.append(tip_fmt(day, per_day.get(day, 0), total))
        chart_h = 150
        axis = _nice_axis(max(1.0, total))
        frame(top, chart_h, axis, title, axis_fmt, note)
        pts = [(x_mid(i), top + chart_h - chart_h * v / axis[0]) for i, v in enumerate(values) if v is not None]
        if len(pts) > 1:
            edge = " ".join(f"L{x:.1f},{py:.1f}" for x, py in pts)
            out.append(f'<path class="area" d="M{pts[0][0]:.1f},{top + chart_h} {edge} L{pts[-1][0]:.1f},{top + chart_h} Z"/>')
        line_series(top, chart_h, values, axis[0], tips=tips, cls="cum")
        if pts:
            out.append(f'<text class="endl" x="{pts[-1][0] - 8:.1f}" y="{pts[-1][1] - 9:.1f}" text-anchor="end">'
                       f'{escape(end_fmt(total))}</text>')
        if note:
            out.append(f'<text class="avgl" x="{right}" y="{top - 30}" text-anchor="end">{escape(note)}</text>')
        return top + chart_h + 70

    # Issues: opened (arrows up, stacked by who opened them) and closed as completed (arrows down), one pair a day
    sc_days = (data.get("scorecard") or {}).get("days") or {}
    fac_days = (data.get("factory") or {}).get("days") or {}
    if any(d in sc_days for d, _ in rows):
        top, half_h = y, 85
        up_max = max([1] + [sc_days[d].get("opened", 0) for d, _ in rows if d in sc_days])
        down_max = max([1] + [sc_days[d].get("resolved", 0) for d, _ in rows if d in sc_days])
        scale = half_h / max(up_max, down_max)  # one scale both ways: an arrow's length is its count
        base = top + half_h
        out.append(f'<text class="h2" x="{pad}" y="{top - 30}">{panel} · Issues — opened ▲ (by who) and closed ▼ each day</text>')
        legend(top - 30, [("opened by people", "people"), ("by agents", "agents"), ("by bots", "bots"),
                          ("closed as completed", "closed")])
        step = _nice_axis(max(up_max, down_max))[1]
        v = step
        while v <= max(up_max, down_max):  # grid both ways from the baseline: up = opened, down = closed
            for yy in (base - v * scale, base + v * scale):
                out.append(f'<line class="grid" x1="{left}" x2="{right}" y1="{yy:.1f}" y2="{yy:.1f}"/>'
                           f'<text class="tick" x="{left - 8}" y="{yy + 3.5:.1f}" text-anchor="end">{v:g}</text>')
            v += step
        aw = max(3.0, slot * 0.3)
        for i, (day, _) in enumerate(rows):
            if i % 2 == 0:  # alternate day bands: each day's pair of arrows reads as one
                out.append(f'<rect class="dayband" x="{x_left(i):.1f}" y="{top - 4}" width="{slot:.1f}" '
                           f'height="{2 * half_h + 8}"/>')
            r = sc_days.get(day)
            if not r:
                continue
            fade = ' class="partial"' if day == today_s else ""
            by = r.get("opened_by_origin") or {}
            people, agents, bots = by.get("owner", 0) + by.get("other", 0), by.get("agent", 0), by.get("automation", 0)
            xu, xd = x_left(i) + slot * 0.13, x_left(i) + slot * 0.57
            parts, yy = [], base
            stack = [(people, "people"), (agents, "agents"), (bots, "bots")]
            shown = [(v, c) for v, c in stack if v]
            for n, (v, c) in enumerate(shown):
                h = v * scale
                head = min(aw * 0.9, h) if n == len(shown) - 1 else 0  # the arrowhead tops the last segment
                parts.append(f'<rect class="{c}" x="{xu:.1f}" y="{yy - h + head:.1f}" width="{aw:.1f}" height="{h - head:.1f}"/>')
                if head:
                    parts.append(f'<path class="{c}" d="M{xu - aw * 0.35:.1f},{yy - h + head:.1f} L{xu + aw / 2:.1f},{yy - h:.1f} '
                                 f'L{xu + aw * 1.35:.1f},{yy - h + head:.1f} Z"/>')
                yy -= h
            closed = r.get("resolved", 0)
            if closed:
                h = closed * scale
                head = min(aw * 0.9, h)
                parts.append(f'<rect class="closed" x="{xd:.1f}" y="{base:.1f}" width="{aw:.1f}" height="{h - head:.1f}"/>'
                             f'<path class="closed" d="M{xd - aw * 0.35:.1f},{base + h - head:.1f} L{xd + aw / 2:.1f},'
                             f'{base + h:.1f} L{xd + aw * 1.35:.1f},{base + h - head:.1f} Z"/>')
            tip = (f"{_fmt_day(day)}: opened {people + agents + bots} (people {people}, agents {agents}, bots {bots}); "
                   f"closed {closed} as completed, {r.get('not_planned', 0)} as not planned"
                   + (" (today so far)" if day == today_s else ""))
            out.append(f'<g{fade}><title>{escape(tip)}</title>{"".join(parts)}</g>')
        for idx, (day, _) in enumerate(rows):
            if (len(rows) - 1 - idx) % 7 == 0:
                out.append(f'<text class="tick" x="{x_mid(idx):.1f}" y="{base + half_h + 18}" text-anchor="middle">'
                           f'{_fmt_day(day)}</text>')
        out.append(f'<line class="base" x1="{left}" x2="{right}" y1="{base:.1f}" y2="{base:.1f}"/>')
        y = base + half_h + 70
        panel += 1

    def daily_and_rolling(top: int, chart_h: int, daily: list[float | None], rolling: list[float | None], maximum: float,
                          daily_tips: list[str], rolling_tips: list[str], cls: str) -> None:
        """Each day's value as a hollow dot, and the 7-day rolling value as the line (days with few events are noisy)."""
        y_at = lambda v: top + chart_h - chart_h * min(v, maximum) / maximum  # noqa: E731
        for i, v in enumerate(daily):
            if v is not None:
                out.append(f'<circle class="daily" cx="{x_mid(i):.1f}" cy="{y_at(v):.1f}" r="2.6"><title>'
                           f'{_fmt_day(rows[i][0])}: {escape(daily_tips[i])}</title></circle>')
        line_series(top, chart_h, rolling, maximum, tips=rolling_tips, cls=cls)

    def rolling(num: list[float | None], den: list[float | None], n: int = 7) -> list[float | None]:
        out_v = []
        for i in range(len(num)):  # days count only where both sides are known
            pairs = [(a, b) for a, b in zip(num[max(0, i - n + 1): i + 1], den[max(0, i - n + 1): i + 1])
                     if a is not None and b is not None]
            b_sum = sum(b for _, b in pairs)
            out_v.append(sum(a for a, _ in pairs) / b_sum if b_sum and num[i] is not None else None)
        return out_v

    section("Was it good?")

    # First-pass rate: exact (every merged bot PR is known), with a 95% band for the day's sample size
    fp = settled([(fac_days.get(d) or {}).get("first_pass") for d, _ in rows])
    if any(x and x.get("merged") for x in fp):
        top, chart_h = y, 120
        vals, lo_b, hi_b, tips = [], [], [], []
        for x in fp:
            n, k = (x or {}).get("merged", 0), (x or {}).get("first_pass", 0)
            if not n:
                vals.append(None), lo_b.append(None), hi_b.append(None), tips.append("")
                continue
            z, ph = 1.96, k / n  # Wilson interval
            c = (ph + z * z / (2 * n)) / (1 + z * z / n)
            w = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / (1 + z * z / n)
            vals.append(100 * ph), lo_b.append(100 * max(0, c - w)), hi_b.append(100 * min(1, c + w))
            tips.append(f"{100 * ph:.0f}% first pass ({k} of {n} {cfg.bot_name} PRs merged with no send-back or fix; "
                        f"95% band {100 * max(0, c - w):.0f}-{100 * min(1, c + w):.0f}%)")
        frame(top, chart_h, (100.0, 25.0), f"{panel} · First-pass rate — {cfg.bot_name} PRs merged with no send-back "
              "or fix, each day (band: 95% for the day's count)", lambda v: f"{v:g}%")
        pts = [(i, a, b) for i, (a, b) in enumerate(zip(lo_b, hi_b)) if a is not None]
        if len(pts) > 1:
            y_at = lambda v: top + chart_h - chart_h * v / 100  # noqa: E731
            poly = [f"{x_mid(i):.1f},{y_at(b):.1f}" for i, _, b in pts] + [f"{x_mid(i):.1f},{y_at(a):.1f}" for i, a, _ in reversed(pts)]
            out.append(f'<polygon class="band" points="{" ".join(poly)}"/>')
        line_series(top, chart_h, vals, 100.0, tips=tips, cls="cum")
        y = top + chart_h + 70
        panel += 1

    # Change failure: times main went red (a red-main issue opened by the main-watch workflow, one per failing check)
    # per merged PR, each day (owner 2026-10-24: a plain day-by-day line, no averaging, from the bot's start; owner
    # 2026-10-25: from the red-main label, not "Revert"/"regression" in PR titles). Drawn only with that data.
    if any("red_main" in sc_days.get(d, {}) for d, _ in rows):
        live = lambda d: "red_main" in sc_days.get(d, {}) and (not start or d >= start)  # noqa: E731
        reds = [sc_days[d]["red_main"] if live(d) else None for d, _ in rows]
        merged = [row["merged"] if live(d) else None for d, row in rows]
        daily = settled([100 * f / m if f is not None and m else None for f, m in zip(reds, merged)])
        label = cfg.red_main_label if cfg and cfg.red_main_label else "red-main"
        top, chart_h = y, 110
        axis = _nice_axis(max([1.0] + [v for v in daily if v is not None]))
        frame(top, chart_h, axis, f"{panel} · Change failure — times main went red (a {label} issue) per merged PR, "
              "each day", lambda v: f"{v:g}%")

        def red_tip(d: str, f, m, v) -> str:
            if v is None:
                return ""
            s = sc_days[d]
            green = f"; median {s['red_main_h_median']:g} h to green" if s.get("red_main_h_median") is not None else ""
            still = f"; {s['red_main_open']} still red" if s.get("red_main_open") else ""
            return f"{v:.1f}% ({f} times main went red for {m} merged PRs{green}{still})"

        line_series(top, chart_h, daily, axis[0], cls="failedl",
                    tips=[red_tip(d, f, m, v) for (d, _), f, m, v in zip(rows, reds, merged, daily)])
        y = top + chart_h + 70
        panel += 1

    section("What did it cost?")

    # The bot's own spend in dollars (factory.json: what its agent sessions cost, all hosts) and per merged bot PR
    fdays ={d: r for d, r in ((data.get("factory") or {}).get("days") or {}).items()
             if start and d >= start and r.get("usd") is not None}
    if start_i is not None and fdays:
        usd = {d: float(r["usd"]) for d, r in fdays.items()}
        prs = {d: r.get("churn_merged") or 0 for d, r in fdays.items()}
        spent, made = sum(usd.values()), sum(prs.values())
        y = running_total(
            y, usd, f"{panel} · Spend — {cfg.bot_name} cost in dollars, cumulative since {_fmt_day(start)}",
            lambda v: f"${v:,.0f}", lambda t: f"${t:,.0f} total",
            lambda d, n, t: f"${n:,.2f} this day ({prs[d]} merged PRs) · ${t:,.2f} since {_fmt_day(start)}"
                            + (" (today so far)" if d == today_s else ""),
            f"{made:,} merged {cfg.bot_name} PRs for ${spent:,.0f}")
        panel += 1
        per_pr = settled([usd[d] / prs[d] if prs.get(d) else None for d, _ in rows])
        top, chart_h = y, 120
        pr_axis = _nice_axis(max((v for v in per_pr if v is not None), default=1.0))
        frame(top, chart_h, pr_axis, f"{panel} · Cost per PR — {cfg.bot_name} dollars per merged PR, each day",
              lambda v: f"${v:g}")
        panel += 1
        line_series(top, chart_h, per_pr, pr_axis[0],
                    tips=[f"${v:.2f} per merged PR (${usd[d]:,.2f} for {prs[d]})" if v is not None else ""
                          for (d, _), v in zip(rows, per_pr)], cls="cum")
        if made:
            avg = spent / made
            spots = [index[d] for d in sorted(fdays) if d in index]
            ya = top + chart_h - chart_h * avg / pr_axis[0]
            out.append(f'<line class="avg" x1="{x_left(spots[0]):.1f}" x2="{x_left(spots[-1]) + slot:.1f}" '
                       f'y1="{ya:.1f}" y2="{ya:.1f}"/>')
            out.append(f'<text class="avgl" x="{x_left(spots[-1]) + slot:.1f}" y="{ya - 6:.1f}" text-anchor="end">'
                       f'{escape(f"avg ${avg:.2f} per PR since {_fmt_day(start)}")}</text>')
        y = top + chart_h + 70

    # Cost per resolved issue: the bot's dollars over the issues it did the work on (merged bot PRs), each day as a dot
    # and the average of the days so far (up to 7) as the line, from the first day with a bot-resolved issue: day 1 is
    # one day's figure, day 2 the average of two, and so on (owner 2026-10-24: no zero-filled days, no false trend).
    usd = settled([(fac_days.get(d) or {}).get("usd") if not start or d >= start else None for d, _ in rows])
    by_bot = settled([sc_days[d].get("resolved_by_bot") if d in sc_days else None for d, _ in rows])
    first = next((i for i, (u, r) in enumerate(zip(usd, by_bot)) if u is not None and r), None)
    if first is not None:
        usd = [u if i >= first else None for i, u in enumerate(usd)]
        by_bot = [r if i >= first and usd[i] is not None else None for i, r in enumerate(by_bot)]
        daily = [u / r if u is not None and r else None for u, r in zip(usd, by_bot)]
        roll = rolling(usd, by_bot)
        top, chart_h = y, 110
        axis = _nice_axis(max([1.0] + [v for v in roll if v is not None]) * 1.4)
        frame(top, chart_h, axis, f"{panel} · Cost per resolved issue — {cfg.bot_name} dollars per issue it resolved "
              "(dots: each day; line: average of the days so far, up to 7)", lambda v: f"${v:g}")
        daily_and_rolling(top, chart_h, daily, roll, axis[0],
                          [f"${u:,.0f} / {r} issues resolved with {cfg.bot_name} work = ${v:.2f}" if v is not None else ""
                           for u, r, v in zip(usd, by_bot, daily)],
                          [f"${v:.2f} per issue, average of the last {min(7, i - first + 1)} day(s)" if v is not None else ""
                           for i, v in enumerate(roll)], "cum")
        y = top + chart_h + 70
        panel += 1

    section("How close are the limits?")

    def big_legend(y: int, items: list[tuple[str, str]]) -> None:
        """A color key in a row of its own under the title, larger than `legend`: these colors carry the whole panel."""
        x = float(left)
        for label, css in items:
            out.append(f'<rect class="{css}" x="{x:.1f}" y="{y - 10}" width="12" height="12" rx="2"/>')
            out.append(f'<text class="biglbl" x="{x + 17:.1f}" y="{y}">{escape(label)}</text>')
            x += 17 + 7.4 * len(label) + 20

    # The limit in force: hours of each day, per host (hosts' minutes add up, so a day stays 24 h with two), then the main
    # limit of each hour, then how many bots were allowed against how many worked
    limit_days = [(i, d, fac_days[d]["limits"]) for i, (d, _) in enumerate(rows)
                  if view == "limits" and (fac_days.get(d) or {}).get("limits")]
    sheet_at, sheet_y = len(out), y
    if view == "limits":
        panel = 1
    if limit_days:
        top, chart_h = y, 240
        frame(top, chart_h, (24.0, 6.0), f"{panel} · Limit each day — hours per host each limit was the one in force",
              lambda v: f"{v:g} h", "Each minute gets the first thing that, if removed, would start another bot. It only "
              "sees launches: with every slot full it says code generation, even if merges are stuck behind CI")
        panel += 1
        big_legend(top - 9, [(label, css) for _, label, css in LIMITS])
        for i, day, lim in limit_days:
            hosts, base = lim.get("hosts") or 1, top + chart_h
            minutes = limit_counts(lim["minutes"])
            spans = [(label, css, minutes.get(key, 0) / 60 / hosts) for key, label, css in LIMITS]
            spans = [s for s in spans if s[2] >= 0.05]
            parts = []
            for _, css, v in spans:
                h = chart_h * v / 24
                base -= h
                parts.append(f'<rect class="{css} seg" x="{x_left(i) + (slot - bar_w) / 2:.1f}" y="{base:.1f}" '
                             f'width="{bar_w:.1f}" height="{h:.1f}"/>')
            tip = f"{_fmt_day(day)}{' (today so far)' if day == today_s else ''} · {hosts} host(s) · " + ", ".join(
                f"{label} {v:.1f} h" for label, _, v in spans)
            fade = ' class="partial"' if day == today_s else ""
            out.append(f'<g{fade}><title>{escape(tip)}</title>{"".join(parts)}</g>')
        y = top + chart_h + 70

        top, cell, cell_w = y, 15, (right - left) / 24
        out.append(f'<text class="h2" x="{pad}" y="{top - 30}">{panel} · Limit each hour — the main limit, by UTC hour</text>')
        panel += 1
        for hour in range(0, 24, 3):
            out.append(f'<text class="tick" x="{left + hour * cell_w:.1f}" y="{top - 6}">{hour:02d}:00</text>')
        for row, (_, day, lim) in enumerate(limit_days):
            cy = top + row * cell
            out.append(f'<text class="tick" x="{left - 8}" y="{cy + 11}" text-anchor="end">{_fmt_day(day)}</text>')
            for hour, counts in lim.get("hours", {}).items():
                folded = limit_counts(counts)
                key = max(folded, key=folded.get)
                label, css = next(((la, c) for k, la, c in LIMITS if k == key), ("Unknown", "lunk"))
                out.append(f'<rect class="{css}" x="{left + int(hour) * cell_w:.1f}" y="{cy}" width="{cell_w - 1.5:.1f}" '
                           f'height="{cell - 1.5}" rx="2"><title>{_fmt_day(day)} {hour}:00 UTC: {escape(label)}</title></rect>')
        y = top + len(limit_days) * cell + 56

    bots = [(i, d, fac_days[d]) for i, (d, _) in enumerate(rows)
            if view == "limits" and d != today_s and (fac_days.get(d) or {}).get("max_workers")
            and fac_days[d].get("worker_hours")]
    if bots:
        top, chart_h = y, 210
        bots_axis = _nice_axis(max(r["max_workers"] for _, _, r in bots))
        frame(top, chart_h, bots_axis, f"{panel} · Bots allowed vs working — average working each day, all hosts",
              lambda v: f"{v:g}", "The agy lane isn't counted in bots working. Bots allowed is one reading per day")
        panel += 1
        big_legend(top - 9, [("Bots allowed", "inkkey"), ("Working: new work", "ls1"), ("Working: fix loops", "ls2"),
                             ("Unused", "unused")])
        line = []
        for i, day, r in bots:
            hours_by = r["worker_hours"]
            new, fix = hours_by.get("new_work", 0) / 24, sum(v for k, v in hours_by.items() if k != "new_work") / 24
            allowed, x, y_at = r["max_workers"], x_left(i) + (slot - bar_w) / 2, lambda v: top + chart_h - chart_h * v / bots_axis[0]
            line += [f"{x_left(i):.1f},{y_at(allowed):.1f}", f"{x_left(i) + slot:.1f},{y_at(allowed):.1f}"]
            tip = (f"{_fmt_day(day)} · up to {allowed} bots · {new + fix:.1f} working on average "
                   f"({(new + fix) / allowed:.0%} of slots) · {(allowed - new - fix) * 24:.0f} bot-hours unused · idle with "
                   f"nothing launchable {r.get('idle_hours', 0):.1f} host-hours · paused {r.get('paused_hours', 0):.1f} host-hours")
            out.append(f'<g><title>{escape(tip)}</title>'
                       f'<rect class="unused" x="{x:.1f}" y="{y_at(allowed):.1f}" width="{bar_w:.1f}" '
                       f'height="{max(0.0, y_at(new + fix) - y_at(allowed)):.1f}"/>'
                       f'<rect class="ls2 seg" x="{x:.1f}" y="{y_at(new + fix):.1f}" width="{bar_w:.1f}" height="{y_at(new) - y_at(new + fix):.1f}"/>'
                       f'<rect class="ls1 seg" x="{x:.1f}" y="{y_at(new):.1f}" width="{bar_w:.1f}" height="{top + chart_h - y_at(new):.1f}"/></g>')
        out.append(f'<polyline class="maxline" points="{" ".join(line)}"/>')
        y = top + chart_h + 70
    waits = [(i, d, row["detail"]["busy_while_waiting"]) for i, (d, row) in enumerate(rows)
             if view == "limits" and (row.get("detail") or {}).get("busy_while_waiting")]
    if waits:
        top, chart_h = y, 170
        pools = [pool_on(cfg, d) or 0 for d, _ in rows]
        pool_size = max(pools)
        wait_axis = _nice_axis(max([pool_size] + [w["peak"] for _, _, w in waits]))
        frame(top, chart_h, wait_axis, f"{panel} · Runners in use while work waits — median, when {WAITING_RUNS}+ runs are queued",
              lambda v: f"{v:g}", "A long queue should fill the pool. A line that stays under the limit however long the queue "
              "gets means something other than free runners is holding jobs back")
        panel += 1
        for i, day, w in waits:
            h = chart_h * w["median"] / wait_axis[0]
            limit_note = f" · at the limit {w['at_limit']:.0%} of the time" if w.get("at_limit") is not None else ""
            tip = f"{_fmt_day(day)} · median {w['median']:g} running, peak {w['peak']:g}{limit_note} · {w['readings']} readings"
            fade = ' class="partial"' if day == today_s else ""
            out.append(f'<g{fade}><title>{escape(tip)}</title><path class="ls1" '
                       f'd="{_bar_path(x_left(i) + (slot - bar_w) / 2, top + chart_h - h, bar_w, h, 4)}"/></g>')
        if pool_size:
            limit_line(top, chart_h, wait_axis[0], pools)
            now = pools[-1]
            yl = top + chart_h - chart_h * now / wait_axis[0]
            limit_label(f"runner limit {now}" + (f" (was {min(p for p in pools if p)})" if min(p for p in pools if p) != now else ""),
                        yl, [i for i, _, w in waits if w["median"] >= 0.85 * pools[i]])
        y = top + chart_h + 70
    if view == "limits":
        if not limit_days and not bots and not waits:
            return None
        shift, foot = 116 - sheet_y, y + 116 - sheet_y - 30
        done = [d for _, d, _ in limit_days if d != today_s]
        lead = "The fleet's limit in force each day, and how much of its capacity it used."
        if done:
            lim = next(x for _, d, x in limit_days if d == done[-1])
            minutes, hosts = limit_counts(lim["minutes"]), lim.get("hosts") or 1
            key, top_min = max(((k, minutes.get(k, 0)) for k, _, _ in LIMITS if k != "unknown"), key=lambda kv: kv[1])
            label = next(la for k, la, _ in LIMITS if k == key)
            lead = f"{_fmt_day(done[-1])}, the last finished day: the main limit was {label}, {top_min / 60 / hosts:.1f} h per host."
        head = (f'<text class="h1" x="{pad}" y="34">{escape(cfg.heading)}: what limits the fleet</text>'
                f'<text class="lead" x="{pad}" y="54">{escape(lead)}</text>')
        notes = ["Limits: each minute gets the first thing that, if removed, would start another bot. Launches only: a full fleet "
                 "shows code generation at max, whatever waits downstream.",
                 "Days are UTC; faded marks are today so far. The agy lane isn't counted in bots working; bots allowed is one reading a day."]
        tail = "".join(f'<text class="meta" x="{pad}" y="{foot + 15 * i}">{escape(n)}</text>' for i, n in enumerate(notes))
        h = foot + 34
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {h}" width="{width}" height="{h}" role="img" '
                f'aria-label="{escape(cfg.heading)}: the limit in force each day and hour, and bots allowed against bots working">\n'
                f'<style>{STYLE}</style>\n<g class="root">\n  <rect class="bg" x="0.5" y="0.5" width="{width - 1}" '
                f'height="{h - 1}" rx="10"/>\n  {head}\n  <g transform="translate(0 {shift})">\n  '
                + "\n  ".join(out[sheet_at:]) + f'\n  </g>\n  {tail}\n</g>\n</svg>\n')

    # CI hours: every repo's runner hours each day where org readings cover it (the pool is shared), else this repo's
    # own figure, in a second color (owner 2026-10-30); the tip splits this repo's by origin. With a pool, a dotted line
    # marks what its runners can do in a day, and sits above the queue wait it explains
    details = [row.get("detail", {}) for _, row in rows]
    pool = cfg.runner_pool
    pools = [pool_on(cfg, d) for d, _ in rows]  # the limit in force each day (it was raised on the plan upgrade)
    pool = pools[-1] if pools else pool
    repo_hours = [runner_minutes(detail, pl) / 60 if runner_minutes(detail) is not None else None
                  for detail, pl in zip(details, pools)]
    org_hours = [None if (m := org_runner_minutes(detail, pl)) is None else m / 60 for detail, pl in zip(details, pools)]
    hours = [r if o is None else o for r, o in zip(repo_hours, org_hours)]
    any_org = any(o is not None for o in org_hours)
    repo_name = cfg.repo.split("/")[-1]
    known = sorted(v for v in hours if v)
    if known:
        top, chart_h = y, 150
        # a few days' estimates overshoot (a small sample of long runs x thousands of runs): fit the axis to 3x the
        # median day and mark the days above it, so they don't flatten the rest; the pool's ceiling stays in view
        ceilings = [pl * 24 if pl else 0 for pl in pools]
        ceiling = max(ceilings, default=0)
        hours_axis = _nice_axis(max(min(known[-1], 3 * known[len(known) // 2]), ceiling))
        hours_max = hours_axis[0]
        frame(top, chart_h, hours_axis, f"{panel} · CI hours — runner hours per day"
              + ("" if any_org else " (est., sampled)"), lambda v: f"{v:g}")
        panel += 1
        methods = [(css, words.split(" (")[0]) for css, words in map(runner_method, details)]
        keys = (("hexact", "measured (job times)"), ("hmeasured", "measured (readings)"), ("hsampled", "sampled estimate"),
                ("hold", "old small sample"))
        shown_keys = [(label, css) for css, label in keys if any(c == css for c, _ in methods)]
        if len(shown_keys) > 1:
            legend(top - 30, shown_keys)
        for i, ((day, row), v) in enumerate(zip(rows, hours)):
            if v is None:
                continue
            h = chart_h * min(v, hours_max) / hours_max
            split = runner_split([row], "sampled_min_by_origin")
            org = org_hours[i] is not None
            css, words = runner_method(details[i])
            whose = f"all repos, {words} · {repo_name} {repo_hours[i] or 0:,.0f} h" if org else words
            tip = (f"{_fmt_day(day)} · {v:,.0f} runner hours {whose}{' (today so far)' if day == today_s else ''} · "
                   f"{row['runs']['total']:,} runs" + (" · " + ", ".join(f"{k} {100 * f:.0f}%" for k, f in split) if split else ""))
            raw = runner_minutes(details[i])
            if not org and pools[i] and raw > pools[i] * 1440:
                tip += f" · the estimate ({raw / 60:,.0f} h) is over what {pools[i]} runners can do in a day: drawn at that ceiling"
            fade = ' class="partial"' if day == today_s and css not in ("hmeasured", "hexact") else ""  # a faded dark bar reads as an estimate
            out.append(f'<g{fade}><title>{escape(tip)}</title><path class="{css}" '
                       f'd="{_bar_path(x_left(i) + (slot - bar_w) / 2, top + chart_h - h, bar_w, h, 4)}"/></g>')
            if v > hours_max:
                out.append(f'<text class="clip" x="{x_mid(i):.1f}" y="{top - 8}" text-anchor="middle">▲ {v:,.0f} h</text>')
        if ceiling:
            limit_line(top, chart_h, hours_max, ceilings)
            now = ceilings[-1]
            yl = top + chart_h - chart_h * now / hours_max
            limit_label(f"runner max {now:,} h/day ({pool} runners)", yl,
                        [i for i, v in enumerate(hours) if v is not None and ceilings[i] and v >= 0.85 * ceilings[i]])
        y = top + chart_h + 70

    # Queue wait and CI cost per merged PR (sampled)
    wait_values = settled([detail.get("wait_p90") for detail in details])
    runner_values = settled([runner_minutes(detail, pl) / row["merged"] / 60 if runner_minutes(detail) is not None
                             and row["merged"] else None for (_, row), detail, pl in zip(rows, details, pools)])
    if any(v is not None for v in wait_values + runner_values):
        top, chart_h = y, 120
        wait_axis = _nice_axis(max((v for v in wait_values if v is not None), default=1.0))
        wait_max = wait_axis[0]
        frame(top, chart_h, wait_axis, f"{panel} · Speed — job queue wait (p90) per day, sampled (minutes)", lambda v: f"{v:g}")
        panel += 1
        for i, (day, row) in enumerate(rows):
            changes = row.get("detail", {}).get("ci_changes")
            if changes:
                prs = ", ".join(f'#{change["pr"]}' for change in changes[:6])
                out.append(f'<g><title>{_fmt_day(day)}: CI change(s) merged {escape(prs)}</title>'
                           f'<path class="markd" d="M{x_mid(i):.1f},{top - 9} l3,3 l-3,3 l-3,-3 Z"/></g>')
        line_series(top, chart_h, wait_values, wait_max, lambda v: f"{v:.1f}",
                    f"minutes · {cfg.sample_fraction:.0%} of each day's runs sampled")
        legend(top - 30, [("CI change merged", "markd")])
        y = top + chart_h + 70
        top = y
        runner_axis = (_nice_axis(cfg.cost_max) if cfg.cost_max
                       else _nice_axis(max((v for v in runner_values if v is not None), default=1.0)))
        runner_max = runner_axis[0]
        frame(top, chart_h, runner_axis, f"{panel} · CI load — runner hours per merged PR (est., sampled)", lambda v: f"{v:g}")
        panel += 1
        cost_tips = [f"{v:.2f} runner hours / merged PR" + (f" (above the {runner_max:g} h axis)" if v > runner_max else "")
                     if v is not None else "" for v in runner_values]
        line_series(top, chart_h, [None if v is None else min(v, runner_max) for v in runner_values], runner_max,
                    tips=cost_tips)
        for i, v in enumerate(runner_values):
            if v is not None and v > runner_max:
                out.append(f'<text class="clip" x="{x_mid(i):.1f}" y="{top - 8}" text-anchor="middle">▲ {v:.0f} h</text>')
        y = top + chart_h + 70
    else:
        out.append(f'<text class="h2" x="{pad}" y="{y - 30}">{panel} · Speed and cost</text>')
        panel += 1
        out.append(f'<text class="meta" x="{pad}" y="{y - 12}">No sampled CI capacity history yet.</text>')
        y += 20

    # Efficiency: share of run minutes early cancellation saved (est.) and share of runs that failed
    proof_detail = ["CI workflow-run outcomes; not a per-PR quality score"]
    reruns = rerun_split(finished(rows, today)[-7:])
    if reruns:
        total, passed, failed = sum(item[1] for item in reruns), sum(item[2] for item in reruns), sum(item[3] for item in reruns)
        proof_detail.append(f"Reruns that passed: {_fmt(passed / (passed + failed) if passed + failed else None, 'pct')} "
                            f"({passed} passed, {failed} failed again; {total} total)")
        proof_detail.extend(f"{name}: {count} reruns, {ok} passed, {again} failed again" for name, count, ok, again in reruns[:12])
    saved_values, saved_tips, failed_values, failed_tips, failed_few = [], [], [], [], []
    for _, row in rows:
        c = row.get("detail", {}).get("cancel_savings")
        share = saved_share(c) if c else None
        saved_values.append(None if share is None else 100 * share)
        if share is None:
            saved_tips.append("")
        else:
            unpriced = f', {c["unpriced"]} not priced' if c["unpriced"] else ""
            saved_tips.append(f'{share * 100:.1f}% of run minutes saved by early cancellation (est. {c["saved_min_est"]:,} '
                              f'of {c["wall_min"] + c["saved_min_est"]:,} min; {c["cancelled"]} runs cancelled{unpriced})')
        ok, bad = judged_runs(row)
        judged = ok + bad
        bot_note = " · the bot's own workflows left out" if (row.get("detail") or {}).get("bot_outcomes") else ""
        few = bool(judged) and judged < FAILED_MIN_RUNS
        failed_values.append(100 * bad / judged if judged and not few else None)
        failed_few.append((100 * bad / judged, judged) if few else None)
        failed_tips.append(f'{100 * bad / judged:.1f}% of runs failed ({bad:,} of {judged:,} CI runs that '
                           f'passed or failed{bot_note})' if judged and not few else "")
    saved_values, failed_values, failed_few = settled(saved_values), settled(failed_values), settled(failed_few)
    top, chart_h = y, 120
    pct_axis = _nice_axis(max([1.0] + [v for v in saved_values + failed_values if v is not None]))
    frame(top, chart_h, pct_axis, f"{panel} · Efficiency — % of run minutes saved by early cancellation (est.) and % of runs failed",
          lambda v: f"{v:g}%", ". ".join(proof_detail))
    line_series(top, chart_h, saved_values, pct_axis[0], tips=saved_tips, cls="saved")
    line_series(top, chart_h, failed_values, pct_axis[0], tips=failed_tips, cls="failedl")
    for i, few in enumerate(failed_few):  # too few runs for a rate: a mark with its count, off the axis
        if few:
            pct, n = few
            out.append(f'<text class="clip" x="{x_mid(i):.1f}" y="{top - 8}" text-anchor="middle"><title>'
                       f'{escape(_fmt_day(rows[i][0]))}: {pct:.0f}% of runs failed, but only {n} CI run{"s" * (n != 1)} '
                       f'passed or failed (under {FAILED_MIN_RUNS}): not drawn as a rate</title>▲ {pct:.0f}% · {n} run'
                       f'{"s" * (n != 1)}</text>')
    legend(top - 30, [("minutes saved (est.)", "saved"), ("runs failed", "failed")])
    y = top + chart_h + 70
    panel += 1

    # GitHub API: the shared token's busiest hour each day, against its limit (owner 2026-10-24: the quota ran out and
    # the merge bot, which shares it, stopped merging). From the orchestrator's own quota readings (factory.json "api").
    api = [(fac_days.get(d) or {}).get("api") or {} for d, _ in rows]
    if any(x.get("peak_hour") for x in api):
        top, chart_h = y, 110
        limit = 5000
        axis = _nice_axis(max([limit] + [x.get("peak_hour") or 0 for x in api]))
        frame(top, chart_h, axis, f"{panel} · GitHub API — calls in the busiest hour each day on the shared token "
              f"(limit {limit:,}/h; red: readings that found it exhausted)", lambda v: f"{v:,.0f}")
        yl = top + chart_h - chart_h * limit / axis[0]
        out.append(f'<line class="avg" x1="{left}" x2="{right}" y1="{yl:.1f}" y2="{yl:.1f}"/>')
        limit_label(f"limit {limit:,}/h", yl, [i for i, x in enumerate(api) if (x.get("peak_hour") or 0) >= 0.85 * limit])
        for i, ((day, _), x) in enumerate(zip(rows, api)):
            v = x.get("peak_hour")
            if not v:
                continue
            h = chart_h * v / axis[0]
            bx = x_left(i) + (slot - bar_w) / 2
            cls = "failed" if x.get("readings_at_zero") else "hours"
            callers = ", ".join(f"{k} {n}" for k, n in list((x.get("churn_by_caller") or {}).items())[:4])
            tip = (f"{_fmt_day(day)}: busiest hour {v:,} calls; {x.get('readings_at_zero', 0)} readings at 0; churn made "
                   f"{x.get('churn_calls', 0):,} calls that day ({callers})")
            out.append(f'<g><title>{escape(tip)}</title><rect class="{cls}" x="{bx:.1f}" y="{top + chart_h - h:.1f}" '
                       f'width="{bar_w:.1f}" height="{h:.1f}" rx="2"/>'
                       + (f'<text class="vl" x="{bx + bar_w / 2:.1f}" y="{top + chart_h - h - 4:.1f}" text-anchor="middle">'
                          f'{x["readings_at_zero"]}×0</text>' if x.get("readings_at_zero") else "") + "</g>")
        y = top + chart_h + 70
        panel += 1

    # GitHub writes: each account's busiest hour of content-creating writes, against the ~500/h secondary-limit guidance
    writes = [(sc_days.get(d) or {}).get("writes") or {} for d, _ in rows]
    if any(writes):
        totals: Counter = Counter()
        for w in writes:
            for a, v in w.items():
                totals[a] += v.get("total", 0)
        actors = [a for a, _ in totals.most_common(3)]
        top, chart_h = y, 110
        axis = _nice_axis(max([WRITE_GUIDE_H] + [w.get(a, {}).get("busiest_hour", 0) for w in writes for a in actors]))
        frame(top, chart_h, axis, f"{panel} · GitHub writes — busiest hour per account", lambda v: f"{v:g}",
              "comments, label, milestone and state changes, merges, new PRs and issues; GitHub's secondary limits are "
              f"about {WRITE_GUIDE_H} content-creating requests an hour and {WRITE_GUIDE_MIN} a minute per account, "
              "the same on every plan")
        yl = top + chart_h - chart_h * WRITE_GUIDE_H / axis[0]
        out.append(f'<line class="avg" x1="{left}" x2="{right}" y1="{yl:.1f}" y2="{yl:.1f}"/>')
        limit_label(f"~{WRITE_GUIDE_H}/h", yl, [i for i, w in enumerate(writes)
                                                if any(w.get(a, {}).get("busiest_hour", 0) >= 0.85 * WRITE_GUIDE_H for a in actors)])
        for a, cls in zip(actors, ("cum", "failedl", "saved")):
            line_series(top, chart_h, [w[a]["busiest_hour"] if a in w else None for w in writes], axis[0], cls=cls,
                        tips=[f"{a}: busiest hour {w[a]['busiest_hour']} writes"
                              + (f", busiest minute {w[a]['busiest_minute']} (limit ~{WRITE_GUIDE_MIN})"
                                 if "busiest_minute" in w[a] else "")
                              + f", {w[a]['total']} that day" if a in w else "" for w in writes])
        legend(top - 30, [(a, c) for a, c in zip(actors, ("bot", "failed", "saved"))])
        y = top + chart_h + 70
        panel += 1

    section("")
    prefixes = ", ".join(cfg.bot_prefixes)
    out.append(f'<text class="meta" x="{pad}" y="{y}">Source: GitHub API. Days are UTC; faded marks are today so far.</text>')
    y += 15
    out.append(f'<text class="meta" x="{pad}" y="{y}">{escape(sampling_note(cfg)).capitalize()}.</text>')
    out.append(f'<text class="meta" x="{pad}" y="{y + 15}">'
               + escape((f"{cfg.bot_name} = PRs from {prefixes} branches. " if prefixes else "")
                        + "Other agents = agent branch prefixes or PR-body markers. Failed % is per workflow run, not per PR; "
                          "minutes saved is estimated.") + '</text>')
    height = y + 34
    body = "\n  ".join(out)
    merged_total = sum(row["merged"] for _, row in rows)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
            f'role="img" aria-label="{escape(cfg.heading)}: delivery, quality, cost and CI capacity per day'
            f'{f", before and with {escape(cfg.bot_name)}" if start else ""}; '
            f'{merged_total:,} merged PRs in the selected period">\n'
            f'<style>{STYLE}</style>\n<g class="root">\n  <rect class="bg" x="0.5" y="0.5" width="{width - 1}" '
            f'height="{height - 1}" rx="10"/>\n  {body}\n</g>\n</svg>\n')


# ---------------------------------------------------------------- factory scorecard
# Owner 2026-10-24: merged PRs are motion, not results, and most people don't know what a PR count means. The
# dashboard adds what people ask of a code factory: issues opened (by whom) and closed, first-pass rate, change
# failure rate and cost per resolved issue; a separate goals sheet (goals.svg) shows the progress of whatever the
# factory is pointed at. GitHub-side figures are exact search counts; first-pass, spend and goals come from the
# orchestrator's factory.json (churn).
SCORE_DAYS = 21
ISSUE_SEARCH = """query($q: String!, $after: String) {
  search(query: $q, type: ISSUE, first: 50, after: $after) {
    issueCount pageInfo { hasNextPage endCursor }
    nodes { ... on Issue { number createdAt closedAt author { login __typename } bodyText
      timelineItems(itemTypes: [CROSS_REFERENCED_EVENT, CLOSED_EVENT], last: 60) { nodes { __typename
        ... on CrossReferencedEvent { source { ... on PullRequest { merged mergedAt headRefName } } }
        ... on ClosedEvent { closer { ... on PullRequest { headRefName } } } } } } }
  }
}"""
COUNT_SEARCH = """query($q: String!) { search(query: $q, type: ISSUE, first: 1) { issueCount } }"""
AGENT_ISSUE_MARKERS = r"Sibling gap|Found by (?:churn|an agent)|churn run|agy-authored"


def search_count(q: str) -> int:
    return int(gh_graphql(COUNT_SEARCH, q=q)["search"]["issueCount"])


def search_issues(q: str) -> list[dict]:
    out, after = [], None
    for _ in range(10):
        vars_ = {"q": q, **({"after": after} if after else {})}
        sr = gh_graphql(ISSUE_SEARCH, **vars_)["search"]
        out += [n for n in sr["nodes"] if n]
        if not sr["pageInfo"]["hasNextPage"]:
            break
        after = sr["pageInfo"]["endCursor"]
    return out


def issue_origin(node: dict, cfg: Config) -> str:
    """automation (a bot account), agent (an agent marker in the body: agents file the sibling gaps they find), or
    owner (everyone else: the people who decide what the factory works on)."""
    author = node.get("author") or {}
    login = str(author.get("login", ""))
    if author.get("__typename") == "Bot" or login.endswith("[bot]") or login == "github-actions":
        return "automation"
    body = node.get("bodyText") or ""
    if (cfg.agent_markers and re.search(cfg.agent_markers, body, re.I)) or re.search(AGENT_ISSUE_MARKERS, body, re.I):
        return "agent"
    return "owner"


def bot_worked(node: dict, cfg: Config) -> bool:
    """The issue had the bot's work merged: a merged PR from a bot branch referenced it, or a bot PR closed it. Owner
    2026-10-24: cost per resolved issue divides the bot's spend by THESE, not by every issue people resolved too (on
    the bot's first part-day, $12 over 18 mostly human-resolved issues read as $0.66 and drew a false trend)."""
    if not cfg.bot_prefixes:
        return False
    bot = lambda b: any(str(b or "").startswith(p) for p in cfg.bot_prefixes)  # noqa: E731
    closed = _iso(node["closedAt"]) if node.get("closedAt") else None
    for e in ((node.get("timelineItems") or {}).get("nodes") or []):
        src = e.get("source") or {}
        if bot((e.get("closer") or {}).get("headRefName")):
            return True
        # a bot PR merged by the time the issue closed (an hour's slack for the close that follows a merge); a later
        # slice that only mentions the closed issue ("Part of #n") did not resolve it
        if src.get("merged") and bot(src.get("headRefName")) and src.get("mergedAt") and \
                (closed is None or _iso(src["mergedAt"]) <= closed + timedelta(hours=1)):
            return True
    return False


def fetch_scorecard_day(repo: str, day: str, cfg: Config) -> dict:
    """One day's issue flow and change failures (about 6 GraphQL searches)."""
    base = f"repo:{repo} is:issue"
    resolved = search_issues(f"{base} closed:{day} reason:completed")
    hours = sorted((_iso(n["closedAt"]) - _iso(n["createdAt"])).total_seconds() / 3600 for n in resolved
                   if n.get("closedAt") and n.get("createdAt"))
    opened = Counter(issue_origin(n, cfg) for n in search_issues(f"{base} created:{day}"))
    return {
        "resolved": len(resolved),
        "resolved_by_bot": sum(bot_worked(n, cfg) for n in resolved),
        "resolved_by_origin": dict(Counter(issue_origin(n, cfg) for n in resolved)),
        "resolve_h_median": round(_pct(hours, 0.5), 1) if hours else None,
        "not_planned": search_count(f'{base} closed:{day} reason:"not planned"'),
        "closed": search_count(f"{base} closed:{day}"),
        "opened": sum(opened.values()), "opened_by_origin": dict(opened),
        **(red_main_day(repo, day, cfg.red_main_label) if cfg.red_main_label else {}),
    }


RED_SEARCH = """query($q: String!) { search(query: $q, type: ISSUE, first: 100) { nodes { ... on Issue { createdAt closedAt } } } }"""


def red_main_day(repo: str, day: str, label: str) -> dict:
    """Times main went red that day: issues with the main-watch label opened that day (one per failing check), how many
    are still open, and the median hours each took to go green. Owner 2026-10-25: this replaces matching "Revert" /
    "regression" in merged PR titles, which this repo never uses for a fix of a broken main (0 real hits in 2,500
    merges, and its 2 hits were a perf report and a ReDoS test)."""
    nodes = [n for n in gh_graphql(RED_SEARCH, q=f'repo:{repo} is:issue label:"{label}" created:{day}')["search"]["nodes"]
             if n]
    hours = sorted((_iso(n["closedAt"]) - _iso(n["createdAt"])).total_seconds() / 3600 for n in nodes if n.get("closedAt"))
    return {"red_main": len(nodes), "red_main_open": sum(not n.get("closedAt") for n in nodes),
            "red_main_h_median": round(_pct(hours, 0.5), 1) if hours else None}


# GitHub's secondary limits count content-creating writes per account (~80/min, ~500/h by its published guidance), apart
# from the hourly quota. Owner 2026-10-24: watch them. A day's writes by actor and hour, from the repo's own records:
# comments, write-type issue/PR events (labels, closes, ready, merges) and the PRs and issues opened.
WRITE_EVENTS = ("labeled", "unlabeled", "closed", "reopened", "ready_for_review", "convert_to_draft", "renamed",
                "assigned", "unassigned", "review_requested", "merged", "head_ref_force_pushed",
                # 2026-12-05: the Dec 2 retag set 198 milestones in its busiest hour; uncounted, that hour read 867, not ~1,065
                "milestoned", "demilestoned", "locked", "unlocked")
# GitHub's "in general" content-creation limits per account (docs, 2026-12-05): the same on every plan; only apps owned by
# a GitHub Enterprise Cloud organisation get a higher PRIMARY quota (15,000/h), and these secondary ones do not move.
WRITE_GUIDE_H = 500
WRITE_GUIDE_MIN = 80
CREATED_SEARCH = """query($q: String!, $after: String) { search(query: $q, type: ISSUE, first: 100, after: $after) {
  pageInfo { hasNextPage endCursor }
  nodes { ... on PullRequest { createdAt author { login } } ... on Issue { createdAt author { login } } } } }"""


def fetch_writes_day(repo: str, day: str, max_pages: int = 60) -> dict:
    """{actor: {"total", "busiest_hour", "hours": {HH: n}}} for one UTC day. Issue events have no date filter, so they
    are read newest first down to the day (recent days only: about 30 pages for a busy day)."""
    hours: dict[str, Counter] = {}
    minutes: dict[str, Counter] = {}  # the 80/min limit is the one a bulk script trips first

    def add(actor: str | None, stamp: str) -> None:
        if actor and stamp.startswith(day):
            hours.setdefault(actor, Counter())[stamp[11:13]] += 1
            minutes.setdefault(actor, Counter())[stamp[11:16]] += 1

    for page in range(1, max_pages + 1):
        got = gh_json(f"repos/{repo}/issues/comments?since={day}T00:00:00Z&sort=created&direction=asc&per_page=100"
                      f"&page={page}")
        for c in got:
            add((c.get("user") or {}).get("login"), c["created_at"])
        if len(got) < 100 or (got and got[-1]["created_at"][:10] > day):
            break
    for page in range(1, max_pages + 1):
        got = gh_json(f"repos/{repo}/issues/events?per_page=100&page={page}")
        for e in got:
            if e.get("event") in WRITE_EVENTS:
                add((e.get("actor") or {}).get("login"), e["created_at"])
        if len(got) < 100 or (got and got[-1]["created_at"][:10] < day):
            break
    for kind in ("pr", "issue"):
        after = None
        for _ in range(10):
            sr = gh_graphql(CREATED_SEARCH, q=f"repo:{repo} is:{kind} created:{day}",
                            **({"after": after} if after else {}))["search"]
            for n in sr["nodes"]:
                if n:
                    add((n.get("author") or {}).get("login"), n["createdAt"])
            if not sr["pageInfo"]["hasNextPage"]:
                break
            after = sr["pageInfo"]["endCursor"]
    return {a: {"total": sum(c.values()), "busiest_hour": max(c.values()), "busiest_minute": max(minutes[a].values()),
                "hours": dict(sorted(c.items()))}
            for a, c in sorted(hours.items(), key=lambda kv: -sum(kv[1].values()))}


def collect_scorecard(cfg: Config, data: dict, today: date, days: int = SCORE_DAYS) -> dict:
    sc = data.get("scorecard") or {"days": {}}
    window = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    for d in window:  # finished days once, the recent ones on every run
        if d not in sc["days"] or d >= (today - timedelta(days=REFRESH_DAYS - 1)).isoformat() or \
                (cfg.red_main_label and "red_main" not in sc["days"][d]):  # a day counted before the red-main label
            try:
                sc["days"][d] = fetch_scorecard_day(cfg.repo, d, cfg)
            except RuntimeError as e:
                print(f"::warning::scorecard for {d} not refreshed: {e}", file=sys.stderr)
    for d in window[-REFRESH_DAYS:]:  # writes: the recent days only (issue events are read newest first)
        try:
            sc["days"].setdefault(d, {})["writes"] = fetch_writes_day(cfg.repo, d)
        except RuntimeError as e:
            print(f"::warning::writes for {d} not counted: {e}", file=sys.stderr)
    sc["open_now"] = search_count(f"repo:{cfg.repo} is:issue is:open")
    sc["open_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    return sc


# ---------------------------------------------------------------- goals sheet
# Owner 2026-10-24: the dashboard shows the factory's project-independent numbers; goals.svg shows the progress of
# whatever the factory is pointed at. The orchestrator publishes each goal in factory.json["goals"] in one generic shape:
# {id, title, unit, levels (low -> high), target, group_label, measured, history {day: {level: n}},
#  groups {group: {level: n}}, blockers [{name, group, holes, note, issues}]}.
LEVEL_CLASSES = ("failed", "bots", "agent", "other", "agents", "people")  # lowest level red ... highest blue/purple


def render_goals(data: dict, today: date, cfg: Config) -> str | None:
    goals = (data.get("factory") or {}).get("goals") or []
    if not goals:
        return None
    width, pad = 920, 24
    out, y = [], 34
    out.append(f'<text class="h1" x="{pad}" y="{y}">{escape(cfg.repo)}: goal progress</text>')
    out.append(f'<text class="lead" x="{pad}" y="{y + 20}">What the factory is pointed at, and how far it has got. '
               'The main dashboard has the numbers that hold for any project.</text>')
    y += 52
    for g in goals:
        levels, target = list(g.get("levels") or []), g.get("target")
        cls = {lv: ("agents" if lv == target else LEVEL_CLASSES[min(i, 3)]) for i, lv in enumerate(levels)}
        for lv in levels[levels.index(target) + 1:] if target in levels else []:
            cls[lv] = "people"  # above the target
        hist = {d: v for d, v in sorted((g.get("history") or {}).items())}
        now_lv = (list(hist.values())[-1] if hist else {}) or {}
        total = sum(now_lv.values())
        days = list(hist)
        first = hist[days[0]] if days else {}
        week = next((hist[d] for d in days if d >= (today - timedelta(days=7)).isoformat()), first)
        at = sum(now_lv.get(lv, 0) for lv in levels[levels.index(target):]) if target in levels else 0
        at_first = sum(first.get(lv, 0) for lv in levels[levels.index(target):]) if target in levels else 0
        at_week = sum(week.get(lv, 0) for lv in levels[levels.index(target):]) if target in levels else 0
        blockers = g.get("blockers") or []
        groups = g.get("groups") or {}
        done_groups = sum(1 for c in groups.values() if sum(c.values()) and
                          sum(c.get(lv, 0) for lv in levels[levels.index(target):]) == sum(c.values()))
        out.append(f'<text class="h2" x="{pad}" y="{y + 12}">{escape(g.get("title", g.get("id", "goal")))}</text>')
        out.append(f'<text class="meta" x="{width - pad}" y="{y + 12}" text-anchor="end">target {escape(str(target))} · '
                   f'measured {escape(str(g.get("measured") or "?").replace("T", " "))}</text>')
        y += 24
        unit = g.get("unit", "items")
        below = [f"{lv} {now_lv.get(lv, 0)}" for lv in levels if lv in now_lv and (target not in levels or
                                                                                   levels.index(lv) < levels.index(target))]
        tiles = [
            (f"AT {target} OR ABOVE", f"{at} of {total}", f"{100 * at / total:.0f}% of {unit}" if total else ""),
            ("CHANGE", f"{at - at_first:+d}", f"since {_fmt_day(days[0])}; {at - at_week:+d} in 7 days" if days else ""),
            (f"BELOW {target}", f"{total - at}", " · ".join(below)),
            ("BLOCKED", f"{len(blockers)}", f"{sum(1 for b in blockers if not b.get('issues'))} with no open issue · "
             f"{sum(int(b.get('holes') or 0) for b in blockers)} holes"),
            (f"{str(g.get('group_label', 'group')).upper()}S DONE", f"{done_groups} of {len(groups)}",
             f"every {unit[:-1] if unit.endswith('s') else unit} at {target}+"),
        ]
        tw = (width - 2 * pad - 4 * 10) / 5
        for i, (k, v, sub) in enumerate(tiles):
            x = pad + i * (tw + 10)
            out.append(f'<rect class="tile" x="{x:.1f}" y="{y}" width="{tw:.1f}" height="70" rx="8"/>'
                       f'<text class="k" x="{x + 12:.1f}" y="{y + 18}">{escape(k)}</text>'
                       f'<text class="v" x="{x + 12:.1f}" y="{y + 43}">{escape(v)}</text>'
                       f'<text class="sub" x="{x + 12:.1f}" y="{y + 60}">{escape(sub)}</text>')
        y += 96

        # level mix over time
        if days:
            top, chart_h, left, right = y + 18, 150, pad + 36, width - pad
            out.append(f'<text class="h2" x="{pad}" y="{y + 4}">{escape(unit.capitalize())} by level, each measured day</text>')
            mx, step = _nice_axis(max(sum(v.values()) for v in hist.values()) * 1.12 or 1)  # headroom for the labels
            for t in range(round(mx / step) + 1):
                yy = top + chart_h - chart_h * t * step / mx
                out.append(f'<line class="{"base" if t == 0 else "grid"}" x1="{left}" x2="{right}" y1="{yy:.1f}" y2="{yy:.1f}"/>'
                           f'<text class="tick" x="{left - 6}" y="{yy + 3:.1f}" text-anchor="end">{t * step:g}</text>')
            slot = (right - left) / max(len(days), 1)
            bw = min(48.0, slot * 0.7)
            for i, d in enumerate(days):
                x, yy = left + i * slot + (slot - bw) / 2, top + chart_h
                for lv in levels:
                    v = hist[d].get(lv, 0)
                    if v:
                        h = chart_h * v / mx
                        out.append(f'<rect class="{cls[lv]} seg" x="{x:.1f}" y="{yy - h:.1f}" width="{bw:.1f}" height="{h:.1f}">'
                                   f'<title>{_fmt_day(d)}: {v} {unit} at {lv}</title></rect>')
                        yy -= h
                n_at = sum(hist[d].get(lv, 0) for lv in levels[levels.index(target):]) if target in levels else 0
                out.append(f'<text class="vl" x="{x + bw / 2:.1f}" y="{yy - 4:.1f}" text-anchor="middle">{target} {n_at}</text>'
                           f'<text class="tick" x="{x + bw / 2:.1f}" y="{top + chart_h + 14}" text-anchor="middle">'
                           f'{_fmt_day(d)}</text>')
            lx = right
            for lv in reversed(levels):
                lx -= 46
                out.append(f'<rect class="{cls[lv]}" x="{lx:.1f}" y="{y - 4}" width="10" height="10" rx="2"/>'
                           f'<text class="lbl" x="{lx + 14:.1f}" y="{y + 5}">{escape(lv)}</text>')
            y = top + chart_h + 40

        # by group: one 100% bar each, best first
        if groups:
            label = str(g.get("group_label", "group"))
            out.append(f'<text class="h2" x="{pad}" y="{y}">By {escape(label)}: share at each level (count at {target}+ / total)</text>')
            y += 12
            name_w, bar_l, bar_r = 190, pad + 196, width - pad - 70
            order = sorted(groups.items(), key=lambda kv: (-(sum(kv[1].get(lv, 0) for lv in levels[levels.index(target):])
                                                            / max(1, sum(kv[1].values()))), kv[0]))
            for name, c in order:
                n = sum(c.values())
                x = bar_l
                out.append(f'<text class="lbl" x="{pad + name_w:.1f}" y="{y + 11}" text-anchor="end">{escape(_short(name, 30))}</text>')
                for lv in levels:
                    v = c.get(lv, 0)
                    if v:
                        w = (bar_r - bar_l) * v / n
                        out.append(f'<rect class="{cls[lv]} seg" x="{x:.1f}" y="{y + 2}" width="{w:.1f}" height="12">'
                                   f'<title>{escape(name)}: {v} of {n} at {lv}</title></rect>')
                        x += w
                k = sum(c.get(lv, 0) for lv in levels[levels.index(target):])
                out.append(f'<text class="vl" x="{bar_r + 8:.1f}" y="{y + 12}">{k}/{n}</text>')
                y += 18
            y += 22

        # blockers
        if blockers:
            out.append(f'<text class="h2" x="{pad}" y="{y}">Blocked: not translated whole ({len(blockers)})</text>')
            y += 18
            cols = [(pad, "program"), (pad + 170, label if groups else "group"), (pad + 380, "holes"), (pad + 430, "issues"),
                    (pad + 540, "why")]
            for x, h in cols:
                out.append(f'<text class="k" x="{x}" y="{y}">{escape(h.upper())}</text>')
            y += 6
            for b in sorted(blockers, key=lambda b: (bool(b.get("issues")), -int(b.get("holes") or 0)))[:12]:
                y += 16
                iss = ", ".join(f"#{n}" for n in (b.get("issues") or [])[:3]) or "none"
                vals = [_short(Path(str(b.get("name"))).name, 24), _short(str(b.get("group")), 30), str(b.get("holes") or 0),
                        iss, _short(str(b.get("note") or ""), 52)]
                for n_col, ((x, _), v) in enumerate(zip(cols, vals)):
                    klass = "noissue" if n_col == 3 and v == "none" else "lbl"  # nobody is on it: the one to act on
                    out.append(f'<text class="{klass}" x="{x}" y="{y}">{escape(v)}</text>')
            y += 28
        y += 10
    out.append(f'<text class="meta" x="{pad}" y="{y}">Source: the factory&apos;s own goal measurements (factory.json '
               '"goals", published by the orchestrator). A goal is any ordered set of levels with a target.</text>')
    height = y + 20
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
            f'role="img" aria-label="{escape(cfg.repo)} goal progress">\n<style>{STYLE}</style>\n<g class="root">\n'
            f'  <rect class="bg" x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="10"/>\n  '
            + "\n  ".join(out) + "\n</g>\n</svg>\n")


# ---------------------------------------------------------------- PR quality (quality.svg, owner 2026-10-26)
# What the orchestrator's PR-size rule rests on, for the whole fleet (factory.json's combined `days`, every host summed):
# how often a merged PR needed a fix, by its hand-written file count, and what broke when one did. From factory.json
# days: "quality" {by_size {bucket: {merged, fixed}}, causes {cause: n}, fix_runs} and "first_pass" {merged,
# first_pass} (promoter-bot #72). Owner 2026-10-26 (later): a daily chart, plain lines, bold larger labels -- each day's
# point is the trailing QUALITY_WINDOW days, so a new point lands every day without one day's few PRs swinging a line.
# fixed order: the hue follows the bucket. 6, 7 and 8+ are recorded apart since 2026-11-18 (owner: the 5-file cap works,
# so are 6 and 7 files ok too?); days recorded before that, and a host not yet updated, carry one "6+" lump (QUALITY_LUMP)
# Owner 2026-12-09: 8, 9 and 10+ are recorded apart too (promoter-bot SIZE_BUCKETS); days recorded before that carry one
# "8+" lump (QUALITY_LUMP8), kept and shown as its own row until it ages out of the table's window.
QUALITY_SIZES = (("1-2", "s1"), ("3-4", "s3"), ("5", "s2"), ("6", "s4"), ("7", "s5"), ("8", "s6"), ("9", "n"), ("10+", "n"))
QUALITY_LUMP = "6+"
QUALITY_LUMP8 = "8+"
QUALITY_CAUSES = (("stale", "derived file not refreshed", "s1"), ("conflict", "conflict with main", "s3"),
                  ("collateral", "broke other tests", "s2"), ("env", "main red / flake / infra", "s4"))
QUALITY_OTHER = ("own_test", "review", "other", "unlabelled")  # folded into one neutral line
QUALITY_MIN_N = 3  # a week's bucket rate (the weekly table) counts from 3 merged PRs up
QUALITY_WEEKS = 16
QUALITY_WINDOW = 7  # days summed into each daily point
QUALITY_DAY_MIN_N = 5  # a window's bucket rate is drawn from 5 merged PRs up; fewer is a gap in the line
QUALITY_DAYS = 120
QUALITY_SIZE_WINDOW = 14  # days behind each point of the size lines: 7 and 8+ file PRs are too rare for a week
QUALITY_TABLE_DAYS = 14  # the by-size table and its intervals (owner 2026-12-09: the last two weeks only)
# Owner 2026-12-05: the 6, 7 and 8+ lines never got data. Since 2026-11-13 only a launcher-granted file-cap exception lets a
# worker go past 5 files, so 6+ PRs fell to ~2% (20 of 1,009 Nov 14 - Dec 4), about one a day: split three ways, a 14-day
# window almost never held QUALITY_DAY_MIN_N of one size. The chart now draws ONE "6+ files" line (6 + 7 + 8+ + the old
# lump); the table keeps every size apart under it, each with its wide interval.
QUALITY_SIX_UP = ("6", "7", "8", "9", "10+", QUALITY_LUMP8, QUALITY_LUMP)
QUALITY_BACKFILL_FILE = "quality_backfill.json"


def apply_quality_backfill(factory: dict, fix: dict) -> int:
    """Corrections to factory.json's quality.by_size (quality_backfill.json on the dashboard branch): {"hosts": {host:
    {day: {"expect": by_size, "by_size": by_size}}}}. Each host republishes its whole record from its own disk, so a fix
    written into factory.json itself is lost at that host's next push; this file is not. A correction is applied to the
    combined day (the difference between by_size and expect, bucket by bucket) only while the host's recorded by_size
    still equals `expect`: a day the host has re-recorded since is left as recorded, never counted twice. Returns how
    many were applied."""
    hosts, days, applied = factory.get("hosts") or {}, factory.get("days") or {}, 0
    for host, per_day in (fix.get("hosts") or {}).items():
        for day, c in (per_day or {}).items():
            expect, new = c.get("expect") or {}, c.get("by_size") or {}
            rec = ((hosts.get(host) or {}).get(day) or {}).get("quality") or {}
            if not expect or rec.get("by_size") != expect or day not in days:
                continue
            by_size = days[day].setdefault("quality", {}).setdefault("by_size", {})
            for b in {*expect, *new}:
                slot = by_size.setdefault(b, {"merged": 0, "fixed": 0})
                for k in ("merged", "fixed"):
                    slot[k] = slot.get(k, 0) + (new.get(b) or {}).get(k, 0) - (expect.get(b) or {}).get(k, 0)
            applied += 1
    return applied


def _quality_zero() -> dict:
    return {"by_size": {b: {"merged": 0, "fixed": 0} for b in [*(b for b, _ in QUALITY_SIZES), QUALITY_LUMP8, QUALITY_LUMP]},
            "causes": {}, "fix_runs": 0, "merged": 0, "first_pass": 0}


def _quality_add(acc: dict, row: dict) -> None:
    q, fp = row.get("quality") or {}, row.get("first_pass") or {}
    for b, v in (q.get("by_size") or {}).items():  # an unknown bucket is kept, never dropped (a rename must not lose data)
        slot = acc["by_size"].setdefault(b, {"merged": 0, "fixed": 0})
        slot["merged"] += v.get("merged", 0)
        slot["fixed"] += v.get("fixed", 0)
    for c, k in (q.get("causes") or {}).items():
        acc["causes"][c] = acc["causes"].get(c, 0) + k
    acc["fix_runs"] += q.get("fix_runs", 0)
    acc["merged"] += fp.get("merged", 0)
    acc["first_pass"] += fp.get("first_pass", 0)


def quality_weeks(data: dict, today: date, n: int = QUALITY_WEEKS) -> list[dict]:
    """Up to n ISO weeks (Monday first) that have quality numbers, oldest first: {week, partial, by_size, causes,
    fix_runs, merged, first_pass}. The current week is partial."""
    days = (data.get("factory") or {}).get("days") or {}
    weeks: dict[date, dict] = {}
    for d, row in sorted(days.items()):
        if not row.get("quality"):
            continue
        day = date.fromisoformat(d)
        _quality_add(weeks.setdefault(day - timedelta(days=day.weekday()), _quality_zero()), row)
    this_week = today - timedelta(days=today.weekday())
    return [{"week": wk.isoformat(), "partial": wk >= this_week, **w} for wk, w in sorted(weeks.items())][-n:]


def quality_days(data: dict, n: int = QUALITY_DAYS, window: int = QUALITY_WINDOW) -> list[dict]:
    """Up to n days, oldest first, from the first day with a merged PR to the last day with quality numbers: each
    {day, by_size, causes, fix_runs, merged, first_pass} summed over the `window` days ending on it (fewer at the
    very start). Days are only ever complete UTC days: the orchestrator records yesterday."""
    days = (data.get("factory") or {}).get("days") or {}
    have = {date.fromisoformat(d): row for d, row in days.items()
            if row.get("quality") and (row.get("first_pass") or {}).get("merged")}
    if not have:
        return []
    first, last = min(have), max(d for d, row in days.items() if row.get("quality"))
    out, day = [], first
    while day <= date.fromisoformat(last):
        w = _quality_zero()
        for k in range(window):
            if (day - timedelta(days=k)) in have:
                _quality_add(w, have[day - timedelta(days=k)])
        out.append({"day": day.isoformat(), **w})
        day += timedelta(days=1)
    return out[-n:]


def quality_total(data: dict, days: int = QUALITY_TABLE_DAYS) -> dict | None:
    """The `days` recorded days ending on the last one, summed (None without quality numbers): the by-size table."""
    rec = (data.get("factory") or {}).get("days") or {}
    have = sorted(d for d, row in rec.items() if row.get("quality"))
    if not have:
        return None
    last = date.fromisoformat(have[-1])
    acc = _quality_zero()
    for d in have:
        if (last - date.fromisoformat(d)).days < days:
            _quality_add(acc, rec[d])
    return {"first": max(have[0], (last - timedelta(days=days - 1)).isoformat()), "last": have[-1], **acc}


def _wilson(k: int, n: int) -> tuple[float, float]:
    """95% interval (percent) of a rate of k in n: how far a small sample can be trusted (the dot plot's bar)."""
    if not n:
        return 0.0, 100.0
    z, ph = 1.96, k / n
    c = (ph + z * z / (2 * n)) / (1 + z * z / n)
    w = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return 100 * max(0.0, c - w), 100 * min(1.0, c + w)


def _rate(k: int, n: int, min_n: int = QUALITY_MIN_N) -> float | None:
    return 100 * k / n if n >= min_n else None


def render_quality(data: dict, today: date, cfg: Config) -> str | None:
    days = quality_days(data)
    if not days:
        return None
    width, pad, chart_h, label_w = 920, 24, 170, 180
    left, right = pad + 44, width - pad - label_w
    out, y = [], 36
    out.append(f'<text class="h1" x="{pad}" y="{y}">{escape(cfg.repo)}: PR quality by size</text>')
    out.append(f'<text class="lead" x="{pad}" y="{y + 22}">How often a merged {escape(cfg.bot_name)} PR needed a fix '
               '(review send-back or CI fix run), by hand-written files changed.</text>')
    out.append(f'<text class="lead" x="{pad}" y="{y + 41}">All hosts. Size lines roll {QUALITY_SIZE_WINDOW} days and causes '
               f'{QUALITY_WINDOW} (rare sizes need the longer window), a new point every day.</text>')
    y += 69
    # score tiles: the last window against the window a week before it
    last = days[-1]
    prev = days[-1 - QUALITY_WINDOW] if len(days) > QUALITY_WINDOW else None

    def small(w: dict) -> tuple[int, int]:
        s = w["by_size"]
        return s["1-2"]["fixed"] + s["3-4"]["fixed"], s["1-2"]["merged"] + s["3-4"]["merged"]

    def five(w: dict) -> tuple[int, int]:
        return w["by_size"]["5"]["fixed"], w["by_size"]["5"]["merged"]

    def six_up(w: dict) -> tuple[int, int]:  # 6 to 10+ and the old lumps
        s = w["by_size"]
        return sum(s[b]["fixed"] for b in QUALITY_SIX_UP), sum(s[b]["merged"] for b in QUALITY_SIX_UP)

    def pct(k: int, n: int) -> str:
        return f"{100 * k / n:.0f}%" if n else "–"

    def delta(cur: tuple[int, int], before: tuple[int, int] | None) -> str:
        if not before or not cur[1] or not before[1]:
            return ""
        d = 100 * cur[0] / cur[1] - 100 * before[0] / before[1]
        return f" · {d:+.0f} pts"

    top_cause = max(((c, k) for c, k in last["causes"].items() if c != "unlabelled"), key=lambda x: x[1], default=None)
    tiles = [
        ("FIRST PASS", pct(last["first_pass"], last["merged"]),
         f"{last['first_pass']} of {last['merged']} merged"
         + delta((last["first_pass"], last["merged"]), prev and (prev["first_pass"], prev["merged"]))),
        ("FIX RATE, 1-4 FILES", pct(*small(last)), f"{small(last)[0]} of {small(last)[1]} PRs"
         + delta(small(last), prev and small(prev))),
        ("FIX RATE, 5 FILES", pct(*five(last)), f"{five(last)[0]} of {five(last)[1]} PRs"
         + delta(five(last), prev and five(prev))),
        ("FIX RATE, 6+ FILES", pct(*six_up(last)), f"{six_up(last)[0]} of {six_up(last)[1]} PRs"
         + delta(six_up(last), prev and six_up(prev))),
        ("TOP CAUSE", top_cause[0] if top_cause else "–",
         f"{top_cause[1]} of {last['fix_runs']} fix runs" if top_cause else "no fix runs"),
    ]
    tw = (width - 2 * pad - (len(tiles) - 1) * 12) / len(tiles)
    for i, (k, v, sub) in enumerate(tiles):
        x = pad + i * (tw + 12)
        out.append(f'<rect class="tile" x="{x:.1f}" y="{y}" width="{tw:.1f}" height="76" rx="8"/>')
        out.append(f'<text class="k" x="{x + 12:.1f}" y="{y + 21}">{k}</text>')
        out.append(f'<text class="v" x="{x + 12:.1f}" y="{y + 49}">{escape(v)}</text>')
        out.append(f'<text class="sub" x="{x + 12:.1f}" y="{y + 67}">{escape(_short(sub, 27))}</text>')
    start = date.fromisoformat(last["day"]) - timedelta(days=QUALITY_WINDOW - 1)
    out.append(f'<text class="meta" x="{width - pad}" y="{y - 8}" text-anchor="end">{QUALITY_WINDOW} days '
               f'{_fmt_day(start.isoformat())} – {_fmt_day(last["day"])}</text>')
    y += 104
    n = len(days)
    x_at = (lambda i: (left + right) / 2) if n == 1 else (lambda i: left + (right - left) * i / (n - 1))
    every = max(1, -(-n // 9))  # about nine dates on the axis, always the last

    def size_table() -> None:
        """Last QUALITY_TABLE_DAYS days by size: PRs, fixes, rate and the 95% interval as a dot plot. Owner 2026-12-09: one
        row per size (1-2, 3-4, 5, 6, 7, 8, 9, 10+) over the last two weeks. A rare size has a wide bar: that is what a
        handful of PRs can say, drawn instead of a line that looks sure of itself. Days recorded before a split keep
        their lump ("8+", "6+") as a row of its own until they leave the window."""
        nonlocal y
        tot = quality_total(data)
        rows = [(f"{b} files", tot["by_size"][b], cls) for b, cls in QUALITY_SIZES]
        rows += [(f"{b} (not split)", tot["by_size"][b], "n") for b in (QUALITY_LUMP8, QUALITY_LUMP)]
        rows = [r for r in rows if r[1]["merged"]]
        if not rows:
            return
        out.append(f'<text class="h2" x="{pad}" y="{y}">By size, {_fmt_day(tot["first"])} – {_fmt_day(tot["last"])}: '
                   'how sure is each rate? (bar = 95% interval)</text>')
        y += 22
        x_plot, w_plot = 430, width - pad - 430 - 8
        cols = (("PRs", 205), ("fixed", 265), ("rate", 332))
        for name, x in cols:
            out.append(f'<text class="tick" x="{x}" y="{y}" text-anchor="end">{name}</text>')
        for pct_v in (0, 25, 50, 75, 100):
            gx = x_plot + w_plot * pct_v / 100
            out.append(f'<text class="tick" x="{gx:.1f}" y="{y}" text-anchor="middle">{pct_v}%</text>')
        y += 8
        for name, v, cls in rows:
            y += 24
            k, n = v["fixed"], v["merged"]
            lo, hi = _wilson(k, n)
            out.append(f'<rect class="q{cls}k" x="{pad}" y="{y - 9}" width="12" height="4" rx="2"/>')
            out.append(f'<text class="lbl" x="{pad + 20}" y="{y}">{escape(name)}</text>')
            for (_, x), txt in zip(cols, (str(n), str(k), f"{100 * k / n:.0f}%")):
                out.append(f'<text class="lbl" x="{x}" y="{y}" text-anchor="end">{txt}</text>')
            ya = y - 5
            tip = f"{name}: {k} of {n} needed a fix = {100 * k / n:.0f}% (95% interval {lo:.0f}-{hi:.0f}%)"
            out.append(f'<line class="grid" x1="{x_plot}" x2="{x_plot + w_plot}" y1="{ya}" y2="{ya}"/>')
            out.append(f'<g><title>{escape(tip)}</title>'
                       f'<line class="q{cls} bar" x1="{x_plot + w_plot * lo / 100:.1f}" x2="{x_plot + w_plot * hi / 100:.1f}" '
                       f'y1="{ya}" y2="{ya}"/><circle class="q{cls}k" cx="{x_plot + w_plot * k / n:.1f}" cy="{ya}" r="5"/></g>')
        y += 34

    def chart(title: str, series: list[tuple], unit: str) -> None:
        """series: (name, hue, values, hover[, {"dash": bool, "n": per-day merged PRs behind each value}])."""
        nonlocal y
        out.append(f'<text class="h2" x="{pad}" y="{y}">{escape(title)}</text>')
        top = y + 18
        vmax = max([v for _, _, vals, *_ in series for v in vals if v is not None] or [1])
        axis_top, step = _nice_axis(vmax)
        y_at = lambda v: top + chart_h - chart_h * v / axis_top  # noqa: E731
        t = 0.0
        while t <= axis_top + 1e-9:
            out.append(f'<line class="{"base" if t == 0 else "grid"}" x1="{left}" x2="{right}" y1="{y_at(t):.1f}" '
                       f'y2="{y_at(t):.1f}"/>')
            out.append(f'<text class="tick" x="{left - 8}" y="{y_at(t) + 4.5:.1f}" text-anchor="end">{t:g}{unit}</text>')
            t += step
        for i, d in enumerate(days):
            if (n - 1 - i) % every == 0:
                out.append(f'<text class="tick" x="{x_at(i):.1f}" y="{top + chart_h + 19}" text-anchor="middle">'
                           f'{_fmt_day(d["day"])}</text>')
        ends = []
        for name, cls, vals, tip, *more in series:
            extra = more[0] if more else {}
            run: list[int] = []
            for i in [*range(n), None]:  # a gap (too few PRs in the window) breaks the line
                if i is not None and vals[i] is not None:
                    run.append(i)
                    continue
                if len(run) > 1:
                    pts = " ".join(f"{x_at(j):.1f},{y_at(vals[j]):.1f}" for j in run)
                    out.append(f'<polyline class="line q{cls}{" dash" if extra.get("dash") else ""}" points="{pts}">'
                               f'<title>{escape(tip)}</title></polyline>')
                run = []
            last_i = max((i for i, v in enumerate(vals) if v is not None), default=None)
            if last_i is not None:
                n_note = f" (n={extra['n'][last_i]})" if extra.get("n") else ""
                ends.append([y_at(vals[last_i]), f"{name} {vals[last_i]:.0f}{unit}{n_note}", cls])
        ends.sort()  # direct labels at the right edge, nudged apart so they never overlap
        for j in range(1, len(ends)):
            ends[j][0] = max(ends[j][0], ends[j - 1][0] + 18)
        for ly, text, cls in ends:
            out.append(f'<rect class="q{cls}k" x="{right + 10}" y="{ly - 2:.1f}" width="12" height="4" rx="2"/>')
            main_txt, _, n_txt = text.partition(" (n=")
            out.append(f'<text class="lbl" x="{right + 28}" y="{ly + 5:.1f}">{escape(main_txt)}'
                       + (f'<tspan class="nlbl"> n={escape(n_txt.rstrip(")"))}</tspan>' if n_txt else "") + "</text>")
        y = max(top + chart_h + 48, (ends[-1][0] + 30) if ends else 0)  # the footnote starts below the lowest end label

    days14 = quality_days(data, window=QUALITY_SIZE_WINDOW)
    size_series = []
    for b, cls in QUALITY_SIZES:
        if b in QUALITY_SIX_UP:
            continue
        vals = [_rate(d["by_size"][b]["fixed"], d["by_size"][b]["merged"], QUALITY_DAY_MIN_N) for d in days14]
        last_b = days14[-1]["by_size"][b]
        size_series.append((f"{b} files", cls, vals,
                            f"{b} files, last {QUALITY_SIZE_WINDOW} days: {last_b['fixed']} of {last_b['merged']} merged PRs "
                            "needed a fix", {"n": [d["by_size"][b]["merged"] for d in days14]}))
    six14 = [six_up(d) for d in days14]  # one line for 6 to 10+ and the unsplit lumps: the larger sizes are too rare to draw
    size_series.append(("6+ files", "s4", [_rate(k, n, QUALITY_DAY_MIN_N) for k, n in six14],
                        f"6 or more files (6 to 10+ and days recorded before the split), last {QUALITY_SIZE_WINDOW} days: "
                        f"{six14[-1][0]} of {six14[-1][1]} merged PRs needed a fix", {"n": [n for _, n in six14]}))
    chart(f"Fix rate by PR size: share of merged PRs that needed a review send-back or CI fix run "
          f"({QUALITY_SIZE_WINDOW}-day window)", size_series, "%")
    size_table()

    def per100(k: int, d: dict) -> float | None:
        return 100 * k / d["merged"] if d["merged"] >= QUALITY_DAY_MIN_N else None

    cause_series = [(c, cls, [per100(d["causes"].get(c, 0), d) for d in days],
                     f"{label}, last {QUALITY_WINDOW} days: {last['causes'].get(c, 0)} fix runs per {last['merged']} "
                     "merged PRs") for c, label, cls in QUALITY_CAUSES]
    other = [sum(d["causes"].get(c, 0) for c in QUALITY_OTHER) for d in days]
    cause_series.append(("other", "n", [per100(k, d) for k, d in zip(other, days)],
                         f"own tests, review, other, last {QUALITY_WINDOW} days: {other[-1]} fix runs per "
                         f"{last['merged']} merged PRs"))
    chart("What broke: fix runs per 100 merged PRs, by cause", cause_series, "")
    out.append(f'<text class="meta" x="{pad}" y="{y - 6}">Each point is the {QUALITY_SIZE_WINDOW} days (sizes) or '
               f'{QUALITY_WINDOW} days (causes) ending on it, fewer at the start. A size line needs '
               f'{QUALITY_DAY_MIN_N} merged PRs in its window.</text>')
    out.append(f'<text class="meta" x="{pad}" y="{y + 12}">n = PRs behind the last point. 6+ = 6 files and up together '
               '(each larger size is too rare for a line); the table splits them.</text>')
    out.append(f'<text class="meta" x="{pad}" y="{y + 30}">Tiles: the last {QUALITY_WINDOW} days, change on the '
               f'{QUALITY_WINDOW} before. Causes are labelled by a model from each fix run&apos;s report.</text>')
    out.append(f'<text class="meta" x="{pad}" y="{y + 48}">Data: factory.json "quality", summed over every orchestrator '
               'host.</text>')
    height = round(y + 66)
    style = STYLE + """
  .h1 { font-size: 19px; font-weight: 750; } .h2 { font-size: 15px; font-weight: 700; }
  .lead { font-size: 13.5px; font-weight: 600; } .meta { font-size: 12px; font-weight: 600; }
  .tick { font-size: 13px; font-weight: 700; fill: var(--ink2); } .lbl { font-size: 14.5px; font-weight: 750; fill: var(--ink); }
  .k { font-size: 12px; font-weight: 750; } .v { font-size: 25px; font-weight: 750; } .sub { font-size: 12.5px; font-weight: 600; }
  .line { stroke-width: 3; stroke-linejoin: round; stroke-linecap: round; }
  .qs1 { stroke: var(--s1); } .qs2 { stroke: var(--s2); } .qs3 { stroke: var(--s3); } .qs4 { stroke: #8b5cf6; }
  .qn { stroke: var(--neutral); } .qs5 { stroke: var(--s5); } .qs6 { stroke: var(--s6); }
  .dash { stroke-dasharray: 7 5; } .bar { stroke-width: 7; stroke-linecap: round; opacity: 0.45; }
  .nlbl { font-size: 11.5px; font-weight: 600; fill: var(--ink2); }
  .qs1k { fill: var(--s1); } .qs2k { fill: var(--s2); } .qs3k { fill: var(--s3); } .qs4k { fill: #8b5cf6; } .qnk { fill: var(--neutral); } .qs5k { fill: var(--s5); } .qs6k { fill: var(--s6); }
"""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
            f'role="img" aria-label="{escape(cfg.repo)} PR quality by size">\n<style>{style}</style>\n<g class="root">\n'
            f'  <rect class="bg" x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="10"/>\n  '
            + "\n  ".join(out) + "\n</g>\n</svg>\n")


def quality_md(data: dict, today: date) -> list[str]:
    """The weekly report's PR quality table (empty without quality numbers)."""
    weeks = quality_weeks(data, today, n=6)
    if not weeks:
        return []
    out = ["", "### PR quality by size (weekly; quality.svg)", "",
           "| week | merged | first pass | fix 1-2 | fix 3-4 | fix 5 | fix 6 | fix 7 | fix 8 | fix 9 | fix 10+ "
           "| fix 8+ (not split) | fix 6+ (not split) | fix runs | top causes |",
           "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for w in weeks:
        s = w["by_size"]
        cell = lambda b: f"{s[b]['fixed']}/{s[b]['merged']}" if s[b]["merged"] else "–"  # noqa: E731
        causes = ", ".join(f"{c} {k}" for c, k in sorted(w["causes"].items(), key=lambda x: -x[1])[:3])
        fp = f"{100 * w['first_pass'] / w['merged']:.0f}%" if w["merged"] else "–"
        out.append(f"| {w['week']}{' (partial)' if w['partial'] else ''} | {w['merged']} | {fp} | {cell('1-2')} | "
                   f"{cell('3-4')} | {cell('5')} | {cell('6')} | {cell('7')} | {cell('8')} | {cell('9')} | {cell('10+')} | "
                   f"{cell(QUALITY_LUMP8)} | {cell(QUALITY_LUMP)} | "
                   f"{w['fix_runs']} | {causes or '–'} |")
    return out


# ---------------------------------------------------------------- CLI

def _opt_float(s: str | None) -> float | None:
    return float(s) if s not in (None, "") else None


# ---------------------------------------------------------------- stuck PRs by cause (stuck.svg, 2026-11-23)
# 2026-11-21..23: about 20 open PRs sat red for ONE shared reason (a rosetta-audit baseline gap on main). Every per-PR number
# looked ordinary; nothing showed "20 PRs, one cause, 2 days". This reads what is waiting right now from the GitHub API
# (the ci-gate status text names each failing check), groups the PRs by cause, and flags a cause shared by several PRs.
STUCK_MIN_H = 6  # an open PR younger than this is still in flight, not stuck
STUCK_SHARED = 3  # this many PRs failing for one reason read as one cause, not N problems
STUCK_PAGES = 4  # 50 open PRs a page
STUCK_PRS = """query($q: String!, $after: String) { search(query: $q, type: ISSUE, first: 50, after: $after) {
  pageInfo { hasNextPage endCursor }
  nodes { ... on PullRequest { number title isDraft createdAt mergeStateStatus headRefName
    labels(first: 20) { nodes { name } }
    commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100) { nodes {
      __typename ... on StatusContext { context state description }
      ... on CheckRun { name conclusion } } } } } } } } } } }"""


def stuck_pr(node: dict, now: datetime) -> dict:
    """One open PR from the search, reduced to what the cause needs."""
    ctx = []
    for c in (node.get("commits") or {}).get("nodes") or []:
        roll = (c.get("commit") or {}).get("statusCheckRollup") or {}
        ctx += (roll.get("contexts") or {}).get("nodes") or []
    gate = next((c.get("description") or "" for c in ctx if c.get("context") == "ci-gate"), "")
    failed = sorted({c["name"] for c in ctx if c.get("conclusion") in ("FAILURE", "TIMED_OUT") and c.get("name")})
    return {"number": node["number"], "draft": bool(node.get("isDraft")), "state": node.get("mergeStateStatus") or "",
            "age_h": round((now - _iso(node["createdAt"])).total_seconds() / 3600, 1), "branch": node.get("headRefName") or "",
            "labels": sorted(n["name"] for n in (node.get("labels") or {}).get("nodes") or []), "gate": gate, "failed": failed}


def stuck_reasons(pr: dict) -> list[str]:
    """Why an open PR is not moving, as short names; [] when it is in flight, young or green. The ci-gate text is
    'failing: a, b' (or 'waiting on: ...' while checks run), so a check named there is a reason; a conflict is one too."""
    if pr["age_h"] < STUCK_MIN_H or pr["state"] == "CLEAN":
        return []
    if pr["branch"].startswith("dependabot/"):
        return ["dependency bump"]
    if pr["draft"]:
        return ["draft (CI skipped)"]
    gate = pr["gate"].strip()
    reasons = [x.strip() for x in gate[len("failing:"):].split(",") if x.strip()] if gate.lower().startswith("failing:") else []
    reasons += [f for f in pr["failed"] if f not in reasons] if not reasons else []
    if pr["state"] == "DIRTY" and "merge conflict" not in reasons:
        reasons.append("merge conflict")
    if not reasons and "shepherd:needs-fix" in pr["labels"]:
        reasons.append("shepherd needs-fix")
    return reasons


def stuck_summary(prs: list[dict]) -> dict:
    """{open, stuck, causes: [{cause, count, oldest_h, prs, shared}]}, biggest cause first. A PR with two reasons
    counts under both: the cause is what matters, so one cause shared by many PRs is the signal."""
    by: dict[str, list[dict]] = {}
    stuck = 0
    for pr in prs:
        rs = stuck_reasons(pr)
        stuck += bool(rs)
        for r in rs:
            by.setdefault(r, []).append(pr)
    causes = [{"cause": c, "count": len(v), "oldest_h": max(x["age_h"] for x in v),
               "prs": sorted(x["number"] for x in v)[:10], "shared": len(v) >= STUCK_SHARED} for c, v in by.items()]
    causes.sort(key=lambda c: (-c["count"], -c["oldest_h"], c["cause"]))
    return {"open": len(prs), "stuck": stuck, "causes": causes}


def red_main_now(repo: str, label: str, now: datetime) -> dict:
    """Open issues carrying the red-main label: how many, and the age of the oldest."""
    if not label:
        return {}
    rows = [i for i in gh_json(f"repos/{repo}/issues?labels={label}&state=open&per_page=50") if "pull_request" not in i]
    ages = sorted(((now - _iso(i["created_at"])).total_seconds() / 3600 for i in rows), reverse=True)
    return {"count": len(rows), "oldest_h": round(ages[0], 1) if ages else 0.0,
            "titles": [i["title"] for i in rows][:5]}


def collect_stuck(cfg: Config, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    prs, after = [], ""
    for _ in range(STUCK_PAGES):
        page = gh_graphql(STUCK_PRS, q=f"repo:{cfg.repo} is:pr is:open", **({"after": after} if after else {}))["search"]
        prs += [stuck_pr(n, now) for n in page["nodes"] if n]
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    return {"at": now.strftime("%Y-%m-%dT%H:%MZ"), **stuck_summary(prs), "red_main": red_main_now(cfg.repo, cfg.red_main_label, now)}


def _age(h: float) -> str:
    return f"{h:.0f} h" if h < 48 else f"{h / 24:.1f} days"


def render_stuck(data: dict, cfg: Config) -> str | None:
    st = data.get("stuck")
    if not st:
        return None
    width, pad, row_h, bar_x, bar_w = 920, 24, 26, 330, 300
    causes = st.get("causes") or []
    shared = [c for c in causes if c["shared"]]
    out, y = [], 36
    out.append(f'<text class="h1" x="{pad}" y="{y}">{escape(cfg.repo)}: what is stuck right now</text>')
    head = (f"{st['stuck']} of {st['open']} open PRs have not moved in {STUCK_MIN_H}+ hours." if st["stuck"]
            else f"None of the {st['open']} open PRs is stuck.")
    if shared:
        top = shared[0]
        head += f' {top["count"]} share one cause: {top["cause"]}.'
    out.append(f'<text class="lead" x="{pad}" y="{y + 22}">{escape(head)}</text>')
    out.append(f'<text class="lead" x="{pad}" y="{y + 41}">A PR with two reasons counts under both. A cause shared by '
               f'{STUCK_SHARED}+ PRs is one problem, not {STUCK_SHARED}.</text>')
    y += 70
    top_n = max([c["count"] for c in causes] or [1])
    for c in causes[:12]:
        w = max(3.0, bar_w * c["count"] / top_n)
        cls = "stk-shared" if c["shared"] else "stk-one"
        out.append(f'<text class="h2" x="{pad}" y="{y + 14}">{escape(_short(c["cause"], 36))}</text>')
        out.append(f'<rect class="{cls}" x="{bar_x}" y="{y + 2}" width="{w:.1f}" height="16" rx="3"><title>'
                   f'{escape(c["cause"])}: {c["count"]} PRs, oldest {_age(c["oldest_h"])}: '
                   f'{", ".join("#" + str(n) for n in c["prs"])}</title></rect>')
        out.append(f'<text class="meta" x="{bar_x + w + 8:.1f}" y="{y + 14}">{c["count"]} PRs · oldest {_age(c["oldest_h"])}</text>')
        y += row_h
    if len(causes) > 12:
        out.append(f'<text class="meta" x="{pad}" y="{y + 14}">and {len(causes) - 12} smaller causes</text>')
        y += row_h
    rm = st.get("red_main") or {}
    y += 14
    if rm:
        line = (f"Main: {rm['count']} red-main issue(s) open, the oldest {_age(rm['oldest_h'])}." if rm.get("count")
                else "Main: no red-main issue open.")
        out.append(f'<text class="h2" x="{pad}" y="{y + 12}">{escape(line)}</text>')
        y += 24
    out.append(f'<text class="meta" x="{pad}" y="{y + 12}">Read from the GitHub API at {escape(st["at"])}; draft and dependency PRs are '
               'counted but are not failures.</text>')
    height = y + 34
    style = STYLE + "\n  .stk-one { fill: var(--s1); } .stk-shared { fill: var(--failed); }\n"
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
            f'role="img" aria-label="{escape(cfg.repo)} stuck PRs by cause">\n<style>{style}</style>\n<g class="root">\n'
            f'  <rect class="bg" x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="10"/>\n  '
            + "\n  ".join(out) + "\n</g>\n</svg>\n")


def stuck_md(data: dict) -> str:
    st = data.get("stuck")
    if not st:
        return ""
    lines = ["", "### What is stuck right now (stuck.svg)", "",
             f"{st['stuck']} of {st['open']} open PRs have not moved in {STUCK_MIN_H}+ hours (read {st['at']})."]
    rm = st.get("red_main") or {}
    if rm.get("count"):
        lines.append(f"Main is red: {rm['count']} open red-main issue(s), the oldest {_age(rm['oldest_h'])}.")
    lines += ["", "| Cause | PRs | Oldest | Shared |", "|---|---|---|---|"]
    lines += [f"| {_md(c['cause'])} | {c['count']} ({', '.join('#' + str(n) for n in c['prs'])}) | {_age(c['oldest_h'])} | "
              f"{'**one cause, several PRs**' if c['shared'] else ''} |" for c in st.get("causes", [])]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    env = os.environ.get
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--repo", default=env("FLEET_REPORT_REPO") or env("GITHUB_REPOSITORY"))
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--out", type=Path, default=Path("dashboard"))
    p.add_argument("--title", default="")
    p.add_argument("--bot-workflows", default="", help="comma-separated names of an orchestrator's own bookkeeping workflows")
    p.add_argument("--agent-branch-prefixes", default=DEFAULT_AGENT_PREFIXES)
    p.add_argument("--agent-markers", default=DEFAULT_AGENT_MARKERS, help="regex matched against PR bodies")
    p.add_argument("--bot-branch-prefixes", default="", help="head-branch prefixes of the bot this dashboard follows")
    p.add_argument("--bot-name", default="bot")
    p.add_argument("--bot-start", default="", help="YYYY-MM-DD the bot went live (default: its first merged PR)")
    p.add_argument("--events", default="", help="'YYYY-MM-DD: label; ...' marked on the charts")
    p.add_argument("--sample-fraction", type=float, default=0.05, help="share of each day's runs measured")
    p.add_argument("--sample-min", type=int, default=30, help="never fewer runs than this a day")
    p.add_argument("--sample-runs", type=int, help="deprecated: the old fixed per-day sample; read as --sample-min")
    p.add_argument("--sample-budget", type=int, default=400, help="new run lookups per invocation (API budget)")
    p.add_argument("--runner-pool", default="", help="concurrent runners; estimates above pool x 24 h are flagged")
    p.add_argument("--runner-pool-changes", default="",
                   help="'YYYY-MM-DD: runners; ...' the limit from that day on (a plan upgrade): dotted line on every chart")
    p.add_argument("--occupancy-scope", choices=["org", "repo"], default="org",
                   help="count every repository of the owner (they share the runner pool; default) or --repo only")
    p.add_argument("--merged-scope", choices=["org", "repo"], default="org",
                   help="count merged PRs of every repository of the owner (default; runner time is counted that way) or --repo only")
    p.add_argument("--occupancy-sample", action="store_true",
                   help=f"append one runner-occupancy reading to <out>/{OCC_FILE} and exit (run every ~15 min)")
    p.add_argument("--detail-backfill", type=int, default=DETAIL_BACKFILL,
                   help="older days to fill with the sampled detail this run (each costs ~30 API calls)")
    p.add_argument("--summary", type=Path, help="append the Markdown report here (the Action passes $GITHUB_STEP_SUMMARY)")
    p.add_argument("--max-wait-p90", default="", help="alert when the 7-day p90 job queue wait (min) exceeds this")
    p.add_argument("--max-runner-hours-per-pr", default="", help="alert when 7-day runner hours per merged PR exceed this")
    p.add_argument("--cost-max", default="", help="top of the cost-per-PR chart axis, hours (default: fit the data)")
    p.add_argument("--red-main-label", default="", help="issue label opened when a check fails on main (change failure)")
    p.add_argument("--fail-on-alert", action="store_true")
    p.add_argument("--render-only", action="store_true", help="redraw from metrics.json without fetching")
    a = p.parse_args(argv)
    if not a.repo:
        p.error("--repo is required (or GITHUB_REPOSITORY)")
    cfg = Config(repo=a.repo, title=a.title, bot_workflows=_csv(a.bot_workflows),
                 agent_prefixes=_csv(a.agent_branch_prefixes), agent_markers=a.agent_markers,
                 sample_fraction=a.sample_fraction, sample_min=a.sample_runs or a.sample_min,
                 sample_budget=a.sample_budget, runner_pool=int(a.runner_pool) if str(a.runner_pool).strip() else None,
                 bot_prefixes=_csv(a.bot_branch_prefixes), bot_name=a.bot_name or "bot", bot_start=a.bot_start,
                 events=_events(a.events), pool_changes=_pool_changes(a.runner_pool_changes), cost_max=_opt_float(a.cost_max), red_main_label=a.red_main_label.strip(),
                 merged_scope=a.merged_scope)
    a.out.mkdir(parents=True, exist_ok=True)
    occ_file = a.out / OCC_FILE
    if a.occupancy_sample:
        reading = occupancy_reading(cfg.repo, a.occupancy_scope)
        cut = (datetime.now(timezone.utc) - timedelta(days=OCC_KEEP_DAYS)).strftime("%Y-%m-%d")
        kept = [r for r in read_occupancy(occ_file) if str(r.get("t", "")) >= cut]
        occ_file.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in [*kept, reading]))
        print(f"occupancy ({reading['scope']}): {reading['running']} jobs running, {reading['queued']} queued in running "
              f"runs, {reading['queued_runs']} runs waiting; {reading['repos_read']} repos read: "
              + ", ".join(f"{k} {v['running']}" for k, v in sorted(reading["by_repo"].items())), file=sys.stderr)
        return 0
    data_file = a.out / "metrics.json"
    data = json.loads(data_file.read_text()) if data_file.exists() else {}
    today = datetime.now(timezone.utc).date()
    if not a.render_only:
        data = collect(cfg, a.days, data, today, a.detail_backfill)
        try:  # a live snapshot of what is waiting; a failed read keeps the last one
            data["stuck"] = collect_stuck(cfg)
        except (RuntimeError, ValueError, KeyError, OSError) as e:
            print(f"::warning title=Fleet CI report::stuck-PR snapshot not read: {e}", file=sys.stderr)
        data_file.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
        # a run that starts before midnight UTC finishes after it: draw "today" as of the finish (the "updated" stamp),
        # so the day that just ended isn't labelled "today so far"
        today = datetime.now(timezone.utc).date()
    exact = read_exact(a.out / EXACT_FILE)
    readings = correct_readings(read_occupancy(occ_file) + read_occupancy(a.out / OCC_BACKFILL_FILE), exact)
    for d, row in data.get("days", {}).items():  # occupancy is attached at render time: no API, always current
        if "detail" in row and (ex := exact_detail(exact, d, cfg.repo)):
            row["detail"]["exact"] = ex
        if readings and "detail" in row and (occ := occupancy_day(readings, d, repo=cfg.repo)):
            row["detail"]["occupancy"] = occ  # this repository's runner time
            if any(r.get("scope") == "org" for r in readings) and (pool := occupancy_day(readings, d)):
                row["detail"]["occupancy_org"] = pool  # every repository's: the pool's real load
            if busy := busy_while_waiting(readings, d, pool_on(cfg, d)):
                row["detail"]["busy_while_waiting"] = busy
    factory_file = a.out / "factory.json"  # an orchestrator's own numbers, published to the same branch (optional)
    if factory_file.exists():
        try:
            data = {**data, "factory": json.loads(factory_file.read_text())}
        except ValueError as e:
            print(f"::warning title=Fleet CI report::factory.json unreadable: {e}", file=sys.stderr)
        backfill_file = a.out / QUALITY_BACKFILL_FILE
        if data.get("factory") and backfill_file.exists():
            try:
                n = apply_quality_backfill(data["factory"], json.loads(backfill_file.read_text()))
                print(f"{QUALITY_BACKFILL_FILE}: {n} host-day corrections applied")
            except ValueError as e:
                print(f"::warning title=Fleet CI report::{QUALITY_BACKFILL_FILE} unreadable: {e}", file=sys.stderr)
    (a.out / "dashboard.svg").write_text(render(data, a.days, today, cfg), encoding="utf-8")
    goals_svg = render_goals(data, today, cfg)
    if goals_svg:
        (a.out / "goals.svg").write_text(goals_svg, encoding="utf-8")
    limits_svg = render(data, a.days, today, cfg, view="limits")
    if limits_svg:
        (a.out / "limits.svg").write_text(limits_svg, encoding="utf-8")
    quality_svg = render_quality(data, today, cfg)
    if quality_svg:
        (a.out / "quality.svg").write_text(quality_svg, encoding="utf-8")
    stuck_svg = render_stuck(data, cfg)
    if stuck_svg:
        (a.out / "stuck.svg").write_text(stuck_svg, encoding="utf-8")
    alerts = check_alerts(data, a.days, today, _opt_float(a.max_wait_p90), _opt_float(a.max_runner_hours_per_pr),
                          cfg.runner_pool, cfg)
    for msg in alerts:
        print(f"::warning title=Fleet CI report::{msg}")
    if a.summary:
        with a.summary.open("a", encoding="utf-8") as f:
            f.write(summary_md(data, cfg, a.days, today, alerts) + stuck_md(data))
    print(f"wrote {a.out}/dashboard.svg and metrics.json ({len(data['days'])} days of history)", file=sys.stderr)
    return 1 if alerts and a.fail_on_alert else 0


if __name__ == "__main__":
    raise SystemExit(main())
