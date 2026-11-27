using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Comparison;
using PaperlessAcl.Ocr.Infrastructure.Events;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Tests;

public sealed class OcrComparisonTests
{
    private readonly OcrEventContracts contracts = new(Path.Combine(AppContext.BaseDirectory, "canonical-contracts"), new string('a', 64));
    private readonly MemoryArtifacts artifacts = new();
    private readonly PdfInspector inspector = new();
    private readonly OcrComparisonRequest request;

    public OcrComparisonTests()
    {
        using var vectors = JsonDocument.Parse(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "canonical-contracts/vectors/g5.v2.json")));
        JsonNode Vector(string id) => JsonNode.Parse(vectors.RootElement.GetProperty("cases").EnumerateArray()
            .Single(c => c.GetProperty("id").GetString() == id).GetProperty("raw").GetString()!)!;
        var template = Vector("valid-request");
        template["purpose"] = "compare";
        var input = artifacts.Add("processing_input", "%PDF-input");
        var intent = new OcrIntent(new(template["event_id"]!.GetValue<string>(), template["request_id"]!.GetValue<string>(),
            template["correlation_id"]!.GetValue<string>(), template["target"]!["document_id"]!.GetValue<string>(), 1, "compare"),
            template["snapshot"]!.ToJsonString(), input, 120, DateTimeOffset.UtcNow.AddMinutes(2));
        var prepared = JsonNode.Parse(new OcrRequestMapper(contracts).Prepare(intent.Context, intent.Snapshot, input,
            artifacts.Get(input), 120))!;
        var outcome = Vector("valid-completed");
        foreach (var field in new[] { "request_id", "correlation_id", "purpose", "operation", "target", "attempt_generation", "checksum", "snapshot", "options_digest" })
            outcome[field] = prepared[field]!.DeepClone();
        outcome["causation_id"] = intent.Context.EventId;
        outcome["payload"]!["text"] = new JsonObject { ["representation"] = "artifact",
            ["artifact"] = JsonNode.Parse(artifacts.Add("text", "Invoice 12345").GetRawText()) };
        outcome["payload"]!["archive"]!["artifact"] = JsonNode.Parse(artifacts.Add("working_archive", "%PDF-remote").GetRawText());
        var body = contracts.Read(outcome.ToJsonString());
        request = new(1, intent, new(1, outcome["event_id"]!.GetValue<string>(), Digest(body), "received"), body,
            new(input.GetProperty("digest").GetString()!, prepared["options_digest"]!.GetValue<string>(), new string('b', 64),
                artifacts.Add("text", "Invoice 12345"), artifacts.Add("working_archive", "%PDF-reference")));
    }

    private OcrComparison Subject() => new(contracts, artifacts, inspector);
    private static string Digest(string value) => Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(value)));

    [Fact]
    public async Task GeneralProfileCannotBeReportedAsFrozenSinglePageParity()
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "canonical-contracts/vectors/g5.v3.json")));
        var general = request with { Intent = request.Intent with
            { Snapshot = vector.RootElement.GetProperty("request").GetProperty("snapshot").GetRawText() } };
        Assert.Equal("COMPARISON_PROFILE", (await Assert.ThrowsAsync<ContractException>(() => Subject().CompareAsync(general))).Code);
        Assert.Equal(0, inspector.Calls);
    }

    [Fact]
    public async Task Equivalent_real_outputs_have_semantic_pdf_evidence_and_stable_report()
    {
        var first = await Subject().CompareAsync(request);
        var second = await Subject().CompareAsync(request);
        Assert.Equal("semantic", first.Classification);
        Assert.Equal("g5-normalized-exact/1", first.RuleId);
        Assert.Equal(request.Intent.Context.RequestId, first.RequestId);
        Assert.Equal(request.Receipt.ReceiptId, first.ReceiptId);
        Assert.Equal(JsonSerializer.Serialize(first), JsonSerializer.Serialize(second));
        Assert.Equal(4, inspector.Calls);
    }

    [Theory]
    [InlineData("", "", "semantic")]
    [InlineData(" Invoice\t12345 \n", "Invoice 12345", "semantic")]
    [InlineData("Invoice 54321", "Invoice 12345", "deviation")]
    [InlineData("", "Invoice 12345", "deviation")]
    public async Task Text_rule_preserves_empty_and_normalizes_only_report_metrics(string remote, string reference, string expected)
    {
        var updated = WithText(remote, reference);
        var report = await Subject().CompareAsync(updated);
        Assert.Equal(expected, report.Classification);
        Assert.Equal(remote, Encoding.UTF8.GetString(artifacts.Get(JsonDocument.Parse(updated.Outcome).RootElement.GetProperty("payload").GetProperty("text").GetProperty("artifact"))));
    }

    private OcrComparisonRequest WithText(string remote, string reference)
    {
        var outcome = JsonNode.Parse(request.Outcome)!;
        outcome["payload"]!["text"]!["artifact"] = JsonNode.Parse(artifacts.Add("text", remote).GetRawText());
        var raw = contracts.Read(outcome.ToJsonString());
        return request with { Outcome = raw, Receipt = request.Receipt with { BodyDigest = Digest(raw) },
            Reference = request.Reference with { Text = artifacts.Add("text", reference) } };
    }

    [Fact]
    public async Task Canonical_inline_text_is_compared_without_inventing_an_artifact()
    {
        var outcome = JsonNode.Parse(request.Outcome)!;
        outcome["payload"]!["text"] = new JsonObject { ["representation"] = "inline", ["value"] = "Invoice 12345" };
        var raw = contracts.Read(outcome.ToJsonString());
        var report = await Subject().CompareAsync(request with { Outcome = raw,
            Receipt = request.Receipt with { BodyDigest = Digest(raw) } });
        Assert.Equal("semantic", report.Classification);
    }

    [Fact]
    public async Task Byte_identical_text_and_working_pdf_are_exact_for_the_bound_profile()
    {
        var report = await Subject().CompareAsync(request with { Reference = request.Reference with
            { Archive = artifacts.Add("working_archive", "%PDF-remote") } });
        Assert.Equal("exact", report.Classification);
    }

    [Theory]
    [InlineData("COMPARISON_TOOL_TIMEOUT")]
    [InlineData("COMPARISON_TOOL_LIMIT")]
    public async Task Incomplete_pdf_diagnostics_cannot_claim_equivalence(string code)
    {
        inspector.Error = code;
        Assert.Equal("not_verified", (await Subject().CompareAsync(request)).Classification);
    }

    [Fact]
    public void Comparison_normalization_uses_the_pinned_python_whitespace_table_without_case_folding()
    {
        Assert.Equal("Invoice 12345\nNext", OcrComparison.Normalize("\u001cInvoice\u00a0\u200912345\n\tNext\u3000"));
        Assert.NotEqual(OcrComparison.Normalize("Invoice"), OcrComparison.Normalize("invoice"));
    }

    [Fact]
    public async Task Failed_remote_processing_is_not_equivalence_and_does_not_inspect_pdfs()
    {
        using var vectors = JsonDocument.Parse(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "canonical-contracts/vectors/g5.v2.json")));
        var failed = JsonNode.Parse(vectors.RootElement.GetProperty("cases").EnumerateArray()
            .Single(c => c.GetProperty("id").GetString() == "valid-failure-processing_failed").GetProperty("raw").GetString()!)!;
        var completed = JsonNode.Parse(request.Outcome)!;
        foreach (var field in new[] { "request_id", "correlation_id", "purpose", "operation", "target", "attempt_generation", "checksum", "snapshot", "options_digest", "causation_id" })
            failed[field] = completed[field]!.DeepClone();
        var raw = contracts.Read(failed.ToJsonString());
        var report = await Subject().CompareAsync(request with { Outcome = raw,
            Receipt = request.Receipt with { BodyDigest = Digest(raw), EventId = failed["event_id"]!.GetValue<string>() } });
        Assert.Equal("not_verified", report.Classification);
        Assert.Equal(0, inspector.Calls);
    }

    [Theory]
    [InlineData("purpose")]
    [InlineData("receipt")]
    [InlineData("event")]
    [InlineData("input")]
    [InlineData("options")]
    [InlineData("reference-engine")]
    [InlineData("version")]
    public async Task Invalid_identity_or_reference_cannot_reach_pdf_tools(string change)
    {
        var altered = change switch
        {
            "purpose" => request with { Intent = request.Intent with { Context = request.Intent.Context with { Purpose = "authoritative" } } },
            "receipt" => request with { Receipt = request.Receipt with { BodyDigest = new string('0', 64) } },
            "event" => request with { Receipt = request.Receipt with { EventId = Guid.NewGuid().ToString() } },
            "input" => request with { Reference = request.Reference with { InputDigest = new string('0', 64) } },
            "options" => request with { Reference = request.Reference with { OptionsDigest = new string('0', 64) } },
            "reference-engine" => request with { Reference = request.Reference with { EngineManifestDigest = "unverified" } },
            _ => request with { Version = 2 }
        };
        await Assert.ThrowsAsync<ContractException>(() => Subject().CompareAsync(altered));
        Assert.Equal(0, inspector.Calls);
    }

    [Theory]
    [InlineData(false, 1, "Invoice 12345")]
    [InlineData(true, 2, "Invoice 12345")]
    [InlineData(true, 1, "different")]
    public async Task Invalid_page_count_or_text_layer_is_a_deviation(bool valid, int pages, string text)
    {
        inspector.Remote = new(valid, pages, text);
        Assert.Equal("deviation", (await Subject().CompareAsync(request)).Classification);
    }

    [Fact]
    public async Task Missing_retained_artifact_is_not_verified_and_never_regenerates_ocr()
    {
        artifacts.Fail = true;
        Assert.Equal("not_verified", (await Subject().CompareAsync(request)).Classification);
        Assert.Equal(0, inspector.Calls);
    }

    [Fact]
    public async Task Cancellation_propagates_without_a_success_report()
    {
        using var cancel = new CancellationTokenSource();
        cancel.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => Subject().CompareAsync(request, cancel.Token));
        Assert.Equal(0, inspector.Calls);
    }

    private sealed class MemoryArtifacts : IComparisonArtifacts
    {
        private readonly Dictionary<string, byte[]> blobs = [];
        public bool Fail;
        public JsonElement Add(string role, string content)
        {
            var id = Guid.NewGuid().ToString();
            var bytes = Encoding.UTF8.GetBytes(content);
            blobs[id] = bytes;
            return JsonSerializer.SerializeToElement(new { artifact_id = id, role,
                media_type = role == "text" ? "text/plain" : "application/pdf",
                byte_length = bytes.Length, digest = Digest(content) });
        }
        public byte[] Get(JsonElement descriptor) => blobs[descriptor.GetProperty("artifact_id").GetString()!];
        public Task<byte[]> ReadAsync(OcrIntent intent, JsonElement descriptor, string role, CancellationToken ct)
        {
            ct.ThrowIfCancellationRequested();
            if (Fail) throw new ContractException("ARTIFACT_MISSING");
            return Task.FromResult(Get(descriptor));
        }
    }

    private sealed class PdfInspector : IComparisonPdfInspector
    {
        public int Calls;
        public string? Error;
        public ComparisonPdf Remote = new(true, 1, "Invoice 12345");
        public Task<ComparisonPdf> InspectAsync(byte[] pdf, CancellationToken ct)
        {
            ct.ThrowIfCancellationRequested();
            Calls++;
            if (Error is not null) throw new ContractException(Error);
            return Task.FromResult(Encoding.UTF8.GetString(pdf) == "%PDF-remote" ? Remote : new(true, 1, "Invoice 12345"));
        }
    }
}
