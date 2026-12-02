# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

import copy
from datetime import date
from unittest.mock import Mock

import pytest

from bugbot import slack, utils
from bugbot.bzcleaner import BzCleaner
from bugbot.people import People
from bugbot.rules.deadline_reminder import (
    COMMENT_MARKERS,
    DeadlineReminder,
    DeadlineTags,
    Stage,
    TagError,
    add_components_to_query,
    component_matches,
    parse_deadline_tags,
)

BOT = "release-mgmt-account-bot@mozilla.tld"
TODAY = date(2027, 3, 1)

DEV = "dev@mozilla.com"
MANAGER = "manager@mozilla.com"
DIRECTOR = "director@mozilla.com"
TRIAGER = "triager@mozilla.com"
REPORTER = "reporter@example.com"


def _person(mail, manager=None, title="Engineer"):
    return {
        "mail": mail,
        "cn": mail.split("@")[0],
        "ismanager": "FALSE",
        "isdirector": "FALSE",
        "title": title,
        "bugzillaEmail": "",
        "bugzillaID": "",
        "dn": f"mail={mail},o=com,dc=mozilla",
        "found_on_bugzilla": True,
        "im": [],
        "manager": (
            {"cn": "", "dn": f"mail={manager},o=com,dc=mozilla"} if manager else None
        ),
    }


PEOPLE = [
    _person(DEV, MANAGER),
    _person(TRIAGER, MANAGER),
    _person(MANAGER, DIRECTOR, title="Engineering Manager"),
    _person(DIRECTOR, title="Director, Release Engineering"),
]

CONFIG = {
    "lead_days": 30,
    "due_soon_days": 7,
    "renag_days": 7,
    "receivers": ["releng@example.com"],
    "teams": [
        {
            "name": "Release Engineering",
            "components": ["Release Engineering"],
            "emails": ["releng@example.com"],
        },
        {
            "name": "Other",
            "components": ["Cloud Services::Operations"],
            "emails": ["other@example.com"],
            "slack_channel": "C0OTHER",
        },
        {
            "name": "Slack only",
            "components": ["Cloud Services::Secrets"],
            "slack_channel": "C0SECRETS",
        },
    ],
    "escalation": {
        "normal": {"[0;+∞[": {"supervisor": "n+1", "days": ["Mon"]}},
        "high": {
            "[0;7[": {"supervisor": "n+1", "days": ["Mon"]},
            "[7;14[": {"supervisor": "n+2", "days": ["Mon"]},
            "[14;+∞[": {"supervisor": "director", "days": ["Mon"]},
        },
        "default": {"[0;+∞[": {"supervisor": "n+1", "days": ["Mon"]}},
    },
}


@pytest.fixture
def rule(monkeypatch):
    real_get_config = utils.get_config

    def get_config(name, entry, default=None):
        if name == "deadline_reminder" and entry in CONFIG:
            return CONFIG[entry]
        return real_get_config(name, entry, default)

    monkeypatch.setattr(utils, "get_config", get_config)
    monkeypatch.setattr(People, "_instance", People(copy.deepcopy(PEOPLE)))
    rule = DeadlineReminder()
    rule.today = TODAY
    return rule


def _is_date(value):
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _bug(due="2027-03-05", assigned_to=DEV, **overrides):
    """A tracking bug with `due` as its deadline.

    A value Bugzilla would not take as a deadline goes in the whiteboard instead.
    """
    whiteboard = "[deadline-nag]"
    deadline = None
    if due is not None:
        if _is_date(due):
            deadline = due
        else:
            whiteboard += f" [deadline:{due}]"
    return {
        "id": 123,
        "summary": "Rotate the autograph signing token",
        "groups": [],
        "product": "Release Engineering",
        "component": "General",
        "whiteboard": whiteboard,
        "deadline": deadline,
        "assigned_to": assigned_to,
        "assigned_to_detail": {
            "nick": assigned_to.split("@")[0],
            "real_name": assigned_to.split("@")[0].title(),
            "email": assigned_to,
        },
        "triage_owner": TRIAGER,
        "triage_owner_detail": {"nick": "triager"},
        "creator": REPORTER,
        "creator_detail": {"nick": "reporter"},
        "flags": [],
        "comments": [],
        **overrides,
    }


def _bot_comment(stage, when):
    return {
        "creator": BOT,
        "creation_time": f"{when}T12:00:00Z",
        "raw_text": COMMENT_MARKERS[stage] + "\nmore text",
    }


def _bot_ni(requestee):
    return {
        "name": "needinfo",
        "status": "?",
        "setter": BOT,
        "requestee": requestee,
        "modification_date": "2026-01-01T12:00:00Z",
    }


def _handle(rule, bug):
    """Handle a bug, returning the result and its row in the per-run digest."""
    data = {}
    result = rule.handle_bug(bug, data)
    return result, data.get(str(bug["id"]))


def _weekly_stage(rule, bugid="123"):
    row = rule.weekly.get(bugid)
    return row and row["stage"]


@pytest.mark.parametrize(
    "whiteboard, deadline, expected",
    [
        (
            "[deadline-nag]",
            "2027-03-01",
            DeadlineTags(date(2027, 3, 1), None, None, True),
        ),
        (
            "[deadline-nag][deadline-lead:45d][deadline-period:365d]",
            "2027-03-01",
            DeadlineTags(date(2027, 3, 1), 45, 365, True),
        ),
        (
            "[deadline-nag] [deadline:2027-03-01]",
            None,
            DeadlineTags(date(2027, 3, 1), None, None, False),
        ),
        (
            "[deadline-nag][deadline: 2027-03-01 ][deadline-lead:45d]",
            None,
            DeadlineTags(date(2027, 3, 1), 45, None, False),
        ),
        # Both set, and they agree.
        (
            "[deadline-nag] [deadline:2027-03-01]",
            "2027-03-01",
            DeadlineTags(date(2027, 3, 1), None, None, True),
        ),
    ],
)
def test_parse_tags(whiteboard, deadline, expected):
    assert parse_deadline_tags(whiteboard, deadline) == expected


@pytest.mark.parametrize(
    "whiteboard, deadline",
    [
        ("[deadline-nag]", None),
        ("[deadline-nag] [deadline:2027-02-30]", None),
        ("[deadline-nag] [deadline:March 1st]", None),
        (
            "[deadline-nag] [deadline:2027-03-01] [deadline:2028-03-01]",
            None,
        ),
        ("[deadline-nag] [deadline-lead:6w]", "2027-03-01"),
        ("[deadline-nag] [deadline-period:0d]", "2027-03-01"),
        ("[deadline-nag] [deadline:2027-03-02]", "2027-03-01"),
        ("[deadline-nag] [deadline:soon]", "2027-03-01"),
    ],
)
def test_parse_invalid_tags(whiteboard, deadline):
    with pytest.raises(TagError):
        parse_deadline_tags(whiteboard, deadline)


def test_query_is_restricted_to_configured_components(rule):
    params = rule.get_bz_params("2027-03-01")

    assert params["resolution"] == "---"
    assert params["v1"] == "[deadline-nag]"
    assert rule.has_default_products() is False
    values = [v for k, v in params.items() if k.startswith("v")]
    assert values == [
        "[deadline-nag]",
        "Release Engineering",
        "Cloud Services",
        "Operations",
        "Cloud Services",
        "Secrets",
    ]


def test_add_components_to_query():
    params = {"f1": "status_whiteboard", "o1": "substring", "v1": "[deadline-nag]"}
    add_components_to_query(params, ["Firefox", "Core::DOM"])

    assert params == {
        "f1": "status_whiteboard",
        "o1": "substring",
        "v1": "[deadline-nag]",
        "j2": "OR",
        "f2": "OP",
        "j3": "AND",
        "f3": "OP",
        "f4": "product",
        "o4": "equals",
        "v4": "Firefox",
        "f5": "CP",
        "j6": "AND",
        "f6": "OP",
        "f7": "product",
        "o7": "equals",
        "v7": "Core",
        "f8": "component",
        "o8": "equals",
        "v8": "DOM",
        "f9": "CP",
        "f10": "CP",
    }


def test_component_matches():
    assert component_matches("Firefox", "Firefox", "General")
    assert component_matches("Core::DOM", "Core", "DOM")
    assert not component_matches("Core::DOM", "Core", "Networking")
    assert not component_matches("Core", "Firefox", "General")


def test_outside_lead_time_is_ignored(rule):
    result, row = _handle(
        rule, _bug(due="2027-04-01", assigned_to="nobody@mozilla.org")
    )

    assert result is None
    assert row is None
    assert rule.auto_needinfo == {}


def test_lead_time_can_be_overridden(rule):
    bug = _bug(due="2027-04-01", assigned_to="nobody@mozilla.org")
    bug["whiteboard"] += " [deadline-lead:45d]"

    _handle(rule, bug)

    assert _weekly_stage(rule) == Stage.UNASSIGNED
    assert list(rule.auto_needinfo) == [TRIAGER]


def test_unassigned_needinfos_triage_owner(rule):
    bug = _bug(due="2027-03-20", assigned_to="nobody@mozilla.org")

    result, row = _handle(rule, bug)

    # Not urgent: left out of the per-run digest.
    assert result is None
    assert row is None
    weekly = rule.weekly["123"]
    assert weekly == {
        "id": "123",
        "summary": "Rotate the autograph signing token",
        "product": "Release Engineering",
        "component": "General",
        "assignee": "nobody",
        "due": "2027-03-20",
        "when": "in 19 days",
        "stage": Stage.UNASSIGNED,
        "action": f"Needinfo {TRIAGER}",
    }
    assert rule.auto_needinfo == {TRIAGER: {"nickname": "triager", "bugids": ["123"]}}
    # Emailed daily, without the manager in Cc yet.
    assert rule.data == {TRIAGER: {TRIAGER: [weekly]}}


def test_assigned_in_lead_time_is_only_in_weekly_digest(rule):
    result, row = _handle(rule, _bug(due="2027-03-20"))

    assert result is None
    assert row is None
    assert _weekly_stage(rule) == Stage.UPCOMING
    assert rule.weekly["123"]["action"] == ""
    assert rule.auto_needinfo == {}
    # No email until it is due soon.
    assert rule.data == {}


def test_later_bugs_go_to_weekly_lookahead(rule):
    _handle(rule, _bug(due="2027-05-01"))
    _handle(rule, _bug(id=124, due="2027-12-01"))

    assert _weekly_stage(rule, "123") == Stage.LATER
    assert "124" not in rule.weekly
    assert [row["id"] for _, row in rule.later] == ["124"]
    assert rule.data == {}
    assert rule.auto_needinfo == {}


def test_unassigned_falls_back_to_reporter(rule):
    bug = _bug(
        due="2027-03-20",
        assigned_to="nobody@mozilla.org",
        triage_owner="",
    )

    _handle(rule, bug)

    assert list(rule.auto_needinfo) == [REPORTER]


def test_no_stacked_needinfo(rule):
    bug = _bug(
        due="2027-03-20",
        assigned_to="nobody@mozilla.org",
        flags=[_bot_ni(TRIAGER)],
    )

    result, row = _handle(rule, bug)

    # Nothing was done and it isn't urgent: not worth an email row.
    assert result is None
    assert rule.auto_needinfo == {}


@pytest.mark.parametrize(
    "last_comment, renag",
    [("2027-02-25", False), ("2027-02-22", True)],
)
def test_needinfo_is_repeated_weekly(rule, last_comment, renag):
    bug = _bug(
        due="2027-03-20",
        assigned_to="nobody@mozilla.org",
        comments=[_bot_comment(Stage.UNASSIGNED, last_comment)],
    )

    _handle(rule, bug)

    assert bool(rule.auto_needinfo) is renag


def test_stage_change_needinfos_right_away(rule):
    bug = _bug(
        due="2027-03-05",
        comments=[_bot_comment(Stage.UNASSIGNED, "2027-02-28")],
    )

    _, row = _handle(rule, bug)

    assert row["stage"] == Stage.DUE_SOON
    assert list(rule.auto_needinfo) == [DEV]


def test_assigned_and_not_due_soon_is_left_alone(rule):
    result, _ = _handle(rule, _bug(due="2027-03-20"))

    assert result is None
    assert rule.auto_needinfo == {}


def test_due_soon_needinfos_and_emails_assignee_and_manager(rule):
    bug = _bug(due="2027-03-05")

    result, row = _handle(rule, bug)

    assert result is bug
    assert row["stage"] == Stage.DUE_SOON
    assert row["when"] == "in 4 days"
    assert list(rule.auto_needinfo) == [DEV]
    assert rule.data == {MANAGER: {DEV: [row]}}


def test_due_soon_still_emails_when_needinfo_pending(rule):
    bug = _bug(due="2027-03-05", flags=[_bot_ni(DEV)])

    result, row = _handle(rule, bug)

    assert result is bug
    assert row["action"] == f"Needinfo to {DEV} still pending"
    assert rule.auto_needinfo == {}
    assert rule.data == {MANAGER: {DEV: [row]}}


def test_unassigned_due_soon_emails_triage_owner(rule):
    bug = _bug(due="2027-03-05", assigned_to="nobody@mozilla.org")

    _, row = _handle(rule, bug)

    assert row["stage"] == Stage.UNASSIGNED
    assert rule.data == {MANAGER: {TRIAGER: [row]}}


@pytest.mark.parametrize(
    "due, supervisor",
    [
        ("2027-02-28", MANAGER),
        ("2027-02-20", DIRECTOR),  # n+2
        ("2027-02-01", DIRECTOR),
    ],
)
def test_overdue_escalates(rule, due, supervisor):
    bug = _bug(due=due, comments=[_bot_comment(Stage.OVERDUE, "2027-02-28")])

    result, row = _handle(rule, bug)

    assert result is bug
    assert row["stage"] == Stage.OVERDUE
    assert row["when"].endswith("ago")
    # Needinfoed recently, but the email goes out on every run.
    assert rule.auto_needinfo == {}
    assert rule.data == {supervisor: {DEV: [row]}}


def test_deadline_day_is_due_soon(rule):
    _, row = _handle(rule, _bug(due="2027-03-01"))

    assert row["stage"] == Stage.DUE_SOON
    assert row["when"] == "today"


def test_invalid_tags_needinfo_reporter(rule):
    bug = _bug(due="2027-13-01")

    result, row = _handle(rule, bug)

    assert result is bug
    assert row["stage"] == Stage.INVALID
    assert "not a date" in row["when"]
    assert list(rule.auto_needinfo) == [REPORTER]
    assert rule.data == {}


def test_missing_deadline_is_reported(rule):
    _, row = _handle(rule, _bug(due=None))

    assert row["stage"] == Stage.INVALID
    assert "neither the deadline field nor" in row["when"]


def test_disagreeing_dates_are_reported(rule):
    bug = _bug(due="2027-03-05")
    bug["whiteboard"] += " [deadline:2027-03-06]"

    _, row = _handle(rule, bug)

    assert row["stage"] == Stage.INVALID
    assert "disagree" in row["when"]


def test_whiteboard_date_is_used_without_deadline(rule):
    bug = _bug(due=None)
    bug["whiteboard"] += " [deadline:2027-03-05]"

    _, row = _handle(rule, bug)

    assert row["stage"] == Stage.DUE_SOON
    assert row["due"] == "2027-03-05"


def test_unreadable_deadline_is_an_error(rule, monkeypatch, caplog):
    # What BMO returns to an account outside the timetrackers group.
    without_access = _bug(id=123, due="2027-03-05")
    del without_access["deadline"]
    with_tag = _bug(id=124, due=None)
    del with_tag["deadline"]
    with_tag["whiteboard"] += " [deadline:2027-03-05]"

    def fake_get_bugs(self, date="today", bug_ids=[], chunk_size=None):
        data = {}
        for bug in (without_access, with_tag):
            self.handle_bug(bug, data)
        return data

    monkeypatch.setattr(BzCleaner, "get_bugs", fake_get_bugs)

    bugs = rule.get_bugs()

    # Not mistaken for a bug without a date: no needinfo about fixing it.
    assert set(bugs) == {"124"}
    assert list(rule.auto_needinfo) == [DEV]
    assert rule.auto_needinfo[DEV]["bugids"] == ["124"]
    assert "cannot read the deadline of 2 bugs (123, 124)" in caplog.text
    assert "timetrackers" in caplog.text


def test_bot_reporter_is_not_needinfoed(rule):
    bug = _bug(due=None, creator="release-mgmt-account-bot@mozilla.tld")

    _, row = _handle(rule, bug)

    # Falls back to the assignee rather than needinfoing BugBot itself.
    assert list(rule.auto_needinfo) == [DEV]


@pytest.mark.parametrize("stage", list(COMMENT_MARKERS))
def test_needinfo_comment(rule, stage):
    due = {
        Stage.INVALID: "soon",
        Stage.UNASSIGNED: "2027-03-20",
        Stage.DUE_SOON: "2027-03-05",
        Stage.OVERDUE: "2027-02-20",
    }[stage]
    assignee = "nobody@mozilla.org" if stage == Stage.UNASSIGNED else DEV
    _handle(rule, _bug(due=due, assigned_to=assignee))
    assert _weekly_stage(rule) == stage

    changes = rule.set_needinfo()
    body = changes["123"]["comment"]["body"]

    # The marker is how the next run finds this comment.
    assert body.startswith(COMMENT_MARKERS[stage] + "\n")
    assert ":" + changes["123"]["flags"][0]["requestee"].split("@")[0] in body
    if stage == Stage.OVERDUE:
        assert "OVERDUE" in body
        assert "2027-02-20 (9 days ago)" in body


def test_digest_cc_teams_of_listed_bugs(rule):
    data = [
        ("1", "s", "Release Engineering", "General", "", "", "", Stage.OVERDUE, ""),
        ("2", "s", "Cloud Services", "Operations", "", "", "", Stage.OVERDUE, ""),
    ]

    # The receivers are already in To.
    assert rule.get_cc_emails(data) == ["other@example.com"]
    assert rule.get_cc_emails(data[:1]) == []


def test_emails_render(rule):
    data = {}
    for bug in [
        _bug(due="2027-03-05"),
        _bug(id=124, due="2027-02-01"),
        _bug(id=125, due="nope"),
    ]:
        rule.handle_bug(bug, data)
        bugid = str(bug["id"])
        data[bugid].update(
            id=bugid,
            summary=bug["summary"],
            product=bug["product"],
            component=bug["component"],
            assignee="Dev",
        )

    rule.query_url = "https://bugzilla.mozilla.org/buglist.cgi"
    rows = rule.organize(data)
    assert [row[0] for row in rows] == ["125", "124", "123"]

    _, body = rule.get_email("2027-03-01", rows)
    assert "<b>OVERDUE</b>" in body
    assert "Date or tags need fixing" in body

    rule.nag_date = TODAY
    mails = rule.prepare_mails()
    assert {tuple(sorted(m["to"])) for m in mails} == {(DEV,)}
    assert {m["manager"] for m in mails} == {MANAGER, DIRECTOR}


def test_runs_with_slack_only_or_email_only_teams(rule):
    assert rule.has_enough_data() is True


@pytest.mark.parametrize(
    "teams",
    [
        [],
        [{"name": "Nowhere", "components": ["Firefox"]}],
        [
            {
                "name": "Nowhere",
                "components": ["Firefox"],
                "emails": [],
                "slack_channel": "",
            }
        ],
    ],
)
def test_refuses_to_run_unconfigured(rule, teams, caplog):
    rule.teams = teams

    assert rule.has_enough_data() is False
    assert "deadline_reminder" in caplog.text


def _row(bugid, product, component, stage=Stage.OVERDUE, summary="Rotate <it> & go"):
    return (
        bugid,
        summary,
        product,
        component,
        "Dev",
        "2027-02-20",
        "9 days ago",
        stage,
        "Needinfo dev@mozilla.com",
    )


SLACK_ROWS = [
    _row("1", "Release Engineering", "General"),
    _row("2", "Cloud Services", "Operations", Stage.DUE_SOON),
    _row("3", "Cloud Services", "Secrets"),
]


def test_slack_message(rule):
    text = rule.slack_message(SLACK_ROWS[:1])

    assert text == (
        "*Bug with a deadline needs attention*\n"
        "• <https://bugzilla.mozilla.org/show_bug.cgi?id=1|Bug 1> "
        "Rotate &lt;it&gt; &amp; go: *OVERDUE*, due 2027-02-20 (9 days ago), "
        "assignee: Dev. Needinfo dev@mozilla.com"
    )


def test_slack_message_for_invalid_tags(rule):
    row = ("1", "s", "p", "c", "Dev", "", "no date", Stage.INVALID, "")

    assert "Date or tags need fixing, no date," in rule.slack_message([row])


def test_digest_is_posted_per_team(rule, monkeypatch):
    rule.dryrun = False
    post = Mock()
    monkeypatch.setattr(slack, "post_to_slack", post)

    rule.post_to_slack(SLACK_ROWS)

    # Release Engineering has no channel, so it only gets the email.
    posted = {call.args[0]: call.args[1] for call in post.call_args_list}
    assert set(posted) == {"C0OTHER", "C0SECRETS"}
    assert "Bug 2" in posted["C0OTHER"] and "Bug 1" not in posted["C0OTHER"]
    assert "Bug 3" in posted["C0SECRETS"] and "Bug 2" not in posted["C0SECRETS"]


def test_team_without_bugs_gets_no_post(rule, monkeypatch):
    rule.dryrun = False
    post = Mock()
    monkeypatch.setattr(slack, "post_to_slack", post)

    rule.post_to_slack(SLACK_ROWS[:1])

    post.assert_not_called()


def test_slack_failure_is_logged_and_others_still_posted(rule, monkeypatch, caplog):
    rule.dryrun = False
    post = Mock(side_effect=[RuntimeError("channel_not_found"), "ts"])
    monkeypatch.setattr(slack, "post_to_slack", post)

    rule.post_to_slack(SLACK_ROWS)

    assert post.call_count == 2
    assert "cannot post to C0OTHER for Other" in caplog.text


def test_slack_dryrun_does_not_post(rule, monkeypatch, caplog):
    rule.dryrun = True
    post = Mock()
    monkeypatch.setattr(slack, "post_to_slack", post)

    rule.post_to_slack(SLACK_ROWS)

    post.assert_not_called()
    assert "Would post to C0SECRETS" in caplog.text


def _team(name, components, **settings):
    return {
        "name": name,
        "components": components,
        "emails": ["x@example.com"],
        **settings,
    }


def test_most_specific_team_wins(rule):
    product_wide = _team("Cloud", ["Cloud Services"], lead_days=10)
    specific = _team("Ops", ["Cloud Services::Operations"], lead_days=60)
    rule.teams = [specific, product_wide]

    assert rule.team_for("Cloud Services", "Operations") is specific
    assert rule.team_for("Cloud Services", "Other") is product_wide
    assert rule.team_for("Firefox", "General") is None

    rule.teams = [product_wide, specific]
    assert rule.team_for("Cloud Services", "Operations") is specific


def test_team_settings_fall_back_to_rule_defaults(rule):
    rule.teams = [_team("Ops", ["Cloud Services::Operations"], lead_days=60)]

    settings = rule.settings_for(
        {"product": "Cloud Services", "component": "Operations"}
    )
    assert {k: settings[k] for k in ("lead_days", "due_soon_days", "renag_days")} == {
        "lead_days": 60,
        "due_soon_days": 7,
        "renag_days": 7,
    }
    assert settings["escalation"] is rule.escalation

    default = rule.settings_for({"product": "Firefox", "component": "General"})
    assert default["lead_days"] == 30


def _ops_bug(due, **overrides):
    return _bug(due=due, product="Cloud Services", component="Operations", **overrides)


def test_team_lead_time(rule):
    rule.teams = [_team("Ops", ["Cloud Services::Operations"], lead_days=60)]
    unassigned = "nobody@mozilla.org"

    # 45 days out: inside Ops' 60-day lead time, outside the default 30 days.
    _handle(rule, _ops_bug("2027-04-15", assigned_to=unassigned))
    assert _weekly_stage(rule) == Stage.UNASSIGNED

    _handle(rule, _bug(id=124, due="2027-04-15", assigned_to=unassigned))
    assert _weekly_stage(rule, "124") == Stage.LATER


def test_team_lead_tag_still_wins(rule):
    rule.teams = [_team("Ops", ["Cloud Services::Operations"], lead_days=60)]
    bug = _ops_bug("2027-04-15", assigned_to="nobody@mozilla.org")
    bug["whiteboard"] += " [deadline-lead:20d]"

    _handle(rule, bug)

    assert _weekly_stage(rule) == Stage.LATER
    assert rule.auto_needinfo == {}


def test_team_due_soon_days(rule):
    rule.teams = [_team("Ops", ["Cloud Services::Operations"], due_soon_days=14)]

    _, row = _handle(rule, _ops_bug("2027-03-12"))

    assert row["stage"] == Stage.DUE_SOON
    assert rule.data == {MANAGER: {DEV: [row]}}


def test_team_renag_days(rule):
    rule.teams = [_team("Ops", ["Cloud Services::Operations"], renag_days=3)]
    comments = [_bot_comment(Stage.DUE_SOON, "2027-02-25")]

    _handle(rule, _ops_bug("2027-03-05", comments=comments))

    # 4 days since the last needinfo: too soon by default, not for Ops.
    assert list(rule.auto_needinfo) == [DEV]


def test_team_escalation(rule, monkeypatch):
    real_get_config = utils.get_config
    teams = [
        _team(
            "Ops",
            ["Cloud Services::Operations"],
            escalation={
                "high": {"[0;+∞[": {"supervisor": "director", "days": ["Mon"]}},
                "normal": {"[0;+∞[": {"supervisor": "n+1", "days": ["Mon"]}},
                "default": {"[0;+∞[": {"supervisor": "n+1", "days": ["Mon"]}},
            },
        )
    ]

    def get_config(name, entry, default=None):
        if name == "deadline_reminder" and entry == "teams":
            return teams
        return real_get_config(name, entry, default)

    monkeypatch.setattr(utils, "get_config", get_config)
    rule = DeadlineReminder()
    rule.today = TODAY

    # One day overdue: the default escalation would Cc the manager.
    _, row = _handle(rule, _ops_bug("2027-02-28"))

    assert rule.data == {DIRECTOR: {DEV: [row]}}


# TODAY is a Monday, the default weekly digest day.
TUESDAY = date(2027, 3, 2)


def _fill_weekly(rule):
    for bug in [
        _bug(id=1, due="2027-02-20"),  # overdue
        _bug(id=2, due="2027-03-20"),  # in lead time
        _bug(id=3, due="2027-05-01"),  # within the lookahead
        _bug(id=4, due="2027-09-01"),  # beyond the lookahead
        _bug(id=5, due="2028-01-01"),
        _bug(id=6, due="2027-03-20", product="Cloud Services", component="Secrets"),
    ]:
        rule.handle_bug(bug, {})


@pytest.fixture
def posts(monkeypatch):
    post = Mock()
    monkeypatch.setattr(slack, "post_to_slack", post)
    return post


@pytest.fixture
def mails(monkeypatch):
    send = Mock()
    monkeypatch.setattr("bugbot.rules.deadline_reminder.mail.send", send)
    monkeypatch.setattr("bugbot.rules.deadline_reminder.db.Email.add", Mock())
    monkeypatch.setattr(
        utils, "get_login_info", lambda: {"ldap_username": "bot@example.com"}
    )
    return send


def test_weekly_digest_rows(rule):
    _fill_weekly(rule)
    releng = CONFIG["teams"][0]

    rows, next_bug = rule.weekly_digest(releng)

    assert [(row[0], str(row[7])) for row in rows] == [
        ("1", "OVERDUE"),
        ("2", "Coming up"),
        ("3", "Not in lead time yet"),
    ]
    assert next_bug["id"] == "4"


def test_weekly_digest_sent_on_its_day_only(rule, posts, mails):
    rule.dryrun = False
    _fill_weekly(rule)

    rule.today = TUESDAY
    rule.send_weekly_digests()
    posts.assert_not_called()
    mails.assert_not_called()

    rule.today = TODAY
    rule.send_weekly_digests()

    # Release Engineering has emails only, the others Slack only (one also email).
    assert [call.args[2] for call in mails.call_args_list] == [
        "[bugbot] Weekly deadline summary for Release Engineering for 2027-03-01",
        "[bugbot] Weekly deadline summary for Other for 2027-03-01",
    ]
    assert mails.call_args_list[0].args[1] == ["releng@example.com"]
    body = mails.call_args_list[0].args[3]
    assert "show_bug.cgi?id=3" in body and "show_bug.cgi?id=6" not in body
    assert "the next one is" in body and "id=4" in body

    posted = {call.args[0]: call.args[1] for call in posts.call_args_list}
    assert set(posted) == {"C0OTHER", "C0SECRETS"}
    assert "Bug 6" in posted["C0SECRETS"]


def test_weekly_digest_is_sent_when_empty(rule, posts, mails):
    rule.dryrun = False

    rule.send_weekly_digests()

    # A heartbeat: no bugs, but every team still hears from BugBot.
    assert mails.call_count == 2
    assert "no tracking bug is in its lead time" in mails.call_args_list[0].args[3]
    assert "No other open tracking bug." in mails.call_args_list[0].args[3]
    secrets = [c.args[1] for c in posts.call_args_list if c.args[0] == "C0SECRETS"]
    assert "Nothing in its lead time or due within 90 days." in secrets[0]


def test_weekly_digest_warns_about_unreadable_deadlines(rule, posts, mails):
    rule.dryrun = False
    rule.deadline_unreadable = {"7", "8"}

    rule.send_weekly_digests()

    assert "could not read the deadline of 2 bugs" in mails.call_args_list[0].args[3]
    assert "could not read the deadline of 2 bugs" in posts.call_args_list[0].args[1]


def test_team_weekly_settings(rule, posts, mails):
    rule.dryrun = False
    rule.teams = [
        _team(
            "Weekly Tue",
            ["Release Engineering"],
            weekly_digest_day="Tue",
            lookahead_days=200,
        )
    ]
    _fill_weekly(rule)

    rule.today = TUESDAY
    rule.send_weekly_digests()

    body = mails.call_args.args[3]
    # The lookahead is applied when bugs are handled, with the team settings.
    assert "due within 200 days" in body


def test_invalid_weekly_digest_day_refuses_to_run(rule, caplog):
    rule.teams = [_team("Typo", ["Firefox"], weekly_digest_day="Monday")]

    assert rule.has_enough_data() is False
    assert "invalid `weekly_digest_day`" in caplog.text


def test_people_are_emailed_without_a_digest(rule, monkeypatch):
    # An unassigned bug in its lead time only: nothing urgent, so no digest.
    bug = _bug(due="2027-03-20", assigned_to="nobody@mozilla.org")

    def fake_get_bugs(self, date="today", bug_ids=[], chunk_size=None):
        data = {}
        self.handle_bug(bug, data)
        self.query_url = "https://bugzilla.mozilla.org/buglist.cgi"
        return data

    monkeypatch.setattr(BzCleaner, "get_bugs", fake_get_bugs)
    monkeypatch.setattr(rule, "send_weekly_digests", lambda: None)
    monkeypatch.setattr(
        utils, "get_login_info", lambda: {"ldap_username": "bot@example.com"}
    )
    send_mails = Mock()
    monkeypatch.setattr(rule, "send_mails", send_mails)
    rule.dryrun = True
    rule.is_limited = True

    rule.send_email("2027-03-01")

    send_mails.assert_called_once()
    assert rule.data == {TRIAGER: {TRIAGER: [rule.weekly["123"]]}}
