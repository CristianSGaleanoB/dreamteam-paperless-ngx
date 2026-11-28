"""Optional integration check against a developer-provided Search Service checkout."""

import os
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from django.db import transaction

from documents.models import Document
from documents.search_projection.recording import stored_envelope
from documents.tests.test_search_lifecycle import (
    capture as capture,  # noqa: PLC0414 -- re-export pytest fixture
)

CONTRACT_REVISION = "188cc0ed16feafdcc42b47038de333550c6c0256"


@pytest.mark.django_db(transaction=True)
def test_pinned_contract_and_dotnet_consumer(tmp_path, capture):
    checkout = os.environ.get("SEARCH_SERVICE_CHECKOUT")
    if not checkout:
        pytest.skip("Set SEARCH_SERVICE_CHECKOUT to verify the .NET consumer")
    search = Path(checkout).resolve(strict=True)
    packaged = Path(__file__).resolve().parents[1] / "search_projection" / "schemas"
    for kind in ("document", "upsert", "delete"):
        name = f"search-{kind}.v1.schema.json"
        source = f"docs/interfaces/search/{name}"
        pinned = subprocess.check_output(
            ["git", "show", f"{CONTRACT_REVISION}:{source}"],
            cwd=search,
        )
        assert (
            (packaged / name).read_bytes() == pinned == (search / source).read_bytes()
        )

    with transaction.atomic():
        root = Document.objects.create(pk=42, title="Cafe\u0301 明細", page_count=0)
        Document.objects.create(root_document=root, content="", version_index=0)
    root.delete()
    for revision in (1, 2):
        (tmp_path / f"{revision}.json").write_bytes(stored_envelope(42, revision))

    project = ET.Element("Project", Sdk="Microsoft.NET.Sdk")
    props = ET.SubElement(project, "PropertyGroup")
    ET.SubElement(props, "TargetFramework").text = "net10.0"
    ET.SubElement(props, "OutputType").text = "Exe"
    application = (
        search / "src/SearchService.Application/SearchService.Application.csproj"
    )
    ET.SubElement(
        ET.SubElement(project, "ItemGroup"),
        "ProjectReference",
        Include=str(application),
    )
    ET.ElementTree(project).write(tmp_path / "Verify.csproj")
    (tmp_path / "Program.cs").write_text(
        """using System.IO;
using System.Text.Json;
using SearchService.Application.Indexing;
if (args.Length != 2) return 1;
foreach (var path in args) {
    using var doc = JsonDocument.Parse(File.ReadAllBytes(path));
    if (!IndexingValidation.TryValidate(doc.RootElement, out _)) return 1;
}
return 0;
""",
    )
    subprocess.run(
        [
            "dotnet",
            "run",
            "--project",
            str(tmp_path / "Verify.csproj"),
            "--disable-build-servers",
            "-p:BuildInParallel=false",
            "-p:UseSharedCompilation=false",
            "-p:NuGetAudit=false",
            "-p:RestoreSources=" + str(tmp_path),
            "--",
            "1.json",
            "2.json",
        ],
        cwd=tmp_path,
        check=True,
        timeout=120,
    )
