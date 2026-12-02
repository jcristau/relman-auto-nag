# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Nag about bugs as their deadline approaches.

This is for work that must be done by a date, such as rotating a credential
before it expires. A tracking bug has `[deadline-nag]` in its whiteboard, and
its `deadline` field set to that date. The other tags are optional:

    [deadline-nag] [deadline-lead:45d] [deadline-period:365d]

`[deadline-lead:...]` overrides how many days before the deadline the nagging
starts. `[deadline-period:...]` is for recurring work: it is used by the
`deadline_successor` rule to file the next tracking bug.

On bugzilla.mozilla.org `deadline` can only be seen and set by the
`timetrackers` group, so BugBot's account must be in it. For people outside it,
the date can instead be given as `[deadline:2027-03-01]` in the whiteboard.
Every message BugBot sends about a bug repeats its date.
"""

import re
from datetime import date, datetime
from enum import Enum
from typing import NamedTuple, Optional

from jinja2 import Environment, FileSystemLoader
from libmozdata import utils as lmdutils

from bugbot import db, logger, mail, slack, utils
from bugbot.bzcleaner import BzCleaner
from bugbot.escalation import Escalation
from bugbot.history import History
from bugbot.nag_me import Nag

TRACKER_TAG = "[deadline-nag]"
DEADLINE_TAG_PAT = re.compile(r"\[deadline:([^\]]*)\]")
LEAD_PAT = re.compile(r"\[deadline-lead:([^\]]*)\]")
PERIOD_PAT = re.compile(r"\[deadline-period:([^\]]*)\]")
DATE_PAT = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})\s*$")
DAYS_PAT = re.compile(r"^\s*(\d+)d\s*$")


class TagError(ValueError):
    """The tags or deadline of a bug can't be used."""


class DeadlineTags(NamedTuple):
    due: date
    lead_days: Optional[int]
    period_days: Optional[int]
    # Whether `due` comes from the deadline field rather than the whiteboard.
    from_deadline: bool = False


def _single(pattern: re.Pattern, whiteboard: str, name: str) -> Optional[str]:
    values = pattern.findall(whiteboard)
    if len(values) > 1:
        raise TagError(f"`[{name}:...]` appears {len(values)} times")
    return values[0] if values else None


def _parse_days(value: Optional[str], name: str) -> Optional[int]:
    if value is None:
        return None
    match = DAYS_PAT.match(value)
    if not match:
        raise TagError(f"`[{name}:{value}]` is not a number of days such as `30d`")
    return int(match.group(1))


def parse_deadline_tags(whiteboard: str, deadline: Optional[str]) -> DeadlineTags:
    """Read the deadline and tags of a bug, raising TagError if unusable.

    `deadline` is the bug's deadline field, `None` when it is empty.
    """
    due_str = _single(DEADLINE_TAG_PAT, whiteboard, "deadline")
    tag_due = None
    if due_str is not None:
        match = DATE_PAT.match(due_str)
        try:
            if not match:
                raise ValueError
            tag_due = datetime.strptime(match.group(1), "%Y-%m-%d").date()
        except ValueError:
            raise TagError(f"`[deadline:{due_str}]` is not a date such as `2027-03-01`")

    if deadline:
        due = datetime.strptime(deadline, "%Y-%m-%d").date()
        if tag_due is not None and tag_due != due:
            raise TagError(f"the deadline {due} and `[deadline:{tag_due}]` disagree")
    elif tag_due is not None:
        due = tag_due
    else:
        raise TagError("neither the deadline field nor `[deadline:YYYY-MM-DD]` is set")

    lead_days = _parse_days(
        _single(LEAD_PAT, whiteboard, "deadline-lead"), "deadline-lead"
    )
    period_days = _parse_days(
        _single(PERIOD_PAT, whiteboard, "deadline-period"), "deadline-period"
    )
    if period_days == 0:
        raise TagError("`[deadline-period:0d]` must be at least one day")

    return DeadlineTags(due, lead_days, period_days, bool(deadline))


def add_components_to_query(params: dict, components: list[str]) -> None:
    """Restrict a query to bugs in any of `components`.

    An entry is either a product name, for every component in it, or
    `Product::Component`.
    """
    n = int(utils.get_last_field_num(params))
    params[f"j{n}"] = "OR"
    params[f"f{n}"] = "OP"
    n += 1
    for entry in components:
        product, _, component = entry.partition("::")
        params[f"j{n}"] = "AND"
        params[f"f{n}"] = "OP"
        n += 1
        params[f"f{n}"] = "product"
        params[f"o{n}"] = "equals"
        params[f"v{n}"] = product
        n += 1
        if component:
            params[f"f{n}"] = "component"
            params[f"o{n}"] = "equals"
            params[f"v{n}"] = component
            n += 1
        params[f"f{n}"] = "CP"
        n += 1
    params[f"f{n}"] = "CP"


def component_matches(entry: str, product: str, component: str) -> bool:
    entry_product, _, entry_component = entry.partition("::")
    return entry_product == product and entry_component in ("", component)


# The settings a team can override, with their defaults when neither the team
# nor the rule configuration sets them.
TEAM_SETTINGS = {
    "lead_days": 30,
    "due_soon_days": 7,
    "renag_days": 7,
    "lookahead_days": 90,
    "weekly_digest_day": "Mon",
}


def slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class Stage(Enum):
    INVALID = "Date or tags need fixing"
    LATER = "Not in lead time yet"
    UPCOMING = "Coming up"
    UNASSIGNED = "Needs an assignee"
    DUE_SOON = "Due soon"
    OVERDUE = "OVERDUE"

    def __str__(self):
        return self.value


# Each needinfo comment starts with the marker of its stage, which is how a later
# run finds out when this rule last needinfoed about that stage.
COMMENT_MARKERS = {
    Stage.INVALID: "This bug is tagged to be nagged about its deadline, but",
    Stage.UNASSIGNED: "This bug has a deadline and nobody assigned to it.",
    Stage.DUE_SOON: "This bug is due soon.",
    Stage.OVERDUE: "This bug is OVERDUE.",
}


class DeadlineReminder(BzCleaner, Nag):
    """Nag about tracking bugs as their deadline approaches.

    - Inside the lead time and unassigned: needinfo the triage owner (or the
      reporter) to get it assigned, and email them on every run.
    - Inside the lead time and assigned: nothing until it is due soon.
    - Due within `due_soon_days`: needinfo the assignee, and email them on
      every run with their manager in Cc.
    - Past its deadline and still open: needinfo, and Cc further up the management chain
      the longer it stays overdue.
    - Unusable tags: needinfo so the tags get fixed, since the bug would
      otherwise never be nagged about.

    A needinfo is repeated every `renag_days` while the bug stays in the same
    stage, and never while one from BugBot to the same person is pending.

    Each team owning some of the bugs gets their digest, to its `slack_channel`
    and by email to its `emails`:
    - on every run, the bugs that are overdue, due soon or have unusable tags,
      skipped when there are none. The emails are put in Cc of the digest the
      rule receivers get.
    - on `weekly_digest_day`, every bug in its lead time or due within
      `lookahead_days`. It is sent even when there is nothing to list, so that a
      week without it means BugBot has stopped running.

    The settings in `TEAM_SETTINGS` and `escalation` are set for the whole rule,
    and a team can override any of them.
    """

    def __init__(self):
        super().__init__()
        self.defaults = {
            name: self.get_config(name, default)
            for name, default in TEAM_SETTINGS.items()
        }
        self.teams = self.get_config("teams", [])
        self.escalation = Escalation(self.people, data=self.get_config("escalation"))
        self.team_escalations = {
            team["name"]: Escalation(self.people, data=team["escalation"])
            for team in self.teams
            if "escalation" in team
        }
        self.bot_mails = set(utils.get_config("common", "bot_bz_mail"))
        self.today = lmdutils.get_date_ymd("today").date()
        self.deadline_unreadable: set[str] = set()
        # Every bug for the weekly digests, keyed by bug id.
        self.weekly: dict[str, dict] = {}
        # The bugs due beyond the lookahead: (deadline, row).
        self.later: list[tuple[date, dict]] = []
        self.has_digest = False

    def description(self):
        return "Bugs with a deadline that is coming up or overdue"

    def has_default_products(self):
        return False

    def has_product_component(self):
        return True

    def has_assignee(self):
        return True

    def columns(self):
        return [
            "id",
            "summary",
            "product",
            "component",
            "assignee",
            "due",
            "when",
            "stage",
            "action",
        ]

    def sort_columns(self):
        # Most urgent first, the bugs with broken tags at the very top.
        return lambda row: (row[5] != "", row[5], row[0])

    def nag_template(self):
        return self.name() + "_nag.html"

    def components(self) -> list[str]:
        return [entry for team in self.teams for entry in team["components"]]

    def has_enough_data(self):
        # Refusing to run is logged as an error so that a configuration
        # mistake gets reported instead of silently disabling the reminders.
        if not self.components():
            logger.error("%s: no component is configured in `teams`", self.name())
            return False
        week = utils.get_weekdays()
        for team in self.teams:
            if not team.get("emails") and not team.get("slack_channel"):
                logger.error(
                    "%s: the team %s has neither `emails` nor `slack_channel`",
                    self.name(),
                    team["name"],
                )
                return False
            if self.team_settings(team)["weekly_digest_day"] not in week:
                logger.error(
                    "%s: the team %s has an invalid `weekly_digest_day`",
                    self.name(),
                    team["name"],
                )
                return False
        return super().has_enough_data()

    def team_owns(self, team: dict, product: str, component: str) -> bool:
        return any(
            component_matches(entry, product, component) for entry in team["components"]
        )

    def team_rows(self, team: dict, data) -> list:
        return [row for row in data if self.team_owns(team, row[2], row[3])]

    def get_cc_emails(self, data):
        receivers = set(utils.get_receivers(self.name()))
        cc = {
            mail
            for team in self.teams
            if self.team_rows(team, data)
            for mail in team.get("emails", [])
        }
        return sorted(cc - receivers)

    def slack_lines(self, rows) -> list[str]:
        lines = []
        for bugid, summary, _, _, assignee, due, when, stage, action in rows:
            url = f"https://bugzilla.mozilla.org/show_bug.cgi?id={bugid}"
            stage_text = f"*{stage}*" if stage == Stage.OVERDUE else str(stage)
            date_text = f"due {due} ({when})" if due else when
            line = (
                f"• <{url}|Bug {bugid}> {slack_escape(summary)}: {stage_text}, "
                f"{slack_escape(date_text)}, assignee: {slack_escape(assignee)}."
            )
            if action:
                line += f" {slack_escape(action)}"
            lines.append(line)
        return lines

    def slack_message(self, rows) -> str:
        title = utils.plural(
            "Bug with a deadline needs", rows, pword="Bugs with a deadline need"
        )
        return "\n".join([f"*{title} attention*"] + self.slack_lines(rows))

    def post(self, team: dict, text: str) -> None:
        """Post to the team's Slack channel, or log it on a dry run."""
        channel = team["slack_channel"]
        if self.dryrun or self.test_mode:
            logger.info("Would post to %s:\n%s", channel, text)
            return

        # One team's failure must not cost the others their message, nor
        # everybody the emails.
        try:
            slack.post_to_slack(channel, text)
        except Exception:
            logger.exception(
                "%s: cannot post to %s for %s", self.name(), channel, team["name"]
            )

    def post_to_slack(self, data) -> None:
        """Post each team's part of the digest to its Slack channel."""
        for team in self.teams:
            rows = self.team_rows(team, data)
            if team.get("slack_channel") and rows:
                self.post(team, self.slack_message(rows))

    def weekly_digest(self, team: dict) -> tuple[list, Optional[dict]]:
        """The rows of a team's weekly digest, and the next bug after them."""
        rows = utils.organize(
            [
                row
                for row in self.weekly.values()
                if self.team_owns(team, row["product"], row["component"])
            ],
            self.columns(),
            key=self.sort_columns(),
        )
        later = sorted(
            (due, row["id"], row)
            for due, row in self.later
            if self.team_owns(team, row["product"], row["component"])
        )
        return rows, later[0][2] if later else None

    def weekly_title(self, team: dict) -> str:
        return f"[bugbot] Weekly deadline summary for {team['name']} for {self.today}"

    def weekly_slack_message(self, team: dict, rows, next_bug) -> str:
        lookahead = self.team_settings(team)["lookahead_days"]
        lines = [f"*Weekly deadline summary for {slack_escape(team['name'])}*"]
        if rows:
            lines.append(
                f"{len(rows)} {utils.plural('tracking bug', len(rows))} in "
                f"{utils.plural('its', len(rows), pword='their')} lead time or "
                f"due within {lookahead} days:"
            )
            lines += self.slack_lines(rows)
        else:
            lines.append(f"Nothing in its lead time or due within {lookahead} days.")
        lines.append(self.next_text(next_bug, slack_format=True))
        if self.deadline_unreadable:
            lines.append(
                "*BugBot could not read the deadline of "
                f"{len(self.deadline_unreadable)} bugs, so this list may be incomplete.*"
            )
        return "\n".join(lines)

    def next_text(self, next_bug: Optional[dict], slack_format: bool = False) -> str:
        if next_bug is None:
            return "No other open tracking bug."
        url = f"https://bugzilla.mozilla.org/show_bug.cgi?id={next_bug['id']}"
        bug = (
            f"<{url}|Bug {next_bug['id']}>"
            if slack_format
            else f'<a href="{url}">Bug {next_bug["id"]}</a>'
        )
        return f"After that, the next one is {bug}, due {next_bug['due']} ({next_bug['when']})."

    def send_weekly_digests(self) -> None:
        weekday = self.today.weekday()
        week = utils.get_weekdays()
        for team in self.teams:
            settings = self.team_settings(team)
            if week[settings["weekly_digest_day"]] != weekday:
                continue

            rows, next_bug = self.weekly_digest(team)
            if team.get("slack_channel"):
                self.post(team, self.weekly_slack_message(team, rows, next_bug))
            if team.get("emails"):
                self.send_weekly_email(team, rows, next_bug, settings)

    def send_weekly_email(self, team, rows, next_bug, settings) -> None:
        env = Environment(loader=FileSystemLoader("templates"))
        message = env.get_template(self.name() + "_weekly.html").render(
            team=team["name"],
            data=rows,
            next=self.next_text(next_bug),
            lookahead_days=settings["lookahead_days"],
            deadline_unreadable=len(self.deadline_unreadable),
            enumerate=enumerate,
            plural=utils.plural,
            table_attrs=self.get_config("table_attrs"),
        )
        body = env.get_template("common.html").render(message=message, query_url=None)
        login_info = utils.get_login_info()
        status = "Success"
        try:
            mail.send(
                login_info["ldap_username"],
                team["emails"],
                self.weekly_title(team),
                body,
                html=True,
                login=login_info,
                dryrun=self.dryrun,
            )
        except Exception:
            logger.exception("%s: cannot email the weekly digest", self.name())
            status = "Failure"
        db.Email.add(self.name(), team["emails"], "weekly", status)

    def get_bugs(self, date="today", bug_ids=[], chunk_size=None):
        bugs = super().get_bugs(date, bug_ids, chunk_size)
        if self.deadline_unreadable:
            logger.error(
                "%s: cannot read the deadline of %d bugs (%s), is the account in "
                "the timetrackers group? Only those with `[deadline:...]` "
                "were checked.",
                self.name(),
                len(self.deadline_unreadable),
                ", ".join(sorted(self.deadline_unreadable, key=int)),
            )
        return bugs

    def get_email_data(self, date):
        data = super().get_email_data(date)
        self.has_digest = bool(data)
        self.post_to_slack(data)
        self.send_weekly_digests()
        return data

    def send_email(self, date="today"):
        super().send_email(date)
        # BzCleaner only sends the emails to people along with a digest, which
        # only lists the urgent bugs.
        if self.data and not self.has_digest:
            title = self.get_email_subject(lmdutils.get_date(date) if date else date)
            self.send_mails(title, dryrun=self.dryrun)

    def team_for(self, product: str, component: str) -> Optional[dict]:
        """The team whose settings apply to a bug: the most specific match."""
        best = None
        for team in self.teams:
            for entry in team["components"]:
                if component_matches(entry, product, component):
                    specific = "::" in entry
                    if best is None or (specific and not best[0]):
                        best = (specific, team)
        return best[1] if best else None

    def team_settings(self, team: dict) -> dict:
        return {name: team.get(name, value) for name, value in self.defaults.items()}

    def settings_for(self, bug: dict) -> dict:
        team = self.team_for(bug["product"], bug["component"]) or {}
        settings = self.team_settings(team)
        settings["escalation"] = self.team_escalations.get(
            team.get("name"), self.escalation
        )
        return settings

    def escalate(self, person, priority, **kwargs):
        if priority == "lead":
            # Before the due-soon stage, the email goes to the person alone.
            return self.people.get_moz_mail(person)
        supervisor = kwargs["escalation"].get_supervisor(
            priority, kwargs["days_overdue"], person, **kwargs
        )
        return supervisor or self.people.get_moz_mail(person)

    def get_extra_for_needinfo_template(self):
        return self.extra_ni

    def get_bz_params(self, date):
        self.today = lmdutils.get_date_ymd(date).date()
        params = {
            "include_fields": [
                "whiteboard",
                "deadline",
                "assigned_to",
                "triage_owner",
                "creator",
                "flags",
                "comments.creator",
                "comments.creation_time",
                "comments.raw_text",
            ],
            "resolution": "---",
            "f1": "status_whiteboard",
            "o1": "substring",
            "v1": TRACKER_TAG,
        }
        add_components_to_query(params, self.components())
        return params

    @staticmethod
    def _person(bug: dict, field: str) -> Optional[dict]:
        mail = bug.get(field, "")
        # BugBot files the successor bugs, so it can be their reporter.
        if utils.is_no_assignee(mail) or mail == History.BOT:
            return None
        return {"mail": mail, "nickname": bug[f"{field}_detail"]["nick"]}

    def get_responsible(self, bug: dict) -> Optional[dict]:
        """The assignee, or else the triage owner, or else the reporter."""
        for field in ("assigned_to", "triage_owner", "creator"):
            person = self._person(bug, field)
            if person:
                return person
        return None

    def has_pending_bot_ni(self, bug: dict, mail: str) -> bool:
        return any(
            flag["requestee"] == mail and flag["setter"] in self.bot_mails
            for flag in utils.get_needinfo(bug)
        )

    def last_stage_comment(self, bug: dict, stage: Stage) -> Optional[date]:
        marker = COMMENT_MARKERS[stage]
        for comment in reversed(bug["comments"]):
            if comment["creator"] == History.BOT and comment["raw_text"].startswith(
                marker
            ):
                return lmdutils.get_date_ymd(comment["creation_time"]).date()
        return None

    def get_stage(self, tags: DeadlineTags, assigned: bool, settings: dict) -> Stage:
        days_left = (tags.due - self.today).days
        lead_days = settings["lead_days"] if tags.lead_days is None else tags.lead_days
        if days_left > lead_days:
            return Stage.LATER
        if days_left < 0:
            return Stage.OVERDUE
        if not assigned:
            return Stage.UNASSIGNED
        if days_left <= settings["due_soon_days"]:
            return Stage.DUE_SOON
        return Stage.UPCOMING

    def describe_when(self, due: date) -> str:
        days = (due - self.today).days
        if days == 0:
            return "today"
        if days > 0:
            return f"in {days} {utils.plural('day', days)}"
        return f"{-days} {utils.plural('day', -days)} ago"

    def needinfo(
        self,
        bug: dict,
        stage: Stage,
        person: Optional[dict],
        extra: dict,
        renag_days: int,
    ):
        """Needinfo `person` unless that would stack or repeat a recent one.

        Returns whether a needinfo is added, and what happened for the email.
        """
        if person is None:
            return False, "Nobody to needinfo"

        if self.has_pending_bot_ni(bug, person["mail"]):
            return False, f"Needinfo to {person['mail']} still pending"

        last = self.last_stage_comment(bug, stage)
        if last is not None and (self.today - last).days < renag_days:
            return False, f"Needinfo sent on {last}"

        bugid = str(bug["id"])
        if not self.add_auto_ni(bugid, person):
            return False, f"Cannot needinfo {person['mail']}"

        self.extra_ni[bugid] = {
            "stage": stage.name,
            "marker": COMMENT_MARKERS[stage],
            **extra,
        }
        return True, f"Needinfo {person['mail']}"

    def make_row(self, bug: dict, stage: Stage, due="", when="", action=""):
        """The data about a bug for the digests and the emails to people."""
        return {
            "id": str(bug["id"]),
            "summary": self.get_summary(bug),
            "product": bug["product"],
            "component": bug["component"],
            "assignee": utils.get_name_from_user_detail(bug["assigned_to_detail"]),
            "due": due,
            "when": when,
            "stage": stage,
            "action": action,
        }

    def handle_bug(self, bug, data):
        bugid = str(bug["id"])
        assignee = self._person(bug, "assigned_to")
        responsible = self.get_responsible(bug)
        settings = self.settings_for(bug)

        if "deadline" not in bug:
            # BMO leaves the field out, rather than failing the request, for an
            # account outside the timetrackers group.
            self.deadline_unreadable.add(bugid)
            if not DEADLINE_TAG_PAT.search(bug["whiteboard"]):
                return None

        try:
            tags = parse_deadline_tags(bug["whiteboard"], bug.get("deadline"))
        except TagError as error:
            _, action = self.needinfo(
                bug,
                Stage.INVALID,
                self._person(bug, "creator") or responsible,
                {"error": str(error)},
                settings["renag_days"],
            )
            data[bugid] = self.weekly[bugid] = self.make_row(
                bug, Stage.INVALID, when=str(error), action=action
            )
            return bug

        stage = self.get_stage(tags, assignee is not None, settings)
        days_left = (tags.due - self.today).days
        due = tags.due.isoformat()
        when = self.describe_when(tags.due)

        if stage == Stage.LATER:
            row = self.make_row(bug, stage, due, when)
            if days_left <= settings["lookahead_days"]:
                self.weekly[bugid] = row
            else:
                self.later.append((tags.due, row))
            return None

        if stage == Stage.UNASSIGNED:
            # The triage owner gets the bug assigned, not whoever filed it.
            person = self._person(bug, "triage_owner") or self._person(bug, "creator")
        else:
            person = responsible

        action = ""
        if stage != Stage.UPCOMING:
            extra = {"due": due, "when": when, "assigned": assignee is not None}
            _, action = self.needinfo(bug, stage, person, extra, settings["renag_days"])

        row = self.weekly[bugid] = self.make_row(bug, stage, due, when, action)

        urgent = days_left <= settings["due_soon_days"]
        if urgent:
            nag_people = [p["mail"] for p in (assignee, person) if p is not None]
            priority = "high" if stage == Stage.OVERDUE else "normal"
        elif stage == Stage.UNASSIGNED:
            nag_people = [person["mail"]] if person else []
            priority = "lead"
        else:
            return None

        if not self.add(
            list(dict.fromkeys(nag_people)),
            row,
            priority=priority,
            days_overdue=max(0, -days_left),
            escalation=settings["escalation"],
        ):
            self.add_no_manager(bugid)

        if not urgent:
            return None

        data[bugid] = row
        return bug


if __name__ == "__main__":
    DeadlineReminder().run()
