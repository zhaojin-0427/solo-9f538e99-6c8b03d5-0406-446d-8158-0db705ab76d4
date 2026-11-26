"""Shuttle-bus wheelchair seating: registration, roster, feasibility and boarding.

Rules implemented here (from the product specification):

* One shuttle has one boarding point, an ordered list of alighting stops and
  exactly two columns of wheelchair spaces.
* Each column has 0..5 spaces registered from the innermost position to the
  position next to the door.
* Wheelchairs are placed from the innermost empty position outwards, so the
  occupied positions of a column are always a prefix ``0..k-1``.
* A passenger closer to the door must alight before, or at the same stop as,
  every passenger further inside: stop indices are non-increasing from the
  inside towards the door.
* A space only accepts the wheelchair specs it was registered with.
* Before a boarding is confirmed, *every* roster visitor (including visitors
  who have not reached the boarding point yet) must still admit a complete
  legal seating.  Confirmed space assignments are fixed.
* A per-vehicle ``RLock`` plus a revision counter serializes confirmations;
  the second of two concurrent conflicting confirmations is rejected against
  the latest roster while the first confirmation stays intact.

The module is framework agnostic so it can be exercised directly by tests or
scripts.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

MAX_COLUMNS = 2
MAX_SPACES_PER_COLUMN = 5
MAX_ROSTER = 10
DEFAULT_VEHICLE_ID = "default"


class ShuttleError(Exception):
    """A business-rule failure rendered with the same envelope as SessionError."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def norm_key(value: Any) -> str:
    """Case/whitespace-insensitive key used for spec and id matching."""

    return " ".join(clean_text(value).split()).casefold()


def first_key(data: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Configuration dataclasses
# ---------------------------------------------------------------------------


@dataclass
class Space:
    space_id: str
    column_index: int  # 0 or 1
    index_from_inner: int  # 0 = innermost, larger = closer to door
    specs: list[str]  # original display forms
    spec_keys: set[str]
    column_id: str

    def accepts(self, spec_key: str) -> bool:
        # A space registered without any spec declaration is treated as
        # universal; normally every space declares at least one spec.
        return not self.spec_keys or spec_key in self.spec_keys


@dataclass
class Column:
    column_id: str
    column_index: int
    spaces: list[Space]


@dataclass
class Person:
    key: str
    session_id: str | None
    visitor_id: str | None
    name: str | None
    spec: str
    spec_key: str
    destination_stop: str
    stop_rank: int
    manual_arrived: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class Boarding:
    session_key: str
    space_id: str
    sequence: int
    confirmed_at: str
    revision: int


@dataclass
class Vehicle:
    vehicle_id: str
    boarding_point: str
    stops: list[str]
    stop_index: dict[str, int]  # canonical stop id -> route order (0 based)
    stop_aliases: dict[str, str]  # normalized alias -> canonical stop id
    columns: list[Column]
    space_by_id: dict[str, Space]
    inside_out: bool = True
    persons: dict[str, Person] = field(default_factory=dict)
    person_order: list[str] = field(default_factory=list)
    boardings: dict[str, Boarding] = field(default_factory=dict)
    revision: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)
    lock: threading.RLock = field(default_factory=threading.RLock)
    created_at: str = field(default_factory=now_iso)

    # -- convenient views ---------------------------------------------------

    @property
    def all_spaces(self) -> list[Space]:
        return [space for column in self.columns for space in column.spaces]

    def find_space(self, reference: Any) -> Space | None:
        if reference is None:
            return None
        if isinstance(reference, dict):
            column_ref = first_key(
                reference, ("column_id", "column", "column_index", "col")
            )
            position_ref = first_key(
                reference,
                ("position_from_inner", "position", "index_from_inner", "index"),
            )
            sid = first_key(reference, ("space_id", "id", "seat_id", "spot_id"))
            if sid is not None:
                found = self.find_space(sid)
                if found is not None:
                    return found
            if column_ref is not None and position_ref is not None:
                cidx = column_ref_from_dict(reference)
                if cidx is None:
                    return None
                # Output field position_from_inner is 1-based; index_from_inner
                # is 0-based. Honor whichever key the caller supplied.
                zero_based = first_key(reference, ("index_from_inner", "index"))
                try:
                    if zero_based is not None and "index_from_inner" in reference:
                        pos = int(zero_based)
                    elif zero_based is not None and "index" in reference:
                        pos = int(zero_based)
                    else:
                        pos = int(position_ref) - 1
                except (TypeError, ValueError):
                    return None
                if 0 <= cidx < MAX_COLUMNS and 0 <= pos < len(self.columns[cidx].spaces):
                    return self.columns[cidx].spaces[pos]
                return None
            return None

        text = clean_text(reference)
        if not text:
            return None
        direct = self.space_by_id.get(text)
        if direct is not None:
            return direct
        folded = norm_key(text)
        for sid, space in self.space_by_id.items():
            if norm_key(sid) == folded:
                return space
        return None

    def find_person(self, reference: Any) -> Person | None:
        if reference is None:
            return None
        text = clean_text(reference)
        if not text:
            return None
        if text in self.persons:
            return self.persons[text]
        folded = norm_key(text)
        for person in self.persons.values():
            candidates = [person.key, person.session_id, person.visitor_id]
            if any(candidate and norm_key(candidate) == folded for candidate in candidates):
                return person
        return None


# ---------------------------------------------------------------------------
# Registration parsing
# ---------------------------------------------------------------------------


def parse_column_ref(value: Any, *, zero_based: bool = False) -> int:
    """Normalize a column reference to a 0-based column index.

    ``column_index`` is treated as 0-based; ordinary ``column``/``column_id``
    references accept 1/2, A/B, left/right or the Chinese names.
    """

    if zero_based:
        number = int(value)
        if number in (0, 1):
            return number
        raise ValueError(f"column_index 必须是 0 或 1，收到 {value!r}")

    if isinstance(value, int) and not isinstance(value, bool):
        if value == 0:
            return 0
        if value in (1, 2):
            return value - 1
    text = clean_text(value)
    folded = text.casefold()
    named = {
        "a": 0, "col1": 0, "column1": 0, "c1": 0, "1": 0,
        "left": 0, "l": 0, "左": 0, "左列": 0, "第一列": 0,
        "b": 1, "col2": 1, "column2": 1, "c2": 1, "2": 1,
        "right": 1, "r": 1, "右": 1, "右列": 1, "第二列": 1,
    }
    if folded in named:
        return named[folded]
    if text in named:
        return named[text]
    number = int(text)
    if number == 0:
        return 0
    if number in (1, 2):
        return number - 1
    raise ValueError(f"无法识别的轮椅位列: {value!r}")


def column_ref_from_dict(item: dict[str, Any]) -> int | None:
    """Resolve a column reference honoring whether the key is 0-based."""

    if "column_index" in item and item["column_index"] is not None:
        try:
            return parse_column_ref(item["column_index"], zero_based=True)
        except (ValueError, TypeError):
            return None
    if "col_index" in item and item["col_index"] is not None:
        try:
            return parse_column_ref(item["col_index"], zero_based=True)
        except (ValueError, TypeError):
            return None
    col_ref = first_key(item, ("column_id", "column", "col", "side"))
    if col_ref is not None:
        try:
            return parse_column_ref(col_ref)
        except (ValueError, TypeError):
            return None
    return None


def _parse_stop_list(raw_stops: Any) -> tuple[list[str], dict[str, int], dict[str, str]]:
    if raw_stops is None:
        raise ShuttleError(
            422,
            "STOPS_REQUIRED",
            "必须提供下车站顺序 stops（按车辆沿途停靠顺序排列）。",
        )

    items = as_list(raw_stops)
    if not items:
        raise ShuttleError(422, "STOPS_REQUIRED", "下车站顺序 stops 不能为空。")

    # If stop objects carry explicit order/sequence, honor it.
    indexed: list[tuple[Any, int, str, list[str]]] = []
    for pos, item in enumerate(items):
        order_hint: Any = pos
        if isinstance(item, dict):
            sid = first_key(
                item,
                ("stop_id", "id", "station_id", "code", "stop", "name", "stop_name", "label"),
            )
            order_hint = first_key(item, ("order", "sequence", "index", "stop_order", "seq"))
            aliases = as_list(first_key(item, ("aliases", "alias", "other_names")))
        else:
            sid = item
            aliases = []
        sid_text = clean_text(sid)
        if not sid_text:
            raise ShuttleError(422, "INVALID_STOP", f"第 {pos + 1} 个下车站缺少编号或名称。")
        try:
            order_value = int(order_hint) if order_hint is not None else pos
        except (TypeError, ValueError):
            order_value = pos
        indexed.append((order_value, pos, sid_text, [clean_text(a) for a in aliases if clean_text(a)]))

    indexed.sort(key=lambda row: (row[0], row[1]))

    stops: list[str] = []
    stop_index: dict[str, int] = {}
    stop_aliases: dict[str, str] = {}
    for order_value, _pos, sid_text, aliases in indexed:
        if sid_text in stop_index:
            raise ShuttleError(422, "DUPLICATE_STOP", f"下车站 {sid_text!r} 在顺序中重复。")
        rank = len(stops)
        stops.append(sid_text)
        stop_index[sid_text] = rank
        stop_aliases[norm_key(sid_text)] = sid_text
        for alias in aliases:
            stop_aliases.setdefault(norm_key(alias), sid_text)
    return stops, stop_index, stop_aliases


def _space_specs(raw_space: Any) -> tuple[str | None, list[str]]:
    if isinstance(raw_space, str):
        return None, [raw_space]
    if isinstance(raw_space, (int, float)) and not isinstance(raw_space, bool):
        return None, [str(raw_space)]
    if not isinstance(raw_space, dict):
        raise ShuttleError(
            422,
            "INVALID_SPACE",
            f"轮椅位定义必须是规格字符串或对象，收到: {raw_space!r}",
        )
    sid = first_key(raw_space, ("space_id", "id", "seat_id", "spot_id", "code", "number"))
    raw_specs = first_key(
        raw_space,
        (
            "supported_specs",
            "compatible_specs",
            "wheelchair_specs",
            "specs",
            "accepts",
            "wheelchair_spec",
            "wheelchair_size",
            "spec",
            "size",
            "type",
            "wheelchair_type",
        ),
    )
    specs = [clean_text(item) for item in as_list(raw_specs) if clean_text(item)]
    return (clean_text(sid) if sid is not None else None), specs


def _is_column_definition(item: Any) -> bool:
    if isinstance(item, list):
        return True
    if isinstance(item, dict):
        return any(
            key in item and item[key] is not None
            for key in ("spaces", "seats", "wheelchair_spaces", "positions", "items", "space_list")
        )
    return False


def _build_columns(data: dict[str, Any]) -> list[Column]:
    raw_columns = first_key(
        data,
        (
            "columns",
            "wheelchair_columns",
            "space_columns",
            "column_spaces",
            "space_specs",
            "wheelchair_space_specs",
            "rows",
        ),
    )
    # Accept {"A": [...], "B": [...]} mapping form.
    if isinstance(raw_columns, dict):
        raw_columns = [
            {"column_id": cid, "spaces": spaces} for cid, spaces in raw_columns.items()
        ]
    flat_spaces = first_key(
        data,
        (
            "spaces",
            "wheelchair_spaces",
            "seats",
            "space_list",
            "wheelchair_positions",
        ),
    )

    # A list that mixes/scalar space definitions is treated as flat spaces;
    # only genuine column definitions go through the exactly-two check.
    column_definitions: list[Any] | None = None
    reinterpreted_flat: Any = None
    if isinstance(raw_columns, list) and raw_columns:
        if all(_is_column_definition(item) for item in raw_columns):
            column_definitions = raw_columns
        else:
            reinterpreted_flat = raw_columns

    buckets: list[list[tuple[str | None, list[str]]]] = [[], []]
    column_names: list[str | None] = [None, None]

    if column_definitions is not None:
        columns = column_definitions
        if len(columns) != MAX_COLUMNS:
            raise ShuttleError(
                422,
                "COLUMNS_MUST_BE_TWO",
                f"必须登记恰好 {MAX_COLUMNS} 列轮椅位，当前收到 {len(columns)} 列。",
                extra={"column_count": len(columns), "max_spaces_per_column": MAX_SPACES_PER_COLUMN},
            )
        for cidx, raw_column in enumerate(columns):
            if isinstance(raw_column, list):
                space_items = raw_column
                cid = None
            elif isinstance(raw_column, dict):
                cid = clean_text(
                    first_key(raw_column, ("column_id", "id", "name", "code", "column"))
                )
                space_items = first_key(
                    raw_column, ("spaces", "seats", "wheelchair_spaces", "positions", "items")
                )
                space_items = [] if space_items is None else as_list(space_items)
            else:  # pragma: no cover - guarded by _is_column_definition
                raise ShuttleError(422, "INVALID_COLUMN", f"第 {cidx + 1} 列格式无法识别。")
            column_names[cidx] = cid or None
            for raw_space in space_items:
                buckets[cidx].append(_space_specs(raw_space))

    elif reinterpreted_flat is not None or flat_spaces is not None:
        flat_items = reinterpreted_flat if reinterpreted_flat is not None else flat_spaces
        for order_hint, raw_space in enumerate(as_list(flat_items)):
            cidx: int | None = None
            if isinstance(raw_space, dict):
                cidx = column_ref_from_dict(raw_space)
            if cidx is None:
                # Fallback: first five entries are column 1, rest column 2.
                cidx = 0 if order_hint < MAX_SPACES_PER_COLUMN else 1
            if not 0 <= cidx < MAX_COLUMNS:
                raise ShuttleError(422, "INVALID_COLUMN", f"轮椅位所属列无法识别: {raw_space!r}")
            buckets[cidx].append(_space_specs(raw_space))
    else:
        raise ShuttleError(
            422,
            "SPACES_REQUIRED",
            "必须提供两列轮椅位 columns（每列按从里到门口顺序，最多 5 位）。",
        )

    columns_out: list[Column] = []
    seen_ids: set[str] = set()
    for cidx in range(MAX_COLUMNS):
        entries = buckets[cidx]
        if len(entries) > MAX_SPACES_PER_COLUMN:
            raise ShuttleError(
                422,
                "TOO_MANY_SPACES",
                f"第 {cidx + 1} 列最多 {MAX_SPACES_PER_COLUMN} 个轮椅位，当前有 {len(entries)} 个。",
                extra={"column_index": cidx, "limit": MAX_SPACES_PER_COLUMN},
            )
        cid = column_names[cidx] or chr(ord("A") + cidx)
        spaces: list[Space] = []
        for j, (supplied_id, specs) in enumerate(entries):
            sid = supplied_id or f"{cid}{j + 1}"
            if sid in seen_ids:
                raise ShuttleError(
                    422, "DUPLICATE_SPACE_ID", f"轮椅位编号 {sid!r} 重复，必须全局唯一。"
                )
            seen_ids.add(sid)
            spaces.append(
                Space(
                    space_id=sid,
                    column_index=cidx,
                    index_from_inner=j,
                    specs=specs,
                    spec_keys={norm_key(spec) for spec in specs},
                    column_id=cid,
                )
            )
        columns_out.append(Column(column_id=cid, column_index=cidx, spaces=spaces))
    return columns_out


def parse_vehicle_data(data: dict[str, Any]) -> dict[str, Any]:
    """Validate/normalize a registration payload into constructor kwargs."""

    wrapper = first_key(data, ("vehicle", "bus", "shuttle", "data"))
    if isinstance(wrapper, dict) and not any(
        key in data for key in ("boarding_point", "columns", "stops")
    ):
        merged = dict(wrapper)
        for key, value in data.items():
            merged.setdefault(key, value)
        data = merged

    boarding_point = first_key(
        data,
        (
            "boarding_point",
            "boarding_point_id",
            "pickup_point",
            "pickup_point_id",
            "shuttle_point",
            "meeting_point",
            "origin_point",
            "pickup",
        ),
    )
    boarding_point_text = clean_text(boarding_point)
    if not boarding_point_text:
        raise ShuttleError(
            422,
            "BOARDING_POINT_REQUIRED",
            "必须提供上车接驳点 boarding_point（需与引路会话到达的接驳点一致）。",
        )

    raw_stops = first_key(
        data,
        (
            "stops",
            "alighting_stops",
            "alight_stops",
            "alighting_stop_order",
            "stop_order",
            "destination_stops",
            "route_stops",
            "stations",
        ),
    )
    stops, stop_index, stop_aliases = _parse_stop_list(raw_stops)
    columns = _build_columns(data)

    inside_out_raw = first_key(
        data,
        (
            "inside_out",
            "pack_from_inner",
            "fill_from_inside",
            "innermost_first",
            "seating_policy",
        ),
    )
    inside_out = True
    if isinstance(inside_out_raw, bool):
        inside_out = inside_out_raw
    elif isinstance(inside_out_raw, str):
        inside_out = norm_key(inside_out_raw) not in {
            "free",
            "any",
            "any_space",
            "free_choice",
            "任意车位",
            "自由选位",
        }

    vehicle_id = clean_text(
        first_key(data, ("vehicle_id", "bus_id", "shuttle_id", "id", "plate", "plate_number"))
    ) or DEFAULT_VEHICLE_ID

    return {
        "vehicle_id": vehicle_id,
        "boarding_point": boarding_point_text,
        "stops": stops,
        "stop_index": stop_index,
        "stop_aliases": stop_aliases,
        "columns": columns,
        "inside_out": inside_out,
    }


def build_vehicle(data: dict[str, Any], *, vehicle_id: str | None = None) -> Vehicle:
    parsed = parse_vehicle_data(data)
    if vehicle_id is not None:
        parsed["vehicle_id"] = vehicle_id
    space_by_id: dict[str, Space] = {}
    for column in parsed["columns"]:
        for space in column.spaces:
            space_by_id[space.space_id] = space
    vehicle = Vehicle(space_by_id=space_by_id, **parsed)
    vehicle.history.append({"type": "vehicle_registered", "at": now_iso()})
    return vehicle


# ---------------------------------------------------------------------------
# Pure feasibility solver
# ---------------------------------------------------------------------------


def solve_seating(
    vehicle: Vehicle,
    fixed: dict[str, str],
    person_keys: Iterable[str] | None = None,
) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    """Return a complete legal assignment, or ``(None, problem)``.

    ``fixed`` maps person key -> space id for every already confirmed boarding
    plus the tentative confirmation.  ``person_keys`` defaults to the full
    roster; fixed keys are skipped when assigning the remaining visitors.
    """

    keys = list(person_keys) if person_keys is not None else list(vehicle.persons)
    spec_of = {key: vehicle.persons[key].spec_key for key in keys if key in vehicle.persons}
    rank_of = {key: vehicle.persons[key].stop_rank for key in keys if key in vehicle.persons}

    space_ids = [[sp.space_id for sp in col.spaces] for col in vehicle.columns]
    space_specs = [[sp.spec_keys for sp in col.spaces] for col in vehicle.columns]
    space_loc: dict[str, tuple[int, int]] = {}
    for c, column in enumerate(vehicle.columns):
        for j, sp in enumerate(column.spaces):
            space_loc[sp.space_id] = (c, j)

    # ---- validate and index fixed placements ------------------------------
    fixed_by_col: list[dict[int, tuple[str, str]]] = [dict(), dict()]
    used_spaces: set[str] = set()
    for person_key, sid in fixed.items():
        person = vehicle.persons.get(person_key)
        if person is None:
            return None, {"code": "UNKNOWN_PERSON", "person_key": person_key}
        space = vehicle.find_space(sid)
        if space is None:
            return None, {"code": "SPACE_NOT_FOUND", "space_id": sid}
        if sid in used_spaces or space.space_id in used_spaces:
            return None, {"code": "SPACE_ALREADY_OCCUPIED", "space_id": space.space_id}
        used_spaces.add(space.space_id)
        if not space.accepts(person.spec_key):
            return None, {
                "code": "WHEELCHAIR_SPEC_MISMATCH",
                "person_key": person_key,
                "space_id": space.space_id,
            }
        c, j = space_loc[space.space_id]
        if j in fixed_by_col[c]:
            return None, {"code": "SPACE_ALREADY_OCCUPIED", "space_id": space.space_id}
        fixed_by_col[c][j] = (person_key, space.space_id)

    fixed_count = [0, 0]
    boundary_rank = [None, None]
    assignment: dict[str, str] = {}
    fixed_at: list[dict[int, str]] = [dict(), dict()]
    for c in range(MAX_COLUMNS):
        positions = sorted(fixed_by_col[c])
        if vehicle.inside_out and positions != list(range(len(positions))):
            return None, {
                "code": "GAP_IN_COLUMN",
                "column_index": c,
                "occupied_positions": positions,
            }
        previous_rank: int | None = None
        for j in positions:
            person_key, sid = fixed_by_col[c][j]
            rank = rank_of[person_key]
            if previous_rank is not None and rank > previous_rank:
                return None, {
                    "code": "ALIGHTING_ORDER_CONFLICT",
                    "column_index": c,
                    "at_position": j,
                    "person_key": person_key,
                }
            previous_rank = rank
            assignment[person_key] = sid
            fixed_at[c][j] = person_key
        fixed_count[c] = len(positions)
        if positions:
            boundary_rank[c] = rank_of[fixed_by_col[c][positions[-1]][0]]

    remaining = [key for key in keys if key not in fixed]
    capacities = [len(space_ids[c]) for c in range(MAX_COLUMNS)]
    open_capacity = sum(max(0, capacities[c] - fixed_count[c]) for c in range(MAX_COLUMNS))
    if len(remaining) > open_capacity:
        return None, {
            "code": "NOT_ENOUGH_SPACES",
            "remaining_visitors": len(remaining),
            "open_spaces": open_capacity,
        }

    n_total = len(keys)

    if not vehicle.inside_out:
        return _solve_free_choice(
            vehicle,
            keys,
            remaining,
            assignment,
            spec_of,
            rank_of,
            fixed_at,
            space_ids,
        )

    # Strict inside-out packing: each column's occupants are a prefix.  Choose
    # the final column sizes (k0, k1 with k0+k1=n_total), then assign the tail
    # slots inner->outer with backtracking.  This is complete because every
    # legal arrangement corresponds to exactly one such size split.
    cap0, cap1 = capacities
    low_k0 = max(fixed_count[0], n_total - cap1)
    high_k0 = min(cap0, n_total - fixed_count[1])

    for k0 in range(low_k0, high_k0 + 1):
        k1 = n_total - k0
        if not (fixed_count[1] <= k1 <= cap1):
            continue

        tail_slots: list[tuple[int, int]] = [
            (0, j) for j in range(fixed_count[0], k0)
        ] + [(1, j) for j in range(fixed_count[1], k1)]

        used: set[str] = set(fixed.keys())
        last_rank = [boundary_rank[0], boundary_rank[1]]
        result = dict(assignment)

        def dfs(slot_index: int) -> dict[str, str] | None:
            if slot_index == len(tail_slots):
                return dict(result) if len(used) == n_total else None
            c, j = tail_slots[slot_index]
            for pk in remaining:
                if pk in used:
                    continue
                specs = space_specs[c][j]
                if specs and spec_of[pk] not in specs:
                    continue
                if last_rank[c] is not None and rank_of[pk] > last_rank[c]:
                    continue
                previous = last_rank[c]
                last_rank[c] = rank_of[pk]
                used.add(pk)
                result[pk] = space_ids[c][j]
                found = dfs(slot_index + 1)
                if found is not None:
                    return found
                result.pop(pk, None)
                used.discard(pk)
                last_rank[c] = previous
            return None

        found = dfs(0)
        if found is not None:
            return found, None

    return None, {"code": "NO_COMPLETE_SEATING", "remaining_visitors": remaining}


def _solve_free_choice(
    vehicle: Vehicle,
    keys: list[str],
    remaining: list[str],
    assignment: dict[str, str],
    spec_of: dict[str, str],
    rank_of: dict[str, int],
    fixed_at: list[dict[int, str]],
    space_ids: list[list[str]],
) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    """Fallback solver when gaps/free space choice are allowed (non-default)."""

    n_total = len(keys)
    used: set[str] = set(assignment.keys())
    result = dict(assignment)
    last_rank: list[int | None] = [None, None]

    # Column-major stream; fixed positions are forced checkpoints that update
    # the last-seen (outermost so far) rank before later free positions.
    stream: list[tuple[str, int, Any]] = []
    for c in range(MAX_COLUMNS):
        for j in range(len(space_ids[c])):
            if j in fixed_at[c]:
                stream.append(("fixed", c, rank_of[fixed_at[c][j]]))
            else:
                stream.append(("free", c, j))
        # No sentinel needed between columns: last_rank is per column.

    suffix_free = [0] * (len(stream) + 1)
    for i in range(len(stream) - 1, -1, -1):
        suffix_free[i] = suffix_free[i + 1] + (1 if stream[i][0] == "free" else 0)

    def dfs(idx: int, persons_left: int) -> dict[str, str] | None:
        if persons_left == 0:
            return dict(result) if len(result) == n_total else None
        if idx >= len(stream) or persons_left > suffix_free[idx]:
            return None

        kind, c, value = stream[idx]
        if kind == "fixed":
            previous = last_rank[c]
            # Fixed placements were already order-validated; still enforce as
            # the stream advances (a free inner slot may precede it).
            if last_rank[c] is not None and value > last_rank[c]:
                return None
            last_rank[c] = value
            found = dfs(idx + 1, persons_left)
            last_rank[c] = previous
            return found

        j = value
        # Option 1: leave this space empty, if enough later free slots exist.
        if persons_left < suffix_free[idx]:
            found = dfs(idx + 1, persons_left)
            if found is not None:
                return found

        # Option 2: place an unused matching visitor here.
        for pk in remaining:
            if pk in used:
                continue
            space = vehicle.columns[c].spaces[j]
            if not space.accepts(spec_of[pk]):
                continue
            if last_rank[c] is not None and rank_of[pk] > last_rank[c]:
                continue
            previous = last_rank[c]
            last_rank[c] = rank_of[pk]
            used.add(pk)
            result[pk] = space.space_id
            found = dfs(idx + 1, persons_left - 1)
            if found is not None:
                return found
            result.pop(pk, None)
            used.discard(pk)
            last_rank[c] = previous
        return None

    found = dfs(0, len(remaining))
    if found is None or len(found) != n_total:
        return None, {"code": "NO_COMPLETE_SEATING", "remaining_visitors": remaining}
    return found, None


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


class ShuttleStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.vehicles: dict[str, Vehicle] = {}
        self.current_id: str = DEFAULT_VEHICLE_ID

    def reset(self) -> None:
        with self._lock:
            self.vehicles.clear()
            self.current_id = DEFAULT_VEHICLE_ID

    def reset_vehicle(self, vehicle_id: str) -> None:
        with self._lock:
            self.vehicles.pop(vehicle_id, None)
            if self.current_id == vehicle_id:
                self.current_id = DEFAULT_VEHICLE_ID

    def list_vehicles(self) -> list[Vehicle]:
        with self._lock:
            return list(self.vehicles.values())

    def has(self, vehicle_id: str) -> bool:
        with self._lock:
            return vehicle_id in self.vehicles

    def get(self, vehicle_id: str | None = None) -> Vehicle:
        with self._lock:
            vid = vehicle_id or self.current_id
            vehicle = self.vehicles.get(vid)
            if vehicle is None and vehicle_id is None:
                # Singleton fallback: maybe only one vehicle was registered
                # under an explicit id and callers hit /api/shuttle.
                if len(self.vehicles) == 1:
                    vehicle = next(iter(self.vehicles.values()))
                    self.current_id = vehicle.vehicle_id
            if vehicle is None:
                raise ShuttleError(
                    404,
                    "VEHICLE_NOT_REGISTERED",
                    "尚未登记接驳车；请先在 /docs 调用登记接口提交上车接驳点、下车站顺序和两列轮椅位。",
                    extra={"vehicle_id": vid},
                )
            if vehicle_id is None:
                self.current_id = vehicle.vehicle_id
            return vehicle

    def register(self, data: dict[str, Any], vehicle_id: str | None = None) -> Vehicle:
        with self._lock:
            vid = vehicle_id or clean_text(
                first_key(data, ("vehicle_id", "bus_id", "shuttle_id", "id"))
            ) or DEFAULT_VEHICLE_ID
            vehicle = build_vehicle(data, vehicle_id=vid)
            roster = first_key(data, ("roster", "visitors", "persons", "entries", "passengers"))
            if roster is not None:
                entries = roster if isinstance(roster, list) else as_list(roster)
                add_roster_entries(vehicle, entries, replace=True)
            with vehicle.lock:
                vehicle.history.append({"type": "registration_committed", "revision": vehicle.revision})
            self.vehicles[vid] = vehicle
            self.current_id = vid
            return vehicle


STORE = ShuttleStore()


# ---------------------------------------------------------------------------
# Arrival integration with guidance sessions
# ---------------------------------------------------------------------------


def guidance_arrival(person: Person, boarding_point: str) -> tuple[bool, str | None, str | None]:
    """Return ``(at_point, source, current_point)`` using guidance sessions."""

    if not person.session_id:
        return False, None, None
    try:
        from .service import SESSIONS, STORE_LOCK
    except Exception:  # pragma: no cover - guidance module always present
        return False, None, None

    with STORE_LOCK:
        session = SESSIONS.get(person.session_id)
        if session is None:
            return False, "session_unknown", None
        current_point = session.current_point
        status = session.status
    at_point = current_point == boarding_point or (
        status == "arrived" and current_point == boarding_point
    )
    return at_point, "guidance", current_point


def person_arrival(vehicle: Vehicle, person: Person) -> dict[str, Any]:
    guidance_at, source, current_point = guidance_arrival(person, vehicle.boarding_point)
    arrived = person.manual_arrived or guidance_at
    if person.manual_arrived:
        source = "manual" if not guidance_at else "manual+guidance"
    elif guidance_at:
        source = "guidance"
    return {
        "arrived": arrived,
        "arrival_source": source if arrived else (source or "none"),
        "guidance_current_point": current_point,
        "boarding_point": vehicle.boarding_point,
    }


# ---------------------------------------------------------------------------
# Roster operations
# ---------------------------------------------------------------------------


def _person_from_entry(vehicle: Vehicle, entry: Any, index: int) -> Person:
    if not isinstance(entry, dict):
        raise ShuttleError(
            422, "INVALID_ROSTER_ENTRY", f"第 {index + 1} 条名单必须是对象，收到 {entry!r}。"
        )
    session_id = clean_text(
        first_key(
            entry,
            (
                "session_id",
                "guidance_session_id",
                "guide_session_id",
                "guidance_session",
                "session",
                "sid",
            ),
        )
    ) or None
    visitor_id = clean_text(
        first_key(entry, ("visitor_id", "person_id", "passenger_id", "id", "uuid"))
    ) or None
    name = clean_text(first_key(entry, ("name", "visitor_name", "passenger_name"))) or None
    if not session_id and not visitor_id:
        raise ShuttleError(
            422,
            "SESSION_ID_REQUIRED",
            f"第 {index + 1} 条名单缺少引路会话号 session_id（或访客编号 visitor_id）。",
        )
    key = session_id or visitor_id or ""

    raw_spec = first_key(
        entry,
        (
            "wheelchair_spec",
            "wheelchair_type",
            "wheelchair_size",
            "chair_spec",
            "spec",
            "size",
            "type",
        ),
    )
    spec = clean_text(raw_spec)
    if not spec:
        raise ShuttleError(
            422,
            "WHEELCHAIR_SPEC_REQUIRED",
            f"访客 {key} 缺少轮椅规格 wheelchair_spec。",
        )

    raw_stop = first_key(
        entry,
        (
            "destination_stop",
            "alighting_stop",
            "alight_stop",
            "get_off_stop",
            "stop_id",
            "destination",
            "stop",
            "alighting_station",
        ),
    )
    stop_text = clean_text(raw_stop)
    if not stop_text:
        raise ShuttleError(
            422, "DESTINATION_STOP_REQUIRED", f"访客 {key} 缺少下车站 destination_stop。"
        )
    canonical = vehicle.stop_index.get(stop_text)
    if canonical is None:
        canonical_alias = vehicle.stop_aliases.get(norm_key(stop_text))
        if canonical_alias is not None:
            stop_text = canonical_alias
            canonical = vehicle.stop_index[stop_text]
    if canonical is None:
        raise ShuttleError(
            422,
            "UNKNOWN_ALIGHTING_STOP",
            f"访客 {key} 的下车站 {stop_text!r} 不在登记的下车站顺序中。",
            extra={"submitted_stop": stop_text, "valid_stops": vehicle.stops},
        )

    manual_arrived = bool(
        first_key(entry, ("arrived", "has_arrived", "at_boarding_point", "manual_arrived"))
        or False
    )
    return Person(
        key=key,
        session_id=session_id,
        visitor_id=visitor_id,
        name=name,
        spec=spec,
        spec_key=norm_key(spec),
        destination_stop=stop_text,
        stop_rank=canonical,
        manual_arrived=manual_arrived,
        raw=dict(entry),
    )


def add_roster_entries(
    vehicle: Vehicle,
    entries: list[Any],
    *,
    replace: bool = False,
) -> dict[str, Any]:
    # Parse/validate everything before mutating state.
    parsed = [_person_from_entry(vehicle, entry, i) for i, entry in enumerate(entries)]

    with vehicle.lock:
        if replace:
            vehicle.persons.clear()
            vehicle.person_order.clear()
            vehicle.boardings.clear()

        merged: dict[str, Person] = dict(vehicle.persons)
        for person in parsed:
            existing = merged.get(person.key)
            if existing is not None and person.key in vehicle.boardings:
                if (
                    existing.spec_key != person.spec_key
                    or existing.stop_rank != person.stop_rank
                ):
                    raise ShuttleError(
                        409,
                        "VISITOR_ALREADY_BOARDED",
                        f"引路会话 {person.key} 已确认登车且车位固定，不能修改其规格或下车站。",
                        extra={"space_id": vehicle.boardings[person.key].space_id},
                    )
                # Identical re-submission is a no-op.
                continue
            merged[person.key] = person

        if len(merged) > MAX_ROSTER:
            raise ShuttleError(
                422,
                "ROSTER_LIMIT_EXCEEDED",
                f"名单最多 {MAX_ROSTER} 人，当前提交后将有 {len(merged)} 人。",
                extra={"limit": MAX_ROSTER, "would_have": len(merged)},
            )

        for person in parsed:
            if person.key not in vehicle.persons:
                vehicle.person_order.append(person.key)
            vehicle.persons[person.key] = person
        vehicle.revision += 1
        vehicle.history.append(
            {
                "type": "roster_updated",
                "entries": len(parsed),
                "replace": replace,
                "roster_count": len(vehicle.persons),
                "revision": vehicle.revision,
                "at": now_iso(),
            }
        )
        return roster_view(vehicle)


def roster_view(vehicle: Vehicle) -> dict[str, Any]:
    entries = [person_out(vehicle, vehicle.persons[key]) for key in vehicle.person_order]
    return {
        "roster_count": len(vehicle.persons),
        "roster_limit": MAX_ROSTER,
        "roster": entries,
        # Synonyms for clients using different resource wording.
        "visitors": entries,
        "persons": entries,
        "entries": entries,
        "revision": vehicle.revision,
    }


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def space_out(vehicle: Vehicle, space: Space) -> dict[str, Any]:
    occupied_by: str | None = None
    for key, boarding in vehicle.boardings.items():
        if boarding.space_id == space.space_id:
            occupied_by = key
            break
    return {
        "space_id": space.space_id,
        "column_id": space.column_id,
        "column_index": space.column_index,
        "position_from_inner": space.index_from_inner + 1,
        "index_from_inner": space.index_from_inner,
        "supported_specs": list(space.specs),
        "accepts_any_spec": not space.spec_keys,
        "occupied": occupied_by is not None,
        "occupied_by_session_id": occupied_by,
    }


def person_out(vehicle: Vehicle, person: Person) -> dict[str, Any]:
    arrival = person_arrival(vehicle, person)
    boarding = vehicle.boardings.get(person.key)
    return {
        "session_id": person.session_id or person.key,
        "visitor_id": person.visitor_id,
        "name": person.name,
        "key": person.key,
        "wheelchair_spec": person.spec,
        "destination_stop": person.destination_stop,
        "stop_order": person.stop_rank + 1,
        "stop_index": person.stop_rank,
        "boarded": boarding is not None,
        "space_id": boarding.space_id if boarding else None,
        "arrived": arrival["arrived"],
        "arrival_source": arrival["arrival_source"],
        "guidance_current_point": arrival["guidance_current_point"],
    }


def boarding_out(vehicle: Vehicle, boarding: Boarding) -> dict[str, Any]:
    person = vehicle.persons[boarding.session_key]
    space = vehicle.space_by_id[boarding.space_id]
    return {
        "session_id": person.session_id or person.key,
        "visitor_id": person.visitor_id,
        "name": person.name,
        "wheelchair_spec": person.spec,
        "destination_stop": person.destination_stop,
        "stop_order": person.stop_rank + 1,
        "space_id": space.space_id,
        "column_id": space.column_id,
        "column_index": space.column_index,
        "position_from_inner": space.index_from_inner + 1,
        "sequence": boarding.sequence,
        "confirmed_at": boarding.confirmed_at,
        "revision": boarding.revision,
    }


def completion_out(vehicle: Vehicle, assignment: dict[str, str]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for key, sid in assignment.items():
        person = vehicle.persons.get(key)
        space = vehicle.space_by_id.get(sid)
        if person is None or space is None:
            continue
        result.append(
            {
                "session_id": person.session_id or key,
                "visitor_id": person.visitor_id,
                "wheelchair_spec": person.spec,
                "destination_stop": person.destination_stop,
                "space_id": sid,
                "column_id": space.column_id,
                "position_from_inner": space.index_from_inner + 1,
                "already_confirmed": key in vehicle.boardings,
            }
        )
    # Sort explicitly by column then position for readable output.
    result.sort(
        key=lambda item: (
            vehicle.space_by_id[item["space_id"]].column_index,
            vehicle.space_by_id[item["space_id"]].index_from_inner,
        )
    )
    return result


def enumerate_combinations(vehicle: Vehicle) -> list[dict[str, Any]]:
    """All currently confirmable (arrived visitor x legal space) pairs."""

    combos: list[dict[str, Any]] = []
    with vehicle.lock:
        occupied_space_ids = {b.space_id for b in vehicle.boardings.values()}
        counts = [0, 0]
        for boarding in vehicle.boardings.values():
            space = vehicle.space_by_id[boarding.space_id]
            counts[space.column_index] += 1

        def inner_neighbor_rank(space: Space) -> int | None:
            """Stop rank of the occupied position immediately inside this one."""

            if space.index_from_inner == 0:
                return None
            neighbor_index = space.index_from_inner - 1
            for boarding in vehicle.boardings.values():
                bspace = vehicle.space_by_id[boarding.space_id]
                if (
                    bspace.column_index == space.column_index
                    and bspace.index_from_inner == neighbor_index
                ):
                    return vehicle.persons[boarding.session_key].stop_rank
            return None

        for key in vehicle.person_order:
            person = vehicle.persons[key]
            if key in vehicle.boardings:
                continue
            arrival = person_arrival(vehicle, person)
            if not arrival["arrived"]:
                continue
            for c in range(MAX_COLUMNS):
                if vehicle.inside_out:
                    j = counts[c]
                    candidate_spaces = (
                        [vehicle.columns[c].spaces[j]]
                        if j < len(vehicle.columns[c].spaces)
                        else []
                    )
                else:
                    candidate_spaces = [
                        sp
                        for sp in vehicle.columns[c].spaces
                        if sp.space_id not in occupied_space_ids
                    ]
                for space in candidate_spaces:
                    if not space.accepts(person.spec_key):
                        continue
                    neighbor_rank = inner_neighbor_rank(space)
                    if neighbor_rank is not None and person.stop_rank > neighbor_rank:
                        continue

                    tentative_fixed = {
                        pk: b.space_id for pk, b in vehicle.boardings.items()
                    }
                    tentative_fixed[key] = space.space_id
                    assignment, problem = solve_seating(vehicle, tentative_fixed)
                    if assignment is None:
                        continue
                    combos.append(
                        {
                            "combination_id": f"{key}@{space.space_id}",
                            "session_id": person.session_id or key,
                            "visitor_id": person.visitor_id,
                            "key": key,
                            "wheelchair_spec": person.spec,
                            "destination_stop": person.destination_stop,
                            "stop_order": person.stop_rank + 1,
                            "space_id": space.space_id,
                            "column_id": space.column_id,
                            "column_index": space.column_index,
                            "position_from_inner": space.index_from_inner + 1,
                            "feasible_completion": completion_out(vehicle, assignment),
                        }
                    )
    return combos


def boarded_view(vehicle: Vehicle) -> dict[str, Any]:
    with vehicle.lock:
        ordered = sorted(vehicle.boardings.values(), key=lambda b: b.sequence)
        entries = [boarding_out(vehicle, b) for b in ordered]
        return {
            "boarded_count": len(ordered),
            "boarded_limit": MAX_ROSTER,
            "boarded": entries,
            # Synonyms.
            "boardings": entries,
            "passengers": entries,
            "confirmed_boardings": entries,
            "revision": vehicle.revision,
        }


def spaces_view(vehicle: Vehicle) -> dict[str, Any]:
    with vehicle.lock:
        return {
            "space_count": len(vehicle.all_spaces),
            "max_spaces_per_column": MAX_SPACES_PER_COLUMN,
            "columns": [
                {
                    "column_id": column.column_id,
                    "column_index": column.column_index,
                    "spaces": [space_out(vehicle, sp) for sp in column.spaces],
                }
                for column in vehicle.columns
            ],
            "revision": vehicle.revision,
        }


def vehicle_state(vehicle: Vehicle) -> dict[str, Any]:
    with vehicle.lock:
        combos = enumerate_combinations(vehicle)
        state: dict[str, Any] = {
            "vehicle_id": vehicle.vehicle_id,
            "boarding_point": vehicle.boarding_point,
            "stops": list(vehicle.stops),
            "stop_count": len(vehicle.stops),
            "inside_out": vehicle.inside_out,
            "created_at": vehicle.created_at,
            "revision": vehicle.revision,
            "roster_limit": MAX_ROSTER,
        }
        state.update(roster_view(vehicle))
        state.update(boarded_view(vehicle))
        state.update(spaces_view(vehicle))
        state["confirmable_count"] = len(combos)
        state["confirmable_combinations"] = combos
        state["combinations"] = combos
        state["history"] = list(vehicle.history[-20:])
        return state


# ---------------------------------------------------------------------------
# Arrival / confirmation actions
# ---------------------------------------------------------------------------


def mark_arrival(vehicle: Vehicle, payload: dict[str, Any]) -> dict[str, Any]:
    refs = _extract_person_refs(payload)
    with vehicle.lock:
        person = _require_person(vehicle, refs)
        person.manual_arrived = True
        vehicle.revision += 1
        vehicle.history.append(
            {"type": "visitor_marked_arrived", "session_key": person.key, "at": now_iso()}
        )
        return {"marked_arrived": True, "person": person_out(vehicle, person)}


def _extract_person_refs(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload
    wrapped = first_key(payload, ("confirmation", "boarding", "data"))
    if isinstance(wrapped, dict):
        value = _extract_person_refs(wrapped)
        if value is not None:
            return value
    return first_key(
        payload,
        (
            "session_id",
            "guidance_session_id",
            "guide_session_id",
            "guidanceSessionId",
            "sessionId",
            "visitor_id",
            "person_id",
            "passenger_id",
            "visitorId",
            "personId",
            "passengerId",
            "key",
            "visitor",
            "person",
            "id",
        ),
    )


def _extract_space_ref(payload: dict[str, Any]) -> Any:
    wrapped = first_key(payload, ("confirmation", "boarding", "data"))
    source = wrapped if isinstance(wrapped, dict) else payload
    ref = first_key(
        source,
        (
            "space_id",
            "seat_id",
            "spot_id",
            "wheelchair_space_id",
            "wheelchairSpaceId",
            "spaceId",
            "seatId",
            "spotId",
            "space",
            "seat",
            "position",
        ),
    )
    if ref is not None:
        return ref
    combination_id = first_key(source, ("combination_id", "combo_id"))
    if isinstance(combination_id, str) and "@" in combination_id:
        return combination_id.split("@", 1)[1]
    return None


def _person_from_combination(payload: dict[str, Any]) -> str | None:
    combination_id = first_key(payload, ("combination_id", "combo_id"))
    if isinstance(combination_id, str) and "@" in combination_id:
        return combination_id.split("@", 1)[0]
    return None


def _require_person(vehicle: Vehicle, ref: Any) -> Person:
    person = vehicle.find_person(ref)
    if person is None:
        raise ShuttleError(
            404,
            "VISITOR_NOT_ON_ROSTER",
            f"名单中找不到引路会话/访客 {ref!r}；请先把该访客加入名单。",
        )
    return person


def confirm_boarding(vehicle: Vehicle, payload: dict[str, Any]) -> dict[str, Any]:
    expected_revision = first_key(
        payload, ("expected_revision", "revision", "roster_revision", "version", "expected_version")
    )
    person_ref = _extract_person_refs(payload)
    space_ref = _extract_space_ref(payload)
    idem_key = first_key(payload, ("idempotency_key", "request_id")) or uuid.uuid4().hex

    # Serialize all confirmations for this vehicle. Every check below runs
    # against the latest committed roster/boarding state.
    with vehicle.lock:
        if expected_revision is not None:
            try:
                expected = int(expected_revision)
            except (TypeError, ValueError):
                expected = -1
            if expected != vehicle.revision:
                raise ShuttleError(
                    409,
                    "ROSTER_REVISION_CONFLICT",
                    f"名单版本已更新（当前 revision={vehicle.revision}，提交期望 {expected}）；"
                    "请以最新登车名单为准重新获取可确认组合后再提交。",
                    extra={"current_revision": vehicle.revision, "expected_revision": expected},
                )

        person = vehicle.find_person(person_ref)
        if person is None:
            combo_key = _person_from_combination(payload)
            if combo_key is not None:
                person = vehicle.find_person(combo_key)
        if person is None:
            _require_person(vehicle, person_ref)  # raises the standard 404
        assert person is not None

        existing = vehicle.boardings.get(person.key)
        if existing is not None:
            raise ShuttleError(
                409,
                "VISITOR_ALREADY_BOARDED",
                f"访客 {person.session_id or person.key} 已确认登车，固定车位 "
                f"{existing.space_id}，不能重复确认。",
                extra={
                    "space_id": existing.space_id,
                    "current_revision": vehicle.revision,
                },
            )

        arrival = person_arrival(vehicle, person)
        if not arrival["arrived"]:
            raise ShuttleError(
                409,
                "VISITOR_NOT_ARRIVED",
                f"访客 {person.session_id or person.key} 尚未到达接驳点 "
                f"{vehicle.boarding_point}，不能确认登车。",
                extra={
                    **arrival,
                    "current_revision": vehicle.revision,
                },
            )

        # Resolve space; if omitted, only accept when exactly one combo exists.
        space: Space | None = None
        if space_ref is None:
            combos = [
                combo
                for combo in enumerate_combinations(vehicle)
                if combo["key"] == person.key
            ]
            if len(combos) == 1:
                space = vehicle.space_by_id[combos[0]["space_id"]]
            elif not combos:
                raise ShuttleError(
                    409,
                    "NO_CONFIRMABLE_SPACE",
                    f"访客 {person.key} 当前没有既合规又能保证名单其余人全部就位的车位。",
                    extra={"current_revision": vehicle.revision},
                )
            else:
                raise ShuttleError(
                    409,
                    "SPACE_ID_REQUIRED",
                    "该访客有多个可确认车位，请在 space_id 中指定一人一位。",
                    extra={"confirmable_space_ids": [c["space_id"] for c in combos]},
                )
        else:
            space = vehicle.find_space(space_ref)
            if space is None:
                raise ShuttleError(
                    404,
                    "SPACE_NOT_FOUND",
                    f"登记的轮椅位中找不到 {space_ref!r}。",
                    extra={"known_space_ids": list(vehicle.space_by_id)},
                )

        assert space is not None

        # Occupancy / fixed-space check.
        for other_key, boarding in vehicle.boardings.items():
            if boarding.space_id == space.space_id:
                raise ShuttleError(
                    409,
                    "SPACE_ALREADY_OCCUPIED",
                    f"车位 {space.space_id} 已由访客 {other_key} 确认固定。",
                    extra={
                        "space_id": space.space_id,
                        "occupied_by_session_id": other_key,
                        "current_revision": vehicle.revision,
                    },
                )

        counts = [0, 0]
        for boarding in vehicle.boardings.values():
            counts[vehicle.space_by_id[boarding.space_id].column_index] += 1

        # Inside-out placement rule.
        if vehicle.inside_out and space.index_from_inner != counts[space.column_index]:
            expected_space = None
            j = counts[space.column_index]
            if j < len(vehicle.columns[space.column_index].spaces):
                expected_space = vehicle.columns[space.column_index].spaces[j].space_id
            raise ShuttleError(
                409,
                "NOT_INNERMOST_EMPTY_SPACE",
                "每列必须从最里面的空位开始就位；"
                + (
                    f"该列当前可确认的最里侧空车位是 {expected_space}，"
                    if expected_space
                    else "该列已没有从里向外的连续空车位，"
                )
                + f"不能直接使用 {space.space_id}。",
                extra={
                    "space_id": space.space_id,
                    "innermost_empty_space_id": expected_space,
                    "current_revision": vehicle.revision,
                },
            )

        # Spec match.
        if not space.accepts(person.spec_key):
            raise ShuttleError(
                409,
                "WHEELCHAIR_SPEC_MISMATCH",
                f"访客轮椅规格 {person.spec!r} 不能在车位 {space.space_id} 固定；"
                f"该车位支持: {', '.join(space.specs) or '未声明（视为任意）'}。",
                extra={
                    "space_id": space.space_id,
                    "wheelchair_spec": person.spec,
                    "supported_specs": list(space.specs),
                    "current_revision": vehicle.revision,
                },
            )

        # Alighting order vs the occupied position immediately inside this one.
        inner: Person | None = None
        if space.index_from_inner > 0:
            neighbor_index = space.index_from_inner - 1
            for boarding in vehicle.boardings.values():
                bspace = vehicle.space_by_id[boarding.space_id]
                if (
                    bspace.column_index == space.column_index
                    and bspace.index_from_inner == neighbor_index
                ):
                    inner = vehicle.persons[boarding.session_key]
                    break
        if inner is not None and person.stop_rank > inner.stop_rank:
            raise ShuttleError(
                409,
                "ALIGHTING_ORDER_CONFLICT",
                "靠门乘客必须比里面乘客先下车或同站下车："
                f"{person.key} 在 {person.destination_stop}（第 {person.stop_rank + 1} 站）下车，"
                f"晚于其内侧相邻乘客 {inner.key} 的 {inner.destination_stop}"
                f"（第 {inner.stop_rank + 1} 站）。",
                extra={
                    "space_id": space.space_id,
                    "inner_session_id": inner.key,
                    "current_revision": vehicle.revision,
                },
            )

        # Look-ahead guarantee: every remaining roster visitor must still fit.
        tentative_fixed = {key: b.space_id for key, b in vehicle.boardings.items()}
        tentative_fixed[person.key] = space.space_id
        assignment, problem = solve_seating(vehicle, tentative_fixed)
        if assignment is None:
            blockers = _blocker_summary(vehicle, tentative_fixed)
            raise ShuttleError(
                409,
                "CONFIRMATION_LEAVES_ROSTER_UNSEATABLE",
                "不能确认：把该访客固定到这个车位后，名单上其余访客（含尚未到站者）"
                "无法全部按规格匹配、由里向外和下车顺序规则就位。",
                extra={
                    "requested": {"session_id": person.key, "space_id": space.space_id},
                    "problem": problem,
                    "blockers": blockers,
                    "current_revision": vehicle.revision,
                },
            )

        # Commit.
        sequence = len(vehicle.boardings) + 1
        vehicle.revision += 1
        boarding = Boarding(
            session_key=person.key,
            space_id=space.space_id,
            sequence=sequence,
            confirmed_at=now_iso(),
            revision=vehicle.revision,
        )
        vehicle.boardings[person.key] = boarding
        vehicle.history.append(
            {
                "type": "boarding_confirmed",
                "session_key": person.key,
                "space_id": space.space_id,
                "sequence": sequence,
                "idempotency_key": idem_key,
                "revision": vehicle.revision,
                "at": boarding.confirmed_at,
            }
        )

        ordered = sorted(vehicle.boardings.values(), key=lambda b: b.sequence)
        boarded_entries = [boarding_out(vehicle, b) for b in ordered]
        return {
            "confirmed": True,
            "status": "boarded",
            "session_id": person.session_id or person.key,
            "visitor_id": person.visitor_id,
            "key": person.key,
            "space_id": space.space_id,
            "vehicle_id": vehicle.vehicle_id,
            "revision": vehicle.revision,
            "boarding": boarding_out(vehicle, boarding),
            "boarded": boarded_entries,
            "boardings": boarded_entries,
            "passengers": boarded_entries,
            "boarded_count": len(ordered),
        }


def _blocker_summary(vehicle: Vehicle, tentative_fixed: dict[str, str]) -> list[dict[str, Any]]:
    fixed_keys = set(tentative_fixed)
    blockers: list[dict[str, Any]] = []
    for key in vehicle.person_order:
        if key in fixed_keys:
            continue
        person = vehicle.persons[key]
        spec_spaces = [
            sp.space_id for sp in vehicle.all_spaces if sp.accepts(person.spec_key)
        ]
        blockers.append(
            {
                "session_id": person.session_id or key,
                "wheelchair_spec": person.spec,
                "destination_stop": person.destination_stop,
                "arrived": person_arrival(vehicle, person)["arrived"],
                "spec_compatible_space_ids": spec_spaces,
            }
        )
    return blockers
