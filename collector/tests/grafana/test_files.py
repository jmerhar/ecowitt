"""The provisioning files: one per rule, written atomically, deleted through deleteRules."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pytest
import yaml

from ecowitt.collector.admin import grafana
from ecowitt.collector.grafana import files
from ecowitt.core.units import Units


def document() -> dict[str, object]:
    """The rules for the default units, as the renderer gives them."""
    return grafana.provisioning(Units(), "weather")


def parse(text: str) -> dict[str, object]:
    """A written file, read back."""
    return yaml.safe_load(text)


def all_files() -> dict[str, str]:
    """The rule files for every rule, folder Example."""
    return files.rule_files(document(), folder="Example")


def uid_of(name: str) -> str:
    """A file name's uid."""
    return name[: -len(".yaml")]


def assert_never_both(directory: Path) -> None:
    """No uid has a rule file and a deletion file at the same time: Grafana would delete it."""
    names = {p.name for p in directory.glob("ecowitt-*.yaml")}
    for name in names:
        if name.startswith("ecowitt-delete-"):
            assert name[len("ecowitt-delete-") : -len(".yaml")] + ".yaml" not in names, name


def test_each_rule_is_its_own_file_with_its_own_group() -> None:
    rules = [r for g in document()["groups"] for r in g["rules"]]  # type: ignore[index]
    written = all_files()

    assert sorted(written) == sorted(r["uid"] + ".yaml" for r in rules)
    for name, text in written.items():
        parsed = parse(text)
        assert parsed["apiVersion"] == 1
        (group,) = parsed["groups"]
        assert group["name"] == uid_of(name)
        assert group["folder"] == "Example"
        (rule,) = group["rules"]
        assert rule["uid"] == group["name"]


def test_a_rule_keeps_its_uid_and_title() -> None:
    written = all_files()
    for group in document()["groups"]:  # type: ignore[index]
        for rule in group["rules"]:
            parsed = parse(written[rule["uid"] + ".yaml"])
            assert parsed["groups"][0]["rules"][0]["title"] == rule["title"]


def test_a_rule_without_the_prefix_is_refused() -> None:
    bad = {
        "apiVersion": 1,
        "groups": [
            {"orgId": 1, "name": "x", "folder": "F", "interval": "1m", "rules": [{"uid": "damp"}]}
        ],
    }
    with pytest.raises(ValueError, match="lacks the 'ecowitt-' prefix"):
        files.rule_files(bad, folder="F")


def test_sync_writes_the_files_and_leaves_no_temporary_ones(tmp_path: Path) -> None:
    written = all_files()
    result = files.sync(tmp_path, written, tmp_path / "state.json", set())

    names = sorted(p.name for p in tmp_path.iterdir())
    assert set(written) <= set(names)
    assert not [n for n in names if n.endswith(".tmp")]
    assert result.deletions == ()
    assert_never_both(tmp_path)


def test_a_removed_rule_loses_its_rule_file_and_gains_a_deletion_file(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    written = all_files()
    files.sync(tmp_path, written, state, set())

    gone = next(iter(written))
    smaller = {k: v for k, v in written.items() if k != gone}
    result = files.sync(tmp_path, smaller, state, set())

    uid = uid_of(gone)
    assert not (tmp_path / gone).exists()
    assert result.deletions == ("ecowitt-delete-" + uid + ".yaml",)
    assert parse((tmp_path / result.deletions[0]).read_text()) == {
        "apiVersion": 1,
        "deleteRules": [{"orgId": 1, "uid": uid}],
    }
    assert_never_both(tmp_path)


def test_a_deletion_stays_until_grafana_confirms_the_rule_is_gone(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    written = all_files()
    files.sync(tmp_path, written, state, set())
    gone = next(iter(written))
    smaller = {k: v for k, v in written.items() if k != gone}
    files.sync(tmp_path, smaller, state, set())
    uid = uid_of(gone)

    # Without a confirmation, a later sync leaves the deletion in place.
    again = files.sync(tmp_path, smaller, state, set())
    assert again.deletions == ("ecowitt-delete-" + uid + ".yaml",)
    assert files.pending(state, tmp_path) == [uid]


def test_a_confirmed_deletion_is_removed_and_the_rule_file_is_not_written_back(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state.json"
    written = all_files()
    files.sync(tmp_path, written, state, set())
    gone = next(iter(written))
    uid = uid_of(gone)
    smaller = {k: v for k, v in written.items() if k != gone}
    files.sync(tmp_path, smaller, state, set())

    result = files.sync(tmp_path, smaller, state, {uid})

    assert result.deletions == ()
    assert not (tmp_path / ("ecowitt-delete-" + uid + ".yaml")).exists()
    assert not (tmp_path / gone).exists()
    assert files.pending(state, tmp_path) == []


def test_a_returned_rule_waits_for_its_deletion_to_be_confirmed(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    written = all_files()
    files.sync(tmp_path, written, state, set())
    gone = next(iter(written))
    uid = uid_of(gone)
    smaller = {k: v for k, v in written.items() if k != gone}
    files.sync(tmp_path, smaller, state, set())

    # The rule is back in the files, but Grafana has not finished deleting it.
    files.sync(tmp_path, written, state, set())
    assert not (tmp_path / gone).exists()
    assert (tmp_path / ("ecowitt-delete-" + uid + ".yaml")).exists()
    assert_never_both(tmp_path)

    # Once it is confirmed gone, the deletion goes and the rule comes back in the same sync.
    files.sync(tmp_path, written, state, {uid})
    assert (tmp_path / gone).exists()
    assert not (tmp_path / ("ecowitt-delete-" + uid + ".yaml")).exists()
    assert_never_both(tmp_path)


def test_the_steps_never_leave_a_rule_and_its_deletion_together(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    written = all_files()
    gone = next(iter(written))
    smaller = {k: v for k, v in written.items() if k != gone}
    uid = uid_of(gone)
    sequence = [
        (written, set()),
        (smaller, set()),
        (smaller, {uid}),
        (written, set()),
        (written, {uid}),
        (smaller, set()),
        (smaller, {uid}),
    ]
    for wanted, confirmed in sequence:
        files.sync(tmp_path, wanted, state, confirmed)
        assert_never_both(tmp_path)


def test_an_unreadable_state_file_is_treated_as_none(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    state.write_text("not json", encoding="utf-8")
    written = all_files()
    result = files.sync(tmp_path, written, state, set())
    assert result.deletions == ()
    assert sorted(written) == sorted(p.name for p in tmp_path.glob("ecowitt-*.yaml"))


def test_the_template_file_holds_the_shipped_source_unchanged() -> None:
    source = files.TEMPLATE_SOURCE.read_text(encoding="utf-8")
    parsed = parse(files.templates_yaml())
    assert parsed["apiVersion"] == 1
    (template,) = parsed["templates"]
    assert template == {"orgId": 1, "name": "ecowitt", "template": source}
    for define in ("ecowitt.title", "ecowitt.body", "ecowitt.type"):
        assert f'define "{define}"' in source


def test_a_rule_sync_leaves_the_template_file_alone(tmp_path: Path) -> None:
    (tmp_path / files.TEMPLATES_FILE).write_text(files.templates_yaml(), encoding="utf-8")
    written = all_files()
    files.sync(tmp_path, written, tmp_path / "state.json", set())
    gone = next(iter(written))
    files.sync(
        tmp_path, {k: v for k, v in written.items() if k != gone}, tmp_path / "state.json", set()
    )
    assert (tmp_path / files.TEMPLATES_FILE).read_text(encoding="utf-8") == files.templates_yaml()


def test_the_contact_points_name_the_three_app_webhooks_and_their_token_file() -> None:
    text = files.contact_points_yaml("http://ecowitt:2552/api/notifications", "/run/t")
    parsed = parse(text)
    names = [cp["name"] for cp in parsed["contactPoints"]]
    assert (
        names
        == list(files.CONTACT_POINTS)
        == [
            "ecowitt-house-app",
            "ecowitt-house-quiet-app",
            "ecowitt-system-app",
        ]
    )
    for cp in parsed["contactPoints"]:
        (receiver,) = cp["receivers"]
        assert receiver["type"] == "webhook"
        assert receiver["settings"]["url"] == "http://ecowitt:2552/api/notifications"
        assert receiver["settings"]["authorization_credentials"] == "$__file{/run/t}"
        assert "secureSettings" not in receiver
        assert receiver["disableResolveMessage"] is (cp["name"] in files.NO_RESOLVE_MESSAGE)


def test_no_token_value_is_written_into_the_contact_points() -> None:
    text = files.contact_points_yaml("http://ecowitt:2552/api/notifications", "/run/t")
    assert "authorization_credentials: $__file{/run/t}" in text
    assert "glsa_" not in text and "Bearer " + "x" not in text


def test_the_combined_rules_file_holds_every_rule_as_its_file_does() -> None:
    combined = parse(files.rules_yaml(document(), folder="Example"))
    per_file = [parse(text)["groups"][0] for text in all_files().values()]
    assert combined["apiVersion"] == 1
    assert sorted(combined["groups"], key=lambda g: g["name"]) == sorted(
        per_file, key=lambda g: g["name"]
    )


@pytest.mark.parametrize(
    "sequence",
    [
        ["written", "smaller", "smaller:confirmed", "written", "written:confirmed"],
        ["written", "smaller", "written", "written:confirmed"],
        ["written", "smaller", "smaller:confirmed"],
    ],
)
@pytest.mark.parametrize("crash_at", range(1, 40))
def test_a_crash_at_any_write_never_leaves_a_rule_beside_its_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash_at: int, sequence: list[str]
) -> None:
    """Interrupt a run at each write in turn, then run the sequence on: no state of the directory
    may hold a rule file and its deletion file together, and the next run finishes the job."""
    state = tmp_path / "state.json"
    written = all_files()
    gone = next(iter(written))
    uid = uid_of(gone)
    smaller = {k: v for k, v in written.items() if k != gone}
    options = {"written": written, "smaller": smaller}
    steps = []
    for item in sequence:
        name, _, flag = item.partition(":")
        steps.append((options[name], {uid} if flag == "confirmed" else set()))
    real_atomic = files.atomic
    real_unlink = Path.unlink
    calls = {"n": 0}

    def tick() -> None:
        calls["n"] += 1
        if calls["n"] == crash_at:
            raise OSError("interrupted")

    def crashing_atomic(path: Path, text: str) -> None:
        tick()
        real_atomic(path, text)

    def crashing_unlink(self: Path, missing_ok: bool = False) -> None:
        tick()
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(files, "atomic", crashing_atomic)
    monkeypatch.setattr(Path, "unlink", crashing_unlink)
    for wanted, confirmed in steps:
        with contextlib.suppress(OSError):
            files.sync(tmp_path, wanted, state, confirmed)
        assert_never_both(tmp_path)

    monkeypatch.setattr(files, "atomic", real_atomic)
    monkeypatch.setattr(Path, "unlink", real_unlink)
    files.sync(tmp_path, written, state, {uid})
    assert_never_both(tmp_path)
    assert (tmp_path / gone).exists() and not (
        tmp_path / ("ecowitt-delete-" + uid + ".yaml")
    ).exists()


def test_a_lost_state_file_is_rebuilt_from_the_directory(tmp_path: Path) -> None:
    """A state file that is gone must not strand a rule file: it is rebuilt from the files."""
    state = tmp_path / "state.json"
    written = all_files()
    files.sync(tmp_path, written, state, set())
    state.unlink()
    gone = next(iter(written))
    uid = uid_of(gone)
    result = files.sync(tmp_path, {k: v for k, v in written.items() if k != gone}, state, set())
    assert not (tmp_path / gone).exists()
    assert result.deletions == ("ecowitt-delete-" + uid + ".yaml",)


@pytest.mark.parametrize(
    "content",
    ["[]", '{"rules": 5, "deleting": []}', '{"rules": {}, "deleting": "zz"}', "not json"],
)
def test_a_malformed_state_file_is_rebuilt_not_trusted(tmp_path: Path, content: str) -> None:
    state = tmp_path / "state.json"
    state.write_text(content, encoding="utf-8")
    written = all_files()
    result = files.sync(tmp_path, written, state, set())
    assert result.deletions == ()
    assert not list(tmp_path.glob("ecowitt-delete-*"))


def test_files_are_readable_by_other_accounts(tmp_path: Path) -> None:
    files.sync(tmp_path, all_files(), tmp_path / "state.json", set())
    for path in tmp_path.glob("ecowitt-*.yaml"):
        assert path.stat().st_mode & 0o777 == 0o644


def test_a_lost_state_is_rebuilt_with_its_rules_and_pending_deletions(tmp_path: Path) -> None:
    """Rule files and deletion files left on disk are read back as the rules and the pending
    deletions, so a lost state file does not forget either."""
    state = tmp_path / "state.json"
    written = all_files()
    files.sync(tmp_path, written, state, set())
    gone = next(iter(written))
    uid = uid_of(gone)
    files.sync(tmp_path, {k: v for k, v in written.items() if k != gone}, state, set())
    state.unlink()
    rebuilt = files.State.load(state, tmp_path)
    assert rebuilt.deleting == [uid]
    kept = next(u for u in (uid_of(n) for n in written) if u != uid)
    assert kept in rebuilt.rules
    assert "ecowitt-templates" not in rebuilt.rules


def test_a_failed_atomic_write_removes_its_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_replace(_src: str, _dst: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(files.os, "replace", broken_replace)
    with pytest.raises(OSError, match="disk full"):
        files.atomic(tmp_path / "ecowitt-x.yaml", "text")
    assert list(tmp_path.iterdir()) == []


def test_a_uid_recorded_as_both_a_rule_and_pending_is_listed_once(tmp_path: Path) -> None:
    """A state holding a uid as both a rule and a pending deletion, which no run writes, must
    still end with one deletion for it."""
    state = tmp_path / "state.json"
    written = all_files()
    gone = next(iter(written))
    uid = uid_of(gone)
    (tmp_path / gone).write_text("x", encoding="utf-8")
    state.write_text(json.dumps({"rules": {uid: gone}, "deleting": [uid]}), encoding="utf-8")
    result = files.sync(tmp_path, {k: v for k, v in written.items() if k != gone}, state, set())
    assert result.deletions == ("ecowitt-delete-" + uid + ".yaml",)
    assert files.State.load(state, tmp_path).deleting == [uid]


def test_a_rule_re_added_while_its_deletion_is_pending_is_reported_as_held(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    written = all_files()
    files.sync(tmp_path, written, state, set())
    gone = next(iter(written))
    files.sync(tmp_path, {k: v for k, v in written.items() if k != gone}, state, set())
    result = files.sync(tmp_path, written, state, set())
    assert result.held == (gone,)
    assert gone not in result.rules


def test_each_app_webhook_records_the_text_the_ecowitt_templates_make() -> None:
    """The recorded title and message come from the template, not Grafana's defaults."""
    parsed = parse(files.contact_points_yaml("http://ecowitt:2552/api/notifications", "/run/t"))
    for cp in parsed["contactPoints"]:
        settings = cp["receivers"][0]["settings"]
        assert settings["title"] == '{{ template "ecowitt.title" . }}'
        assert settings["message"] == '{{ template "ecowitt.body" . }}'
