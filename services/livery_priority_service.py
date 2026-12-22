"""Compute work priority from completed artwork and current member snapshots.

This module does not change records or mark artwork complete. Callers supply
member snapshots keyed by Discord ID, with rank, name, callsign, and awards
{award_type: active_count}. Only the callsign value is compared for name-change scoring; outside display
name and username changes do not trigger artwork work. Snapshotting/DB integration is
owned by the livery workflow. Recompute totals instead of adding points on scans.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import config


def score_livery_changes(
    completed: Mapping[str, Mapping[str, Any]],
    current: Mapping[str, Mapping[str, Any]],
    *,
    new_livery: bool = False,
    previous_modex: str | None = None,
    current_modex: str | None = None,
    crew_roles: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return {score, reasons}; no side effects and no accumulating scan points.

    A new livery costs 75 (configured), without also charging changes to artwork
    that does not exist yet. Existing liveries sum changes for both crew members.
    Rank increases count once per member even if multiple ranks were gained.
    Only quoted callsign changes count; outside display-name changes are ignored. Awards count per
    newly earned instance compared with the last completed artwork.
    """
    points = config.LIVERY_PRIORITY_POINTS
    reasons = []

    def add(kind, detail, *, member_id=None, count=1, fallback=None):
        key = kind if kind in points or fallback is None else fallback
        value = points[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"LIVERY_PRIORITY_POINTS[{key!r}] must be a nonnegative integer")
        reasons.append(dict(kind=kind, member_id=member_id, detail=detail,
                            count=count, points=value * count))

    if new_livery:
        add("new_livery", "Create new livery")
    else:
        if previous_modex is not None and current_modex is not None and previous_modex != current_modex:
            add("modex_change", f"MODEX: {previous_modex} -> {current_modex}", fallback="name_change")
        ranks = [str(row["rank"]).strip().casefold() for row in config.RANK_ROLES]
        rank_order = {rank: index for index, rank in enumerate(ranks)}
        for member_id, now in current.items():
            before = completed.get(member_id)
            if before is None:
                # Crew reassignment belongs to the request/allocation workflow.
                continue
            old_rank = str(before.get("rank") or "").strip().casefold()
            new_rank = str(now.get("rank") or "").strip().casefold()
            if old_rank in rank_order and new_rank in rank_order and rank_order[new_rank] > rank_order[old_rank]:
                add("rank_up", f"Rank: {before.get('rank')} -> {now.get('rank')}", member_id=member_id)
            def text(value):
                return " ".join(str(value or "").split())
            if text(before.get("callsign")) != text(now.get("callsign")):
                role = (crew_roles or {}).get(member_id)
                key, label = {
                    "pilot": ("pilot_callsign_change", "Pilot callsign"),
                    "ewo": ("ewo_callsign_change", "EWO/WSO/Gunner callsign"),
                }.get(role, ("name_change", "Callsign"))
                old_callsign = text(before.get("callsign"))
                new_callsign = text(now.get("callsign"))
                add(key, f"{label}: [{old_callsign}] -> [{new_callsign}]",
                    member_id=member_id, fallback="name_change")
            old_awards = before.get("awards") or {}
            new_awards = now.get("awards") or {}
            for award in config.LIVERY_TRACKED_AWARD_TYPES:
                old_count = int(old_awards.get(award, 0))
                new_count = int(new_awards.get(award, 0))
                if old_count < 0 or new_count < 0:
                    raise ValueError("Award counts must be nonnegative")
                gained = new_count - old_count
                if gained <= 0:
                    continue
                if old_count == 0:
                    add("new_award", f"First {award}", member_id=member_id)
                    gained -= 1
                if gained:
                    add("additional_award", f"Additional {award}", member_id=member_id, count=gained)
    return dict(score=sum(r["points"] for r in reasons), reasons=reasons)
