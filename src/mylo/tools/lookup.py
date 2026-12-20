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

"""Resolve user-facing references (device names, floor names) to registry rows.

Write tools accept either an id or the name a human would use. Each
resolver returns the row, or a ``ToolResult`` error carrying candidates
(ambiguous) or ``did_you_mean`` suggestions (not found) so the model can
retry without another query.
"""

from __future__ import annotations

from typing import Any

from mylo.ha.registries import DeviceEntry, FloorEntry
from mylo.tools.base import ToolResult
from mylo.tools.context import ToolContext


def resolve_device(ctx: ToolContext, ref: str) -> DeviceEntry | ToolResult:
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
            data={"candidates": [device_candidate(ctx, d) for d in matches]},
        )
    return ToolResult.error(
        "device_not_found",
        f"no device with id or name {ref!r}",
        data={"did_you_mean": _fuzzy_devices(ctx, ref)},
    )


def resolve_floor(ctx: ToolContext, ref: str) -> FloorEntry | ToolResult:
    floors = ctx.registries.floors
    if ref in floors:
        return floors[ref]
    lower = ref.strip().lower()
    matches = [f for f in floors.values() if f.name.lower() == lower]
    if len(matches) == 1:
        return matches[0]
    return ToolResult.error(
        "floor_not_found",
        f"no floor with id or name {ref!r}",
        data={"floors": [{"floor_id": f.floor_id, "name": f.name} for f in floors.values()]},
    )


def area_name(ctx: ToolContext, area_id: str | None) -> str | None:
    if area_id is None:
        return None
    area = ctx.registries.areas.get(area_id)
    return area.name if area else area_id


def device_candidate(ctx: ToolContext, d: DeviceEntry) -> dict[str, Any]:
    return {
        "device_id": d.id,
        "name": d.display_name,
        "area": area_name(ctx, d.area_id),
        "model": d.model,
    }


def entity_suggestions(ctx: ToolContext, query: str) -> list[str]:
    from rapidfuzz import fuzz, process

    results = process.extract(
        query, list(ctx.registries.entities), scorer=fuzz.WRatio, limit=5, score_cutoff=60.0
    )
    return [name for name, _score, _idx in results]


def _fuzzy_devices(ctx: ToolContext, query: str) -> list[dict[str, Any]]:
    from rapidfuzz import fuzz, process

    by_name = {d.display_name: d for d in ctx.registries.devices.values()}
    results = process.extract(query, list(by_name), scorer=fuzz.WRatio, limit=5, score_cutoff=60.0)
    return [device_candidate(ctx, by_name[name]) for name, _score, _idx in results]
