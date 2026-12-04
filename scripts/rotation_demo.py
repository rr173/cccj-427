#!/usr/bin/env python3
"""Demo: exhibition re-signage scheduling, whole-group swaps and receipts.

Scenario
--------
A four-screen exhibit E1 -> E2 -> E3 -> E4 -> exit, one controller per screen.
The published target would create a loop for some combinations of swaps:

    display:  E1->E2->E3->E4->EXIT
    target:   E1->E3, E2->E4, E3->E2, E4->EXIT

C3 (E3->E2) is only safe if C2 has also swapped (E2->E4); applied alone it
loops E2<->E3.  The scheduler therefore issues ``{C1, C2, C4}`` — the largest
safe batch — and holds C3.  Controllers then finish at different times;
receipts can arrive in any order.  Once both C1 and C2 receipts are in, C3's
swap is safe and a later request can issue it.

Part 7 shows the contrast between a whole-controller group swap and a
controller that voids and keeps its old display.

Run:  python3 -I scripts/rotation_demo.py
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from signage.controller_sim import ControllerSimulator  # noqa: E402
from signage.rotation import RotationScheduler  # noqa: E402
from signage.service import SignageService  # noqa: E402

EXIT = "EXIT"


def banner(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def show(label: str, value) -> None:
    print(f"[{label}] {json.dumps(value, ensure_ascii=False, indent=2)}")


def seed(svc: SignageService, sched: RotationScheduler, exhibit_id: str) -> None:
    svc.register_manuscript(author="a", manuscript_id="MS-A", appearance_no=1,
                            public_text="Gallery A — paintings this way")
    svc.register_manuscript(author="b", manuscript_id="MS-B", appearance_no=2,
                            public_text="Exit — follow the arrows")
    svc.register_manuscript(author="c", manuscript_id="MS-C", appearance_no=3,
                            public_text="Sculpture hall — keep left")
    sched.register_exhibit(
        exhibit_id=exhibit_id,
        entrances=["E1"],
        exit_token=EXIT,
        actor="curator",
        screens=[
            {"screen_id": "E1", "controller_id": "C1", "manuscript_id": "MS-A",
             "destination": "E2"},
            {"screen_id": "E2", "controller_id": "C2", "manuscript_id": "MS-A",
             "destination": "E3"},
            {"screen_id": "E3", "controller_id": "C3", "manuscript_id": "MS-A",
             "destination": "E4"},
            {"screen_id": "E4", "controller_id": "C4", "manuscript_id": "MS-A",
             "destination": EXIT},
        ],
    )
    sched.set_target(
        exhibit_id=exhibit_id,
        actor="curator",
        entries=[
            {"screen_id": "E1", "manuscript_id": "MS-B", "destination": "E3"},
            {"screen_id": "E2", "manuscript_id": "MS-B", "destination": "E4"},
            {"screen_id": "E3", "manuscript_id": "MS-C", "destination": "E2"},
            {"screen_id": "E4", "manuscript_id": "MS-B", "destination": EXIT},
        ],
    )


def walk(sched: RotationScheduler, exhibit_id: str) -> dict:
    """Simulate a visitor from every entrance along the confirmed display."""
    exhibit = sched.get_exhibit(exhibit_id)
    display = {s["screen_id"]: s["destination"]
               for s in sched.get_display(exhibit_id)["screens"]}
    paths = []
    for entrance in exhibit["entrances"]:
        hops = [entrance]
        current = display.get(entrance)
        safe = True
        while current != exhibit["exit_token"]:
            if current is None or current in hops:
                safe = False
                hops.append("<loop>")
                break
            hops.append(current)
            current = display.get(current)
        paths.append({"from": entrance, "route": hops, "reaches_exit": safe})
    return {"display": display, "visitor_paths": paths}


def main() -> None:
    workdir = Path(tempfile.mkdtemp(prefix="rotation-demo-"))
    svc = SignageService(workdir / "registry")
    sched = RotationScheduler(workdir / "scheduler", manuscripts=svc.editing)

    banner("1. Register exhibit E1->E2->E3->E4->exit and publish a target")
    seed(svc, sched, "EXH-1")
    show("confirmed display before any work", walk(sched, "EXH-1"))
    print("target arrows: E1->E3, E2->E4, E3->E2, E4->EXIT")
    print("note: C3's E3->E2 is a back-edge; alone it makes E2<->E3 a loop")

    banner("2. Issue a batch (capacity 3): largest safe batch is C1+C2+C4")
    batch = sched.issue_batch(exhibit_id="EXH-1", request_id="REQ-1", capacity=3)
    show("issued orders",
         [{"controller": o["controller_id"],
           "screens": [s["screen_id"] for s in o["screens"]]}
          for o in batch["orders"]])
    print("C3 held: any batch containing C3 without C2 has an unsafe "
          "swap/keep combination (C1 might be up while C2 is not yet up).")
    print("Even though all four swaps applied at once would be safe, the "
          "scheduler must be safe for *every* independent-completion order.")

    sims = {
        controller: ControllerSimulator(
            sched.store.path, controller, state_dir=workdir / "controllers"
        )
        for controller in ("C1", "C2", "C3", "C4")
    }
    orders = {o["controller_id"]: o for o in batch["orders"]}

    banner("3. Controllers finish at different times; receipts arrive out of order")
    ack_c4 = sims["C4"].execute(orders["C4"]["order_id"], "swapped")
    print("C4 swapped its group locally; receipt still in transit.")
    show("confirmed display (still unchanged)", walk(sched, "EXH-1"))
    ack_c1 = sims["C1"].execute(orders["C1"]["order_id"], "swapped")
    sched.receive_ack(ack_c1)
    show("after C1 receipt only: C1's E1->E3 skips the still-old E2->E3",
         walk(sched, "EXH-1"))
    sched.receive_ack(ack_c4)
    show("after C4 receipt (C2 still pending): safe because C2's screen is old",
         walk(sched, "EXH-1"))
    ack_c2 = sims["C2"].execute(orders["C2"]["order_id"], "swapped")
    sched.receive_ack(ack_c2)
    show("after C2 receipt: all issued work is up", walk(sched, "EXH-1"))
    print("C2 and C4 completed in a different order than their order ids; "
          "every intermediate combination was safe.")

    banner("4. Replaying the same request returns the frozen original batch")
    replay = sched.issue_batch(exhibit_id="EXH-1", request_id="REQ-1", capacity=3)
    print("same request/capacity -> identical batch:",
          replay["order_ids"] == batch["order_ids"])
    try:
        sched.issue_batch(exhibit_id="EXH-1", request_id="REQ-1", capacity=2)
    except Exception as exc:  # noqa: BLE001
        print(f"same request/different capacity -> {type(exc).__name__}: {exc}")

    banner("5. A new request can now issue C3: the swaps it depended on are confirmed")
    batch2 = sched.issue_batch(exhibit_id="EXH-1", request_id="REQ-2", capacity=3)
    show("issued orders", [o["controller_id"] for o in batch2["orders"]])
    ack_c3 = sims["C3"].execute(batch2["orders"][0]["order_id"], "swapped")
    print("C3 swapped locally; its receipt is deliberately NOT delivered yet.")

    banner("6. Scheduler restart preserves pending work orders and display")
    sched.close()
    reopened = RotationScheduler(workdir / "scheduler", manuscripts=svc.editing)
    show("pending after restart",
         [(o["controller_id"], [s["screen_id"] for s in o["screens"]])
          for o in reopened.list_pending("EXH-1")])
    show("confirmed display after restart", walk(reopened, "EXH-1"))
    reopened.receive_ack(ack_c3)
    show("final display after C3 receipt", walk(reopened, "EXH-1"))
    print("re-sending the same order to C3 only re-fetches its ack:",
          sims["C3"].ack_for(batch2["orders"][0]["order_id"]) == ack_c3)

    banner("7. Contrast: whole-controller group swap vs void (old display kept)")
    sched2 = RotationScheduler(workdir / "scheduler2", manuscripts=svc.editing)
    sched2.register_exhibit(
        exhibit_id="EXH-2", entrances=["S1"], exit_token=EXIT, actor="curator",
        screens=[
            {"screen_id": "S1", "controller_id": "D1", "manuscript_id": "MS-A",
             "destination": "S2"},
            {"screen_id": "S2", "controller_id": "D1", "manuscript_id": "MS-B",
             "destination": EXIT},
            {"screen_id": "S3", "controller_id": "D2", "manuscript_id": "MS-A",
             "destination": "S2"},
        ],
    )
    sched2.set_target(exhibit_id="EXH-2", actor="curator", entries=[
        {"screen_id": "S1", "manuscript_id": "MS-C", "destination": "S2"},
        {"screen_id": "S2", "manuscript_id": "MS-C", "destination": EXIT},
        {"screen_id": "S3", "manuscript_id": "MS-C", "destination": "S2"},
    ])
    batch3 = sched2.issue_batch(exhibit_id="EXH-2", request_id="REQ-D", capacity=2)
    d1 = next(o for o in batch3["orders"] if o["controller_id"] == "D1")
    sim_d1 = ControllerSimulator(sched2.store.path, "D1",
                                 state_dir=workdir / "controllers")
    ack_v = sim_d1.execute(d1["order_id"], "voided")
    sched2.receive_ack(ack_v)
    show("D1 voided: both S1 and S2 kept the old display",
         [{"screen": s["screen_id"], "manuscript": s["manuscript_id"],
           "destination": s["destination"]}
          for s in sched2.get_display("EXH-2")["screens"]
          if s["controller_id"] == "D1"])
    print("group swap = every screen of the controller changes together; "
          "void = none of them change")

    for sim in sims.values():
        sim.close()
    sim_d1.close()
    reopened.close()
    sched2.close()
    svc.close()
    shutil.rmtree(workdir, ignore_errors=True)
    banner("demo complete")


if __name__ == "__main__":
    main()
