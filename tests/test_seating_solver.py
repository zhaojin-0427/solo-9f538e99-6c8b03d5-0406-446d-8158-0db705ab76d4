"""Cross-check the backtracking seating solver against exhaustive enumeration."""

from __future__ import annotations

import itertools
import random
import unittest

from app.shuttle_service import Column, Person, Space, Vehicle, solve_seating


def build_random_vehicle(rng: random.Random) -> Vehicle:
    columns = []
    space_by_id = {}
    serial = 0
    for c in range(2):
        size = rng.randint(0, 4)
        spaces = []
        for j in range(size):
            if rng.random() < 0.15:
                specs: list[str] = []
            else:
                specs = rng.sample(["a", "b", "g"], rng.randint(1, 2))
            space = Space(
                f"S{serial}", c, j, specs, {s.casefold() for s in specs}, f"C{c}"
            )
            serial += 1
            spaces.append(space)
            space_by_id[space.space_id] = space
        columns.append(Column(f"C{c}", c, spaces))
    return Vehicle(
        vehicle_id="v",
        boarding_point="p",
        stops=["0", "1", "2"],
        stop_index={"0": 0, "1": 1, "2": 2},
        stop_aliases={},
        columns=columns,
        space_by_id=space_by_id,
    )


def add_random_persons(vehicle: Vehicle, rng: random.Random, count: int) -> None:
    for i in range(count):
        spec = rng.choice(["a", "b", "g"])
        rank = rng.randint(0, 2)
        person = Person(
            key=f"k{i}",
            session_id=f"s{i}",
            visitor_id=None,
            name=None,
            spec=spec,
            spec_key=spec,
            destination_stop=str(rank),
            stop_rank=rank,
        )
        vehicle.persons[person.key] = person
        vehicle.person_order.append(person.key)


def brute_force_feasible(vehicle: Vehicle, fixed: dict[str, str]) -> bool:
    keys = list(vehicle.persons)
    all_spaces = vehicle.all_spaces
    location = {
        sp.space_id: (sp.column_index, sp.index_from_inner) for sp in all_spaces
    }
    used_spaces = set(fixed.values())
    for key, space_id in fixed.items():
        if not vehicle.space_by_id[space_id].accepts(vehicle.persons[key].spec_key):
            return False

    free_keys = [key for key in keys if key not in fixed]
    free_spaces = [sp.space_id for sp in all_spaces if sp.space_id not in used_spaces]
    if len(free_keys) > len(free_spaces):
        return False

    for permutation in itertools.permutations(free_spaces, len(free_keys)):
        assignment = dict(fixed)
        assignment.update(zip(free_keys, permutation))
        legal = True
        for c in range(2):
            members = sorted(
                (location[sid][1], key)
                for key, sid in assignment.items()
                if location[sid][0] == c
            )
            positions = [position for position, _ in members]
            if vehicle.inside_out and positions != list(range(len(positions))):
                legal = False
                break
            previous_rank = None
            for _position, key in members:
                sid = assignment[key]
                person = vehicle.persons[key]
                if not vehicle.space_by_id[sid].accepts(person.spec_key):
                    legal = False
                    break
                if previous_rank is not None and person.stop_rank > previous_rank:
                    legal = False
                    break
                previous_rank = person.stop_rank
            if not legal:
                break
        if legal:
            return True
    return False


class SolverOracleTests(unittest.TestCase):
    def test_solver_matches_exhaustive_oracle_on_random_cases(self) -> None:
        rng = random.Random(20261126)
        for trial in range(500):
            vehicle = build_random_vehicle(rng)
            count = rng.randint(0, min(7, len(vehicle.all_spaces)))
            add_random_persons(vehicle, rng, count)

            fixed: dict[str, str] = {}
            if trial % 2 == 1 and count:
                # Build a prefix-shaped fixed state (reachable via confirm API).
                shuffled = list(vehicle.persons)
                rng.shuffle(shuffled)
                cursor = 0
                for c in range(2):
                    fixed_count = rng.randint(
                        0, min(len(vehicle.columns[c].spaces), count - cursor)
                    )
                    for j in range(fixed_count):
                        if cursor >= count:
                            break
                        fixed[shuffled[cursor]] = vehicle.columns[c].spaces[j].space_id
                        cursor += 1

            assignment, _problem = solve_seating(vehicle, fixed)
            expected = brute_force_feasible(vehicle, fixed)
            self.assertEqual(
                assignment is not None,
                expected,
                msg=f"trial {trial}: solver={assignment is not None}, oracle={expected}",
            )
            if assignment is not None:
                self.assertEqual(set(assignment), set(vehicle.persons))
                for key, sid in assignment.items():
                    person = vehicle.persons[key]
                    self.assertTrue(vehicle.space_by_id[sid].accepts(person.spec_key))


if __name__ == "__main__":
    unittest.main()
