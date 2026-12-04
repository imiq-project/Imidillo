"""
Neo4j MCP Server for the Magdeburg Campus Mobility Assistant.
Exposes raw Cypher execution, schema introspection, and search tools
so that a ReAct agent can autonomously query the campus graph database.
"""

import heapq
import json
import math
import re
import sys
import os
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastmcp import FastMCP
from neo4j import GraphDatabase, Query, READ_ACCESS

from config import (
    NEO4J_URI, NEO4J_USERNAME, NEO4J_PASSWORD, NEO4J_DATABASE, DEPARTURES_PLAN_ROUTES,
)
from mcp_servers._place_resolver import (
    _MIN_SIMILARITY,
    _STRONG_SIMILARITY,
    _lucene_escape,
    _norm_text,
    decide_place,
    is_self_reference,
    name_similarity,
    need_user_location,
    resolve_place_candidates,
)
from mcp_servers._traffic_helpers import haversine_m
from mcp_servers._departures import (
    Leg, StopRef, best_confirmed, clock, departure_board, plan_departures, unusable_line,
)
from mcp_servers._trip_plan import (
    SHORT_WALK_S, choose_trip, merge_trips, needs_short_walk_lookup, route_from_trip,
)
from clients.departures_client import build_provider
from datetime import datetime, timezone

# Real departure times (timetable + live delays) for transit answers; None
# when switched off — every use then falls back to the distance estimate.
_departures = build_provider()
from mcp_servers._geocode import (
    geocode_fallback_candidates,
    looks_like_street_address,
    short_label,
)

_DEFAULT_QUERY_TIMEOUT = 8.0


def _q(cypher: str, timeout: float = _DEFAULT_QUERY_TIMEOUT) -> Query:
    """Wrap a Cypher string in a Query object with a per-query timeout."""
    return Query(cypher, timeout=timeout)

mcp = FastMCP("neo4j-campus", instructions=(
    "Static campus data: Buildings, Stops, POIs, Streets, Landmarks, Areas, "
    "and transit Lines. LIVE sensor values (weather, parking, traffic) live "
    "in FIWARE — do NOT ask this server for current readings."
))

# ---------------------------------------------------------------------------
# Driver (module-level singleton, read-only). Shared with neo4j_tools via
# `neo4j_tools.get_default_driver()`.
# ---------------------------------------------------------------------------
_driver = GraphDatabase.driver(
    NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD),
    connection_acquisition_timeout=5.0,
    connection_timeout=3.0,
    max_connection_pool_size=50,
    # Aura/cloud load balancers silently drop idle TCP connections; without
    # these, the first query after an idle gap fails with "defunct connection"
    # and stalls the agent until its 90s timeout.
    max_connection_lifetime=300,
    keep_alive=True,
    liveness_check_timeout=60,
)


def _run_read(cypher: str, params: dict = None, timeout: float = _DEFAULT_QUERY_TIMEOUT) -> list[dict]:
    """Execute a read-only Cypher query and return results as list of dicts.

    `timeout` is a per-query server-side timeout (seconds) enforced by Neo4j.

    The session runs in READ access mode so the server rejects any write
    (including write procedures like apoc.create/refactor.* that slip past the
    text-level allow-list) with "Writing in read access mode not allowed".
    """
    with _driver.session(
        database=NEO4J_DATABASE, default_access_mode=READ_ACCESS
    ) as session:
        result = session.run(_q(cypher, timeout=timeout), parameters=params or {})
        return [dict(record) for record in result]


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

# Campus building lookup — one reliable primitive that resolves a campus
# building AND traverses its location context. A building NUMBER matches the
# campus building by its zero-padded alias ONLY, so unrelated OSM "Gebäude N"
# address buildings are never returned. Replaces several brittle prompt rules.
_BUILDING_NUM_RE = re.compile(
    r'(?:geb(?:\.|aeude|äude)?|building|bldg)\s*0*(\d{1,2})\b|^\s*0*(\d{1,2})\s*$',
    re.IGNORECASE,
)


def _extract_building_number(q: str):
    m = _BUILDING_NUM_RE.search((q or "").strip())
    if not m:
        return None
    raw = m.group(1) or m.group(2)
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return None
    return n if 1 <= n <= 99 else None


_BUILDING_CTX_TAIL = """
    OPTIONAL MATCH (b)-[:ON_STREET]->(st:Street)
    OPTIONAL MATCH (b)-[adj:ADJACENT_TO]-(nb:Building)
    OPTIONAL MATCH (b)-[:NEAREST_STOP|ACCESSIBLE_STOP]->(stop:Stop)
    RETURN b.name AS name, b.function AS what, b.aliases AS aliases,
           b.departments AS departments, b.opening_hours AS opening_hours,
           b.latitude AS latitude, b.longitude AS longitude,
           collect(DISTINCT st.name) AS streets,
           collect(DISTINCT {n: nb.name, d: adj.distance_m}) AS adj_raw,
           collect(DISTINCT stop.name) AS stops
"""

# No LIMIT 1: a campus building can exist as TWO nodes carrying the same
# "Building NN" alias (the hand-curated one and one merged from OSM). Building
# 30, the library, is such a pair, and its opening hours sit on the node this
# lookup did not return — so "library hours" answered "not available".
_BUILDING_BY_NUMBER = (
    "MATCH (b:Building) WHERE ANY(a IN coalesce(b.aliases,[]) WHERE toLower(a) = $alias) "
    "WITH b LIMIT 4 " + _BUILDING_CTX_TAIL
)


def _merge_building_twins(primary: dict, others: list) -> dict:
    """Fill what `primary` lacks (opening hours, departments, street, stop,
    neighbours) from the other node(s) describing the same campus building."""
    out = dict(primary)
    for o in others:
        for field in ("opening_hours", "departments", "what"):
            if out.get(field) in (None, "", []) and o.get(field) not in (None, "", []):
                out[field] = o[field]
        for field in ("streets", "stops", "adj_raw"):
            have = list(out.get(field) or [])
            have += [x for x in (o.get(field) or []) if x not in have]
            out[field] = have
    return out


def _richest_first(rows: list) -> list:
    """The hand-described node first: most aliases, then the longest description."""
    return sorted(rows, key=lambda r: (-len(r.get("aliases") or []), -len(r.get("what") or "")))

_BUILDING_BY_KEYWORD = (
    "MATCH (b:Building) "
    "WHERE toLower(b.name) CONTAINS $q "
    "   OR ANY(a IN coalesce(b.aliases,[]) WHERE toLower(a) CONTAINS $q) "
    "   OR toLower(coalesce(b.function,'')) CONTAINS $q "
    "WITH b, (CASE WHEN b.source IS NULL THEN 0 ELSE 1 END) AS cr, "
    "        (CASE WHEN toLower(b.name) = $q THEN 0 "
    "              WHEN ANY(a IN coalesce(b.aliases,[]) WHERE toLower(a) = $q) THEN 1 "
    "              WHEN toLower(b.name) CONTAINS $q THEN 2 ELSE 3 END) AS mr "
    "ORDER BY cr, mr, size(b.name) LIMIT 1 " + _BUILDING_CTX_TAIL
)


@mcp.tool()
def get_building(query: str) -> str:
    """Look up an OVGU CAMPUS building and return WHAT it is plus WHERE it is.

    Use this for ANY "where is / what is <building>" question — "building 3",
    "gebäude 12", "the rectorate", "Faculty of Computer Science", "library".
    Resolves campus buildings reliably: a building NUMBER matches the campus
    building exactly via its alias and will NEVER return an unrelated OSM
    "Gebäude N" address building elsewhere in the city. Also traverses the graph
    for the building's street, neighbouring buildings, and nearest transit stop,
    so you can describe its location concretely. Coordinates are included for the
    map card — describe location in words, don't read coordinates aloud.

    Args:
        query: building number / name / alias, e.g. "building 3", "gebäude 12",
               "rektorat", "Faculty of Electrical Engineering", "library".

    Returns:
        JSON: {found, name, what, on_street, adjacent_buildings, nearest_stop,
        departments, opening_hours, latitude, longitude}, or {found: false}.
    """
    q = (query or "").strip()
    if not q:
        return json.dumps({"found": False, "error": "empty query"})
    num = _extract_building_number(q)
    if num is not None:
        rows = _richest_first(_run_read(_BUILDING_BY_NUMBER, {"alias": f"building {num:02d}"},
                                        timeout=6.0))
        if not rows:
            return json.dumps({"found": False, "query": query})
        r = _merge_building_twins(rows[0], rows[1:])
    else:
        rows = _run_read(_BUILDING_BY_KEYWORD, {"q": q.lower()}, timeout=6.0)
        if not rows:
            return json.dumps({"found": False, "query": query})
        r = rows[0]
        alias = next((a for a in (r.get("aliases") or [])
                      if str(a).lower().startswith("building ")), None)
        if alias:
            try:
                twins = _run_read(_BUILDING_BY_NUMBER, {"alias": str(alias).lower()}, timeout=6.0)
            except Exception:
                twins = []
            r = _merge_building_twins(r, [t for t in twins if t.get("name") != r.get("name")])
    adj = [x for x in (r.get("adj_raw") or []) if x and x.get("n") and x.get("n") != r.get("name")]
    adj.sort(key=lambda x: x["d"] if x.get("d") is not None else 9e9)
    streets = [s for s in (r.get("streets") or []) if s]
    stops = [s for s in (r.get("stops") or []) if s]
    campus_alias = next((a for a in (r.get("aliases") or []) if str(a).lower().startswith("building ")), None)
    return json.dumps({
        "found": True,
        "name": r.get("name"),
        "campus_alias": campus_alias,
        "what": r.get("what"),
        "departments": r.get("departments"),
        "opening_hours": r.get("opening_hours"),
        "on_street": streets[0] if streets else None,
        "adjacent_buildings": [x["n"] for x in adj[:3]],
        "nearest_stop": stops[0] if stops else None,
        "latitude": r.get("latitude"),
        "longitude": r.get("longitude"),
    }, default=str)

_NODES_QUERY = """
    CALL db.labels() YIELD label
    CALL {
        WITH label
        MATCH (n) WHERE label IN labels(n)
        WITH n LIMIT 1
        RETURN keys(n) AS props
    }
    CALL {
        WITH label
        MATCH (n) WHERE label IN labels(n)
        RETURN count(n) AS cnt
    }
    RETURN label, props, cnt
    ORDER BY cnt DESC
"""

_RELS_QUERY = """
    CALL db.relationshipTypes() YIELD relationshipType AS type
    CALL {
        WITH type
        MATCH (a)-[r]->(b) WHERE type(r) = type
        WITH a, r, b LIMIT 1
        RETURN keys(r) AS props, labels(a)[0] AS from_label, labels(b)[0] AS to_label
    }
    RETURN type, props, from_label, to_label
"""

_DOMAIN_NOTES = """## Important Notes

- Building names are like 'Building 03', 'Building 27' (zero-padded)
- Stop names are prefixed with 'Magdeburg ', e.g. 'Magdeburg Hauptbahnhof'
- POI types include: Restaurant, Cafe, Bar, Shop, etc.
- POIs have 'cuisine' property (e.g. 'turkish', 'italian')
- NEARBY relationships have distance_m, walk_time_min, tier, category properties
- NEXT_STOP relationships have 'line', 'direction', 'order' properties
- Use point.distance() for geographic distance calculations
- Coordinates are stored as latitude/longitude properties on nodes"""


# Enum-like properties sampled at startup so the agent sees real distinct values
# instead of guessing string literals (case, spelling, coarse vs. specific buckets).
# Each entry: (kind, label_or_reltype, property, is_list_property)
_VALUE_CATALOG_SPECS = [
    ("node", "POI",      "type",            False),
    ("node", "POI",      "cuisine",         False),
    ("node", "POI",      "price_range",     False),
    ("node", "POI",      "dietary_options", True),
    ("node", "Building", "fiware_type",     False),
    ("node", "Line",     "type",            False),
    ("node", "Street",   "highway_type",    False),
    ("rel",  "NEARBY",   "category",        False),
    ("rel",  "NEARBY",   "tier",            False),
    ("rel",  "NEXT_STOP","line",            False),
    ("rel",  "NEXT_STOP","direction",       False),
]

_CATALOG_LIMIT = 15
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _catalog_query(kind: str, label: str, prop: str, is_list: bool, limit: int) -> str:
    if kind == "node":
        if is_list:
            return (
                f"MATCH (n:{label}) WHERE n.{prop} IS NOT NULL "
                f"UNWIND n.{prop} AS v "
                f"RETURN DISTINCT v AS value, count(*) AS cnt "
                f"ORDER BY cnt DESC LIMIT {limit}"
            )
        return (
            f"MATCH (n:{label}) WHERE n.{prop} IS NOT NULL "
            f"RETURN DISTINCT n.{prop} AS value, count(*) AS cnt "
            f"ORDER BY cnt DESC LIMIT {limit}"
        )
    return (
        f"MATCH ()-[r:{label}]->() WHERE r.{prop} IS NOT NULL "
        f"RETURN DISTINCT r.{prop} AS value, count(*) AS cnt "
        f"ORDER BY cnt DESC LIMIT {limit}"
    )


def build_value_catalog() -> str:
    # Snapshot distinct values of enum-like properties at startup so the agent
    # filters on real strings (exact case) instead of guesses.
    lines = ["## Property Value Catalog (sampled from live DB at startup)",
             "", "Values are case-sensitive. Use these exact strings in filters.",
             "If you need values for a property not listed here, call "
             "`sample_values(kind, label, property)`.", ""]

    for kind, label, prop, is_list in _VALUE_CATALOG_SPECS:
        cypher = _catalog_query(kind, label, prop, is_list, _CATALOG_LIMIT)
        try:
            rows = _run_read(cypher, timeout=15.0)
        except Exception as e:
            lines.append(f"- **{label}.{prop}**: (error: {e})")
            continue

        if not rows:
            lines.append(f"- **{label}.{prop}**: (no values)")
            continue

        parts = [f"`{r['value']}` ({r['cnt']})" for r in rows]
        tag = "LIST" if is_list else ("rel" if kind == "rel" else "node")
        lines.append(f"- **{label}.{prop}** [{tag}]: {', '.join(parts)}")

    return "\n".join(lines)


@mcp.tool()
def sample_values(kind: str, label: str, property: str, limit: int = 15, is_list: bool = False) -> str:
    """Return the TOP-N distinct values of a property with their counts, ordered by frequency.

    This is a DISCOVERY tool — use it when a filter returns unexpectedly empty to reveal
    the exact case-sensitive enum strings that exist in the graph. The result is truncated
    to `limit` entries (default 15), so it is NOT a full enumeration. If you need complete
    counts (e.g. "how many X per Y"), use `execute_cypher` with `COUNT` + `GROUP BY`.

    Args:
        kind: 'node' for node labels, 'rel' for relationship types.
        label: node label (e.g. 'POI', 'Building') or relationship type (e.g. 'NEARBY').
        property: property name (e.g. 'type', 'cuisine', 'category', 'tier').
        limit: max distinct values to return (default 15, capped at 100).
        is_list: set True if the property is a LIST (e.g. POI.dietary_options).

    Examples:
        sample_values('node', 'POI', 'type')
        sample_values('rel',  'NEARBY', 'category')
        sample_values('node', 'POI', 'dietary_options', is_list=True)
    """
    if kind not in ("node", "rel"):
        return json.dumps({"error": "kind must be 'node' or 'rel'"})
    if not _IDENT_RE.match(label):
        return json.dumps({"error": f"invalid label/reltype: {label!r}"})
    if not _IDENT_RE.match(property):
        return json.dumps({"error": f"invalid property name: {property!r}"})
    limit = max(1, min(int(limit), 100))

    cypher = _catalog_query(kind, label, property, bool(is_list), limit)
    try:
        return json.dumps(_run_read(cypher), indent=2, default=str)
    except Exception as e:
        return json.dumps({"error": f"sample_values failed: {e}"})


def build_structural_schema() -> str:
    # Single source of truth for node labels + relationship types.
    # Called at agent init to inject into the system prompt, and by get_schema() for external MCP clients.
    schema_parts = []

    try:
        node_results = _run_read(_NODES_QUERY, timeout=15.0)
        schema_parts.append("## Node Labels\n")
        for row in node_results:
            label = row.get("label", "?")
            props = row.get("props", [])
            cnt = row.get("cnt", 0)
            schema_parts.append(f"- **{label}** ({cnt} nodes): {', '.join(sorted(props))}")
    except Exception as e:
        schema_parts.append(f"Node labels error: {e}")

    try:
        rel_results = _run_read(_RELS_QUERY, timeout=15.0)
        schema_parts.append("\n## Relationship Types\n")
        for row in rel_results:
            rtype = row.get("type", "?")
            props = row.get("props", [])
            from_l = row.get("from_label", "?")
            to_l = row.get("to_label", "?")
            prop_str = f" (props: {', '.join(sorted(props))})" if props else ""
            schema_parts.append(f"- (:{from_l})-[:{rtype}]->(:{to_l}){prop_str}")
    except Exception as e:
        schema_parts.append(f"Relationship types error: {e}")

    return "\n".join(schema_parts)


# ---------------------------------------------------------------------------
# Schema — module-level CACHED SINGLETON, computed ONCE at import time so the
# get_schema tool reuses the same string. graph/system_prompt.py calls the
# builder functions directly and keeps its own cache.
# ---------------------------------------------------------------------------
try:
    CACHED_SCHEMA_STRING = build_structural_schema()
except Exception as _schema_err:  # pragma: no cover — startup-best-effort
    CACHED_SCHEMA_STRING = f"(schema unavailable at startup: {_schema_err})"


# ---------------------------------------------------------------------------
# Schema allow-list for validating LLM-generated Cypher (H21).
#
# SINGLE SOURCE OF TRUTH: graph/system_prompt.py renders these two sets into
# the prompt's CYPHER RULES, so the agent is told exactly what this check
# accepts. (They used to be two hand-kept copies that drifted: the prompt
# taught IN_BUILDING with worked examples while this check rejected it.)
# The graph also holds Brand / District nodes and BRANCH_OF edges
# (ingestion/osm_sync); they're deliberately not exposed to the agent yet.
# ---------------------------------------------------------------------------
VALID_LABELS = frozenset({
    "Stop", "Line", "Street", "Landmark", "Area", "Building", "POI",
})
VALID_REL_TYPES = frozenset({
    "SERVED_BY", "NEXT_STOP", "WALKING_DISTANCE", "BORDERED_BY", "SAME_STRUCTURE",
    "CONNECTED_INTERNALLY", "CONTIGUOUS_TO", "PROVIDES_COOLING_TO",
    "RECEIVES_COOLING_FROM", "SURROUNDS", "SURROUNDED_BY", "LOOKS_ALIKE",
    "HAS_LANDMARK", "FACES", "BEHIND_LANDMARK", "VIEWS", "CONTAINS", "NEAREST_STOP",
    "NEAR_BUILDING", "ON_STREET", "INTERSECTS", "NEARBY", "ADJACENT_TO",
    "NEAREST_BUILDING", "ACCESSIBLE_ROUTE", "ACCESSIBLE_STOP", "IN_BUILDING",
})

# Patterns to pull out label/reltype references from a Cypher source string.
# Labels appear as `:Label` — possibly followed by `|:Other` for alternatives.
# Rel types appear as `[:REL]`, `[r:REL]`, `[r:REL|OTHER]`, `[r:REL*1..3]`, etc.
_LABEL_RE = re.compile(r":([A-Z][A-Za-z0-9_]*)")
_REL_RE = re.compile(r"\[[^\]]*?:([A-Z_][A-Z0-9_]*(?:\s*\|\s*:?[A-Z_][A-Z0-9_]*)*)")

# Write/side-effect verbs disallowed for LLM queries (top-level; case-insensitive).
_WRITE_VERBS_RE = re.compile(
    r"\b(CREATE|DELETE|DETACH\s+DELETE|REMOVE|SET|MERGE|DROP)\b",
    re.IGNORECASE,
)

# `LOAD CSV` reads from an arbitrary URL/file path → SSRF + data exfiltration.
_LOAD_CSV_RE = re.compile(r"\bLOAD\s+CSV\b", re.IGNORECASE)

# Procedure CALLs are denied except this tiny read-only allow-list. Without it,
# read-mode procedures bypass every other guard: apoc.load.json/jdbc/csv reach
# arbitrary hosts (SSRF/exfiltration) and dbms.*/db.* leak config and internals.
# (Write procedures like apoc.create/refactor/periodic.* are also caught here
# AND rejected by the READ_ACCESS session — defence in depth.)
_ALLOWED_PROCEDURES = frozenset({
    "db.index.fulltext.querynodes",
    "db.index.fulltext.queryrelationships",
})

# Match `CALL proc.name(` or `CALL proc.name YIELD`, but NOT `CALL { subquery }`.
_PROC_CALL_RE = re.compile(r"\bCALL\s+(?!\{)([A-Za-z_][\w.]*)", re.IGNORECASE)


def _extract_labels_and_rels(cypher: str) -> tuple[set[str], set[str]]:
    """Return (labels, rel_types) referenced by the query. Rel patterns may
    contain alternatives (`[:A|B]`) or quantifiers (`[:A*1..3]`) — split on
    `|` and strip variable-length parts so we only classify bare type names."""
    # Strip line comments // ... and block comments /* ... */ cheaply.
    cleaned = re.sub(r"//.*?$", " ", cypher, flags=re.MULTILINE)
    cleaned = re.sub(r"/\*.*?\*/", " ", cleaned, flags=re.DOTALL)

    labels: set[str] = set()
    for m in _LABEL_RE.finditer(cleaned):
        labels.add(m.group(1))

    rels: set[str] = set()
    for m in _REL_RE.finditer(cleaned):
        # Match group may contain "A|B|:C"; split and clean each token.
        for alt in m.group(1).split("|"):
            alt = alt.strip().lstrip(":").strip()
            # Strip any *..N quantifier suffix
            alt = alt.split("*", 1)[0].strip()
            if alt:
                rels.add(alt)

    # Remove labels that were actually rel-type tokens we already captured.
    # (Conservative: if something appears both as a label-shaped `:X` and an
    # allowed rel type, prefer the rel-type classification.)
    labels -= rels

    return labels, rels


def _validate_cypher_allow_list(query: str) -> dict | None:
    """Reject queries that reference unknown labels/rel types, or that use
    write verbs. Returns an error dict when invalid, or None when clean."""
    # 1) forbid writes
    write_match = _WRITE_VERBS_RE.search(query)
    if write_match:
        verb = write_match.group(1).upper().strip()
        return {
            "error": "write_operation_not_allowed",
            "invalid_verb": verb,
            "hint": "This server is read-only. Remove CREATE/DELETE/REMOVE/SET/MERGE/DROP.",
        }

    # 2) forbid LOAD CSV (arbitrary URL/file access)
    if _LOAD_CSV_RE.search(query):
        return {
            "error": "load_csv_not_allowed",
            "hint": "This server is read-only and cannot load external data sources.",
        }

    # 3) forbid procedure CALLs outside the read-only allow-list
    for m in _PROC_CALL_RE.finditer(query):
        proc = m.group(1)
        if proc.lower() not in _ALLOWED_PROCEDURES:
            return {
                "error": "procedure_not_allowed",
                "invalid_procedure": proc,
                "hint": (
                    "Only plain read queries (MATCH/RETURN) and full-text search "
                    "are allowed. Procedure calls such as apoc.* and dbms.* are blocked."
                ),
                "allowed_procedures": sorted(_ALLOWED_PROCEDURES),
            }

    labels, rels = _extract_labels_and_rels(query)
    invalid_labels = sorted(l for l in labels if l not in VALID_LABELS)
    invalid_rels = sorted(r for r in rels if r not in VALID_REL_TYPES)

    if invalid_labels or invalid_rels:
        return {
            "error": "invalid_label_or_rel",
            "invalid": {
                "labels": invalid_labels,
                "relationship_types": invalid_rels,
            },
            "valid_labels": sorted(VALID_LABELS),
            "valid_relationship_types": sorted(VALID_REL_TYPES),
        }
    return None


@mcp.tool()
def get_schema() -> str:
    """Return the graph schema: node labels with their property keys,
    relationship types with their property keys, and example counts.
    Call this FIRST before writing any Cypher queries."""
    # Use the cached string — the schema does not change at runtime.
    return CACHED_SCHEMA_STRING + "\n\n" + _DOMAIN_NOTES


@mcp.tool()
def execute_cypher(query: str, params: str = "{}") -> str:
    """Execute a read-only Cypher query against the campus graph database.

    Args:
        query: A valid Cypher READ query (MATCH, RETURN, etc.). Write verbs
            (CREATE, DELETE, REMOVE, SET, MERGE, DROP), LOAD CSV, and procedure
            calls (apoc.*, dbms.*, db.* — except full-text search) are rejected.
            Only the valid labels/relationship types from the graph schema
            are accepted; unknown `:Label` or `[:REL]` references are rejected.
        params: JSON string of query parameters. Keys must match the
            `$placeholder` names inside the query text.

            Example — `params='{"name": "Building 03", "limit": 10}'`
            matches placeholders `$name` and `$limit` in the query.

    Returns:
        JSON array of result records, or an error message.

    Examples:
        execute_cypher("MATCH (b:Building) WHERE b.name = $name RETURN b", '{"name": "Building 03"}')
        execute_cypher("MATCH (s:Stop) RETURN s.name, s.lines LIMIT $limit", '{"limit": 10}')
        execute_cypher("MATCH (b:Building)-[r:NEARBY]->(p:POI) WHERE p.type = $t RETURN p.name, r.distance_m ORDER BY r.distance_m LIMIT 5", '{"t": "Restaurant"}')
    """
    # Safety: schema allow-list (labels/rels) + write-verb rejection.
    validation_error = _validate_cypher_allow_list(query)
    if validation_error is not None:
        return json.dumps(validation_error)

    try:
        parsed_params = json.loads(params) if isinstance(params, str) else params
    except json.JSONDecodeError as e:
        return json.dumps({"error": f"Invalid params JSON: {e}"})

    try:
        results = _run_read(query, parsed_params)

        # Convert Neo4j node/relationship objects to dicts
        serializable = []
        for record in results:
            row = {}
            for key, value in record.items():
                if hasattr(value, "items"):
                    row[key] = dict(value)
                elif isinstance(value, list):
                    row[key] = [dict(v) if hasattr(v, "items") else v for v in value]
                else:
                    row[key] = value
            serializable.append(row)

        return json.dumps(serializable, indent=2, default=str)
    except Exception as e:
        return json.dumps({"error": f"Cypher execution failed: {e}"})


def _get_line_direction(line: str, seg_from: str, seg_to: str) -> str | None:
    """Get the travel direction (terminal stop name) from NEXT_STOP edge direction property.

    A stop can have outgoing edges for the same line in BOTH directions (northbound
    and southbound). We must pick the edge that actually lies on a path to the
    destination — otherwise we may return the opposite terminal.
    """
    result = _run_read("""
        MATCH path = (a:Stop {name: $from})-[rels:NEXT_STOP*1..50]->(c:Stop {name: $to})
        WHERE ALL(rel IN rels WHERE rel.line = $line)
        RETURN rels[0].direction AS direction, size(rels) AS hops
        ORDER BY hops
        LIMIT 1
    """, {"from": seg_from, "to": seg_to, "line": line}, timeout=12.0)
    if result and result[0].get("direction"):
        # Format is "Origin → Terminal" — extract terminal
        parts = result[0]["direction"].split("→")
        if len(parts) == 2:
            return parts[1].strip()
    return None


# Transit pathfinding queries, run SEQUENTIALLY with early-exit (NOT bundled in
# one CALL{...UNION...} — that produced a pathological plan that timed out even
# though each strategy alone is sub-second). The line filter is INLINE
# ({line: line}) so Neo4j prunes per hop instead of expanding every *..50 path
# then filtering. Direct (0 transfers) is always preferred by the cost function
# (total_stops + 10*num_transfers), so trying it first and stopping is correct.
_TRANSIT_DIRECT_Q = """
    MATCH (a:Stop {name: $origin}), (b:Stop {name: $dest})
    UNWIND [l IN a.lines WHERE l IN b.lines] AS line
    MATCH path = (a)-[:NEXT_STOP*..50 {line: line}]->(b)
    WITH [s IN nodes(path) | s.name] AS stops,
         [rel IN relationships(path) | rel.line] AS lines,
         size(nodes(path)) AS total_stops
    RETURN stops, lines, total_stops AS len, 0 AS num_transfers
    ORDER BY total_stops LIMIT 1
"""

_TRANSIT_TRANSFER_Q = """
    MATCH (a:Stop {name: $origin}), (b:Stop {name: $dest})
    MATCH (t:Stop)
    WHERE t.name <> a.name AND t.name <> b.name
      AND ANY(ol IN a.lines WHERE ol IN t.lines)
      AND ANY(dl IN b.lines WHERE dl IN t.lines)
    WITH a, b, t,
         [ol IN a.lines WHERE ol IN t.lines] AS la_list,
         [dl IN b.lines WHERE dl IN t.lines] AS lb_list,
         point.distance(point({latitude: a.latitude, longitude: a.longitude}),
                        point({latitude: t.latitude, longitude: t.longitude}))
       + point.distance(point({latitude: t.latitude, longitude: t.longitude}),
                        point({latitude: b.latitude, longitude: b.longitude})) AS geo_detour
    ORDER BY geo_detour LIMIT 5
    UNWIND la_list AS la
    UNWIND lb_list AS lb
    OPTIONAL MATCH p1 = (a)-[:NEXT_STOP*..50 {line: la}]->(t)
    OPTIONAL MATCH p2 = (t)-[:NEXT_STOP*..50 {line: lb}]->(b)
    WITH p1, p2 WHERE p1 IS NOT NULL AND p2 IS NOT NULL
    WITH [s IN nodes(p1) | s.name] + [s IN nodes(p2)[1..] | s.name] AS stops,
         [rel IN relationships(p1) | rel.line] + [rel IN relationships(p2) | rel.line] AS lines
    RETURN stops, lines, size(stops) AS len, 1 AS num_transfers
    ORDER BY len LIMIT 1
"""

_TRANSIT_SHORTEST_Q = """
    MATCH (a:Stop {name: $origin}), (b:Stop {name: $dest})
    MATCH path = shortestPath((a)-[:NEXT_STOP*..50]->(b))
    WITH [s IN nodes(path) | s.name] AS stops,
         [r IN relationships(path) | r.line] AS lines,
         size(nodes(path)) AS total_stops
    RETURN stops, lines, total_stops AS len,
           size([i IN range(0, size(lines)-2) WHERE lines[i] <> lines[i+1]]) AS num_transfers
    LIMIT 1
"""


# ---------------------------------------------------------------------------
# In-memory path search. The three Cypher strategies below explore variable-
# length NEXT_STOP paths in the database; between hub stops the one-transfer
# query runs 5-12 s and regularly hits its transaction timeout (Hauptbahnhof ->
# Universitätsbibliothek: 12 s, then the fallback). The whole network is small
# (about 300 stops), so it is loaded once and searched here in milliseconds:
# Dijkstra over (stop, line) with the cost the strategies always aimed for —
# stops ridden + _TRANSFER_PENALTY per change of line. The Cypher strategies
# stay as the fallback when the network cannot be loaded.
# ---------------------------------------------------------------------------
_TRANSFER_PENALTY = 10
_NET_TTL_S = 600.0
_NET_EDGES_Q = """
    MATCH (a:Stop)-[r:NEXT_STOP]->(b:Stop)
    WHERE r.line IS NOT NULL
    RETURN a.name AS a, b.name AS b, r.line AS line, r.direction AS direction
"""
_NET_STOPS_Q = """
    MATCH (s:Stop) WHERE s.latitude IS NOT NULL AND s.longitude IS NOT NULL
    RETURN s.name AS name, s.latitude AS lat, s.longitude AS lon,
           size(coalesce(s.lines, [])) AS n_lines
"""
_net_lock = threading.Lock()
_net_cache: dict = {"at": 0.0, "adj": None, "canon": {}, "served": set()}


def _stop_groups(stop_rows: list) -> dict:
    """{stop name: name of the group's main stop} for stops the graph stores
    more than once (one node per line that spells the name its own way:
    "Flora-Park" / "Florapark", four spellings of the Reform stop). In the
    path search such a group is ONE stop — otherwise a change between two lines
    at the same kerb is invisible, because the lines hang on different nodes.
    The main stop is the member with the most lines."""
    rows = list(stop_rows)
    parent = {r["name"]: r["name"] for r in rows}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if abs(a["lat"] - b["lat"]) > 0.0005 or abs(a["lon"] - b["lon"]) > 0.0008:
                continue
            if (haversine_m(a["lat"], a["lon"], b["lat"], b["lon"]) <= _SAME_STOP_RADIUS_M
                    and _same_stop_names(a["name"], b["name"])):
                parent[find(a["name"])] = find(b["name"])
    members: dict = {}
    for r in rows:
        members.setdefault(find(r["name"]), []).append(r)
    canon = {}
    for grp in members.values():
        if len(grp) > 1:
            # most lines; then the spelled-out name ("Adolf-Jentzen-Straße"
            # before "A.-Jentzen-Straße"); then the shorter one
            main = min(grp, key=lambda r: (-r["n_lines"], r["name"].count("."), len(r["name"]), r["name"]))["name"]
            for r in grp:
                canon[r["name"]] = main
    return canon


def _transit_net() -> dict | None:
    """{stop: [(next_stop, line, direction), ...]} for the whole network,
    cached for _NET_TTL_S. None when it cannot be loaded."""
    now = time.monotonic()
    with _net_lock:
        if _net_cache["adj"] is not None and now - _net_cache["at"] < _NET_TTL_S:
            return _net_cache["adj"]
    try:
        rows = _run_read(_NET_EDGES_Q, timeout=15.0)
    except Exception as e:
        print(f"[TRANSIT] network load failed ({type(e).__name__})", file=sys.stderr)
        with _net_lock:
            return _net_cache["adj"]          # a stale network beats none
    try:
        canon = _stop_groups(_run_read(_NET_STOPS_Q, timeout=15.0))
    except Exception:
        canon = {}
    seen: dict = {}
    for r in rows:
        a, b = canon.get(r["a"], r["a"]), canon.get(r["b"], r["b"])
        if a != b:
            seen.setdefault(a, set()).add((b, r["line"], r.get("direction")))
    adj = {a: sorted(edges, key=lambda e: (e[1], e[0], str(e[2])))   # deterministic tie-breaks
           for a, edges in seen.items()}
    if not adj:
        return None
    with _net_lock:
        _net_cache["adj"], _net_cache["canon"], _net_cache["at"] = adj, canon, now
        _net_cache["served"] = set(adj) | {e[0] for edges in adj.values() for e in edges}
    return adj


def _served_stop(endpoint: dict) -> None:
    """A stop that no line serves (a stop whose only line was withdrawn) is
    not a place to board or get off: replace the endpoint's stop with the
    nearest served one. No-op when the network is unavailable."""
    if not _transit_net():
        return
    ns = endpoint.get("nearest_stop") or {}
    name = ns.get("name")
    canon = _net_cache.get("canon") or {}
    if not name or canon.get(name, name) in _net_cache["served"]:
        return
    lat = ns.get("lat") if ns.get("lat") is not None else endpoint.get("lat")
    lon = ns.get("lon") if ns.get("lon") is not None else endpoint.get("lon")
    if lat is None or lon is None:
        return
    try:
        rows = _run_read(_NEAREST_STOP_Q, {"lat": lat, "lon": lon}, timeout=8.0)
    except Exception:
        return
    if rows:
        r = rows[0]
        endpoint["nearest_stop"] = {"name": r["stop_name"], "lat": r["stop_lat"], "lon": r["stop_lon"],
                                    "walk_m": (ns.get("walk_m") or 0) + (r["walk_m"] or 0)}


def _best_path_in_memory(origins: list, targets: list, avoid_lines=frozenset()) -> dict | None:
    """Cheapest ride from any of `origins` to any of `targets`:
    {"stops", "lines", "directions", "len"} or None (no network / no path).
    Lines in `avoid_lines` are not used (the live timetable showed them as not
    running right now)."""
    adj = _transit_net()
    if not adj:
        return None
    canon = _net_cache.get("canon") or {}
    origins = list(dict.fromkeys(canon.get(o, o) for o in origins))
    goal = {canon.get(t, t) for t in targets}
    best: dict = {}
    prev: dict = {}
    heap: list = []
    counter = 0
    for o in origins:
        best[(o, None)] = 0
        heap.append((0, counter, o, None))
        counter += 1
    heapq.heapify(heap)
    end = None
    while heap:
        cost, _, stop, line = heapq.heappop(heap)
        if cost > best.get((stop, line), float("inf")):
            continue
        if stop in goal and line is not None:
            end = (stop, line)
            break
        for nxt, ln, direction in adj.get(stop, ()):
            if ln in avoid_lines:
                continue
            ncost = cost + 1 + (_TRANSFER_PENALTY if line is not None and ln != line else 0)
            key = (nxt, ln)
            if ncost < best.get(key, float("inf")):
                best[key] = ncost
                prev[key] = ((stop, line), direction)
                counter += 1
                heapq.heappush(heap, (ncost, counter, nxt, ln))
    if end is None:
        return None
    stops, lines, directions = [end[0]], [], []
    node = end
    while node in prev:
        parent, direction = prev[node]
        lines.append(node[1])
        directions.append(direction)
        stops.append(parent[0])
        node = parent
    stops.reverse()
    lines.reverse()
    directions.reverse()
    return {"stops": stops, "lines": lines, "directions": directions, "len": len(stops)}


def _terminal_of(direction) -> str | None:
    """'Origin → Terminal' -> 'Terminal'."""
    parts = str(direction or "").split("→")
    return parts[1].strip() if len(parts) == 2 and parts[1].strip() else None


def _try_read(cypher: str, params: dict, timeout: float) -> list:
    """_run_read that treats a per-strategy failure (most commonly the Neo4j
    transaction timeout on a pathological transfer expansion) as 'no rows' so
    the caller falls through to the next, cheaper strategy instead of
    crashing the whole tool call."""
    try:
        return _run_read(cypher, params, timeout=timeout)
    except Exception as e:
        print(f"[TRANSIT] strategy query failed ({type(e).__name__}); "
              f"falling through to next strategy", file=sys.stderr)  # stdout is the MCP channel
        return []


def _find_best_path(o: str, d: str) -> dict | None:
    """Find the best transit path from stop `o` to stop `d`.

    Tries direct (0 transfers) -> 1 transfer -> shortestPath fallback as
    SEPARATE queries with early-exit. Bundling them into a single
    CALL{...UNION...} query produced a plan that timed out at 12s. Direct is
    always preferred by cost (total_stops + 10*num_transfers), so early-exit
    on the first hit preserves the original ranking. A strategy that errors
    (e.g. the transfer expansion exceeding its transaction timeout for hub
    pairs with many shared lines) counts as 'no path' and the next strategy
    runs — shortestPath then still produces an answer, just possibly with
    one transfer more.
    """
    params = {"origin": o, "dest": d}
    rows = _try_read(_TRANSIT_DIRECT_Q, params, timeout=8.0)
    if not rows:
        rows = _try_read(_TRANSIT_TRANSFER_Q, params, timeout=12.0)
    if not rows:
        rows = _try_read(_TRANSIT_SHORTEST_Q, params, timeout=8.0)
    if not rows:
        return None
    r = rows[0]
    lines = _relabel_min_transfers(r["stops"]) or r["lines"]
    return {"stops": r["stops"], "lines": lines, "len": r["len"]}


# All lines serving each consecutive hop of a stop sequence, in order.
_HOP_LINES_Q = """
    UNWIND range(0, size($stops) - 2) AS i
    MATCH (a:Stop)-[r:NEXT_STOP]->(b:Stop)
    WHERE a.name = $stops[i] AND b.name = $stops[i + 1]
    RETURN i, collect(DISTINCT r.line) AS lines
    ORDER BY i
"""


def _relabel_min_transfers(stops: list) -> list | None:
    """Per-hop line labels with the MINIMUM number of line changes.

    Stops sharing a track have one parallel NEXT_STOP edge per line, and
    shortestPath picks an arbitrary edge per hop — so its label sequence can
    'switch' between Tram 3/4/5 on a stretch a single tram covers, reporting
    phantom transfers (a real case showed 8 where 2 suffice). This fetches
    ALL lines serving each hop and greedily extends the line that reaches
    furthest — the classic interval-cover greedy, which is optimal here.

    Returns None (caller keeps the original labels) when any hop's line set
    is unavailable.
    """
    if not stops or len(stops) < 2:
        return None
    try:
        rows = _run_read(_HOP_LINES_Q, {"stops": stops}, timeout=8.0)
    except Exception:
        return None
    by_i = {row["i"]: row["lines"] for row in rows}
    hop_lines = []
    for i in range(len(stops) - 1):
        lines = by_i.get(i)
        if not lines:
            return None
        hop_lines.append(lines)

    def run_length(line: str, start: int) -> int:
        n = 0
        for j in range(start, len(hop_lines)):
            if line not in hop_lines[j]:
                break
            n += 1
        return n

    labels: list = []
    current: str | None = None
    i = 0
    while i < len(hop_lines):
        if current is None or current not in hop_lines[i]:
            current = max(hop_lines[i], key=lambda ln: run_length(ln, i))
        labels.append(current)
        i += 1
    return labels


# ---------------------------------------------------------------------------
# One stop, two names. The graph holds some stops twice: "Magdeburg Opernhaus"
# (six tram lines + Bus 73) and "Magdeburg Universitätsplatz/Opernhaus" (Bus 73
# only) sit one metre apart. A question about "Universitätsplatz" matched only
# the second, so the answer was "no tram stops there", and a route from it
# could only take the bus. Stops within a few metres that share a name word
# are treated as ONE boarding place.
# ---------------------------------------------------------------------------
_SAME_STOP_RADIUS_M = 30.0
_STOP_GENERIC_WORDS = frozenset({
    "magdeburg", "magdeburger", "strasse", "platz", "allee", "chaussee",
    "schule", "bahnhof", "haltestelle",
})

_STOP_SIBLINGS_Q = """
    MATCH (a:Stop {name: $name}), (b:Stop)
    WHERE b.name <> a.name
      AND point.distance(point({latitude: a.latitude, longitude: a.longitude}),
                         point({latitude: b.latitude, longitude: b.longitude})) <= $radius
    RETURN b.name AS name, b.lines AS lines, b.latitude AS lat, b.longitude AS lon
"""


def _stop_words(name: str) -> set:
    return {t for t in _norm_text(name).split()
            if len(t) >= 5 and t not in _STOP_GENERIC_WORDS}


def _same_stop_names(a: str, b: str) -> bool:
    """Two co-located Stop nodes are the same stop when their names share a
    distinctive word, or are the same name written differently
    ("Flora-Park" / "Florapark")."""
    if _stop_words(a) & _stop_words(b):
        return True
    squash = lambda n: "".join(t for t in _norm_text(n).split() if t != "magdeburg")
    return bool(squash(a)) and squash(a) == squash(b)


def _stop_siblings(stop_name: str) -> list:
    """Other Stop nodes that are the same physical stop as `stop_name`
    ([{name, lines, lat, lon}]). Best-effort: [] on any failure."""
    try:
        rows = _run_read(_STOP_SIBLINGS_Q,
                         {"name": stop_name, "radius": _SAME_STOP_RADIUS_M}, timeout=6.0)
    except Exception:
        return []
    return [dict(r) for r in rows if _same_stop_names(stop_name, r.get("name") or "")]


def _line_sort_key(line: str):
    m = re.search(r"(\d+)", line or "")
    return (0 if "tram" in (line or "").lower() else 1, int(m.group(1)) if m else 999, line or "")


_STOP_SEARCH_Q = """
    CALL db.index.fulltext.queryNodes('stop_fts', $fts) YIELD node AS s, score
    RETURN s.name AS name, coalesce(s.aliases, []) AS aliases, s.lines AS lines,
           s.latitude AS lat, s.longitude AS lon, s.district AS district,
           s.wheelchair_accessible AS wheelchair, s.dhid AS dhid, score
    ORDER BY score DESC LIMIT 8
"""

_LINE_ROUTES_Q = """
    MATCH (l:Line) WHERE l.name IN $names
    RETURN l.name AS name, l.route_description AS route
"""

_STOP_FILLER_RE = re.compile(
    r"\b(?:haltestelle|stra(?:ss|ß)enbahnhaltestelle|bushaltestelle|tram stop|bus stop|stop|station)\b",
    re.IGNORECASE)


def _find_stops(query: str) -> list:
    """Stop records matching a stop NAME, best first (the name-similarity gate
    of the place resolver; weak fuzzy hits are dropped next to a near-exact
    one). [] when nothing matches. Raises on a database error."""
    search = " ".join(_STOP_FILLER_RE.sub(" ", query or "").split())
    if not search:
        return []
    escaped = _lucene_escape(search)
    fts = f"{escaped}~1 {escaped}^2" if len(search) >= 4 else escaped
    rows = _run_read(_STOP_SEARCH_Q, {"fts": fts}, timeout=6.0)
    scored = []
    for row in rows:
        sim = name_similarity(search, row.get("name") or "", row.get("aliases") or [])
        if sim >= _MIN_SIMILARITY:
            scored.append((sim, row))
    if any(sim >= _STRONG_SIMILARITY for sim, _ in scored):
        scored = [(sim, row) for sim, row in scored if sim >= _STRONG_SIMILARITY]
    scored.sort(key=lambda t: -t[0])
    return [row for _, row in scored]


@mcp.tool()
def get_stop(query: str) -> str:
    """Look up a tram/bus STOP by name: which lines serve it and where they go.

    Use this for "which lines stop at X?", "does a tram stop at X?", "what
    serves <stop>?" — instead of writing stop Cypher. It understands that one
    physical stop can be stored under two names (e.g. "Universitätsplatz" and
    "Opernhaus" are the same stop) and returns the lines of BOTH, and it lists
    same-named platforms ("Hauptbahnhof") separately with their own lines.

    Args:
        query: the stop's name, e.g. "Universitätsplatz", "Hauptbahnhof",
               "Alter Markt". German names; typos are tolerated.

    Returns:
        JSON {found, stops: [{name, also_known_as, lines, trams, buses,
        district, latitude, longitude}], line_routes: {line: where it runs}}
        or {found: false}.
    """
    if not (query or "").strip():
        return json.dumps({"found": False, "error": "empty query"})
    try:
        matches = _find_stops(query)
    except Exception as e:
        return json.dumps({"found": False, "error": f"stop lookup failed: {e}"})
    if not matches:
        return json.dumps({"found": False, "query": query,
                           "hint": "No stop with that name. Try the German stop name, or look "
                                   "the place up with find_transit_route / get_building."})

    stops, covered = [], set()
    for row in matches[:4]:
        name = row["name"]
        if name in covered:
            continue   # already listed as the same stop under its other name
        siblings = _stop_siblings(name)
        covered.add(name)
        covered.update(s["name"] for s in siblings)
        lines = set(row.get("lines") or [])
        for s in siblings:
            lines.update(s.get("lines") or [])
        ordered = sorted(lines, key=_line_sort_key)
        entry = {
            "name": name,
            "lines": ordered,
            "trams": [ln for ln in ordered if "tram" in ln.lower()],
            "buses": [ln for ln in ordered if "bus" in ln.lower()],
            "district": row.get("district"),
            "latitude": row.get("lat"),
            "longitude": row.get("lon"),
        }
        if siblings:
            entry["also_known_as"] = [s["name"] for s in siblings]
        if row.get("wheelchair") is not None:
            entry["wheelchair_accessible"] = row["wheelchair"]
        stops.append(entry)

    all_lines = sorted({ln for s in stops for ln in s["lines"]}, key=_line_sort_key)
    try:
        routes = {r["name"]: r["route"] for r in
                  _run_read(_LINE_ROUTES_Q, {"names": all_lines}, timeout=6.0) if r.get("route")}
    except Exception:
        routes = {}
    out = {"found": True, "query": query, "stops": stops, "line_routes": routes}
    if len(stops) > 1:
        out["note"] = ("Several stops match — they are separate boarding points. Say which "
                       "lines stop at which one.")
    return json.dumps(out, indent=2, ensure_ascii=False, default=str)


@mcp.tool()
def get_departures(stop: str, line: str = "", limit: int = 6) -> str:
    """The next REAL departures from a tram/bus stop: timetable plus live delays.

    Use this when the user asks WHEN something leaves — "when is the next tram
    from Hasselbachplatz?", "wann fährt die 2 an der Unibibliothek?". Route
    questions do not need it: `find_transit_route` already carries the next
    departures of the route it found.

    Args:
        stop: the stop's name, e.g. "Hasselbachplatz", "Universitätsbibliothek".
        line: optional, e.g. "Tram 2" or "Bus 73" — only that line.
        limit: how many rows (one per line and destination), default 6.

    Returns:
        JSON {available: true, stop, as_of, departures: [{line, toward, time,
        in_minutes, delay_minutes?, platform?, then?}], source, source_url}.
        Times are local (Europe/Berlin); `then` is the following departure of
        the same line and destination. {available: false, note} when live
        departure times cannot be had right now — then say so; never invent a
        time.
    """
    if _departures is None:
        return json.dumps({"available": False,
                           "note": "Live departure times are not switched on in this installation. "
                                   "Say that you can't see departure times; don't invent any."})
    try:
        matches = _find_stops(stop)
    except Exception as e:
        return json.dumps({"available": False, "note": f"Stop lookup failed: {e}"})
    if not matches:
        return json.dumps({"available": False, "found": False, "stop": stop,
                           "note": "No stop with that name. Try the German stop name."})
    # Same-named platforms ("Hauptbahnhof") are separate stops: board for each, best match first.
    boards, now = [], datetime.now(timezone.utc)
    for row in matches[:2]:
        ref = StopRef(row["name"], row.get("lat"), row.get("lon"), row.get("dhid"))
        rows = departure_board(_departures, ref, now=now, line=line, limit=limit)
        if rows is None:
            return json.dumps({"available": False,
                               "note": "The departure service did not answer just now. Say that live "
                                       "departure times are unavailable at the moment; don't invent any."})
        boards.append({"stop": row["name"], "latitude": row.get("lat"), "longitude": row.get("lon"),
                       "departures": rows})
    out = {"available": True, "as_of": clock(now), **boards[0],
           "source": _departures.name, "source_url": _departures.attribution_url}
    if len(boards) > 1 and boards[1]["departures"]:
        out["other_stop_with_this_name"] = boards[1]
    if not boards[0]["departures"]:
        out["note"] = ("Nothing leaves this stop in the next 90 minutes"
                       + (f" on {line}" if line else "") + ".")
    return json.dumps(out, indent=2, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# Transit time ESTIMATE. The graph has the network (stops, lines, order) but no
# timetable, so a transit answer had no minutes at all and could not be weighed
# against "bike, 9 minutes". This estimates the trip from the stop coordinates:
# per hop a dwell/acceleration allowance plus the distance at tram cruising
# speed (about 90 s for a typical 500 m hop, i.e. ~20 km/h door to door), the
# walks at each end, and a flat allowance per transfer. It is an estimate, is
# labelled as one, and excludes the wait for the first vehicle.
# ---------------------------------------------------------------------------
_HOP_DWELL_S = 30.0          # stop, doors, pulling away
_HOP_CRUISE_MPS = 8.3        # ~30 km/h between stops
_HOP_TRACK_FACTOR = 1.15     # track length vs straight line between stops
_HOP_MIN_S = 60.0            # also covers stop pairs with identical coordinates
_HOP_TYPICAL_S = 90.0        # used when a hop's distance cannot be trusted
_HOP_MAX_M = 3000.0          # a longer "hop" means a stop with wrong coordinates
                             # (a few sit 30-40 km outside the city in the graph)
_WALK_MPS = 1.0              # straight-line metres per second (~4.7 km/h on real paths)
_TRANSFER_ALLOWANCE_S = 300  # change platform + wait for the connection

_STOP_COORDS_Q = """
    MATCH (s:Stop) WHERE s.name IN $names
    RETURN s.name AS name, s.latitude AS lat, s.longitude AS lon, s.dhid AS dhid
"""

# How long a route answer may wait for departure times in total (seconds):
# the first lookup is bounded by the provider's own timeout; connections after
# a change are only followed, and another route is only tried, while this
# budget lasts.
_DEPARTURES_BUDGET_S = 3.0
_REPLAN_TRIES = 2            # other routes tried when the timetable shows a line as not usable now
_REPLAN_NEEDS_S = 1.0        # ... and only with this much of the budget left


def _live_departures(segments: list, origin_walk_m, dest_walk_m, deadline: float | None = None) -> dict | None:
    """Real departure times for the route in `segments` (see
    mcp_servers/_departures.py), or None — switched off, the service is
    silent, or nothing catchable was found. Never raises."""
    if _departures is None or not segments:
        return None
    try:
        names = sorted({seg[k] for seg in segments for k in ("from", "to")})
        rows = _run_read(_STOP_COORDS_Q, {"names": names}, timeout=6.0)
        refs = {r["name"]: StopRef(r["name"], r.get("lat"), r.get("lon"), r.get("dhid")) for r in rows}
        legs = [Leg(seg["line"], refs[seg["from"]], refs[seg["to"]]) for seg in segments]
        return plan_departures(
            _departures, legs, now=datetime.now(timezone.utc),
            walk_to_first_s=float(origin_walk_m or 0) / _WALK_MPS,
            walk_from_last_s=float(dest_walk_m or 0) / _WALK_MPS,
            deadline=deadline if deadline is not None else time.monotonic() + _DEPARTURES_BUDGET_S)
    except Exception as e:  # noqa: BLE001 - departure times are an extra, never a reason to fail a route
        print(f"[DEPARTURES] not attached ({type(e).__name__}: {e})", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# The route from the timetable service's trip planner (mcp_servers/_trip_plan.py)
# ---------------------------------------------------------------------------
_DHID_NAMES_Q = """
    MATCH (s:Stop) WHERE s.dhid IS NOT NULL
    RETURN s.dhid AS dhid, s.name AS name, size(coalesce(s.lines, [])) AS n_lines
"""
_dhid_names_cache: dict = {"at": 0.0, "names": None}
_SECOND_LOOKUP_WITHIN_S = 1.5     # the short-walk lookup is only made when the first one answered this fast


def _stop_names_by_id() -> dict:
    """{official stop id: the graph's name of that stop}, cached like the
    network. Empty when it cannot be loaded — a planned route then simply
    keeps the timetable's own stop names."""
    now = time.monotonic()
    with _net_lock:
        if _dhid_names_cache["names"] is not None and now - _dhid_names_cache["at"] < _NET_TTL_S:
            return _dhid_names_cache["names"]
    try:
        rows = _run_read(_DHID_NAMES_Q, timeout=8.0)
    except Exception as e:  # noqa: BLE001
        print(f"[TRANSIT] stop names by id not loaded ({type(e).__name__})", file=sys.stderr)
        with _net_lock:
            return _dhid_names_cache["names"] or {}
    names: dict = {}
    for r in sorted(rows, key=lambda r: (-(r.get("n_lines") or 0), r["name"])):   # a twin: the one with more lines
        names.setdefault(r["dhid"], r["name"])
    with _net_lock:
        _dhid_names_cache["names"], _dhid_names_cache["at"] = names, now
    return names


def _planned_route(origin_r: dict, dest_r: dict) -> tuple:
    """(route, service_answered). `route` is the trip the timetable service
    plans between the two PLACES (door to door: it picks the stops), shaped by
    `route_from_trip`; None when planning is off, the service is silent or it
    knows no trip. `service_answered` is False only when the service could not
    be reached — the caller then does not ask it again for departure times.
    Never raises."""
    plan = getattr(_departures, "trips", None) if DEPARTURES_PLAN_ROUTES else None
    if plan is None:
        return None, True
    try:
        coords = (origin_r.get("lat"), origin_r.get("lon"), dest_r.get("lat"), dest_r.get("lon"))
        if any(c is None for c in coords):
            return None, True
        started = time.monotonic()
        trips = plan(*coords)
        if trips is None:
            return None, False
        trip = choose_trip(trips)
        if trip is None:
            return None, True
        # A long walk in the chosen trip: also look at trips from nearer stops
        # (the planner leaves those out when they are no faster) and choose
        # again among all of them. Skipped when the first answer was slow.
        if needs_short_walk_lookup(trip) and time.monotonic() - started < _SECOND_LOOKUP_WITHIN_S:
            nearer = plan(*coords, max_walk_s=SHORT_WALK_S)
            if nearer:
                trips = merge_trips(trips, nearer)
                trip = choose_trip(trips)
        names = _stop_names_by_id()
        return route_from_trip(trip, trips, now=datetime.now(timezone.utc),
                               source=getattr(_departures, "name", "timetable"),
                               source_url=getattr(_departures, "attribution_url", None),
                               name_of=names.get), True
    except Exception as e:  # noqa: BLE001 - the graph route is always there to fall back on
        print(f"[DEPARTURES] planned route not used ({type(e).__name__}: {e})", file=sys.stderr)
        return None, True


def _minutes(seconds: float) -> int:
    return max(1, int(math.floor(seconds / 60.0 + 0.5))) if seconds > 0 else 0


def _ride_seconds(stops: list, coords: dict) -> float:
    total = 0.0
    for a, b in zip(stops, stops[1:]):
        ca, cb = coords.get(a), coords.get(b)
        hop_m = haversine_m(ca[0], ca[1], cb[0], cb[1]) if ca and cb else None
        if hop_m is None or hop_m > _HOP_MAX_M:
            total += _HOP_TYPICAL_S
            continue
        total += max(_HOP_MIN_S, _HOP_DWELL_S + hop_m * _HOP_TRACK_FACTOR / _HOP_CRUISE_MPS)
    return total


def _estimate_minutes(segments: list, origin_walk_m, dest_walk_m) -> dict | None:
    """Fill `ride_minutes` on each segment and return the trip estimate, or
    None when the stop coordinates are unavailable."""
    names = sorted({s for seg in segments for s in seg.get("stops") or []})
    try:
        rows = _run_read(_STOP_COORDS_Q, {"names": names}, timeout=6.0)
    except Exception:
        return None
    coords = {r["name"]: (r["lat"], r["lon"]) for r in rows
              if r.get("lat") is not None and r.get("lon") is not None}
    if not coords:
        return None
    ride_s = 0.0
    for seg in segments:
        seg_s = _ride_seconds(seg.get("stops") or [], coords)
        seg["ride_minutes"] = _minutes(seg_s)
        ride_s += seg_s
    walk_s = (float(origin_walk_m or 0) + float(dest_walk_m or 0)) / _WALK_MPS
    transfer_s = _TRANSFER_ALLOWANCE_S * max(0, len(segments) - 1)
    return {
        "total": _minutes(ride_s + walk_s + transfer_s),
        "riding": _minutes(ride_s),
        "walking": _minutes(walk_s),
        "transfers": _minutes(transfer_s),
        "basis": ("Estimate from stop distances, NOT a timetable. Excludes the wait for the "
                  "first tram/bus. Say it as 'roughly' / 'about', plus the wait."),
    }


_NEAREST_STOP_Q = """
    MATCH (s:Stop) WHERE size(coalesce(s.lines, [])) > 0
    WITH s, point.distance(point({latitude: $lat, longitude: $lon}),
                           point({latitude: s.latitude, longitude: s.longitude})) AS d
    RETURN s.name AS stop_name, s.latitude AS stop_lat, s.longitude AS stop_lon,
           round(d) AS walk_m
    ORDER BY d LIMIT 1
"""


def _anchor(lat, lon):
    """Validated (lat, lon) inside Magdeburg for nearest-branch picking, else None."""
    if lat is None or lon is None:
        return None
    try:
        lat_f, lon_f = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if 52.05 <= lat_f <= 52.20 and 11.55 <= lon_f <= 11.75:
        return (lat_f, lon_f)
    return None


# A bare "lat, lon" pair handed over as a place name (the user's own position):
# boards at the nearest stop to it, no name resolution.
_COORD_TEXT_RE = re.compile(r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*$")


def _coords_from_text(text):
    """(lat, lon) inside Magdeburg when `text` is a bare coordinate pair, else None."""
    m = _COORD_TEXT_RE.match(text or "")
    return _anchor(m.group(1), m.group(2)) if m else None


def _candidate_payload(c: dict) -> dict:
    """Shape one disambiguation candidate for the agent + map pin (drops the
    resolver's internal fields). `latitude`/`longitude` let api.py pin it."""
    out = {"name": c.get("name"), "type": c.get("type"),
           "latitude": c.get("lat"), "longitude": c.get("lon")}
    if c.get("district"):
        out["district"] = c["district"]
    if c.get("distance_m") is not None:
        out["distance_m"] = c["distance_m"]
    ns = c.get("nearest_stop") or {}
    if ns.get("name"):
        out["nearest_stop"] = ns["name"]
    return out


def _resolve_transit_decision(place_name: str, anchor=None) -> tuple:
    """Resolve ONE transit endpoint to a decision, mirroring the road-routing
    policy: the canonical candidate SET first, then the geocoder's candidate
    set for off-graph places — the chosen place boards at its nearest stop.
    Multiple branches always AUTO-PICK (nearest to `anchor` when given, else
    best match) with runners-up in the pick's `alternatives` — never a
    blocking "which one?". Street-address queries (suffix + house number)
    skip the graph and geocode directly. Makes transit work for ANY
    Magdeburg address.

    Returns ``("resolved", {name, type, lat, lon, nearest_stop,
    alternatives?})`` | ``("none", None)``."""
    if not place_name or not place_name.strip():
        return ("none", None)

    here = _coords_from_text(place_name)
    if here is not None:
        rows = _run_read(_NEAREST_STOP_Q, {"lat": here[0], "lon": here[1]}, timeout=8.0)
        if not rows:
            return ("none", None)
        r = rows[0]
        return ("resolved", {
            "name": "your location", "type": "coordinates", "lat": here[0], "lon": here[1],
            "nearest_stop": {"name": r["stop_name"], "lat": r["stop_lat"],
                             "lon": r["stop_lon"], "walk_m": r["walk_m"] or 0},
            "alternatives": []})

    # House numbers never resolve in-graph (the resolver's numeric-token gate
    # rejects them) — don't burn the graph query for address-shaped input.
    if not looks_like_street_address(place_name):
        try:
            cands = resolve_place_candidates(_run_read, place_name)
        except Exception:
            cands = []
        cands = [c for c in cands if (c.get("nearest_stop") or {}).get("name")]
        if cands:
            dec = decide_place(cands, anchor=anchor)
            if dec["status"] == "resolved":
                pick = dict(dec["place"])
                pick["alternatives"] = dec.get("alternatives") or []
                return ("resolved", pick)

    geo_cands = geocode_fallback_candidates(place_name)
    if not geo_cands:
        return ("none", None)
    dec = decide_place(geo_cands, anchor=anchor)
    pick = dec["place"]
    rows = _run_read(_NEAREST_STOP_Q, {"lat": pick["lat"], "lon": pick["lon"]}, timeout=8.0)
    if not rows:
        return ("none", None)
    r = rows[0]
    return ("resolved", {
        "name": pick.get("name") or short_label(pick.get("label", "")) or place_name,
        "type": pick.get("type") or "geocoded",
        "lat": pick["lat"],
        "lon": pick["lon"],
        "nearest_stop": {
            "name": r["stop_name"],
            "lat": r["stop_lat"],
            "lon": r["stop_lon"],
            "walk_m": r["walk_m"] or 0,
        },
        "alternatives": dec.get("alternatives") or [],
    })


def _segments_of(path: dict) -> tuple:
    """(segments, transfer stops) of a path {"stops", "lines", "directions"?}:
    one segment per stretch ridden on the same line."""
    stop_names, lines_used = path["stops"], path["lines"]
    hop_dirs = path.get("directions") or []
    segments, transfers, seg_start = [], [], 0
    for i in range(len(lines_used)):
        is_last = (i == len(lines_used) - 1)
        line_changes = not is_last and lines_used[i] != lines_used[i + 1]
        if not (is_last or line_changes):
            continue
        seg_line, seg_to = lines_used[i], stop_names[i + 1]
        # The terminal the vehicle is heading for: read off the edge the
        # path actually uses, else looked up in the graph.
        direction = (_terminal_of(hop_dirs[seg_start]) if seg_start < len(hop_dirs) else None) \
            or _get_line_direction(seg_line, stop_names[seg_start], seg_to)
        segments.append({
            "line": seg_line,
            "from": stop_names[seg_start],
            "to": seg_to,
            "direction": direction,
            "stops": stop_names[seg_start:i + 2],
            # Stops RIDDEN (boarding stop not counted): "ride 2 stops".
            # It used to count the boarding stop too, so the card said 3
            # where the answer text said 2.
            "num_stops": i + 1 - seg_start,
        })
        if line_changes:
            transfers.append(stop_names[i + 1])
        seg_start = i + 1
    return segments, transfers


def _transit_endpoint(search_term: str, resolved: dict) -> dict:
    """Shape a resolve_place() result into the transit-route endpoint payload
    the UI card reads (search term + chosen stop + entity coords)."""
    ns = resolved.get("nearest_stop") or {}
    return {
        "search_term": search_term,
        "stop": ns.get("name"),
        "walk_meters": ns.get("walk_m", 0),
        "resolved_from": resolved.get("name"),
        "entity_type": resolved.get("type"),
        "entity_name": resolved.get("name"),
        "entity_lat": resolved.get("lat"),
        "entity_lon": resolved.get("lon"),
        "stop_name": ns.get("name"),
        "stop_lat": ns.get("lat"),
        "stop_lon": ns.get("lon"),
        **({"walk_minutes": ns["walk_minutes"]} if ns.get("walk_minutes") is not None else {}),
    }


@mcp.tool()
def find_transit_route(origin: str, destination: str,
                       near_lat: float | None = None,
                       near_lon: float | None = None,
                       origin_lat: float | None = None,
                       origin_lon: float | None = None) -> str:
    """Find the shortest transit route between two locations using Neo4j graph traversal.
    Accepts stop names, building names, or POI names — resolves them to the nearest stop automatically.
    Returns step-by-step directions with lines, transfer points, and walking segments.

    Use this tool for ANY transit routing question instead of manually writing NEXT_STOP path queries.

    Trip FROM THE USER'S POSITION: pass their shared coordinates as
    `origin_lat`/`origin_lon` (origin "my location") — the route then boards at
    the stop nearest to them. Never pass their address text as the origin.

    Disambiguation: if a name matches several distinct places (a chain like
    "Lidl" / "World of Pizza"), the tool AUTO-PICKS — the origin as the branch
    nearest the user (pass their location as `near_lat`/`near_lon`), the
    destination as the branch nearest the user, else nearest the resolved
    origin. Runners-up ride along in `destination_alternatives`; answer with
    the picked route immediately and at most mention an alternative in one
    closing clause. Never ask "which one?" first.

    Args:
        origin: Starting location, e.g. 'Building 3', 'Hauptbahnhof', 'mensa', 'ENERCON'.
            MUST be a place the user actually stated, discussed, or their
            shared-location hint — NEVER a guessed or assumed starting point.
            No known origin → ask the user first instead of calling this.
        destination: Destination, e.g. 'Opernhaus', 'Alter Markt', 'IMIQ', 'Building 22'
        near_lat, near_lon: optional user location, to pick the nearest branch.
        origin_lat, origin_lon: the user's own coordinates when the trip starts
            from where they are. Leave empty when the origin is a named place.

    Returns:
        JSON with route segments, transfer points, stops ridden, walking
        distances, and `estimated_minutes` — an ESTIMATE from stop distances
        (ride + walks + an allowance per transfer), not a timetable, without
        the wait for the first vehicle.
        When live departure times are available the result also carries
        `departures`: the next REAL departures of the first line from the
        boarding stop (`next`: local time, minutes from now, delay) and, when
        every connection could be followed, `journey` with the real arrival
        time. Absent = not available; then only the estimate may be used.
        With `planned_by` the whole route comes from the live timetable (the
        fastest real connection right now, door to door): segments then carry
        their own `depart`/`arrive` times, and `then_walk` where a change
        needs a walk to another stop.
    """
    _GERMAN_NAME_HINT = ("If this is an English description of a place, retry "
                         "with its German name (e.g. \"Foreigners' Office\" -> "
                         "'Ausländerbehörde').")
    user_anchor = _anchor(near_lat, near_lon)

    # The user's own position: explicit origin coordinates, else a self-
    # reference ("my location", "hier") mapped onto their shared location —
    # never name-resolved (that boarded every such trip at a junk geocoder hit).
    origin_here = _anchor(origin_lat, origin_lon)
    if origin_here is None and is_self_reference(origin):
        origin_here = user_anchor
        if origin_here is None:
            return json.dumps(need_user_location("origin"))
    dest_here = None
    if is_self_reference(destination):
        dest_here = user_anchor
        if dest_here is None:
            return json.dumps(need_user_location("destination"))

    # Origin — anchored ONLY on the user (never guessed off the destination).
    if origin_here is not None:
        o_status, origin_r = _resolve_transit_decision(f"{origin_here[0]}, {origin_here[1]}")
    else:
        o_status, origin_r = _resolve_transit_decision(origin, user_anchor)
    if o_status == "none":
        return json.dumps({"error": f"Could not resolve origin '{origin}' to a transit stop.",
                           "hint": _GERMAN_NAME_HINT})

    # Destination — anchored on the user, else the resolved origin (nearest to start).
    if dest_here is not None:
        d_status, dest_r = _resolve_transit_decision(f"{dest_here[0]}, {dest_here[1]}")
    else:
        dest_anchor = user_anchor or (origin_r["lat"], origin_r["lon"])
        d_status, dest_r = _resolve_transit_decision(destination, dest_anchor)
    if d_status == "none":
        return json.dumps({"error": f"Could not resolve destination '{destination}' to a transit stop.",
                           "hint": _GERMAN_NAME_HINT})

    # Card labels: a coordinate pair or a self-reference reads "your location".
    if origin_here is not None or _coords_from_text(origin) or not (origin or "").strip():
        origin = origin if (is_self_reference(origin) and origin.strip()) else "your location"
    if dest_here is not None or _coords_from_text(destination):
        destination = destination if is_self_reference(destination) else "your location"

    _served_stop(origin_r)
    _served_stop(dest_r)
    o = origin_r["nearest_stop"]["name"]
    d = dest_r["nearest_stop"]["name"]

    # The same physical stop under its other name is an equally good place to
    # board or get off (see _stop_siblings) — and may be the only one the
    # trams serve.
    o_sibs = _stop_siblings(o)
    d_sibs = _stop_siblings(d)
    o_opts = [o] + [s["name"] for s in o_sibs]
    d_opts = [d] + [s["name"] for s in d_sibs]

    if set(o_opts) & set(d_opts):
        return json.dumps({
            "origin": _transit_endpoint(origin, origin_r),
            "destination": _transit_endpoint(destination, dest_r),
            "message": "Origin and destination resolve to the same stop.",
        })

    # First choice: the trip the timetable service plans between the two
    # places — the fastest real connection right now, with the walks, the night
    # lines and whatever else the graph does not know. The graph's own route
    # below is the fallback (planning off, service silent, no trip known).
    planned, service_answered = _planned_route(origin_r, dest_r)
    if planned is not None:
        for endpoint, stop in ((origin_r, planned.pop("board")), (dest_r, planned.pop("alight"))):
            endpoint["nearest_stop"] = {"name": stop["name"], "lat": stop["lat"], "lon": stop["lon"],
                                        "walk_m": stop["walk_m"], "walk_minutes": stop["walk_minutes"]}
        result = {
            "origin": _transit_endpoint(origin, origin_r),
            "destination": _transit_endpoint(destination, dest_r),
            "planned_by": "live timetable",
            **planned,
        }
        if dest_r.get("alternatives"):
            result["destination_alternatives"] = [
                _candidate_payload(c) for c in dest_r["alternatives"]]
        return json.dumps(result, indent=2, ensure_ascii=False, default=str)

    best_path = _best_path_in_memory(o_opts, d_opts)
    from_network = best_path is not None
    if best_path is not None:
        used_o, used_d = best_path["stops"][0], best_path["stops"][-1]
    else:
        # Network not loadable in memory: the database strategies, per pair.
        best_cost = None
        for o_name in o_opts:
            for d_name in d_opts:
                path = _find_best_path(o_name, d_name)
                if path is None:
                    continue
                changes = sum(1 for a, b in zip(path["lines"], path["lines"][1:]) if a != b)
                cost = len(path["stops"]) + _TRANSFER_PENALTY * changes
                if best_cost is None or cost < best_cost:
                    best_path, best_cost = path, cost
                    used_o, used_d = o_name, d_name

    if best_path is None:
        return json.dumps({
            "error": "No route found.",
            "origin_stop": o,
            "dest_stop": d,
        })

    walk_o = origin_r["nearest_stop"].get("walk_m")
    walk_d = dest_r["nearest_stop"].get("walk_m")
    segments, transfers = _segments_of(best_path)
    deadline = time.monotonic() + _DEPARTURES_BUDGET_S
    # (a service that just failed to answer is not asked again for this route)
    live = _live_departures(segments, walk_o, walk_d, deadline) if service_answered else None

    # The cheapest route may use a line that is not running right now (a
    # peak-hours line at noon, most lines late in the evening) or a leg the
    # live timetable does not know. Then the next-best route without that line
    # is tried, and taken when the timetable confirms it.
    if from_network and unusable_line(live):
        best_path, live, skipped = best_confirmed(
            best_path, live,
            alternative=lambda avoid: _best_path_in_memory(o_opts, d_opts, avoid),
            plan_for=lambda path: _live_departures(_segments_of(path)[0], walk_o, walk_d, deadline),
            max_tries=_REPLAN_TRIES,
            may_continue=lambda: time.monotonic() < deadline - _REPLAN_NEEDS_S)
        if skipped:
            segments, transfers = _segments_of(best_path)
            used_o, used_d = best_path["stops"][0], best_path["stops"][-1]
            live["skipped_lines"] = list(skipped)
            print(f"[DEPARTURES] route re-planned without {', '.join(skipped)} (not usable right now)",
                  file=sys.stderr)

    for used, sibs, endpoint in ((used_o, o_sibs, origin_r), (used_d, d_sibs, dest_r)):
        sib = next((s for s in sibs if s["name"] == used), None)
        if sib:
            endpoint["nearest_stop"] = {**endpoint["nearest_stop"], "name": sib["name"],
                                        "lat": sib["lat"], "lon": sib["lon"]}

    stop_names = best_path["stops"]
    estimate = _estimate_minutes(segments, walk_o, walk_d)
    result = {
        "origin": _transit_endpoint(origin, origin_r),
        "destination": _transit_endpoint(destination, dest_r),
        "total_stops": len(stop_names) - 1,   # stops ridden, as in the segments
        "total_transfers": len(transfers),
        "transfer_points": transfers,
        "segments": segments,
        "all_stops": stop_names,
    }
    if estimate:
        result["estimated_minutes"] = estimate
    if live:
        result["departures"] = live
    # Destination runners-up only (an origin is never questioned — it's where
    # the user IS): lets the agent close with "there's also one in <district>".
    if dest_r.get("alternatives"):
        result["destination_alternatives"] = [
            _candidate_payload(c) for c in dest_r["alternatives"]]

    return json.dumps(result, indent=2, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    mcp.run(transport="stdio")
