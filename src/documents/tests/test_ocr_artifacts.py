"""I4 shared-volume artifact staging, holds, materialization and cleanup (ACL side)."""

import hashlib
import json
import os
import stat
import uuid
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from documents.ocr_artifacts import ArtifactError
from documents.ocr_artifacts import ArtifactVolume
from paperless.tests.ocr_contracts.reference import Catalog
from paperless.tests.ocr_contracts.reference import G5Reference
from paperless.tests.ocr_contracts.reference import parse
from paperless.tests.ocr_contracts.test_ocr_contract_parity import CATALOG
from paperless.tests.ocr_contracts.test_ocr_contract_parity import _vectors

PDF = b"%PDF-1.7\nsynthetic I4 fixture\n%%EOF\n"
NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
GRACE = timedelta(days=7)


def JOURNAL_TERMINAL(request_id):
    return None


@pytest.fixture
def volume(tmp_path):
    root = tmp_path / "artifacts"
    root.mkdir()
    return ArtifactVolume(root)


@pytest.fixture(scope="module")
def reference():
    return G5Reference(Catalog(CATALOG), _vectors("g5.v2.json")["engine_digest"])


def request_id():
    return str(uuid.uuid4())


def service_output(volume, rid, role, content, *, artifact_id=None):
    """Writes an output exactly as the service adapter lays it out on the volume."""
    artifact_id = artifact_id or str(uuid.uuid4())
    folder = volume.root / "ocr" / rid / role
    folder.mkdir(parents=True, exist_ok=True)
    (folder / artifact_id).write_bytes(content)
    media = "text/plain" if role == "text" else "application/pdf"
    return {
        "artifact_id": artifact_id,
        "role": role,
        "media_type": media,
        "byte_length": len(content),
        "digest": hashlib.sha256(content).hexdigest(),
    }


def service_hold(volume, rid, holder, role, *, released=False):
    holds = volume.root / "ocr-control" / rid / "holds"
    holds.mkdir(parents=True, exist_ok=True)
    (holds / f"{holder}.json").write_text(
        json.dumps({"holder_id": holder, "role": role, "released": released}),
    )


def terminal(volume, rid, disposition="Applied", when=NOW - GRACE - timedelta(1)):
    volume.record_disposition(rid, disposition, now=when)


# Staging -----------------------------------------------------------------


def test_stage_input_is_contract_valid_immutable_and_protected(volume, reference):
    rid = request_id()
    ref = volume.stage_input(rid, PDF, holder_id="acl-obligation")
    reference.verify_artifact(parse(json.dumps(ref)), PDF)
    blob = volume.root / "ocr" / rid / "processing_input" / ref["artifact_id"]
    assert blob.read_bytes() == PDF
    assert blob.stat().st_mode & 0o222 == 0
    assert volume.inspect(rid)["holds"] == {
        "acl-obligation": {"role": "acl_obligation", "released": False},
    }
    assert not [p for p in blob.parent.iterdir() if p.name.startswith(".")]


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"", "ARTIFACT_SIZE"),
        (b"%PDF" + b"x" * 10_485_760, "ARTIFACT_SIZE"),
        (b"not a pdf", "ARTIFACT_MEDIA"),
    ],
)
def test_stage_input_rejects_before_writing(volume, content, code):
    rid = request_id()
    with pytest.raises(ArtifactError, match=code):
        volume.stage_input(rid, content, holder_id="acl-obligation")
    assert not (volume.root / "ocr" / rid).exists()


@pytest.mark.parametrize(
    "bad",
    ["../x", "ABC", "", "0F8FAD5B-D9CB-469F-A165-70867728950E"],
)
def test_request_and_holder_identifiers_cannot_escape_namespace(volume, bad):
    with pytest.raises(ArtifactError, match="ARTIFACT_IDENTITY"):
        volume.acquire_hold(bad, "acl-obligation", "acl_obligation")
    with pytest.raises(ArtifactError, match="ARTIFACT_IDENTITY"):
        volume.acquire_hold(request_id(), "../" + bad, "acl_obligation")


def test_unknown_hold_role_is_rejected(volume):
    with pytest.raises(ArtifactError, match="HOLD_ROLE"):
        volume.acquire_hold(request_id(), "acl-obligation", "deleter")


# Holds -------------------------------------------------------------------


def test_hold_acquire_and_release_are_idempotent(volume):
    rid = request_id()
    volume.acquire_hold(rid, "acl-transfer", "acl_transfer")
    volume.acquire_hold(rid, "acl-transfer", "acl_transfer")
    volume.release_hold(rid, "acl-transfer")
    volume.release_hold(rid, "acl-transfer")
    assert volume.inspect(rid)["holds"]["acl-transfer"]["released"] is True


def test_hold_role_cannot_be_changed_by_reacquire(volume):
    rid = request_id()
    volume.acquire_hold(rid, "h1", "acl_transfer")
    with pytest.raises(ArtifactError, match="HOLD_CONFLICT"):
        volume.acquire_hold(rid, "h1", "acl_obligation")


def test_release_of_unknown_hold_fails_explicitly(volume):
    rid = request_id()
    volume.acquire_hold(rid, "h1", "acl_transfer")
    with pytest.raises(ArtifactError, match="HOLD_UNKNOWN"):
        volume.release_hold(rid, "missing")


def test_closed_namespace_refuses_new_holds_and_leaves_none_unreleased(volume):
    rid = request_id()
    volume.acquire_hold(rid, "h1", "acl_obligation")
    (volume.root / "ocr-control" / rid / "closed").touch()
    with pytest.raises(ArtifactError, match="NAMESPACE_CLOSED"):
        volume.acquire_hold(rid, "late", "acl_transfer")
    assert volume.inspect(rid)["holds"]["late"]["released"] is True


# Materialization ---------------------------------------------------------


def test_materialize_verifies_then_exposes_complete_file(volume, tmp_path, reference):
    rid = request_id()
    ref = service_output(volume, rid, "working_archive", PDF)
    reference.verify_artifact(parse(json.dumps(ref)), PDF)
    volume.acquire_hold(rid, "acl-transfer", "acl_transfer")
    local = tmp_path / "local"
    path = volume.materialize(rid, ref, "acl-transfer", local, max_bytes=1024)
    assert path == local / ref["artifact_id"]
    assert path.read_bytes() == PDF
    # Recovery repeat returns the same verified file.
    assert volume.materialize(rid, ref, "acl-transfer", local, max_bytes=1024) == path


def test_materialize_accepts_empty_text_artifact(volume, tmp_path):
    rid = request_id()
    ref = service_output(volume, rid, "text", b"")
    volume.acquire_hold(rid, "t", "acl_transfer")
    assert volume.materialize(rid, ref, "t", tmp_path, max_bytes=10).read_bytes() == b""


def test_materialize_requires_live_hold(volume, tmp_path):
    rid = request_id()
    ref = service_output(volume, rid, "text", b"abc")
    with pytest.raises(ArtifactError, match="HOLD_REQUIRED"):
        volume.materialize(rid, ref, "acl-transfer", tmp_path, max_bytes=10)
    volume.acquire_hold(rid, "acl-transfer", "acl_transfer")
    volume.release_hold(rid, "acl-transfer")
    with pytest.raises(ArtifactError, match="HOLD_REQUIRED"):
        volume.materialize(rid, ref, "acl-transfer", tmp_path, max_bytes=10)


def _mutate(ref, **changes):
    return {**ref, **changes}


@pytest.mark.parametrize(
    ("role", "content", "change", "code"),
    [
        ("text", b"abc", {"digest": "0" * 64}, "ARTIFACT_INTEGRITY"),
        ("text", b"abc", {"byte_length": 4}, "ARTIFACT_INTEGRITY"),
        ("text", b"abc", {"media_type": "application/pdf"}, "ARTIFACT_MEDIA"),
        ("text", b"abc", {"role": "processing_input"}, "ARTIFACT_ROLE"),
        ("text", b"abc", {"artifact_id": "../../etc/passwd"}, "ARTIFACT_IDENTITY"),
        ("text", b"abc", {"extra": 1}, "ARTIFACT_SHAPE"),
        ("text", b"\xff\xfe", {}, "TEXT_ENCODING"),
        ("text", b"a\x00b", {}, "TEXT_NUL"),
        ("working_archive", b"not pdf", {}, "ARTIFACT_MEDIA"),
        ("working_archive", b"", {}, "ARTIFACT_SIZE"),
        ("text", b"x" * 11, {}, "ARTIFACT_SIZE"),
    ],
)
def test_materialize_rejects_invalid_artifacts_without_exposing_bytes(
    volume,
    tmp_path,
    role,
    content,
    change,
    code,
):
    rid = request_id()
    ref = _mutate(service_output(volume, rid, role, content), **change)
    volume.acquire_hold(rid, "t", "acl_transfer")
    local = tmp_path / "local"
    with pytest.raises(ArtifactError, match=code):
        volume.materialize(rid, ref, "t", local, max_bytes=10)
    assert not local.exists() or list(local.iterdir()) == []


def test_materialize_missing_artifact_and_symlink(volume, tmp_path):
    rid = request_id()
    volume.acquire_hold(rid, "t", "acl_transfer")
    ref = service_output(volume, rid, "text", b"abc")
    blob = volume.root / "ocr" / rid / "text" / ref["artifact_id"]
    blob.unlink()
    with pytest.raises(ArtifactError, match="ARTIFACT_MISSING"):
        volume.materialize(rid, ref, "t", tmp_path, max_bytes=10)
    outside = tmp_path / "outside"
    outside.write_bytes(b"abc")
    blob.symlink_to(outside)
    with pytest.raises(ArtifactError, match="ARTIFACT_LINK"):
        volume.materialize(rid, ref, "t", tmp_path / "local", max_bytes=10)


def test_materialize_discards_stale_partial_file_on_recovery(volume, tmp_path):
    rid = request_id()
    ref = service_output(volume, rid, "text", b"abc")
    volume.acquire_hold(rid, "t", "acl_transfer")
    local = tmp_path / "local"
    local.mkdir()
    (local / f".{ref['artifact_id']}.partial").write_bytes(b"ab")
    (local / ref["artifact_id"]).write_bytes(b"tampered")
    path = volume.materialize(rid, ref, "t", local, max_bytes=10)
    assert path.read_bytes() == b"abc"
    assert sorted(p.name for p in local.iterdir()) == [ref["artifact_id"]]


# Disposition and cleanup ---------------------------------------------------


def test_terminal_disposition_is_immutable(volume):
    rid = request_id()
    volume.acquire_hold(rid, "o", "acl_obligation")
    volume.record_disposition(rid, "Applying", now=NOW)
    volume.record_disposition(rid, "Applied", now=NOW)
    volume.record_disposition(rid, "Applied", now=NOW)
    with pytest.raises(ArtifactError, match="DISPOSITION_FINAL"):
        volume.record_disposition(rid, "Superseded", now=NOW)
    with pytest.raises(ArtifactError, match="DISPOSITION_UNKNOWN"):
        volume.record_disposition(rid, "Deleted", now=NOW)


def test_disposition_requires_existing_control(volume):
    with pytest.raises(ArtifactError, match="NAMESPACE_MISSING"):
        volume.record_disposition(request_id(), "Applied", now=NOW)


@pytest.mark.parametrize(
    "disposition",
    [None, "Applying", "RecoveryRequired", "OutcomeUnknown"],
)
def test_sweep_retains_non_terminal_or_unknown_disposition(volume, disposition, caplog):
    rid = request_id()
    volume.stage_input(rid, PDF, holder_id="o")
    volume.release_hold(rid, "o")
    if disposition:
        volume.record_disposition(rid, disposition, now=NOW - GRACE * 2)
    [result] = volume.sweep(now=NOW, grace=GRACE, guard=JOURNAL_TERMINAL)
    assert (result.request_id, result.outcome) == (rid, "retained")
    assert result.reason == "DISPOSITION_NOT_TERMINAL"
    assert (volume.root / "ocr" / rid).exists()
    assert "retained" in caplog.text


def test_sweep_retains_within_grace(volume):
    rid = request_id()
    volume.stage_input(rid, PDF, holder_id="o")
    volume.release_hold(rid, "o")
    terminal(volume, rid, when=NOW - timedelta(hours=1))
    [result] = volume.sweep(now=NOW, grace=GRACE, guard=JOURNAL_TERMINAL)
    assert (result.outcome, result.reason) == ("retained", "RECOVERY_GRACE")


def test_sweep_quarantines_unreleased_hold_after_grace(volume):
    rid = request_id()
    volume.stage_input(rid, PDF, holder_id="o")
    volume.release_hold(rid, "o")
    service_hold(volume, rid, "svc-processing", "service_processing")
    terminal(volume, rid)
    [result] = volume.sweep(now=NOW, grace=GRACE, guard=JOURNAL_TERMINAL)
    assert (result.outcome, result.reason) == ("quarantined", "UNRELEASED_HOLD")
    assert (volume.root / "ocr" / rid).exists()
    assert volume.inspect(rid)["quarantined"] is True
    # Quarantine is sticky until an operator releases the dead holder.
    volume.release_hold(rid, "svc-processing")
    [again] = volume.sweep(now=NOW, grace=GRACE, guard=JOURNAL_TERMINAL)
    assert (again.outcome, again.reason) == ("retained", "QUARANTINED")


def test_sweep_deletes_only_terminal_released_namespaces(volume, tmp_path):
    rid = request_id()
    volume.stage_input(rid, PDF, holder_id="o")
    service_output(volume, rid, "working_archive", PDF)
    service_hold(volume, rid, "svc", "service_producer", released=True)
    volume.release_hold(rid, "o")
    terminal(volume, rid, "FailedNoApplication")
    canonical = tmp_path / "canonical.pdf"
    canonical.write_bytes(PDF)
    [result] = volume.sweep(now=NOW, grace=GRACE, guard=JOURNAL_TERMINAL)
    assert (result.outcome, result.reason) == ("deleted", None)
    assert not (volume.root / "ocr" / rid).exists()
    assert not (volume.root / "ocr-control" / rid).exists()
    assert canonical.read_bytes() == PDF
    assert volume.sweep(now=NOW, grace=GRACE, guard=JOURNAL_TERMINAL) == []


def test_sweep_retains_blobs_without_control(volume):
    rid = request_id()
    service_output(volume, rid, "text", b"orphan")
    [result] = volume.sweep(now=NOW, grace=GRACE, guard=JOURNAL_TERMINAL)
    assert (result.outcome, result.reason) == ("retained", "CONTROL_MISSING")
    assert (volume.root / "ocr" / rid).exists()


def test_sweep_backs_off_when_hold_wins_close_race(volume, monkeypatch):
    rid = request_id()
    volume.stage_input(rid, PDF, holder_id="o")
    volume.release_hold(rid, "o")
    terminal(volume, rid)
    original = volume._close

    def racing_close(request):
        original(request)
        service_hold(volume, rid, "late", "service_processing")

    monkeypatch.setattr(volume, "_close", racing_close)
    [result] = volume.sweep(now=NOW, grace=GRACE, guard=JOURNAL_TERMINAL)
    assert (result.outcome, result.reason) == ("retained", "HOLD_RACE")
    assert (volume.root / "ocr" / rid).exists()
    assert not (volume.root / "ocr-control" / rid / "closed").exists()


def test_sweep_resumes_interrupted_deletion(volume, monkeypatch):
    rid = request_id()
    volume.stage_input(rid, PDF, holder_id="o")
    service_output(volume, rid, "text", b"abc")
    volume.release_hold(rid, "o")
    terminal(volume, rid)

    def crash(path):
        raise OSError("simulated crash")

    monkeypatch.setattr("documents.ocr_artifacts.shutil.rmtree", crash)
    with pytest.raises(OSError):
        volume.sweep(now=NOW, grace=GRACE, guard=JOURNAL_TERMINAL)
    assert (volume.root / "ocr-control" / rid / "closed").exists()
    monkeypatch.undo()
    [result] = volume.sweep(now=NOW, grace=GRACE, guard=JOURNAL_TERMINAL)
    assert result.outcome == "deleted"


# ocr_reconcile lease subset --------------------------------------------------


@pytest.mark.django_db
def test_reconcile_inspect_release_and_sweep(volume, settings):
    rid = request_id()
    volume.stage_input(rid, PDF, holder_id="o")
    root = str(volume.root)
    out = StringIO()
    call_command("ocr_reconcile", "inspect", rid, "--root", root, stdout=out)
    assert json.loads(out.getvalue())["holds"]["o"]["released"] is False
    call_command(
        "ocr_reconcile",
        "release",
        rid,
        "o",
        "--root",
        root,
        stdout=StringIO(),
    )
    # The command uses the real clock, so the disposition must predate any plausible grace.
    terminal(volume, rid, when=datetime(2000, 1, 1, tzinfo=UTC))
    out = StringIO()
    call_command(
        "ocr_reconcile",
        "sweep",
        "--root",
        root,
        "--grace-seconds",
        str(int(GRACE.total_seconds())),
        stdout=out,
    )
    # Not registered in the I3 journal: the command must not delete it.
    assert json.loads(out.getvalue()) == [
        {"request_id": rid, "outcome": "retained", "reason": "JOURNAL_MISSING"},
    ]


def test_reconcile_requires_explicit_root_and_grace(tmp_path):
    with pytest.raises(CommandError):
        call_command("ocr_reconcile", "sweep", "--root", str(tmp_path))
    with pytest.raises(CommandError, match="ARTIFACT_ROOT"):
        call_command(
            "ocr_reconcile",
            "sweep",
            "--root",
            "relative/path",
            "--grace-seconds",
            "1",
        )


def test_volume_root_must_be_absolute_existing_directory(tmp_path):
    with pytest.raises(ArtifactError, match="ARTIFACT_ROOT"):
        ArtifactVolume(tmp_path / "missing")
    assert ArtifactVolume(tmp_path).root.is_absolute()


# Remaining decision branches -------------------------------------------------


def test_released_hold_can_be_reacquired_by_same_holder(volume):
    rid = request_id()
    volume.acquire_hold(rid, "svc", "acl_transfer")
    volume.release_hold(rid, "svc")
    volume.acquire_hold(rid, "svc", "acl_transfer")
    assert volume.inspect(rid)["holds"]["svc"]["released"] is False


def test_inspect_unknown_namespace_and_ignores_temporary_files(volume):
    rid = request_id()
    assert volume.inspect(rid)["holds"] == {}
    volume.acquire_hold(rid, "o", "acl_obligation")
    (volume.root / "ocr-control" / rid / "holds" / ".o.json.x.tmp.json").write_text("{")
    assert list(volume.inspect(rid)["holds"]) == ["o"]


@pytest.mark.parametrize(
    "change",
    [{"byte_length": True}, {"byte_length": "3"}, {"digest": "ABC"}],
)
def test_materialize_rejects_malformed_descriptor_fields(volume, tmp_path, change):
    rid = request_id()
    ref = {**service_output(volume, rid, "text", b"abc"), **change}
    volume.acquire_hold(rid, "t", "acl_transfer")
    with pytest.raises(ArtifactError, match="ARTIFACT_SHAPE"):
        volume.materialize(rid, ref, "t", tmp_path, max_bytes=10)


def test_materialize_rejects_truncated_utf8_and_non_regular_file(volume, tmp_path):
    rid = request_id()
    volume.acquire_hold(rid, "t", "acl_transfer")
    ref = service_output(volume, rid, "text", "a€".encode()[:-1])
    with pytest.raises(ArtifactError, match="TEXT_ENCODING"):
        volume.materialize(rid, ref, "t", tmp_path / "a", max_bytes=10)
    other = service_output(volume, rid, "text", b"")
    blob = volume.root / "ocr" / rid / "text" / other["artifact_id"]
    blob.unlink()
    blob.mkdir()
    with pytest.raises(ArtifactError, match="ARTIFACT_MISSING"):
        volume.materialize(rid, other, "t", tmp_path / "b", max_bytes=10)


def test_materialize_detects_growth_after_size_check(volume, tmp_path, monkeypatch):
    rid = request_id()
    volume.acquire_hold(rid, "t", "acl_transfer")
    ref = service_output(volume, rid, "text", b"abc")
    blob = volume.root / "ocr" / rid / "text" / ref["artifact_id"]
    real_fstat = os.fstat

    def grow_after_stat(fd):
        result = real_fstat(fd)
        blob.write_bytes(b"abcd")
        return result

    monkeypatch.setattr("documents.ocr_artifacts.os.fstat", grow_after_stat)
    with pytest.raises(ArtifactError, match="ARTIFACT_INTEGRITY"):
        volume.materialize(rid, ref, "t", tmp_path / "local", max_bytes=10)
    assert list((tmp_path / "local").iterdir()) == []


def test_disposition_requires_timezone_aware_clock(volume):
    rid = request_id()
    volume.acquire_hold(rid, "o", "acl_obligation")
    with pytest.raises(ValueError, match="timezone"):
        volume.record_disposition(rid, "Applied", now=datetime(2026, 1, 1))


def test_sweep_reopens_closed_namespace_with_leftover_hold(volume):
    rid = request_id()
    volume.stage_input(rid, PDF, holder_id="o")
    terminal(volume, rid)
    (volume.root / "ocr-control" / rid / "closed").touch()
    [result] = volume.sweep(now=NOW, grace=GRACE, guard=JOURNAL_TERMINAL)
    assert (result.outcome, result.reason) == ("retained", "HOLD_RACE")
    assert not (volume.root / "ocr-control" / rid / "closed").exists()


def test_sweep_finishes_when_blobs_already_removed(volume):
    rid = request_id()
    volume.acquire_hold(rid, "o", "acl_obligation")
    volume.release_hold(rid, "o")
    terminal(volume, rid, "Superseded")
    [result] = volume.sweep(now=NOW, grace=GRACE, guard=JOURNAL_TERMINAL)
    assert result.outcome == "deleted"


def test_reconcile_rejects_negative_grace(tmp_path):
    with pytest.raises(CommandError, match="negative"):
        call_command(
            "ocr_reconcile",
            "sweep",
            "--root",
            str(tmp_path),
            "--grace-seconds",
            "-1",
        )


# D11 storage-grant layout (owner direction: file-permission grants) -----------


def test_namespaces_are_created_with_grant_modes(volume):
    rid = request_id()
    volume.stage_input(rid, PDF, holder_id="acl-obligation")

    def mode(*parts):
        return stat.S_IMODE((volume.root.joinpath(*parts)).stat().st_mode)

    assert mode("ocr") == 0o750
    assert mode("ocr", rid) == 0o1770
    assert mode("ocr", rid, "processing_input") == 0o750
    assert mode("ocr-control") == 0o750
    assert mode("ocr-control", rid) == 0o750
    assert mode("ocr-control", rid, "holds") == 0o1770
    assert mode("ocr-control", rid, "holds", "acl-obligation.json") == 0o640


def test_grant_modes_ignore_restrictive_umask(volume):
    old = os.umask(0o077)
    try:
        rid = request_id()
        volume.acquire_hold(rid, "o", "acl_obligation")
    finally:
        os.umask(old)
    holds = volume.root / "ocr-control" / rid / "holds"
    assert stat.S_IMODE(holds.stat().st_mode) == 0o1770
