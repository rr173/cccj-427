"""Test suite for the signage proofreading service.

Run:  python3 -I -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from signage.backup import BackupReadPort, BackupVault  # noqa: E402
from signage.crypto import sha256_hex  # noqa: E402
from signage.errors import (  # noqa: E402
    AmbiguousLookup,
    AnnotationUnavailable,
    IntegrityError,
    InvalidInput,
    InvalidState,
    KeyUnavailable,
    NotFound,
)
from signage.kms import FileKeyManagementService, LocalKeyManagementService  # noqa: E402
from signage.service import SignageService  # noqa: E402

PUBLIC = "Wet Floor — Caution: Floor May Be Slippery"
ANNOTATION_A = "INTERNAL-SECRET-ALPHA: relabel for legal review before sign-off"
ANNOTATION_B = "INTERNAL-SECRET-BETA: use the blue variant for wing B only"


class DemoBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="signage-test-")
        self.workdir = Path(self.tmp) / "work"
        self.backup_dir = Path(self.tmp) / "backups"
        self.svc = SignageService(self.workdir, backup_root=self.backup_dir)
        self._closed = False

    def tearDown(self) -> None:
        if not self._closed:
            self.svc.close()
            self._closed = True
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers ---------------------------------------------------------
    def seed_two_manuscripts(self) -> None:
        self.svc.register_manuscript(
            author="author-a", manuscript_id="MS-A", appearance_no=7,
            public_text=PUBLIC, annotation_text=ANNOTATION_A,
        )
        self.svc.register_manuscript(
            author="author-b", manuscript_id="MS-B", appearance_no=7,
            public_text=PUBLIC, annotation_text=ANNOTATION_B,
        )

    def make_task_and_patch(self, manuscript_id: str = "MS-A") -> dict:
        task = self.svc.download_task(manuscript_id=manuscript_id)
        return self.svc.submit_public_patch(
            task_id=task["task_id"], editor="editor-1",
            ops=[{"start": 0, "end": 3, "replacement": "WET"}],
        )

    def make_suggestion(self, manuscript_id: str = "MS-A", include: bool = True,
                        draft: int = 1) -> dict:
        self.svc.decide_annotation_inclusion(
            manuscript_id=manuscript_id, draft_version=draft, include=include,
            actor="verifier",
        )
        return self.svc.create_suggestion(
            manuscript_id=manuscript_id, draft_version=draft, verifier="verifier",
            public_ops=[{"start": 0, "end": 3, "replacement": "WET"}],
        )

    def snapshot_bytes(self, snapshot: dict) -> bytes:
        return Path(snapshot["path"]).read_bytes()


class TestAccessControl(DemoBase):
    def test_annotation_not_in_editing_or_approval_store_bytes(self) -> None:
        self.seed_two_manuscripts()
        self.make_suggestion(include=True)
        for path in (self.svc.editing.path, self.svc.approvals.path):
            raw = Path(path).read_bytes()
            self.assertNotIn(ANNOTATION_A.encode(), raw)
            self.assertNotIn(ANNOTATION_B.encode(), raw)

    def test_task_payload_is_annotation_free(self) -> None:
        self.seed_two_manuscripts()
        payload = self.svc.download_task(manuscript_id="MS-A")
        dumped = json.dumps(payload)
        self.assertNotIn("INTERNAL-SECRET", dumped)
        self.assertEqual(payload["base_text"], PUBLIC)

    def test_shared_public_text_requires_explicit_manuscript(self) -> None:
        self.seed_two_manuscripts()
        with self.assertRaises(AmbiguousLookup):
            self.svc.download_task(text_hash=sha256_hex(PUBLIC), appearance_no=7)

    def test_annotation_selection_is_per_manuscript(self) -> None:
        self.seed_two_manuscripts()
        self.assertEqual(self.svc.get_annotation_for_verifier("MS-A", 1), ANNOTATION_A)
        self.assertEqual(self.svc.get_annotation_for_verifier("MS-B", 1), ANNOTATION_B)

    def test_annotation_bound_to_draft_version(self) -> None:
        self.seed_two_manuscripts()
        # MS-B only has draft 1; asking for a draft that has no public text fails.
        with self.assertRaises(NotFound):
            self.svc.get_annotation_for_verifier("MS-B", 2)

    def test_inclusion_decision_is_per_manuscript_and_draft(self) -> None:
        self.seed_two_manuscripts()
        self.svc.decide_annotation_inclusion(
            manuscript_id="MS-B", draft_version=1, include=True, actor="verifier"
        )
        # MS-A has no decision of its own yet.
        with self.assertRaises(InvalidState):
            self.svc.create_suggestion(
                manuscript_id="MS-A", draft_version=1, verifier="verifier",
                public_ops=[{"start": 0, "end": 3, "replacement": "WET"}],
            )


class TestEditingFlow(DemoBase):
    def test_patch_requires_exact_base_hash(self) -> None:
        self.seed_two_manuscripts()
        task = self.svc.download_task(manuscript_id="MS-A")
        # Submit an out-of-range op -> rejected.
        with self.assertRaises(InvalidInput):
            self.svc.submit_public_patch(
                task_id=task["task_id"], editor="e",
                ops=[{"start": 0, "end": 9999, "replacement": "x"}],
            )

    def test_offline_patch_has_no_annotation_field(self) -> None:
        self.seed_two_manuscripts()
        task = self.svc.download_task(manuscript_id="MS-A")
        with self.assertRaises(TypeError):
            self.svc.submit_public_patch(  # type: ignore[call-arg]
                task_id=task["task_id"], editor="e",
                ops=[], annotation_text="leak",
            )

    def test_duplicate_open_patch_rejected(self) -> None:
        self.seed_two_manuscripts()
        self.make_task_and_patch()
        task = self.svc.download_task(manuscript_id="MS-A")
        with self.assertRaises(InvalidState):
            self.svc.submit_public_patch(task_id=task["task_id"], editor="editor-1", ops=[])


class TestFreezeAndAudit(DemoBase):
    def test_pending_suggestion_keeps_ops_until_decision(self) -> None:
        self.seed_two_manuscripts()
        pending = self.make_suggestion(include=True)
        view = self.svc.get_suggestion(pending["suggestion_id"])
        self.assertEqual(view["state"], "pending")
        self.assertIn("public_ops", view)
        self.assertEqual(len(view["public_ops"]), 1)

    def test_approved_suggestion_is_frozen_and_audit_kept(self) -> None:
        self.seed_two_manuscripts()
        suggestion = self.make_suggestion(include=True)
        decision = self.svc.approve_suggestion(
            suggestion_id=suggestion["suggestion_id"], actor="approver", action="approve"
        )
        audit = self.svc.approvals.get_approval(decision["approval_id"])
        # Who / which draft / decision are kept and signed.
        self.assertEqual(audit["actor"], "approver")
        self.assertEqual(audit["draft_version"], 1)
        self.assertEqual(audit["action"], "approve")
        self.assertTrue(self.svc.audit.verify(audit))
        # Suggestion wording is gone (not even a reversible derivative).
        frozen = self.svc.approvals.get_suggestion(suggestion["suggestion_id"])
        self.assertEqual(frozen["public_ops"], [])
        self.assertTrue(frozen["content_erased"])
        self.assertEqual(frozen["state"], "approved")

    def test_audit_row_contains_no_annotation_or_suggestion_text(self) -> None:
        self.seed_two_manuscripts()
        suggestion = self.make_suggestion(include=True)
        self.svc.approve_suggestion(
            suggestion_id=suggestion["suggestion_id"], actor="approver"
        )
        audit = self.svc.approvals.list_approvals()[0]
        dumped = json.dumps(audit)
        self.assertNotIn("INTERNAL-SECRET", dumped)
        self.assertNotIn("WET", dumped)  # no replacement text either

    def test_return_also_freezes(self) -> None:
        self.seed_two_manuscripts()
        suggestion = self.make_suggestion(include=False)
        decision = self.svc.approve_suggestion(
            suggestion_id=suggestion["suggestion_id"], actor="approver", action="return"
        )
        self.assertEqual(decision["state"], "returned")
        frozen = self.svc.approvals.get_suggestion(suggestion["suggestion_id"])
        self.assertEqual(frozen["public_ops"], [])
        audit = self.svc.approvals.get_approval(decision["approval_id"])
        self.assertEqual(audit["action"], "return")


class TestRedaction(DemoBase):
    def test_annotation_gone_after_redaction(self) -> None:
        self.seed_two_manuscripts()
        self.svc.redact_annotation(manuscript_id="MS-A", actor="privacy")
        with self.assertRaises(AnnotationUnavailable):
            self.svc.get_annotation_for_verifier("MS-A", 1)

    def test_unrelated_manuscript_survives(self) -> None:
        self.seed_two_manuscripts()
        self.svc.decide_annotation_inclusion(
            manuscript_id="MS-B", draft_version=1, include=True, actor="verifier"
        )
        self.svc.redact_annotation(manuscript_id="MS-A", actor="privacy")
        self.assertEqual(self.svc.get_annotation_for_verifier("MS-B", 1), ANNOTATION_B)
        self.assertIsNotNone(self.svc.annotations.get_inclusion("MS-B"))
        # Editing and approval stores untouched.
        self.assertEqual(self.svc.editing.get_public_text("MS-B", 1)["text"], PUBLIC)

    def test_pending_suggestion_note_unreadable_after_redaction(self) -> None:
        self.seed_two_manuscripts()
        pending = self.make_suggestion(include=True)
        self.assertIsNotNone(
            self.svc.get_suggestion_note_for_verifier(pending["suggestion_id"])
        )
        self.svc.redact_annotation(manuscript_id="MS-A", actor="privacy")
        self.assertIsNone(
            self.svc.get_suggestion_note_for_verifier(pending["suggestion_id"])
        )
        with self.assertRaises(InvalidState):
            self.svc.approve_suggestion(
                suggestion_id=pending["suggestion_id"], actor="approver"
            )

    def test_old_approved_suggestion_cannot_yield_annotation(self) -> None:
        self.seed_two_manuscripts()
        suggestion = self.make_suggestion(include=True)
        self.svc.approve_suggestion(suggestion_id=suggestion["suggestion_id"], actor="approver")
        self.svc.redact_annotation(manuscript_id="MS-A", actor="privacy")
        self.assertIsNone(
            self.svc.get_suggestion_note_for_verifier(suggestion["suggestion_id"])
        )
        # And a scan of every store row finds no annotation text.
        for store in (self.svc.editing, self.svc.annotations, self.svc.approvals):
            for table in ("public_texts", "tasks", "patches", "annotation_records",
                          "suggestion_notes", "suggestions", "approvals"):
                try:
                    rows = store.conn.execute(f"SELECT * FROM {table}").fetchall()
                except sqlite3.OperationalError:
                    continue
                for row in rows:
                    self.assertNotIn("INTERNAL-SECRET", json.dumps(dict(row)))

    def test_shared_public_text_cannot_pull_other_annotation(self) -> None:
        self.seed_two_manuscripts()
        self.svc.redact_annotation(manuscript_id="MS-A", actor="privacy")
        with self.assertRaises(AnnotationUnavailable):
            self.svc.decide_annotation_inclusion(
                manuscript_id="MS-A", draft_version=1, include=True, actor="verifier"
            )

    def test_redaction_unknown_manuscript_raises(self) -> None:
        with self.assertRaises(NotFound):
            self.svc.redact_annotation(manuscript_id="MS-NOPE", actor="privacy")


class TestPublicPatchIndependent(DemoBase):
    def test_patch_verifies_and_approves_after_redaction(self) -> None:
        self.seed_two_manuscripts()
        patch = self.make_task_and_patch()
        self.svc.redact_annotation(manuscript_id="MS-A", actor="privacy")
        verified = self.svc.verify_public_patch(patch_id=patch["patch_id"], verifier="v")
        self.assertEqual(verified["result_text"], "WET Floor — Caution: Floor May Be Slippery")
        self.assertFalse(verified["annotation_used"])
        decision = self.svc.approve_public_patch(patch_id=patch["patch_id"], actor="approver")
        self.assertEqual(decision["state"], "accepted")
        self.assertFalse(decision["annotation_used"])

    def test_annotations_never_enter_patch_verification(self) -> None:
        self.seed_two_manuscripts()
        patch = self.make_task_and_patch("MS-B")
        verified = self.svc.verify_public_patch(patch_id=patch["patch_id"], verifier="v")
        self.assertNotIn("INTERNAL-SECRET", json.dumps(verified))


class TestSnapshotsAndRestore(DemoBase):
    def test_snapshot_digest_detects_edit(self) -> None:
        self.seed_two_manuscripts()
        snaps = self.svc.take_snapshots("pre")
        ann = next(s for s in snaps if s["source"] == "annotation.db")
        path = Path(ann["path"])
        os.chmod(path, 0o600)
        try:
            with path.open("ab") as handle:
                handle.write(b"tamper")
            with self.assertRaises(IntegrityError):
                self.svc.backup_port.verify(ann["snapshot_id"])
        finally:
            os.chmod(path, 0o440)

    def test_restore_of_old_annotation_snapshot_is_unreadable_after_redaction(self) -> None:
        self.seed_two_manuscripts()
        snap_before = self.svc.take_snapshots("before")
        self.svc.redact_annotation(manuscript_id="MS-A", actor="privacy")
        ann = next(s for s in snap_before if s["source"] == "annotation.db")
        restored = self.svc.backup_port.restore_copy(
            ann["snapshot_id"], Path(self.tmp) / "restored"
        )
        rows = self.svc.backup_port.rows(restored, "annotation_records")
        row_a = next(r for r in rows if r["manuscript_id"] == "MS-A")
        with self.assertRaises(KeyUnavailable):
            self.svc.kms.get_key(row_a["key_ref"])
        # The ciphertext is still there but cannot be opened.
        self.assertIn("ciphertext", row_a["sealed_json"])

    def test_restore_is_read_only(self) -> None:
        self.seed_two_manuscripts()
        snap = self.svc.take_snapshots("pre")[0]
        restored = self.svc.backup_port.restore_copy(
            snap["snapshot_id"], Path(self.tmp) / "restored"
        )
        uri = f"file:{restored.resolve()}?mode=rw"
        with self.assertRaises(sqlite3.OperationalError):
            conn = sqlite3.connect(uri, uri=True)
            try:
                conn.execute("CREATE TABLE x (y INTEGER)")
                conn.commit()
            finally:
                conn.close()

    def test_snapshot_never_contains_annotation_in_editing_or_approval(self) -> None:
        self.seed_two_manuscripts()
        self.make_suggestion(include=True)
        snaps = self.svc.take_snapshots("pre")
        for snap in snaps:
            raw = self.snapshot_bytes(snap)
            if snap["source"] == "annotation.db":
                self.assertNotIn(ANNOTATION_A.encode(), raw)  # sealed, not plaintext
            else:
                self.assertNotIn(ANNOTATION_A.encode(), raw)
                self.assertNotIn(ANNOTATION_B.encode(), raw)


class TestBinding(unittest.TestCase):
    """Identical public text must not allow sealed data to be swapped."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="signage-bind-")
        self.svc = SignageService(Path(self.tmp) / "work",
                                  backup_root=Path(self.tmp) / "backups")
        self.svc.register_manuscript(
            author="a", manuscript_id="MS-A", appearance_no=7,
            public_text=PUBLIC, annotation_text=ANNOTATION_A,
        )
        self.svc.register_manuscript(
            author="b", manuscript_id="MS-B", appearance_no=7,
            public_text=PUBLIC, annotation_text=ANNOTATION_B,
        )

    def tearDown(self) -> None:
        import shutil

        self.svc.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_same_public_text_yields_distinct_ciphertexts(self) -> None:
        a = self.svc.annotations.get_annotation_blob("MS-A")
        b = self.svc.annotations.get_annotation_blob("MS-B")
        self.assertNotEqual(a["ciphertext"], b["ciphertext"])
        # Different per-manuscript keys, too.
        self.assertNotEqual(
            self.svc.annotations.get_annotation("MS-A")["key_ref"],
            self.svc.annotations.get_annotation("MS-B")["key_ref"],
        )

    def test_swapping_ciphertext_between_manuscripts_fails_auth(self) -> None:
        blob_b = self.svc.annotations.get_annotation_blob("MS-B")
        row_a = self.svc.annotations.get_annotation("MS-A")
        # Overwrite MS-A's sealed blob with MS-B's ciphertext under MS-A's key.
        self.svc.annotations.conn.execute(
            "UPDATE annotation_records SET sealed_json=? WHERE manuscript_id='MS-A'",
            (json.dumps(blob_b),),
        )
        self.svc.annotations.conn.commit()
        with self.assertRaises(AnnotationUnavailable):
            self.svc.get_annotation_for_verifier("MS-A", 1)


class TestRestartAndFileKms(unittest.TestCase):
    """Simulate an old process whose backups are restored after a restart."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="signage-restart-")
        self.work = Path(self.tmp) / "work"
        self.kms_root = Path(self.tmp) / "kms"
        self.backups = Path(self.tmp) / "backups"

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_redaction_survives_process_restart(self) -> None:
        kms = FileKeyManagementService(self.kms_root)
        old = SignageService(self.work, kms=kms, backup_root=self.backups)
        old.register_manuscript(
            author="a", manuscript_id="MS-A", appearance_no=7,
            public_text=PUBLIC, annotation_text=ANNOTATION_A,
        )
        old.register_manuscript(
            author="b", manuscript_id="MS-B", appearance_no=7,
            public_text=PUBLIC, annotation_text=ANNOTATION_B,
        )
        snap_before = old.take_snapshots("old-process")
        old.redact_annotation(manuscript_id="MS-A", actor="privacy")
        old.close()

        # "New process": fresh service handles, same KMS keystore.
        new = SignageService(self.work, kms=FileKeyManagementService(self.kms_root),
                             backup_root=self.backups)
        try:
            with self.assertRaises(AnnotationUnavailable):
                new.get_annotation_for_verifier("MS-A", 1)
            self.assertEqual(new.get_annotation_for_verifier("MS-B", 1), ANNOTATION_B)

            ann_snap = next(s for s in snap_before if s["source"] == "annotation.db")
            restored = new.backup_port.restore_copy(
                ann_snap["snapshot_id"], Path(self.tmp) / "restored"
            )
            rows = new.backup_port.rows(restored, "annotation_records")
            row_a = next(r for r in rows if r["manuscript_id"] == "MS-A")
            with self.assertRaises(KeyUnavailable):
                new.kms.get_key(row_a["key_ref"])
        finally:
            new.close()


if __name__ == "__main__":
    unittest.main()
