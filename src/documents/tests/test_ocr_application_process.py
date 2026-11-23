import io
import json
import os
import select
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from django.conf import settings
from django.core.management import call_command
from django.db import connection

from documents.models import Document
from documents.ocr_coordination import source_digest
from documents.ocr_coordination_models import OcrApplication
from documents.tests.test_ocr_canonical_application import application
from documents.tests.test_ocr_remote_reprocess import continuation

__all__ = ["application", "continuation"]

pytestmark = [pytest.mark.live, pytest.mark.django_db(transaction=True)]


@pytest.mark.parametrize(
    "checkpoint",
    [
        "before_effect",
        "after_archive",
        "after_thumbnail_move",
        "after_commit",
        "after_index",
        "after_cache",
        "after_applied",
        "before_applied",
    ],
)
def test_owned_application_survives_sigkill_without_repeating_canonical_effects(
    continuation,
    application,
    checkpoint,
):
    assert connection.vendor == "postgresql", (
        "Requires the disposable PostgreSQL process lane"
    )
    document = continuation[0]
    store, app, user, _ = application
    env = os.environ.copy()
    env["I7_PROCESS_DATABASE"] = connection.settings_dict["NAME"]
    env["I7_PROCESS_DIRECTORIES"] = json.dumps(
        {
            name: str(getattr(settings, name))
            for name in (
                "SCRATCH_DIR",
                "MEDIA_ROOT",
                "ORIGINALS_DIR",
                "ARCHIVE_DIR",
                "THUMBNAIL_DIR",
                "MEDIA_LOCK",
            )
        },
    )
    worker = Path(__file__).resolve().parents[3] / "tests" / "i7_application_worker.py"
    command = [
        sys.executable,
        "-B",
        str(worker),
        checkpoint,
        str(document.pk),
        str(app.pk),
    ]
    process = subprocess.Popen(
        command,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        readable, _, _ = select.select([process.stdout], [], [], 45)
        assert readable, "Owned worker did not reach its bounded checkpoint"
        marker = json.loads(process.stdout.readline())
        assert marker["checkpoint"] == checkpoint
        process.kill()
        process.communicate(timeout=15)
        assert process.returncode == -signal.SIGKILL
        document.refresh_from_db()
        app.refresh_from_db()
        if checkpoint in {"before_effect", "after_archive", "after_thumbnail_move"}:
            assert document.content == "old content"
            assert document.archive_filename == "old.pdf"
        else:
            assert document.content == "I7 service text 12345"
        if checkpoint == "after_archive":
            assert (
                Path(marker["destination"]).read_bytes()
                == b"%PDF-synthetic I7 working archive"
            )
        if checkpoint == "after_applied":
            assert app.state == "applied"
            assert store.inspect(document.pk)["owner_token"] is None
            before = (
                source_digest(document.archive_path),
                document.archive_path.stat().st_mtime_ns,
            )
            expected = "returned"
        else:
            assert app.state == "applying"
            assert store.inspect(document.pk)["owner_token"] == marker["token"]
            store.interrupted(app.mutation_id, reason="OWNED_WORKER_SIGKILL_CONFIRMED")
            assert store.inspect(document.pk)["phase"] == "recovery_required"
            if checkpoint == "before_applied":
                before = (
                    source_digest(document.archive_path),
                    document.archive_path.stat().st_mtime_ns,
                )
                call_command(
                    "ocr_reconcile",
                    "application-resolve",
                    str(app.pk),
                    expected_owner=app.mutation_id,
                    disposition="confirm_complete",
                    operator_user=user.pk,
                    reference="I7-owned-SIGKILL",
                    stdout=io.StringIO(),
                )
                expected = "returned"
            else:
                expected = "refused"
        resumed = subprocess.run(
            [*command[:3], "resume", *command[4:]],
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
            check=True,
        )
        assert json.loads(resumed.stdout)["checkpoint"] == expected
        if checkpoint in {"after_applied", "before_applied"}:
            assert before == (
                source_digest(document.archive_path),
                document.archive_path.stat().st_mtime_ns,
            )
        else:
            assert OcrApplication.objects.get(pk=app.pk).state == "recovery_required"
        assert Document.global_objects.filter(pk=document.pk).count() == 1
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=15)
