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

"""``modify_devices`` — disable, enable, or remove devices.

* disable / enable — ``config/device_registry/update`` with
  ``disabled_by``. Disabling a device disables all its entities and HA
  reloads the integration; nothing is deleted.
* remove — ``config/device_registry/remove``; HA before that command
  existed gets ``config/device_registry/remove_config_entry`` per config
  entry (deprecated, gone in 2027.9). Irreversible. Offered only when
  every config entry of the device says ``supports_remove_device`` —
  if HA can't tell us, removal is refused rather than attempted. For
  Zigbee / Z-Wave the integration may also unpair the device.

The dry-run lists the device's entities and every automation, script,
scene, package and dashboard that uses the device or its entities
(including UI-built device triggers, which reference hex ids), since
those go unavailable (disable) or dangle (remove).
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from mylo.ha.registries import DeviceEntry
from mylo.ha.ws_client import CommandError, CommandTimeout
from mylo.tools.base import Tier, ToolDefinition, ToolResult
from mylo.tools.context import ToolContext
from mylo.tools.lookup import area_name, resolve_device
from mylo.tools.references import entity_terms, find_references
from mylo.tools.registry import register

Action = Literal["disable", "enable", "remove"]


class ModifyDevicesParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Action
    devices: list[str] = Field(min_length=1, description="Device ids or current names.")
    dry_run: bool = Field(default=True)


async def handler(params: ModifyDevicesParams, ctx: ToolContext) -> ToolResult:
    devices: list[DeviceEntry] = []
    for ref in params.devices:
        resolved = resolve_device(ctx, ref)
        if isinstance(resolved, ToolResult):
            return resolved
        if resolved.id not in {d.id for d in devices}:
            devices.append(resolved)

    entries = await _config_entries(ctx)
    if params.action == "remove":
        blocked = [d for d in devices if _removable(d, entries) is not True]
        if blocked:
            return ToolResult.error(
                "not_supported",
                "can't confirm the integration allows deleting "
                + ", ".join(repr(d.display_name) for d in blocked)
                + " — disable it instead, or remove it in the integration itself",
                data={"devices": [_describe(ctx, d, entries) for d in blocked]},
            )

    rows = [_describe(ctx, d, entries) for d in devices]
    preview: dict[str, Any] = {"action": params.action, "devices": rows}
    if params.action in ("disable", "remove"):
        terms = entity_terms(ctx, [eid for row in rows for eid in row["entities"]])
        for d in devices:
            terms[d.id] = f"device: {d.display_name}"
        refs = await find_references(ctx, terms)
        preview["references"] = refs["found"]
        preview["references_scanned"] = refs["scanned"]
    if params.action == "remove":
        preview["irreversible"] = True

    if params.dry_run:
        preview["preview"] = True
        return ToolResult.ok(preview)

    results = [await _apply(ctx, params.action, d) for d in devices]
    envelope: dict[str, Any] = {**preview, "preview": False, "results": results}
    if not all(r["ok"] for r in results):
        return ToolResult.error(
            "partial_failure", f"some device {params.action} operations failed", data=envelope
        )
    return ToolResult.ok(envelope)


async def _config_entries(ctx: ToolContext) -> dict[str, dict[str, Any]]:
    try:
        raw = await ctx.ws_client.send_command("config_entries/get")
    except (CommandError, CommandTimeout):
        return {}
    items = raw if isinstance(raw, list) else []
    return {e["entry_id"]: e for e in items if isinstance(e, dict) and "entry_id" in e}


def _removable(device: DeviceEntry, entries: dict[str, dict[str, Any]]) -> bool | None:
    """True / False when HA told us about every config entry; None otherwise."""
    if not device.config_entries:
        return False
    if any(eid not in entries for eid in device.config_entries):
        return None
    return all(bool(entries[eid].get("supports_remove_device")) for eid in device.config_entries)


def _describe(
    ctx: ToolContext, device: DeviceEntry, entries: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    entity_ids = sorted(
        e.entity_id for e in ctx.registries.entities.values() if e.device_id == device.id
    )
    return {
        "device_id": device.id,
        "name": device.display_name,
        "area": area_name(ctx, device.area_id),
        "model": device.model,
        "disabled_by": device.disabled_by,
        "integrations": [
            entries[eid].get("title") or entries[eid].get("domain")
            for eid in device.config_entries
            if eid in entries
        ],
        "removable": _removable(device, entries),
        "entities": entity_ids,
    }


async def _apply(ctx: ToolContext, action: str, device: DeviceEntry) -> dict[str, Any]:
    try:
        if action == "remove":
            await _remove(ctx, device)
        else:
            await ctx.ws_client.send_command(
                "config/device_registry/update",
                write=True,
                device_id=device.id,
                disabled_by="user" if action == "disable" else None,
            )
    except (CommandError, CommandTimeout) as exc:
        return {"device_id": device.id, "ok": False, "error": str(exc)}
    return {"device_id": device.id, "ok": True}


async def _remove(ctx: ToolContext, device: DeviceEntry) -> None:
    try:
        await ctx.ws_client.send_command(
            "config/device_registry/remove", write=True, device_id=device.id
        )
        return
    except CommandError as exc:
        if exc.code != "unknown_command":
            raise
    for entry_id in device.config_entries:
        await ctx.ws_client.send_command(
            "config/device_registry/remove_config_entry",
            write=True,
            device_id=device.id,
            config_entry_id=entry_id,
        )


TOOL = ToolDefinition(
    name="modify_devices",
    description=(
        "Disable, enable, or remove devices (by id or name). Disabling disables all "
        "the device's entities. Removal is irreversible and only where the integration "
        "supports it. dry_run=true lists the device's entities and where they are used."
    ),
    params_model=ModifyDevicesParams,
    tier=Tier.MODIFY,
    handler=handler,
)
register(TOOL)
