#!/usr/bin/env python3
"""End-to-end HTTP walkthrough against rotation_server.py.

Usage::

    python3 -I scripts/rotation_server.py --workdir /tmp/museum --port 8765 &
    python3 -I scripts/rotation_http_demo.py --port 8765

It registers a manuscript and an exhibit, publishes a target, issues a batch,
has each controller simulator execute a whole-group swap, delivers the acks,
and prints the resulting visitor route.  Re-running the script against the
same server is safe: the exhibit registration is reported as already present.
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request


def call(base: str, method: str, path: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:  # surface the server's JSON error
        payload = json.loads(exc.read().decode("utf-8"))
        raise SystemExit(f"{method} {path} -> {exc.code} {payload}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8765")
    args = parser.parse_args()
    base = args.base

    print("health:", call(base, "GET", "/health"))
    print("manuscript:", call(base, "POST", "/manuscripts", {
        "manuscript_id": "MS-A", "version": 1, "appearance_no": 1,
        "text": "Gallery A — follow the arrows",
    }))
    print("manuscript:", call(base, "POST", "/manuscripts", {
        "manuscript_id": "MS-B", "version": 1, "appearance_no": 2,
        "text": "Exit this way",
    }))

    exhibit = call(base, "POST", "/exhibits", {
        "exhibit_id": "EXH-HTTP",
        "entrances": ["S1"],
        "screens": [
            {"screen_id": "S1", "controller_id": "CTRL-1",
             "manuscript_id": "MS-A", "destination": "S2"},
            {"screen_id": "S2", "controller_id": "CTRL-2",
             "manuscript_id": "MS-A", "destination": "S3"},
            {"screen_id": "S3", "controller_id": "CTRL-2",
             "manuscript_id": "MS-B", "destination": "EXIT"},
        ],
    })
    print("exhibit:", [s["screen_id"] for s in exhibit["screens"]], "controllers:",
          exhibit["controllers"])

    print("target:", call(base, "POST", "/exhibits/EXH-HTTP/target", {
        "entries": [
            {"screen_id": "S1", "manuscript_id": "MS-B", "destination": "S2"},
            {"screen_id": "S2", "manuscript_id": "MS-B", "destination": "S3"},
            {"screen_id": "S3", "manuscript_id": "MS-A", "destination": "EXIT"},
        ],
    })["target_id"])

    batch = call(base, "POST", "/exhibits/EXH-HTTP/issue",
                 {"request_id": "REQ-HTTP-1", "capacity": 2})
    print("issued:", [o["controller_id"] for o in batch["orders"]])
    print("CTRL-2's order covers both of its screens (S2 and S3) as one group.")

    for order in batch["orders"]:
        controller = order["controller_id"]
        ack = call(base, "POST", f"/sim/{controller}/execute",
                   {"order_id": order["order_id"], "outcome": "swapped"})
        print(f"{controller} swapped locally, ack:", ack["ack_id"],
              "| delivered? no")
    print("pending before delivery:",
          [o["controller_id"]
           for o in call(base, "GET",
                         "/exhibits/EXH-HTTP/orders?state=pending")["orders"]])
    for controller in ("CTRL-1", "CTRL-2"):
        print(f"{controller} deliver:",
              call(base, "POST", f"/sim/{controller}/deliver"))
    print("display:", call(base, "GET", "/exhibits/EXH-HTTP/display")["screens"])

    replayed = call(base, "POST", "/exhibits/EXH-HTTP/issue",
                    {"request_id": "REQ-HTTP-1", "capacity": 2})
    print("replayed request returns same order ids:",
          replayed["order_ids"] == batch["order_ids"])


if __name__ == "__main__":
    main()
