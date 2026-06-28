from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from .client import SCBClient

# SCB's PxWebApi rejects single queries above ~150,000 cells. Stay well under.
SCB_CELL_LIMIT = 150_000
CHUNK_CELL_TARGET = 100_000

mcp = FastMCP("scb")
client = SCBClient(language="sv")


@mcp.tool()
async def navigate(path: str = "") -> Any:
    """List children of an SCB catalog node.

    SCB's catalog is a tree: ssd -> subject area -> ... -> table.
    Use path="" for the root. Each child has type "l" (level, drill deeper)
    or "t" (table, queryable). Drill down by appending child.id to the path,
    e.g. "BE", then "BE/BE0101", then "BE/BE0101/BE0101A".
    """
    return await client.get_node(path)


@mcp.tool()
async def get_table_metadata(table_id: str) -> Any:
    """Get full metadata for a table: variables, value codes, time range, units.

    table_id is the full slash-separated path, e.g. "BE/BE0101/BE0101A/BefolkningNy".
    The response has a variables[] array; each variable has code, valueTexts[],
    values[] and flags like elimination/time. Call this before query_table.
    """
    return await client.get_node(table_id)


@mcp.tool()
async def query_table(
    table_id: str,
    query: list[dict],
    response_format: str = "json",
) -> Any:
    """Run a single PxWebApi query against an SCB table.

    query is a list of {code, selection} objects, one per variable to filter.
    Example:
      [{"code": "Region", "selection": {"filter": "item", "values": ["00"]}},
       {"code": "Tid",    "selection": {"filter": "item", "values": ["2024M01"]}}]

    selection.filter: "item" (specific values), "all" ("*"), "top" (top N).
    Omitting a variable returns its default (typically all non-eliminated values).

    response_format: "json" (default), "json-stat2", "csv", or "px".

    Note: SCB rejects queries above ~150,000 cells. For larger queries use
    query_table_chunked.
    """
    body = {"query": query, "response": {"format": response_format}}
    return await client.query_table(table_id, body)


def _estimate_cells(query: list[dict], metadata: dict) -> int:
    """Cells = product of selected value counts per variable. Unspecified vars
    default to their full value list (minus eliminable ones we can't know about)."""
    var_sizes: dict[str, int] = {}
    for var in metadata.get("variables", []):
        code = var.get("code", "")
        var_sizes[code] = max(1, len(var.get("values", []) or []))

    selected_codes = {q["code"] for q in query if "code" in q}
    cells = 1
    for q in query:
        sel = q.get("selection", {}) or {}
        values = sel.get("values") or []
        filt = sel.get("filter", "item")
        if filt == "all":
            size = var_sizes.get(q["code"], 1)
        elif filt == "top":
            size = int(values[0]) if values else 1
        else:
            size = max(1, len(values))
        cells *= size

    for code, size in var_sizes.items():
        if code not in selected_codes:
            cells *= size
    return cells


def _pick_chunk_variable(
    query: list[dict], metadata: dict, preferred: str | None
) -> tuple[str, list[str]]:
    """Pick a variable to chunk over and return (code, list of values to iterate).

    Preference: explicit preferred -> time dimension -> largest unspecified var."""
    vars_meta = {v.get("code", ""): v for v in metadata.get("variables", [])}

    def values_for(code: str) -> list[str]:
        v = vars_meta.get(code, {})
        # Honor an existing item-filter in the query if present
        for q in query:
            if q.get("code") == code:
                sel = q.get("selection", {}) or {}
                if sel.get("filter") == "item" and sel.get("values"):
                    return list(sel["values"])
        return list(v.get("values", []) or [])

    if preferred and preferred in vars_meta:
        return preferred, values_for(preferred)

    for code, v in vars_meta.items():
        if v.get("time"):
            return code, values_for(code)

    # Fall back to the largest variable
    largest = max(vars_meta.items(), key=lambda kv: len(kv[1].get("values", []) or []))
    return largest[0], values_for(largest[0])


@mcp.tool()
async def query_table_chunked(
    table_id: str,
    query: list[dict] | None = None,
    chunk_by: str | None = None,
    chunk_size: int | None = None,
    response_format: str = "json",
) -> dict:
    """Run a large query against SCB by auto-splitting it under the ~150k cell limit.

    Use this when you want everything from a table or a wide slice that would
    otherwise exceed SCB's per-request cell ceiling. The tool:
      1. Fetches table metadata to know variable sizes.
      2. Estimates the total cell count for `query`.
      3. If under the limit, runs one request and returns it.
      4. Otherwise picks a variable to iterate over (explicit chunk_by, else the
         time dimension, else the largest variable), chooses a chunk_size that
         keeps each sub-query under ~100k cells, and concatenates the data[] arrays.

    Returns {table_id, total_chunks, chunk_variable, columns, data, metadata}.
    The merged data[] is the union of all chunk data[] rows. `columns` comes from
    the first chunk. `metadata` echoes the first chunk's metadata block.
    """
    query = query or []
    metadata = await client.get_node(table_id)
    estimated = _estimate_cells(query, metadata)

    if estimated <= SCB_CELL_LIMIT and not chunk_by:
        body = {"query": query, "response": {"format": response_format}}
        result = await client.query_table(table_id, body)
        return {
            "table_id": table_id,
            "total_chunks": 1,
            "chunk_variable": None,
            "columns": result.get("columns", []),
            "data": result.get("data", []),
            "metadata": result.get("metadata"),
            "estimated_cells": estimated,
        }

    chunk_var, chunk_values = _pick_chunk_variable(query, metadata, chunk_by)
    if not chunk_values:
        raise ValueError(
            f"Cannot chunk: variable {chunk_var!r} has no values to iterate over"
        )

    # Build a per-chunk query with chunk_var replaced; cells of the *rest* is estimated by
    # estimating with the chunk variable forced to size 1.
    rest_query = [q for q in query if q.get("code") != chunk_var] + [
        {"code": chunk_var, "selection": {"filter": "item", "values": [chunk_values[0]]}}
    ]
    cells_per_value = max(1, _estimate_cells(rest_query, metadata))
    auto_chunk_size = max(1, CHUNK_CELL_TARGET // cells_per_value)
    size = chunk_size or auto_chunk_size

    merged_data: list = []
    columns: list = []
    first_metadata: Any = None
    total_chunks = 0

    for i in range(0, len(chunk_values), size):
        slice_values = chunk_values[i : i + size]
        chunk_query = [q for q in query if q.get("code") != chunk_var] + [
            {
                "code": chunk_var,
                "selection": {"filter": "item", "values": slice_values},
            }
        ]
        body = {"query": chunk_query, "response": {"format": response_format}}
        result = await client.query_table(table_id, body)
        total_chunks += 1
        if not columns:
            columns = result.get("columns", [])
            first_metadata = result.get("metadata")
        merged_data.extend(result.get("data", []))

    return {
        "table_id": table_id,
        "total_chunks": total_chunks,
        "chunk_variable": chunk_var,
        "chunk_size": size,
        "columns": columns,
        "data": merged_data,
        "metadata": first_metadata,
        "estimated_cells": estimated,
    }


@mcp.tool()
async def search_tables(
    keyword: str,
    start_path: str = "",
    max_results: int = 500,
    max_depth: int = 10,
) -> list[dict]:
    """Walk the SCB catalog tree and return tables whose id or text matches keyword.

    SCB has no native search endpoint, so this BFS the tree client-side.
    Defaults are generous; raise max_results / max_depth for exhaustive sweeps.
    Each tree node consumes one request; the client throttles to stay under
    SCB's 30 req / 10 s limit. Returns [{id, path, text}, ...].
    """
    needle = keyword.lower()
    results: list[dict] = []
    queue: list[tuple[str, int]] = [(start_path, 0)]

    while queue and len(results) < max_results:
        path, depth = queue.pop(0)
        try:
            children = await client.get_node(path)
        except Exception:
            continue
        if not isinstance(children, list):
            continue
        for child in children:
            child_id = child.get("id", "")
            child_path = f"{path}/{child_id}".lstrip("/") if path else child_id
            text = child.get("text", "")
            if child.get("type") == "t":
                if needle in text.lower() or needle in child_id.lower():
                    results.append({"id": child_id, "path": child_path, "text": text})
                    if len(results) >= max_results:
                        break
            elif child.get("type") == "l" and depth < max_depth:
                queue.append((child_path, depth + 1))
    return results
