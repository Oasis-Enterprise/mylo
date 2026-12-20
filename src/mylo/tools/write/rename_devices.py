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

"""``rename_devices`` — set a device's name in the device registry.

This is the name shown in Settings → Devices. HA stores it as
``name_by_user``; the integration's own name (``name``) is untouched, so
passing ``new_name=None`` restores it.

Renaming a device does not change any entity_id. It does change how some
entities are *displayed*: an entity with ``has_entity_name`` and no
name override of its own is shown as "<device name> <entity name>". The
dry-run lists those entities so the user sees every on-screen name that
moves before approving.

Pure websocket (``config/device_registry/update``), immediate, no reload.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from mylo.ha.registries import DeviceEntry, EntityEntry
from mylo.ha.ws_client import CommandError
from mylo.tools.base import Tier, ToolDefinition, ToolResult
from mylo.tools.context import ToolContext
from mylo.tools.registry import register


class DeviceRename(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device: str = Field(description="Device id, or the device's current name.")
    new_name: str | None = Field(
        description="New device name. null restores the name the integration gave it.",
    )


class RenameDevicesParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    renames: list[DeviceRename] = Field(min_length=1)
    dry_run: bool = Field(default=True)


async def handler(params: RenameDevicesParams, ctx: ToolContext) -> ToolResult:
    planned: list[tuple[DeviceEntry, str | None]] = []
    for entry in params.renames:
        resolved = _resolve_device(ctx, entry.device)
        if isinstance(resolved, ToolResult):
            return resolved
        new_name = entry.new_name.strip() if entry.new_name is not None else None
        if new_name == "":
            return ToolResult.error(
                "missing_param",
                f"new_name for {entry.device!r} is blank — use null to restore the integration's name",
            )
        planned.append((resolved, new_name))

    preview: dict[str, Any] = {"renames": [_describe(ctx, d, n) for d, n in planned]}

    if params.dry_run:
        preview["preview"] = True
        return ToolResult.ok(preview)

    results: list[dict[str, Any]] = []
    for device, new_name in planned:
        try:
            await ctx.ws_client.send_command(
                "config/device_registry/update",
                write=True,
                device_id=device.id,
                name_by_user=new_name,
            )
            results.append({"device_id": device.id, "ok": True})
        except CommandError as exc:
            results.append(
                {"device_id": device.id, "ok": False, "error": f"{exc.code}: {exc.message}"}
            )

    envelope: dict[str, Any] = {**preview, "preview": False, "results": results}
    if not all(r["ok"] for r in results):
        return ToolResult.error(
            "partial_failure", "some device renames failed — see results", data=envelope
        )
    return ToolResult.ok(envelope)


def _resolve_device(ctx: ToolContext, ref: str) -> DeviceEntry | ToolResult:
    devices = ctx.registries.devices
    if ref in devices:
        return devices[ref]
    lower = ref.strip().lower()
    matches = [
        d for d in devices.values() if lower in {n.lower() for n in (d.name_by_user, d.name) if n}
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        return ToolResult.error(
            "ambiguous_device",
            f"{len(matches)} devices are named {ref!r} — pass the device id",
            data={"candidates": [_candidate(ctx, d) for d in matches]},
        )
    return ToolResult.error(
        "device_not_found",
        f"no device with id or name {ref!r}",
        data={"did_you_mean": _fuzzy_devices(ctx, ref)},
    )


def _describe(ctx: ToolContext, device: DeviceEntry, new_name: str | None) -> dict[str, Any]:
    after = new_name or device.name or device.id
    entities = [e for e in ctx.registries.entities.values() if e.device_id == device.id]
    follows = [e for e in entities if _follows_device_name(e)]
    clashes = [
        d.id
        for d in ctx.registries.devices.values()
        if d.id != device.id and d.display_name.lower() == after.lower()
    ]
    row: dict[str, Any] = {
        "device_id": device.id,
        "current_name": device.display_name,
        "new_name": after,
        "restores_integration_name": new_name is None,
        "area": _area_name(ctx, device.area_id),
        "entity_count": len(entities),
        "entities_whose_display_name_changes": [
            {
                "entity_id": e.entity_id,
                "before": _display(device.display_name, e),
                "after": _display(after, e),
            }
            for e in sorted(follows, key=lambda e: e.entity_id)
        ],
        "entity_ids_change": False,
    }
    if clashes:
        row["same_name_as_devices"] = clashes
    return row


def _follows_device_name(entity: EntityEntry) -> bool:
    return entity.has_entity_name and not entity.name


def _display(device_name: str, entity: EntityEntry) -> str:
    # Why: mirrors HA's has_entity_name rule — no original_name means the
    # entity is the device's main feature and shows the bare device name.
    if entity.original_name:
        return f"{device_name} {entity.original_name}"
    return device_name


def _area_name(ctx: ToolContext, area_id: str | None) -> str | None:
    if area_id is None:
        return None
    area = ctx.registries.areas.get(area_id)
    return area.name if area else area_id


def _candidate(ctx: ToolContext, d: DeviceEntry) -> dict[str, Any]:
    return {
        "device_id": d.id,
        "name": d.display_name,
        "area": _area_name(ctx, d.area_id),
        "model": d.model,
    }


def _fuzzy_devices(ctx: ToolContext, query: str) -> list[dict[str, Any]]:
    from rapidfuzz import fuzz, process

    by_name = {d.display_name: d for d in ctx.registries.devices.values()}
    results = process.extract(query, list(by_name), scorer=fuzz.WRatio, limit=5, score_cutoff=60.0)
    return [_candidate(ctx, by_name[name]) for name, _score, _idx in results]


TOOL = ToolDefinition(
    name="rename_devices",
    description=(
        "Set device names as shown in Settings → Devices (null restores the "
        "integration's name). Entity_ids never change. dry_run=true lists the "
        "entities whose displayed name follows the device name."
    ),
    params_model=RenameDevicesParams,
    tier=Tier.MODIFY,
    handler=handler,
)
register(TOOL)
