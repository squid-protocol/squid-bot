"""Tests for the Fleet CI report action engine (actions/fleet-report/fleet_report.py)."""

import re
import sys
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "actions" / "fleet-report"))
import fleet_report as dashboard  # noqa: E402

TODAY = date(2026, 10, 14)


def _day(merged: int, ok: int, bad: int, other: int) -> dict:
    return {"merged": merged, "runs": {"total": ok + bad + other, "success": ok, "failure": bad,
                                       "cancelled": other, "skipped": 0}}


def _data(days: int = 30) -> dict:
    return {
        "repo": "owner/repo",
        "updated": "2026-10-14T18:00Z",
        "open_prs": 9,
        "days": {(TODAY - timedelta(days=i)).isoformat(): _day(30 + i, 1500, 40, 300) for i in range(days)},
    }


def test_days_to_fetch_backfills_the_window_then_only_refreshes_recent_days():
    assert len(dashboard.days_to_fetch({}, TODAY, 30)) == 30
    have = _data()["days"]
    assert dashboard.days_to_fetch(have, TODAY, 30) == ["2026-10-12", "2026-10-13", "2026-10-14"]


def test_render_is_valid_svg_with_one_bar_per_day_and_real_totals():
    svg = dashboard.render(_data(), 30, TODAY)
    root = ET.fromstring(svg)
    assert root.tag.endswith("svg")
    titles = [t.text for t in root.iter("{http://www.w3.org/2000/svg}title")]
    assert sum("merged" in t for t in titles) == 30
    assert sum("runs" in t for t in titles) == 29  # the 29 finished days; today's failure rate waits for the day to end
    merged_total = sum(30 + i for i in range(30))
    assert f"{merged_total:,}" in svg
    assert "2.6% of runs failed (40 of 1,540" in svg  # 40 / (1500 + 40)


def test_render_ignores_history_outside_the_window():
    data = _data(40)
    svg = dashboard.render(data, 30, TODAY)
    assert "last 30 days" in svg


def test_render_adds_the_ci_cost_row_and_wait_chart_when_detail_exists():
    data = _data()
    for i, d in enumerate(sorted(data["days"])):
        data["days"][d]["detail"] = {"bot_runs": 100, "ci_changes": [{"pr": 5000 + i, "title": "t"}] if i % 10 == 0 else [],
                                     "wait_median": 1.0, "wait_p90": 4.0, "runner_min_est": 600, "sampled_runs": 24}
    svg = dashboard.render(data, 30, TODAY)
    ET.fromstring(svg)
    assert "job queue wait (p90)" in svg and "4.0 min" in svg
    assert "runner hours per merged PR" in svg
    assert svg.count("CI change(s) merged") == 3
    # without detail the extra row and chart stay out
    assert "job queue wait" not in dashboard.render(_data(), 30, TODAY)


def test_a_cost_axis_cap_draws_bigger_days_at_the_top_and_marks_them():
    data = _data()
    for i, d in enumerate(sorted(data["days"])):
        data["days"][d]["detail"] = {"bot_runs": 0, "ci_changes": [], "wait_median": 1.0, "wait_p90": 4.0,
                                     "runner_min_est": 60 * 30 * 25 if i == 5 else 600, "sampled_runs": 24}
        if i == 5:
            data["days"][d]["merged"] = 30
    capped = dashboard.render(data, 30, TODAY, dashboard.Config(repo="owner/repo", cost_max=10))
    ET.fromstring(capped)
    assert "▲ 25 h" in capped and "(above the 10 h axis)" in capped  # 750 h over the day's 30 merges, drawn at 10
    uncapped = dashboard.render(data, 30, TODAY)
    assert "▲ 25 h" not in uncapped and "above the" not in uncapped  # no cap: the per-PR axis fits the data
    # CI hours: the 750 h day is over 3x the 10 h median, so its bar is drawn at the top and marked
    assert "2 · CI hours — runner hours per day (est., sampled)" in uncapped and "▲ 750 h" in uncapped


def test_ci_hours_bars_split_by_origin_in_the_tip():
    data = _data()
    for d in sorted(data["days"]):
        data["days"][d]["detail"] = {"bot_runs": 0, "ci_changes": [], "wait_median": 1.0, "wait_p90": 4.0,
                                     "runner_min_est": 1200, "sampled_runs": 24,
                                     "sampled_min_by_origin": {"bot": 30.0, "main": 10.0}}
    svg = dashboard.render(data, 30, TODAY)
    ET.fromstring(svg)
    assert "Oct 13 · 20 runner hours old small sample, least reliable · 1,840 runs · bot 75%, main 25%" in svg
    assert "▲" not in svg and "least reliable (today so far)" in svg  # today drawn faded, like every chart


CFG = dashboard.Config(repo="owner/repo", agent_prefixes=["churn/", "claude/"])


def test_classify_pr_by_branch_body_marker_and_bot_author():
    assert dashboard.classify_pr({"headRefName": "churn/5164-x"}, CFG) == "agent"
    assert dashboard.classify_pr({"headRefName": "fix/x", "bodyText": "...\nGenerated with Claude Code"}, CFG) == "agent"
    assert dashboard.classify_pr({"headRefName": "fix/x", "bodyText": "agy-authored, Sonnet-checked"}, CFG) == "agent"
    assert dashboard.classify_pr({"headRefName": "dependabot/pip/x", "author": {"login": "dependabot[bot]"}}, CFG) == "automation"
    assert dashboard.classify_pr({"headRefName": "fix/x", "bodyText": "by hand", "author": {"login": "joe"}}, CFG) == "other"


def _detailed():
    data = _data()
    for i, d in enumerate(sorted(data["days"])):
        data["days"][d]["merged_by_class"] = {"agent": 20, "other": 8, "automation": 2 + i}
        data["days"][d]["merged"] = 30 + i
        data["days"][d]["detail"] = {
            "bot_runs": 100, "ci_changes": [{"pr": 5000 + i, "title": "CI: x | y"}] if i % 10 == 0 else [],
            "wait_median": 1.0, "wait_p90": 4.0 + (10 if i > 22 else 0), "runner_min_est": 600, "sampled_runs": 24,
            "sampled_min_by_workflow": {"Smoke Tests": 60.0, "Lint": 20.0},
            "sampled_min_by_origin": {"agent": 70.0, "main": 10.0}}
    return data


def test_render_splits_merged_prs_by_origin_and_shows_the_agent_share():
    svg = dashboard.render(_detailed(), 30, TODAY, CFG)
    ET.fromstring(svg)
    assert "Merged PRs per day, by origin" in svg and "Agent share of merged PRs" in svg
    assert "owner/repo: CI activity" in svg  # generic heading by default


def test_summary_compares_weeks_and_breaks_runner_time_down():
    md = dashboard.summary_md(_detailed(), CFG, 30, TODAY, [])
    assert "| Measure | Last 7 days | Previous 7 days |" in md
    assert "| Smoke Tests | 75.0% |" in md and "| Agent PRs | 87.5% |" in md
    assert "### CI changes merged" not in md  # none in the last 7 finished days of this fixture
    data = _detailed()
    data["days"][(TODAY - dashboard.timedelta(days=1)).isoformat()]["detail"]["ci_changes"] = [{"pr": 7, "title": "CI: a | b"}]
    assert "- #7: CI: a | b" in dashboard.summary_md(data, CFG, 30, TODAY, [])


def test_alerts_fire_only_past_the_limit():
    data = _detailed()
    assert dashboard.check_alerts(data, 30, TODAY, 20.0, None) == []
    assert "p90" in dashboard.check_alerts(data, 30, TODAY, 10.0, None)[0]
    assert dashboard.check_alerts(data, 30, TODAY, None, 100.0) == []


def test_run_origin_finds_the_pr_by_branch_when_github_omits_it(monkeypatch):
    calls = []

    def fake(path):
        calls.append(path)
        if path == "repos/owner/repo":
            return {"default_branch": "main"}
        if "pulls?head=owner:ci/x" in path:
            return [{"head": {"ref": "ci/x"}, "body": "Generated with [Claude Code](https://claude.com)",
                     "user": {"login": "joe", "type": "User"}}]
        if "pulls?head=" in path:
            return []
        raise AssertionError(path)

    monkeypatch.setattr(dashboard, "gh_json", fake)
    origin = dashboard.RunOrigin("owner/repo", CFG)
    assert origin({"head_branch": "main", "event": "push"}) == "main"
    assert origin({"head_branch": "ci/x", "event": "pull_request", "pull_requests": []}) == "agent"
    assert origin({"head_branch": "ci/x", "event": "pull_request", "pull_requests": []}) == "agent"
    assert sum("pulls?head=owner:ci/x" in c for c in calls) == 1  # cached per branch
    assert origin({"head_branch": "feature/y", "event": "pull_request"}) == "other"


def test_reruns_show_in_the_summary_and_a_tile_row(monkeypatch):
    data = _data()
    for d in sorted(data["days"]):
        data["days"][d]["detail"] = {"bot_runs": 100, "ci_changes": [], "wait_median": 1.0, "wait_p90": 4.0,
                                     "runner_min_est": 600, "sampled_runs": 24,
                                     "reruns": {"runs": 3, "attempts": 4, "passed": 1, "failed_again": 2,
                                                "by_workflow": {"GitGalaxy Smoke Tests": [0, 2, 0], "Det Sweep": [1, 0, 0]}}}
    svg = dashboard.render(data, 30, TODAY)
    ET.fromstring(svg)
    assert "Reruns that passed" in svg and "33.3%" in svg and "GitGalaxy Smoke Tests" in svg
    md = dashboard.summary_md(data, CFG, 30, TODAY, [])
    assert "| Reruns / day | 3.0 |" in md and "| GitGalaxy Smoke Tests | 14 | 0 | 14 |" in md


def test_rerun_counts_pages_two_hour_windows_and_splits_by_outcome(monkeypatch):
    calls = []

    def fake(path):
        calls.append(path)
        if "T10:00:00Z" in path:
            return {"workflow_runs": [{"name": "Smoke", "run_attempt": 3, "status": "completed", "conclusion": "failure"},
                                      {"name": "Det", "run_attempt": 2, "status": "completed", "conclusion": "success"},
                                      {"name": "Det", "run_attempt": 1, "status": "completed", "conclusion": "failure"}]}
        return {"workflow_runs": []}

    monkeypatch.setattr(dashboard, "gh_json", fake)
    r = dashboard.rerun_counts("o/r", "2026-10-15")
    assert len(calls) == 12
    assert r == {"runs": 2, "attempts": 3, "passed": 1, "failed_again": 1,
                 "by_workflow": {"Smoke": [0, 1, 0], "Det": [1, 0, 0]}}


def test_an_orchestrators_factory_json_adds_an_agent_row_and_a_summary_table():
    data = _data()
    for d in sorted(data["days"]):
        data["days"][d]["detail"] = {"bot_runs": 100, "ci_changes": [], "wait_median": 1.0, "wait_p90": 4.0,
                                     "runner_min_est": 600, "sampled_runs": 24}
    day = {"worker_hours": {"new_work": 14.0, "pr_fix": 4.0, "send_back": 2.0, "precheck_retry": 0.0},
           "new_work_share": 0.7, "slot_use": 0.5, "max_workers": 2, "loops_per_merged_pr": 1.2, "loop_runs": 12,
           "churn_merged": 10, "precheck": {"sent_back": 1, "passed": 3, "failed_again": 0}, "paused_hours": 1.0,
           "ci_busy_hours": 2.0, "idle_ticks": 30}
    data["factory"] = {"days": {(TODAY - timedelta(days=i)).isoformat(): day for i in range(0, 9)}}
    svg = dashboard.render(data, 30, TODAY)
    ET.fromstring(svg)
    assert "Agent time on new work (7d)" in svg and "70.0%" in svg and "Idle with a free slot" in svg and "5.0h/day" in svg
    md = dashboard.summary_md(data, CFG, 30, TODAY, [])
    assert "### Agent factory" in md and md.count("| 2026-10-") >= 7 and str(TODAY) not in md.split("### Agent factory")[1]
    assert "Agent time" not in dashboard.render(_data(), 30, TODAY)  # no factory.json: no row


def test_charts_show_each_days_own_numbers_not_a_trailing_average():
    data = _data()
    data["days"][TODAY.isoformat()] = _day(71, 900, 100, 0)  # a spike today: 71 merged, 90% pass
    data["days"][(TODAY - timedelta(days=1)).isoformat()] = _day(65, 900, 100, 0)  # and one on a finished day
    svg = dashboard.render(data, 30, TODAY)
    ET.fromstring(svg)
    assert "Oct 14 · 71 merged PRs (today so far)" in svg  # counts keep today's faded bar
    assert "Oct 13: 10.0% of runs failed (100 of 1,000" in svg  # a finished day's own rate, not an average
    assert "Oct 14: 10.0% of runs failed" not in svg  # ... but the day in progress is never a rate (2026-11-18)
    assert "Oct 12 · 32 merged PRs ·" in svg
    assert "7-day average" not in svg and "trailing" not in svg


BOT = dashboard.Config(repo="owner/repo", agent_prefixes=["claude/"], bot_prefixes=["churn/"], bot_name="promoter-bot",
                       events=[("2026-10-06", "shepherd on")])


def _with_bot(start: str = "2026-10-08") -> dict:
    data = _data()
    for d in sorted(data["days"]):
        bot = 25 if d >= start else 0
        data["days"][d]["merged_by_class"] = {"bot": bot, "agent": 5, "other": 10, "automation": 0}
        data["days"][d]["merged"] = bot + 15
        data["days"][d]["detail"] = {"bot_runs": 100, "ci_changes": [], "wait_median": 1.0, "sampled_runs": 24,
                                     "wait_p90": 2.0 if d >= start else 8.0, "runner_min_est": 600}
    return data


def test_bot_branches_are_their_own_class_ahead_of_agent_prefixes():
    assert dashboard.classify_pr({"headRefName": "churn/5164-x"}, BOT) == "bot"
    assert dashboard.classify_pr({"headRefName": "claude/x"}, BOT) == "agent"


def test_the_bot_start_is_found_from_its_first_merge_and_kept_in_view():
    data = _with_bot()
    assert dashboard.bot_start(data, BOT) == "2026-10-08"
    assert dashboard.bot_start(data, dashboard.Config(repo="owner/repo", bot_start="2026-10-01")) == "2026-10-01"
    assert dashboard.shown_days(data, BOT, 30, TODAY) == 30
    assert dashboard.shown_days(data, dashboard.Config(repo="o/r", bot_start="2026-09-01"), 30, TODAY) == 58


def test_render_tells_the_before_and_with_bot_story():
    svg = dashboard.render(_with_bot(), 30, TODAY, BOT)
    ET.fromstring(svg)
    assert "promoter-bot live · Oct 8" in svg and "Oct 6 · shepherd on" in svg
    # no shaded band: a start line (and the event lines) through every panel, five without factory.json
    assert 'class="band"' not in svg and svg.count('class="start"') == 5 and svg.count('class="mark"') == 5
    assert "175 of the 280 PRs merged since then were its own" in svg
    # the cards: the last finished day (Oct 13) against the day before, not period averages
    assert "Cards: Oct 13, the last finished UTC day, vs Oct 12." in svg
    assert "PROMOTER-BOT-MADE SHARE" in svg and "62.5%" in svg and "25 PRs · all agents 75.0%" in svg
    assert ">MERGED PRs</text>" in svg and ">40</text>" in svg and "Oct 12: 40 · +0%" in svg
    assert "before promoter-bot:" not in svg and "with promoter-bot (" not in svg  # no period-average cards
    # runner hours per PR without the before/with average lines
    assert "4 · CI load" in svg and 'class="avg"' not in svg and "h / PR with" not in svg
    assert "5 · Efficiency" in svg and "Spend" not in svg  # no factory.json: no dollar panels


def test_the_cards_follow_the_last_finished_day():
    data = _with_bot()
    data["days"]["2026-10-13"]["merged"] = 80  # yesterday doubled: the card says so, not a period average
    svg = dashboard.render(data, 30, TODAY, BOT)
    assert ">80</text>" in svg and "Oct 12: 40 · +100%" in svg
    data["days"]["2026-10-14"] = dict(data["days"]["2026-10-13"], merged=5)  # today so far is not a finished day
    assert "Cards: Oct 13, the last finished UTC day" in dashboard.render(data, 30, TODAY, BOT)


def test_dollar_panels_add_up_from_the_bots_start():
    data = _with_bot()
    data["factory"] = {"days": {"2026-10-07": {"usd": 50.0, "churn_merged": 1},
                                "2026-10-08": {"usd": 30.0, "churn_merged": 10}, "2026-10-09": {"usd": 20.0, "churn_merged": 15}}}
    svg = dashboard.render(data, 30, TODAY, BOT)
    ET.fromstring(svg)
    assert "Repo clones" not in svg
    # 2 · dollars spent since the start, and 3 · per merged PR with the overall average ($50 / 25 PRs)
    assert "2 · Spend — promoter-bot cost in dollars, cumulative since Oct 8" in svg and ">$50 total</text>" in svg
    assert "25 merged promoter-bot PRs for $50" in svg
    assert "3 · Cost per PR" in svg and "$3.00 per merged PR ($30.00 for 10)" in svg and "avg $2.00 per PR since Oct 8" in svg
    # what it cost comes before how close the limits are
    assert "4 · CI hours" in svg and "7 · Efficiency" in svg


def test_ci_hours_marks_the_pool_ceiling_with_a_dotted_line():
    data = _data(10)
    for d in data["days"].values():
        d["detail"] = {"bot_runs": 0, "ci_changes": [], "wait_median": 1.0, "wait_p90": 3.0, "runner_min_est": 100 * 60}
    svg = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo", runner_pool=20))
    ET.fromstring(svg)
    assert "runner max 480 h/day (20 runners)" in svg and 'class="avg"' in svg
    assert ">500</text>" in svg  # the axis stretches to keep the line in view, far above these 100 h days
    plain = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo"))
    assert "runner max" not in plain and 'class="avg"' not in plain  # no pool: no line


def test_ci_hours_shows_the_whole_org_where_its_readings_cover_the_day():
    data = _data(10)
    for d in data["days"].values():
        d["detail"] = {"bot_runs": 0, "ci_changes": [], "wait_median": 1.0, "wait_p90": 3.0, "runner_min_est": 100 * 60}
    covered, thin = (TODAY - timedelta(days=2)).isoformat(), (TODAY - timedelta(days=3)).isoformat()
    data["days"][covered]["detail"]["occupancy_org"] = {"runner_min": 300 * 60, "coverage": 1.0}
    data["days"][thin]["detail"]["occupancy_org"] = {"runner_min": 200 * 60, "coverage": 0.5}
    svg = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo", runner_pool=20))
    ET.fromstring(svg)
    assert "300 runner hours all repos, measured (100% of the day) · repo 100 h" in svg
    assert svg.count('<path class="hmeasured"') == 1  # the thin day stays an estimate, in a lighter grey
    assert "measured (readings)</text>" in svg and "old small sample</text>" in svg  # the legend names each method
    assert dashboard.org_runner_minutes(data["days"][covered]["detail"], 4) == 4 * 1440  # capped at the pool
    assert dashboard.org_runner_minutes(data["days"][thin]["detail"]) is None
    for d in data["days"].values():
        d["detail"].pop("occupancy_org", None)
    plain = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo", runner_pool=20))
    assert "hmeasured\"" not in plain.split("</style>")[1] and "(est., sampled)" in plain  # no org readings: as before


def test_limit_panels_show_each_days_limits_per_host():
    data = _data(10)
    day, older = (TODAY - timedelta(days=2)).isoformat(), (TODAY - timedelta(days=3)).isoformat()
    data["factory"] = {"days": {
        day: {"max_workers": 4, "worker_hours": {"new_work": 24.0, "pr_fix": 12.0}, "idle_hours": 3.0, "paused_hours": 1.0,
              "limits": {"hosts": 2, "minutes": {"code-gen": 1440, "owner": 1080, "unknown": 360},
                         "hours": {"00": {"code-gen": 40, "owner": 80}, "01": {"unknown": 120}}}},
        older: {"limits": {"hosts": 1, "minutes": {"ci": 1440}, "hours": {"00": {"ci": 60}}}}}}
    board = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo"))
    assert "Limit each day" not in board and "Bots allowed" not in board  # their own sheet: limits.svg
    svg = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo"), view="limits")
    ET.fromstring(svg)
    assert "1 · Limit each day" in svg and "2 · Limit each hour" in svg and "3 · Bots allowed vs working" in svg
    assert "· Efficiency" not in svg and "MERGED PRs" not in svg  # only these panels
    assert "the main limit was Code generation at max, 12.0 h per host" in svg  # the lead names the last finished day
    assert "Code generation at max 12.0 h, No ready work 9.0 h, Unknown 3.0 h" in svg  # two hosts' minutes, per host
    assert f"{dashboard._fmt_day(day)} 00:00 UTC: No ready work" in svg  # the hour's main limit
    assert "Waiting on owner" not in svg  # owner minutes fold into no ready work
    assert "up to 4 bots · 1.5 working on average (38% of slots) · 60 bot-hours unused" in svg
    assert 'class="biglbl"' in svg and "Limits: each minute gets" in svg
    assert dashboard.render(_data(10), 10, TODAY, dashboard.Config(repo="owner/repo"), view="limits") is None  # no data


def test_each_days_bar_names_how_it_was_measured():
    assert dashboard.runner_method({"occupancy": {"runner_min": 60, "coverage": 0.9}})[0] == "hmeasured"
    assert dashboard.runner_method({"occupancy": {"runner_min": 60, "coverage": 0.5}, "est_method": dashboard.EST_METHOD})[0] == "hsampled"
    assert dashboard.runner_method({"runner_min_est": 60})[0] == "hold"  # thin coverage or an old fixed sample: not measured


def test_job_times_beat_readings_and_samples_and_cover_every_repo():
    """2026-10-31: a day measured from every job's start and end comes first, for this repo and for the whole pool."""
    exact = {"repo": "owner/repo", "days": {"2026-10-12": {"runner_min": 400 * 60, "jobs": 900, "peak": 20,
                                                           "by_repo": {"owner/repo": 350 * 60, "owner/other": 50 * 60}}}}
    ex = dashboard.exact_detail(exact, "2026-10-12", "owner/repo")
    assert ex["runner_min"] == 350 * 60 and ex["org_runner_min"] == 400 * 60
    assert dashboard.exact_detail(exact, "2026-10-11", "owner/repo") is None
    detail = {"exact": ex, "occupancy": {"runner_min": 60, "coverage": 1.0},
              "occupancy_org": {"runner_min": 90, "coverage": 1.0}, "runner_min_est": 30, "est_method": dashboard.EST_METHOD}
    assert dashboard.runner_minutes(detail) == 350 * 60 and dashboard.org_runner_minutes(detail) == 400 * 60
    # measured, so never capped: over the pool is reported, not hidden
    assert dashboard.org_runner_minutes(detail, 10) == 400 * 60 and dashboard.runner_minutes(detail, 10) == 350 * 60
    assert dashboard.over_ceiling(detail, 10)
    assert dashboard.runner_method(detail) == ("hexact", "measured (job times)")
    assert dashboard.runner_source(detail) == "job times (900 jobs, every repo)"
    assert dashboard.exact_detail(exact, "2026-10-12", "owner/none")["runner_min"] == 0  # a repo with no jobs that day

    data = _data(10)
    for d in data["days"].values():
        d["detail"] = {"bot_runs": 0, "ci_changes": [], "wait_median": 1.0, "wait_p90": 3.0, "runner_min_est": 100 * 60}
    day = (TODAY - timedelta(days=4)).isoformat()
    data["days"][day]["detail"]["exact"] = dashboard.exact_detail({"days": {day: exact["days"]["2026-10-12"]}}, day,
                                                                  "owner/repo")
    svg = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo", runner_pool=20))
    ET.fromstring(svg)
    assert svg.count('<path class="hexact"') == 1 and "measured (job times)</text>" in svg
    assert "400 runner hours all repos, measured (job times) · repo 350 h" in svg


def test_job_times_correct_the_readings_taken_before_the_fix():
    """Readings before 2026-10-31 left out jobs running inside queued runs: on a measured day the running count becomes
    the measured one, kept beside what was read; later readings and unmeasured days stay as they are."""
    org, repo = [0.0] * 1440, [0.0] * 1440
    org[600], repo[600] = 19.5, 16.0  # 10:00 UTC
    exact = {"repo": "o/gg", "minutes": {"2026-10-28": {"org": org, "repo": repo}}}
    readings = [
        {"t": "2026-10-28T10:00:41Z", "scope": "org", "running": 14, "queued_runs": 30,
         "by_repo": {"o/gg": {"running": 13}, "o/x": {"running": 1}}},
        {"t": "2026-10-28T10:00:00Z", "scope": "repo", "running": 12, "by_repo": {"o/gg": {"running": 12}}},
        {"t": "2026-10-28T10:00:00Z", "scope": "org", "running": 20, "running_in_queued_runs": 5},  # after the fix
        {"t": "2026-10-27T10:00:00Z", "scope": "org", "running": 9},  # no job times that day
    ]
    fixed = dashboard.correct_readings(readings, exact)
    assert fixed[0]["running"] == 19.5 and fixed[0]["running_read"] == 14
    assert fixed[0]["by_repo"]["o/gg"]["running"] == 16.0 and fixed[0]["by_repo"]["o/x"]["running"] == 1
    assert fixed[1]["running"] == 16.0  # a repo reading takes the repo's share
    assert fixed[2:] == readings[2:]
    assert dashboard.correct_readings(readings, {}) == readings


def test_a_job_cancelled_while_it_waited_holds_no_runner_time(monkeypatch):
    """2026-10-31: a job cancelled before a runner took it still has a start and an end (54 of 60 jobs "running" at
    2026-10-05's peak minute); without a runner_id it is no runner time."""
    jobs = [{"created_at": "2026-10-05T20:25:18Z", "started_at": "2026-10-05T20:25:18Z",
             "completed_at": "2026-10-05T20:40:18Z", "conclusion": "cancelled", "runner_id": 0},
            {"created_at": "2026-10-05T20:10:00Z", "started_at": "2026-10-05T20:15:00Z",
             "completed_at": "2026-10-05T20:25:00Z", "conclusion": "cancelled", "runner_id": 1000094356},
            {"created_at": "2026-10-05T20:00:00Z", "started_at": "2026-10-05T20:00:00Z",
             "completed_at": "2026-10-05T20:05:00Z", "conclusion": "success", "runner_id": 7},
            # 2026-10-07: failed while it waited, 8 minutes, no runner
            {"created_at": "2026-10-07T16:51:38Z", "started_at": "2026-10-07T16:51:38Z",
             "completed_at": "2026-10-07T16:59:33Z", "conclusion": "failure", "runner_id": 0}]
    monkeypatch.setattr(dashboard, "gh_json", lambda path: {"jobs": jobs})
    assert dashboard.measure_run("o/r", 1) == {"m": 15.0, "w": [5.0, 0.0]}


def test_busy_while_waiting_reads_only_the_times_work_waited():
    day = "2026-10-20"
    readings = [{"t": f"{day}T0{i}:00:00Z", "running": n, "queued_runs": q}
                for i, (n, q) in enumerate([(14, 12), (20, 40), (10, 11), (3, 0)])]
    busy = dashboard.busy_while_waiting(readings, day, 20)
    assert busy == {"median": 14.0, "readings": 3, "peak": 20.0, "at_limit": 0.333}  # the quiet reading doesn't count
    assert dashboard.busy_while_waiting(readings[3:], day, 20) is None
    assert dashboard.busy_while_waiting(readings, "2026-10-21", 20) is None


def test_the_waiting_panel_shows_the_ceiling_against_the_limit():
    data = _data(10)
    day = (TODAY - timedelta(days=2)).isoformat()
    data["days"][day]["detail"] = {"bot_runs": 0, "ci_changes": [], "wait_median": 1.0, "wait_p90": 3.0,
                                   "busy_while_waiting": {"median": 14.0, "readings": 40, "peak": 20.0, "at_limit": 0.02}}
    svg = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo", runner_pool=20), view="limits")
    ET.fromstring(svg)
    assert "Runners in use while work waits" in svg and "runner limit 20" in svg
    assert "median 14 running, peak 20 · at the limit 2% of the time · 40 readings" in svg


def test_the_backfill_file_reaches_the_charts(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc).date()
    rows = list(_data(10)["days"].values())
    days = {(now - timedelta(days=i + 1)).isoformat(): {**row, "detail": {"bot_runs": 0, "ci_changes": [], "wait_median": 1.0, "wait_p90": 3.0}}
            for i, row in enumerate(rows)}
    (tmp_path / "metrics.json").write_text(json.dumps({"repo": "owner/repo", "updated": f"{now}T00:00:00Z", "days": days}))
    day = (now - timedelta(days=2)).isoformat()
    reading = {"t": f"{day}T06:00:00Z", "running": 14, "queued_runs": 30, "scope": "repo", "source": "churn-tick"}
    (tmp_path / dashboard.OCC_BACKFILL_FILE).write_text(json.dumps(reading) + "\n")
    monkeypatch.setattr(sys, "argv", ["fleet_report.py", "--repo", "owner/repo", "--render-only", "--out", str(tmp_path), "--runner-pool", "20"])
    assert dashboard.main() == 0
    assert "median 14 running" in (tmp_path / "limits.svg").read_text(encoding="utf-8")


def test_section_headings_group_the_panels_and_drop_out_when_empty():
    data = _with_bot()
    svg = dashboard.render(data, 30, TODAY, BOT)
    ET.fromstring(svg)
    assert "WHAT CAME OUT?" in svg and "HOW CLOSE ARE THE LIMITS?" in svg
    assert "WAS IT GOOD?" not in svg and "WHAT DID IT COST?" not in svg  # no factory.json: nothing under them
    data["factory"] = {"days": {"2026-10-08": {"usd": 30.0, "churn_merged": 10}, "2026-10-09": {"usd": 20.0, "churn_merged": 15}}}
    svg = dashboard.render(data, 30, TODAY, BOT)
    assert svg.index("WHAT CAME OUT?") < svg.index("1 · Delivery") < svg.index("WHAT DID IT COST?") < svg.index("2 · Spend")
    assert svg.index("3 · Cost per PR") < svg.index("HOW CLOSE ARE THE LIMITS?") < svg.index("4 · CI hours")


def test_axes_use_the_tightest_round_step():
    assert dashboard._nice_axis(26.05) == (30, 10)
    assert dashboard._nice_axis(102) == (125, 25)
    assert dashboard._nice_axis(790) == (800, 200)
    assert dashboard._nice_axis(0.4) == (0.4, 0.1)


def _run(name, conclusion, minutes):
    return {"name": name, "status": "completed", "conclusion": conclusion,
            "run_started_at": "2026-10-14T10:00:00Z", "updated_at": f"2026-10-14T10:{minutes:02d}:00Z"}


def test_minutes_saved_prices_a_cancelled_run_at_its_workflows_median_success():
    runs = [_run("Smoke", "success", 20), _run("Smoke", "success", 30), _run("Smoke", "success", 40),
            _run("Smoke", "cancelled", 5),        # would have run 30: saved 25
            _run("Lint", "cancelled", 1),         # no successful Lint run to price it
            _run("Shepherd", "cancelled", 0), _run("Shepherd", "success", 1),  # bookkeeping: skipped
            {**_run("Smoke", "skipped", 0)}]
    c = dashboard.minutes_saved(runs, {"Shepherd"})
    assert c == {"wall_min": 96, "saved_min_est": 25, "cancelled": 2, "unpriced": 1}
    assert round(dashboard.saved_share(c), 3) == round(25 / 121, 3)


def test_the_efficiency_chart_plots_minutes_saved_and_failed_runs_as_percentages():
    data = _data()
    detail = {"bot_runs": 0, "ci_changes": [], "wait_median": 1.0, "wait_p90": 4.0, "runner_min_est": 600,
              "sampled_runs": 24,
              "cancel_savings": {"wall_min": 900, "saved_min_est": 100, "cancelled": 12, "unpriced": 0}}
    data["days"][(TODAY - timedelta(days=1)).isoformat()]["detail"] = dict(detail)  # a finished day
    data["days"][TODAY.isoformat()]["detail"] = {**detail, "cancel_savings": {**detail["cancel_savings"], "saved_min_est": 777}}
    svg = dashboard.render(data, 30, TODAY)
    ET.fromstring(svg)
    assert "10.0% of run minutes saved by early cancellation (est. 100 of 1,000 min; 12 runs cancelled)" in svg
    assert "est. 777" not in svg  # the day in progress is not a point on the chart (2026-11-18)
    assert "minutes saved (est.)" in svg and "runs failed" in svg
    md = dashboard.summary_md(data, CFG, 30, TODAY, [])
    assert "| Proof · failed runs |" in md


def test_fetch_day_counts_each_outcome_in_windows_so_a_busy_day_passes_the_2500_cap(monkeypatch):
    def fake(path):  # 1,000 successes and 10 failures per 6-hour window; GitHub stops counting at 2,500
        n = 1000 if "status=success" in path else 10
        return min(2500, n if ".." in path else 4 * n)
    monkeypatch.setattr(dashboard, "gh_count", fake)
    monkeypatch.setattr(dashboard, "merged_counts", lambda repo, day, cfg: {"merged": 0})
    runs = dashboard.fetch_day("owner/repo", "2026-10-18", CFG)["runs"]
    assert runs["success"] == 4000
    assert runs["failure"] == 40


# ---------------------------------------------------------------- sampling (2026-10-24 rework)

import json
import math
import random

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "gitgalaxy_runs_2026-10-23.json").read_text())


def _population(seed: int = 0) -> tuple[list[dict], dict[str, float]]:
    """A day the size of gitgalaxy's 2026-10-23 (7,628 completed runs) drawn from that day's 297 measured runs: the
    real heavy tail and workflow mix, with a known true total."""
    rng = random.Random(seed)
    pop, truth = [], {}
    for i in range(FIXTURE["population"]):
        r = rng.choice(FIXTURE["runs"])
        pop.append({"id": 10_000 + i, "name": r["name"], "wall": r["wall"]})
        truth[str(10_000 + i)] = r["minutes"]
    return pop, truth


def _measure(pop, truth, cfg, seed):
    plan = dashboard.sample_plan(pop, set(), cfg, seed=seed)
    measured = {str(r["id"]): {"m": truth[str(r["id"])]} for r in plan}
    return dashboard.ratio_estimate(pop, measured), len(measured)


def test_old_fixed_24_run_estimate_was_mostly_noise_on_a_real_day():
    """The case the owner caught (564 h on 2026-10-23, pool ceiling 480 h): 24 runs of a heavy-tailed day."""
    pop, truth = _population()
    total = sum(truth.values())
    rng = random.Random(1)
    ids = [str(r["id"]) for r in pop]
    errs = []
    for _ in range(400):
        pick = rng.sample(ids, 24)
        errs.append(abs(sum(truth[i] for i in pick) / 24 * len(pop) - total) / total)
    assert sum(e > 0.25 for e in errs) / len(errs) > 0.5  # most days off by more than 25%


def test_stratified_ratio_sample_is_accurate_and_its_interval_covers_the_truth():
    pop, truth = _population()
    total = sum(truth.values())
    cfg = dashboard.Config(repo="o/r", sample_fraction=0.05, sample_min=30)
    covered, errs = 0, []
    for seed in range(40):
        est, n = _measure(pop, truth, cfg, seed=f"day-{seed}")
        assert n >= math.ceil(0.05 * len(pop))
        errs.append(abs(est["total"] - total) / total)
        covered += abs(est["total"] - total) <= est["half_width"]
    assert sorted(errs)[len(errs) // 2] < 0.12  # median error at 5%
    assert covered >= 32  # the 95% interval covers the truth in >= 80% of 40 days
    est, _ = _measure(pop, truth, cfg, seed="x")
    measured = {k for k in est["weights"]}
    assert abs(sum(truth[k] * w for k, w in est["weights"].items()) - est["total"]) < 1e-6 * est["total"]
    assert abs(sum(est["by_workflow"].values()) - est["total"]) < 1e-6 * est["total"]  # splits add up
    assert measured


def test_sample_plan_scales_with_volume_covers_every_workflow_and_is_stable():
    pop, _ = _population()
    cfg = dashboard.Config(repo="o/r", sample_fraction=0.05, sample_min=30)
    plan = dashboard.sample_plan(pop, set(), cfg, seed="2026-10-23")
    assert len(plan) >= 0.05 * len(pop)
    assert {r["name"] for r in plan} == {r["name"] for r in pop}  # at least one per workflow
    assert {r["name"] for r in plan[:len({r['name'] for r in pop})]} == {r["name"] for r in pop}  # round-robin first
    assert [r["id"] for r in plan] == [r["id"] for r in dashboard.sample_plan(pop, set(), cfg, seed="2026-10-23")]
    half = {str(r["id"]) for r in plan[: len(plan) // 2]}
    rest = dashboard.sample_plan(pop, half, cfg, seed="2026-10-23")
    assert not half & {str(r["id"]) for r in rest} and len(rest) == len(plan) - len(half)  # a re-run tops up only
    small = dashboard.sample_plan(pop[:200], set(), cfg, seed="s")
    assert len(small) >= 30  # the floor on a quiet day


def test_fetch_detail_measures_each_run_once_within_the_budget(monkeypatch):
    runs = [{"id": i, "name": "wf" + str(i % 3), "status": "completed", "conclusion": "success",
             "run_started_at": "2026-10-23T10:00:00Z", "updated_at": "2026-10-23T10:05:00Z", "event": "push",
             "head_branch": "main"} for i in range(1, 401)]
    looked = []
    monkeypatch.setattr(dashboard, "day_runs", lambda repo, day: runs)
    monkeypatch.setattr(dashboard, "gh_count", lambda path: 0)

    def gh(path):
        if "/jobs" in path:
            looked.append(path)
            return {"jobs": [{"started_at": "2026-10-23T10:01:00Z", "completed_at": "2026-10-23T10:04:00Z",
                              "created_at": "2026-10-23T10:00:00Z", "conclusion": "success"}]}
        return []

    monkeypatch.setattr(dashboard, "gh_json", gh)
    cfg = dashboard.Config(repo="o/r", sample_fraction=0.1, sample_min=5)
    budget = [25]
    d1 = dashboard.fetch_detail("o/r", "2026-10-23", {}, lambda r: "main", cfg, None, budget)
    assert budget == [0] and d1["sampled_runs"] == 25 and d1["sample_target"] == 40
    d2 = dashboard.fetch_detail("o/r", "2026-10-23", {}, lambda r: "main", cfg, d1, [100])
    assert d2["sampled_runs"] == 40 and len(looked) == 40  # topped up, nothing measured twice
    assert d2["runner_min_est"] == 3 * 400 and d2["runner_min_ci"] == 0  # every run 3 runner-min: exact
    assert d2["est_method"] == dashboard.EST_METHOD and d2["wait_median"] == 1.0


def test_collect_never_blanks_an_older_days_estimate_when_the_budget_is_spent(monkeypatch):
    data = _data(10)
    for d in data["days"].values():
        d["merged_by_class"] = {"other": 1}
    old_day, older_day = (TODAY - timedelta(days=4)).isoformat(), (TODAY - timedelta(days=5)).isoformat()
    kept = {"runner_min_est": 9_000, "wait_p90": 4.2, "sampled_runs": 24, "bot_runs": 1}  # the old fixed sample
    data["days"][old_day]["detail"] = dict(kept)
    data["days"][older_day]["detail"] = dict(kept)
    fetched = []

    def detail(repo, day, bots, origin, cfg, prev, budget):
        fetched.append(day)
        budget[0] = 0  # the fresh days spend the whole budget; nothing left for older days
        return {"bot_runs": 7, "reruns": {}, "cancel_savings": {}, "est_method": dashboard.EST_METHOD,
                "runner_min_est": None, "wait_p90": 0.0, "sampled_runs": 0, "sample_target": 150, "sample": {}}

    monkeypatch.setattr(dashboard, "fetch_day", lambda repo, day, cfg: _day(1, 1, 0, 0))
    monkeypatch.setattr(dashboard, "merged_counts", lambda repo, day, cfg: {"merged_by_class": {"other": 1}})
    monkeypatch.setattr(dashboard, "bot_workflow_ids", lambda repo, cfg: {})
    monkeypatch.setattr(dashboard, "RunOrigin", lambda repo, cfg: None)
    monkeypatch.setattr(dashboard, "fetch_detail", detail)
    monkeypatch.setattr(dashboard, "collect_scorecard", lambda cfg, data, today, days: {})
    monkeypatch.setattr(dashboard, "gh_count", lambda path: 0)
    out = dashboard.collect(dashboard.Config(repo="owner/repo"), 10, data, TODAY)
    assert old_day not in fetched and older_day not in fetched  # no budget: older days are left for the next run
    assert out["days"][old_day]["detail"] == kept
    # a day refreshed with nothing measured keeps its estimate, takes the new exact counts, and stays incomplete
    data["days"][old_day]["detail"] = dict(kept)
    monkeypatch.setattr(dashboard, "days_to_fetch", lambda have, today, days: [old_day])
    out = dashboard.collect(dashboard.Config(repo="owner/repo"), 10, data, TODAY)
    det = out["days"][old_day]["detail"]
    assert det["runner_min_est"] == 9_000 and det["wait_p90"] == 4.2 and det["bot_runs"] == 7
    assert "est_method" not in det  # still the old estimator: re-sampled once there is budget


def _busy_day(per_hour: dict[int, int]) -> list[dict]:
    """Runs spread evenly through each hour; per_hour[h] runs created in hour h."""
    out, i = [], 0
    for h, n in per_hour.items():
        for k in range(n):
            i += 1
            out.append({"id": i, "workflow_id": 7 if i % 4 == 0 else 1,
                        "created_at": f"2026-10-24T{h:02d}:{k * 3600 // n // 60:02d}:{k * 3600 // n % 60:02d}Z"})
    return out


def _fake_runs_api(runs: list[dict], calls: list[str]):
    """gh_json for repos/o/r/actions/runs?created=A..B: total_count capped like GitHub (listing stops at 1,000, the
    count at 2,500)."""
    def gh(path):
        calls.append(path)
        span = path.split("created=")[1].split("&")[0]
        a, b = span.split("..")
        hit = [r for r in runs if a <= r["created_at"] <= b]
        page = int((re.search(r"[?&]page=(\d+)", path) or ["", "1"])[1])
        per = int(re.search(r"per_page=(\d+)", path)[1])
        listed = hit[:1000]
        return {"total_count": min(len(hit), 2500), "workflow_runs": listed[(page - 1) * per: page * per]}
    return gh


def test_busy_days_are_counted_and_listed_in_full_past_githubs_caps(monkeypatch):
    runs = _busy_day({h: 700 for h in range(24)})  # 16,800 runs: 1,400 per 2 h, 4,200 per 6 h
    calls: list[str] = []
    monkeypatch.setattr(dashboard, "gh_json", _fake_runs_api(runs, calls))
    assert dashboard.count_runs("o/r", "2026-10-24") == len(runs)  # 6-hour windows split until under 2,500
    listed = dashboard.day_runs("o/r", "2026-10-24")
    assert sorted(r["id"] for r in listed) == [r["id"] for r in runs]  # every run once, none lost at 1,000
    quiet = _busy_day({h: 40 for h in range(24)})
    calls.clear()
    monkeypatch.setattr(dashboard, "gh_json", _fake_runs_api(quiet, calls))
    assert len(dashboard.day_runs("o/r", "2026-10-24")) == len(quiet) and len(calls) == 12  # no split, no extra calls


def test_bot_runs_come_from_the_full_listing(monkeypatch):
    runs = [{**r, "name": "wf", "status": "completed", "conclusion": "success", "event": "push", "head_branch": "main",
             "run_started_at": "2026-10-24T10:00:00Z", "updated_at": "2026-10-24T10:05:00Z"}
            for r in _busy_day({10: 400})]
    monkeypatch.setattr(dashboard, "day_runs", lambda repo, day: runs)
    monkeypatch.setattr(dashboard, "gh_json", lambda path: [] if "/commits" in path else {"jobs": []})
    det = dashboard.fetch_detail("o/r", "2026-10-24", {"CI shepherd": 7}, lambda r: "main",
                                 dashboard.Config(repo="o/r"), None, [0])
    assert det["bot_runs"] == 100  # every 4th run is workflow 7, counted without a capped total_count
    assert det["bot_outcomes"] == {"success": 100, "failure": 0}
    row = {"runs": {"success": 900, "failure": 443, "total": 1400}, "detail": {"bot_outcomes": {"success": 400, "failure": 381}}}
    assert dashboard.judged_runs(row) == (500, 62)  # Oct 22's shape: the bot's own failures don't read as CI failing
    assert dashboard.judged_runs({"runs": row["runs"]}) == (900, 443)  # a day stored before bot_outcomes: as before


def test_charts_and_cards_never_show_more_runner_time_than_the_pool_can_run():
    detail = {"runner_min_est": 520 * 60, "runner_min_ci": 85 * 60, "sampled_runs": 447, "population": 8606,
              "est_method": dashboard.EST_METHOD}
    assert dashboard.runner_minutes(detail) == 520 * 60  # raw: the alert still sees the overshoot
    assert dashboard.runner_minutes(detail, pool=20) == 480 * 60
    assert dashboard.runner_minutes({"runner_min_est": 300 * 60}, pool=20) == 300 * 60
    data = _data(10)
    for d in data["days"].values():
        d["detail"] = {"bot_runs": 0, "ci_changes": [], "wait_median": 1.0, "wait_p90": 3.0, "runner_min_est": 300 * 60}
    over = (TODAY - timedelta(days=2)).isoformat()
    data["days"][over]["detail"] = {**data["days"][over]["detail"], **detail}
    svg = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo", runner_pool=20))
    ET.fromstring(svg)
    assert "480 runner hours" in svg and "the estimate (520 h) is over what 20 runners can do in a day" in svg
    assert dashboard.check_alerts(data, 10, TODAY, None, None, pool=20)  # flagged all the same


def test_occupancy_day_is_time_weighted_bounded_and_reports_coverage():
    day = "2026-10-23"
    full = [{"t": f"{day}T{h:02d}:{m:02d}:00Z", "running": 20} for h in range(24) for m in (0, 15, 30, 45)]
    occ = dashboard.occupancy_day(full, day)
    assert occ["coverage"] == 1.0 and occ["runner_min"] == 20 * 1440  # a full pool all day is exactly the ceiling
    gappy = [r for r in full if not r["t"][11:13] in ("03", "04", "05", "06")]  # four hours missing
    occ2 = dashboard.occupancy_day(gappy, day)
    assert 0.8 < occ2["coverage"] < 0.9 and occ2["runner_min"] <= 20 * 1440
    sparse = full[::12]  # every 3 h: mostly uncovered
    assert dashboard.occupancy_day(sparse, day)["coverage"] < dashboard.OCC_MIN_COVERAGE
    detail = {"runner_min_est": 33_840, "runner_min_ci": 9_000, "sampled_runs": 24, "population": 6667,
              "occupancy": dashboard.occupancy_day(sparse, day)}
    assert dashboard.runner_minutes(detail) == 33_840  # occupancy too thin: the sample's figure
    detail["occupancy"] = occ
    assert dashboard.runner_minutes(detail) == 28_800 and dashboard.runner_source(detail).startswith("occupancy")


def test_alert_flags_a_day_over_the_pools_ceiling():
    data = _data(10)
    base = {"wait_median": 1.0, "wait_p90": 3.0, "bot_runs": 0, "ci_changes": []}
    for d in data["days"].values():
        d["detail"] = {**base, "runner_min_est": 400 * 60}
    over = (TODAY - timedelta(days=2)).isoformat()
    data["days"][over]["detail"] = {**base, "runner_min_est": 564 * 60, "runner_min_ci": 300 * 60, "sampled_runs": 24,
                                    "population": 6667}
    alerts = dashboard.check_alerts(data, 10, TODAY, None, None, pool=20)
    assert len(alerts) == 1 and alerts[0].startswith(f"{over}: runner time 564 h is over the pool's 480 h")
    assert dashboard.check_alerts(data, 10, TODAY, None, None, pool=None) == []


def test_occupancy_reading_counts_every_repo_of_the_owner(monkeypatch):
    """Owner policy 2026-10-24: the runner pool is the owner's, shared by all its repos, so all of them are counted."""
    runs = {"o/gitgalaxy": [{"id": 1, "status": "in_progress"}, {"id": 2, "status": "queued"}],
            "o/crucible": [{"id": 3, "status": "in_progress"}], "o/quiet": [{"id": 4, "status": "completed"}]}
    jobs = {1: ["in_progress", "in_progress", "queued"], 2: ["in_progress", "queued"], 3: ["in_progress"]}

    def gh(path):
        if path.startswith("orgs/o/repos"):
            return [{"full_name": n} for n in runs] + [{"full_name": "o/old", "archived": True}]
        if "/jobs" in path:
            return {"jobs": [{"status": s} for s in jobs[int(path.split("/runs/")[1].split("/")[0])]]}
        rs = runs[path.split("/actions")[0].removeprefix("repos/")]
        want = "in_progress" if "status=in_progress" in path else "queued"
        got = [x for x in rs if x["status"] == want]
        return {"workflow_runs": got, "total_count": len(got)}

    monkeypatch.setattr(dashboard, "gh_json", gh)
    r = dashboard.occupancy_reading("o/gitgalaxy", "org")
    # 2026-10-31: a `queued` run can already have jobs on runners (run 2); they hold the pool like any other
    assert (r["running"], r["queued"], r["queued_runs"], r["repos_read"]) == (4, 2, 1, 3)
    assert r["running_in_queued_runs"] == 1
    assert r["by_repo"] == {"o/gitgalaxy": {"running": 3, "queued": 2, "queued_runs": 1, "running_in_queued_runs": 1},
                            "o/crucible": {"running": 1, "queued": 0, "queued_runs": 0, "running_in_queued_runs": 0}}
    only = dashboard.occupancy_reading("o/gitgalaxy", "repo")
    assert only["running"] == 3 and list(only["by_repo"]) == ["o/gitgalaxy"]
    monkeypatch.setenv("GITHUB_RUN_ID", "3")  # taken from a workflow run: its own job holds a runner, not the fleet's
    assert dashboard.occupancy_reading("o/gitgalaxy", "org")["running"] == 3
    monkeypatch.delenv("GITHUB_RUN_ID")
    day = "2026-10-23"
    readings = [{**r, "t": f"{day}T{h:02d}:{m:02d}:00Z"} for h in range(24) for m in (0, 15, 30, 45)]
    assert dashboard.occupancy_day(readings, day)["runner_min"] == 4 * 1440  # the pool's load
    assert dashboard.occupancy_day(readings, day, repo="o/gitgalaxy")["runner_min"] == 3 * 1440  # this repo's share
    assert dashboard.occupancy_day(readings, day, repo="o/none")["runner_min"] == 0


def _factory_data():
    data = _data(10)
    days = sorted(data["days"])
    data["scorecard"] = {"open_now": 100, "days": {
        d: {"opened": 6, "closed": 4, "resolved": 4, "resolved_by_bot": 4, "not_planned": 0, "red_main": 2 if d == days[-3] else 0,
            "red_main_open": 0, "red_main_h_median": 1.5 if d == days[-3] else None, "opened_by_origin": {"owner": 2, "agent": 3, "automation": 1}} for d in days}}
    data["factory"] = {"days": {d: {"usd": 40.0, "first_pass": {"merged": 20, "first_pass": 15},
                                    "worker_hours": {"new_work": 1.0}} for d in days}}
    return data


def test_red_main_day_counts_the_label_still_red_and_hours_to_green(monkeypatch):
    seen = []

    def gql(query, **v):
        seen.append(v["q"])
        return {"search": {"nodes": [{"createdAt": "2026-10-24T10:00:00Z", "closedAt": "2026-10-24T11:00:00Z"},
                                     {"createdAt": "2026-10-24T12:00:00Z", "closedAt": "2026-10-24T15:00:00Z"},
                                     {"createdAt": "2026-10-24T20:00:00Z", "closedAt": None}, {}]}}

    monkeypatch.setattr(dashboard, "gh_graphql", gql)
    got = dashboard.red_main_day("o/r", "2026-10-24", "ci-red-main")
    assert got == {"red_main": 3, "red_main_open": 1, "red_main_h_median": 3.0}
    assert seen == ['repo:o/r is:issue label:"ci-red-main" created:2026-10-24']


def test_change_failure_panel_is_left_out_without_red_main_data():
    data = _factory_data()
    for s in data["scorecard"]["days"].values():
        for k in ("red_main", "red_main_open", "red_main_h_median"):
            s.pop(k)
        s["reverts"] = 1  # the old title-match fields no longer draw anything
    assert "Change failure" not in dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo"))


def test_dashboard_draws_issue_arrows_first_pass_change_failure_and_cost_per_issue():
    """Owner 2026-10-24: issues opened as arrows up stacked by who opened them (people purple, agents blue), closed as a
    green arrow down, a pair per day; then first-pass, change failure and cost per resolved issue over time."""
    svg = dashboard.render(_factory_data(), 10, TODAY, dashboard.Config(repo="owner/repo"))
    ET.fromstring(svg)
    for needle in ("Issues — opened ▲ (by who) and closed ▼", 'class="people"', 'class="agents"', 'class="closed"',
                   "First-pass rate", 'class="band"', "Change failure", "Cost per resolved issue"):
        assert needle in svg, needle
    assert "opened 6 (people 2, agents 3, bots 1); closed 4 as completed" in svg
    assert "6.2% (2 times main went red for 32 merged PRs; median 1.5 h to green)" in svg
    assert "75% first pass (15 of 20" in svg  # exact from the factory's records, with its 95% band
    assert "$10.00 per issue, average of the last 7 day(s)" in svg  # $40 / 4 issues, paired day by day


def test_goals_sheet_renders_any_goal_in_the_generic_shape():
    data = _data(3)
    data["factory"] = {"goals": [{
        "id": "x", "title": "Services migrated", "unit": "services", "levels": ["S0", "S1", "S2"], "target": "S2",
        "group_label": "team", "measured": "2026-10-14T10:00Z",
        "history": {"2026-10-12": {"S0": 5, "S1": 3, "S2": 2}, "2026-10-14": {"S0": 2, "S1": 3, "S2": 5}},
        "groups": {"payments": {"S2": 3}, "search": {"S0": 2, "S1": 3, "S2": 2}},
        "blockers": [{"name": "svc/ledger.py", "group": "payments", "holes": 2, "note": "needs a schema", "issues": []}]}]}
    svg = dashboard.render_goals(data, TODAY, dashboard.Config(repo="owner/repo"))
    ET.fromstring(svg)
    assert "Services migrated" in svg and "5 of 10" in svg and "+3" in svg  # at target now, change since the first day
    assert "1 of 2" in svg and "3/3" in svg and "2/7" in svg  # teams done; per-team counts
    assert 'class="noissue"' in svg and "ledger.py" in svg  # a blocker nobody is on
    assert dashboard.render_goals(_data(3), TODAY, dashboard.Config(repo="owner/repo")) is None


def test_cost_per_issue_starts_at_the_first_bot_resolved_day_and_averages_only_days_it_has():
    """Owner 2026-10-24: no zero-filled days and no false trend: the bot's spend over the issues it did the work on,
    from the first day it resolved one; day 1 is one day's figure, day 2 the average of two."""
    data = _factory_data()
    days = sorted(data["days"])
    data["scorecard"]["days"][days[0]]["resolved_by_bot"] = 0  # the bot's first part-day: people resolved them
    data["factory"]["days"][days[1]]["usd"] = 20.0  # day 2: $20 / 4 = $5
    svg = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo"))
    assert "$5.00 per issue, average of the last 1 day(s)" in svg  # the line starts on day 2, alone
    assert "$7.50 per issue, average of the last 2 day(s)" in svg  # ($20 + $40) / 8
    first_day = dashboard._fmt_day(days[0])
    assert f"{first_day}: $40 / 0 issues" not in svg and f"{first_day}: $" not in svg  # no dot for day 1 at all


def test_an_issue_counts_as_bot_resolved_only_if_bot_work_merged_before_it_closed():
    cfg = dashboard.Config(repo="o/r", bot_prefixes=["churn/"])
    ev = lambda branch, merged_at: {"source": {"merged": True, "headRefName": branch, "mergedAt": merged_at}}  # noqa: E731
    node = lambda *evs: {"closedAt": "2026-10-12T10:00:00Z", "timelineItems": {"nodes": list(evs)}}  # noqa: E731
    assert dashboard.bot_worked(node(ev("churn/1-x", "2026-10-12T09:00:00Z")), cfg)
    assert dashboard.bot_worked(node(ev("churn/1-x", "2026-10-12T10:30:00Z")), cfg)  # merge, then the close follows
    assert not dashboard.bot_worked(node(ev("churn/9-later", "2026-10-15T09:00:00Z")), cfg)  # a later slice only mentions it
    assert not dashboard.bot_worked(node(ev("feat/human", "2026-10-12T09:00:00Z")), cfg)
    assert dashboard.bot_worked(node({"closer": {"headRefName": "churn/2-y"}}), cfg)  # closed by a bot PR


def test_api_panel_shows_the_busiest_hour_against_the_limit_and_exhausted_days():
    data = _factory_data()
    days = sorted(data["days"])
    data["factory"]["days"][days[-2]]["api"] = {"peak_hour": 5000, "readings_at_zero": 3, "churn_calls": 900,
                                                "churn_by_caller": {"pr_snapshot": 400, "inflight_files": 300}}
    data["factory"]["days"][days[-3]]["api"] = {"peak_hour": 3100, "readings_at_zero": 0, "churn_calls": 500}
    svg = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo"))
    ET.fromstring(svg)
    assert "GitHub API — calls in the busiest hour" in svg and "limit 5,000/h" in svg
    assert "3×0" in svg and "busiest hour 5,000 calls; 3 readings at 0; churn made 900 calls" in svg


def test_writes_are_counted_per_account_and_hour_and_drawn_against_the_guidance(monkeypatch):
    """Owner 2026-10-24: secondary limits count content-creating writes per account (~500/h): watch them."""
    day = "2026-10-13"
    comments = [{"user": {"login": "me"}, "created_at": f"{day}T03:0{i}:00Z"} for i in range(5)] + \
               [{"user": {"login": "shep[bot]"}, "created_at": f"{day}T04:00:00Z"}]
    events = [{"event": "labeled", "actor": {"login": "me"}, "created_at": f"{day}T03:30:00Z"},
              {"event": "subscribed", "actor": {"login": "me"}, "created_at": f"{day}T03:31:00Z"},  # not a write
              {"event": "merged", "actor": {"login": "shep[bot]"}, "created_at": f"{day}T04:10:00Z"},
              {"event": "labeled", "actor": {"login": "me"}, "created_at": "2026-10-12T23:00:00Z"},  # the day before
              {"event": "milestoned", "actor": {"login": "me"}, "created_at": f"{day}T03:30:20Z"}]  # a write (Dec 2 retag)
    monkeypatch.setattr(dashboard, "gh_json", lambda path: comments if "comments" in path else events)
    monkeypatch.setattr(dashboard, "gh_graphql", lambda query, **v: {"search": {
        "nodes": [{"createdAt": f"{day}T03:45:00Z", "author": {"login": "me"}}] if "is:pr" in v["q"] else [],
        "pageInfo": {"hasNextPage": False}}})
    w = dashboard.fetch_writes_day("o/r", day)
    assert w["me"] == {"total": 8, "busiest_hour": 8, "busiest_minute": 2, "hours": {"03": 8}}  # 5 comments, label, milestone, PR
    assert w["shep[bot]"]["total"] == 2
    data = _factory_data()
    for d in data["scorecard"]["days"]:
        data["scorecard"]["days"][d]["writes"] = w
    svg = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo"))
    assert "GitHub writes — busiest hour per account" in svg
    assert "me: busiest hour 8 writes, busiest minute 2 (limit ~80), 8 that day" in svg
    assert "the same on every plan" in svg


def test_a_day_with_a_handful_of_runs_neither_draws_nor_scales_the_failed_rate():
    """Owner 2026-12-05: Nov 28 read 100% failed from ONE judged run and stretched the Efficiency axis to 100%."""
    data = _factory_data()
    rows = data["days"]
    small = sorted(rows)[-3]
    for d in rows:  # every day 2% failed on 500 judged runs, except one stopped day with 1 run that failed
        rows[d]["runs"].update(success=490, failure=10)
        (rows[d].get("detail") or {}).pop("bot_outcomes", None)
    rows[small]["runs"].update(success=0, failure=1)
    svg = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo"))
    ET.fromstring(svg)
    assert "▲ 100% · 1 run<" in svg and "only 1 CI run passed or failed (under 20): not drawn as a rate" in svg
    eff = svg.split("· Efficiency —", 1)[1].split("· GitHub", 1)[0]
    assert ">100%<" not in eff  # the axis follows the real days, not the one-run day


def _quality_day(sizes, causes, merged, first_pass):
    return {"quality": {"by_size": {b: {"merged": m, "fixed": f} for b, (m, f) in sizes.items()},
                        "causes": causes, "fix_runs": sum(causes.values())},
            "first_pass": {"merged": merged, "first_pass": first_pass}}


def test_quality_sheet_draws_daily_rolling_fix_rates_by_size_and_causes():
    """Owner 2026-10-26: the PR-size rule as a score that moves every day: the trailing 7 days' fix rate by hand-written
    file count, and what broke; plain lines (no points), fleet-wide."""
    data = _data(3)
    first = date(2026, 9, 30)
    days = {"2026-09-28": _quality_day({}, {}, 0, 0), "2026-09-29": _quality_day({}, {}, 0, 0)}  # before any churn PR
    for k in range(14):  # Sep 30 .. Oct 13: the 5-file bucket always needs a fix in week one, never in week two
        d = first + dashboard.timedelta(days=k)
        sizes = {"1-2": (2, int(k == 13)), "3-4": (1, 0), "5": (1, int(k < 7))}
        if k >= 11:
            sizes["6+"] = (1, 1)  # 3 PRs in the last window: too few to draw
        days[d.isoformat()] = _quality_day(sizes, {"stale": 1, "review": 1}, 4, 3)
    data["factory"] = {"days": days}
    rows = dashboard.quality_days(data)
    assert len(rows) == 14 and rows[0]["day"] == "2026-09-30" and rows[-1]["day"] == "2026-10-13"
    assert rows[0]["by_size"]["5"] == {"merged": 1, "fixed": 1}  # the first window is just its own day
    assert rows[-1]["by_size"]["5"] == {"merged": 7, "fixed": 0} and rows[-1]["causes"]["stale"] == 7
    svg = dashboard.render_quality(data, TODAY, dashboard.Config(repo="owner/repo"))
    ET.fromstring(svg)
    assert "PR quality by size" in svg and "Size lines roll 14 days and causes 7" in svg
    assert "FIX RATE, 5 FILES" in svg and "FIX RATE, 6+ FILES" in svg
    assert "0 of 7 PRs · -100 pts" in svg  # 5 files: 0 of 7 this week, against 7 of 7 the window a week before
    assert "3 of 3 PRs" in svg  # 6+: the old lump (3 PRs, all fixed), nothing the week before to compare with
    assert "1 of 21 PRs" in svg  # 1-4 files
    assert "<polyline" in svg and svg.count("<circle") == 4  # lines; the only dots are the table's (1-2, 3-4, 5, lump)
    assert "5 files, last 14 days: 7 of 14 merged PRs needed a fix" in svg  # hover text per line, on the 14-day window
    assert not re.search(r">6\+ files \d+%", svg)  # under 5 PRs in a window: a gap, no line label
    assert "By size, " in svg and "95% interval" in svg  # the table says how sure each rate is
    assert ">stale 25<" in svg and ">other 25<" in svg  # 7 fix runs per 28 merged PRs; review folds into other
    assert ">Oct 13<" in svg and ">Oct 1<" in svg and ">Sep 30<" not in svg  # every 2nd day, counted from the last
    md = "\n".join(dashboard.quality_md(data, TODAY))
    assert "| fix 5 |" in md and "| fix 6 | fix 7 | fix 8 | fix 9 | fix 10+ | fix 8+ (not split) |" in md and "(partial)" in md
    assert dashboard.render_quality(_data(3), TODAY, dashboard.Config(repo="owner/repo")) is None
    assert dashboard.quality_md(_data(3), TODAY) == []


def _split_data():
    """Twenty days where 5, 6 and 7 file PRs are recorded apart; the first days carry the old 6+ lump, day 13 an old 8+
    lump, and from day 17 on 8, 9 and 10+ are recorded apart (one 10+ PR on day 19)."""
    data = _data(3)
    days = {}
    for k in range(20):
        d = (date(2026, 11, 1) + dashboard.timedelta(days=k)).isoformat()
        if k < 6:  # recorded before the split: one lump
            sizes = {"1-2": (4, 1), "5": (2, 1), "6+": (3, 2)}
        else:
            sizes = {"1-2": (4, 1), "5": (2, 0), "6": (2, int(k % 2 == 0)), "7": (1, 1)}
            if k == 13:
                sizes["8+"] = (2, 1)
            if k == 19:
                sizes["10+"] = (1, 1)
        days[d] = _quality_day(sizes, {"stale": 1}, 8, 6)
    data["factory"] = {"days": days}
    return data


def test_quality_draws_one_6plus_line_and_gives_every_size_a_row_over_two_weeks():
    """Owner 2026-12-05: one 6+ line carries 6 and up, the old lumps included, with no break at a split. Owner 2026-12-09:
    the table gives every size its own row (1-2, 3-4, 5, 6, 7, 8, 9, 10+) over the last 14 days only."""
    data = _split_data()
    svg = dashboard.render_quality(data, TODAY, dashboard.Config(repo="owner/repo"))
    ET.fromstring(svg)
    assert re.search(r">5 files \d+%", svg)
    assert re.search(r">6\+ files \d+%<tspan class=\"nlbl\"> n=\d+", svg)  # the one 6+ line, with the PRs behind it
    for b in ("6", "7", "8", "9", r"10\+"):
        assert not re.search(rf">{b} files \d+%", svg)  # no thin line of its own ...
    assert ">10+ files<" in svg and "10+ files: 1 of 1 needed a fix = 100% (95% interval 21-100%)" in svg  # ... a row, wide
    assert ">6 files<" in svg and ">7 files<" in svg and "\u2003" not in svg  # own rows, not indented under a 6+ total
    assert ">8+ (not split)<" in svg and "8+ (not split): 1 of 2 needed a fix" in svg  # an old 8+ lump inside the window
    assert "6+ (not split)" not in svg and "6+ files (all)" not in svg  # the 6+ lump days are older than 14 days
    assert ">8 files<" not in svg and ">9 files<" not in svg  # sizes with no PRs in the window get no row
    assert "By size, Nov 7 – Nov 20" in svg  # the last two weeks only
    six_line = re.search(r'<polyline class="line qs4" points="([^"]+)"', svg)
    assert six_line and len(six_line.group(1).split()) == 19  # unbroken from day 2 (day 1 has 3 PRs) across lump and split days
    assert "FIX RATE, 6+ FILES" in svg
    tot = dashboard.quality_total(data)
    assert tot["first"] == "2026-11-07" and tot["last"] == "2026-11-20"
    assert tot["by_size"]["10+"] == {"merged": 1, "fixed": 1} and tot["by_size"]["8+"] == {"merged": 2, "fixed": 1}
    assert tot["by_size"]["6+"] == {"merged": 0, "fixed": 0} and tot["by_size"]["7"] == {"merged": 14, "fixed": 14}
    assert tot["by_size"]["6"] == {"merged": 28, "fixed": 7}
    md = "\n".join(dashboard.quality_md(data, TODAY))
    assert "| fix 6+ (not split) |" in md and "| fix 10+ |" in md


def test_quality_backfill_splits_a_hosts_lump_only_while_the_host_still_has_it():
    lump = {"1-2": {"merged": 2, "fixed": 0}, "6+": {"merged": 2, "fixed": 1}}
    split = {"1-2": {"merged": 2, "fixed": 0}, "6": {"merged": 1, "fixed": 1}, "8+": {"merged": 1, "fixed": 0}}
    factory = {"hosts": {"a": {"2026-11-01": {"quality": {"by_size": lump}}, "2026-11-02": {"quality": {"by_size": split}}},
                         "b": {"2026-11-01": {"quality": {"by_size": {"6": {"merged": 3, "fixed": 0}}}}}},
               "days": {"2026-11-01": {"quality": {"by_size": {"1-2": {"merged": 2, "fixed": 0}, "6+": {"merged": 2, "fixed": 1},
                                                               "6": {"merged": 3, "fixed": 0}}}},
                        "2026-11-02": {"quality": {"by_size": split}}}}
    fix = {"hosts": {"a": {"2026-11-01": {"expect": lump, "by_size": split},
                           "2026-11-02": {"expect": lump, "by_size": split}}}}  # 11-02 was re-recorded: not again
    assert dashboard.apply_quality_backfill(factory, fix) == 1
    got = factory["days"]["2026-11-01"]["quality"]["by_size"]
    assert got["6+"] == {"merged": 0, "fixed": 0} and got["6"] == {"merged": 4, "fixed": 1} and got["8+"] == {"merged": 1, "fixed": 0}
    assert factory["days"]["2026-11-02"]["quality"]["by_size"] == split
    assert dashboard.apply_quality_backfill({"days": {}}, fix) == 0  # no hosts: nothing to check against, nothing applied


def test_an_unknown_size_bucket_is_kept_not_dropped():
    acc = dashboard._quality_zero()
    dashboard._quality_add(acc, {"quality": {"by_size": {"9-12": {"merged": 2, "fixed": 1}}}})
    assert acc["by_size"]["9-12"] == {"merged": 2, "fixed": 1}


def test_wilson_interval_is_wide_for_a_handful_and_tight_for_many():
    lo, hi = dashboard._wilson(1, 1)
    assert lo < 25 and hi == 100.0  # one PR that needed a fix says almost nothing
    lo, hi = dashboard._wilson(500, 1000)
    assert 46 < lo < 48 and 52 < hi < 54


# ---------------------------------------------------------------- merged PRs across the owner's repositories (2026-11-13)

def _pr(repo, branch="x"):
    return {"number": 1, "headRefName": branch, "bodyText": "", "author": {"login": "a", "__typename": "User"},
            "repository": {"nameWithOwner": repo}}


def test_merged_prs_are_counted_across_the_owners_repositories_by_default(monkeypatch):
    asked = []

    def fake(query, **v):
        asked.append(v["q"])
        return {"search": {"pageInfo": {"hasNextPage": False}, "nodes": [_pr("owner/repo"), _pr("owner/repo"), _pr("owner/tools")]}}
    monkeypatch.setattr(dashboard, "gh_graphql", fake)
    got = dashboard.merged_counts("owner/repo", "2026-11-12", dashboard.Config(repo="owner/repo"))
    assert asked == ["user:owner is:pr is:merged merged:2026-11-12"]
    assert got["merged"] == 3 and got["merged_scope"] == "org"
    assert got["merged_by_repo"] == {"owner/repo": 2, "owner/tools": 1}
    one = dashboard.merged_counts("owner/repo", "2026-11-12", dashboard.Config(repo="owner/repo", merged_scope="repo"))
    assert asked[-1] == "repo:owner/repo is:pr is:merged merged:2026-11-12"
    assert one["merged_scope"] == "repo" and "merged_by_repo" not in one


def test_days_counted_for_one_repository_are_drawn_grey_until_recounted():
    cfg = dashboard.Config(repo="owner/repo")
    data = _detailed()
    days = sorted(data["days"])
    for d in days[-3:]:
        data["days"][d] |= {"merged_scope": "org", "merged_by_repo": {"owner/repo": 2, "owner/tools": 1}}
    svg = dashboard.render(data, 30, TODAY, cfg)
    ET.fromstring(svg)
    assert svg.count('<g class="stale">') == len([d for d in days if d not in days[-3:]])
    assert "not yet recounted" in svg and "repo 2, tools 1" in svg
    for d in days:
        data["days"][d]["merged_scope"] = "org"
    done = dashboard.render(data, 30, TODAY, cfg)
    assert '<g class="stale">' not in done and "not yet recounted" not in done
    # a report that counts one repository has nothing to recount
    assert '<g class="stale">' not in dashboard.render(_detailed(), 30, TODAY, dashboard.Config(repo="owner/repo", merged_scope="repo"))


def test_collect_recounts_older_days_across_the_owner_newest_first_and_capped(monkeypatch):
    data = _data(30)
    for d in data["days"].values():
        d["merged_by_class"] = {"other": 1}
    recounted = []

    def counts(repo, day, cfg):
        recounted.append(day)
        return {"merged": 5, "merged_by_class": {"other": 5}, "merged_scope": "org", "merged_by_repo": {"owner/repo": 5}}

    monkeypatch.setattr(dashboard, "MERGED_BACKFILL", 4)
    monkeypatch.setattr(dashboard, "fetch_day", lambda repo, day, cfg: _day(1, 1, 0, 0) | {"merged_scope": "org", "merged_by_class": {"other": 1}})
    monkeypatch.setattr(dashboard, "merged_counts", counts)
    monkeypatch.setattr(dashboard, "bot_workflow_ids", lambda repo, cfg: {})
    monkeypatch.setattr(dashboard, "RunOrigin", lambda repo, cfg: None)
    monkeypatch.setattr(dashboard, "fetch_detail", lambda *a: {"sampled_runs": 0, "runner_min_est": None})
    monkeypatch.setattr(dashboard, "collect_scorecard", lambda cfg, data, today, days: {})
    monkeypatch.setattr(dashboard, "gh_count", lambda path: 0)
    out = dashboard.collect(dashboard.Config(repo="owner/repo"), 30, data, TODAY)
    assert len(recounted) == 4 and recounted == sorted(recounted, reverse=True)  # newest of the old days first
    assert all(out["days"][d]["merged"] == 5 and out["days"][d]["merged_scope"] == "org" for d in recounted)
    waiting = [d for d, r in out["days"].items() if r.get("merged_scope", "repo") != "org"]
    assert waiting and max(waiting) < min(recounted)  # the rest wait for the next runs (and are drawn grey)


# --- partial days, pinned window, label collisions (2026-11-18) ----------------------------------------------------


def _titles(svg: str) -> list[str]:
    return [t.text or "" for t in ET.fromstring(svg).iter("{http://www.w3.org/2000/svg}title")]


def test_ratio_charts_never_draw_the_day_in_progress():
    """1 h into a UTC day, '% of runs failed' or '% minutes saved' rests on a handful of events and swings to 0 or 35%."""
    data = _detailed()
    for d in data["days"].values():
        d["detail"]["cancel_savings"] = {"saved_min_est": 30, "wall_min": 70, "cancelled": 3, "unpriced": 0}
    svg = dashboard.render(data, 30, TODAY, CFG)
    today = f"{dashboard._fmt_day(TODAY.isoformat())}:"
    yesterday = f"{dashboard._fmt_day((TODAY - timedelta(days=1)).isoformat())}:"
    ratio = ("% of runs failed", "of run minutes saved", "job queue wait", "minutes · ", "runner hours / merged PR")
    assert [t for t in _titles(svg) if t.startswith(today) and any(k in t for k in ratio)] == []  # today: no ratio mark
    assert any(t.startswith(yesterday) and "% of runs failed" in t for t in _titles(svg))  # yesterday keeps its
    assert any(t.startswith(f"{dashboard._fmt_day(TODAY.isoformat())} ·") and "merged PRs" in t for t in _titles(svg))


def test_first_pass_change_failure_and_cost_ratios_skip_today_too():
    cfg = dashboard.Config(repo="owner/repo", bot_prefixes=["churn/"], bot_start="2026-10-05", bot_name="promoter-bot",
                           red_main_label="ci-red-main")
    svg = dashboard.render(_factory_data(), 10, TODAY, cfg)
    today = f"{dashboard._fmt_day(TODAY.isoformat())}:"
    keys = ("first pass", "per merged PR", "times main went red", "per issue")
    assert [t for t in _titles(svg) if t.startswith(today) and any(k in t for k in keys)] == []
    assert any("first pass" in t for t in _titles(svg))  # earlier days still drawn


def test_the_left_edge_is_pinned_to_the_bot_start_and_never_slides():
    cfg = dashboard.Config(repo="o/r", bot_start="2026-01-01")
    d1 = dashboard.shown_days({}, cfg, 30, TODAY)
    d2 = dashboard.shown_days({}, cfg, 30, TODAY + timedelta(days=30))
    assert d1 > 90  # the old 90-day cap would have cut the pre-bot baseline off
    assert (TODAY - timedelta(days=d1 - 1)) == (TODAY + timedelta(days=30) - timedelta(days=d2 - 1))  # same left edge


def test_the_limit_label_moves_to_the_empty_side_when_a_day_reaches_the_limit():
    data = _factory_data()
    last = sorted(data["days"])[-1]
    data["factory"]["days"][last]["api"] = {"peak_hour": 5000, "readings_at_zero": 3}
    svg = dashboard.render(data, 10, TODAY, CFG)
    assert re.search(r'text-anchor="start">limit 5,000/h<', svg) and 'text-anchor="end">limit 5,000/h<' not in svg
    data["factory"]["days"][last]["api"] = {"peak_hour": 800, "readings_at_zero": 0}
    svg = dashboard.render(data, 10, TODAY, CFG)
    assert 'text-anchor="end">limit 5,000/h<' in svg  # nothing near the limit: the usual right-hand label


def test_a_runner_upgrade_draws_a_dotted_line_and_steps_the_limits():
    data = _data(10)
    for d in data["days"].values():
        d["detail"] = {"bot_runs": 0, "ci_changes": [], "wait_median": 1.0, "wait_p90": 3.0, "runner_min_est": 100 * 60}
    day = (TODAY - timedelta(days=4)).isoformat()
    cfg = dashboard.Config(repo="owner/repo", runner_pool=20, pool_changes=dashboard._pool_changes(f"{day}: 40"))
    assert dashboard.pool_on(cfg, (TODAY - timedelta(days=5)).isoformat()) == 20 and dashboard.pool_on(cfg, day) == 40
    svg = dashboard.render(data, 10, TODAY, cfg)
    ET.fromstring(svg)
    assert 'class="upg"' in svg and "20 → 40 runners" in svg  # the dotted line, labelled at the top
    assert "runner max 960 h/day (40 runners)" in svg and '<polyline class="avg"' in svg  # the new limit, as a step line
    plain = dashboard.render(data, 10, TODAY, dashboard.Config(repo="owner/repo", runner_pool=20))
    assert 'class="upg"' not in plain


# ---- stuck PRs by cause (stuck.svg): the 2026-11-21..23 pile-up, replayed -----------------------------------------------
NOW = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)


def _stuck_pr(n: int, age_h: float = 30, gate: str = "", state: str = "BLOCKED", draft: bool = False, branch: str = "churn/x",
        labels: tuple = (), failed: tuple = ()) -> dict:
    return {"number": n, "draft": draft, "state": state, "age_h": age_h, "branch": branch, "labels": list(labels),
            "gate": gate, "failed": list(failed)}


def test_a_young_green_or_running_pr_is_not_stuck():
    assert dashboard.stuck_reasons(_stuck_pr(1, age_h=2, gate="failing: rosetta-audit")) == []  # still in flight
    assert dashboard.stuck_reasons(_stuck_pr(2, state="CLEAN")) == []
    assert dashboard.stuck_reasons(_stuck_pr(3, gate="waiting on: det, full-suite")) == []  # checks running


def test_ci_gate_text_names_the_reasons_and_a_conflict_is_one_too():
    assert dashboard.stuck_reasons(_stuck_pr(1, gate="failing: merge conflict, rosetta-audit", state="DIRTY")) == [
        "merge conflict", "rosetta-audit"]
    assert dashboard.stuck_reasons(_stuck_pr(2, gate="failing: rosetta-audit", state="DIRTY")) == ["rosetta-audit", "merge conflict"]
    assert dashboard.stuck_reasons(_stuck_pr(3, draft=True)) == ["draft (CI skipped)"]
    assert dashboard.stuck_reasons(_stuck_pr(4, branch="dependabot/pip/x")) == ["dependency bump"]
    assert dashboard.stuck_reasons(_stuck_pr(5, labels=("shepherd:needs-fix",))) == ["shepherd needs-fix"]
    assert dashboard.stuck_reasons(_stuck_pr(6, failed=("det", "mypy"))) == ["det", "mypy"]  # no gate text: the failed check runs


def test_thirteen_prs_red_for_one_check_read_as_one_shared_cause():
    prs = [_stuck_pr(9000 + i, age_h=40 + i, gate="failing: rosetta-audit") for i in range(13)]
    prs += [_stuck_pr(9100, gate="failing: det"), _stuck_pr(9101, age_h=1, gate="failing: det"), _stuck_pr(9102, state="CLEAN")]
    s = dashboard.stuck_summary(prs)
    assert (s["open"], s["stuck"]) == (16, 14)  # the young det PR and the clean one are not stuck
    top = s["causes"][0]
    assert (top["cause"], top["count"], top["shared"]) == ("rosetta-audit", 13, True)
    assert top["oldest_h"] == 52 and len(top["prs"]) == 10  # the PR list is capped
    det = next(c for c in s["causes"] if c["cause"] == "det")
    assert det["count"] == 1 and not det["shared"]


def test_stuck_svg_flags_the_shared_cause_and_is_valid(monkeypatch):
    prs = [_stuck_pr(9000 + i, age_h=50, gate="failing: merge conflict, rosetta-audit", state="DIRTY") for i in range(9)]
    st = {"at": "2026-11-23T12:00Z", **dashboard.stuck_summary(prs), "red_main": {"count": 1, "oldest_h": 60.0, "titles": ["x"]}}
    cfg = dashboard.Config(repo="owner/repo")
    svg = dashboard.render_stuck({"stuck": st}, cfg)
    root = ET.fromstring(svg)
    assert root.tag.endswith("svg") and "9 share one cause" in svg and "stk-shared" in svg
    assert "2.5 days" in svg and "oldest 2.5 days" in svg
    assert dashboard.render_stuck({}, cfg) is None
    md = dashboard.stuck_md({"stuck": st})
    assert "| rosetta-audit | 9 (" in md and "one cause, several PRs" in md and "Main is red" in md


def test_collect_stuck_pages_and_reads_the_gate_status(monkeypatch):
    node = {"number": 7, "title": "t", "isDraft": False, "createdAt": "2026-11-21T00:00:00Z", "mergeStateStatus": "BLOCKED",
            "headRefName": "churn/7", "labels": {"nodes": [{"name": "shepherd:merge"}]},
            "commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": [
                {"__typename": "StatusContext", "context": "ci-gate", "state": "FAILURE", "description": "failing: rosetta-audit"},
                {"__typename": "CheckRun", "name": "det", "conclusion": "SUCCESS"}]}}}}]}}
    pages = [{"search": {"pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": [node]}},
             {"search": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [{**node, "number": 8}, {}]}}]
    seen = []
    monkeypatch.setattr(dashboard, "gh_graphql", lambda query, **v: seen.append(v) or pages[len(seen) - 1])
    monkeypatch.setattr(dashboard, "gh_json", lambda path: [{"created_at": "2026-11-21T00:00:00Z", "title": "main is red: x"},
                                                           {"created_at": "2026-11-22T00:00:00Z", "title": "pr", "pull_request": {}}])
    st = dashboard.collect_stuck(dashboard.Config(repo="owner/repo", red_main_label="ci-red-main"), NOW)
    assert "after" not in seen[0] and seen[1]["after"] == "c1"  # first page sends no cursor
    assert (st["open"], st["stuck"]) == (2, 2) and st["causes"][0]["cause"] == "rosetta-audit"
    assert st["red_main"] == {"count": 1, "oldest_h": 60.0, "titles": ["main is red: x"]}  # the PR row is skipped
