from __future__ import annotations

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from app.main import app
from app.service import SESSIONS
from app.shuttle_service import STORE

client = TestClient(app)

STOPS = ["east-gate", "central", "south-station"]


def guidance_session(destination: str = "shuttle-point") -> str:
    """Create a 1-minute guidance route and walk it to the shuttle point."""

    payload = {
        "points": ["gate", destination],
        "start_point": "gate",
        "destination_point": destination,
        "available_minutes": 10,
        "segments": [
            {
                "segment_id": "only",
                "from_point": "gate",
                "to_point": destination,
                "minutes": 1,
                "direction": "one_way",
            }
        ],
    }
    plan = client.post("/api/guidance/plan", json=payload)
    assert plan.status_code == 200, plan.text
    session_id = plan.json()["session_id"]
    done = client.post(f"/api/sessions/{session_id}/confirm", json={})
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "arrived"
    return session_id


def bus_payload(**overrides) -> dict:
    payload = {
        "vehicle_id": "bus-1",
        "boarding_point": "shuttle-point",
        "stops": STOPS,
        "columns": [
            {
                "column_id": "left",
                "spaces": [
                    {"space_id": "L1", "specs": ["std"]},
                    {"space_id": "L2", "specs": ["std"]},
                    {"space_id": "L3", "specs": ["std"]},
                ],
            },
            {
                "column_id": "right",
                "spaces": [
                    {"space_id": "R1", "specs": ["std"]},
                    {"space_id": "R2", "specs": ["std"]},
                ],
            },
        ],
    }
    payload.update(overrides)
    return payload


def register_bus(payload: dict | None = None) -> dict:
    response = client.post("/api/shuttle/vehicles", json=payload or bus_payload())
    assert response.status_code == 200, response.text
    return response.json()


def add_visitors(vehicle_id: str, visitors: list[dict]) -> None:
    response = client.post(
        f"/api/shuttle/vehicles/{vehicle_id}/roster", json={"visitors": visitors}
    )
    assert response.status_code == 200, response.text


class ShuttleRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        STORE.reset()
        SESSIONS.clear()

    def test_register_and_read_state(self) -> None:
        body = register_bus()
        self.assertTrue(body["registered"])
        self.assertEqual(body["boarding_point"], "shuttle-point")
        self.assertEqual(body["stops"], STOPS)
        self.assertEqual(len(body["columns"]), 2)
        self.assertEqual(body["columns"][0]["spaces"][0]["space_id"], "L1")
        self.assertEqual(body["roster_limit"], 10)

        response = client.get("/api/shuttle/vehicles/bus-1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["vehicle_id"], "bus-1")

    def test_singleton_route_and_driver_alias(self) -> None:
        response = client.post("/api/shuttle", json=bus_payload(vehicle_id=None))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["vehicle_id"], "default")
        self.assertEqual(client.get("/api/shuttle").status_code, 200)
        self.assertEqual(client.get("/api/driver").status_code, 200)
        self.assertEqual(client.get("/api/vehicles/default").status_code, 200)

    def test_three_columns_are_rejected(self) -> None:
        payload = bus_payload(
            columns=[
                [{"space_id": "a", "specs": ["std"]}],
                [{"space_id": "b", "specs": ["std"]}],
                [{"space_id": "c", "specs": ["std"]}],
            ]
        )
        response = client.post("/api/shuttle/vehicles", json=payload)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"]["code"], "COLUMNS_MUST_BE_TWO")

    def test_more_than_five_spaces_per_column_rejected(self) -> None:
        payload = bus_payload(
            columns=[
                [{"space_id": f"L{i}", "specs": ["std"]} for i in range(6)],
                [{"space_id": "R1", "specs": ["std"]}],
            ]
        )
        response = client.post("/api/shuttle/vehicles", json=payload)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"]["code"], "TOO_MANY_SPACES")

    def test_missing_boarding_point_rejected(self) -> None:
        payload = {"stops": STOPS, "columns": [[{"specs": ["std"]}], [{"specs": ["std"]}]]}
        response = client.post("/api/shuttle", json=payload)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"]["code"], "BOARDING_POINT_REQUIRED")

    def test_string_spec_columns_are_accepted(self) -> None:
        response = client.post(
            "/api/shuttle",
            json={
                "boarding_point": "shuttle-point",
                "stops": STOPS,
                "columns": [["std", "wide"], ["std"]],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        state = response.json()
        self.assertEqual(state["columns"][0]["spaces"][0]["space_id"], "A1")
        self.assertEqual(state["columns"][0]["spaces"][1]["supported_specs"], ["wide"])


class RosterTests(unittest.TestCase):
    def setUp(self) -> None:
        STORE.reset()
        SESSIONS.clear()
        register_bus()

    def test_roster_limit_is_ten_and_batch_is_transactional(self) -> None:
        visitors = [
            {"session_id": f"s-{i}", "wheelchair_spec": "std", "destination_stop": STOPS[i % 3]}
            for i in range(10)
        ]
        response = client.post(
            "/api/shuttle/vehicles/bus-1/roster", json={"visitors": visitors}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["roster_count"], 10)

        extra = {"session_id": "s-11", "wheelchair_spec": "std", "destination_stop": STOPS[0]}
        response = client.post("/api/shuttle/vehicles/bus-1/roster", json=extra)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"]["code"], "ROSTER_LIMIT_EXCEEDED")

        roster = client.get("/api/shuttle/vehicles/bus-1/roster").json()
        self.assertEqual(roster["roster_count"], 10)

    def test_unknown_alighting_stop_rejected(self) -> None:
        response = client.post(
            "/api/shuttle/vehicles/bus-1/roster",
            json={
                "session_id": "s-x",
                "wheelchair_spec": "std",
                "destination_stop": "moon",
            },
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"]["code"], "UNKNOWN_ALIGHTING_STOP")
        self.assertIn("east-gate", response.json()["detail"]["valid_stops"])

    def test_unknown_vehicle_returns_404(self) -> None:
        response = client.get("/api/shuttle/vehicles/nope/confirmable")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"]["code"], "VEHICLE_NOT_REGISTERED")


class BoardingRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        STORE.reset()
        SESSIONS.clear()
        register_bus(
            bus_payload(
                columns=[
                    {"column_id": "left", "spaces": [
                        {"space_id": "L1", "specs": ["std"]},
                        {"space_id": "L2", "specs": ["std"]},
                    ]},
                    {"column_id": "right", "spaces": [
                        {"space_id": "R1", "specs": ["std", "wide"]},
                    ]},
                ]
            )
        )

    def _arrived_visitor(self, spec: str = "std", stop: str = STOPS[2]) -> str:
        sid = guidance_session()
        add_visitors("bus-1", [{"session_id": sid, "wheelchair_spec": spec, "destination_stop": stop}])
        return sid

    def test_visitor_must_have_arrived_at_boarding_point(self) -> None:
        add_visitors(
            "bus-1",
            [{"session_id": "not-guided", "wheelchair_spec": "std", "destination_stop": STOPS[0]}],
        )
        response = client.post(
            "/api/shuttle/vehicles/bus-1/confirm",
            json={"session_id": "not-guided", "space_id": "L1"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "VISITOR_NOT_ARRIVED")
        self.assertEqual(response.json()["detail"]["boarding_point"], "shuttle-point")

        # Manual arrival mark works for walk-in / restarted sessions.
        marked = client.post(
            "/api/shuttle/vehicles/bus-1/arrive", json={"session_id": "not-guided"}
        )
        self.assertEqual(marked.status_code, 200, marked.text)
        confirmed = client.post(
            "/api/shuttle/vehicles/bus-1/confirm",
            json={"session_id": "not-guided", "space_id": "L1"},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)

    def test_spec_mismatch_is_rejected(self) -> None:
        sid = self._arrived_visitor(spec="wide")
        response = client.post(
            "/api/shuttle/vehicles/bus-1/confirm",
            json={"session_id": sid, "space_id": "L1"},  # std only
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "WHEELCHAIR_SPEC_MISMATCH")

    def test_non_innermost_empty_space_is_rejected(self) -> None:
        sid = self._arrived_visitor(spec="std")
        # L2 matches std but L1 (the innermost empty slot) must be used first.
        response = client.post(
            "/api/shuttle/vehicles/bus-1/confirm",
            json={"session_id": sid, "space_id": "L2"},
        )
        self.assertEqual(response.status_code, 409)
        detail = response.json()["detail"]
        self.assertEqual(detail["code"], "NOT_INNERMOST_EMPTY_SPACE")
        self.assertEqual(detail["innermost_empty_space_id"], "L1")

    def test_door_side_passenger_must_alight_no_later(self) -> None:
        inner = self._arrived_visitor(stop=STOPS[0])  # early stop
        outer = self._arrived_visitor(stop=STOPS[2])  # late stop
        first = client.post(
            "/api/shuttle/vehicles/bus-1/confirm",
            json={"session_id": inner, "space_id": "L1"},
        )
        self.assertEqual(first.status_code, 200, first.text)

        conflict = client.post(
            "/api/shuttle/vehicles/bus-1/confirm",
            json={"session_id": outer, "space_id": "L2"},
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["detail"]["code"], "ALIGHTING_ORDER_CONFLICT")

        # Same-stop alighting next to the inner passenger is allowed.
        same_stop = self._arrived_visitor(stop=STOPS[0])
        ok = client.post(
            "/api/shuttle/vehicles/bus-1/confirm",
            json={"session_id": same_stop, "space_id": "L2"},
        )
        self.assertEqual(ok.status_code, 200, ok.text)

    def test_duplicate_boarding_and_unknown_references(self) -> None:
        sid = self._arrived_visitor()
        ok = client.post(
            "/api/shuttle/vehicles/bus-1/confirm",
            json={"session_id": sid, "space_id": "L1"},
        )
        self.assertEqual(ok.status_code, 200)

        twice = client.post(
            "/api/shuttle/vehicles/bus-1/confirm",
            json={"session_id": sid, "space_id": "L2"},
        )
        self.assertEqual(twice.status_code, 409)
        self.assertEqual(twice.json()["detail"]["code"], "VISITOR_ALREADY_BOARDED")

        unknown_person = client.post(
            "/api/shuttle/vehicles/bus-1/confirm",
            json={"session_id": "ghost", "space_id": "L1"},
        )
        self.assertEqual(unknown_person.status_code, 404)
        self.assertEqual(unknown_person.json()["detail"]["code"], "VISITOR_NOT_ON_ROSTER")

        unknown_space = client.post(
            "/api/shuttle/vehicles/bus-1/confirm",
            json={"session_id": self._arrived_visitor(), "space_id": "X9"},
        )
        self.assertEqual(unknown_space.status_code, 404)
        self.assertEqual(unknown_space.json()["detail"]["code"], "SPACE_NOT_FOUND")

    def test_stale_revision_is_rejected_with_latest_revision(self) -> None:
        sid = self._arrived_visitor()
        state = client.get("/api/shuttle/vehicles/bus-1").json()
        stale = state["revision"] - 1
        response = client.post(
            "/api/shuttle/vehicles/bus-1/confirm",
            json={"session_id": sid, "space_id": "L1", "expected_revision": stale},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "ROSTER_REVISION_CONFLICT")
        self.assertEqual(
            response.json()["detail"]["current_revision"], state["revision"]
        )


class LookAheadScenarioTests(unittest.TestCase):
    """The spec-matching confirmation that steals a later visitor's only slot."""

    VEHICLE = "later-bus"

    def setUp(self) -> None:
        STORE.reset()
        SESSIONS.clear()
        register_bus(
            bus_payload(
                vehicle_id=self.VEHICLE,
                columns=[
                    {"column_id": "c1", "spaces": [
                        {"space_id": "U", "specs": ["alpha", "gamma"]},
                        {"space_id": "W", "specs": ["alpha", "beta"]},
                    ]},
                    {"column_id": "c2", "spaces": [
                        {"space_id": "V", "specs": ["alpha"]},
                    ]},
                ],
            )
        )
        self.p_session = guidance_session()  # arrived alpha visitor
        add_visitors(
            self.VEHICLE,
            [
                {"session_id": self.p_session, "wheelchair_spec": "alpha",
                 "destination_stop": STOPS[1]},
                # Not arrived yet, and gamma only fits U on the whole bus.
                {"session_id": "late-gamma", "wheelchair_spec": "gamma",
                 "destination_stop": STOPS[2]},
            ],
        )

    def test_stealing_unique_space_is_not_confirmable_and_rejected(self) -> None:
        combos = client.get(f"/api/shuttle/vehicles/{self.VEHICLE}/confirmable").json()
        pairs = {(c["session_id"], c["space_id"]) for c in combos["combinations"]}
        # The bad pair must not be advertised; the safe alternative must be.
        self.assertNotIn((self.p_session, "U"), pairs)
        self.assertIn((self.p_session, "V"), pairs)

        state_before = client.get(f"/api/shuttle/vehicles/{self.VEHICLE}").json()
        bad = client.post(
            f"/api/shuttle/vehicles/{self.VEHICLE}/confirm",
            json={"session_id": self.p_session, "space_id": "U"},
        )
        self.assertEqual(bad.status_code, 409)
        detail = bad.json()["detail"]
        self.assertEqual(detail["code"], "CONFIRMATION_LEAVES_ROSTER_UNSEATABLE")
        self.assertTrue(detail["blockers"])
        gamma_blocker = next(
            b for b in detail["blockers"] if b["session_id"] == "late-gamma"
        )
        self.assertEqual(gamma_blocker["spec_compatible_space_ids"], ["U"])
        self.assertFalse(gamma_blocker["arrived"])  # not yet at point, still counted

        # Rejection changes nothing.
        state_after = client.get(f"/api/shuttle/vehicles/{self.VEHICLE}").json()
        self.assertEqual(state_after["revision"], state_before["revision"])
        self.assertEqual(state_after["boarded_count"], 0)

        # Safe confirmation persists and is a fixed arrangement.
        good = client.post(
            f"/api/shuttle/vehicles/{self.VEHICLE}/confirm",
            json={"session_id": self.p_session, "space_id": "V"},
        )
        self.assertEqual(good.status_code, 200, good.text)
        boarded = client.get(f"/api/shuttle/vehicles/{self.VEHICLE}/boarded").json()
        self.assertEqual(boarded["boarded_count"], 1)
        self.assertEqual(boarded["boarded"][0]["space_id"], "V")

        # The later visitor still cannot board before arriving.
        not_arrived = client.post(
            f"/api/shuttle/vehicles/{self.VEHICLE}/confirm",
            json={"session_id": "late-gamma", "space_id": "U"},
        )
        self.assertEqual(not_arrived.status_code, 409)
        self.assertEqual(not_arrived.json()["detail"]["code"], "VISITOR_NOT_ARRIVED")

        client.post(
            f"/api/shuttle/vehicles/{self.VEHICLE}/arrive",
            json={"session_id": "late-gamma"},
        )
        late_ok = client.post(
            f"/api/shuttle/vehicles/{self.VEHICLE}/confirm",
            json={"session_id": "late-gamma", "space_id": "U"},
        )
        self.assertEqual(late_ok.status_code, 200, late_ok.text)
        final_state = client.get(f"/api/shuttle/vehicles/{self.VEHICLE}").json()
        self.assertEqual(final_state["boarded_count"], 2)


class ConcurrencyRaceTests(unittest.TestCase):
    """Two individually feasible confirms on different spaces that conflict."""

    VEHICLE = "race-bus"

    def setUp(self) -> None:
        STORE.reset()
        SESSIONS.clear()
        register_bus(
            bus_payload(
                vehicle_id=self.VEHICLE,
                columns=[
                    {"column_id": "c1", "spaces": [
                        {"space_id": "s1", "specs": ["alpha", "gamma"]},
                        {"space_id": "t1", "specs": ["alpha", "beta"]},
                    ]},
                    {"column_id": "c2", "spaces": [
                        {"space_id": "s2", "specs": ["beta", "gamma"]},
                    ]},
                ],
            )
        )
        self.a = guidance_session()
        self.b = guidance_session()
        self.c = guidance_session()
        add_visitors(
            self.VEHICLE,
            [
                {"session_id": self.a, "wheelchair_spec": "alpha",
                 "destination_stop": STOPS[1]},
                {"session_id": self.b, "wheelchair_spec": "beta",
                 "destination_stop": STOPS[0]},
                {"session_id": self.c, "wheelchair_spec": "gamma",
                 "destination_stop": STOPS[2]},
            ],
        )
        combos = client.get(f"/api/shuttle/vehicles/{self.VEHICLE}/confirmable").json()
        pairs = {(x["session_id"], x["space_id"]) for x in combos["combinations"]}
        # Each of the two racing confirms is feasible against the initial list.
        self.assertIn((self.a, "s1"), pairs)
        self.assertIn((self.b, "s2"), pairs)

    def test_concurrent_confirms_exactly_one_wins_and_prior_state_kept(self) -> None:
        # A pre-existing fixed arrangement that must survive any rejection.
        register_bus(bus_payload(vehicle_id="steady-bus"))
        steady_session = guidance_session()
        add_visitors(
            "steady-bus",
            [{"session_id": steady_session, "wheelchair_spec": "std",
              "destination_stop": STOPS[0]}],
        )
        steady_ok = client.post(
            "/api/shuttle/vehicles/steady-bus/confirm",
            json={"session_id": steady_session, "space_id": "L1"},
        )
        self.assertEqual(steady_ok.status_code, 200, steady_ok.text)

        winners: set[str] = set()
        for iteration in range(6):
            vehicle_id = f"race-{iteration}"
            register_bus(
                bus_payload(
                    vehicle_id=vehicle_id,
                    columns=[
                        {"column_id": "c1", "spaces": [
                            {"space_id": "s1", "specs": ["alpha", "gamma"]},
                            {"space_id": "t1", "specs": ["alpha", "beta"]},
                        ]},
                        {"column_id": "c2", "spaces": [
                            {"space_id": "s2", "specs": ["beta", "gamma"]},
                        ]},
                    ],
                )
            )
            a = guidance_session()
            b = guidance_session()
            c = guidance_session()
            add_visitors(
                vehicle_id,
                [
                    {"session_id": a, "wheelchair_spec": "alpha",
                     "destination_stop": STOPS[1]},
                    {"session_id": b, "wheelchair_spec": "beta",
                     "destination_stop": STOPS[0]},
                    {"session_id": c, "wheelchair_spec": "gamma",
                     "destination_stop": STOPS[2]},
                ],
            )

            barrier = threading.Barrier(2)

            def confirm(session_id: str, space_id: str):
                per_thread_client = TestClient(app)
                barrier.wait(timeout=10)
                response = per_thread_client.post(
                    f"/api/shuttle/vehicles/{vehicle_id}/confirm",
                    json={"session_id": session_id, "space_id": space_id},
                )
                return response.status_code, response.json()

            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [
                    pool.submit(confirm, a, "s1"),
                    pool.submit(confirm, b, "s2"),
                ]
                results = [f.result(timeout=20) for f in futures]

            statuses = sorted(status for status, _ in results)
            self.assertEqual(statuses, [200, 409], results)
            winner = next(body for status, body in results if status == 200)
            rejected = next(body for status, body in results if status == 409)
            self.assertEqual(
                rejected["detail"]["code"],
                "CONFIRMATION_LEAVES_ROSTER_UNSEATABLE",
            )
            winners.add(winner["space_id"])

            state = client.get(f"/api/shuttle/vehicles/{vehicle_id}").json()
            self.assertEqual(state["boarded_count"], 1)
            self.assertEqual(state["boarded"][0]["space_id"], winner["space_id"])
            self.assertEqual(
                state["revision"], rejected["detail"]["current_revision"]
            )

        # Scheduling may pick either winner across runs; both are valid.
        self.assertTrue(winners)
        self.assertTrue(winners.issubset({"s1", "s2"}))

        # The earlier fixed arrangement is untouched.
        steady = client.get("/api/shuttle/vehicles/steady-bus").json()
        self.assertEqual(steady["boarded_count"], 1)
        self.assertEqual(steady["boarded"][0]["space_id"], "L1")
        self.assertEqual(steady["boarded"][0]["session_id"], steady_session)

    def test_sequential_second_confirm_is_rejected_against_latest_list(self) -> None:
        first = client.post(
            f"/api/shuttle/vehicles/{self.VEHICLE}/confirm",
            json={"session_id": self.a, "space_id": "s1"},
        )
        self.assertEqual(first.status_code, 200, first.text)
        second = client.post(
            f"/api/shuttle/vehicles/{self.VEHICLE}/confirm",
            json={"session_id": self.b, "space_id": "s2"},
        )
        self.assertEqual(second.status_code, 409)
        self.assertEqual(
            second.json()["detail"]["code"],
            "CONFIRMATION_LEAVES_ROSTER_UNSEATABLE",
        )
        state = client.get(f"/api/shuttle/vehicles/{self.VEHICLE}").json()
        self.assertEqual(state["boarded_count"], 1)
        self.assertEqual(state["boarded"][0]["session_id"], self.a)

    def test_reverse_ordering_is_also_rejected(self) -> None:
        first = client.post(
            f"/api/shuttle/vehicles/{self.VEHICLE}/confirm",
            json={"session_id": self.b, "space_id": "s2"},
        )
        self.assertEqual(first.status_code, 200, first.text)
        second = client.post(
            f"/api/shuttle/vehicles/{self.VEHICLE}/confirm",
            json={"session_id": self.a, "space_id": "s1"},
        )
        self.assertEqual(second.status_code, 409)
        self.assertEqual(
            second.json()["detail"]["code"],
            "CONFIRMATION_LEAVES_ROSTER_UNSEATABLE",
        )
        state = client.get(f"/api/shuttle/vehicles/{self.VEHICLE}").json()
        self.assertEqual(state["boarded"][0]["session_id"], self.b)


if __name__ == "__main__":
    unittest.main()
