# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from unittest.mock import Mock

import pytest
from requests.exceptions import HTTPError

from bugbot import utils
from bugbot.bzcleaner import BzCleaner
from bugbot.rules.deadline_successor import DeadlineSuccessor

TEAMS = [{"name": "RelEng", "components": ["Release Engineering"], "emails": []}]


@pytest.fixture
def rule(monkeypatch):
    real_get_config = utils.get_config

    def get_config(name, entry, default=None):
        if name == "deadline_reminder" and entry == "teams":
            return TEAMS
        return real_get_config(name, entry, default)

    monkeypatch.setattr(utils, "get_config", get_config)
    rule = DeadlineSuccessor()
    rule.dryrun = False
    rule.test_mode = False
    return rule


def _bug(bugid=123, whiteboard=None, **overrides):
    if whiteboard is None:
        whiteboard = (
            "[deadline-nag] [deadline:2027-03-01] [deadline-period:365d] [other]"
        )
    return {
        "id": bugid,
        "summary": "Rotate the autograph signing token",
        "product": "Release Engineering",
        "component": "General",
        "type": "task",
        "groups": [],
        "cc": ["watcher@example.com"],
        "assigned_to": "dev@mozilla.com",
        "blocks": [],
        "whiteboard": whiteboard,
        "deadline": None,
        **overrides,
    }


def _run(rule, monkeypatch, bugs, existing=frozenset(), create=None):
    """Run get_bugs() with the Bugzilla search replaced by `bugs`."""

    def fake_get_bugs(self, date="today", bug_ids=[], chunk_size=None):
        data = {}
        for bug in bugs:
            if self.handle_bug(bug, data) is not None:
                data[str(bug["id"])].update(id=str(bug["id"]), summary=bug["summary"])
        return data

    monkeypatch.setattr(BzCleaner, "get_bugs", fake_get_bugs)
    monkeypatch.setattr(rule, "get_existing_successors", lambda: set(existing))
    create = create or Mock(return_value={"id": 999})
    monkeypatch.setattr(utils, "create_bug", create)
    return rule.get_bugs(), create


def test_query(rule):
    params = rule.get_bz_params("2027-03-01")

    assert params["resolution"] == "FIXED"
    assert params["v1"] == "[deadline-nag]"
    assert params["v2"] == "[deadline-period:"
    assert params["f3"] == "resolution"
    assert params["o3"] == "changedafter"
    assert "Release Engineering" in params.values()


def test_files_successor(rule, monkeypatch):
    bugs, create = _run(rule, monkeypatch, [_bug()])

    assert bugs["123"]["successor"] == "999"
    assert bugs["123"]["due"] == "2028-02-29"
    new_bug = create.call_args.args[0]
    assert new_bug["whiteboard"] == (
        "[deadline-nag] [deadline:2028-02-29] [deadline-period:365d] [other]"
    )
    assert new_bug["depends_on"] == [123]
    assert new_bug["product"] == "Release Engineering"
    assert new_bug["component"] == "General"
    assert new_bug["cc"] == ["dev@mozilla.com", "watcher@example.com"]
    assert "groups" not in new_bug
    assert "bug 123" in new_bug["description"]


def test_deadline_is_moved_forward(rule, monkeypatch):
    bug = _bug(whiteboard="[deadline-nag] [deadline-period:30d]", deadline="2027-03-01")

    bugs, create = _run(rule, monkeypatch, [bug])

    new_bug = create.call_args.args[0]
    assert new_bug["deadline"] == "2027-03-31"
    assert new_bug["whiteboard"] == "[deadline-nag] [deadline-period:30d]"
    assert bugs["123"]["due"] == "2027-03-31"


def test_whiteboard_date_bug_gets_no_deadline(rule, monkeypatch):
    _, create = _run(rule, monkeypatch, [_bug()])

    assert "deadline" not in create.call_args.args[0]


def test_unreadable_deadline_is_logged(rule, monkeypatch, caplog):
    bug = _bug(whiteboard="[deadline-nag] [deadline-period:30d]")
    del bug["deadline"]

    bugs, create = _run(rule, monkeypatch, [bug])

    assert bugs == {}
    create.assert_not_called()
    assert "timetrackers" in caplog.text


def test_successor_keeps_security_groups(rule, monkeypatch):
    _, create = _run(rule, monkeypatch, [_bug(groups=["releng-security"])])

    assert create.call_args.args[0]["groups"] == ["releng-security"]


def test_existing_successor_is_not_filed_again(rule, monkeypatch):
    bugs, create = _run(rule, monkeypatch, [_bug()], existing={"123"})

    assert bugs == {}
    create.assert_not_called()


def test_invalid_tags_are_logged(rule, monkeypatch, caplog):
    bug = _bug(whiteboard="[deadline-nag] [deadline-period:365d]")

    bugs, create = _run(rule, monkeypatch, [bug])

    assert bugs == {}
    create.assert_not_called()
    assert "cannot file the next bug after bug 123" in caplog.text


def test_dryrun_does_not_file(rule, monkeypatch):
    rule.dryrun = True

    bugs, create = _run(rule, monkeypatch, [_bug()])

    create.assert_not_called()
    assert bugs["123"]["successor"] == "to be filed"


def test_failure_is_logged_and_reported(rule, monkeypatch, caplog):
    error = HTTPError(response=Mock(text="nope"))

    bugs, _ = _run(rule, monkeypatch, [_bug()], create=Mock(side_effect=error))

    assert bugs["123"]["successor"] == "FAILED, see the error log"
    assert "failed to file the next bug after bug 123" in caplog.text


def test_get_existing_successors(rule, monkeypatch):
    rule.candidates = {
        "1": {"bug": _bug(1, blocks=[10, 11])},
        "2": {"bug": _bug(2, blocks=[12])},
        "3": {"bug": _bug(3)},
    }
    blocked = {10: "[deadline-nag] [deadline:2028-01-01]", 11: "", 12: ""}

    class FakeBugzilla:
        def __init__(self, bugids, include_fields, bughandler, bugdata):
            assert sorted(bugids) == ["10", "11", "12"]
            for bugid in bugids:
                bughandler(
                    {"id": int(bugid), "whiteboard": blocked[int(bugid)]}, bugdata
                )

        def get_data(self):
            return self

        def wait(self):
            pass

    monkeypatch.setattr("bugbot.rules.deadline_successor.Bugzilla", FakeBugzilla)

    assert rule.get_existing_successors() == {"1"}


def test_email_renders(rule, monkeypatch):
    bugs, _ = _run(rule, monkeypatch, [_bug()])
    for bug in bugs.values():
        bug.update(product="Release Engineering", component="General")
    rule.query_url = "https://bugzilla.mozilla.org/buglist.cgi"

    _, body = rule.get_email("2027-03-01", rule.organize(bugs))

    assert "show_bug.cgi?id=999" in body
    assert "2028-02-29" in body
