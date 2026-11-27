using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.Options;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.Events;
using PaperlessAcl.Ocr.Mapping;
using PaperlessAcl.Service;
using PaperlessAcl.Service.Endpoints;

namespace PaperlessAcl.Tests;

public sealed class OcrReprocessTests
{
    private readonly OcrEventContracts contracts = new(Path.Combine(AppContext.BaseDirectory, "canonical-contracts"), new string('a', 64));
    private readonly Artifacts artifacts = new();
    private readonly Transport transport = new();
    private readonly OcrIntent intent;

    public OcrReprocessTests()
    {
        var vector = Vector("valid-request");
        intent = new(new(vector["event_id"]!.GetValue<string>(), vector["request_id"]!.GetValue<string>(),
            vector["correlation_id"]!.GetValue<string>(), vector["target"]!["document_id"]!.GetValue<string>(), 1, "authoritative"),
            vector["snapshot"]!.ToJsonString(), Descriptor("processing_input", Artifacts.Input), 120, DateTimeOffset.UtcNow.AddMinutes(2));
    }

    private OcrReprocessingService Subject() => new(new OcrEventConnector(contracts, transport, artifacts, TimeSpan.FromSeconds(60), 8),
        new OcrReceiptMaterializer(contracts, artifacts));

    [Fact]
    public async Task Intake_route_reuses_signed_transport_seam_and_cannot_enter_reprocess_route()
    {
        var snapshot = JsonNode.Parse(intent.Snapshot)!;
        snapshot["profile"]!["id"] = "raster-pdf-force-eng-ingest";
        snapshot["profile"]!["semantic_digest"] = contracts.IntakeProfileDigest;
        var intake = intent with { Context = intent.Context with { DocumentId = "intake:" + Guid.NewGuid() }, Snapshot = snapshot.ToJsonString() };
        var subject = Subject();
        Assert.Equal("rejected", Assert.IsType<OcrConnectorResponse>(await subject.ExecuteAsync(new(2, "dispatch", intake, Reservation), "paperless-django-ocr")).Status);
        Assert.Empty(transport.Published);
        var response = Assert.IsType<OcrConnectorResponse>(await subject.ExecuteIntakeAsync(new(3, "dispatch", intake, Reservation), "paperless-django-ocr"));
        Assert.Equal("confirmed", response.Status);
        using var body = JsonDocument.Parse(response.RequestBody!);
        Assert.Equal("ingest", body.RootElement.GetProperty("operation").GetString());
        Assert.Single(transport.Published);
        Assert.Equal(0, transport.Acknowledged);
        Assert.Equal("rejected", Assert.IsType<OcrConnectorResponse>(await subject.ExecuteIntakeAsync(new(3, "dispatch", intent, Reservation), "paperless-django-ocr")).Status);
    }
    private static string Digest(byte[] bytes) => Convert.ToHexStringLower(SHA256.HashData(bytes));
    private static JsonElement Descriptor(string role, byte[] bytes) => JsonSerializer.SerializeToElement(new
        { artifact_id = Guid.NewGuid().ToString(), role, media_type = role == "text" ? "text/plain" : "application/pdf", byte_length = bytes.Length, digest = Digest(bytes) });
    private OcrSendReservation Reservation => new(Guid.NewGuid(), 1, 1, DateTimeOffset.UtcNow.AddMinutes(1));
    private static JsonNode Vector(string id)
    {
        using var vectors = JsonDocument.Parse(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "canonical-contracts/vectors/g5.v2.json")));
        return JsonNode.Parse(vectors.RootElement.GetProperty("cases").EnumerateArray().Single(c => c.GetProperty("id").GetString() == id)
            .GetProperty("raw").GetString()!)!;
    }
    private string Outcome()
    {
        var request = JsonNode.Parse(new OcrRequestMapper(contracts).Prepare(intent.Context, intent.Snapshot, intent.Input, Artifacts.Input, 120))!;
        var outcome = Vector("valid-completed");
        foreach (var field in new[] { "request_id", "correlation_id", "purpose", "operation", "target", "attempt_generation", "checksum", "snapshot", "options_digest" })
            outcome[field] = request[field]!.DeepClone();
        outcome["causation_id"] = intent.Context.EventId;
        outcome["payload"]!["text"] = new JsonObject { ["representation"] = "inline", ["value"] = "checked service text" };
        outcome["payload"]!["archive"]!["artifact"] = JsonNode.Parse(Descriptor("working_archive", Artifacts.Archive).GetRawText());
        return contracts.Read(outcome.ToJsonString());
    }

    [Fact]
    public async Task Authoritative_dispatch_reuses_the_existing_preparation_and_stable_event_identity()
    {
        var subject = Subject();
        var first = Assert.IsType<OcrConnectorResponse>(await subject.ExecuteAsync(new(2, "dispatch", intent, Reservation), "paperless-django-ocr"));
        var second = Assert.IsType<OcrConnectorResponse>(await subject.ExecuteAsync(new(2, "dispatch", intent, Reservation with { SendCount = 2 }), "paperless-django-ocr"));
        Assert.Equal("confirmed", first.Status);
        Assert.Equal(first.RequestBody, second.RequestBody);
        Assert.Equal(first.RequestDigest, second.RequestDigest);
        using var document = JsonDocument.Parse(first.RequestBody!);
        Assert.Equal("authoritative", document.RootElement.GetProperty("purpose").GetString());
        Assert.Equal(2, transport.Published.Count);
        Assert.Equal(0, transport.Acknowledged);
    }

    [Theory]
    [InlineData("version")]
    [InlineData("purpose")]
    [InlineData("client")]
    [InlineData("reservation")]
    [InlineData("outcome")]
    public async Task Invalid_authoritative_dispatch_has_no_broker_effect(string change)
    {
        var request = new OcrReprocessRequest(change == "version" ? 1 : 2, "dispatch",
            change == "purpose" ? intent with { Context = intent.Context with { Purpose = "compare" } } : intent,
            change == "reservation" ? null : Reservation, Outcome: change == "outcome" ? "unexpected" : null);
        var result = Assert.IsType<OcrConnectorResponse>(await Subject().ExecuteAsync(request,
            change == "client" ? "diagnostics" : "paperless-django-ocr"));
        Assert.Equal("rejected", result.Status);
        Assert.Empty(transport.Published);
        Assert.Equal(0, transport.Acknowledged);
    }

    [Fact]
    public async Task Receipt_confirmation_precedes_ack_and_materialization_does_not_publish_or_ack()
    {
        var outcome = Outcome();
        transport.Deliveries = [new("1-0", outcome, 1, "signed fixture")];
        var subject = Subject();
        var candidate = Assert.IsType<OcrConnectorResponse>(await subject.ExecuteAsync(new(2, "receive", intent), "paperless-django-ocr"));
        Assert.Equal("candidate", candidate.Status);
        Assert.Equal(0, transport.Acknowledged);
        var receipt = new OcrCommittedReceipt(7, candidate.EventId, candidate.BodyDigest!, "received");
        var confirmed = Assert.IsType<OcrConnectorResponse>(await subject.ExecuteAsync(new(2, "confirm", intent,
            ConfirmationHandle: candidate.ConfirmationHandle, Receipt: receipt), "paperless-django-ocr"));
        Assert.Equal("acknowledged", confirmed.Status);
        var materialized = Assert.IsType<OcrMaterializedResponse>(await subject.ExecuteAsync(new(2, "materialize", intent,
            Receipt: receipt, Outcome: outcome), "paperless-django-ocr"));
        Assert.Equal("checked service text", materialized.Result.Text);
        Assert.Equal(Artifacts.Archive, materialized.Result.WorkingArchive);
        Assert.Equal(receipt.ReceiptId, materialized.Result.ReceiptId);
        Assert.Empty(transport.Published);
        Assert.Equal(1, transport.Acknowledged);
    }

    [Fact]
    public async Task Fresh_connector_reclaims_a_receipt_and_rejects_the_pre_restart_handle()
    {
        transport.Deliveries = [new("1-0", Outcome(), 1, "signed fixture")];
        var first = Assert.IsType<OcrConnectorResponse>(await Subject().ExecuteAsync(new(2, "receive", intent), "paperless-django-ocr"));
        var receipt = new OcrCommittedReceipt(7, first.EventId, first.BodyDigest!, "received");
        var restarted = Subject();
        Assert.Equal("rejected", Assert.IsType<OcrConnectorResponse>(await restarted.ExecuteAsync(new(2, "confirm", intent,
            ConfirmationHandle: first.ConfirmationHandle, Receipt: receipt), "paperless-django-ocr")).Status);
        var reclaimed = Assert.IsType<OcrConnectorResponse>(await restarted.ExecuteAsync(new(2, "receive", intent), "paperless-django-ocr"));
        Assert.Equal(first.BodyDigest, reclaimed.BodyDigest);
        Assert.NotEqual(first.ConfirmationHandle, reclaimed.ConfirmationHandle);
        Assert.Equal("acknowledged", Assert.IsType<OcrConnectorResponse>(await restarted.ExecuteAsync(new(2, "confirm", intent,
            ConfirmationHandle: reclaimed.ConfirmationHandle, Receipt: receipt), "paperless-django-ocr")).Status);
    }

    [Fact]
    public async Task Missing_committed_receipt_cannot_materialize()
    {
        await Assert.ThrowsAsync<ContractException>(() => Subject().ExecuteAsync(new(2, "materialize", intent, Outcome: Outcome()), "paperless-django-ocr"));
        Assert.Equal(0, artifacts.Reads);
    }

    [Theory]
    [InlineData("")]
    [InlineData("checked service text")]
    public async Task Real_I4_reader_accepts_schema_valid_inline_text_without_a_text_artifact(string text)
    {
        var root = Directory.CreateTempSubdirectory("i7-inline-").FullName;
        try
        {
            var outcome = JsonNode.Parse(Outcome())!;
            outcome["payload"]!["text"]!["value"] = text;
            var archive = outcome["payload"]!["archive"]!["artifact"]!.Deserialize<JsonElement>();
            foreach (var item in new[] { (Descriptor: intent.Input, Bytes: Artifacts.Input), (Descriptor: archive, Bytes: Artifacts.Archive) })
            {
                var path = Path.Combine(root, "ocr", intent.Context.RequestId, item.Descriptor.GetProperty("role").GetString()!, item.Descriptor.GetProperty("artifact_id").GetString()!);
                Directory.CreateDirectory(Path.GetDirectoryName(path)!);
                await File.WriteAllBytesAsync(path, item.Bytes);
            }
            var hold = Path.Combine(root, "ocr-control", intent.Context.RequestId, "holds", "obligation.json");
            Directory.CreateDirectory(Path.GetDirectoryName(hold)!);
            await File.WriteAllTextAsync(hold, "{\"role\":\"acl_obligation\",\"released\":false}");
            var raw = contracts.Read(outcome.ToJsonString());
            var reader = new OcrFileArtifacts(Options.Create(new OcrConnectorOptions { ArtifactRoot = root, MaximumPdfBytes = 1024, MaximumTextBytes = 1024 }), contracts);
            await reader.ValidateOutcomeAsync(intent, raw, default);
            var result = await new OcrReceiptMaterializer(contracts, reader).MaterializeAsync(intent,
                new(7, outcome["event_id"]!.GetValue<string>(), Digest(Encoding.UTF8.GetBytes(raw)), "received"), raw);
            Assert.Equal(text, result.Text);
        }
        finally { Directory.Delete(root, true); }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Reprocess_route_is_separate_default_off_and_has_the_existing_machine_policy(bool enabled)
    {
        var builder = WebApplication.CreateBuilder();
        await using var app = builder.Build();
        app.MapOcrReprocessing(enabled);
        var endpoints = ((IEndpointRouteBuilder)app).DataSources.SelectMany(source => source.Endpoints).ToArray();
        if (!enabled) Assert.Empty(endpoints);
        else
        {
            var route = Assert.Single(endpoints);
            Assert.Equal("/api/ocr/g5/reprocess", Assert.IsType<RouteEndpoint>(route).RoutePattern.RawText);
            Assert.Equal(OcrConnectorAuthentication.Policy, Assert.Single(route.Metadata.GetOrderedMetadata<IAuthorizeData>()).Policy);
        }
    }

    private sealed class Artifacts : IOcrConnectorArtifacts, IOcrMaterializationArtifacts
    {
        public static readonly byte[] Input = "%PDF-synthetic input"u8.ToArray();
        public static readonly byte[] Archive = "%PDF-synthetic output"u8.ToArray();
        public int Reads;
        public Task<byte[]> ReadInputAsync(OcrIntent request, CancellationToken ct) { Reads++; return Task.FromResult(Input); }
        public Task ValidateOutcomeAsync(OcrIntent request, string outcome, CancellationToken ct) => Task.CompletedTask;
        public Task<byte[]> ReadAsync(OcrIntent request, JsonElement descriptor, string role, CancellationToken ct)
        { Reads++; return Task.FromResult(role == "processing_input" ? Input : Archive); }
    }
    private sealed class Transport : IOcrEventTransport
    {
        public string OutcomeStream => "g5.outcomes";
        public string OutcomeGroup => "acl";
        public List<string> Published { get; } = [];
        public int Acknowledged;
        public IReadOnlyList<OcrDelivery> Deliveries = [];
        public Task PublishAsync(string body, DateTimeOffset expires, CancellationToken ct) { Published.Add(body); return Task.CompletedTask; }
        public Task<IReadOnlyList<OcrDelivery>> ReceiveAsync(CancellationToken ct) => Task.FromResult(Deliveries);
        public string? Verify(OcrDelivery delivery) => null;
        public Task AcknowledgeAsync(string id, CancellationToken ct) { Acknowledged++; return Task.CompletedTask; }
    }
}
