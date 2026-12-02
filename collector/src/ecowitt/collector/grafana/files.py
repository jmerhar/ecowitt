"""Write the alert rules as provisioning files, one per rule, into the directory Grafana reads.

Each rule is its own group, named as its file, so no two files ever claim the same group. A
rule keeps its uid, so a changed title updates it in place.

A removed rule is deleted through a `deleteRules` file for its uid. Grafana deletes the rule on
every start while that file is present, so the file must never sit beside a rule file of the
same uid. The station never removes a deletion file itself: removing it by hand releases the uid.
The steps are in `sync`.

Every file is written under a temporary name in the same directory and renamed into place, so
Grafana never reads half of one.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ecowitt.collector.grafana import render
from ecowitt.core.units import Units

#: Every file this module writes begins with this, so its files are told apart from others.
PREFIX = "ecowitt-"

#: The folder the rules go in by default: a top-level folder, since a file names only those.
DEFAULT_FOLDER = "Weather"

#: The suffix of a rule's file, and of a deletion file's name stem.
SUFFIX = ".yaml"

#: The notification template every ecowitt contact point renders with, as its source text.
TEMPLATE_SOURCE = Path(__file__).parent / "templates" / "ecowitt.tmpl"

#: The file the notification template is written to, beside the rule files.
TEMPLATES_FILE = PREFIX + "templates" + SUFFIX

#: The name the template is loaded under, and the contact points refer to it by.
TEMPLATE_NAME = "ecowitt"

#: The file the app's contact points are written to, beside the rule files.
CONTACT_POINTS_FILE = PREFIX + "contact-points" + SUFFIX

#: The app's contact points, one per destination the deployment also routes to, in the same pairs.
CONTACT_POINTS = ("ecowitt-house-app", "ecowitt-house-quiet-app", "ecowitt-system-app")

#: The contact point whose messages carry no resolve message: its alerts are sent when they fire,
#: not again when they clear, as the routing for the house's quiet alerts expects.
NO_RESOLVE_MESSAGE = frozenset({"ecowitt-house-quiet-app"})


@dataclass(frozen=True)
class Written:
    """What a sync wrote: the rule files, the deletion files still in place, and the rule files
    held back because their uid is still being deleted."""

    rules: tuple[str, ...]
    deletions: tuple[str, ...]
    held: tuple[str, ...] = ()


#: The start of a deletion file's name, after which comes the uid.
DELETE_PREFIX = PREFIX + "delete-"


def pending_deletions(directory: Path) -> set[str]:
    """The uids with a deletion file in `directory`: rules Grafana is to delete, and not re-add.

    The files are the only record of a pending deletion. Removing one by hand releases its uid.
    """
    if not directory.is_dir():
        return set()
    return {
        path.name[len(DELETE_PREFIX) : -len(SUFFIX)]
        for path in directory.glob(DELETE_PREFIX + "*" + SUFFIX)
    }


@dataclass
class State:
    """The rule file the last sync wrote for each uid, kept outside the directory Grafana reads."""

    rules: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path, directory: Path) -> State:
        """The state a sync left.

        A state file that is missing, unreadable or of the wrong shape is rebuilt from the rule
        files in `directory`, which name their uids.
        """
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            rules = data["rules"]
            if isinstance(rules, dict) and all(
                isinstance(k, str) and isinstance(v, str) for k, v in rules.items()
            ):
                return cls(dict(rules))
        except OSError, ValueError, KeyError, TypeError:
            pass
        return cls._from_directory(directory)

    @classmethod
    def _from_directory(cls, directory: Path) -> State:
        """The rule files in `directory`, by uid."""
        rules: dict[str, str] = {}
        if directory.is_dir():
            for path in sorted(directory.glob(PREFIX + "*" + SUFFIX)):
                stem = path.name[: -len(SUFFIX)]
                if stem.startswith(DELETE_PREFIX) or stem in (
                    PREFIX + "templates",
                    PREFIX + "contact-points",
                ):
                    continue
                rules[stem] = path.name
        return cls(rules)

    def text(self) -> str:
        """The state as the file keeps it."""
        return json.dumps({"rules": self.rules}, indent=2) + "\n"


def one_rule_groups(
    document: Mapping[str, Any], folder: str = DEFAULT_FOLDER
) -> dict[str, dict[str, Any]]:
    """Each rule of a provisioning document as its own one-group document, by its uid.

    `document` is a provisioning document as the alert renderer returns it, with every rule's
    uid carrying the `ecowitt-` prefix. Each uid's group takes the uid as its name and `folder`
    as its folder, so a rule and the group it is in always share their name.
    """
    documents: dict[str, dict[str, Any]] = {}
    for group in document["groups"]:
        for rule in group["rules"]:
            uid = rule["uid"]
            if not uid.startswith(PREFIX):
                raise ValueError(f"rule uid {uid!r} lacks the {PREFIX!r} prefix")
            documents[uid] = {
                "apiVersion": document["apiVersion"],
                "groups": [
                    {
                        "orgId": group["orgId"],
                        "name": uid,
                        "folder": folder,
                        "interval": group["interval"],
                        "rules": [rule],
                    }
                ],
            }
    return documents


def rule_files(document: Mapping[str, Any], folder: str = DEFAULT_FOLDER) -> dict[str, str]:
    """Each rule as its own file: file name by YAML text, as `sync` writes them."""
    return {
        uid + SUFFIX: _yaml(single) for uid, single in one_rule_groups(document, folder).items()
    }


def templates_yaml() -> str:
    """The notification template as a provisioning file: its one template under `TEMPLATE_NAME`.

    The text is the shipped source, unchanged, so the file holds exactly what the source holds.
    """
    text = TEMPLATE_SOURCE.read_text(encoding="utf-8")
    return _yaml(
        {
            "apiVersion": 1,
            "templates": [{"orgId": 1, "name": TEMPLATE_NAME, "template": text}],
        }
    )


def contact_points_yaml(webhook_url: str, token_file: str) -> str:
    """The app's contact points as a provisioning file: each posts to the webhook with the token.

    The token is read from `token_file` through Grafana's `$__file{...}` reference, so its value
    is never written into this file.
    """
    return _yaml(
        {
            "apiVersion": 1,
            "contactPoints": [
                {
                    "orgId": 1,
                    "name": name,
                    "receivers": [
                        {
                            "uid": name,
                            "type": "webhook",
                            "disableResolveMessage": name in NO_RESOLVE_MESSAGE,
                            # The token is a reference, not a value. It sits in settings, not in
                            # secureSettings: Grafana drops a $__file secret kept in secureSettings.
                            "settings": {
                                "url": webhook_url,
                                "httpMethod": "POST",
                                "authorization_scheme": "Bearer",
                                "authorization_credentials": "$__file{" + token_file + "}",
                                # The recorded title and message are the same text the
                                # delivering contact points send, rather than Grafana's default.
                                "title": '{{ template "ecowitt.title" . }}',
                                "message": '{{ template "ecowitt.body" . }}',
                            },
                        }
                    ],
                }
                for name in CONTACT_POINTS
            ],
        }
    )


def deletion(uid: str) -> tuple[str, str]:
    """The file that deletes the rule with `uid`: its file name, and its text."""
    text = _yaml({"apiVersion": 1, "deleteRules": [{"orgId": 1, "uid": uid}]})
    return PREFIX + "delete-" + uid + SUFFIX, text


def sync(directory: Path, files: Mapping[str, str], state_path: Path) -> Written:
    """Bring `directory` to `files`, deleting the rules that have gone, in an order Grafana needs.

    Grafana deletes a rule when a deletion file names its uid, and keeps deleting it on every
    start while that file is present, so a rule file and a deletion file for one uid must never
    coexist. The deletion files are the record: a uid with one is pending, and its rule is held
    back until the file is removed by hand. The state is saved after each change, so an
    interrupted run is finished by the next:

    1. A rule the state holds and this run does not: its rule file is removed, its deletion file
       is written, and the state forgets it.
    2. A uid with a deletion file has no rule file: any left behind is removed.
    3. Each rule whose uid has no deletion file is recorded, then written. A rule whose uid has a
       deletion file is reported as held.
    """
    state = State.load(state_path, directory)
    wanted = {name[: -len(SUFFIX)]: name for name in files}
    directory.mkdir(parents=True, exist_ok=True)

    for uid, name in list(state.rules.items()):
        if uid in wanted:
            continue
        with contextlib.suppress(FileNotFoundError):
            (directory / name).unlink()
        atomic(directory / deletion(uid)[0], deletion(uid)[1])
        del state.rules[uid]
        atomic(state_path, state.text())

    pending = pending_deletions(directory)
    for uid in pending:
        with contextlib.suppress(FileNotFoundError):
            (directory / (uid + SUFFIX)).unlink()
        state.rules.pop(uid, None)
    atomic(state_path, state.text())

    written: list[str] = []
    held: list[str] = []
    for uid, name in wanted.items():
        if uid in pending:
            held.append(name)
            continue
        state.rules[uid] = name
        atomic(state_path, state.text())
        atomic(directory / name, files[name])
        written.append(name)

    deletions = tuple(sorted(deletion(uid)[0] for uid in pending))
    return Written(tuple(sorted(written)), deletions, tuple(sorted(held)))


def dashboard_json(units: Units, datasource: str) -> dict[str, Any]:
    """The dashboard for `units`, reading `datasource` through its data source variable.

    The file Grafana loads and the one the page offers are both this document.
    """
    dashboard = render.dashboard(units)
    dashboard["id"] = None
    for variable in dashboard["templating"]["list"]:
        if variable["type"] == "datasource":
            variable["current"] = {"text": datasource, "value": datasource}
    return dashboard


def _yaml(document: dict[str, Any]) -> str:
    """A provisioning document as Grafana's files spell it: block style, keys in their order."""
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True, width=100)


def atomic(path: Path, text: str) -> None:
    """Replace `path` with `text`: a temporary file beside it, renamed over it.

    A rename within one directory is atomic, so a reader sees the old file or the new one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o644)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)
        raise


__all__ = [
    "dashboard_json",
    "DEFAULT_FOLDER",
    "PREFIX",
    "DELETE_PREFIX",
    "State",
    "pending_deletions",
    "TEMPLATES_FILE",
    "Written",
    "CONTACT_POINTS",
    "NO_RESOLVE_MESSAGE",
    "CONTACT_POINTS_FILE",
    "atomic",
    "contact_points_yaml",
    "deletion",
    "one_rule_groups",
    "rule_files",
    "sync",
    "templates_yaml",
]
