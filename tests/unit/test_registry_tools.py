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

"""update_entities, modify_devices, floor actions, and the reference scan."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mylo.context.topology import build_topology, format_topology
from mylo.ha.registries import AreaEntry, DeviceEntry, EntityEntry, FloorEntry, Registries
from mylo.ha.ws_client import CommandError
from mylo.tools import registry as tool_registry
from mylo.tools.executor import execute
from mylo.tools.references import entity_terms, find_references
from tests.unit._helpers import make_ctx


class _FakeClient:
    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.responses: dict[str, Any] = {
            "lovelace/dashboards/list": [],
            "lovelace/config": {"views": []},
            **(responses or {}),
        }

    async def send_command(self, type_: str, **kwargs: Any) -> Any:
        self.calls.append((type_, kwargs))
        val = self.responses.get(type_, {})
        if isinstance(val, Exception):
            raise val
        return val(**kwargs) if callable(val) else val

    def writes(self) -> list[tuple[str, dict[str, Any]]]:
        return [(t, k) for t, k in self.calls if k.get("write")]


def _registries() -> Registries:
    reg = Registries()
    reg.floors = {
        "ground": FloorEntry.from_raw({"floor_id": "ground", "name": "Ground", "level": 0}),
        "basement": FloorEntry.from_raw({"floor_id": "basement", "name": "Basement", "level": -1}),
    }
    reg.areas = {
        "kitchen": AreaEntry.from_raw(
            {"area_id": "kitchen", "name": "Kitchen", "floor_id": "ground"}
        ),
        "laundry": AreaEntry.from_raw({"area_id": "laundry", "name": "Laundry"}),
    }
    reg.devices = {
        "dev_plug": DeviceEntry.from_raw(
            {
                "id": "dev_plug",
                "name": "Dryer Plug",
                "area_id": "laundry",
                "config_entries": ["ce_zha"],
            }
        ),
        "dev_cloud": DeviceEntry.from_raw(
            {"id": "dev_cloud", "name": "Cloud Lamp", "config_entries": ["ce_cloud"]}
        ),
    }
    reg.entities = {
        "sensor.dryer_power": EntityEntry.from_raw(
            {"entity_id": "sensor.dryer_power", "device_id": "dev_plug", "area_id": "laundry"}
        ),
        "switch.dryer_plug": EntityEntry.from_raw(
            {"entity_id": "switch.dryer_plug", "device_id": "dev_plug", "icon": "mdi:power"}
        ),
        "light.cloud_lamp": EntityEntry.from_raw(
            {
                "entity_id": "light.cloud_lamp",
                "device_id": "dev_cloud",
                "disabled_by": "integration",
            }
        ),
    }
    return reg


_ENTRIES = [
    {"entry_id": "ce_zha", "domain": "zha", "title": "Zigbee", "supports_remove_device": True},
    {
        "entry_id": "ce_cloud",
        "domain": "cloudy",
        "title": "Cloudy",
        "supports_remove_device": False,
    },
]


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


# ─── update_entities ────────────────────────────────────────────────────────


async def test_update_preview_shows_before_after(tmp_path: Path) -> None:
    client = _FakeClient()
    result = await execute(
        "update_entities",
        {
            "changes": [
                {"entity_id": "switch.dryer_plug", "visible": False, "reset_icon": True},
                {"entity_id": "light.cloud_lamp", "enabled": True},
            ],
            "dry_run": True,
        },
        _ctx(tmp_path, client),
    )
    assert result.status == "ok", result
    assert client.writes() == []
    plug, lamp = result.data["entities"]
    assert plug["changes"] == {
        "visible": {"before": True, "after": False},
        "icon": {"before": "mdi:power", "after": None},
    }
    assert lamp["changes"]["enabled"] == {
        "before": False,
        "after": True,
        "disabled_by": "integration",
    }
    assert "_update" not in plug


async def test_update_requires_a_change(tmp_path: Path) -> None:
    result = await execute(
        "update_entities",
        {"changes": [{"entity_id": "switch.dryer_plug", "enabled": None}], "dry_run": True},
        _ctx(tmp_path, _FakeClient()),
    )
    assert result.error_code == "missing_param"


async def test_display_precision_is_sensor_only(tmp_path: Path) -> None:
    result = await execute(
        "update_entities",
        {"changes": [{"entity_id": "switch.dryer_plug", "display_precision": 1}], "dry_run": True},
        _ctx(tmp_path, _FakeClient()),
    )
    assert result.error_code == "invalid_param"


async def test_null_fields_mean_no_change(tmp_path: Path) -> None:
    # Models often send null for untouched fields; that must not reset anything.
    client = _FakeClient()
    result = await execute(
        "update_entities",
        {
            "changes": [
                {
                    "entity_id": "switch.dryer_plug",
                    "visible": False,
                    "enabled": None,
                    "icon": None,
                    "display_precision": None,
                    "exposed_to_assist": None,
                }
            ],
            "dry_run": True,
        },
        _ctx(tmp_path, client),
    )
    assert result.status == "ok", result
    assert result.data["entities"][0]["changes"] == {"visible": {"before": True, "after": False}}


async def test_reset_display_precision_drops_the_key(tmp_path: Path) -> None:
    client = _FakeClient(
        {
            "config/entity_registry/get": {
                "options": {"sensor": {"unit_of_measurement": "kW", "display_precision": 3}}
            }
        }
    )
    await execute(
        "update_entities",
        {
            "changes": [{"entity_id": "sensor.dryer_power", "reset_display_precision": True}],
            "dry_run": False,
        },
        _ctx(tmp_path, client, approved=True),
    )
    assert client.writes()[0][1]["options"] == {"unit_of_measurement": "kW"}


async def test_bad_icon_rejected(tmp_path: Path) -> None:
    result = await execute(
        "update_entities",
        {"changes": [{"entity_id": "switch.dryer_plug", "icon": "lamp"}], "dry_run": True},
        _ctx(tmp_path, _FakeClient()),
    )
    assert result.error_code == "invalid_param"


async def test_display_precision_merges_existing_sensor_options(tmp_path: Path) -> None:
    client = _FakeClient(
        {
            "config/entity_registry/get": {
                "aliases": [],
                "options": {"sensor": {"unit_of_measurement": "kW", "display_precision": 3}},
            }
        }
    )
    result = await execute(
        "update_entities",
        {
            "changes": [{"entity_id": "sensor.dryer_power", "display_precision": 1}],
            "dry_run": False,
        },
        _ctx(tmp_path, client, approved=True),
    )
    assert result.status == "ok", result
    assert client.writes() == [
        (
            "config/entity_registry/update",
            {
                "write": True,
                "entity_id": "sensor.dryer_power",
                "options_domain": "sensor",
                "options": {"unit_of_measurement": "kW", "display_precision": 1},
            },
        )
    ]


async def test_aliases_add_and_remove_keep_the_rest(tmp_path: Path) -> None:
    client = _FakeClient(
        {"config/entity_registry/get": {"aliases": ["Dryer", "Laundry plug"], "options": {}}}
    )
    result = await execute(
        "update_entities",
        {
            "changes": [
                {
                    "entity_id": "switch.dryer_plug",
                    "add_aliases": ["Tumble dryer", "dryer"],
                    "remove_aliases": ["laundry PLUG"],
                }
            ],
            "dry_run": True,
        },
        _ctx(tmp_path, client),
    )
    assert result.data["entities"][0]["changes"]["aliases"] == {
        "before": ["Dryer", "Laundry plug"],
        "after": ["Dryer", "Tumble dryer"],
    }


async def test_disable_lists_references_and_passes_reload_notice(tmp_path: Path) -> None:
    (tmp_path / "automations.yaml").write_text(
        "- trigger: {entity_id: sensor.dryer_power}\n- x: sensor.dryer_power_total\n"
    )
    client = _FakeClient({"config/entity_registry/update": {"reload_delay": 30}})
    result = await execute(
        "update_entities",
        {"changes": [{"entity_id": "sensor.dryer_power", "enabled": False}], "dry_run": False},
        _ctx(tmp_path, client, approved=True),
    )
    assert result.status == "ok", result
    refs = result.data["references_to_disabled_entities"]["sensor.dryer_power"]
    assert refs == [{"type": "yaml_file", "path": "automations.yaml", "occurrences": 1}]
    assert result.data["results"][0]["reload_delay_seconds"] == 30
    assert client.writes()[0][1]["disabled_by"] == "user"


async def test_expose_to_assist(tmp_path: Path) -> None:
    client = _FakeClient(
        {
            # HA lists only entities exposed somewhere; the plug is absent.
            "homeassistant/expose_entity/list": {
                "exposed_entities": {"light.cloud_lamp": {"conversation": True}}
            }
        }
    )
    ctx = _ctx(tmp_path, client, approved=True)
    preview = await execute(
        "update_entities",
        {
            "changes": [{"entity_id": "switch.dryer_plug", "exposed_to_assist": True}],
            "dry_run": True,
        },
        ctx,
    )
    assert preview.data["entities"][0]["changes"]["exposed_to_assist"] == {
        "before": False,
        "after": True,
    }
    await execute(
        "update_entities",
        {
            "changes": [{"entity_id": "switch.dryer_plug", "exposed_to_assist": True}],
            "dry_run": False,
        },
        ctx,
    )
    assert client.writes() == [
        (
            "homeassistant/expose_entity",
            {
                "write": True,
                "assistants": ["conversation"],
                "entity_ids": ["switch.dryer_plug"],
                "should_expose": True,
            },
        )
    ]


async def test_failed_step_is_named(tmp_path: Path) -> None:
    client = _FakeClient({"homeassistant/expose_entity": CommandError("unknown_command", "nope")})
    result = await execute(
        "update_entities",
        {
            "changes": [
                {"entity_id": "switch.dryer_plug", "visible": False, "exposed_to_assist": False}
            ],
            "dry_run": False,
        },
        _ctx(tmp_path, client, approved=True),
    )
    assert result.error_code == "partial_failure"
    assert result.data["results"][0]["failed_step"] == "assist exposure"


# ─── modify_devices ─────────────────────────────────────────────────────────


async def test_disable_device_preview_and_apply(tmp_path: Path) -> None:
    client = _FakeClient({"config_entries/get": _ENTRIES})
    ctx = _ctx(tmp_path, client, approved=True)
    preview = await execute(
        "modify_devices", {"action": "disable", "devices": ["Dryer Plug"], "dry_run": True}, ctx
    )
    assert preview.status == "ok", preview
    row = preview.data["devices"][0]
    assert row["entities"] == ["sensor.dryer_power", "switch.dryer_plug"]
    assert row["integrations"] == ["Zigbee"]
    await execute(
        "modify_devices", {"action": "disable", "devices": ["Dryer Plug"], "dry_run": False}, ctx
    )
    assert client.writes() == [
        (
            "config/device_registry/update",
            {"write": True, "device_id": "dev_plug", "disabled_by": "user"},
        )
    ]


async def test_remove_blocked_when_integration_cannot(tmp_path: Path) -> None:
    client = _FakeClient({"config_entries/get": _ENTRIES})
    result = await execute(
        "modify_devices",
        {"action": "remove", "devices": ["dev_cloud"], "dry_run": True},
        _ctx(tmp_path, client),
    )
    assert result.error_code == "not_supported"
    assert client.writes() == []


async def test_remove_refused_when_support_unknown(tmp_path: Path) -> None:
    client = _FakeClient({"config_entries/get": CommandError("unknown_command", "nope")})
    result = await execute(
        "modify_devices",
        {"action": "remove", "devices": ["dev_plug"], "dry_run": True},
        _ctx(tmp_path, client),
    )
    assert result.error_code == "not_supported"


async def test_remove_falls_back_on_older_ha(tmp_path: Path) -> None:
    client = _FakeClient(
        {
            "config_entries/get": _ENTRIES,
            "config/device_registry/remove": CommandError("unknown_command", "Unknown command."),
        }
    )
    result = await execute(
        "modify_devices",
        {"action": "remove", "devices": ["dev_plug"], "dry_run": False},
        _ctx(tmp_path, client, approved=True),
    )
    assert result.status == "ok", result
    assert [t for t, _ in client.writes()] == [
        "config/device_registry/remove",
        "config/device_registry/remove_config_entry",
    ]


async def test_remove_supported_device(tmp_path: Path) -> None:
    client = _FakeClient({"config_entries/get": _ENTRIES})
    ctx = _ctx(tmp_path, client, approved=True)
    preview = await execute(
        "modify_devices", {"action": "remove", "devices": ["dev_plug"], "dry_run": True}, ctx
    )
    assert preview.data["irreversible"] is True
    assert preview.data["devices"][0]["removable"] is True
    await execute(
        "modify_devices", {"action": "remove", "devices": ["dev_plug"], "dry_run": False}, ctx
    )
    assert client.writes() == [
        ("config/device_registry/remove", {"write": True, "device_id": "dev_plug"})
    ]


# ─── floors (modify_areas) ──────────────────────────────────────────────────


async def test_list_floors_needs_no_approval(tmp_path: Path) -> None:
    result = await execute("modify_areas", {"action": "list_floors"}, _ctx(tmp_path, _FakeClient()))
    assert result.status == "ok", result
    assert [f["name"] for f in result.data["floors"]] == ["Basement", "Ground"]
    assert result.data["floors"][1]["areas"] == ["Kitchen"]
    assert result.data["areas_without_floor"] == ["Laundry"]


async def test_assign_floor_by_names(tmp_path: Path) -> None:
    client = _FakeClient()
    result = await execute(
        "modify_areas",
        {"action": "assign_floor", "floor": "basement", "target_ids": ["Laundry"]},
        _ctx(tmp_path, client, approved=True),
    )
    assert result.status == "ok", result
    assert client.writes() == [
        (
            "config/area_registry/update",
            {"write": True, "area_id": "laundry", "floor_id": "basement"},
        )
    ]


async def test_unknown_floor_lists_floors(tmp_path: Path) -> None:
    result = await execute(
        "modify_areas",
        {"action": "delete_floor", "floor": "Attic"},
        _ctx(tmp_path, _FakeClient(), approved=True),
    )
    assert result.error_code == "floor_not_found"
    assert {f["name"] for f in result.data["floors"]} == {"Ground", "Basement"}


async def test_create_floor_with_level(tmp_path: Path) -> None:
    client = _FakeClient({"config/floor_registry/create": {"floor_id": "attic"}})
    result = await execute(
        "modify_areas",
        {"action": "create_floor", "new_name": "Attic", "level": 2},
        _ctx(tmp_path, client, approved=True),
    )
    assert result.data["floor_id"] == "attic"
    assert client.writes()[0][1] == {"write": True, "name": "Attic", "level": 2}


# ─── references + topology ──────────────────────────────────────────────────


async def test_references_match_whole_ids_across_sources(tmp_path: Path) -> None:
    (tmp_path / "packages").mkdir()
    (tmp_path / "packages" / "laundry.yaml").write_text("entity_id: switch.dryer_plug\n")
    (tmp_path / "scripts.yaml").write_text("x: switch.dryer_plug_led\n")
    client = _FakeClient(
        {
            "lovelace/dashboards/list": [{"url_path": "home"}, {"url_path": "yaml-one"}],
            "lovelace/config": lambda url_path: (
                {"cards": [{"entity": "switch.dryer_plug"}]}
                if url_path == "home"
                else (_ for _ in ()).throw(CommandError("config_not_found", "yaml mode"))
                if url_path == "yaml-one"
                else {"views": []}
            ),
        }
    )
    refs = await find_references(_ctx(tmp_path, client), {"switch.dryer_plug": "switch.dryer_plug"})
    assert refs["found"] == {
        "switch.dryer_plug": [
            {"type": "yaml_file", "path": "packages/laundry.yaml", "occurrences": 1},
            {"type": "dashboard", "dashboard": "home", "occurrences": 1},
        ]
    }
    assert refs["scanned"] == [
        "scripts.yaml",
        "packages/laundry.yaml",
        "dashboard:default",
        "dashboard:home",
    ]


async def test_references_find_ui_device_triggers_and_templates(tmp_path: Path) -> None:
    reg = _registries()
    reg.entities["switch.dryer_plug"] = EntityEntry.from_raw(
        {"entity_id": "switch.dryer_plug", "device_id": "dev_plug", "id": "a1b2c3"}
    )
    (tmp_path / "automations.yaml").write_text(
        "- triggers: [{device_id: dev_plug, entity_id: a1b2c3, type: turned_on}]\n"
        "- value_template: '{{ states.switch.dryer_plug.state }}'\n"
        "- entity_id: binary_switch.dryer_plug\n"
    )
    ctx = make_ctx(ws_client=_FakeClient(), registries=reg, tmp_path=tmp_path)
    terms = entity_terms(ctx, ["switch.dryer_plug"])
    terms["dev_plug"] = "device: Dryer Plug"
    refs = await find_references(ctx, terms)
    assert refs["found"] == {
        "switch.dryer_plug": [{"type": "yaml_file", "path": "automations.yaml", "occurrences": 2}],
        "device: Dryer Plug": [{"type": "yaml_file", "path": "automations.yaml", "occurrences": 1}],
    }


def test_topology_shows_area_floor() -> None:
    reg = _registries()
    reg.areas["laundry"] = AreaEntry.from_raw(
        {"area_id": "laundry", "name": "Laundry", "floor_id": "basement"}
    )
    text = format_topology(build_topology(reg))
    assert "  Laundry:\n    floor: Basement\n" in text
