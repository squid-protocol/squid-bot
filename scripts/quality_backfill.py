#!/usr/bin/env python3
"""Build quality_backfill.json: split a host's old "6+" lump days into 6 / 7 / 8+ from GitHub.

Each orchestrator host republishes its whole hosts[<host>] record in factory.json from its own disk, so a split written
into factory.json is lost at that host's next push. fleet_report applies this file on top instead, and only while the
host's recorded by_size still equals the correction's `expect` (see apply_quality_backfill).

For each day a host recorded as a "6+" lump: list the churn/* PRs merged that UTC day (GraphQL search, with
changedFiles), fetch file lists for the ones with 6+ changed files, count hand-written files (promoter-bot's
REGENERATED_RE), and drop the branches the *other* hosts worked on (their run dirs' meta.json). A day is written only
when what is left is exactly the host's lump count AND its fixed count is certain (none fixed, all fixed, or one size
only). Anything else stays a lump: guessing which PR needed the fix would make the 6 / 7 / 8+ rates up.

  scripts/quality_backfill.py --factory factory.json --host nyx \\
      --other-runs /srv/storage_16tb/projects/gitgalaxy/handoffs/churn-runs --out quality_backfill.json

Then commit the output to the dashboard branch next to factory.json. Cost: one search per day plus one REST call per
6+-file PR (~300 calls for a month). 2026-12-05: nyx 8 of 15 lump days split (11 PRs); 7 stayed lumps.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import glob
import json
import re
import subprocess
import sys
import time

# promoter-bot's REGENERATED_RE (2026-12-05): the files its 5-file rule does not count
REGENERATED_RE = re.compile(
    r"golden_master|refraction_snapshot|scan_output|/evidence/|evidence_report|det_sweep_coverage"
    r"|provenance|ledger|baseline|_scores|survivors|infeasible_outcomes|register/|\.lock$"
    r"|(^|/)pins?\.|\.test_durations$|\.(json|jsonl|txt|csv|dat|snap|svg)(\.gz)?$"
)
SEARCH = """query($q:String!,$c:String){search(query:$q,type:ISSUE,first:50,after:$c){pageInfo{hasNextPage endCursor}
 nodes{... on PullRequest{number mergedAt headRefName changedFiles}}}}"""


def gh(args: list[str], tries: int = 8) -> str:
    for i in range(tries):  # GitHub answers 502 now and then: back off and retry
        r = subprocess.run(["gh", *args], capture_output=True, text=True)
        if r.returncode == 0:
            return r.stdout
        time.sleep(5 * (i + 1))
    sys.exit(f"gh {' '.join(args[:3])} failed: {r.stderr.strip()}")


def merged_churn_prs(repo: str, day: str) -> list[dict]:
    out, cursor = [], None
    while True:
        args = ["api", "graphql", "-f", f"query={SEARCH}", "-f", f"q=repo:{repo} is:pr is:merged merged:{day}"]
        if cursor:
            args += ["-f", f"c={cursor}"]
        page = json.loads(gh(args))["data"]["search"]
        out += [p for p in page["nodes"] if p.get("headRefName", "").startswith("churn/")]
        if not page["pageInfo"]["hasNextPage"]:
            return out
        cursor = page["pageInfo"]["endCursor"]


def hand_written(repo: str, number: int) -> int:
    files = gh(["api", "--paginate", f"repos/{repo}/pulls/{number}/files?per_page=100", "-q", ".[].filename"]).split()
    return sum(1 for f in files if not REGENERATED_RE.search(f))


def other_branches(runs_dirs: list[str]) -> set[str]:
    out = set()
    for d in runs_dirs:
        for m in glob.glob(f"{d}/*/meta.json"):
            try:
                meta = json.load(open(m))
            except (OSError, ValueError):
                continue
            out.add(meta.get("branch") or "churn/" + m.split("/")[-2])
    return out


def bucket(n: int) -> str:
    return "6" if n == 6 else "7" if n == 7 else "8+"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--factory", required=True, help="factory.json from the dashboard branch")
    ap.add_argument("--host", required=True, help="the host whose lump days to split")
    ap.add_argument("--other-runs", action="append", default=[], help="churn-runs dir of every OTHER host (repeatable)")
    ap.add_argument("--repo", default="squid-protocol/gitgalaxy")
    ap.add_argument("--out", required=True, help="quality_backfill.json to write (existing entries are kept)")
    a = ap.parse_args()

    fac = json.load(open(a.factory))
    others = other_branches(a.other_runs)
    try:
        result = json.load(open(a.out))
    except (OSError, ValueError):
        result = {}
    result.setdefault("hosts", {})
    for day, row in sorted((fac.get("hosts") or {}).get(a.host, {}).items()):
        by_size = (row.get("quality") or {}).get("by_size") or {}
        lump = by_size.get("6+")
        if not lump or not lump.get("merged"):
            continue
        big = [p for p in merged_churn_prs(a.repo, day) if p["changedFiles"] >= 6 and p["headRefName"] not in others]
        mine = [(p["number"], n) for p in big if (n := hand_written(a.repo, p["number"])) >= 6]
        sizes = collections.Counter(bucket(n) for _, n in mine)
        if len(mine) != lump["merged"]:
            print(f"{day}: lump {lump}, GitHub has {len(mine)} not on another host: left as a lump")
            continue
        if lump["fixed"] not in (0, lump["merged"]) and len(sizes) > 1:
            print(f"{day}: lump {lump}, sizes {dict(sizes)}: which one was fixed is unknown, left as a lump")
            continue
        new = {k: dict(v) for k, v in by_size.items() if k != "6+"}
        for b in ("6", "7", "8+"):
            n = sizes.get(b, 0)
            new[b] = {"merged": n, "fixed": (lump["fixed"] if n else 0) if len(sizes) == 1 else (n if lump["fixed"] else 0)}
        result["hosts"].setdefault(a.host, {})[day] = {"expect": by_size, "by_size": new, "prs": [n for n, _ in mine]}
        print(f"{day}: lump {lump} -> {dict(sizes)}")
    result["note"] = ("Corrections to factory.json quality.by_size per host and UTC day, applied by fleet_report only while the "
                      "host's recorded by_size still equals 'expect'. Built by squid-bot scripts/quality_backfill.py, "
                      f"last run {dt.date.today()}.")
    json.dump(result, open(a.out, "w"), indent=1, sort_keys=True)


if __name__ == "__main__":
    main()
