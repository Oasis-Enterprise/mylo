# Copyright 2026 Maxwell Monson / Oasis Enterprise LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""rename_devices — device registry names (Settings → Devices)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mylo.ha.registries import AreaEntry, DeviceEntry, EntityEntry, Registries
from mylo.ha.ws_client import CommandError
from mylo.tools import registry as tool_registry
from mylo.tools.executor import execute
from tests.unit._helpers import make_ctx


class _FakeClient:
    def __init__(self, fail_for: str | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._fail_for = fail_for

    async def send_command(self, type_: str, **kwargs: Any) -> Any:
        self.calls.append((type_, kwargs))
        if self._fail_for and kwargs.get("device_id") == self._fail_for:
            raise CommandError("not_found", "Device not found")
        return {}


def _registries() -> Registries:
    reg = Registries()
    reg.areas = {
        "entryway": AreaEntry.from_raw({"area_id": "entryway", "name": "Entryway"}),
    }
    reg.devices = {
        "dev_motion": DeviceEntry.from_raw(
            {
                "id": "dev_motion",
                "name": "Aqara Motion P1",
                "name_by_user": "Entryway Motion Sensor",
                "area_id": "entryway",
            }
        ),
        "dev_plug_a": DeviceEntry.from_raw({"id": "dev_plug_a", "name": "Smart Plug"}),
        "dev_plug_b": DeviceEntry.from_raw({"id": "dev_plug_b", "name": "Smart Plug"}),
    }
    reg.entities = {
        # Main feature: shown as the bare device name.
        "binary_sensor.entryway_motion": EntityEntry.from_raw(
            {
                "entity_id": "binary_sensor.entryway_motion",
                "device_id": "dev_motion",
                "has_entity_name": True,
                "original_name": None,
            }
        ),
        # Shown as "<device> Illuminance".
        "sensor.entryway_motion_illuminance": EntityEntry.from_raw(
            {
                "entity_id": "sensor.entryway_motion_illuminance",
                "device_id": "dev_motion",
                "has_entity_name": True,
                "original_name": "Illuminance",
            }
        ),
        # User override — does not follow the device name.
        "sensor.entryway_motion_battery": EntityEntry.from_raw(
            {
                "entity_id": "sensor.entryway_motion_battery",
                "device_id": "dev_motion",
                "has_entity_name": True,
                "original_name": "Battery",
                "name": "Hall sensor battery",
            }
        ),
    }
    return reg


@pytest.fixture(autouse=True)
def _load_tools():
    tool_registry._reset_for_tests()
    tool_registry.load_all()
    yield
    tool_registry._reset_for_tests()


def _ctx(tmp_path: Path, client: _FakeClient, *, approved: bool = False):
    return make_ctx(
        ws_client=client, registries=_registries(), tmp_path=tmp_path, user_approved=approved
    )


async def test_dry_run_previews_without_writing(tmp_path: Path) -> None:
    client = _FakeClient()
    result = await execute(
        "rename_devices",
        {
            "renames": [{"device": "dev_motion", "new_name": "Basement Motion Sensor"}],
            "dry_run": True,
        },
        _ctx(tmp_path, client),
    )
    assert result.status == "ok", result
    assert client.calls == []
    row = result.data["renames"][0]
    assert result.data["preview"] is True
    assert row["current_name"] == "Entryway Motion Sensor"
    assert row["new_name"] == "Basement Motion Sensor"
    assert row["area"] == "Entryway"
    assert row["entity_count"] == 3
    assert row["entity_ids_change"] is False
    assert row["entities_whose_display_name_changes"] == [
        {
            "entity_id": "binary_sensor.entryway_motion",
            "before": "Entryway Motion Sensor",
            "after": "Basement Motion Sensor",
        },
        {
            "entity_id": "sensor.entryway_motion_illuminance",
            "before": "Entryway Motion Sensor Illuminance",
            "after": "Basement Motion Sensor Illuminance",
        },
    ]


async def test_resolves_device_by_current_name(tmp_path: Path) -> None:
    result = await execute(
        "rename_devices",
        {
            "renames": [{"device": "entryway motion sensor", "new_name": "Basement Motion"}],
            "dry_run": True,
        },
        _ctx(tmp_path, _FakeClient()),
    )
    assert result.status == "ok", result
    assert result.data["renames"][0]["device_id"] == "dev_motion"


async def test_ambiguous_name_lists_candidates(tmp_path: Path) -> None:
    result = await execute(
        "rename_devices",
        {"renames": [{"device": "Smart Plug", "new_name": "Lamp Plug"}], "dry_run": True},
        _ctx(tmp_path, _FakeClient()),
    )
    assert result.status == "error"
    assert result.error_code == "ambiguous_device"
    ids = {c["device_id"] for c in result.data["candidates"]}
    assert ids == {"dev_plug_a", "dev_plug_b"}


async def test_unknown_device_suggests(tmp_path: Path) -> None:
    result = await execute(
        "rename_devices",
        {"renames": [{"device": "Entryway Motion Sensr", "new_name": "X"}], "dry_run": True},
        _ctx(tmp_path, _FakeClient()),
    )
    assert result.error_code == "device_not_found"
    assert result.data["did_you_mean"][0]["device_id"] == "dev_motion"


async def test_blank_name_rejected(tmp_path: Path) -> None:
    result = await execute(
        "rename_devices",
        {"renames": [{"device": "dev_motion", "new_name": "  "}], "dry_run": True},
        _ctx(tmp_path, _FakeClient()),
    )
    assert result.error_code == "missing_param"


async def test_null_restores_integration_name(tmp_path: Path) -> None:
    result = await execute(
        "rename_devices",
        {"renames": [{"device": "dev_motion", "new_name": None}], "dry_run": True},
        _ctx(tmp_path, _FakeClient()),
    )
    row = result.data["renames"][0]
    assert row["new_name"] == "Aqara Motion P1"
    assert row["restores_integration_name"] is True


async def test_name_clash_is_flagged(tmp_path: Path) -> None:
    result = await execute(
        "rename_devices",
        {"renames": [{"device": "dev_motion", "new_name": "smart plug"}], "dry_run": True},
        _ctx(tmp_path, _FakeClient()),
    )
    assert result.data["renames"][0]["same_name_as_devices"] == ["dev_plug_a", "dev_plug_b"]


async def test_apply_without_approval_is_gated(tmp_path: Path) -> None:
    client = _FakeClient()
    result = await execute(
        "rename_devices",
        {"renames": [{"device": "dev_motion", "new_name": "Basement Motion"}], "dry_run": False},
        _ctx(tmp_path, client),
    )
    assert result.status == "error"
    assert client.calls == []


async def test_apply_writes_name_by_user(tmp_path: Path) -> None:
    client = _FakeClient()
    result = await execute(
        "rename_devices",
        {
            "renames": [
                {"device": "dev_motion", "new_name": "Basement Motion Sensor"},
                {"device": "dev_plug_a", "new_name": None},
            ],
            "dry_run": False,
        },
        _ctx(tmp_path, client, approved=True),
    )
    assert result.status == "ok", result
    assert client.calls == [
        (
            "config/device_registry/update",
            {"write": True, "device_id": "dev_motion", "name_by_user": "Basement Motion Sensor"},
        ),
        (
            "config/device_registry/update",
            {"write": True, "device_id": "dev_plug_a", "name_by_user": None},
        ),
    ]
    assert result.data["preview"] is False


async def test_apply_reports_partial_failure(tmp_path: Path) -> None:
    client = _FakeClient(fail_for="dev_plug_a")
    result = await execute(
        "rename_devices",
        {
            "renames": [
                {"device": "dev_motion", "new_name": "Basement Motion Sensor"},
                {"device": "dev_plug_a", "new_name": "Lamp Plug"},
            ],
            "dry_run": False,
        },
        _ctx(tmp_path, client, approved=True),
    )
    assert result.error_code == "partial_failure"
    assert [r["ok"] for r in result.data["results"]] == [True, False]
