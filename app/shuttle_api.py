"""HTTP routes for shuttle-bus wheelchair boarding.

The canonical API lives under ``/api/shuttle`` and operates on the currently
registered bus (the task describes registering *one* vehicle).  Vehicle-scoped
routes under ``/api/shuttle/vehicles/{vehicle_id}`` and a set of hidden
compatibility aliases using common resource names are also registered.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Request

from .shuttle_service import (
    STORE,
    ShuttleError,
    add_roster_entries,
    boarded_view,
    confirm_boarding,
    mark_arrival,
    roster_view,
    spaces_view,
    vehicle_state,
)

router = APIRouter()

REGISTER_EXAMPLE = {
    "vehicle_id": "bus-1",
    "boarding_point": "shuttle-point",
    "stops": ["east-gate", "central", "south-station"],
    "columns": [
        {
            "column_id": "left-inner-to-door",
            "spaces": [
                {"space_id": "L1", "specs": ["std", "wide"]},
                {"space_id": "L2", "specs": ["std"]},
            ],
        },
        {
            "column_id": "right-inner-to-door",
            "spaces": [
                {"space_id": "R1", "specs": ["std"]},
                {"space_id": "R2", "specs": ["std"]},
            ],
        },
    ],
}

ROSTER_EXAMPLE = {
    "visitors": [
        {
            "session_id": "<guidance-session-id>",
            "wheelchair_spec": "wide",
            "destination_stop": "central",
        }
    ]
}

CONFIRM_EXAMPLE = {"session_id": "<guidance-session-id>", "space_id": "L1"}


def _roster_entries(payload: Any) -> tuple[list[Any], bool]:
    """Extract roster entries and an optional replace directive."""

    replace = False
    if isinstance(payload, list):
        return payload, False
    if not isinstance(payload, dict):
        raise ShuttleError(422, "INVALID_ROSTER", "名单请求体必须是访客对象或访客对象数组。")

    replace = bool(payload.get("replace") or payload.get("replace_all"))
    for key in ("visitors", "persons", "entries", "roster", "items", "passengers"):
        if key in payload and payload[key] is not None:
            value = payload[key]
            return (value if isinstance(value, list) else [value]), replace
    # A single visitor object posted directly.
    if payload.get("session_id") or payload.get("guidance_session_id") or payload.get("visitor_id"):
        return [payload], replace
    raise ShuttleError(
        422,
        "ROSTER_ENTRIES_REQUIRED",
        "请在 visitors/roster 中提供名单，或直接提交单个访客对象。",
    )


# ---------------------------------------------------------------------------
# Endpoint implementations (vehicle_id None means the current singleton bus)
# ---------------------------------------------------------------------------


async def ep_register(
    payload: Any = Body(default=None, examples={"register": {"summary": "登记示例", "value": REGISTER_EXAMPLE}}),
    vehicle_id: str | None = None,
) -> dict[str, Any]:
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ShuttleError(422, "INVALID_VEHICLE", "车辆登记请求体必须是 JSON 对象。")
    vehicle = STORE.register(payload, vehicle_id=vehicle_id)
    return {"registered": True, "created_or_replaced": True, **vehicle_state(vehicle)}


async def ep_state(request: Request, vehicle_id: str | None = None) -> dict[str, Any]:
    return vehicle_state(STORE.get(vehicle_id))


async def ep_list(request: Request) -> dict[str, Any]:
    vehicles = STORE.list_vehicles()
    return {
        "vehicle_count": len(vehicles),
        "current_vehicle_id": STORE.current_id,
        "vehicles": [
            {
                "vehicle_id": v.vehicle_id,
                "boarding_point": v.boarding_point,
                "stops": list(v.stops),
                "space_count": len(v.all_spaces),
                "revision": v.revision,
                "roster_count": len(v.persons),
                "boarded_count": len(v.boardings),
            }
            for v in vehicles
        ],
    }


async def ep_reset_all(request: Request) -> dict[str, Any]:
    STORE.reset()
    return {"reset": True, "scope": "all_vehicles"}


async def ep_reset_vehicle(request: Request, vehicle_id: str) -> dict[str, Any]:
    STORE.reset_vehicle(vehicle_id)
    return {"reset": True, "scope": "vehicle", "vehicle_id": vehicle_id}


async def ep_roster_add(
    payload: Any = Body(default=None, examples={"roster": {"summary": "名单示例", "value": ROSTER_EXAMPLE}}),
    vehicle_id: str | None = None,
) -> dict[str, Any]:
    entries, replace_flag = _roster_entries(payload)
    vehicle = STORE.get(vehicle_id)
    result = add_roster_entries(vehicle, entries, replace=replace_flag)
    return {"updated": True, **result}


async def ep_roster_replace(
    payload: Any = Body(default=None, examples={"roster": {"summary": "名单示例", "value": ROSTER_EXAMPLE}}),
    vehicle_id: str | None = None,
) -> dict[str, Any]:
    entries, _body_replace = _roster_entries(payload)
    vehicle = STORE.get(vehicle_id)
    return {"replaced": True, **add_roster_entries(vehicle, entries, replace=True)}


async def ep_roster_get(request: Request, vehicle_id: str | None = None) -> dict[str, Any]:
    return roster_view(STORE.get(vehicle_id))


async def ep_spaces(request: Request, vehicle_id: str | None = None) -> dict[str, Any]:
    return spaces_view(STORE.get(vehicle_id))


async def ep_boarded(request: Request, vehicle_id: str | None = None) -> dict[str, Any]:
    return boarded_view(STORE.get(vehicle_id))


async def ep_confirmable(vehicle_id: str | None = None) -> dict[str, Any]:
    vehicle = STORE.get(vehicle_id)
    from .shuttle_service import enumerate_combinations

    combos = enumerate_combinations(vehicle)
    return {
        "vehicle_id": vehicle.vehicle_id,
        "boarding_point": vehicle.boarding_point,
        "revision": vehicle.revision,
        "combination_count": len(combos),
        "combinations": combos,
        # Explicit alias with the full phrase used in the specification.
        "confirmable_combinations": combos,
    }


async def ep_confirm(
    payload: Any = Body(default=None, examples={"confirm": {"summary": "确认登车示例", "value": CONFIRM_EXAMPLE}}),
    vehicle_id: str | None = None,
) -> dict[str, Any]:
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ShuttleError(422, "INVALID_CONFIRMATION", "确认登车请求体必须是 JSON 对象。")
    # Allow {"vehicle_id": "..."} in the body for singleton-style routes.
    vid = vehicle_id or payload.get("vehicle_id") or None
    vehicle = STORE.get(vid)
    return confirm_boarding(vehicle, payload)


async def ep_arrive(
    request: Request,
    payload: Any = Body(default=None),
    vehicle_id: str | None = None,
) -> dict[str, Any]:
    if payload is None:
        # Maybe session id was passed as query param.
        session_id = request.query_params.get("session_id") if request else None
        payload = {"session_id": session_id} if session_id else {}
    if not isinstance(payload, dict):
        raise ShuttleError(422, "INVALID_ARRIVAL", "到站登记请求体必须是 JSON 对象。")
    vehicle = STORE.get(vehicle_id or payload.get("vehicle_id"))
    return mark_arrival(vehicle, payload)


async def ep_session_board(
    session_id: str,
    payload: Any = Body(default=None),
    vehicle_id: str | None = None,
) -> dict[str, Any]:
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    payload = dict(payload)
    payload["session_id"] = session_id
    vehicle = STORE.get(vehicle_id or payload.get("vehicle_id"))
    return confirm_boarding(vehicle, payload)


# ---------------------------------------------------------------------------
# Canonical, documented routes
# ---------------------------------------------------------------------------

_CANONICAL: list[tuple[str, str, Any, str]] = [
    ("POST", "/api/shuttle", ep_register, "登记/替换一辆接驳车（接驳点、下车站顺序、两列轮椅位）"),
    ("PUT", "/api/shuttle", ep_register, "登记/替换当前接驳车（幂等）"),
    ("GET", "/api/shuttle", ep_state, "车辆全量状态：名单、已上车、可确认组合"),
    ("DELETE", "/api/shuttle", ep_reset_all, "清空全部接驳车登记与名单（重置）"),
    ("POST", "/api/shuttle/roster", ep_roster_add, "加入/更新名单访客（最多 10 人，可批量）"),
    ("PUT", "/api/shuttle/roster", ep_roster_replace, "整体替换名单并清空已确认车位"),
    ("GET", "/api/shuttle/roster", ep_roster_get, "查看名单"),
    ("GET", "/api/shuttle/spaces", ep_spaces, "查看两列轮椅位与占用情况"),
    ("GET", "/api/shuttle/boarded", ep_boarded, "司机查询：已上车名单（车位已固定）"),
    ("GET", "/api/shuttle/confirmable", ep_confirmable, "司机查询：当前可确认的全部访客×车位组合"),
    ("POST", "/api/shuttle/confirm", ep_confirm, "确认登车：指定一个访客（引路会话号）和一个车位"),
    ("POST", "/api/shuttle/arrive", ep_arrive, "手工标记访客已到接驳点（引路会话通常自动判定）"),
    ("POST", "/api/shuttle/reset", ep_reset_all, "重置接驳车数据"),
    # Vehicle collection / scoped resource.
    ("POST", "/api/shuttle/vehicles", ep_register, "登记一辆具名接驳车"),
    ("GET", "/api/shuttle/vehicles", ep_list, "列出全部接驳车"),
    ("GET", "/api/shuttle/vehicles/{vehicle_id}", ep_state, "查看指定接驳车状态"),
    ("PUT", "/api/shuttle/vehicles/{vehicle_id}", ep_register, "替换指定接驳车登记"),
    ("DELETE", "/api/shuttle/vehicles/{vehicle_id}", ep_reset_vehicle, "删除/重置指定接驳车"),
    ("GET", "/api/shuttle/vehicles/{vehicle_id}/roster", ep_roster_get, "查看指定车名单"),
    ("POST", "/api/shuttle/vehicles/{vehicle_id}/roster", ep_roster_add, "更新指定车名单"),
    ("PUT", "/api/shuttle/vehicles/{vehicle_id}/roster", ep_roster_replace, "替换指定车名单"),
    ("GET", "/api/shuttle/vehicles/{vehicle_id}/spaces", ep_spaces, "查看指定车轮椅位"),
    ("GET", "/api/shuttle/vehicles/{vehicle_id}/boarded", ep_boarded, "查看指定车已上车名单"),
    ("GET", "/api/shuttle/vehicles/{vehicle_id}/confirmable", ep_confirmable, "查看指定车可确认组合"),
    ("POST", "/api/shuttle/vehicles/{vehicle_id}/confirm", ep_confirm, "在指定车上确认一人一位"),
    ("POST", "/api/shuttle/vehicles/{vehicle_id}/arrive", ep_arrive, "标记指定车访客到站"),
    ("POST", "/api/shuttle/vehicles/{vehicle_id}/reset", ep_reset_vehicle, "重置指定车"),
]

for _method, _path, _endpoint, _summary in _CANONICAL:
    router.add_api_route(
        _path,
        _endpoint,
        methods=[_method],
        summary=_summary,
        tags=["shuttle"],
    )


# ---------------------------------------------------------------------------
# Compatibility aliases (hidden from OpenAPI to keep /docs readable)
# ---------------------------------------------------------------------------

def _add_alias(method: str, path: str, endpoint: Any) -> None:
    router.add_api_route(
        path,
        endpoint,
        methods=[method],
        include_in_schema=False,
        tags=["shuttle-alias"],
    )


# Action-word aliases on the canonical singleton resource.
for method, path, endpoint in [
    ("POST", "/api/shuttle/board", ep_confirm),
    ("POST", "/api/shuttle/boarding", ep_confirm),
    ("POST", "/api/shuttle/boardings", ep_confirm),
    ("POST", "/api/shuttle/confirmations", ep_confirm),
    ("POST", "/api/shuttle/boarding/confirm", ep_confirm),
    ("GET", "/api/shuttle/boardings", ep_boarded),
    ("GET", "/api/shuttle/passengers", ep_boarded),
    ("GET", "/api/shuttle/combinations", ep_confirmable),
    ("GET", "/api/shuttle/confirmable-combinations", ep_confirmable),
    ("GET", "/api/shuttle/available", ep_confirmable),
    ("GET", "/api/shuttle/available-combinations", ep_confirmable),
    ("GET", "/api/shuttle/driver", ep_state),
    ("POST", "/api/shuttle/visitors", ep_roster_add),
    ("POST", "/api/shuttle/arrivals", ep_arrive),
]:
    _add_alias(method, path, endpoint)

# Bare top-level convenience paths for the current bus.
for method, path, endpoint in [
    ("GET", "/api/roster", ep_roster_get),
    ("POST", "/api/roster", ep_roster_add),
    ("PUT", "/api/roster", ep_roster_replace),
    ("GET", "/api/boarded", ep_boarded),
    ("GET", "/api/passengers", ep_boarded),
    ("GET", "/api/confirmable", ep_confirmable),
    ("GET", "/api/combinations", ep_confirmable),
    ("GET", "/api/spaces", ep_spaces),
    ("POST", "/api/confirm", ep_confirm),
    ("POST", "/api/board", ep_confirm),
    ("POST", "/api/boardings", ep_confirm),
    ("POST", "/api/arrive", ep_arrive),
    ("POST", "/api/reset", ep_reset_all),
    ("GET", "/api/driver", ep_state),
    ("GET", "/api/driver/shuttle", ep_state),
    ("GET", "/api/driver/state", ep_state),
    ("GET", "/api/driver/boarded", ep_boarded),
    ("GET", "/api/driver/passengers", ep_boarded),
    ("GET", "/api/driver/confirmable", ep_confirmable),
    ("GET", "/api/shuttle/driver/boarded", ep_boarded),
    ("GET", "/api/shuttle/driver/confirmable", ep_confirmable),
]:
    _add_alias(method, path, endpoint)

# Session-centric boarding alias.
_add_alias("POST", "/api/sessions/{session_id}/board", ep_session_board)

# Alternative resource nouns, both singleton-style and id-scoped.
_COLLECTION_NOUNS = ("/api/vehicles", "/api/buses", "/api/shuttles")
_SINGLETON_NOUNS = ("/api/bus", "/api/vehicle")

_SUB_GET = {
    "roster": ep_roster_get,
    "visitors": ep_roster_get,
    "spaces": ep_spaces,
    "seats": ep_spaces,
    "boarded": ep_boarded,
    "boardings": ep_boarded,
    "passengers": ep_boarded,
    "confirmable": ep_confirmable,
    "combinations": ep_confirmable,
}
_SUB_POST = {
    "roster": ep_roster_add,
    "visitors": ep_roster_add,
    "visitor": ep_roster_add,
    "confirm": ep_confirm,
    "board": ep_confirm,
    "boarding": ep_confirm,
    "boardings": ep_confirm,
    "confirmations": ep_confirm,
    "arrive": ep_arrive,
    "arrivals": ep_arrive,
}
_SUB_PUT = {"roster": ep_roster_replace}

# Short id-scoped aliases: /api/shuttle/{vehicle_id}/confirm etc.  These are
# registered after the static singleton routes so literal segments win.
for segment, endpoint in _SUB_GET.items():
    _add_alias("GET", f"/api/shuttle/{{vehicle_id}}/{segment}", endpoint)
for segment, endpoint in _SUB_POST.items():
    _add_alias("POST", f"/api/shuttle/{{vehicle_id}}/{segment}", endpoint)
for segment, endpoint in _SUB_PUT.items():
    _add_alias("PUT", f"/api/shuttle/{{vehicle_id}}/{segment}", endpoint)
_add_alias("GET", "/api/shuttle/{vehicle_id}", ep_state)
_add_alias("POST", "/api/shuttle/{vehicle_id}", ep_register)
_add_alias("PUT", "/api/shuttle/{vehicle_id}", ep_register)
_add_alias("DELETE", "/api/shuttle/{vehicle_id}", ep_reset_vehicle)

for base in _COLLECTION_NOUNS:
    _add_alias("GET", base, ep_list)
    _add_alias("POST", base, ep_register)
    _add_alias("PUT", base, ep_register)
    # Current-bus subresources under the collection noun.
    for segment, endpoint in _SUB_GET.items():
        _add_alias("GET", f"{base}/{segment}", endpoint)
    for segment, endpoint in _SUB_POST.items():
        _add_alias("POST", f"{base}/{segment}", endpoint)
    for segment, endpoint in _SUB_PUT.items():
        _add_alias("PUT", f"{base}/{segment}", endpoint)
    # Id-scoped subresources.
    _add_alias("GET", f"{base}/{{vehicle_id}}", ep_state)
    _add_alias("POST", f"{base}/{{vehicle_id}}", ep_register)
    _add_alias("PUT", f"{base}/{{vehicle_id}}", ep_register)
    _add_alias("DELETE", f"{base}/{{vehicle_id}}", ep_reset_vehicle)
    for segment, endpoint in _SUB_GET.items():
        _add_alias("GET", f"{base}/{{vehicle_id}}/{segment}", endpoint)
    for segment, endpoint in _SUB_POST.items():
        _add_alias("POST", f"{base}/{{vehicle_id}}/{segment}", endpoint)
    for segment, endpoint in _SUB_PUT.items():
        _add_alias("PUT", f"{base}/{{vehicle_id}}/{segment}", endpoint)

for base in _SINGLETON_NOUNS:
    _add_alias("GET", base, ep_state)
    _add_alias("POST", base, ep_register)
    _add_alias("PUT", base, ep_register)
    for segment, endpoint in _SUB_GET.items():
        _add_alias("GET", f"{base}/{segment}", endpoint)
    for segment, endpoint in _SUB_POST.items():
        _add_alias("POST", f"{base}/{segment}", endpoint)
    for segment, endpoint in _SUB_PUT.items():
        _add_alias("PUT", f"{base}/{segment}", endpoint)
