"""Fence existing-document continuations and prove a prior process stopped.

Process evidence includes host, boot, PID namespace and process start identity.
Unknown or foreign-host evidence is not proof of inactivity and cannot authorize
a second continuation.
"""

from pathlib import Path
from uuid import UUID
from uuid import uuid4

from django.db import transaction

from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination import process_identity
from documents.ocr_coordination_models import OcrApplication


def own_continuation(request_id):
    """Acquire a durable waiter token only for a ready or pending application with no unresolved prior continuation.

    Args:
        request_id: Stable request identity retained across publication, receipt and recovery.
    """
    application = OcrApplication.objects.get(pk=request_id)
    with transaction.atomic():
        CoordinationStore()._targets([application.target_id])
        application = OcrApplication.objects.select_for_update().get(pk=request_id)
        if application.state not in {"waiting", "outcome_unknown", "ready"}:
            raise CoordinationConflict("I7_APPLICATION_NOT_READY")
        prior = application.evidence.get("waiter")
        if prior is not None and prior.get("phase") != "retry_authorized":
            raise CoordinationConflict("I7_CONTINUATION_ALREADY_OWNED")
        token = str(uuid4())
        application.evidence = {
            **application.evidence,
            "waiter": {
                "token": token,
                "phase": "active",
                "process": process_identity(),
            },
        }
        application.save(update_fields=["evidence"])
        return token


def close_continuation(request_id, token):
    """Close only the matching waiter and retain waiting work as outcome_unknown when it exits.

    Args:
        request_id: Stable request identity retained across publication, receipt and recovery.
        token: Current mutation/continuation ownership token.
    """
    application = OcrApplication.objects.get(pk=request_id)
    with transaction.atomic():
        CoordinationStore()._targets([application.target_id])
        application = OcrApplication.objects.select_for_update().get(pk=request_id)
        waiter = application.evidence.get("waiter", {})
        if waiter.get("token") != token:
            raise CoordinationConflict("I7_CONTINUATION_OWNER_MISMATCH")
        application.evidence = {
            **application.evidence,
            "waiter": {
                **waiter,
                "phase": "complete" if application.state == "applied" else "exited",
            },
        }
        if application.state == "waiting":
            application.state = "outcome_unknown"
        application.save(update_fields=["evidence", "state"])


def proven_stopped(process):
    """Prove a same-host owner stopped using boot, PID namespace and process-start evidence; uncertainty returns False.

    Args:
        process: Recorded Linux host/boot/PID-namespace/process-start evidence.
    """
    if (
        not isinstance(process, dict)
        or type(process.get("pid")) is not int
        or process["pid"] <= 0
        or not isinstance(process.get("start"), str)
        or not process["start"].isascii()
        or not process["start"].isdecimal()
        or not all(
            isinstance(process.get(name), str) and process[name]
            for name in ("host", "pid_namespace", "boot_id")
        )
    ):
        return False
    try:
        if str(UUID(process["boot_id"])) != process["boot_id"]:
            return False
    except ValueError:
        return False
    current = process_identity()
    if process.get("host") != current["host"]:
        return False
    if process.get("boot_id") != current["boot_id"]:
        return True
    if process.get("pid_namespace") != current["pid_namespace"]:
        return False
    path = Path("/proc") / str(int(process["pid"])) / "stat"
    try:
        start = path.read_text().rsplit(")", 1)[1].split()[19]
    except FileNotFoundError:
        return True
    return start != process.get("start")


def authorize_pre_application_retry(request_id):
    """Permit a new waiter only when the target is current, unowned and the previous process is proven stopped.

    Args:
        request_id: Stable request identity retained across publication, receipt and recovery.
    """
    application = OcrApplication.objects.get(pk=request_id)
    with transaction.atomic():
        target = CoordinationStore()._targets([application.target_id])[0]
        application = OcrApplication.objects.select_for_update().get(pk=request_id)
        waiter = application.evidence.get("waiter", {})
        if (
            target.owner_token is not None
            or target.generation != application.generation
            or application.state not in {"waiting", "outcome_unknown", "ready"}
            or not waiter
            or not proven_stopped(waiter["process"])
        ):
            raise CoordinationConflict("I7_RETRY_STOPPED_OWNER_EVIDENCE_REQUIRED")
        application.evidence = {
            **application.evidence,
            "waiter": {
                **waiter,
                "phase": "retry_authorized",
                "stopped_verified_by": process_identity(),
            },
        }
        application.save(update_fields=["evidence"])
