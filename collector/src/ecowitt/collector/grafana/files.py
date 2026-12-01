"""Write the alert rules as provisioning files, one per rule, into the directory Grafana reads.

Each rule is its own group, named as its file, so no two files ever claim the same group. A
rule keeps its uid, so a changed title updates it in place.

A removed rule is deleted through a `deleteRules` file for its uid. Grafana deletes the rule on
every start while that file is present, so the file must never sit beside a rule file of the
same uid, and it is removed only once Grafana no longer has the rule. The steps are in `sync`.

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


@dataclass(frozen=True)
class Written:
    """What a sync wrote: the rule files, and the deletion files still in place."""

    rules: tuple[str, ...]
    deletions: tuple[str, ...]


@dataclass
class State:
    """What the last sync left: each rule's file name by uid, and the uids being deleted."""

    rules: dict[str, str] = field(default_factory=dict)
    deleting: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> State:
        """The state a sync left, or an empty one when there is none or it cannot be read."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return cls()
        return cls(dict(data.get("rules", {})), list(data.get("deleting", [])))

    def text(self) -> str:
        """The state as the file keeps it."""
        return json.dumps({"rules": self.rules, "deleting": self.deleting}, indent=2) + "\n"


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


def rules_yaml(document: Mapping[str, Any], folder: str = DEFAULT_FOLDER) -> str:
    """Every rule in one provisioning file, for loading by hand rather than from the directory."""
    groups = [single["groups"][0] for single in one_rule_groups(document, folder).values()]
    return _yaml({"apiVersion": document["apiVersion"], "groups": groups})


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
                            "settings": {
                                "url": webhook_url,
                                "httpMethod": "POST",
                                "authorization_scheme": "Bearer",
                            },
                            "secureSettings": {
                                "authorization_credentials": "$__file{" + token_file + "}",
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


def pending(state_path: Path) -> list[str]:
    """The uids whose deletion a restart must confirm before anything else is written for them.

    The caller asks Grafana whether each one is gone (a 404 from its rule API), and passes the
    answers to `sync` as the set of confirmed uids.
    """
    return list(State.load(state_path).deleting)


def sync(
    directory: Path, files: Mapping[str, str], state_path: Path, confirmed_gone: set[str]
) -> Written:
    """Bring `directory` to `files`, deleting the rules that have gone, in an order Grafana needs.

    Grafana deletes a rule when a deletion file names its uid, and keeps deleting it on every
    start while that file is present, so a rule file and a deletion file for one uid must never
    coexist. The steps, each saved before the next:

    1. A rule the last sync wrote and this one does not: its rule file is removed, then a
       deletion file is written for its uid.
    2. A deletion whose uid `confirmed_gone` lists (Grafana no longer has the rule) has its file
       removed.
    3. A rule whose uid is still being deleted is not written; the others are.
    """
    state = State.load(state_path)
    wanted = {name[: -len(SUFFIX)]: name for name in files}

    for uid, name in list(state.rules.items()):
        if uid in wanted:
            continue
        with contextlib.suppress(FileNotFoundError):
            (directory / name).unlink()
        del state.rules[uid]
        if uid not in state.deleting:
            state.deleting.append(uid)
        atomic(directory / deletion(uid)[0], deletion(uid)[1])
        atomic(state_path, state.text())

    for uid in list(state.deleting):
        if uid in confirmed_gone:
            with contextlib.suppress(FileNotFoundError):
                (directory / deletion(uid)[0]).unlink()
            state.deleting.remove(uid)
            atomic(state_path, state.text())

    written: list[str] = []
    for uid, name in wanted.items():
        if uid in state.deleting:
            continue
        atomic(directory / name, files[name])
        state.rules[uid] = name
        atomic(state_path, state.text())
        written.append(name)

    deletions = tuple(sorted(deletion(uid)[0] for uid in state.deleting))
    return Written(tuple(sorted(written)), deletions)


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
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)
        raise


__all__ = [
    "DEFAULT_FOLDER",
    "PREFIX",
    "State",
    "TEMPLATES_FILE",
    "Written",
    "CONTACT_POINTS",
    "CONTACT_POINTS_FILE",
    "atomic",
    "contact_points_yaml",
    "deletion",
    "pending",
    "one_rule_groups",
    "rule_files",
    "rules_yaml",
    "sync",
    "templates_yaml",
]
