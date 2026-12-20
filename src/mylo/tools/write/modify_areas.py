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

"""``modify_areas`` — create, rename, delete areas, reassign devices/entities.

Pure websocket — no file operations, no reload, no rollback. HA's
area registry is storage-mode and takes effect immediately when the
websocket command succeeds.

Operations:
  create      — ``config/area_registry/create`` with ``name``
  rename      — ``config/area_registry/update`` with ``area_id`` + ``name``
  delete      — ``config/area_registry/delete`` with ``area_id``
  assign_device  — ``config/device_registry/update`` with ``device_id`` + ``area_id``
  assign_entity  — ``config/entity_registry/update`` with ``entity_id`` + ``area_id``

Floors (areas sit on floors; HA uses them for voice and dashboard grouping):
  list_floors   — floors with their level and areas (no approval needed)
  create_floor  — ``config/floor_registry/create`` with ``name`` (+ ``level``)
  rename_floor  — ``config/floor_registry/update`` with ``floor_id`` + ``name``
  delete_floor  — ``config/floor_registry/delete``; HA clears its areas' floor
  assign_floor  — ``config/area_registry/update`` with ``area_id`` + ``floor_id``
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from mylo.ha.ws_client import CommandError
from mylo.tools.base import Tier, ToolDefinition, ToolResult
from mylo.tools.context import ToolContext
from mylo.tools.lookup import resolve_floor
from mylo.tools.registry import register

Action = Literal[
    "create",
    "rename",
    "delete",
    "assign_device",
    "assign_entity",
    "list_floors",
    "create_floor",
    "rename_floor",
    "delete_floor",
    "assign_floor",
]


class ModifyAreasParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Action
    area_id: str | None = Field(
        default=None,
        description=(
            "Required for rename, delete, assign_device, assign_entity. "
            "The target area's id (not display name)."
        ),
    )
    new_name: str | None = Field(
        default=None,
        description="For create / create_floor: the name. For rename / rename_floor: the new name.",
    )
    target_ids: list[str] = Field(
        default_factory=list,
        description=(
            "For assign_device / assign_entity: device or entity IDs to move into the area. "
            "For assign_floor: area ids or names to put on the floor."
        ),
    )
    floor: str | None = Field(
        default=None,
        description="For rename_floor, delete_floor, assign_floor: floor id or name.",
    )
    level: int | None = Field(
        default=None, description="For create_floor: 0 = ground, -1 = basement, 1 = first up."
    )


async def handler(params: ModifyAreasParams, ctx: ToolContext) -> ToolResult:
    if params.action == "create":
        if not params.new_name:
            return ToolResult.error("missing_param", "create requires 'new_name'")
        return await _create(ctx, params.new_name)

    if params.action == "rename":
        if not params.area_id or not params.new_name:
            return ToolResult.error("missing_param", "rename requires 'area_id' and 'new_name'")
        return await _rename(ctx, params.area_id, params.new_name)

    if params.action == "delete":
        if not params.area_id:
            return ToolResult.error("missing_param", "delete requires 'area_id'")
        return await _delete(ctx, params.area_id)

    if params.action == "assign_device":
        if not params.area_id or not params.target_ids:
            return ToolResult.error(
                "missing_param", "assign_device requires 'area_id' and 'target_ids'"
            )
        return await _assign_devices(ctx, params.area_id, params.target_ids)

    if params.action == "assign_entity":
        if not params.area_id or not params.target_ids:
            return ToolResult.error(
                "missing_param", "assign_entity requires 'area_id' and 'target_ids'"
            )
        return await _assign_entities(ctx, params.area_id, params.target_ids)

    if params.action == "list_floors":
        return _list_floors(ctx)

    if params.action == "create_floor":
        if not params.new_name:
            return ToolResult.error("missing_param", "create_floor requires 'new_name'")
        return await _create_floor(ctx, params.new_name, params.level)

    if params.action in ("rename_floor", "delete_floor", "assign_floor"):
        if not params.floor:
            return ToolResult.error("missing_param", f"{params.action} requires 'floor'")
        floor = resolve_floor(ctx, params.floor)
        if isinstance(floor, ToolResult):
            return floor
        if params.action == "rename_floor":
            if not params.new_name:
                return ToolResult.error("missing_param", "rename_floor requires 'new_name'")
            return await _floor_command(
                ctx,
                "config/floor_registry/update",
                {"floor_id": floor.floor_id, "name": params.new_name},
                {"action": "rename_floor", "floor_id": floor.floor_id, "new_name": params.new_name},
            )
        if params.action == "delete_floor":
            return await _floor_command(
                ctx,
                "config/floor_registry/delete",
                {"floor_id": floor.floor_id},
                {"action": "delete_floor", "floor_id": floor.floor_id, "name": floor.name},
            )
        if not params.target_ids:
            return ToolResult.error("missing_param", "assign_floor requires 'target_ids'")
        return await _assign_floor(ctx, floor.floor_id, params.target_ids)

    return ToolResult.error("invalid_action", f"unknown action {params.action!r}")


async def _create(ctx: ToolContext, name: str) -> ToolResult:
    try:
        result = await ctx.ws_client.send_command(
            "config/area_registry/create", write=True, name=name
        )
    except CommandError as exc:
        return ToolResult.error("ha_error", f"{exc.code}: {exc.message}")
    area_id = result.get("area_id") if isinstance(result, dict) else None
    return ToolResult.ok({"action": "create", "name": name, "area_id": area_id})


async def _rename(ctx: ToolContext, area_id: str, new_name: str) -> ToolResult:
    try:
        await ctx.ws_client.send_command(
            "config/area_registry/update", write=True, area_id=area_id, name=new_name
        )
    except CommandError as exc:
        return ToolResult.error("ha_error", f"{exc.code}: {exc.message}")
    return ToolResult.ok({"action": "rename", "area_id": area_id, "new_name": new_name})


async def _delete(ctx: ToolContext, area_id: str) -> ToolResult:
    try:
        await ctx.ws_client.send_command("config/area_registry/delete", write=True, area_id=area_id)
    except CommandError as exc:
        return ToolResult.error("ha_error", f"{exc.code}: {exc.message}")
    return ToolResult.ok({"action": "delete", "area_id": area_id})


async def _assign_devices(ctx: ToolContext, area_id: str, device_ids: list[str]) -> ToolResult:
    results: list[dict[str, Any]] = []
    for did in device_ids:
        try:
            await ctx.ws_client.send_command(
                "config/device_registry/update", write=True, device_id=did, area_id=area_id
            )
            results.append({"device_id": did, "ok": True})
        except CommandError as exc:
            results.append({"device_id": did, "ok": False, "error": f"{exc.code}: {exc.message}"})
    all_ok = all(r["ok"] for r in results)
    envelope: dict[str, Any] = {
        "action": "assign_device",
        "area_id": area_id,
        "results": results,
    }
    if not all_ok:
        return ToolResult.error(
            "partial_failure",
            "some device assignments failed — see results",
            data=envelope,
        )
    return ToolResult.ok(envelope)


async def _assign_entities(ctx: ToolContext, area_id: str, entity_ids: list[str]) -> ToolResult:
    results: list[dict[str, Any]] = []
    for eid in entity_ids:
        try:
            await ctx.ws_client.send_command(
                "config/entity_registry/update", write=True, entity_id=eid, area_id=area_id
            )
            results.append({"entity_id": eid, "ok": True})
        except CommandError as exc:
            results.append({"entity_id": eid, "ok": False, "error": f"{exc.code}: {exc.message}"})
    all_ok = all(r["ok"] for r in results)
    envelope: dict[str, Any] = {
        "action": "assign_entity",
        "area_id": area_id,
        "results": results,
    }
    if not all_ok:
        return ToolResult.error(
            "partial_failure",
            "some entity assignments failed — see results",
            data=envelope,
        )
    return ToolResult.ok(envelope)


def _list_floors(ctx: ToolContext) -> ToolResult:
    floors = sorted(
        ctx.registries.floors.values(),
        key=lambda f: (f.level is None, f.level if f.level is not None else 0, f.name),
    )
    return ToolResult.ok(
        {
            "floors": [
                {
                    "floor_id": f.floor_id,
                    "name": f.name,
                    "level": f.level,
                    "areas": sorted(
                        a.name for a in ctx.registries.areas.values() if a.floor_id == f.floor_id
                    ),
                }
                for f in floors
            ],
            "areas_without_floor": sorted(
                a.name for a in ctx.registries.areas.values() if not a.floor_id
            ),
        }
    )


async def _create_floor(ctx: ToolContext, name: str, level: int | None) -> ToolResult:
    kwargs: dict[str, Any] = {"name": name}
    if level is not None:
        kwargs["level"] = level
    try:
        result = await ctx.ws_client.send_command(
            "config/floor_registry/create", write=True, **kwargs
        )
    except CommandError as exc:
        return ToolResult.error("ha_error", f"{exc.code}: {exc.message}")
    floor_id = result.get("floor_id") if isinstance(result, dict) else None
    return ToolResult.ok(
        {"action": "create_floor", "name": name, "level": level, "floor_id": floor_id}
    )


async def _floor_command(
    ctx: ToolContext, command: str, kwargs: dict[str, Any], ok: dict[str, Any]
) -> ToolResult:
    try:
        await ctx.ws_client.send_command(command, write=True, **kwargs)
    except CommandError as exc:
        return ToolResult.error("ha_error", f"{exc.code}: {exc.message}")
    return ToolResult.ok(ok)


async def _assign_floor(ctx: ToolContext, floor_id: str, area_refs: list[str]) -> ToolResult:
    by_name = {a.name.lower(): a.area_id for a in ctx.registries.areas.values()}
    results: list[dict[str, Any]] = []
    for ref in area_refs:
        area_id = ref if ref in ctx.registries.areas else by_name.get(ref.strip().lower())
        if area_id is None:
            results.append({"area": ref, "ok": False, "error": "no area with that id or name"})
            continue
        try:
            await ctx.ws_client.send_command(
                "config/area_registry/update", write=True, area_id=area_id, floor_id=floor_id
            )
            results.append({"area_id": area_id, "ok": True})
        except CommandError as exc:
            results.append({"area_id": area_id, "ok": False, "error": f"{exc.code}: {exc.message}"})
    envelope: dict[str, Any] = {"action": "assign_floor", "floor_id": floor_id, "results": results}
    if not all(r["ok"] for r in results):
        return ToolResult.error(
            "partial_failure", "some floor assignments failed — see results", data=envelope
        )
    return ToolResult.ok(envelope)


TOOL = ToolDefinition(
    name="modify_areas",
    description=(
        "Create, rename, or delete areas; move devices and entities between areas. "
        "Floors: list, create, rename, delete, and put areas on a floor. Takes effect "
        "immediately (no file writes or reloads)."
    ),
    params_model=ModifyAreasParams,
    tier=Tier.MODIFY,
    handler=handler,
    free_actions=frozenset({"list_floors"}),
)
register(TOOL)
