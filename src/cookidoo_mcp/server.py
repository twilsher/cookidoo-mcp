"""FastMCP server with all Cookidoo tools."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any

from dotenv import load_dotenv
from mcp.types import ToolAnnotations
from mcp.server.fastmcp import FastMCP

from cookidoo_mcp.client import CookidooClient

load_dotenv()

mcp = FastMCP("cookidoo", dependencies=["cookidoo-api", "python-dotenv", "aiohttp"])

_client = CookidooClient.get()

READ_ONLY_TOOL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
)
MUTATION_TOOL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
)


class HttpMethod(StrEnum):
    GET = "GET"
    POST = "POST"
    PATCH = "PATCH"
    PUT = "PUT"
    DELETE = "DELETE"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sanitize(value: str) -> str:
    """Strip control characters to prevent prompt injection via untrusted recipe data."""
    return re.sub(r"[\x00-\x1f\x7f]", "", value)


def _search_locale(language: str) -> str:
    """Extract the bare language code used in the search path (e.g. 'en-US' → 'en')."""
    return language.split("-")[0].lower()


def _pick_image(assets: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    """Extract (thumbnail, image) from descriptiveAssets list."""
    for asset in assets:
        url = asset.get("square") or asset.get("landscape") or asset.get("portrait")
        if url:
            return url, url
    return None, None


_STANDARD_RECIPE_ID_RE = re.compile(r"^r\d+$")


def _is_custom_recipe_id(recipe_id: str) -> bool:
    """Cookidoo has two recipe-ID shapes routed to different calendar endpoints.

    Standard catalog recipes use `r` + digits (e.g. `r150903`); custom (user-created)
    recipes use a 26-char ULID (e.g. `01KRRK46H63Z0BSN5ZP2Y99P2W`). The two require
    different API methods to add/remove from the meal calendar.
    """
    return not _STANDARD_RECIPE_ID_RE.match(recipe_id)


def _parse_date(date_str: str | None) -> date:
    if not date_str:
        return date.today()
    return datetime.fromisoformat(date_str).date()


def _require_confirmed(confirmed: bool) -> None:
    if confirmed is not True:
        raise RuntimeError(
            "This Cookidoo mutation tool requires confirmed=true after explicit user approval."
        )


def _format_recipe_summary(recipe: Any) -> dict[str, Any]:
    return {
        "id": recipe.id,
        "name": _sanitize(recipe.name),
        "url": recipe.url,
        "total_time_seconds": recipe.total_time,
        "thumbnail": recipe.thumbnail,
    }


def _format_calendar_day(
    day: Any, extra_recipes: list[Any] | None = None
) -> dict[str, Any]:
    recipes = [_format_recipe_summary(recipe) for recipe in day.recipes]
    if extra_recipes:
        recipes.extend(_format_recipe_summary(r) for r in extra_recipes)
    return {
        "id": day.id,
        "title": _sanitize(day.title),
        "recipes": recipes,
    }


async def _fetch_custom_recipe_ids_for_week(target: date) -> dict[str, list[str]]:
    """Read the raw my-week response and return {dayKey: [custom_ulid, ...]}.

    The cookidoo-api library's CookidooCalendarDay dataclass drops the
    customerRecipeIds field, so to surface custom recipes in the meal plan we
    have to hit the raw endpoint ourselves.
    """
    api = await _client.api()  # just for language; raw_request handles 401 retry
    language = api._cfg.localization.language
    path = f"planning/{language}/api/my-week/{target.isoformat()}"
    response = await _client.raw_request("GET", path)
    body = response.get("body") or {}
    days = body.get("myDays", []) if isinstance(body, dict) else []
    out: dict[str, list[str]] = {}
    for day in days:
        if not isinstance(day, dict):
            continue
        day_key = day.get("dayKey")
        custom_ids = day.get("customerRecipeIds") or []
        if day_key and custom_ids:
            out[day_key] = list(custom_ids)
    return out


async def _fetch_custom_recipes(custom_ids: set[str]) -> dict[str, Any]:
    """Fetch each custom recipe by ID and return {id: CookidooCustomRecipe}.

    Skips any IDs the lookup can't resolve (deleted recipe, transient error).
    """
    if not custom_ids:
        return {}
    results = await asyncio.gather(
        *(_client.call(lambda api, rid=rid: api.get_custom_recipe(rid)) for rid in custom_ids),
        return_exceptions=True,
    )
    out: dict[str, Any] = {}
    for rid, result in zip(custom_ids, results):
        if not isinstance(result, BaseException):
            out[rid] = result
    return out


def _format_ingredient(ingredient: Any) -> dict[str, Any]:
    return {
        "id": ingredient.id,
        "name": _sanitize(ingredient.name),
        "description": _sanitize(ingredient.description),
    }


def _format_shopping_item(item: Any) -> dict[str, Any]:
    # CookidooAdditionalItem (ad-hoc items) has no .description attribute,
    # only CookidooIngredientItem does.
    description = getattr(item, "description", "")
    return {
        "id": item.id,
        "name": _sanitize(item.name),
        "description": _sanitize(description),
        "is_owned": item.is_owned,
    }


def _recipe_path(language: str, recipe_id: str) -> str:
    return f"recipes/recipe/{language}/{recipe_id}"


async def _get_raw_recipe(recipe_id: str) -> dict[str, Any]:
    api = await _client.api()  # just for language; raw_request handles 401 retry
    raw = await _client.raw_request(
        "GET",
        _recipe_path(api.localization.language, recipe_id),
    )
    body = raw["body"]
    if not isinstance(body, dict):
        raise RuntimeError("Cookidoo recipe details response was not JSON.")
    return body


# Pulls the per-recipe AggregateRating JSON-LD block out of the recipe page HTML.
# The catalogue JSON endpoint has no rating; the rating widget is rendered
# server-side into the page HTML. The first AggregateRating-only placeholder
# carries no numbers — we need the second, with ratingValue + reviewCount.
_RATING_JSONLD_RE = re.compile(
    r'"@type"\s*:\s*"AggregateRating"[^{}]*?"ratingValue"\s*:\s*([0-9.]+)[^{}]*?"reviewCount"\s*:\s*(\d+)',
    re.DOTALL,
)


async def _fetch_rating(recipe_id: str) -> tuple[float | None, int | None]:
    """Return (rating, rating_count) for a stock recipe, or (None, None) on miss."""
    try:
        api = await _client.api()
        raw = await _client.raw_request(
            "GET",
            _recipe_path(api.localization.language, recipe_id),
            headers={"Accept": "text/html"},
        )
    except Exception:
        return None, None
    body = raw.get("body")
    if not isinstance(body, str):
        return None, None
    m = _RATING_JSONLD_RE.search(body)
    if not m:
        return None, None
    try:
        return float(m.group(1)), int(m.group(2))
    except (TypeError, ValueError):
        return None, None


def _format_steps(raw_recipe: dict[str, Any]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for group_index, group in enumerate(raw_recipe.get("recipeStepGroups", []), start=1):
        group_title = _sanitize(str(group.get("title") or ""))
        for step_index, step in enumerate(group.get("recipeSteps", []), start=1):
            steps.append(
                {
                    "group_index": group_index,
                    "group_title": group_title,
                    "step_index": step_index,
                    "title": _sanitize(str(step.get("title") or "")),
                    "text": _sanitize(str(step.get("formattedText") or "")),
                }
            )
    return steps


async def _get_custom_recipe_payload(recipe_id: str) -> dict[str, Any]:
    recipe = await _client.call(lambda api: api.get_custom_recipe(recipe_id))
    return {
        "id": recipe.id,
        "name": _sanitize(recipe.name),
        "url": recipe.url,
        "active_time_seconds": recipe.active_time,
        "total_time_seconds": recipe.total_time,
        "serving_size": recipe.serving_size,
        "thumbnail": recipe.thumbnail,
        "image": recipe.image,
        "ingredients": [_sanitize(i) for i in recipe.ingredients],
        "instructions": [_sanitize(i) for i in recipe.instructions],
        "tools": [_sanitize(t) for t in recipe.tools],
        "rating": None,
        "rating_count": None,
        "is_custom": True,
    }


async def _get_recipe_payload(recipe_id: str) -> dict[str, Any]:
    if _is_custom_recipe_id(recipe_id):
        return await _get_custom_recipe_payload(recipe_id)
    details, raw_recipe, (rating, rating_count) = await asyncio.gather(
        _client.call(lambda api: api.get_recipe_details(recipe_id)),
        _get_raw_recipe(recipe_id),
        _fetch_rating(recipe_id),
    )
    return {
        "id": details.id,
        "name": _sanitize(details.name),
        "url": details.url,
        "difficulty": details.difficulty,
        "active_time_seconds": details.active_time,
        "total_time_seconds": details.total_time,
        "serving_size": details.serving_size,
        "thumbnail": details.thumbnail,
        "notes": [_sanitize(n) for n in details.notes],
        "utensils": [_sanitize(u) for u in details.utensils],
        "categories": [
            {"id": c.id, "name": _sanitize(c.name), "notes": _sanitize(c.notes)}
            for c in details.categories
        ],
        "collections": [
            {"id": c.id, "name": _sanitize(c.name), "total_recipes": c.total_recipes}
            for c in details.collections
        ],
        "ingredients": [_format_ingredient(i) for i in details.ingredients],
        "nutrition_groups": [
            {
                "name": _sanitize(ng.name),
                "entries": [
                    {
                        "quantity": rn.quantity,
                        "unit": _sanitize(rn.unit_notation),
                        "nutritions": [
                            {
                                "type": _sanitize(n.type),
                                "number": n.number,
                                "unit": _sanitize(n.unittype),
                            }
                            for n in rn.nutritions
                        ],
                    }
                    for rn in ng.recipe_nutritions
                ],
            }
            for ng in details.nutrition_groups
        ],
        "steps": _format_steps(raw_recipe),
        "rating": rating,
        "rating_count": rating_count,
    }


# ---------------------------------------------------------------------------
# Priority tools
# ---------------------------------------------------------------------------

@mcp.tool(annotations=READ_ONLY_TOOL_ANNOTATIONS)
async def cookidoo_search_recipes(
    query: str, max_results: int = 10
) -> list[dict[str, Any]]:
    """Search Cookidoo recipes by name, ingredient, or cuisine.

    Args:
        query: Free-text search term (e.g. "pasta tomato", "chicken curry", "gluten free cake").
        max_results: Maximum number of results to return (default 10). The
            server returns at most 20 results per call regardless of this value.
    """
    async def _do_search(api: Any) -> list[dict[str, Any]]:
        lang = _search_locale(api.localization.language)
        base_url = api.localization.url.rsplit("/foundation/", 1)[0]
        url = f"{base_url}/search/{lang}"
        headers = dict(api._api_headers)
        params = {"query": query, "page": "0"}
        async with api._session.get(url, headers=headers, params=params) as r:
            r.raise_for_status()
            data = await r.json()
        raw_recipes = data.get("data") or data.get("recipes") or []
        results = []
        for item in raw_recipes[:max_results]:
            recipe_id = item.get("id", "")
            name = _sanitize(item.get("title") or item.get("name") or "")
            assets = item.get("descriptiveAssets") or []
            thumbnail, _image = _pick_image(assets)
            total_time = item.get("totalTime") or item.get("total_time")
            recipe_url = f"{base_url}/recipes/recipe/{lang}/{recipe_id}"
            rating = item.get("rating")
            rating_count = item.get("numberOfRatings")
            results.append({
                "id": recipe_id,
                "name": name,
                "url": recipe_url,
                "total_time_seconds": total_time,
                "thumbnail": thumbnail,
                "rating": float(rating) if rating is not None else None,
                "rating_count": int(rating_count) if rating_count is not None else None,
            })
        return results

    return await _client.call(_do_search)


@mcp.tool(annotations=READ_ONLY_TOOL_ANNOTATIONS)
async def cookidoo_get_recipe(recipe_id: str) -> dict[str, Any]:
    """Get a Cookidoo recipe by ID, including ingredients and preparation steps.

    Handles both stock catalog recipes (`r`-prefixed IDs, e.g. `r907001`) and
    user-created custom recipes (26-char ULIDs, e.g. `01KTZV61YS0WT7BXVZJQWYS2JF`).
    Custom recipes return a flatter payload (ingredients/instructions/tools as
    plain string lists, no nutrition/categories/collections) — see `is_custom`.

    Args:
        recipe_id: The Cookidoo recipe ID.
    """
    return await _get_recipe_payload(recipe_id)


def _recipe_note_path(language: str, recipe_id: str) -> str:
    return f"recipe-notes/{language}/recipes/{recipe_id}"


@mcp.tool(annotations=READ_ONLY_TOOL_ANNOTATIONS)
async def get_recipe_note(recipe_id: str) -> dict[str, Any]:
    """Get the user's private note on a stock Cookidoo recipe.

    Returns ``{"recipe_id": ..., "text": None}`` when no note exists, or
    ``{"recipe_id": ..., "text": ..., "note_id": ..., "created_at": ...,
    "modified_at": ...}`` when one does. Notes are per-user and only
    visible to the account that created them. Works on stock (`r`-prefixed)
    recipe IDs; custom recipes (ULIDs) have no separate notes surface.

    Args:
        recipe_id: Stock Cookidoo recipe ID (e.g. ``r919978``).
    """
    api = await _client.api()
    resp = await _client.raw_request(
        "GET", _recipe_note_path(api.localization.language, recipe_id)
    )
    if resp["status"] == 204 or not resp["body"]:
        return {"recipe_id": recipe_id, "text": None}
    body = resp["body"]
    return {
        "recipe_id": recipe_id,
        "text": _sanitize(body.get("text") or ""),
        "note_id": body.get("noteId"),
        "created_at": body.get("createdAt"),
        "modified_at": body.get("modifiedAt"),
    }


@mcp.tool(annotations=MUTATION_TOOL_ANNOTATIONS)
async def set_recipe_note(
    recipe_id: str, text: str, confirmed: bool = False
) -> dict[str, Any]:
    """Create or update the user's private note on a stock Cookidoo recipe.

    Idempotent: if a note already exists for the recipe, this replaces it
    (PUT); otherwise a new note is created (POST). Max 1000 characters
    (enforced server-side).

    Args:
        recipe_id: Stock Cookidoo recipe ID (e.g. ``r919978``).
        text: Note text, up to 1000 characters.
        confirmed: Must be true after explicit user approval.
    """
    _require_confirmed(confirmed)
    api = await _client.api()
    language = api.localization.language
    existing = await _client.raw_request(
        "GET", _recipe_note_path(language, recipe_id)
    )
    if existing["status"] == 200 and existing["body"]:
        resp = await _client.raw_request(
            "PUT",
            _recipe_note_path(language, recipe_id),
            body={"text": text},
        )
    else:
        resp = await _client.raw_request(
            "POST",
            f"recipe-notes/{language}/recipes",
            body={"recipeId": recipe_id, "text": text},
        )
    if resp["status"] >= 400:
        raise RuntimeError(
            f"Recipe note write failed: {resp['status']} {resp['body']}"
        )
    body = resp["body"] or {}
    return {
        "success": True,
        "recipe_id": recipe_id,
        "text": _sanitize(body.get("text") or text),
        "note_id": body.get("noteId"),
        "created_at": body.get("createdAt"),
        "modified_at": body.get("modifiedAt"),
    }


@mcp.tool(annotations=MUTATION_TOOL_ANNOTATIONS)
async def delete_recipe_note(
    recipe_id: str, confirmed: bool = False
) -> dict[str, Any]:
    """Delete the user's private note on a stock Cookidoo recipe.

    Returns success even if no note existed (idempotent — deleting a
    nonexistent note returns 204 or 404, both reported as success).

    Args:
        recipe_id: Stock Cookidoo recipe ID (e.g. ``r919978``).
        confirmed: Must be true after explicit user approval.
    """
    _require_confirmed(confirmed)
    api = await _client.api()
    resp = await _client.raw_request(
        "DELETE", _recipe_note_path(api.localization.language, recipe_id)
    )
    if resp["status"] not in (200, 204, 404):
        raise RuntimeError(
            f"Recipe note delete failed: {resp['status']} {resp['body']}"
        )
    return {"success": True, "recipe_id": recipe_id}


@mcp.tool(annotations=READ_ONLY_TOOL_ANNOTATIONS)
async def cookidoo_get_shopping_list() -> list[dict[str, Any]]:
    """Get the current Cookidoo shopping list items."""
    items = await _client.call(lambda api: api.get_ingredient_items())
    return [_format_shopping_item(item) for item in items]


@mcp.tool(annotations=READ_ONLY_TOOL_ANNOTATIONS)
async def cookidoo_get_my_week(
    weeks: int = 2, start_date: str = ""
) -> list[dict[str, Any]]:
    """Get planned Cookidoo recipes for upcoming calendar weeks.

    Args:
        weeks: Number of upcoming weeks to return, including the current week (default 2, max 8).
        start_date: Optional ISO date to start from. Defaults to today.
    """
    start = _parse_date(start_date or None)
    week_count = min(max(1, weeks), 8)

    planned_weeks = []
    for offset in range(week_count):
        target = start + timedelta(weeks=offset)
        week_start = target - timedelta(days=target.weekday())
        days, custom_ids_by_day = await asyncio.gather(
            _client.call(lambda api, t=target: api.get_recipes_in_calendar_week(t)),
            _fetch_custom_recipe_ids_for_week(target),
        )
        all_custom_ids = {rid for ids in custom_ids_by_day.values() for rid in ids}
        custom_recipes = await _fetch_custom_recipes(all_custom_ids)
        planned_weeks.append(
            {
                "week_start": week_start.isoformat(),
                "week_end": (week_start + timedelta(days=6)).isoformat(),
                "days": [
                    _format_calendar_day(
                        day,
                        extra_recipes=[
                            custom_recipes[rid]
                            for rid in custom_ids_by_day.get(day.id, [])
                            if rid in custom_recipes
                        ],
                    )
                    for day in days
                ],
            }
        )

    return planned_weeks


@mcp.tool(annotations=MUTATION_TOOL_ANNOTATIONS)
async def cookidoo_http_request(
    method: HttpMethod,
    path: str,
    body: dict[str, Any] | None = None,
    query: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    confirmed: bool = False,
) -> dict[str, Any]:
    """Execute a raw Cookidoo API request with the stored session.

    Non-GET requests require confirmed=true after explicit user approval.
    Use relative API paths, e.g. "shopping/en-US" or "planning/en-US/api/my-week/2026-05-16".

    Non-2xx responses are returned intact as ``{"status", "url", "body"}`` so
    the caller can inspect a 400's error payload. Only 401 triggers an
    automatic relogin retry — every other status is surfaced to the caller.

    Args:
        headers: Additional request headers merged over the default
            ``Accept: application/json``. Use for vendor MIME types like
            ``application/vnd.vorwerk.created-recipes.mobile+json``.
    """
    if method != HttpMethod.GET:
        _require_confirmed(confirmed)

    return await _client.raw_request(
        method.value,
        path,
        body=body,
        query=query,
        headers=headers,
    )


@mcp.tool(annotations=MUTATION_TOOL_ANNOTATIONS)
async def edit_custom_recipe(
    recipe_id: str,
    name: str,
    ingredients: list[str],
    instructions: list[str],
    hints: list[str] | None = None,
    servings: int = 4,
    prep_time_minutes: int = 10,
    total_time_minutes: int = 30,
    tools: list[str] | None = None,
    confirmed: bool = False,
) -> dict[str, Any]:
    """Edit an existing custom (user-created) Cookidoo recipe.

    This is a full-body PATCH. Name, ingredients, instructions, hints,
    servings and times are replaced by the values you pass; omitted optional
    arguments fall back to their defaults (hints cleared, 4 servings, 10/30
    minutes), not to the current values. The image and the source link
    (``isBasedOn``) are not sent, so the server keeps them. The device tags
    are kept unless you pass ``tools``. The tool cannot set an image: the
    PATCH accepts only customer-upload paths, not stock image URLs. Only
    custom recipes (26-char ULIDs like
    ``01KTZV61YS0WT7BXVZJQWYS2JF``) can be edited; stock catalog recipes
    (``r``-prefixed IDs) are read-only.

    Per-step ingredient weights should be embedded in each instruction string
    (e.g. ``"Sear — 600 g arctic char, 2 tbsp olive oil: Pat fillets dry…"``).
    The ``ingredients`` list is still required — it feeds the Cookidoo shopping
    cart.

    Args:
        recipe_id: The custom recipe ULID to update.
        name: Recipe name.
        ingredients: Flat list of ingredient strings with quantities.
        instructions: Flat list of step strings (embed weights in each step).
        hints: Optional tips appended as a hints block (shown below steps in
            the Cookidoo app).
        servings: Number of servings (default 4).
        prep_time_minutes: Active / prep time in minutes (default 10).
        total_time_minutes: Total time including passive time, in minutes (default 30).
        tools: Optional device tags such as ``["TM6", "TM5"]``. Omit to keep
            the current tags; pass ``[]`` to clear them.
        confirmed: Must be true after explicit user approval.
    """
    _require_confirmed(confirmed)
    if not _is_custom_recipe_id(recipe_id):
        raise ValueError(
            f"{recipe_id!r} looks like a stock recipe ID — only custom ULIDs can be edited."
        )
    return await _patch_custom_recipe(
        recipe_id=recipe_id,
        name=name,
        ingredients=ingredients,
        instructions=instructions,
        hints=hints,
        servings=servings,
        prep_time_minutes=prep_time_minutes,
        total_time_minutes=total_time_minutes,
        tools=tools,
        keep_current=True,
        op_label="edit_custom_recipe",
    )


async def _patch_custom_recipe(
    *,
    recipe_id: str,
    name: str,
    ingredients: list[str],
    instructions: list[str],
    hints: list[str] | None,
    servings: int,
    prep_time_minutes: int,
    total_time_minutes: int,
    op_label: str,
    tools: list[str] | None = None,
    keep_current: bool = False,
) -> dict[str, Any]:
    api = await _client.api()
    language = api._cfg.localization.language
    path = f"created-recipes/{language}/{recipe_id}"
    if keep_current and tools is None:
        current = await _client.raw_request("GET", path)
        if current.get("status") != 200 or not isinstance(current.get("body"), dict):
            raise RuntimeError(f"{op_label}: could not read current recipe: {current}")
        tools = list((current["body"].get("recipeContent") or {}).get("tool") or [])
    body: dict[str, Any] = {
        "name": name,
        "tools": tools or [],
        "yield": {"value": servings, "unitText": "portion"},
        "prepTime": prep_time_minutes * 60,
        "cookTime": 0,
        "totalTime": total_time_minutes * 60,
        "ingredients": [{"type": "INGREDIENT", "text": ing} for ing in ingredients],
        "instructions": [{"type": "STEP", "text": step} for step in instructions],
        "hints": "\n".join(hints) if hints else "",
        "workStatus": "PRIVATE",
        "recipeMetadata": {"requiresAnnotationsCheck": False},
    }
    if not keep_current:
        # Omitting the image keys keeps the current image; sending null resets it.
        body["image"] = None
        body["isImageOwnedByUser"] = False
    result = await _client.raw_request("PATCH", path, body=body)
    if result.get("status") != 200:
        raise RuntimeError(f"{op_label} PATCH failed: {result}")
    url = f"https://cookidoo.international/created-recipes/{language}/{recipe_id}"
    return {
        "success": True,
        "recipe_id": recipe_id,
        "url": url,
        "name": name,
        "servings": servings,
        "prep_time_minutes": prep_time_minutes,
        "total_time_minutes": total_time_minutes,
        "ingredient_count": len(ingredients),
        "step_count": len(instructions),
        "hint_count": len(hints) if hints else 0,
        "tools": tools or [],
    }


@mcp.tool(annotations=MUTATION_TOOL_ANNOTATIONS)
async def create_custom_recipe(
    name: str,
    ingredients: list[str],
    instructions: list[str],
    hints: list[str] | None = None,
    servings: int = 4,
    prep_time_minutes: int = 10,
    total_time_minutes: int = 30,
    confirmed: bool = False,
) -> dict[str, Any]:
    """Create a new custom (user-created) Cookidoo recipe.

    Two-step API dance under the hood: POST ``created-recipes/{lang}`` with
    just the name to mint a ULID, then PATCH the full body onto it. Returns
    the same envelope as ``edit_custom_recipe`` — including the new ULID as
    ``recipe_id`` and the recipe URL — so callers can immediately schedule
    it via ``add_to_calendar``.

    Per-step ingredient weights should be embedded in each instruction string
    (e.g. ``"Sear — 600 g arctic char, 2 tbsp olive oil: Pat fillets dry…"``).
    The ``ingredients`` list is still required — it feeds the Cookidoo shopping
    cart.

    Args:
        name: Recipe name.
        ingredients: Flat list of ingredient strings with quantities.
        instructions: Flat list of step strings (embed weights in each step).
        hints: Optional tips appended as a hints block (shown below steps).
        servings: Number of servings (default 4).
        prep_time_minutes: Active / prep time in minutes (default 10).
        total_time_minutes: Total time including passive time, in minutes (default 30).
        confirmed: Must be true after explicit user approval.
    """
    _require_confirmed(confirmed)
    api = await _client.api()
    language = api._cfg.localization.language
    stub_path = f"created-recipes/{language}"
    stub = await _client.raw_request("POST", stub_path, body={"recipeName": name})
    if stub.get("status") != 200:
        raise RuntimeError(f"create_custom_recipe POST failed: {stub}")
    stub_body = stub.get("body") or {}
    if isinstance(stub_body, str):
        # Server occasionally returns JSON as a string body — decode defensively.
        stub_body = json.loads(stub_body)
    recipe_id = stub_body.get("recipeId")
    if not recipe_id:
        raise RuntimeError(f"create_custom_recipe: POST returned no recipeId: {stub}")
    return await _patch_custom_recipe(
        recipe_id=recipe_id,
        name=name,
        ingredients=ingredients,
        instructions=instructions,
        hints=hints,
        servings=servings,
        prep_time_minutes=prep_time_minutes,
        total_time_minutes=total_time_minutes,
        op_label="create_custom_recipe",
    )


# ---------------------------------------------------------------------------
# Backwards-compatible tools
# ---------------------------------------------------------------------------

@mcp.tool(annotations=READ_ONLY_TOOL_ANNOTATIONS)
async def search_recipes(query: str, max_results: int = 10) -> list[dict[str, Any]]:
    """Search Cookidoo recipes by name, ingredient, or cuisine.

    Args:
        query: Free-text search term (e.g. "pasta tomato", "chicken curry", "gluten free cake").
        max_results: Maximum number of results to return (default 10). The
            server returns at most 20 results per call regardless of this value.
    """
    return await cookidoo_search_recipes(query, max_results)


# ---------------------------------------------------------------------------
# Priority 2 — Recipe Details & Shopping List
# ---------------------------------------------------------------------------

@mcp.tool(annotations=READ_ONLY_TOOL_ANNOTATIONS)
async def get_recipe_details(recipe_id: str) -> dict[str, Any]:
    """Get full details for a recipe: ingredients, timing, nutrition, categories, difficulty.

    Args:
        recipe_id: The Cookidoo recipe ID (e.g. "r907001").
    """
    return await _get_recipe_payload(recipe_id)


@mcp.tool(annotations=READ_ONLY_TOOL_ANNOTATIONS)
async def get_shopping_list() -> list[dict[str, Any]]:
    """Get the current shopping list — all ingredient items with quantities and ownership status."""
    return await cookidoo_get_shopping_list()


@mcp.tool(annotations=MUTATION_TOOL_ANNOTATIONS)
async def add_to_shopping_list(
    recipe_ids: list[str], confirmed: bool = False
) -> list[dict[str, Any]]:
    """Add recipe ingredients to the shopping list.

    Args:
        recipe_ids: List of Cookidoo recipe IDs whose ingredients to add.
        confirmed: Must be true after explicit user approval.
    """
    _require_confirmed(confirmed)
    items = await _client.call(lambda api: api.add_ingredient_items_for_recipes(recipe_ids))
    return [_format_shopping_item(item) for item in items]


@mcp.tool(annotations=MUTATION_TOOL_ANNOTATIONS)
async def remove_from_shopping_list(
    recipe_ids: list[str], confirmed: bool = False
) -> list[dict[str, Any]]:
    """Remove recipe ingredients from the shopping list.

    Args:
        recipe_ids: List of Cookidoo recipe IDs whose ingredients to remove.
        confirmed: Must be true after explicit user approval.
    """
    _require_confirmed(confirmed)
    await _client.call(lambda api: api.remove_ingredient_items_for_recipes(recipe_ids))
    items = await _client.call(lambda api: api.get_ingredient_items())
    return [_format_shopping_item(item) for item in items]


@mcp.tool(annotations=MUTATION_TOOL_ANNOTATIONS)
async def clear_shopping_list(confirmed: bool = False) -> dict[str, str]:
    """Wipe the entire shopping list (removes all ingredient items)."""
    _require_confirmed(confirmed)
    await _client.call(lambda api: api.clear_shopping_list())
    return {"status": "ok", "message": "Shopping list cleared."}


# ---------------------------------------------------------------------------
# Additional shopping-list items (ad-hoc, not tied to a recipe)
# ---------------------------------------------------------------------------

@mcp.tool(annotations=READ_ONLY_TOOL_ANNOTATIONS)
async def get_additional_items() -> list[dict[str, Any]]:
    """Get ad-hoc additional shopping-list items (items not tied to a recipe)."""
    items = await _client.call(lambda api: api.get_additional_items())
    return [_format_shopping_item(item) for item in items]


@mcp.tool(annotations=MUTATION_TOOL_ANNOTATIONS)
async def add_additional_items(
    item_names: list[str], confirmed: bool = False
) -> list[dict[str, Any]]:
    """Add ad-hoc items to the shopping list (not tied to a recipe).

    Args:
        item_names: List of free-form item strings (e.g. "4 kg poteter, små gule").
            The Cookidoo shopping list has no separate quantity field for
            additional items — embed the quantity in the name.
        confirmed: Must be true after explicit user approval.
    """
    _require_confirmed(confirmed)
    items = await _client.call(lambda api: api.add_additional_items(item_names))
    return [_format_shopping_item(item) for item in items]


@mcp.tool(annotations=MUTATION_TOOL_ANNOTATIONS)
async def remove_additional_items(
    item_ids: list[str], confirmed: bool = False
) -> dict[str, str]:
    """Remove ad-hoc additional shopping-list items by id.

    Args:
        item_ids: List of additional-item IDs to remove (get IDs via
            `get_additional_items`).
        confirmed: Must be true after explicit user approval.
    """
    _require_confirmed(confirmed)
    await _client.call(lambda api: api.remove_additional_items(item_ids))
    return {"status": "ok", "removed": str(len(item_ids))}


# ---------------------------------------------------------------------------
# Priority 3 — Meal Calendar
# ---------------------------------------------------------------------------

async def _read_back_day(target: date) -> dict[str, Any]:
    """Re-fetch the actual state of a single calendar day (stock + custom merged).

    Use this after any calendar mutation rather than trusting the write call's
    response body — both add_custom_recipes_to_calendar and remove_*_from_calendar
    return responses that don't reflect the side effect (custom recipes missing
    after add, removed recipes still present after delete).
    """
    days, custom_ids_by_day = await asyncio.gather(
        _client.call(lambda api, t=target: api.get_recipes_in_calendar_week(t)),
        _fetch_custom_recipe_ids_for_week(target),
    )
    target_key = target.isoformat()
    matching_day = next((d for d in days if d.id == target_key), None)
    custom_ids = custom_ids_by_day.get(target_key, [])
    custom_recipes = await _fetch_custom_recipes(set(custom_ids))
    extras = [custom_recipes[rid] for rid in custom_ids if rid in custom_recipes]

    if matching_day is not None:
        return _format_calendar_day(matching_day, extra_recipes=extras)
    return {
        "id": target_key,
        "title": target_key,
        "recipes": [_format_recipe_summary(r) for r in extras],
    }


@mcp.tool(annotations=READ_ONLY_TOOL_ANNOTATIONS)
async def get_calendar_week(date: str = "") -> list[dict[str, Any]]:
    """View the meal plan for the week containing the given date.

    Args:
        date: ISO date string (e.g. "2025-03-15"). Defaults to today.
    """
    target = _parse_date(date or None)
    days, custom_ids_by_day = await asyncio.gather(
        _client.call(lambda api, t=target: api.get_recipes_in_calendar_week(t)),
        _fetch_custom_recipe_ids_for_week(target),
    )
    all_custom_ids = {rid for ids in custom_ids_by_day.values() for rid in ids}
    custom_recipes = await _fetch_custom_recipes(all_custom_ids)
    return [
        _format_calendar_day(
            day,
            extra_recipes=[
                custom_recipes[rid]
                for rid in custom_ids_by_day.get(day.id, [])
                if rid in custom_recipes
            ],
        )
        for day in days
    ]


@mcp.tool(annotations=MUTATION_TOOL_ANNOTATIONS)
async def add_to_calendar(
    recipe_ids: list[str], date: str, confirmed: bool = False
) -> dict[str, Any]:
    """Schedule recipes for a specific day in the meal calendar.

    Returns a confirmation envelope with the actual post-call day state
    (re-read after the mutation), since the underlying API responses can
    be misleading for custom recipes.

    Args:
        recipe_ids: List of Cookidoo recipe IDs to add.
        date: ISO date string for the target day (e.g. "2025-03-15").
        confirmed: Must be true after explicit user approval.
    """
    _require_confirmed(confirmed)
    target = _parse_date(date)

    standard_ids = [rid for rid in recipe_ids if not _is_custom_recipe_id(rid)]
    custom_ids = [rid for rid in recipe_ids if _is_custom_recipe_id(rid)]

    if standard_ids:
        await _client.call(lambda api, t=target, s=standard_ids: api.add_recipes_to_calendar(t, s))
    if custom_ids:
        await _client.call(lambda api, t=target, c=custom_ids: api.add_custom_recipes_to_calendar(t, c))

    day = await _read_back_day(target)
    scheduled_ids = {r["id"] for r in day["recipes"]}
    missing = [rid for rid in recipe_ids if rid not in scheduled_ids]
    return {
        "success": not missing,
        "action": "added",
        "recipe_ids": recipe_ids,
        "date": target.isoformat(),
        "missing_after_readback": missing,
        "day": day,
    }


@mcp.tool(annotations=MUTATION_TOOL_ANNOTATIONS)
async def remove_from_calendar(
    recipe_id: str, date: str, confirmed: bool = False
) -> dict[str, Any]:
    """Remove a recipe from a specific day in the meal calendar.

    Returns a confirmation envelope with the actual post-call day state
    (re-read after the mutation), since the underlying API response can
    still show the removed recipe.

    Args:
        recipe_id: The Cookidoo recipe ID to remove.
        date: ISO date string for the target day (e.g. "2025-03-15").
        confirmed: Must be true after explicit user approval.
    """
    _require_confirmed(confirmed)
    target = _parse_date(date)
    # Both SDK remove methods (stock + custom) parse (await r.json())["content"]
    # but the real DELETE response carries content=null (sometimes just a
    # {"message":"Recipe was removed","content":null,code:null} envelope),
    # raising "'NoneType' object is not subscriptable" even though the
    # server-side delete succeeded. Bypass the SDK for both paths. Custom
    # recipes require ?recipeSource=CUSTOMER; stock omits it.
    api = await _client.api()
    language = api.localization.language
    query = {"recipeSource": "CUSTOMER"} if _is_custom_recipe_id(recipe_id) else None
    resp = await _client.raw_request(
        "DELETE",
        f"planning/{language}/api/my-day/{target.isoformat()}/recipes/{recipe_id}",
        query=query,
    )
    if resp["status"] >= 400:
        raise RuntimeError(
            f"Recipe DELETE failed: {resp['status']} {resp['body']}"
        )

    day = await _read_back_day(target)
    still_present = recipe_id in {r["id"] for r in day["recipes"]}
    return {
        "success": not still_present,
        "action": "removed",
        "recipe_id": recipe_id,
        "date": target.isoformat(),
        "still_present_after_readback": still_present,
        "day": day,
    }
