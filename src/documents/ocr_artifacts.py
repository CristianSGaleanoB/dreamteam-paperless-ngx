"""I4 shared-volume artifact staging, holds, verified materialization and cleanup.

Owner decision D07 (2026-11-05, local/disposable scope): artifacts live on an
infrastructure-local shared volume; minimal holds only. Layout mirrors the G2 keys:

    <root>/ocr/<request_id>/<role>/<artifact_id>       immutable blobs
    <root>/ocr-control/<request_id>/holds/<holder>.json  one file per holder
    <root>/ocr-control/<request_id>/disposition.json     ACL-only, after journal commit
    <root>/ocr-control/<request_id>/closed|quarantined   sweeper markers

Each holder rewrites only its own hold file, so no multi-writer compare-and-swap is
needed. Renewable expiring leases, storage tokens and a separate sweeper deployment
remain deferred (G2/D11). Canonical document files are never inside this root.
"""

import codecs
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from pathlib import Path

logger = logging.getLogger("paperless.ocr_artifacts")

# Bounds and media types follow g5.v2.schema.json input/archive/text artifact definitions.
MAX_INPUT_BYTES = 10_485_760
OUTPUT_ROLES = {"working_archive": ("application/pdf", 1), "text": ("text/plain", 0)}
ARTIFACT_KEYS = frozenset(
    {"artifact_id", "role", "media_type", "byte_length", "digest"},
)
HOLD_ROLES = frozenset(
    {"acl_obligation", "acl_transfer", "service_processing", "service_producer"},
)
TERMINAL_DISPOSITIONS = frozenset(
    {"Applied", "CompareFinished", "FailedNoApplication", "Superseded"},
)
DISPOSITIONS = TERMINAL_DISPOSITIONS | {
    "Applying",
    "RecoveryRequired",
    "OutcomeUnknown",
}

_UUID = re.compile(r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_HOLDER = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,127}\Z")
_DIGEST = re.compile(r"\A[0-9a-f]{64}\Z")
_PDF_MAGIC = b"%PDF-"
_CHUNK = 1024 * 1024


class ArtifactError(Exception):
    """Safe, stable failure code; never carries paths or document bytes."""

    def __init__(self, code: str):
        """Retain only the stable artifact failure code.

        Args:
            code: Stable safe failure classification or observed redirect status.
        """
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SweepResult:
    """Describe one request namespace as deleted, retained or quarantined with a safe reason."""

    request_id: str
    outcome: str  # deleted | retained | quarantined
    reason: str | None


def _identity(value, pattern) -> str:
    """Require the bounded canonical path identity before constructing artifact/control paths.

    Args:
        value: Value whose exact supported shape is checked or serialized.
        pattern: Closed identity pattern for safe path construction.
    """
    if not isinstance(value, str) or not pattern.match(value):
        raise ArtifactError("ARTIFACT_IDENTITY")
    return value


def _fsync_dir(path: Path) -> None:
    """Durably flush parent-directory entry changes using an owned Linux directory descriptor.

    Args:
        path: Private original, canonical or checkpoint file path.
    """
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_file(path: Path, data: bytes, *, exclusive: bool, mode: int = 0o640) -> None:
    """Durably writes beside the target, then links (exclusive) or replaces it.

    Args:
        path: Private original, canonical or checkpoint file path.
        data: Bytes serialized/written under the finite boundary.
        exclusive: Whether existing final content must be preserved rather than overwritten.
        mode: Explicit Unix permissions applied before durable publication.
    """
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.chmod(mode)
        if exclusive:
            os.link(tmp, path)
        else:
            tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    _fsync_dir(path.parent)


def _json(data) -> bytes:
    """Serialize stable compact artifact control JSON bytes.

    Args:
        data: Bytes serialized/written under the finite boundary.
    """
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


# D11 file-permission grants (owner direction, I4). The service shares the group:
# 0750 lets it traverse/read only; sticky 1770 lets each identity add entries without
# deleting or replacing entries owned by the other.
_SHARED = 0o750
_STICKY_SHARED = 0o1770


def _ensure_dir(path: Path, mode: int) -> None:
    """Creates one directory with an explicit mode (independent of umask).

    Args:
        path: Private original, canonical or checkpoint file path.
        mode: Explicit Unix permissions applied before durable publication.
    """
    try:
        path.mkdir()
    except FileExistsError:
        return
    path.chmod(mode)


class ArtifactVolume:
    """Own legacy artifact namespaces, staged input, obligation holds and proof-gated cleanup."""

    def __init__(self, root: Path | str):
        """Require an existing absolute shared artifact root without creating runtime storage implicitly.

        Args:
            root: Existing absolute shared artifact-volume root.
        """
        root = Path(root)
        if not root.is_absolute() or not root.is_dir():
            raise ArtifactError("ARTIFACT_ROOT")
        self.root = root

    # Paths -------------------------------------------------------------------

    def _blobs(self, request_id: str) -> Path:
        """Build the canonical request blob-directory path.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        return self.root / "ocr" / _identity(request_id, _UUID)

    def _control(self, request_id: str) -> Path:
        """Build the canonical request control-directory path.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        return self.root / "ocr-control" / _identity(request_id, _UUID)

    def _ensure_control(self, request_id: str) -> Path:
        """Create only the legacy-owned control/hold directories with the shared permission policy.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        control = self._control(request_id)
        _ensure_dir(control.parent, _SHARED)
        _ensure_dir(control, _SHARED)
        _ensure_dir(control / "holds", _STICKY_SHARED)
        return control

    def _hold_path(self, request_id: str, holder_id: str) -> Path:
        """Validate the caller hold identity before forming its control-file path.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            holder_id: Caller-owned artifact hold identity.
        """
        holder_id = _identity(holder_id, _HOLDER)
        return self._control(request_id) / "holds" / f"{holder_id}.json"

    # Holds -------------------------------------------------------------------

    def _holds(self, request_id: str) -> dict:
        """Read the visible caller-owned hold records for this namespace.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        folder = self._control(request_id) / "holds"
        if not folder.is_dir():
            return {}
        holds = {}
        for path in sorted(folder.glob("*.json")):
            if path.name.startswith("."):
                continue
            value = json.loads(path.read_bytes())
            holds[path.stem] = {"role": value["role"], "released": value["released"]}
        return holds

    def _set_hold(self, path: Path, role: str, *, released: bool, exclusive: bool):
        """Durably publish one caller-owned role/release record.

        Args:
            path: Private original, canonical or checkpoint file path.
            role: Exact shared artifact or hold role.
            released: Whether this hold has completed its obligation.
            exclusive: Whether existing final content must be preserved rather than overwritten.
        """
        data = _json({"holder_id": path.stem, "role": role, "released": released})
        _write_file(path, data, exclusive=exclusive)

    def acquire_hold(self, request_id: str, holder_id: str, role: str) -> None:
        """Creates the control namespace if needed (ACL side) and an unreleased hold.

        The hold is written before the closed marker is checked, and the sweeper closes
        before rechecking holds, so at least one side always observes the other.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            holder_id: Caller-owned artifact hold identity.
            role: Exact shared artifact or hold role.
        """
        path = self._hold_path(request_id, holder_id)
        if role not in HOLD_ROLES:
            raise ArtifactError("HOLD_ROLE")
        self._ensure_control(request_id)
        try:
            self._set_hold(path, role, released=False, exclusive=True)
        except FileExistsError:
            existing = json.loads(path.read_bytes())
            if existing["role"] != role:
                raise ArtifactError("HOLD_CONFLICT") from None
            if existing["released"]:
                self._set_hold(path, role, released=False, exclusive=False)
        if (self._control(request_id) / "closed").exists():
            self._set_hold(path, role, released=True, exclusive=False)
            raise ArtifactError("NAMESPACE_CLOSED")

    def release_hold(self, request_id: str, holder_id: str) -> None:
        """Mark a known caller hold released without deleting artifact bytes.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            holder_id: Caller-owned artifact hold identity.
        """
        path = self._hold_path(request_id, holder_id)
        try:
            existing = json.loads(path.read_bytes())
        except FileNotFoundError:
            raise ArtifactError("HOLD_UNKNOWN") from None
        if not existing["released"]:
            self._set_hold(path, existing["role"], released=True, exclusive=False)

    def _live_hold(self, request_id: str, holder_id: str) -> bool:
        """Report whether a known hold remains unreleased.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            holder_id: Caller-owned artifact hold identity.
        """
        try:
            return not json.loads(self._hold_path(request_id, holder_id).read_bytes())[
                "released"
            ]
        except FileNotFoundError:
            return False

    # Staging -----------------------------------------------------------------

    def stage_input(
        self,
        request_id: str,
        content: bytes,
        *,
        holder_id: str,
        maximum_input_bytes: int = MAX_INPUT_BYTES,
        media_type: str = "application/pdf",
        profile: str = "general-document",
    ) -> dict:
        """Stages immutable processing input under an ACL obligation hold.

        Returns a role/media/length/digest descriptor for ``DocumentReceived``.
        Frozen profiles retain their original bounds; document profiles validate
        their declared source media and explicit General byte limit.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            content: Original bytes staged under their immutable input digest.
            holder_id: Caller-owned artifact hold identity.
            maximum_input_bytes: Finite source byte limit selected by the admitted profile.
            media_type: Original declared source media identity used by the saved route.
            profile: Explicit immutable source capability profile, or current new-admission profile when omitted.
        """
        _identity(request_id, _UUID)
        if (
            type(maximum_input_bytes) is not int
            or not 1 <= maximum_input_bytes <= 2_147_483_647
        ):
            raise ArtifactError("ARTIFACT_SIZE")
        if not 1 <= len(content) <= maximum_input_bytes:
            raise ArtifactError("ARTIFACT_SIZE")
        if media_type == "application/pdf":
            if not content.startswith(_PDF_MAGIC):
                raise ArtifactError("ARTIFACT_MEDIA")
        else:
            import magic

            from documents import ocr_general

            if (
                media_type not in ocr_general.input_media_types(profile=profile)
                or magic.from_buffer(content, mime=True) != media_type
            ):
                raise ArtifactError("ARTIFACT_MEDIA")
        self.acquire_hold(request_id, holder_id, "acl_obligation")
        artifact_id = str(uuid.uuid4())
        blobs = self._blobs(request_id)
        _ensure_dir(blobs.parent, _SHARED)
        _ensure_dir(blobs, _STICKY_SHARED)
        folder = blobs / "processing_input"
        _ensure_dir(folder, _SHARED)
        _write_file(folder / artifact_id, content, exclusive=True, mode=0o440)
        return {
            "artifact_id": artifact_id,
            "role": "processing_input",
            "media_type": media_type,
            "byte_length": len(content),
            "digest": hashlib.sha256(content).hexdigest(),
        }

    # Materialization ---------------------------------------------------------

    @staticmethod
    def _validate_output_descriptor(artifact, max_bytes: int) -> tuple[str, str]:
        """Require the exact output descriptor, role/media identity and finite declared length.

        Args:
            artifact: Immutable role/media/length/digest descriptor.
            max_bytes: Finite maximum artifact length.
        """
        if not isinstance(artifact, dict) or set(artifact) != ARTIFACT_KEYS:
            raise ArtifactError("ARTIFACT_SHAPE")
        length, digest = artifact["byte_length"], artifact["digest"]
        if (
            type(length) is not int
            or not isinstance(digest, str)
            or not _DIGEST.match(digest)
        ):
            raise ArtifactError("ARTIFACT_SHAPE")
        artifact_id = _identity(artifact["artifact_id"], _UUID)
        role = artifact["role"]
        if role not in OUTPUT_ROLES:
            raise ArtifactError("ARTIFACT_ROLE")
        media_type, minimum = OUTPUT_ROLES[role]
        if artifact["media_type"] != media_type:
            raise ArtifactError("ARTIFACT_MEDIA")
        if not minimum <= length <= max_bytes:
            raise ArtifactError("ARTIFACT_SIZE")
        return artifact_id, role

    def materialize(
        self,
        request_id: str,
        artifact: dict,
        holder_id: str,
        destination: Path,
        *,
        max_bytes: int,
    ) -> Path:
        """Copies a service output to an ACL-local file only after full verification.

        Only a complete, digest-verified file is ever visible under its final name; any
        earlier partial or final copy for the same artifact is discarded first.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            artifact: Immutable role/media/length/digest descriptor.
            holder_id: Caller-owned artifact hold identity.
            destination: Private directory receiving only a complete verified artifact.
            max_bytes: Finite maximum artifact length.
        """
        artifact_id, role = self._validate_output_descriptor(artifact, max_bytes)
        if not self._live_hold(request_id, holder_id):
            raise ArtifactError("HOLD_REQUIRED")
        source = self._blobs(request_id) / role / artifact_id
        try:
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            raise ArtifactError("ARTIFACT_MISSING") from None
        except OSError as error:
            if source.is_symlink():
                raise ArtifactError("ARTIFACT_LINK") from error
            raise
        # Checked on the raw descriptor: wrapping a directory descriptor would raise first.
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            raise ArtifactError("ARTIFACT_MISSING")
        destination.mkdir(parents=True, exist_ok=True)
        final = destination / artifact_id
        partial = destination / f".{artifact_id}.partial"
        partial.unlink(missing_ok=True)
        final.unlink(missing_ok=True)
        try:
            with os.fdopen(fd, "rb") as reader:
                if info.st_size != artifact["byte_length"]:
                    raise ArtifactError("ARTIFACT_INTEGRITY")
                self._copy_verified(reader, partial, artifact, role)
            partial.replace(final)
        finally:
            partial.unlink(missing_ok=True)
        _fsync_dir(destination)
        return final

    @staticmethod
    def _copy_verified(reader, partial: Path, artifact: dict, role: str) -> None:
        """Stream output to a private partial file and require exact digest/length plus text/PDF representation checks.

        Args:
            reader: Owned original artifact stream opened without following a link.
            partial: Private partial destination path that is never exposed as complete output.
            artifact: Immutable role/media/length/digest descriptor.
            role: Exact shared artifact or hold role.
        """
        sha = hashlib.sha256()
        decoder = (
            codecs.getincrementaldecoder("utf-8")("strict") if role == "text" else None
        )
        total = 0
        first = b""
        out = os.open(
            partial,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(out, "wb") as writer:
            while chunk := reader.read(_CHUNK):
                total += len(chunk)
                if total > artifact["byte_length"]:
                    raise ArtifactError("ARTIFACT_INTEGRITY")
                if len(first) < len(_PDF_MAGIC):
                    first += chunk[: len(_PDF_MAGIC) - len(first)]
                sha.update(chunk)
                writer.write(chunk)
                if decoder is not None:
                    try:
                        if "\0" in decoder.decode(chunk):
                            raise ArtifactError("TEXT_NUL")
                    except UnicodeDecodeError:
                        raise ArtifactError("TEXT_ENCODING") from None
            writer.flush()
            os.fsync(writer.fileno())
        if total != artifact["byte_length"] or sha.hexdigest() != artifact["digest"]:
            raise ArtifactError("ARTIFACT_INTEGRITY")
        if decoder is not None:
            try:
                decoder.decode(b"", final=True)
            except UnicodeDecodeError:
                raise ArtifactError("TEXT_ENCODING") from None
        elif not first.startswith(_PDF_MAGIC):
            raise ArtifactError("ARTIFACT_MEDIA")

    # Disposition ---------------------------------------------------------------

    def _disposition(self, request_id: str) -> dict | None:
        """Read the legacy-owned durable disposition marker or return None when absent.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        try:
            return json.loads(
                (self._control(request_id) / "disposition.json").read_bytes(),
            )
        except FileNotFoundError:
            return None

    def record_disposition(self, request_id: str, disposition: str, *, now: datetime):
        """Records the ACL disposition. Call only after the journal committed it.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            disposition: Explicit supported recovery disposition backed by phase evidence.
            now: Aware current clock observation, or injected equivalent for verification.
        """
        if disposition not in DISPOSITIONS:
            raise ArtifactError("DISPOSITION_UNKNOWN")
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        control = self._control(request_id)
        if not control.is_dir():
            raise ArtifactError("NAMESPACE_MISSING")
        current = self._disposition(request_id)
        if current and current["disposition"] in TERMINAL_DISPOSITIONS:
            if current["disposition"] == disposition:
                return
            raise ArtifactError("DISPOSITION_FINAL")
        data = _json({"disposition": disposition, "recorded_at": now.isoformat()})
        _write_file(control / "disposition.json", data, exclusive=False)

    def inspect(self, request_id: str) -> dict:
        """Return namespace disposition/hold/closure state without deleting or applying artifacts.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        control = self._control(request_id)
        disposition = self._disposition(request_id)
        return {
            "request_id": request_id,
            "disposition": disposition and disposition["disposition"],
            "holds": self._holds(request_id),
            "closed": (control / "closed").exists(),
            "quarantined": (control / "quarantined").exists(),
        }

    # Cleanup -------------------------------------------------------------------

    def _close(self, request_id: str) -> None:
        """Durably close namespace admission before the sweeper's final hold check.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        (self._control(request_id) / "closed").touch(exist_ok=True)
        _fsync_dir(self._control(request_id))

    def _unreleased(self, request_id: str) -> bool:
        """Require every known holder to be released before deletion.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        return any(not hold["released"] for hold in self._holds(request_id).values())

    def _known_requests(self) -> list[str]:
        """Enumerate only canonical request namespaces under the configured artifact root."""
        names = set()
        for parent in (self.root / "ocr", self.root / "ocr-control"):
            if parent.is_dir():
                names.update(p.name for p in parent.iterdir() if _UUID.match(p.name))
        return sorted(names)

    def sweep(
        self,
        *,
        now: datetime,
        grace: timedelta,
        guard: Callable[[str], str | None],
    ) -> list[SweepResult]:
        """Deletes staged/working namespaces only when the protocol proves them unused.

        Missing control, non-terminal or unknown disposition, recovery grace, a guard
        (journal) retention reason, quarantine and any unreleased hold all retain bytes.
        The guard is mandatory: control files alone never authorize deletion. Sweeps are
        serialized by an exclusive lock on the volume. Deletion errors propagate; a rerun
        resumes from the durable closed marker and never recreates blobs.

        Args:
            now: Aware current clock observation, or injected equivalent for verification.
            grace: Minimum terminal recovery retention interval.
            guard: Mandatory durable-journal retention predicate; None means positively terminal evidence.
        """
        results = []
        lock = os.open(self.root / ".sweep.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for request_id in self._known_requests():
                results.append(self._sweep_logged(request_id, now, grace, guard))
        finally:
            os.close(lock)
        return results

    def _sweep_logged(self, request_id, now, grace, guard) -> SweepResult:
        """Record the safe disposition of one guarded namespace sweep.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            now: Aware current clock observation, or injected equivalent for verification.
            grace: Minimum terminal recovery retention interval.
            guard: Mandatory durable-journal retention predicate; None means positively terminal evidence.
        """
        result = self._sweep_one(request_id, now, grace, guard)
        level = logging.INFO if result.outcome == "deleted" else logging.WARNING
        logger.log(
            level,
            "OCR artifact namespace %s %s (%s)",
            request_id,
            result.outcome,
            result.reason,
        )
        return result

    def _sweep_one(
        self,
        request_id: str,
        now: datetime,
        grace: timedelta,
        guard: Callable[[str], str | None],
    ) -> SweepResult:
        """Require terminal disposition, elapsed grace, journal proof and no active holds before deletion.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            now: Aware current clock observation, or injected equivalent for verification.
            grace: Minimum terminal recovery retention interval.
            guard: Mandatory durable-journal retention predicate; None means positively terminal evidence.
        """
        control = self._control(request_id)

        def keep(reason, outcome="retained"):
            """Return a retained/quarantined disposition without changing artifact bytes.

            Args:
                reason: Bounded safe hold/rejection classification.
                outcome: Observed send knowledge or guarded cleanup disposition.
            """
            return SweepResult(request_id, outcome, reason)

        if not control.is_dir():
            return keep("CONTROL_MISSING")
        if (control / "quarantined").exists():
            return keep("QUARANTINED")
        disposition = self._disposition(request_id)
        if not disposition or disposition["disposition"] not in TERMINAL_DISPOSITIONS:
            return keep("DISPOSITION_NOT_TERMINAL")
        if now < datetime.fromisoformat(disposition["recorded_at"]) + grace:
            return keep("RECOVERY_GRACE")
        # Before the hold check: an in-flight service legitimately holds bytes and must
        # not be quarantined.
        if reason := guard(request_id):
            return keep(reason)
        if self._unreleased(request_id):
            if (control / "closed").exists():
                (control / "closed").unlink()
                return keep("HOLD_RACE")
            (control / "quarantined").touch(exist_ok=True)
            return keep("UNRELEASED_HOLD", "quarantined")
        self._close(request_id)
        if self._unreleased(request_id):
            (control / "closed").unlink()
            return keep("HOLD_RACE")
        blobs = self._blobs(request_id)
        if blobs.exists():
            shutil.rmtree(blobs)
        shutil.rmtree(control)
        return SweepResult(request_id, "deleted", None)
