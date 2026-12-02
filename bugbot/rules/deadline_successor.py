# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""File the next tracking bug when recurring work with a deadline is done.

When a bug tagged `[deadline-nag] [deadline-period:365d]` (see `deadline_reminder`)
is resolved FIXED, a new tracking bug is filed with the deadline, or the
`[deadline:...]` date, moved forward by the period. The new bug depends on the old one,
which is also how a later run knows not to file it twice.
"""

from datetime import timedelta

from libmozdata.bugzilla import Bugzilla
from requests.exceptions import HTTPError

from bugbot import logger, utils
from bugbot.bzcleaner import BzCleaner
from bugbot.rules.deadline_reminder import (
    DEADLINE_TAG_PAT,
    TRACKER_TAG,
    TagError,
    add_components_to_query,
    parse_deadline_tags,
)

DESCRIPTION = """This bug tracks the next occurrence of bug {old_id}, which is due on {due}.

It was filed by BugBot when bug {old_id} was resolved, because that bug is tagged `[deadline-period:{period}d]`. BugBot will start reminding people about it as the deadline approaches.
"""


class DeadlineSuccessor(BzCleaner):
    def __init__(self):
        super().__init__()
        self.teams = utils.get_config("deadline_reminder", "teams", [])
        self.candidates: dict[str, dict] = {}

    def description(self):
        return "Recurring bugs that got their next occurrence filed"

    def has_default_products(self):
        return False

    def has_product_component(self):
        return True

    def columns(self):
        return ["id", "summary", "product", "component", "due", "successor"]

    def components(self) -> list[str]:
        return [entry for team in self.teams for entry in team["components"]]

    def has_enough_data(self):
        if not self.components():
            logger.error("%s: no component is configured in `teams`", self.name())
            return False
        return super().has_enough_data()

    def get_bz_params(self, date):
        start_date, _ = self.get_dates(date)
        params = {
            "include_fields": [
                "whiteboard",
                "deadline",
                "summary",
                "type",
                "groups",
                "cc",
                "assigned_to",
                "blocks",
            ],
            "resolution": "FIXED",
            "f1": "status_whiteboard",
            "o1": "substring",
            "v1": TRACKER_TAG,
            "f2": "status_whiteboard",
            "o2": "substring",
            "v2": "[deadline-period:",
            "f3": "resolution",
            "o3": "changedafter",
            "v3": start_date,
        }
        add_components_to_query(params, self.components())
        return params

    def handle_bug(self, bug, data):
        bugid = str(bug["id"])
        if "deadline" not in bug and not DEADLINE_TAG_PAT.search(bug["whiteboard"]):
            logger.error(
                "%s: cannot file the next bug after bug %s: cannot read "
                "its deadline, is the account in the timetrackers group?",
                self.name(),
                bugid,
            )
            return None

        try:
            tags = parse_deadline_tags(bug["whiteboard"], bug.get("deadline"))
        except TagError as error:
            logger.error(
                "%s: cannot file the next bug after bug %s: %s",
                self.name(),
                bugid,
                error,
            )
            return None

        new_due = tags.due + timedelta(tags.period_days)
        data[bugid] = {"due": new_due.isoformat(), "successor": ""}
        self.candidates[bugid] = {
            "bug": bug,
            "period_days": tags.period_days,
            "new_due": new_due,
            "from_deadline": tags.from_deadline,
        }
        return bug

    def get_existing_successors(self) -> set[str]:
        """The candidates that already block another tracking bug."""
        blocked_to_old: dict[str, set[str]] = {}
        for bugid, candidate in self.candidates.items():
            for blocked in candidate["bug"].get("blocks", []):
                blocked_to_old.setdefault(str(blocked), set()).add(bugid)

        if not blocked_to_old:
            return set()

        def bug_handler(bug, data):
            if TRACKER_TAG in bug["whiteboard"]:
                data.update(blocked_to_old[str(bug["id"])])

        found: set[str] = set()
        Bugzilla(
            bugids=list(blocked_to_old),
            include_fields=["id", "whiteboard"],
            bughandler=bug_handler,
            bugdata=found,
        ).get_data().wait()
        return found

    def make_successor(
        self, bug: dict, period_days: int, new_due, from_deadline: bool
    ) -> dict:
        whiteboard = DEADLINE_TAG_PAT.sub(
            f"[deadline:{new_due.isoformat()}]", bug["whiteboard"]
        )
        cc = list(bug.get("cc", []))
        if not utils.is_no_assignee(bug["assigned_to"]):
            cc.append(bug["assigned_to"])

        successor = {
            "summary": bug["summary"],
            "product": bug["product"],
            "component": bug["component"],
            "type": bug.get("type", "task"),
            "version": "unspecified",
            "whiteboard": whiteboard,
            "depends_on": [bug["id"]],
            "cc": sorted(set(cc)),
            "description": DESCRIPTION.format(
                old_id=bug["id"], due=new_due.isoformat(), period=period_days
            ),
        }
        if from_deadline:
            successor["deadline"] = new_due.isoformat()
        if bug.get("groups"):
            successor["groups"] = bug["groups"]
        return successor

    def get_bugs(self, date="today", bug_ids=[], chunk_size=None):
        bugs = super().get_bugs(date, bug_ids, chunk_size)
        existing = self.get_existing_successors()

        for bugid, candidate in self.candidates.items():
            if bugid in existing:
                del bugs[bugid]
                continue

            new_bug = self.make_successor(
                candidate["bug"],
                candidate["period_days"],
                candidate["new_due"],
                candidate["from_deadline"],
            )
            if self.dryrun or self.test_mode:
                logger.info(
                    "The next bug after bug %s will be filed with:\n%s",
                    bugid,
                    new_bug,
                )
                bugs[bugid]["successor"] = "to be filed"
                continue

            try:
                created = utils.create_bug(new_bug)
            except HTTPError as error:
                logger.error(
                    "%s: failed to file the next bug after bug %s:\n%s",
                    self.name(),
                    bugid,
                    error.response.text,
                    exc_info=error,
                )
                bugs[bugid]["successor"] = "FAILED, see the error log"
                continue

            bugs[bugid]["successor"] = str(created["id"])

        return bugs


if __name__ == "__main__":
    DeadlineSuccessor().run()
