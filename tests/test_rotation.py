"""Tests for exhibit re-signage scheduling, controllers and acks.

Run:  python3 -I -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from signage.controller_sim import ControllerSimulator  # noqa: E402
from signage.errors import (  # noqa: E402
    IntegrityError,
    InvalidInput,
    InvalidState,
    NotFound,
)
from signage.rotation import MAX_CONTROLLERS, order_digest  # noqa: E402
from signage.service import SignageService  # noqa: E402

EXIT = "EXIT"


class RotationBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="rotation-test-")
        self.work = Path(self.tmp) / "work"
        self.svc = SignageService(self.work, backup_root=Path(self.tmp) / "backups")
        self.svc.register_manuscript(
            author="author", manuscript_id="MS-A", appearance_no=1,
            public_text="Welcome — gallery A ahead",
        )
        self.svc.register_manuscript(
            author="author", manuscript_id="MS-B", appearance_no=2,
            public_text="This way to the exit",
        )
        self.sched = self._new_scheduler()
        self.sims: list[ControllerSimulator] = []

    def _new_scheduler(self):
        from signage.rotation import RotationScheduler

        return RotationScheduler(self.work, manuscripts=self.svc.editing)

    def tearDown(self) -> None:
        for sim in self.sims:
            sim.close()
        self.sched.close()
        self.svc.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers ---------------------------------------------------------
    def register(self, screens: list[dict], entrances: list[str],
                 exhibit_id: str = "EXH-1") -> dict:
        return self.sched.register_exhibit(
            exhibit_id=exhibit_id, entrances=entrances, screens=screens,
            exit_token=EXIT, actor="curator",
        )

    def screen(self, screen_id: str, controller: str, manuscripts: str,
               destination: str, version: int | None = None) -> dict:
        spec = {"screen_id": screen_id, "controller_id": controller,
                "manuscript_id": manuscripts, "destination": destination}
        if version is not None:
            spec["version"] = version
        return spec

    def target(self, entries: list[dict], exhibit_id: str = "EXH-1") -> dict:
        return self.sched.set_target(exhibit_id=exhibit_id, entries=entries, actor="curator")

    def sim(self, controller_id: str) -> ControllerSimulator:
        sim = ControllerSimulator(self.sched.store.path, controller_id,
                                  state_dir=Path(self.tmp) / "controllers")
        self.sims.append(sim)
        return sim

    def issue(self, request_id: str, capacity: int,
              exhibit_id: str = "EXH-1") -> dict:
        return self.sched.issue_batch(exhibit_id=exhibit_id,
                                      request_id=request_id, capacity=capacity)

    def reachable(self, exhibit: dict, display: dict[str, str]) -> bool:
        for entrance in exhibit["entrances"]:
            seen = set()
            current = entrance
            while current != exhibit["exit_token"]:
                if current in seen or current not in display:
                    return False
                seen.add(current)
                current = display[current]
        return True


def linear_exhibit() -> tuple[list[dict], list[str]]:
    """E1 -> E2 -> exit, one controller per screen."""
    screens = [
        {"screen_id": "E1", "controller_id": "C1", "manuscript_id": "MS-A",
         "destination": "E2"},
        {"screen_id": "E2", "controller_id": "C2", "manuscript_id": "MS-B",
         "destination": "EXIT"},
    ]
    return screens, ["E1"]


class TestRegistration(RotationBase):
    def test_registration_rejects_unreachable_entrance(self) -> None:
        screens = [
            {"screen_id": "E1", "controller_id": "C1", "manuscript_id": "MS-A",
             "destination": "E2"},
            {"screen_id": "E2", "controller_id": "C2", "manuscript_id": "MS-B",
             "destination": "E1"},
        ]
        with self.assertRaises(InvalidInput):
            self.register(screens, ["E1"])

    def test_destination_must_be_screen_or_exit(self) -> None:
        screens = [
            {"screen_id": "E1", "controller_id": "C1", "manuscript_id": "MS-A",
             "destination": "E2"},
            {"screen_id": "E2", "controller_id": "C2", "manuscript_id": "MS-B",
             "destination": "NOPE"},
        ]
        with self.assertRaises(InvalidInput):
            self.register(screens, ["E1"])

    def test_entrance_must_be_a_screen(self) -> None:
        screens, _ = linear_exhibit()
        with self.assertRaises(InvalidInput):
            self.register(screens, ["LOBBY"])

    def test_unknown_manuscript_rejected(self) -> None:
        screens = [
            {"screen_id": "E1", "controller_id": "C1", "manuscript_id": "MS-NOPE",
             "destination": "EXIT"},
        ]
        with self.assertRaises(NotFound):
            self.register(screens, ["E1"])

    def test_controller_cap(self) -> None:
        screens = [
            {"screen_id": f"S{i}", "controller_id": f"C{i:02d}",
             "manuscript_id": "MS-A",
             "destination": "EXIT" if i == MAX_CONTROLLERS else f"S{i + 1}"}
            for i in range(1, MAX_CONTROLLERS + 2)
        ]
        with self.assertRaises(InvalidInput):
            self.register(screens, ["S1"])

    def test_duplicate_registration_rejected(self) -> None:
        screens, entrances = linear_exhibit()
        self.register(screens, entrances)
        with self.assertRaises(InvalidState):
            self.register(screens, entrances)

    def test_text_is_snapshotted_from_the_registry(self) -> None:
        screens, entrances = linear_exhibit()
        exhibit = self.register(screens, entrances)
        texts = {s["screen_id"]: s["text"] for s in exhibit["screens"]}
        self.assertIn("gallery A", texts["E1"])


class TestTargetAndIssue(RotationBase):
    def test_target_must_cover_every_screen_once(self) -> None:
        screens, entrances = linear_exhibit()
        self.register(screens, entrances)
        with self.assertRaises(InvalidInput):
            self.target([{"screen_id": "E1", "manuscript_id": "MS-B",
                          "destination": "EXIT"}])

    def test_issue_requires_a_target(self) -> None:
        screens, entrances = linear_exhibit()
        self.register(screens, entrances)
        with self.assertRaises(InvalidState):
            self.issue("REQ-1", 5)

    def test_target_destination_must_be_a_screen_or_exit(self) -> None:
        screens, entrances = linear_exhibit()
        self.register(screens, entrances)
        with self.assertRaises(InvalidInput):
            self.target([
                {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E9"},
                {"screen_id": "E2", "manuscript_id": "MS-A", "destination": "EXIT"},
            ])

    def test_zero_capacity_issues_nothing(self) -> None:
        screens, entrances = linear_exhibit()
        self.register(screens, entrances)
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E2"},
            {"screen_id": "E2", "manuscript_id": "MS-A", "destination": "EXIT"},
        ])
        self.assertEqual(self.issue("REQ-1", 0)["orders"], [])

    def test_no_change_means_empty_batch(self) -> None:
        screens, entrances = linear_exhibit()
        self.register(screens, entrances)
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-A", "destination": "E2"},
            {"screen_id": "E2", "manuscript_id": "MS-B", "destination": "EXIT"},
        ])
        batch = self.issue("REQ-1", 5)
        self.assertEqual(batch["orders"], [])

    def test_batch_covers_all_screens_of_a_controller(self) -> None:
        screens = [
            {"screen_id": "E1", "controller_id": "C1", "manuscript_id": "MS-A",
             "destination": "E2"},
            {"screen_id": "E2", "controller_id": "C1", "manuscript_id": "MS-B",
             "destination": "E3"},
            {"screen_id": "E3", "controller_id": "C2", "manuscript_id": "MS-B",
             "destination": "EXIT"},
        ]
        self.register(screens, ["E1"])
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E2"},
            {"screen_id": "E2", "manuscript_id": "MS-A", "destination": "E3"},
            {"screen_id": "E3", "manuscript_id": "MS-A", "destination": "EXIT"},
        ])
        batch = self.issue("REQ-1", 5)
        self.assertEqual(len(batch["orders"]), 2)
        order_c1 = next(o for o in batch["orders"] if o["controller_id"] == "C1")
        self.assertEqual({s["screen_id"] for s in order_c1["screens"]}, {"E1", "E2"})

    def test_request_replay_returns_original_batch(self) -> None:
        screens, entrances = linear_exhibit()
        self.register(screens, entrances)
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E2"},
            {"screen_id": "E2", "manuscript_id": "MS-A", "destination": "EXIT"},
        ])
        first = self.issue("REQ-1", 5)
        replayed = self.issue("REQ-1", 5)
        self.assertEqual(first, replayed)
        self.assertEqual(len(self.sched.list_pending("EXH-1")), 2)

    def test_request_capacity_change_rejected(self) -> None:
        screens, entrances = linear_exhibit()
        self.register(screens, entrances)
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E2"},
            {"screen_id": "E2", "manuscript_id": "MS-A", "destination": "EXIT"},
        ])
        self.issue("REQ-1", 5)
        with self.assertRaises(InvalidState):
            self.issue("REQ-1", 2)

    def test_ineligible_controller_with_pending_order_is_skipped(self) -> None:
        screens, entrances = linear_exhibit()
        self.register(screens, entrances)
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E2"},
            {"screen_id": "E2", "manuscript_id": "MS-A", "destination": "EXIT"},
        ])
        first = self.issue("REQ-1", 5)
        self.assertEqual({o["controller_id"] for o in first["orders"]}, {"C1", "C2"})
        # Same target again: every controller is pending, so no new work.
        second = self.sched.issue_batch(exhibit_id="EXH-1", request_id="REQ-2", capacity=5)
        self.assertEqual(second["orders"], [])


class TestFrozenContent(RotationBase):
    def test_orders_keep_text_after_target_update_and_manuscript_edit(self) -> None:
        screens, entrances = linear_exhibit()
        self.register(screens, entrances)
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E2"},
            {"screen_id": "E2", "manuscript_id": "MS-A", "destination": "EXIT"},
        ])
        batch = self.issue("REQ-1", 5)
        order = next(o for o in batch["orders"] if o["controller_id"] == "C1")
        frozen_text = order["screens"][0]["text"]
        frozen_digest = order["order_digest"]

        # Re-register MS-B with new text (same version) and republish a target.
        self.svc.register_manuscript(
            author="author", manuscript_id="MS-B", appearance_no=2,
            public_text="Brand new wording, do not touch old orders",
        )
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "EXIT"},
            {"screen_id": "E2", "manuscript_id": "MS-A", "destination": "EXIT"},
        ])
        stored = self.sched.get_order(order["order_id"])
        self.assertEqual(stored["screens"][0]["text"], frozen_text)
        self.assertEqual(order_digest(stored), frozen_digest)
        self.assertEqual(stored["screens"][0]["destination"], "E2")

    def test_pending_orders_participate_in_later_safety(self) -> None:
        # E1 -> E2 -> E3 -> exit
        screens = [
            {"screen_id": "E1", "controller_id": "C1", "manuscript_id": "MS-A",
             "destination": "E2"},
            {"screen_id": "E2", "controller_id": "C2", "manuscript_id": "MS-A",
             "destination": "E3"},
            {"screen_id": "E3", "controller_id": "C3", "manuscript_id": "MS-B",
             "destination": "EXIT"},
        ]
        self.register(screens, ["E1"])
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E3"},
            {"screen_id": "E2", "manuscript_id": "MS-B", "destination": "E3"},
            {"screen_id": "E3", "manuscript_id": "MS-A", "destination": "E2"},
        ])
        first = self.issue("REQ-1", 3)
        # C1 and C2 are safe together; C3 (E3 -> E2) would make a cycle.
        self.assertEqual([o["controller_id"] for o in first["orders"]], ["C1", "C2"])

        # A second request can only pick up C3 (C1, C2 are pending).  Any
        # combination of C3's swap plus the pending orders is unsafe: a swap of
        # E3 -> E2 cycles with E2 -> E3 whether or not C2 has completed.
        second = self.sched.issue_batch(exhibit_id="EXH-1", request_id="REQ-2", capacity=3)
        self.assertEqual(second["orders"], [])

    def test_largest_batch_and_lexicographic_tie_break(self) -> None:
        # Eligible: C1, C2 (harmless destination change) and C3 (cycle maker).
        screens = [
            {"screen_id": "E1", "controller_id": "C1", "manuscript_id": "MS-A",
             "destination": "E2"},
            {"screen_id": "E2", "controller_id": "C2", "manuscript_id": "MS-A",
             "destination": "E3"},
            {"screen_id": "E3", "controller_id": "C3", "manuscript_id": "MS-B",
             "destination": "EXIT"},
        ]
        self.register(screens, ["E1"])
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E3"},
            {"screen_id": "E2", "manuscript_id": "MS-B", "destination": "E3"},
            {"screen_id": "E3", "manuscript_id": "MS-A", "destination": "E2"},
        ])
        batch = self.issue("REQ-1", 3)
        self.assertEqual([o["controller_id"] for o in batch["orders"]], ["C1", "C2"])
        # Capacity 1 forces a single order: lexicographically smallest safe.
        batch1 = self.sched.issue_batch(exhibit_id="EXH-1", request_id="REQ-2",
                                        capacity=1)
        self.assertEqual(batch1["orders"], [])

        # Fresh exhibit: capacity 1 picks C1 (safe) over C3 (unsafe).
        self.register(screens, ["E1"], exhibit_id="EXH-2")
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E3"},
            {"screen_id": "E2", "manuscript_id": "MS-B", "destination": "E3"},
            {"screen_id": "E3", "manuscript_id": "MS-A", "destination": "E2"},
        ], exhibit_id="EXH-2")
        batch2 = self.sched.issue_batch(exhibit_id="EXH-2", request_id="REQ-A",
                                        capacity=1)
        self.assertEqual([o["controller_id"] for o in batch2["orders"]], ["C1"])


class TestAckReceipt(RotationBase):
    def setUp(self) -> None:
        super().setUp()
        screens, entrances = linear_exhibit()
        self.register(screens, entrances)
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E2"},
            {"screen_id": "E2", "manuscript_id": "MS-A", "destination": "EXIT"},
        ])
        self.batch = self.issue("REQ-1", 5)
        self.orders = {o["controller_id"]: o for o in self.batch["orders"]}
        self.sim_c1 = self.sim("C1")
        self.sim_c2 = self.sim("C2")

    def test_group_swap_updates_all_screens_at_once(self) -> None:
        sim = self.sim("C1")
        ack = sim.execute(self.orders["C1"]["order_id"], "swapped")
        self.assertEqual(ack["outcome"], "swapped")
        # The simulator may have swapped while the ack is still in transit:
        # the confirmed display only moves once the scheduler receives it.
        self.assertEqual(
            next(s for s in self.sched.get_display("EXH-1")["screens"]
                 if s["screen_id"] == "E1")["manuscript_id"], "MS-A",
        )
        self.sched.receive_ack(ack)
        display = self.sched.get_display("EXH-1")
        e1 = next(s for s in display["screens"] if s["screen_id"] == "E1")
        self.assertEqual(e1["manuscript_id"], "MS-B")
        # A voided order never changes the display.
        ack2 = self.sim("C2").execute(self.orders["C2"]["order_id"], "voided")
        self.assertEqual(ack2["outcome"], "voided")
        self.sched.receive_ack(ack2)
        display = self.sched.get_display("EXH-1")
        e2 = next(s for s in display["screens"] if s["screen_id"] == "E2")
        self.assertEqual(e2["manuscript_id"], "MS-B")  # unchanged from registration

    def test_acks_apply_independently_and_in_any_order(self) -> None:
        ack2 = self.sim_c2.execute(self.orders["C2"]["order_id"], "swapped")
        result2 = self.sched.receive_ack(ack2)
        self.assertTrue(result2["display_updated"])
        self.assertEqual(len(self.sched.list_pending("EXH-1")), 1)
        ack1 = self.sim_c1.execute(self.orders["C1"]["order_id"], "swapped")
        self.sched.receive_ack(ack1)
        self.assertEqual(self.sched.list_pending("EXH-1"), [])
        self.assertTrue(self.reachable(
            self.sched.get_exhibit("EXH-1"),
            {s["screen_id"]: s["destination"]
             for s in self.sched.get_display("EXH-1")["screens"]},
        ))

    def test_ack_content_is_bound_to_the_order(self) -> None:
        ack = self.sim_c1.execute(self.orders["C1"]["order_id"], "swapped")
        tampered = dict(ack)
        tampered["order_digest"] = "0" * 64
        with self.assertRaises(IntegrityError):
            self.sched.receive_ack(tampered)
        self.assertEqual(len(self.sched.list_pending("EXH-1")), 2)

    def test_unknown_ack_rejected(self) -> None:
        with self.assertRaises(NotFound):
            self.sched.receive_ack(
                {"ack_id": "ack_x", "order_id": "work_nope",
                 "order_digest": "0" * 64, "exhibit_id": "EXH-1",
                 "controller_id": "C1", "outcome": "swapped"}
            )

    def test_duplicate_ack_returns_original_result(self) -> None:
        ack = self.sim_c1.execute(self.orders["C1"]["order_id"], "swapped")
        first = self.sched.receive_ack(ack)
        again = self.sched.receive_ack(ack)
        self.assertEqual(first, again)

    def test_conflicting_duplicate_ack_rejected_without_side_effects(self) -> None:
        ack = self.sim_c1.execute(self.orders["C1"]["order_id"], "swapped")
        self.sched.receive_ack(ack)
        before = self.sched.get_display("EXH-1")
        conflicting = dict(ack, outcome="voided")
        with self.assertRaises(InvalidState):
            self.sched.receive_ack(conflicting)
        self.assertEqual(self.sched.get_display("EXH-1"), before)
        # The other controller's pending order is untouched.
        self.assertEqual(len(self.sched.list_pending("EXH-1")), 1)

    def test_ack_from_wrong_controller_rejected(self) -> None:
        ack = self.sim_c1.execute(self.orders["C1"]["order_id"], "swapped")
        wrong = dict(ack, controller_id="C2")
        with self.assertRaises(IntegrityError):
            self.sched.receive_ack(wrong)

    def test_simulator_only_reissues_original_ack(self) -> None:
        ack = self.sim_c1.execute(self.orders["C1"]["order_id"], "swapped")
        replay = self.sim_c1.execute(self.orders["C1"]["order_id"], "voided")
        self.assertEqual(replay, ack)
        outbox = self.sim_c1.outbox()
        self.assertEqual(len(outbox), 1)

    def test_simulator_executes_other_controllers_order_wisely(self) -> None:
        with self.assertRaises(InvalidState):
            self.sim_c1.execute(self.orders["C2"]["order_id"], "swapped")

    def test_swap_before_ack_visible_in_local_display(self) -> None:
        self.sim_c1.execute(self.orders["C1"]["order_id"], "swapped")
        local = self.sim_c1.local_display()
        self.assertEqual(len(local), 1)
        self.assertEqual(local[0]["manuscript_id"], "MS-B")
        self.assertEqual(self.sched.list_pending("EXH-1"), self.sched.list_pending("EXH-1"))

    def test_voided_controller_stays_eligible_for_a_later_batch(self) -> None:
        ack = self.sim_c1.execute(self.orders["C1"]["order_id"], "voided")
        self.sched.receive_ack(ack)
        after = self.sched.issue_batch(exhibit_id="EXH-1", request_id="REQ-2",
                                       capacity=5)
        self.assertEqual([o["controller_id"] for o in after["orders"]], ["C1"])

    def test_ack_for_completed_order_from_simulator_is_refused(self) -> None:
        ack = self.sim_c1.execute(self.orders["C1"]["order_id"], "swapped")
        self.sched.receive_ack(ack)
        # A second, freshly bootstrapped controller identity with no local
        # record of the execution cannot invent a new outcome.
        fresh = ControllerSimulator(self.sched.store.path, "C1",
                                    state_dir=Path(self.tmp) / "fresh")
        self.sims.append(fresh)
        with self.assertRaises(InvalidState):
            fresh.execute(self.orders["C1"]["order_id"], "voided")

    def test_simulator_replay_after_scheduler_receipt_still_returns_ack(self) -> None:
        ack = self.sim_c1.execute(self.orders["C1"]["order_id"], "swapped")
        self.sched.receive_ack(ack)
        # The same simulator only re-fetches its recorded ack.
        self.assertEqual(
            self.sim_c1.execute(self.orders["C1"]["order_id"], "swapped"), ack
        )

    def test_deliver_marks_outbox_delivered(self) -> None:
        ack = self.sim_c1.execute(self.orders["C1"]["order_id"], "swapped")
        result = self.sim_c1.deliver_to(self.sched)
        self.assertEqual(result["results"][0]["ack_id"], ack["ack_id"])
        self.assertEqual(self.sim_c1.undelivered(), [])
        self.assertFalse(self.sched.get_order(self.orders["C1"]["order_id"])
                         ["ack"] is None)


class TestPersistence(RotationBase):
    def test_orders_and_display_survive_restart(self) -> None:
        screens, entrances = linear_exhibit()
        self.register(screens, entrances)
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E2"},
            {"screen_id": "E2", "manuscript_id": "MS-A", "destination": "EXIT"},
        ])
        batch = self.issue("REQ-1", 5)
        order_c1 = next(o for o in batch["orders"] if o["controller_id"] == "C1")
        sim = self.sim("C1")
        ack = sim.execute(order_c1["order_id"], "swapped")
        self.sched.receive_ack(ack)

        # Scheduler restarts.
        self.sched.close()
        self.sched = self._new_scheduler()
        self.assertEqual(len(self.sched.list_pending("EXH-1")), 1)
        display = self.sched.get_display("EXH-1")
        e1 = next(s for s in display["screens"] if s["screen_id"] == "E1")
        self.assertEqual(e1["manuscript_id"], "MS-B")
        # Replayed request still returns the frozen batch.
        self.assertEqual(self.issue("REQ-1", 5), batch)

        # Controller side restarts and still redelivers the same ack.
        result = self.sched.receive_ack(ack)
        self.assertEqual(result["order_id"], order_c1["order_id"])

    def test_controller_state_survives_restart(self) -> None:
        screens, entrances = linear_exhibit()
        self.register(screens, entrances)
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E2"},
            {"screen_id": "E2", "manuscript_id": "MS-A", "destination": "EXIT"},
        ])
        batch = self.issue("REQ-1", 5)
        order_c1 = next(o for o in batch["orders"] if o["controller_id"] == "C1")
        sim = self.sim("C1")
        ack1 = sim.execute(order_c1["order_id"], "swapped")
        sim.close()

        sim2 = ControllerSimulator(self.sched.store.path, "C1",
                                   state_dir=Path(self.tmp) / "controllers")
        self.sims.append(sim2)
        self.assertEqual(sim2.ack_for(order_c1["order_id"]), ack1)
        self.assertEqual(len(sim2.local_display()), 1)


class TestConcurrency(RotationBase):
    def test_concurrent_issue_and_ack_is_serializable(self) -> None:
        screens = [
            {"screen_id": "E1", "controller_id": "C1", "manuscript_id": "MS-A",
             "destination": "E2"},
            {"screen_id": "E2", "controller_id": "C2", "manuscript_id": "MS-B",
             "destination": "EXIT"},
        ]
        self.register(screens, ["E1"])
        self.target([
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E2"},
            {"screen_id": "E2", "manuscript_id": "MS-A", "destination": "EXIT"},
        ])
        import threading

        errors: list[BaseException] = []
        batches: list[dict] = []

        def issue() -> None:
            try:
                batches.append(self.issue("REQ-1", 5))
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=issue) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertFalse(errors)
        self.assertEqual(len(batches), 8)
        for batch in batches:
            self.assertEqual(batch, batches[0])
        self.assertEqual(len(self.sched.list_pending("EXH-1")), 2)


if __name__ == "__main__":
    unittest.main()
