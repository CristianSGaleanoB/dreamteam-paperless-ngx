#!/usr/bin/env python3
import argparse
import base64
import json
import os
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

import deployment as dev


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError(
            "Unexpected Paperless redirect; credentials were not forwarded",
        )


def main():
    parser = argparse.ArgumentParser(
        description="Explicitly authorize one synthetic one-page Azure F0 upload through isolated Paperless; always pause submissions afterward.",
    )
    parser.add_argument(
        "--authorize-f0-single-page",
        action="store_true",
        required=True,
    )
    parser.parse_args()
    dev.config()
    dev.claim()
    if not dev.docker(*dev.compose("ps", "-q", "webserver")).strip():
        raise RuntimeError("Start the isolated Paperless cloud environment first")
    binding = json.loads((dev.STATE / "integration.json").read_text())
    if binding.get("provider") != "azure-document-intelligence":
        raise RuntimeError("The selected Paperless binding is not Azure")
    ocr = Path(binding["ocr_state"])
    if dev.read_ocr_binding(ocr)["provider"] != "azure-document-intelligence":
        raise RuntimeError("Authoritative OCR provider selection is not Azure")
    azure = dict(
        line.split("=", 1)
        for line in (ocr / "azure.env").read_text().splitlines()
        if "=" in line
    )
    if azure.get("CloudExecution__PricingTier", "").strip("'\"") != "F0":
        raise RuntimeError("This bounded test requires F0; no tier change is performed")
    if azure.get("CloudExecution__SubmissionPaused", "").strip("'\"") != "true":
        raise RuntimeError("Pause submissions before starting the bounded test")
    login = dict(
        line.split(": ", 1)
        for line in (dev.STATE / "login.txt").read_text().splitlines()
    )
    authorization = base64.b64encode(
        (login["Username"] + ":" + login["Password"]).encode(),
    ).decode()
    url = "http://127.0.0.1:" + str(dev.web_port())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def request(path, data=None, content_type=None):
        headers = {"Authorization": "Basic " + authorization}
        if content_type:
            headers["Content-Type"] = content_type
        with opener.open(
            urllib.request.Request(url + path, data=data, headers=headers),
            timeout=30,
        ) as response:
            return json.load(response)

    active = request("/api/tasks/?is_complete=false&page_size=100")
    active_tasks = active.get("results", []) if isinstance(active, dict) else active
    if active_tasks:
        raise RuntimeError(
            "The isolated Paperless environment must have no unfinished tasks",
        )
    project = json.loads((ocr / "connector.json").read_text()).get(
        "project",
        "sd6-ocr-dev",
    )
    cid = (
        dev.docker(
            "docker",
            "ps",
            "-q",
            "--filter",
            "label=com.docker.compose.project=" + project,
            "--filter",
            "label=com.docker.compose.service=ocr-service",
        )
        .decode()
        .strip()
    )
    if not cid or "\n" in cid:
        raise RuntimeError("Expected exactly one selected cloud worker")
    generator = (
        "import io,sys; from PIL import Image,ImageDraw,ImageFont; "
        "im=Image.new('RGB',(1240,1754),'white'); d=ImageDraw.Draw(im); "
        "f=ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',42); "
        "d.text((80,180),'SD6 AZURE F0 SYNTHETIC TEST',font=f,fill='black'); "
        "d.text((80,270),'One page. No personal information.',font=f,fill='black'); "
        "b=io.BytesIO(); im.save(b,format='PDF',resolution=150); sys.stdout.buffer.write(b.getvalue())"
    )
    document = dev.docker(
        "docker",
        "exec",
        cid,
        "/opt/document/bin/python",
        "-I",
        "-B",
        "-c",
        generator,
    )
    boundary = "sd6-" + uuid.uuid4().hex
    body = (
        (
            "--"
            + boundary
            + '\r\nContent-Disposition: form-data; name="document"; filename="sd6-azure-f0-synthetic.pdf"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
        ).encode()
        + document
        + ("\r\n--" + boundary + "--\r\n").encode()
    )
    ocr_repository = Path(json.loads((ocr / "ready.json").read_text())["repository"])
    ocr_command = ocr_repository / "scripts/docker/cloud.sh"
    environment = dict(os.environ, SD6_OCR_STATE=str(ocr))

    def gate(action):
        arguments = [str(ocr_command), action]
        if action == "resume-submissions":
            arguments.append("--authorize-synthetic-submissions")
        result = subprocess.run(arguments, env=environment, capture_output=True)
        if result.returncode:
            raise RuntimeError("Cloud submission gate action failed: " + action)

    try:
        gate("resume-submissions")
        task_id = request(
            "/api/documents/post_document/",
            body,
            "multipart/form-data; boundary=" + boundary,
        )
        task_id = str(uuid.UUID(task_id))
        sys.stdout.write(
            "One synthetic page uploaded through Paperless. Task: " + task_id + "\n",
        )
        sys.stdout.flush()
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            results = request("/api/tasks/?task_id=" + task_id)
            tasks = results.get("results", []) if isinstance(results, dict) else results
            for task in tasks:
                if task.get("task_id") == task_id and str(
                    task.get("status", ""),
                ).upper() in {"SUCCESS", "FAILURE", "REVOKED"}:
                    if str(task["status"]).upper() != "SUCCESS":
                        raise RuntimeError(
                            "Synthetic Paperless task failed; retained evidence requires review",
                        )
                    sys.stdout.write(
                        "PASS: synthetic Paperless task completed. Verify its text and archive in the isolated UI.\n",
                    )
                    return
            time.sleep(2)
        raise RuntimeError(
            "Synthetic task did not finish within 240 seconds; do not resubmit automatically",
        )
    finally:
        gate("pause-submissions")
        sys.stdout.write(
            "Cloud submissions paused. Saved-operation retrieval and recovery remain intact.\n",
        )


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        sys.stderr.write("FAILED: " + str(error) + "\n")
        sys.exit(1)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        sys.stderr.write(
            "FAILED: bounded synthetic test could not complete; private details suppressed. Do not repeat an uncertain upload.\n",
        )
        sys.exit(1)
