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

"""``update_entities`` — entity settings from the entity's settings dialog.

Covers what a homeowner changes there besides the name and entity_id
(those stay in ``rename_entities``): enabled, visible, icon, Assist
aliases, exposure to Assist, and a sensor's display precision.

Registry fields go in one ``config/entity_registry/update`` per entity.
Two HA behaviors shape the code:

* ``options`` for a domain are *replaced*, not merged — sending only
  ``display_precision`` would drop a unit override. We read the current
  sensor options and send the merged dict.
* Aliases are a whole-list field. The tool takes add/remove so "add an
  alias" can't wipe the others; the current list is read first.

Every optional field treats null as "no change" — models often send null
for fields they aren't touching, and that must never clear a setting.
Restoring a default takes an explicit ``reset_*`` flag.

Assist exposure is a separate command (``homeassistant/expose_entity``).
Re-enabling an entity can make HA reload its integration or ask for a
restart; the HA response says which and the result passes it on.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from mylo.ha.registries import EntityEntry
from mylo.ha.ws_client import CommandError, CommandTimeout
from mylo.tools.base import Tier, ToolDefinition, ToolResult
from mylo.tools.context import ToolContext
from mylo.tools.lookup import entity_suggestions
from mylo.tools.references import entity_terms, find_references
from mylo.tools.registry import register

_ASSIST = "conversation"


class EntityChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entity_id: str
    enabled: bool | None = Field(default=None, description="Omit to leave unchanged.")
    visible: bool | None = Field(
        default=None, description="false hides it from auto-generated dashboards and pickers."
    )
    icon: str | None = Field(default=None, description="e.g. 'mdi:lamp'.")
    reset_icon: bool = Field(default=False, description="Restore the integration's icon.")
    display_precision: int | None = Field(
        default=None, ge=0, le=10, description="Sensors only: decimals shown."
    )
    reset_display_precision: bool = Field(
        default=False, description="Sensors only: restore the default decimals."
    )
    add_aliases: list[str] = Field(default_factory=list, description="Assist voice aliases.")
    remove_aliases: list[str] = Field(default_factory=list)
    exposed_to_assist: bool | None = Field(default=None, description="Omit to leave unchanged.")

    def requested(self) -> set[str]:
        """Settings this change touches (null / empty / false = untouched)."""
        fields: set[str] = set()
        for f in ("enabled", "visible", "exposed_to_assist"):
            if getattr(self, f) is not None:
                fields.add(f)
        if self.icon is not None or self.reset_icon:
            fields.add("icon")
        if self.display_precision is not None or self.reset_display_precision:
            fields.add("display_precision")
        for f in ("add_aliases", "remove_aliases"):
            if getattr(self, f):
                fields.add(f)
        return fields


class UpdateEntitiesParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    changes: list[EntityChange] = Field(min_length=1)
    dry_run: bool = Field(default=True)


async def handler(params: UpdateEntitiesParams, ctx: ToolContext) -> ToolResult:
    entries: list[tuple[EntityChange, EntityEntry]] = []
    for change in params.changes:
        error = _validate(ctx, change)
        if error is not None:
            return error
        entries.append((change, ctx.registries.entities[change.entity_id]))

    exposure = await _current_exposure(ctx) if _any(params, "exposed_to_assist") else None
    plans: list[dict[str, Any]] = []
    for change, entry in entries:
        try:
            plans.append(await _plan(ctx, change, entry, exposure))
        except (CommandError, CommandTimeout) as exc:
            return ToolResult.error(
                "ha_error", f"could not read current settings for {entry.entity_id}: {exc}"
            )

    disabling = [
        p["entity_id"] for p in plans if p["changes"].get("enabled", {}).get("after") is False
    ]
    preview: dict[str, Any] = {
        "entities": [{k: v for k, v in p.items() if not k.startswith("_")} for p in plans],
    }
    if disabling:
        refs = await find_references(ctx, entity_terms(ctx, disabling))
        preview["references_to_disabled_entities"] = refs["found"]
        preview["references_scanned"] = refs["scanned"]

    if params.dry_run:
        preview["preview"] = True
        return ToolResult.ok(preview)

    results = [await _apply(ctx, p) for p in plans]
    envelope: dict[str, Any] = {**preview, "preview": False, "results": results}
    if not all(r["ok"] for r in results):
        return ToolResult.error(
            "partial_failure", "some entity updates failed — see results", data=envelope
        )
    return ToolResult.ok(envelope)


def _any(params: UpdateEntitiesParams, field_name: str) -> bool:
    return any(field_name in c.requested() for c in params.changes)


def _validate(ctx: ToolContext, change: EntityChange) -> ToolResult | None:
    eid = change.entity_id
    if eid not in ctx.registries.entities:
        return ToolResult.error(
            "entity_not_found",
            f"{eid} is not in the entity registry (YAML-only entities have no settings)",
            data={"did_you_mean": entity_suggestions(ctx, eid)},
        )
    requested = change.requested()
    if not requested:
        return ToolResult.error("missing_param", f"no change requested for {eid}")
    if "display_precision" in requested and not eid.startswith("sensor."):
        return ToolResult.error(
            "invalid_param", f"display_precision applies to sensor entities only, not {eid}"
        )
    if change.icon is not None and change.reset_icon:
        return ToolResult.error("invalid_param", f"{eid}: set icon or reset_icon, not both")
    if change.display_precision is not None and change.reset_display_precision:
        return ToolResult.error(
            "invalid_param", f"{eid}: set display_precision or reset_display_precision, not both"
        )
    if change.icon is not None and ":" not in change.icon:
        return ToolResult.error("invalid_param", f"icon {change.icon!r} must look like 'mdi:lamp'")
    return None


async def _plan(
    ctx: ToolContext,
    change: EntityChange,
    entry: EntityEntry,
    exposure: dict[str, bool] | None,
) -> dict[str, Any]:
    exposure_known = exposure is not None
    exposure = exposure or {}
    requested = change.requested()
    changes: dict[str, dict[str, Any]] = {}
    update: dict[str, Any] = {}

    if "enabled" in requested:
        changes["enabled"] = {
            "before": entry.disabled_by is None,
            "after": change.enabled,
        }
        if entry.disabled_by not in (None, "user"):
            changes["enabled"]["disabled_by"] = entry.disabled_by
        update["disabled_by"] = None if change.enabled else "user"

    if "visible" in requested:
        changes["visible"] = {"before": entry.hidden_by is None, "after": change.visible}
        update["hidden_by"] = None if change.visible else "user"

    if "icon" in requested:
        changes["icon"] = {"before": entry.icon, "after": change.icon}
        update["icon"] = change.icon

    if {"add_aliases", "remove_aliases", "display_precision"} & requested:
        full = await ctx.ws_client.send_command(
            "config/entity_registry/get", entity_id=entry.entity_id
        )
        full = full if isinstance(full, dict) else {}
        if {"add_aliases", "remove_aliases"} & requested:
            before = list(full.get("aliases") or [])
            after = _merge_aliases(before, change.add_aliases, change.remove_aliases)
            changes["aliases"] = {"before": before, "after": after}
            update["aliases"] = after
        if "display_precision" in requested:
            sensor_opts = dict((full.get("options") or {}).get("sensor") or {})
            changes["display_precision"] = {
                "before": sensor_opts.get("display_precision"),
                "after": change.display_precision,
            }
            update["options_domain"] = "sensor"
            merged = {k: v for k, v in sensor_opts.items() if k != "display_precision"}
            if change.display_precision is not None:
                merged["display_precision"] = change.display_precision
            update["options"] = merged

    if "exposed_to_assist" in requested:
        changes["exposed_to_assist"] = {
            "before": exposure.get(entry.entity_id, False) if exposure_known else None,
            "after": change.exposed_to_assist,
        }

    return {
        "entity_id": entry.entity_id,
        "name": entry.friendly_name,
        "changes": changes,
        "_update": update,
        "_expose": change.exposed_to_assist if "exposed_to_assist" in requested else None,
    }


def _merge_aliases(before: list[str | None], add: list[str], remove: list[str]) -> list[str | None]:
    drop = {a.strip().lower() for a in remove}
    # Why: None entries are HA placeholders (not user text); keep them as-is.
    kept = [a for a in before if a is None or a.lower() not in drop]
    have = {a.lower() for a in kept if a is not None}
    for alias in add:
        alias = alias.strip()
        if alias and alias.lower() not in have:
            kept.append(alias)
            have.add(alias.lower())
    return kept


async def _current_exposure(ctx: ToolContext) -> dict[str, bool] | None:
    """Assist exposure by entity_id, or None when HA couldn't tell us."""
    try:
        raw = await ctx.ws_client.send_command("homeassistant/expose_entity/list")
    except (CommandError, CommandTimeout):
        return None
    exposed = raw.get("exposed_entities") if isinstance(raw, dict) else None
    if not isinstance(exposed, dict):
        return None
    # Why: HA lists only entities exposed to at least one assistant, and only
    # the assistants they are exposed to — absent means not exposed.
    return {
        eid: isinstance(settings, dict) and bool(settings.get(_ASSIST))
        for eid, settings in exposed.items()
    }


async def _apply(ctx: ToolContext, plan: dict[str, Any]) -> dict[str, Any]:
    eid = plan["entity_id"]
    result: dict[str, Any] = {"entity_id": eid, "ok": True}
    step = "settings"
    try:
        if plan["_update"]:
            response = await ctx.ws_client.send_command(
                "config/entity_registry/update", write=True, entity_id=eid, **plan["_update"]
            )
            if isinstance(response, dict):
                if response.get("require_restart"):
                    result["require_restart"] = True
                if response.get("reload_delay"):
                    result["reload_delay_seconds"] = response["reload_delay"]
        if plan["_expose"] is not None:
            step = "assist exposure"
            await ctx.ws_client.send_command(
                "homeassistant/expose_entity",
                write=True,
                assistants=[_ASSIST],
                entity_ids=[eid],
                should_expose=plan["_expose"],
            )
    except (CommandError, CommandTimeout) as exc:
        # Why: name the step — settings may have applied before exposure failed.
        result = {**result, "ok": False, "failed_step": step, "error": str(exc)}
    return result


TOOL = ToolDefinition(
    name="update_entities",
    description=(
        "Change entity settings: enabled, visible, icon, Assist aliases (add/remove), "
        "exposed to Assist, sensor display precision. dry_run=true shows before/after "
        "and, when disabling, where the entity is used."
    ),
    params_model=UpdateEntitiesParams,
    tier=Tier.MODIFY,
    handler=handler,
)
register(TOOL)
