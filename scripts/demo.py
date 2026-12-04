#!/usr/bin/env python3
"""End-to-end demo of the signage proofreading service.

Scenario
--------
1. Two manuscripts with the *identical* public sign text, different annotations.
2. An editor downloads a task by public text + appearance number and submits
   a patch offline (no annotation involved).
3. In-flight (unapproved) suggestion built with annotation inclusion exists
   at snapshot time ("old process backup").
4. An approved/frozen suggestion exists at snapshot time.
5. Snapshot all three stores, then redact the annotation for one manuscript.
6. Show that:
     * the verifier cannot reopen the annotation,
     * restoring the old-process snapshot yields only undecryptable ciphertext,
     * the pending old-draft note cannot be read either,
     * the other manuscript is unaffected (its annotation still readable),
     * the public patch still verifies and can be approved independently,
     * identical public text on the other manuscript is not attached here.

Run:  python3 -I scripts/demo.py
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from signage.crypto import sha256_hex  # noqa: E402
from signage.errors import KeyUnavailable  # noqa: E402
from signage.service import SignageService  # noqa: E402

PUBLIC_A = "Wet Floor — Caution: Floor May Be Slippery"
PUBLIC_B = "Wet Floor — Caution: Floor May Be Slippery"  # same public text, different manuscript
ANNOTATION_A = "INTERNAL: relabel for legal review — do not publish before sign-off"
ANNOTATION_B = "INTERNAL: use the blue variant for wing B only"


def banner(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def show(label: str, fn) -> None:
    try:
        value = fn()
        print(f"[{label}] -> {json.dumps(value, ensure_ascii=False)}")
    except Exception as exc:  # noqa: BLE001 - demo reports the expected failure
        print(f"[{label}] -> {type(exc).__name__}: {exc}")


def main() -> None:
    workdir = Path(tempfile.mkdtemp(prefix="signage-demo-"))
    backups = workdir / "backups"
    svc = SignageService(workdir, backup_root=backups)

    banner("1. Author registers two manuscripts with identical public text")
    svc.register_manuscript(author="author-a", manuscript_id="MS-A", appearance_no=7,
                            public_text=PUBLIC_A, annotation_text=ANNOTATION_A)
    svc.register_manuscript(author="author-b", manuscript_id="MS-B", appearance_no=7,
                            public_text=PUBLIC_B, annotation_text=ANNOTATION_B)
    print("registered MS-A and MS-B; public texts are byte-identical")

    banner("2. Editor downloads a task by public text + appearance no, patches offline")
    show("download by text_hash+appearance_no (ambiguous, must be pinned)",
         lambda: svc.download_task(text_hash=sha256_hex(PUBLIC_A), appearance_no=7))
    task = svc.download_task(manuscript_id="MS-A")
    print(f"task: {task['task_id']} for {task['manuscript_id']} (annotation-free payload: "
          f"{sorted(task.keys())})")
    patch = svc.submit_public_patch(
        task_id=task["task_id"], editor="editor-1",
        ops=[{"start": 0, "end": 3, "replacement": "WET"}],
    )
    print(f"patch submitted: {patch}")

    banner("3. Verifier composes: one in-flight suggestion (annotation included) + one approved")
    svc.decide_annotation_inclusion(manuscript_id="MS-A", draft_version=1, include=True, actor="verifier")
    pending = svc.create_suggestion(
        manuscript_id="MS-A", draft_version=1, verifier="verifier",
        public_ops=[{"start": 0, "end": 3, "replacement": "WET"}],
    )
    print(f"pending suggestion: {pending}")
    show("pending note (annotation-derived, in-flight)",
         lambda: svc.get_suggestion_note_for_verifier(pending["suggestion_id"]))
    approved = svc.create_suggestion(
        manuscript_id="MS-A", draft_version=1, verifier="verifier",
        public_ops=[{"start": 0, "end": 3, "replacement": "WET"}],
    )
    decision = svc.approve_suggestion(suggestion_id=approved["suggestion_id"],
                                      actor="approver", action="approve")
    print(f"approved+frozen: {decision}")

    banner("4. Snapshot all stores (old-process backup), then redact MS-A's annotation")
    snaps = svc.take_snapshots("before-redaction")
    print("snapshots:", [s["snapshot_id"] for s in snaps])
    redaction = svc.redact_annotation(manuscript_id="MS-A", actor="privacy-officer")
    print("redaction:", redaction)

    banner("5. Verifier can no longer obtain MS-A's annotation")
    show("get_annotation_for_verifier(MS-A)",
         lambda: svc.get_annotation_for_verifier("MS-A", 1))
    show("pending note after redaction (old draft)",
         lambda: svc.get_suggestion_note_for_verifier(pending["suggestion_id"]))
    show("approving the old in-flight annotation-included suggestion",
         lambda: svc.approve_suggestion(suggestion_id=pending["suggestion_id"], actor="approver"))

    banner("6. Desk-check the frozen approval audit (who / which draft / decision only)")
    audit = svc.approvals.get_approval(decision["approval_id"])
    print("audit row:", json.dumps(audit, ensure_ascii=False))
    print("audit signature valid:", svc.audit.verify(audit))
    frozen_suggestion = svc.approvals.get_suggestion(approved["suggestion_id"])
    print("frozen suggestion row (note text stripped):",
          json.dumps({k: frozen_suggestion[k] for k in
                      ("state", "public_ops", "content_erased", "includes_annotation")}))

    banner("7. Old-process snapshot restore cannot resurrect the annotation")
    restore_dir = workdir / "restored"
    ann_snap = next(s for s in snaps if s["source"] == "annotation.db")
    restored = svc.backup_port.restore_copy(ann_snap["snapshot_id"], restore_dir)
    rows = svc.backup_port.rows(restored, "annotation_records")
    print(f"restored annotation_records rows: {len(rows)}; "
          f"sealed ciphertext present: {bool(rows and rows[0]['sealed_json'])}")
    row_a = next(r for r in rows if r["manuscript_id"] == "MS-A")
    try:
        material = svc.kms.get_key(row_a["key_ref"])
    except KeyUnavailable as exc:
        print(f"  decrypt from restored snapshot -> {type(exc).__name__}: {exc}")
    else:  # pragma: no cover - must not happen
        print("  UNEXPECTED: key still available")

    banner("8. Unrelated manuscript MS-B is untouched (same public text, own annotation)")
    show("get_annotation_for_verifier(MS-B)",
         lambda: svc.get_annotation_for_verifier("MS-B", 1))
    print("MS-B inclusion decision still present:",
          svc.annotations.get_inclusion("MS-B") is not None)

    banner("9. Editor's public patch still verifies and approves independently")
    verified = svc.verify_public_patch(patch_id=patch["patch_id"], verifier="verifier")
    print("verify_public_patch:", verified)
    pub_decision = svc.approve_public_patch(patch_id=patch["patch_id"], actor="approver")
    print("approve_public_patch:", pub_decision)

    banner("10. Identical public text does not attach MS-B's annotation to MS-A")
    show("include annotation for MS-A after redaction",
         lambda: svc.decide_annotation_inclusion(manuscript_id="MS-A", draft_version=1,
                                                 include=True, actor="verifier"))
    show("create_suggestion for MS-A with include=true",
         lambda: svc.create_suggestion(manuscript_id="MS-A", draft_version=1,
                                       verifier="verifier",
                                       public_ops=[{"start": 0, "end": 3,
                                                    "replacement": "WET"}]))

    svc.close()
    shutil.rmtree(workdir, ignore_errors=True)
    banner("demo complete")


if __name__ == "__main__":
    main()
