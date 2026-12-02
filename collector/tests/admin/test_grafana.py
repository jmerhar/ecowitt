"""The Grafana page: the provisioning settings, the files it offers, and the notifications setup."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
import yaml

from ecowitt.collector.admin import grafana
from ecowitt.collector.admin.stationconfig import ConfigDocument
from ecowitt.collector.grafana import files
from ecowitt.core.units import Units

from .conftest import Rig

FORM = {
    "alerts_dir": "/alerting",
    "dashboards_dir": "/dashboards",
    "folder": "Example",
    "datasource": "dg0px726187b4f",
    "webhook_url": "http://ecowitt:2552/api/notifications",
    "token_file": "/etc/grafana/ecowitt-recorder-token",
}


def zip_of(rig: Rig) -> zipfile.ZipFile:
    """The alert files download, opened."""
    response = rig.client.get("/grafana/ecowitt-provisioning.zip")
    assert response.status_code == 200
    return zipfile.ZipFile(io.BytesIO(response.content))


class TestSettings:
    def test_saving_the_settings_writes_them_into_the_configuration(self, rig: Rig) -> None:
        response = rig.post("/grafana/provisioning", FORM)

        assert response.status_code == 303
        saved = rig.store.document.provisioning
        assert saved is not None
        assert (saved.alerts_dir, saved.dashboards_dir, saved.folder) == (
            "/alerting",
            "/dashboards",
            "Example",
        )
        assert saved.datasource == "dg0px726187b4f"

    def test_blank_directories_turn_the_files_off_and_keep_the_other_settings(
        self, rig: Rig
    ) -> None:
        rig.post("/grafana/provisioning", FORM)
        rig.post("/grafana/provisioning", {**FORM, "alerts_dir": "", "dashboards_dir": ""})

        saved = rig.store.document.provisioning
        assert saved is not None
        assert saved.alerts_dir is None and saved.dashboards_dir is None
        assert saved.folder == "Example"

    def test_a_value_that_would_break_a_file_is_refused(self, rig: Rig) -> None:
        for field, value in (
            ("alerts_dir", "alerting"),
            ("token_file", "/etc/x}, $__file{/y"),
            ("webhook_url", "ftp://example/"),
            ("folder", "a\nb"),
        ):
            response = rig.post("/grafana/provisioning", {**FORM, field: value})
            assert response.status_code == 400, field
        assert rig.store.document.provisioning is None

    def test_a_data_source_uid_with_spaces_is_refused(self, rig: Rig) -> None:
        response = rig.post("/grafana/provisioning", {**FORM, "datasource": "my source"})
        assert response.status_code == 400
        assert rig.store.document.provisioning is None

    def test_a_configuration_saved_with_the_old_grafana_connection_still_loads(self) -> None:
        document = ConfigDocument.model_validate(
            {"grafana": {"url": "http://grafana:3000", "token": "t"}, "units": {"temperature": "c"}}
        )
        assert document.provisioning is None


class TestFiles:
    def test_nothing_is_offered_until_a_data_source_uid_is_set(self, rig: Rig) -> None:
        html = rig.client.get("/grafana").text
        assert "Download the alert files" not in html
        assert rig.client.get("/grafana/ecowitt-provisioning.zip").status_code == 404

    def test_the_zip_holds_the_files_the_station_writes(self, rig: Rig) -> None:
        rig.post("/grafana/provisioning", FORM)

        names = zip_of(rig).namelist()

        assert files.TEMPLATES_FILE in names and files.CONTACT_POINTS_FILE in names
        assert "ecowitt-airing.yaml" in names
        assert not any(name.startswith("ecowitt-delete-") for name in names)

    def test_each_rule_in_the_zip_is_in_the_configured_folder(self, rig: Rig) -> None:
        rig.post("/grafana/provisioning", FORM)
        archive = zip_of(rig)
        for name in archive.namelist():
            if (
                name.startswith("ecowitt-")
                and name.endswith(".yaml")
                and "contact" not in name
                and "templates" not in name
            ):
                assert yaml.safe_load(archive.read(name))["groups"][0]["folder"] == "Example"

    def test_the_zip_rules_read_the_configured_data_source(self, rig: Rig) -> None:
        rig.post("/grafana/provisioning", FORM)
        text = zip_of(rig).read("ecowitt-airing.yaml").decode()
        assert "dg0px726187b4f" in text

    def test_the_dashboard_downloads_as_the_file_the_station_writes(self, rig: Rig) -> None:
        rig.post("/grafana/provisioning", FORM)
        response = rig.client.get("/grafana/weather.json")
        assert response.status_code == 200
        assert response.json() == files.dashboard_json(Units(), "dg0px726187b4f")

    def test_an_unknown_file_is_not_found(self, rig: Rig) -> None:
        rig.post("/grafana/provisioning", FORM)
        assert rig.client.get("/grafana/alerts.json").status_code == 404
        assert rig.client.get("/grafana/rule-group.json").status_code == 404


class TestPage:
    def test_the_page_describes_the_three_steps(self, rig: Rig) -> None:
        html = rig.client.get("/grafana").text
        assert "Restart Grafana" in html and "Notifications" in html

    def test_the_page_has_no_push_or_connection_controls(self, rig: Rig) -> None:
        html = rig.client.get("/grafana").text
        assert "/grafana/push" not in html and "/grafana/connection" not in html
        assert "Test connection" not in html and "service-account" not in html.lower()

    def test_the_removed_routes_are_absent(self, rig: Rig) -> None:
        assert rig.post("/grafana/push", {}).status_code in (404, 405)
        assert rig.post("/grafana/connection", {"action": "save"}).status_code in (404, 405)


class TestRefusedSaves:
    def test_a_refused_provisioning_form_shows_the_grafana_page(self, rig: Rig) -> None:
        response = rig.post("/grafana/provisioning", {**FORM, "alerts_dir": "alerting"})

        assert response.status_code == 400
        assert "Save the settings" not in response.text
        assert 'action="/grafana/provisioning"' in response.text
        assert "must be an absolute path" in response.text


class TestRecordOrder:
    def test_a_rule_is_recorded_before_its_file_is_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A crash between the two leaves a rule file the record knows of, so a later removal
        deletes it."""
        state = tmp_path / "state.json"
        seen: list[tuple[str, bool]] = []
        real = files.atomic

        def spy(path: Path, text: str) -> None:
            if (
                path.name.endswith(".yaml")
                and path.name.startswith("ecowitt-")
                and not path.name.startswith("ecowitt-delete")
                and path.name not in ("ecowitt-templates.yaml", "ecowitt-contact-points.yaml")
            ):
                recorded = path.stem in files.State.load(state, tmp_path).rules
                seen.append((path.name, recorded))
            real(path, text)

        monkeypatch.setattr(files, "atomic", spy)
        files.sync(tmp_path, files.rule_files(files_document(), "Example"), state)

        assert seen and all(recorded for _, recorded in seen)


def files_document() -> dict[str, object]:
    """The alert rules for the default units, for the recording-order test."""
    return grafana.provisioning(Units(), "weather")


def test_the_page_links_to_grafanas_provisioning_documentation(rig: Rig) -> None:
    rig.post("/grafana/provisioning", FORM)
    html = rig.client.get("/grafana").text
    assert (
        "grafana.com/docs/grafana/latest/alerting/set-up/provision-alerting-resources/file-provisioning/"
        in html
    )
    assert "grafana.com/docs/grafana/latest/administration/provisioning/" in html
