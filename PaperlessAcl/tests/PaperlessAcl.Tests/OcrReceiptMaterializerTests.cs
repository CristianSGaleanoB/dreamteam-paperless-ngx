using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.Extensions.Options;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.Events;
using PaperlessAcl.Ocr.Mapping;
using PaperlessAcl.Service;

namespace PaperlessAcl.Tests;

public sealed class OcrReceiptMaterializerTests
{
    private readonly OcrEventContracts contracts = new(Path.Combine(AppContext.BaseDirectory, "canonical-contracts"), new string('a', 64));
    private readonly Artifacts artifacts = new();
    private readonly OcrIntent intent;
    private readonly OcrCommittedReceipt receipt;
    private readonly string outcome;

    public OcrReceiptMaterializerTests()
    {
        var template = Vector("valid-request");
        template["purpose"] = "authoritative";
        var input = artifacts.Add("processing_input", "%PDF-synthetic-input"u8.ToArray());
        intent = new(new(template["event_id"]!.GetValue<string>(), template["request_id"]!.GetValue<string>(),
            template["correlation_id"]!.GetValue<string>(), template["target"]!["document_id"]!.GetValue<string>(),
            1, "authoritative"), template["snapshot"]!.ToJsonString(), input, 120, DateTimeOffset.UtcNow.AddMinutes(2));
        var request = JsonNode.Parse(new OcrRequestMapper(contracts).Prepare(intent.Context, intent.Snapshot,
            input, artifacts.Get(input), 120))!;
        var completed = Vector("valid-completed");
        foreach (var field in new[] { "request_id", "correlation_id", "purpose", "operation", "target", "attempt_generation", "checksum", "snapshot", "options_digest" })
            completed[field] = request[field]!.DeepClone();
        completed["causation_id"] = intent.Context.EventId;
        completed["payload"]!["text"] = new JsonObject { ["representation"] = "artifact",
            ["artifact"] = JsonNode.Parse(artifacts.Add("text", "Invoice 12345"u8.ToArray()).GetRawText()) };
        completed["payload"]!["archive"]!["artifact"] = JsonNode.Parse(artifacts.Add("working_archive", "%PDF-synthetic-output"u8.ToArray()).GetRawText());
        outcome = contracts.Read(completed.ToJsonString());
        receipt = new(7, completed["event_id"]!.GetValue<string>(), Digest(outcome), "received");
    }

    private static JsonNode Vector(string id)
    {
        using var vectors = JsonDocument.Parse(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "canonical-contracts/vectors/g5.v2.json")));
        return JsonNode.Parse(vectors.RootElement.GetProperty("cases").EnumerateArray()
            .Single(c => c.GetProperty("id").GetString() == id).GetProperty("raw").GetString()!)!;
    }

    private static string Digest(string raw) => Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(raw)));
    private OcrReceiptMaterializer Subject() => new(contracts, artifacts);

    [Fact]
    public async Task CloudReceiptMaterializesExtractionThroughTheExistingCheckedArtifactPath()
    {
        var vector = JsonNode.Parse(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "canonical-contracts/vectors/g5.v6.json")))!;
        var pin = vector["policy_manifest_digest"]!.GetValue<string>();
        var cloudContracts = new OcrEventContracts(Path.Combine(AppContext.BaseDirectory, "canonical-contracts"), new string('a', 64), null,
            [new(new("azure-document-intelligence", 1, pin), pin)]);
        var bytes = Convert.FromBase64String(vector["input_content_base64"]!.GetValue<string>());
        var descriptor = JsonNode.Parse(artifacts.Add("processing_input", bytes).GetRawText())!;
        descriptor["media_type"] = "image/jpeg";
        var snapshot = vector["request"]!["snapshot"]!.DeepClone();
        snapshot["engine_manifest"]!["digest"] = pin;
        var cloudIntent = intent with { Snapshot = snapshot.ToJsonString(), Input = JsonSerializer.SerializeToElement(descriptor) };
        var request = new OcrRequestMapper(cloudContracts).Prepare(cloudIntent.Context, cloudIntent.Snapshot, cloudIntent.Input, bytes, 120);
        var completed = JsonNode.Parse(request)!;
        completed["event_type"] = "OcrCompleted";
        completed["event_id"] = receipt.EventId;
        completed["causation_id"] = intent.Context.EventId;
        completed["producer"] = "ocr-service";
        completed["payload"] = vector["completed"]!["payload"]!.DeepClone();
        completed["payload"]!["archive"]!["artifact"] = JsonNode.Parse(artifacts.Add("working_archive", "%PDF-synthetic-output"u8.ToArray()).GetRawText());
        var raw = cloudContracts.Read(completed.ToJsonString());
        var result = await new OcrReceiptMaterializer(cloudContracts, artifacts).MaterializeAsync(cloudIntent,
            receipt with { BodyDigest = Digest(raw) }, raw);
        Assert.NotNull(result.Extraction);
        Assert.Equal("image/jpeg", result.Extraction.SourceMediaType);
        Assert.Equal(1, result.Extraction.SourceFrameCount);
        Assert.Equal(new[] { "processing_input", "working_archive" }, artifacts.Reads);
    }

    [Fact]
    public async Task DocumentJpegReceiptMaterializesExistingTextAndPdfOutputsWithOriginalInputBinding()
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "canonical-contracts/vectors/g5.v4.json")));
        var bytes = Convert.FromBase64String(vector.RootElement.GetProperty("input_content_base64").GetString()!);
        var descriptor = JsonNode.Parse(artifacts.Add("processing_input", bytes).GetRawText())!;
        descriptor["media_type"] = "image/jpeg";
        var input = JsonSerializer.SerializeToElement(descriptor);
        var documentIntent = intent with { Snapshot = vector.RootElement.GetProperty("request").GetProperty("snapshot").GetRawText(), Input = input };
        var request = new OcrRequestMapper(contracts).Prepare(documentIntent.Context, documentIntent.Snapshot, input, bytes, 120);
        var completed = JsonNode.Parse(request)!;
        completed["event_type"] = "OcrCompleted";
        completed["event_id"] = receipt.EventId;
        completed["causation_id"] = intent.Context.EventId;
        completed["producer"] = "ocr-service";
        completed["payload"] = new JsonObject
        {
            ["disposition"] = "processing_succeeded", ["processor_kind"] = "ocr",
            ["text"] = new JsonObject { ["representation"] = "inline", ["value"] = "Invoice 12345" },
            ["archive"] = new JsonObject { ["present"] = true, ["artifact"] =
                JsonNode.Parse(artifacts.Add("working_archive", "%PDF-working output"u8.ToArray()).GetRawText()) }
        };
        var raw = contracts.Read(completed.ToJsonString());
        var result = await Subject().MaterializeAsync(documentIntent, receipt with { BodyDigest = Digest(raw) }, raw);
        Assert.Equal("Invoice 12345", result.Text);
        Assert.NotNull(result.WorkingArchive);
        Assert.Equal(Convert.ToHexStringLower(SHA256.HashData(bytes)), result.InputDigest);
        Assert.Equal(new[] { "processing_input", "working_archive" }, artifacts.Reads);
    }

    [Fact]
    public async Task GeneralTextOnlyReceiptMaterializesWithoutReadingOrInventingAnArchive()
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "canonical-contracts/vectors/g5.v3.json")));
        var snapshot = JsonNode.Parse(vector.RootElement.GetProperty("request").GetProperty("snapshot").GetRawText())!;
        snapshot["required_outputs"]!["archive_intent"] = false;
        var input = artifacts.Add("processing_input", "%PDF-1.7\n%%EOF\n"u8.ToArray());
        var generalIntent = intent with { Snapshot = snapshot.ToJsonString(), Input = input };
        var generalRequest = new OcrRequestMapper(contracts).Prepare(generalIntent.Context, generalIntent.Snapshot,
            input, artifacts.Get(input), 120);
        var completed = JsonNode.Parse(generalRequest)!;
        completed["event_type"] = "OcrCompleted";
        completed["event_id"] = receipt.EventId;
        completed["causation_id"] = intent.Context.EventId;
        completed["producer"] = "ocr-service";
        completed["payload"] = new JsonObject
        {
            ["disposition"] = "processing_succeeded", ["processor_kind"] = "ocr",
            ["text"] = new JsonObject { ["representation"] = "inline", ["value"] = "existing text" },
            ["archive"] = new JsonObject { ["present"] = false }
        };
        var raw = contracts.Read(completed.ToJsonString());
        var result = await Subject().MaterializeAsync(generalIntent, receipt with { BodyDigest = Digest(raw) }, raw);
        Assert.Equal("existing text", result.Text);
        Assert.Null(result.WorkingArchive);
        Assert.Equal(new[] { "processing_input" }, artifacts.Reads);
    }

    [Fact]
    public async Task Checked_result_retains_receipt_and_request_binding_without_canonical_effects()
    {
        var result = await Subject().MaterializeAsync(intent, receipt, outcome);
        Assert.Equal(intent.Context.RequestId, result.RequestId);
        Assert.Equal(intent.Context.AttemptGeneration, result.Generation);
        Assert.Equal(receipt.ReceiptId, result.ReceiptId);
        Assert.Equal(receipt.BodyDigest, result.ReceiptDigest);
        Assert.Equal(intent.Input.GetProperty("digest").GetString(), result.InputDigest);
        Assert.Equal(contracts.ReadSnapshot(intent.Snapshot).OptionsDigest, result.OptionsDigest);
        Assert.Equal("Invoice 12345", result.Text);
        Assert.Equal("%PDF-synthetic-output"u8.ToArray(), result.WorkingArchive);
        Assert.Equal(new[] { "processing_input", "text", "working_archive" }, artifacts.Reads);
    }

    [Theory]
    [InlineData("")]
    [InlineData("Invoice 12345")]
    public async Task Inline_text_is_preserved_including_explicit_empty_success(string text)
    {
        var parsed = JsonNode.Parse(outcome)!;
        parsed["payload"]!["text"] = new JsonObject { ["representation"] = "inline", ["value"] = text };
        var raw = contracts.Read(parsed.ToJsonString());
        var result = await Subject().MaterializeAsync(intent, receipt with { BodyDigest = Digest(raw) }, raw);
        Assert.Equal(text, result.Text);
        Assert.Equal(new[] { "processing_input", "working_archive" }, artifacts.Reads);
    }

    [Theory]
    [InlineData("purpose")]
    [InlineData("quarantine")]
    [InlineData("receipt-id")]
    [InlineData("digest")]
    [InlineData("event")]
    public async Task Invalid_receipt_or_non_authoritative_intent_cannot_read_artifacts(string change)
    {
        var changedIntent = change == "purpose" ? intent with { Context = intent.Context with { Purpose = "compare" } } : intent;
        var changedReceipt = change switch
        {
            "quarantine" => receipt with { Disposition = "quarantined" },
            "receipt-id" => receipt with { ReceiptId = 0 },
            "digest" => receipt with { BodyDigest = new string('0', 64) },
            "event" => receipt with { EventId = Guid.NewGuid().ToString() },
            _ => receipt
        };
        await Assert.ThrowsAsync<ContractException>(() => Subject().MaterializeAsync(changedIntent, changedReceipt, outcome));
        Assert.Empty(artifacts.Reads);
    }

    [Fact]
    public async Task Input_descriptor_cannot_substitute_an_output_role()
    {
        var wrongInput = intent with { Input = artifacts.Add("text", "different role"u8.ToArray()) };
        Assert.Equal("ARTIFACT_ROLE", (await Assert.ThrowsAsync<ContractException>(() =>
            Subject().MaterializeAsync(wrongInput, receipt, outcome))).Code);
        Assert.Empty(artifacts.Reads);
    }

    [Theory]
    [InlineData("")]
    [InlineData(" ")]
    public async Task Artifact_text_is_preserved_without_comparison_normalization(string text)
    {
        var parsed = JsonNode.Parse(outcome)!;
        parsed["payload"]!["text"]!["artifact"] = JsonNode.Parse(artifacts.Add("text", Encoding.UTF8.GetBytes(text)).GetRawText());
        var raw = contracts.Read(parsed.ToJsonString());
        Assert.Equal(text, (await Subject().MaterializeAsync(intent,
            receipt with { BodyDigest = Digest(raw) }, raw)).Text);
    }

    [Theory]
    [InlineData(false, "TEXT_ENCODING")]
    [InlineData(true, "TEXT_NUL")]
    public async Task Invalid_text_bytes_cannot_reach_the_monolith(bool nul, string expected)
    {
        var parsed = JsonNode.Parse(outcome)!;
        parsed["payload"]!["text"]!["artifact"] = JsonNode.Parse(artifacts.Add("text", nul ? new byte[] { 0 } : new byte[] { 255 }).GetRawText());
        var raw = contracts.Read(parsed.ToJsonString());
        Assert.Equal(expected, (await Assert.ThrowsAsync<ContractException>(() =>
            Subject().MaterializeAsync(intent, receipt with { BodyDigest = Digest(raw) }, raw))).Code);
    }

    [Theory]
    [InlineData("correlation_id")]
    [InlineData("request_id")]
    [InlineData("causation_id")]
    [InlineData("attempt_generation")]
    [InlineData("purpose")]
    public async Task Another_request_or_generation_cannot_be_materialized(string field)
    {
        var parsed = JsonNode.Parse(outcome)!;
        parsed[field] = field == "attempt_generation" ? JsonValue.Create(2) :
            JsonValue.Create(field == "purpose" ? "compare" : Guid.NewGuid().ToString());
        var raw = contracts.Read(parsed.ToJsonString());
        await Assert.ThrowsAsync<ContractException>(() => Subject().MaterializeAsync(intent,
            receipt with { BodyDigest = Digest(raw) }, raw));
        Assert.DoesNotContain("text", artifacts.Reads);
        Assert.DoesNotContain("working_archive", artifacts.Reads);
    }

    [Theory]
    [InlineData("processing_input")]
    [InlineData("text")]
    [InlineData("working_archive")]
    public async Task Bytes_are_checked_even_when_an_artifact_adapter_returns_them(string role)
    {
        artifacts.CorruptRole = role;
        Assert.Equal("ARTIFACT_INTEGRITY", (await Assert.ThrowsAsync<ContractException>(() =>
            Subject().MaterializeAsync(intent, receipt, outcome))).Code);
    }

    [Theory]
    [InlineData("ARTIFACT_MISSING")]
    [InlineData("HOLD_REQUIRED")]
    [InlineData("NAMESPACE_CLOSED")]
    public async Task Missing_or_unheld_bytes_never_return_a_partial_result(string error)
    {
        artifacts.Error = error;
        Assert.Equal(error, (await Assert.ThrowsAsync<ContractException>(() =>
            Subject().MaterializeAsync(intent, receipt, outcome))).Code);
    }

    [Fact]
    public async Task Failed_processing_cannot_be_translated_into_an_application_result()
    {
        var failed = Vector("valid-failure-processing_failed");
        var completed = JsonNode.Parse(outcome)!;
        foreach (var field in new[] { "request_id", "correlation_id", "purpose", "operation", "target", "attempt_generation", "checksum", "snapshot", "options_digest", "causation_id" })
            failed[field] = completed[field]!.DeepClone();
        var raw = contracts.Read(failed.ToJsonString());
        Assert.Equal("APPLICATION_OUTCOME_FAILED", (await Assert.ThrowsAsync<ContractException>(() =>
            Subject().MaterializeAsync(intent, receipt with { BodyDigest = Digest(raw),
                EventId = failed["event_id"]!.GetValue<string>() }, raw))).Code);
        Assert.DoesNotContain("working_archive", artifacts.Reads);
    }

    [Fact]
    public async Task Cancellation_propagates_without_materialization()
    {
        using var cancelled = new CancellationTokenSource();
        cancelled.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            Subject().MaterializeAsync(intent, receipt, outcome, cancelled.Token));
        Assert.Empty(artifacts.Reads);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Existing_I4_reader_materializes_only_held_immutable_output_bytes(bool releaseHold)
    {
        var root = Directory.CreateTempSubdirectory("i7-materialization-").FullName;
        try
        {
            using var parsed = JsonDocument.Parse(outcome);
            var payload = parsed.RootElement.GetProperty("payload");
            foreach (var descriptor in new[] { intent.Input, payload.GetProperty("text").GetProperty("artifact"),
                payload.GetProperty("archive").GetProperty("artifact") })
            {
                var path = Path.Combine(root, "ocr", intent.Context.RequestId, descriptor.GetProperty("role").GetString()!,
                    descriptor.GetProperty("artifact_id").GetString()!);
                Directory.CreateDirectory(Path.GetDirectoryName(path)!);
                await File.WriteAllBytesAsync(path, artifacts.Get(descriptor));
            }
            var hold = Path.Combine(root, "ocr-control", intent.Context.RequestId, "holds", "obligation.json");
            Directory.CreateDirectory(Path.GetDirectoryName(hold)!);
            var holdBody = JsonSerializer.Serialize(new { role = "acl_obligation", released = releaseHold });
            await File.WriteAllTextAsync(hold, holdBody);
            var reader = new OcrFileArtifacts(Options.Create(new OcrConnectorOptions
                { ArtifactRoot = root, MaximumTextBytes = 1024, MaximumPdfBytes = 1024 }), contracts);
            var materializer = new OcrReceiptMaterializer(contracts, reader);
            if (releaseHold)
                Assert.Equal("HOLD_REQUIRED", (await Assert.ThrowsAsync<ContractException>(() =>
                    materializer.MaterializeAsync(intent, receipt, outcome))).Code);
            else
            {
                var first = await materializer.MaterializeAsync(intent, receipt, outcome);
                var second = await materializer.MaterializeAsync(intent, receipt, outcome);
                Assert.Equal("Invoice 12345", first.Text);
                Assert.Equal(first.WorkingArchive, second.WorkingArchive);
                Assert.Equal(first.ReceiptDigest, second.ReceiptDigest);
            }
            Assert.Equal(holdBody, await File.ReadAllTextAsync(hold));
            Assert.Equal(3, Directory.GetFiles(Path.Combine(root, "ocr"), "*", SearchOption.AllDirectories).Length);
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    private sealed class Artifacts : IOcrMaterializationArtifacts
    {
        private readonly Dictionary<string, byte[]> bytes = [];
        public List<string> Reads { get; } = [];
        public string? CorruptRole;
        public string? Error;

        public JsonElement Add(string role, byte[] value)
        {
            var id = Guid.NewGuid().ToString();
            bytes[id] = value;
            return JsonSerializer.SerializeToElement(new { artifact_id = id, role,
                media_type = role == "text" ? "text/plain" : "application/pdf", byte_length = value.Length,
                digest = Convert.ToHexStringLower(SHA256.HashData(value)) });
        }

        public byte[] Get(JsonElement descriptor) => bytes[descriptor.GetProperty("artifact_id").GetString()!];

        public Task<byte[]> ReadAsync(OcrIntent value, JsonElement descriptor, string role, CancellationToken ct)
        {
            ct.ThrowIfCancellationRequested();
            Reads.Add(role);
            if (Error is not null) throw new ContractException(Error);
            return Task.FromResult(CorruptRole == role ? "corrupted"u8.ToArray() : Get(descriptor));
        }
    }
}
