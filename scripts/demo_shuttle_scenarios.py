"""Verify and print the two required shuttle-boarding scenarios.

Scenario 1: a spec-matching confirmation that would steal the only space of a
later (not-yet-arrived) visitor is rejected by the look-ahead guarantee.

Scenario 2: two concurrent confirmations, each feasible on its own with
different spaces, cannot both be accepted; the server serializes them against
the latest roster, so exactly one wins and existing fixed boardings survive.

Runs in-process with FastAPI TestClient by default::

    python scripts/demo_shuttle_scenarios.py

Against a live server (for example ``docker compose up --build``)::

    python scripts/demo_shuttle_scenarios.py --base-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

STOPS = ["east-gate", "central", "south-station"]
BOARDING_POINT = "shuttle-point"


# ---------------------------------------------------------------------------
# Backends: in-process TestClient or remote HTTP
# ---------------------------------------------------------------------------


class TestClientBackend:
    def __init__(self) -> None:
        from fastapi.testclient import TestClient

        from app.main import app
        from app.shuttle_service import STORE

        STORE.reset()
        self.client = TestClient(app)

    def request(self, method: str, path: str, payload: dict | None = None):
        response = self.client.request(method, path, json=payload)
        try:
            body = response.json()
        except Exception:
            body = {"raw": response.text}
        return response.status_code, body

    def concurrent_pair(self, paths_payloads):
        from fastapi.testclient import TestClient

        from app.main import app

        barrier = threading.Barrier(len(paths_payloads))

        def run(item):
            method, path, payload = item
            client = TestClient(app)
            barrier.wait(timeout=10)
            response = client.request(method, path, json=payload)
            return response.status_code, response.json()

        with ThreadPoolExecutor(max_workers=len(paths_payloads)) as pool:
            return list(pool.map(run, paths_payloads))


class HttpBackend:
    """Stdlib-only HTTP backend so --base-url needs no extra dependencies."""

    def __init__(self, base_url: str) -> None:
        import urllib.error
        import urllib.request

        self._urllib_request = urllib.request
        self._urllib_error = urllib.error
        self.base_url = base_url.rstrip("/")
        self.request("POST", "/api/shuttle/reset")

    def request(self, method: str, path: str, payload: dict | None = None):
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = self._urllib_request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with self._urllib_request.urlopen(request, timeout=20) as response:
                status = response.status
                raw = response.read().decode("utf-8")
        except self._urllib_error.HTTPError as error:
            status = error.code
            raw = error.read().decode("utf-8")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"raw": raw}
        return status, body

    def concurrent_pair(self, paths_payloads):
        barrier = threading.Barrier(len(paths_payloads))

        def run(item):
            method, path, payload = item
            barrier.wait(timeout=10)
            return self.request(method, path, payload)

        with ThreadPoolExecutor(max_workers=len(paths_payloads)) as pool:
            return list(pool.map(run, paths_payloads))


def guidance_arrive(backend, label: str) -> str:
    """Plan a 1-minute route to the shuttle point and confirm it as arrived."""

    payload = {
        "points": ["gate", BOARDING_POINT],
        "start_point": "gate",
        "destination_point": BOARDING_POINT,
        "available_minutes": 10,
        "segments": [
            {
                "segment_id": f"walk-{label}",
                "from_point": "gate",
                "to_point": BOARDING_POINT,
                "minutes": 1,
                "direction": "one_way",
            }
        ],
    }
    code, body = backend.request("POST", "/api/guidance/plan", payload)
    assert code == 200 and body.get("session_id"), (code, body)
    session_id = body["session_id"]
    code, body = backend.request(
        "POST", f"/api/sessions/{session_id}/confirm", {}
    )
    assert code == 200 and body["status"] == "arrived", (code, body)
    return session_id


def post_roster(backend, vehicle_id: str, visitors: list[dict[str, Any]]) -> None:
    code, body = backend.request(
        "POST", f"/api/shuttle/vehicles/{vehicle_id}/roster", {"visitors": visitors}
    )
    assert code == 200, (code, body)


def print_header(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def code_of(body: dict[str, Any]) -> str:
    detail = body.get("detail")
    if isinstance(detail, dict):
        return detail.get("code", "?")
    return "OK"


# ---------------------------------------------------------------------------
# Scenario 1
# ---------------------------------------------------------------------------


def scenario_one(backend) -> None:
    print_header("场景一：规格匹配，却会占掉后来者唯一车位 -> 必须拒绝")
    vehicle_id = "later-bus"
    registration = {
        "vehicle_id": vehicle_id,
        "boarding_point": BOARDING_POINT,
        "stops": STOPS,
        "columns": [
            {
                "column_id": "inner-to-door-1",
                "spaces": [
                    {"space_id": "U", "specs": ["alpha", "gamma"]},
                    {"space_id": "W", "specs": ["alpha", "beta"]},
                ],
            },
            {
                "column_id": "inner-to-door-2",
                "spaces": [{"space_id": "V", "specs": ["alpha"]}],
            },
        ],
    }
    code, body = backend.request("POST", "/api/shuttle/vehicles", registration)
    assert code == 200, (code, body)
    print("已登记车辆 later-bus：U 位兼容 alpha/gamma，V 位只兼容 alpha。")

    p_session = guidance_arrive(backend, "p")
    post_roster(
        backend,
        vehicle_id,
        [
            {"session_id": p_session, "wheelchair_spec": "alpha",
             "destination_stop": "central"},
            # 暂未到站；gamma 规格在全车只匹配 U 位。
            {"session_id": "late-gamma", "wheelchair_spec": "gamma",
             "destination_stop": "south-station"},
        ],
    )
    print("名单：已到站 alpha 访客 P；未到站 gamma 访客 L（全车只有 U 位可固定）。")

    code, body = backend.request(
        "GET", f"/api/shuttle/vehicles/{vehicle_id}/confirmable"
    )
    pairs = [(c["session_id"][:8], c["space_id"]) for c in body["combinations"]]
    print("当前可确认组合：", pairs)
    assert all(space != "U" for _, space in pairs), "抢占唯一车位的组合不应出现"

    print("\n-> 尝试把 P 确认到规格匹配的 U 位 …")
    code, body = backend.request(
        "POST",
        f"/api/shuttle/vehicles/{vehicle_id}/confirm",
        {"session_id": p_session, "space_id": "U"},
    )
    print(f"   HTTP {code} / {code_of(body)}")
    print(f"   {body.get('detail', {}).get('message', '')}")
    assert code == 409 and code_of(body) == "CONFIRMATION_LEAVES_ROSTER_UNSEATABLE"
    blocker = body["detail"]["blockers"][-1]
    print(f"   受阻访客 {blocker['session_id']}（尚未到站={not blocker['arrived']}），"
          f"仅有的规格匹配车位={blocker['spec_compatible_space_ids']}")

    code, before = backend.request("GET", f"/api/shuttle/vehicles/{vehicle_id}")
    print("\n-> 改把 P 确认到安全的 V 位 …")
    code, body = backend.request(
        "POST",
        f"/api/shuttle/vehicles/{vehicle_id}/confirm",
        {"session_id": p_session, "space_id": "V"},
    )
    assert code == 200, (code, body)
    print(f"   已确认：{body['session_id'][:8]} -> {body['space_id']}，revision={body['revision']}")

    print("-> L 未到站时尝试登车 …")
    code, body = backend.request(
        "POST",
        f"/api/shuttle/vehicles/{vehicle_id}/confirm",
        {"session_id": "late-gamma", "space_id": "U"},
    )
    print(f"   HTTP {code} / {code_of(body)}（到站门槛生效）")
    assert code == 409 and code_of(body) == "VISITOR_NOT_ARRIVED"

    backend.request(
        "POST", f"/api/shuttle/vehicles/{vehicle_id}/arrive",
        {"session_id": "late-gamma"},
    )
    code, body = backend.request(
        "POST",
        f"/api/shuttle/vehicles/{vehicle_id}/confirm",
        {"session_id": "late-gamma", "space_id": "U"},
    )
    assert code == 200, (code, body)
    print(f"-> 手工标记到站后，L 确认到唯一 U 位：HTTP {code}")

    code, state = backend.request("GET", f"/api/shuttle/vehicles/{vehicle_id}/boarded")
    print("最终已上车名单：",
          [(b["session_id"][:8], b["space_id"]) for b in state["boarded"]])
    after_rev = state["revision"]
    assert before["revision"] < after_rev
    print("场景一通过：危险确认被拒且不留痕，安全确认与后续登车均成功。")


# ---------------------------------------------------------------------------
# Scenario 2
# ---------------------------------------------------------------------------


def scenario_two(backend) -> None:
    print_header("场景二：两笔并发确认各自可行、车位不同，却无法同时接受")
    vehicle_id = "race-bus"
    registration = {
        "vehicle_id": vehicle_id,
        "boarding_point": BOARDING_POINT,
        "stops": STOPS,
        "columns": [
            {
                "column_id": "c1",
                "spaces": [
                    {"space_id": "s1", "specs": ["alpha", "gamma"]},
                    {"space_id": "t1", "specs": ["alpha", "beta"]},
                ],
            },
            {
                "column_id": "c2",
                "spaces": [{"space_id": "s2", "specs": ["beta", "gamma"]}],
            },
        ],
    }
    code, _ = backend.request("POST", "/api/shuttle/vehicles", registration)
    assert code == 200

    # A separate earlier confirmation that must survive.
    backend.request(
        "POST",
        "/api/shuttle/vehicles",
        {
            "vehicle_id": "steady-bus",
            "boarding_point": BOARDING_POINT,
            "stops": STOPS,
            "columns": [[{"space_id": "L1", "specs": ["std"]}], [{"space_id": "R1", "specs": ["std"]}]],
        },
    )
    steady = guidance_arrive(backend, "steady")
    post_roster(backend, "steady-bus",
                [{"session_id": steady, "wheelchair_spec": "std",
                  "destination_stop": "east-gate"}])
    code, body = backend.request(
        "POST", "/api/shuttle/vehicles/steady-bus/confirm",
        {"session_id": steady, "space_id": "L1"},
    )
    assert code == 200, (code, body)

    a = guidance_arrive(backend, "a")
    b = guidance_arrive(backend, "b")
    c = guidance_arrive(backend, "c")
    post_roster(
        backend,
        vehicle_id,
        [
            {"session_id": a, "wheelchair_spec": "alpha", "destination_stop": "central"},
            {"session_id": b, "wheelchair_spec": "beta", "destination_stop": "east-gate"},
            {"session_id": c, "wheelchair_spec": "gamma", "destination_stop": "south-station"},
        ],
    )

    code, body = backend.request(
        "GET", f"/api/shuttle/vehicles/{vehicle_id}/confirmable"
    )
    pairs = {(x["session_id"], x["space_id"]) for x in body["combinations"]}
    assert (a, "s1") in pairs and (b, "s2") in pairs
    print("并发前，两笔确认都在“可确认组合”中：A(alpha)->s1，B(beta)->s2。")
    print("（各自的完整性补位分别是 C->s2/B->t1 与 C->s1/A->t1；")
    print(" 但 A=s1 且 B=s2 后，C(gamma) 只剩不兼容的 t1，故二者不能同时成立。）")

    path = f"/api/shuttle/vehicles/{vehicle_id}/confirm"
    results = backend.concurrent_pair([
        ("POST", path, {"session_id": a, "space_id": "s1"}),
        ("POST", path, {"session_id": b, "space_id": "s2"}),
    ])

    summaries = []
    for label, (status, payload) in zip(("A->s1", "B->s2"), results):
        if status == 200:
            outcome = f"确认成功 revision={payload['revision']}"
        else:
            outcome = f"拒绝 {code_of(payload)}（最新 revision={payload['detail'].get('current_revision')}）"
        summaries.append((label, status, outcome))
        print(f"  {label}: HTTP {status} — {outcome}")

    statuses = sorted(status for _, status, _ in summaries)
    assert statuses == [200, 409], results

    code, state = backend.request("GET", f"/api/shuttle/vehicles/{vehicle_id}")
    print("并发后已上车名单：",
          [(x["session_id"][:8], x["space_id"]) for x in state["boarded"]])
    assert state["boarded_count"] == 1

    code, steady_state = backend.request("GET", "/api/shuttle/vehicles/steady-bus")
    steady_boarded = [(x["session_id"][:8], x["space_id"]) for x in steady_state["boarded"]]
    print("此前已确认的 steady-bus 安排保持不变：", steady_boarded)
    assert len(steady_state["boarded"]) == 1
    assert steady_state["boarded"][0]["space_id"] == "L1"
    print("场景二通过：恰好一笔成功，失败方按最新名单被拒，已有固定安排完整保留。")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None,
                        help="例如 http://127.0.0.1:8000；不填则使用进程内 TestClient")
    args = parser.parse_args()

    if args.base_url:
        backend = HttpBackend(args.base_url)
        print(f"对在线服务执行验证：{args.base_url}")
    else:
        backend = TestClientBackend()
        print("使用进程内 FastAPI TestClient 执行验证")

    scenario_one(backend)
    scenario_two(backend)
    print("\n全部演示场景通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
