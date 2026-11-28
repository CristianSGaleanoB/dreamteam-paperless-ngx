#!/usr/bin/env python3
"""Plan a project rename, or explicitly switch only backed-up local metadata.

Never stops, creates, removes or renames Docker resources. Existing volumes,
networks, private inputs and immutable image identities stay in place.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import deployment
from operation_lock import locked


def atomic_write(path, content):
    descriptor, name = tempfile.mkstemp(
        prefix="." + path.name + ".migration-",
        dir=path.parent,
    )
    try:
        with os.fdopen(descriptor, "wb") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        Path(name).replace(path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if Path(name).exists():
            Path(name).unlink()


def stopped(dev, projects):
    for project in set(projects):
        if dev.docker(
            "docker",
            "ps",
            "-q",
            "--filter",
            "label=com.docker.compose.project=" + project,
        ).strip():
            raise RuntimeError(
                "Stop both old and new projects before changing metadata; no resource was changed",
            )


def verify_resources(dev, project):
    for kind, names in (
        ("volume", dev.RESOURCE_VOLUMES),
        ("network", dev.RESOURCE_NETWORKS),
    ):
        for name in names:
            resource = project + "_" + name
            values = json.loads(dev.docker("docker", kind, "inspect", resource))
            labels = values[0].get("Labels") or {}
            if (
                labels.get("com.sd6.state") != str(dev.STATE)
                or labels.get("com.docker.compose.project") != project
            ):
                raise RuntimeError(
                    "Retained resource ownership mismatch; refusing adoption",
                )


def verify_writers(dev, project, allowed_project=None):
    for name in dev.RESOURCE_VOLUMES:
        ids = (
            dev.docker(
                "docker",
                "ps",
                "-q",
                "--filter",
                "volume=" + project + "_" + name,
            )
            .decode()
            .split()
        )
        for identifier in ids:
            if allowed_project is None:
                raise RuntimeError(
                    "A retained volume has a running consumer; stop it before migration",
                )
            labels = json.loads(
                dev.docker(
                    "docker",
                    "inspect",
                    "--format",
                    "{{json .Config.Labels}}",
                    identifier,
                ),
            )
            if labels.get("com.docker.compose.project") != allowed_project:
                raise RuntimeError(
                    "Another project is using a retained volume; refusing concurrent writers",
                )


@contextmanager
def paired_guard(dev):
    peer_state = None
    if (
        getattr(dev, "COMPONENT", None) == "paperless"
        and (dev.STATE / "integration.json").is_file()
    ):
        peer_state = Path(
            json.loads((dev.STATE / "integration.json").read_text())["ocr_state"],
        )
    elif getattr(dev, "COMPONENT", None) == "ocr":
        from provider_selection import paperless_integration

        peer = paperless_integration(dev)
        if peer is not None:
            peer_state = peer.STATE
    if peer_state is None:
        yield
        return
    with locked(peer_state):
        record = json.loads((peer_state / "ready.json").read_text())
        stopped(dev, (record["project"],))
        yield


def migrate(dev, target, *, apply=False):
    dev.check()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]+", target) or target == dev.PROJECT:
        raise RuntimeError("Choose a valid, different target project")
    journal = dev.STATE / "project-migration.json"
    if journal.exists() or journal.is_symlink():
        raise RuntimeError(
            "An earlier project migration record exists; review it before another migration",
        )
    if (dev.STATE / "provider-transition.json").exists():
        raise RuntimeError(
            "Resolve the retained provider transition before a project migration",
        )
    resources = dev.RESOURCE_PROJECT
    verify_resources(dev, resources)
    # Refuse target resources even when stopped: never adopt a second installation.
    for kind in ("container", "volume", "network"):
        if dev.docker(
            "docker",
            kind,
            "ls",
            "-q",
            "--filter",
            "label=com.docker.compose.project=" + target,
        ).strip():
            raise RuntimeError(
                "Target project already has resources; choose another identity",
            )
    print("Project:", dev.PROJECT, "->", target)  # noqa: T201
    print("Preserve physical volumes, networks and image namespace:", resources)  # noqa: T201
    print("Volumes:", ", ".join(resources + "_" + n for n in dev.RESOURCE_VOLUMES))  # noqa: T201
    if not apply:
        print(  # noqa: T201
            "PLAN ONLY. No metadata/resource changed. Stop both stacks and review backups before --apply.",
        )
        return
    stopped(dev, (dev.PROJECT, target))
    verify_writers(dev, resources)
    snapshot = dev.STATE / "project-migration-backup"
    snapshot.mkdir(mode=0o700)
    names = ["ready.json", "retained-resources.env"]
    if (dev.STATE / "connector.json").exists():
        names.append("connector.json")
    originals = {}
    for name in names:
        path = dev.STATE / name
        if path.exists():
            content = path.read_bytes()
            atomic_write(snapshot / name, content)
            originals[name] = hashlib.sha256(content).hexdigest()
        else:
            originals[name] = None
    record = dict(
        version=1,
        source=dev.PROJECT,
        target=target,
        phase="pending",
        originals=originals,
    )
    atomic_write(journal, (json.dumps(record, indent=2) + "\n").encode())
    ready = json.loads((dev.STATE / "ready.json").read_text())
    retained = (
        "SD6_RETAINED_PROJECT='"
        + resources
        + "'\nSD6_IMAGE_PROJECT='"
        + resources
        + "'\n"
    ).encode()
    atomic_write(dev.STATE / "retained-resources.env", retained)
    ready.update(project=target, retained_project=resources)
    ready["files"]["retained-resources.env"] = hashlib.sha256(retained).hexdigest()
    if "connector.json" in names:
        connector = json.loads((dev.STATE / "connector.json").read_text())
        connector.update(project=target, network_project=resources)
        content = (json.dumps(connector, indent=2) + "\n").encode()
        atomic_write(dev.STATE / "connector.json", content)
        ready["files"]["connector.json"] = hashlib.sha256(content).hexdigest()
    atomic_write(
        dev.STATE / "ready.json",
        (json.dumps(ready, indent=2) + "\n").encode(),
    )
    record["phase"] = "applied"
    atomic_write(journal, (json.dumps(record, indent=2) + "\n").encode())
    print(  # noqa: T201
        "Metadata switched; Docker migration NOT started. Refresh optional Paperless integration, validate, then start explicitly.",
    )


def rollback(dev):
    journal = dev.STATE / "project-migration.json"
    if journal.is_symlink() or not journal.is_file() or journal.stat().st_mode & 0o077:
        raise RuntimeError("Private migration journal unavailable")
    record = json.loads(journal.read_text())
    if record.get("phase") not in ("pending", "applied", "restoring"):
        raise RuntimeError("Migration is not pending/applied")
    stopped(dev, (record["source"], record["target"]))
    verify_writers(dev, dev.RESOURCE_PROJECT)
    snapshot = dev.STATE / "project-migration-backup"
    if (
        snapshot.is_symlink()
        or snapshot.stat().st_uid != os.getuid()
        or snapshot.stat().st_mode & 0o077
    ):
        raise RuntimeError("Migration snapshot ownership/permissions require review")
    originals = record["originals"]
    if "ready.json" not in originals or set(originals) - {
        "ready.json",
        "connector.json",
        "retained-resources.env",
    }:
        raise RuntimeError("Invalid migration snapshot inventory")
    for name, digest in originals.items():
        path = snapshot / name
        if digest and (
            path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != digest
        ):
            raise RuntimeError("Migration snapshot integrity mismatch")
    record["phase"] = "restoring"
    atomic_write(journal, (json.dumps(record, indent=2) + "\n").encode())
    for name, digest in originals.items():
        if digest:
            atomic_write(dev.STATE / name, (snapshot / name).read_bytes())
        elif name == "retained-resources.env":
            (dev.STATE / name).unlink(missing_ok=True)
    record["phase"] = "rolled-back"
    atomic_write(journal, (json.dumps(record, indent=2) + "\n").encode())
    print(  # noqa: T201
        "Original metadata restored. Docker resources unchanged; refresh integration before explicitly starting the old projects.",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--to")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--rollback", action="store_true")
    args = parser.parse_args()
    if not (
        (args.rollback and not args.to and not args.apply)
        or (args.to and not args.rollback)
    ):
        parser.error("Use --to PROJECT [--apply], or --rollback")
    if not args.apply and not args.rollback:
        migrate(deployment, args.to)
        return
    state = deployment.STATE
    if state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
        raise RuntimeError("Private state ownership/permissions require review")
    descriptor = os.open(
        state / "project-migration.lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with paired_guard(deployment):
            if args.rollback:
                rollback(deployment)
            else:
                migrate(deployment, args.to, apply=True)
    finally:
        os.close(descriptor)


if __name__ == "__main__":
    try:
        with locked(deployment.STATE, deployment.REPO):
            main()
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print(  # noqa: T201
            "FAILED:",
            str(error)
            if isinstance(error, RuntimeError)
            else "Migration metadata incomplete; private output suppressed",
            file=sys.stderr,
        )
        sys.exit(1)
