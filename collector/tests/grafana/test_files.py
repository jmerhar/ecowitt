"""The provisioning files: one per rule, written atomically, and deleted through deleteRules."""

from __future__ import annotations

import contextlib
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


def remove_by_hand(directory: Path, uid: str) -> None:
    """What an operator does to release a held rule: remove its deletion file."""
    (directory / files.deletion(uid)[0]).unlink()


def assert_never_both(directory: Path) -> None:
    """No uid has a rule file and a deletion file at the same time: Grafana would delete it."""
    names = {p.name for p in directory.glob("ecowitt-*.yaml")}
    for name in names:
        if name.startswith(files.DELETE_PREFIX):
            assert name[len(files.DELETE_PREFIX) : -len(".yaml")] + ".yaml" not in names, name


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
    result = files.sync(tmp_path, written, tmp_path / "state.json")

    names = sorted(p.name for p in tmp_path.iterdir())
    assert set(written) <= set(names)
    assert not [n for n in names if n.endswith(".tmp")]
    assert result.deletions == () and result.held == ()
    assert_never_both(tmp_path)


def test_a_removed_rule_loses_its_rule_file_and_gains_a_deletion_file(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    written = all_files()
    files.sync(tmp_path, written, state)

    gone = next(iter(written))
    result = files.sync(tmp_path, {k: v for k, v in written.items() if k != gone}, state)

    uid = uid_of(gone)
    assert not (tmp_path / gone).exists()
    assert result.deletions == (files.DELETE_PREFIX + uid + ".yaml",)
    assert parse((tmp_path / result.deletions[0]).read_text()) == {
        "apiVersion": 1,
        "deleteRules": [{"orgId": 1, "uid": uid}],
    }
    assert_never_both(tmp_path)


def test_a_deletion_file_is_never_removed_by_the_station(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    written = all_files()
    files.sync(tmp_path, written, state)
    gone = next(iter(written))
    smaller = {k: v for k, v in written.items() if k != gone}
    files.sync(tmp_path, smaller, state)

    deletion = tmp_path / files.deletion(uid_of(gone))[0]
    for _ in range(3):
        files.sync(tmp_path, smaller, state)
        assert deletion.exists()


def test_a_rule_re_added_while_its_deletion_is_pending_is_held_back(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    written = all_files()
    files.sync(tmp_path, written, state)
    gone = next(iter(written))
    files.sync(tmp_path, {k: v for k, v in written.items() if k != gone}, state)

    result = files.sync(tmp_path, written, state)

    assert result.held == (gone,)
    assert gone not in result.rules
    assert not (tmp_path / gone).exists()
    assert_never_both(tmp_path)


def test_removing_the_deletion_file_by_hand_releases_the_rule(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    written = all_files()
    files.sync(tmp_path, written, state)
    gone = next(iter(written))
    files.sync(tmp_path, {k: v for k, v in written.items() if k != gone}, state)
    remove_by_hand(tmp_path, uid_of(gone))

    result = files.sync(tmp_path, written, state)

    assert result.held == ()
    assert (tmp_path / gone).exists()
    assert result.deletions == ()
    assert_never_both(tmp_path)


def test_a_rule_file_left_beside_a_pending_deletion_is_removed(tmp_path: Path) -> None:
    """Whatever state the directory is in, a deletion never sits beside its rule file."""
    state = tmp_path / "state.json"
    written = all_files()
    files.sync(tmp_path, written, state)
    gone = next(iter(written))
    smaller = {k: v for k, v in written.items() if k != gone}
    files.sync(tmp_path, smaller, state)
    (tmp_path / gone).write_text("left over", encoding="utf-8")

    files.sync(tmp_path, smaller, state)

    assert not (tmp_path / gone).exists()
    assert (tmp_path / files.deletion(uid_of(gone))[0]).exists()
    assert_never_both(tmp_path)


@pytest.mark.parametrize(
    "sequence",
    [
        ["written", "smaller", "written"],
        ["written", "smaller", "smaller", "written"],
        ["written", "smaller"],
    ],
)
@pytest.mark.parametrize("crash_at", range(1, 40))
def test_a_crash_at_any_write_or_unlink_never_leaves_a_rule_beside_its_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash_at: int, sequence: list[str]
) -> None:
    """Interrupt a run at each write or removal in turn, then run the sequence on: no state of
    the directory may hold a rule file and its deletion file together, and once the held rule
    is released by hand the next run writes it."""
    state = tmp_path / "state.json"
    written = all_files()
    gone = next(iter(written))
    smaller = {k: v for k, v in written.items() if k != gone}
    options = {"written": written, "smaller": smaller}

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
    for item in sequence:
        with contextlib.suppress(OSError):
            files.sync(tmp_path, options[item], state)
        assert_never_both(tmp_path)

    monkeypatch.setattr(files, "atomic", real_atomic)
    monkeypatch.setattr(Path, "unlink", real_unlink)
    files.sync(tmp_path, written, state)
    assert_never_both(tmp_path)
    if (tmp_path / files.deletion(uid_of(gone))[0]).exists():
        remove_by_hand(tmp_path, uid_of(gone))
        files.sync(tmp_path, written, state)
    assert (tmp_path / gone).exists()
    assert_never_both(tmp_path)


def test_a_lost_state_file_is_rebuilt_from_the_directory(tmp_path: Path) -> None:
    """A lost state must not strand a rule file, nor let a pending deletion be re-added."""
    state = tmp_path / "state.json"
    written = all_files()
    files.sync(tmp_path, written, state)
    gone = next(iter(written))
    files.sync(tmp_path, {k: v for k, v in written.items() if k != gone}, state)
    state.unlink()

    result = files.sync(tmp_path, written, state)

    assert result.held == (gone,)
    assert not (tmp_path / gone).exists()
    assert_never_both(tmp_path)


@pytest.mark.parametrize(
    "content",
    ["[]", '{"rules": 5}', '{"rules": {"x": 1}}', "not json"],
)
def test_a_malformed_state_file_is_rebuilt_not_trusted(tmp_path: Path, content: str) -> None:
    state = tmp_path / "state.json"
    state.write_text(content, encoding="utf-8")
    result = files.sync(tmp_path, all_files(), state)
    assert result.deletions == () and result.held == ()
    assert files.State.load(state, tmp_path).rules


def test_pending_deletions_are_the_uids_with_a_deletion_file(tmp_path: Path) -> None:
    assert files.pending_deletions(tmp_path / "absent") == set()
    (tmp_path / "ecowitt-delete-damp.yaml").write_text("x", encoding="utf-8")
    assert files.pending_deletions(tmp_path) == {"damp"}


def test_files_are_readable_by_other_accounts(tmp_path: Path) -> None:
    files.sync(tmp_path, all_files(), tmp_path / "state.json")
    for path in tmp_path.glob("ecowitt-*.yaml"):
        assert path.stat().st_mode & 0o777 == 0o644


def test_a_failed_atomic_write_removes_its_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_replace(_src: str, _dst: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(files.os, "replace", broken_replace)
    with pytest.raises(OSError, match="disk full"):
        files.atomic(tmp_path / "ecowitt-x.yaml", "text")
    assert list(tmp_path.iterdir()) == []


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
    state = tmp_path / "state.json"
    files.sync(tmp_path, written, state)
    gone = next(iter(written))
    files.sync(tmp_path, {k: v for k, v in written.items() if k != gone}, state)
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
    assert "glsa_" not in text


def test_each_app_webhook_records_the_text_the_ecowitt_templates_make() -> None:
    """The recorded title and message come from the template, not Grafana's defaults."""
    parsed = parse(files.contact_points_yaml("http://ecowitt:2552/api/notifications", "/run/t"))
    for cp in parsed["contactPoints"]:
        settings = cp["receivers"][0]["settings"]
        assert settings["title"] == '{{ template "ecowitt.title" . }}'
        assert settings["message"] == '{{ template "ecowitt.body" . }}'


def test_the_dashboard_json_reads_the_named_data_source() -> None:
    dashboard = files.dashboard_json(Units(), "other-influx")
    assert dashboard["uid"] == "ecowitt-weather"
    assert dashboard["id"] is None
    sources = [v for v in dashboard["templating"]["list"] if v["type"] == "datasource"]
    assert sources and all(v["current"]["value"] == "other-influx" for v in sources)


def test_each_rule_file_names_its_own_group() -> None:
    """The group in each rule file is named as the file is."""
    for name, text in all_files().items():
        assert yaml.safe_load(text)["groups"][0]["name"] == uid_of(name)


def test_a_missing_directory_has_no_rules_to_recover(tmp_path: Path) -> None:
    state = files.State.load(tmp_path / "state.json", tmp_path / "absent")
    assert state.rules == {}
