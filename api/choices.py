from __future__ import annotations

from typing import TYPE_CHECKING

from discord import app_commands

if TYPE_CHECKING:
    from collections.abc import Iterable

CHOICE_LIMIT = 25


def named_choices(records: Iterable[tuple[int, str]], current: str) -> list[app_commands.Choice[str]]:
    """Filter in display order and use row IDs for long or ambiguous names."""
    query = current.strip().lower()
    choices = []
    for row_id, name in records:
        if query and query not in name.lower():
            continue
        label = name if len(name) <= 100 else f"{name[:97]}..."
        value = f"id:{row_id}" if len(name) > 100 or name.startswith("id:") else name
        choices.append(app_commands.Choice(name=label, value=value))
        if len(choices) == CHOICE_LIMIT:
            break
    return choices
