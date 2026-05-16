"""Generate a new weekly recipe set via the Claude API.

Pulls the user-editable food brief and the technical schema from
<project_root>/prompts/, feeds in the user's recent history + ratings/notes,
and forces structured output through tool use.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from pathlib import Path

import anthropic

from . import db

MODEL = "claude-sonnet-4-6"
MAX_TOKENS = 16000
RECIPES_PER_WEEK = 7
RECENT_WEEKS_FOR_NO_REPEAT = 4

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SYSTEM_PROMPT_FILE = PROJECT_ROOT / "prompts" / "cookbook_brief.md"
TECH_PROMPT_FILE = PROJECT_ROOT / "prompts" / "prompt_format.md"

RECIPE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "cuisine": {"type": "string"},
        "category": {"type": "string", "enum": ["veggie", "meat", "fish"]},
        "time_min": {"type": "integer"},
        "color": {
            "type": "string",
            "description": "Hex colour matching the cuisine palette in the system prompt.",
        },
        "gluten_free": {"type": "boolean"},
        "tagline": {"type": "string"},
        "ingredients": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "amount": {
                        "type": "string",
                        "description": (
                            "Quantity + unit ONLY. Examples: '1', '200 g', "
                            "'2 tbsp', '½', 'a pinch'. NEVER put the "
                            "ingredient noun here. Wrong: '1 chilli'. "
                            "Right: '1' (with name='red chilli')."
                        ),
                    },
                    "name": {
                        "type": "string",
                        "description": (
                            "The ingredient noun, with descriptors and prep "
                            "notes after a comma. The noun ALWAYS lives here. "
                            "Examples: 'red chilli, finely sliced', "
                            "'silken tofu, drained', 'garlic clove, minced'."
                        ),
                    },
                },
                "required": ["amount", "name"],
            },
        },
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "content": {
                        "type": "string",
                        "description": "May include <strong>...</strong> for measurements.",
                    },
                },
                "required": ["title", "content"],
            },
        },
    },
    "required": [
        "name", "cuisine", "category", "time_min",
        "color", "gluten_free", "tagline", "ingredients", "steps",
    ],
}


def _week_tool_schema(count: int) -> dict:
    return {
        "type": "object",
        "properties": {
            "week": {
                "type": "string",
                "description": "The week date in YYYY-MM-DD format (the Monday of the week).",
            },
            "subtitle": {"type": "string"},
            "dietary_tagline": {"type": "string"},
            "footer_pills": {"type": "array", "items": {"type": "string"}},
            "partner_note": {"type": "string"},
            "recipes": {
                "type": "array",
                "minItems": count,
                "maxItems": count,
                "items": RECIPE_SCHEMA,
            },
        },
        "required": [
            "week", "subtitle", "dietary_tagline", "footer_pills", "partner_note", "recipes",
        ],
    }


def _load_system_prompt() -> str:
    food = SYSTEM_PROMPT_FILE.read_text(encoding="utf-8")
    tech = TECH_PROMPT_FILE.read_text(encoding="utf-8")
    return f"{food}\n\n---\n\n{tech}"


def read_system_prompt() -> str:
    """Editable food/taste portion only — the technical format file stays read-only."""
    return SYSTEM_PROMPT_FILE.read_text(encoding="utf-8")


def write_system_prompt(text: str) -> None:
    """Persist edits to the food/taste portion. The technical file is never written from the UI."""
    SYSTEM_PROMPT_FILE.write_text(text, encoding="utf-8")


def _build_history_block() -> str:
    """Recent week names (for don't-repeat) + rated recipes (likes/dislikes)."""
    recent = db.all_recipe_names(limit_weeks=RECENT_WEEKS_FOR_NO_REPEAT)
    rated = db.all_rated_recipes()

    lines: list[str] = []

    if recent:
        lines.append(f"## Recent recipes (last {RECENT_WEEKS_FOR_NO_REPEAT} weeks) — DO NOT repeat any name")
        weeks_seen: dict[str, list[str]] = {}
        for r in recent:
            weeks_seen.setdefault(r["week_date"], []).append(
                f"{r['name']} ({r['cuisine']}, {r['category']})"
            )
        for week_date, names in weeks_seen.items():
            lines.append(f"- {week_date}: " + "; ".join(names))
    else:
        lines.append("## Recent recipes\n(none yet — this is the first week)")

    if rated:
        loved = [r for r in rated if r["stars"] >= 4]
        meh = [r for r in rated if r["stars"] <= 2]

        if loved:
            lines.append("\n## What the user LOVED (lean into these flavours/techniques)")
            for r in loved[:15]:
                note = f" — note: {r['notes']}" if r["notes"] else ""
                lines.append(
                    f"- {r['stars']}★ {r['name']} ({r['cuisine']}, {r['category']}){note}"
                )

        if meh:
            lines.append("\n## What the user did NOT enjoy (avoid similar)")
            for r in meh[:10]:
                note = f" — note: {r['notes']}" if r["notes"] else ""
                lines.append(
                    f"- {r['stars']}★ {r['name']} ({r['cuisine']}, {r['category']}){note}"
                )

        cuisine_counts = Counter(r["cuisine"] for r in rated if r["stars"] >= 4)
        if cuisine_counts:
            top = ", ".join(f"{c} ({n})" for c, n in cuisine_counts.most_common(4))
            lines.append(f"\n## Top-rated cuisines so far: {top}")

    return "\n".join(lines)


def build_user_prompt(
    week_date: str,
    weekly_note: str = "",
    recipe_count: int | None = None,
) -> str:
    count = recipe_count or RECIPES_PER_WEEK
    history = _build_history_block()
    parts = [
        f"Generate the rich-data JSON for the week of **{week_date}**.",
        "Follow every rule in the system prompt. Call the `submit_week` tool with the result.",
        "",
        history,
    ]
    if count != RECIPES_PER_WEEK:
        parts.append(
            f"\n## Recipe count override\n"
            f"This week, generate **exactly {count} recipes** "
            f"(the brief's default is {RECIPES_PER_WEEK} — that rule is overridden "
            f"for this week only). Scale the protein / cuisine / quick-vs-long mix "
            f"from the brief proportionally; don't try to fit all {RECIPES_PER_WEEK} "
            f"slots' worth of variety into {count}."
        )
    if weekly_note.strip():
        parts.append(
            "\n## This week's note from the user\n"
            + weekly_note.strip()
            + "\n\n**This note overrides the soft defaults in the brief — "
            + "reshape the week to match what they're asking for.**"
        )
    return "\n".join(parts)


def has_api_key() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def generate_week(
    week_date: str,
    weekly_note: str = "",
    recipe_count: int | None = None,
) -> dict:
    """Call Claude to generate a full week. Returns the rich-data dict."""
    if not has_api_key():
        raise RuntimeError(
            "ANTHROPIC_API_KEY not set. Add it to your environment to enable generation."
        )

    count = recipe_count or RECIPES_PER_WEEK
    client = anthropic.Anthropic()
    system_text = _load_system_prompt()
    user_prompt = build_user_prompt(week_date, weekly_note, recipe_count=count)

    response = client.messages.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=[
            {
                "type": "text",
                "text": system_text,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        tools=[
            {
                "name": "submit_week",
                "description": "Submit the fully-written rich-data JSON for the requested week.",
                "input_schema": _week_tool_schema(count),
            }
        ],
        tool_choice={"type": "tool", "name": "submit_week"},
        messages=[{"role": "user", "content": user_prompt}],
    )

    for block in response.content:
        if block.type == "tool_use" and block.name == "submit_week":
            data = block.input
            _validate_week(data, count)
            return data

    raise RuntimeError("Model did not call submit_week. Try again.")


def regenerate_recipe(week_data: dict, replace_index: int, weekly_note: str = "") -> dict:
    """Generate ONE replacement recipe for the recipe at `replace_index` in `week_data`."""
    if not has_api_key():
        raise RuntimeError("ANTHROPIC_API_KEY not set.")

    discarded = week_data["recipes"][replace_index]
    others = [r for i, r in enumerate(week_data["recipes"]) if i != replace_index]
    others_summary = "\n".join(
        f"- {r['name']} ({r.get('cuisine', '')}, {r.get('category', '')}, "
        f"{r.get('time_min', 0)} min)"
        for r in others
    )

    user_prompt = (
        "Replace ONE recipe in this week's plan. The user doesn't fancy:\n\n"
        f"  **{discarded['name']}** "
        f"({discarded.get('cuisine', '')}, {discarded.get('category', '')})\n\n"
        "Existing recipes that STAY (do not duplicate or echo these):\n\n"
        f"{others_summary}\n\n"
        "Generate ONE replacement recipe that:\n"
        "- Is meaningfully different from the discarded one\n"
        "- Doesn't double up on the cuisines / proteins already covered\n"
        "- Satisfies every hard rule from the brief (lactose-free etc.)\n"
        "- Uses a name not present in the existing recipes above\n\n"
    )
    if weekly_note.strip():
        user_prompt += (
            f"This week's note from the user:\n{weekly_note.strip()}\n\n"
        )
    user_prompt += "Call the `submit_recipe` tool with the rich-data JSON for the one replacement."

    client = anthropic.Anthropic()
    response = client.messages.create(
        model=MODEL,
        max_tokens=4000,
        system=[
            {
                "type": "text",
                "text": _load_system_prompt(),
                "cache_control": {"type": "ephemeral"},
            }
        ],
        tools=[
            {
                "name": "submit_recipe",
                "description": "Submit ONE replacement recipe for a single slot in the week.",
                "input_schema": RECIPE_SCHEMA,
            }
        ],
        tool_choice={"type": "tool", "name": "submit_recipe"},
        messages=[{"role": "user", "content": user_prompt}],
    )

    for block in response.content:
        if block.type == "tool_use" and block.name == "submit_recipe":
            recipe = block.input
            _validate_recipe(recipe)
            return recipe

    raise RuntimeError("Model did not call submit_recipe. Try again.")


def _validate_recipe(r: dict) -> None:
    name = r.get("name", "<unnamed>")
    ingredients = r.get("ingredients")
    if not isinstance(ingredients, list) or not ingredients:
        raise ValueError(f"Recipe '{name}' has no ingredients")
    for idx, ing in enumerate(ingredients, start=1):
        if not isinstance(ing, dict) or not ing.get("name") or not ing.get("amount"):
            raise ValueError(
                f"Recipe '{name}' ingredient #{idx} is malformed "
                f"(missing 'name' or 'amount')"
            )
    steps = r.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError(f"Recipe '{name}' has no steps")
    for idx, s in enumerate(steps, start=1):
        if not isinstance(s, dict) or not s.get("title") or not s.get("content"):
            raise ValueError(
                f"Recipe '{name}' step #{idx} is malformed "
                f"(missing 'title' or 'content')"
            )


def _validate_week(data: dict, count: int = RECIPES_PER_WEEK) -> None:
    """Hard rules only — protein/cuisine mix is overridable by the weekly note."""
    recipes = data.get("recipes")
    if not isinstance(recipes, list) or len(recipes) != count:
        raise ValueError(f"Expected {count} recipes, got {len(recipes or [])}")

    max_glutenful = max(1, round(count * 2 / RECIPES_PER_WEEK))
    glutenful = sum(1 for r in recipes if not r.get("gluten_free", True))
    if glutenful > max_glutenful:
        raise ValueError(
            f"At most {max_glutenful} gluten dishes allowed for a {count}-recipe week, got {glutenful}"
        )

    for r in recipes:
        _validate_recipe(r)
