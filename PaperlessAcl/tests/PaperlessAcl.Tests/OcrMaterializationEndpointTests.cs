using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Security.Claims;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Options;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.Events;
using PaperlessAcl.Ocr.Mapping;
using PaperlessAcl.Service;
using PaperlessAcl.Service.Endpoints;

namespace PaperlessAcl.Tests;

public sealed class OcrMaterializationEndpointTests : IDisposable
{
    private readonly string root = Directory.CreateTempSubdirectory("g5-materialization-http-").FullName;
    private readonly OcrEventContracts contracts = new(Path.Combine(AppContext.BaseDirectory, "canonical-contracts"), new string('a', 64));
    private readonly List<string> logs = [];

    private static string Digest(byte[] bytes) => Convert.ToHexStringLower(SHA256.HashData(bytes));

    private OcrReprocessRequest Request(string media, string text, int archiveBytes = 32)
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "canonical-contracts/vectors/g5.v4.json")));
        var requestId = Guid.NewGuid().ToString();
        var input = media == "image/jpeg"
            ? Convert.FromBase64String(vector.RootElement.GetProperty("input_content_base64").GetString()!)
            : "%PDF-1.7\n%%EOF\n"u8.ToArray();
        var descriptor = Stage("processing_input", media, input);
        var intent = new OcrIntent(new(Guid.NewGuid().ToString(), requestId, Guid.NewGuid().ToString(),
            "intake:" + Guid.NewGuid(), 1, "authoritative"),
            vector.RootElement.GetProperty("request").GetProperty("snapshot").GetRawText(), descriptor,
            15, DateTimeOffset.UtcNow.AddSeconds(-1));
        var completed = JsonNode.Parse(new OcrRequestMapper(contracts).Prepare(intent.Context,
            intent.Snapshot, descriptor, input, 15))!;
        completed["event_type"] = "OcrCompleted";
        completed["event_id"] = Guid.NewGuid().ToString();
        completed["causation_id"] = intent.Context.EventId;
        completed["producer"] = "ocr-service";
        var archive = new byte[archiveBytes];
        "%PDF-1.7\n"u8.CopyTo(archive);
        completed["payload"] = JsonSerializer.SerializeToNode(new
        {
            disposition = "processing_succeeded", processor_kind = "ocr",
            text = new { representation = "artifact", artifact = Stage("text", "text/plain", Encoding.UTF8.GetBytes(text)) },
            archive = new { present = true, artifact = Stage("working_archive", "application/pdf", archive) }
        });
        var outcome = contracts.Read(completed.ToJsonString());
        var hold = Path.Combine(root, "ocr-control", requestId, "holds", "obligation.json");
        Directory.CreateDirectory(Path.GetDirectoryName(hold)!);
        File.WriteAllText(hold, "{\"role\":\"acl_obligation\",\"released\":false}");
        return new(3, "materialize", intent, Receipt: new(7, completed["event_id"]!.GetValue<string>(),
            Digest(Encoding.UTF8.GetBytes(outcome)), "received"), Outcome: outcome);

        JsonElement Stage(string role, string type, byte[] bytes)
        {
            var id = Guid.NewGuid().ToString();
            var path = Path.Combine(root, "ocr", requestId, role, id);
            Directory.CreateDirectory(Path.GetDirectoryName(path)!);
            File.WriteAllBytes(path, bytes);
            return JsonSerializer.SerializeToElement(new { artifact_id = id, role, media_type = type,
                byte_length = bytes.Length, digest = Digest(bytes) });
        }
    }

    private async Task<(int Status, JsonElement Body)> Execute(OcrReprocessRequest request,
        int maximumResponseBytes = 131072, int maximumPdfBytes = 10485760, OcrEventContracts? runtimeContracts = null,
        string? correlation = null, string? body = null, Stream? bodyStream = null, int operationTimeoutMilliseconds = 2000)
    {
        var selected = runtimeContracts ?? contracts;
        var artifacts = new OcrFileArtifacts(Options.Create(new OcrConnectorOptions
        {
            ArtifactRoot = root, MaximumInputBytes = 10485760, MaximumPdfBytes = maximumPdfBytes, MaximumTextBytes = 1048576
        }), selected);
        var reprocess = new OcrReprocessingService(new OcrEventConnector(selected, new UnusedTransport(), artifacts,
            TimeSpan.FromSeconds(60), 8), new OcrReceiptMaterializer(selected, artifacts));
        var builder = WebApplication.CreateBuilder(new WebApplicationOptions { ContentRootPath = root });
        builder.Logging.ClearProviders();
        builder.Logging.AddProvider(new CaptureLogs(logs));
        builder.Services.AddSingleton(reprocess);
        builder.Services.AddOptions<OcrReprocessOptions>("intake").Configure(o =>
        {
            o.OperationTimeoutMilliseconds = operationTimeoutMilliseconds;
            o.MaximumResponseBytes = maximumResponseBytes;
        });
        await using var app = builder.Build();
        app.MapG4Intake(true);
        var endpoint = Assert.Single(((IEndpointRouteBuilder)app).DataSources.SelectMany(s => s.Endpoints));
        var context = new DefaultHttpContext { RequestServices = app.Services };
        context.Request.Scheme = "https";
        context.Request.ContentType = "application/json";
        context.Request.Headers["X-Correlation-ID"] = correlation ?? request.Intent.Context.CorrelationId;
        var envelope = JsonSerializer.SerializeToNode(request, OcrConnectorJson.Options)!.AsObject();
        foreach (var field in new[] { "reservation", "confirmation_handle" }) envelope.Remove(field);
        context.Request.Body = bodyStream ?? new MemoryStream(Encoding.UTF8.GetBytes(body ?? envelope.ToJsonString()));
        context.Response.Body = new MemoryStream();
        context.User = new ClaimsPrincipal(new ClaimsIdentity([new Claim("azp", "paperless-django-ocr")], "fixture"));
        await endpoint.RequestDelegate!(context);
        using var response = JsonDocument.Parse(((MemoryStream)context.Response.Body).ToArray());
        return (context.Response.StatusCode, response.RootElement.Clone());
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Bound_failed_outcome_is_explicit_and_never_successful_materialization(bool corruptReceipt)
    {
        var request = Request("application/pdf", "unused");
        var failed = JsonNode.Parse(request.Outcome!)!;
        failed["event_type"] = "OcrFailed";
        failed["payload"] = new JsonObject
        {
            ["disposition"] = "processing_failed", ["category"] = "deadline_exceeded",
            ["safe_code"] = "OCR_DEADLINE_EXCEEDED", ["retryable"] = false
        };
        var raw = contracts.Read(failed.ToJsonString());
        request = request with { Outcome = raw, Receipt = request.Receipt! with
            { BodyDigest = corruptReceipt ? new string('0', 64) : Digest(Encoding.UTF8.GetBytes(raw)) } };
        var (status, body) = await Execute(request);
        if (corruptReceipt)
        {
            Assert.Equal(400, status);
            Assert.Equal("APPLICATION_RECEIPT", body.GetProperty("error").GetString());
        }
        else
        {
            Assert.Equal(200, status);
            Assert.Equal("failed", body.GetProperty("status").GetString());
            Assert.False(body.TryGetProperty("result", out _));
            var failure = body.GetProperty("failure");
            Assert.Equal("OCR_DEADLINE_EXCEEDED", failure.GetProperty("safe_code").GetString());
            Assert.False(failure.GetProperty("retryable").GetBoolean());
            Assert.Equal(request.Intent.Context.RequestId, failure.GetProperty("request_id").GetString());
            Assert.Equal(request.Receipt!.BodyDigest, failure.GetProperty("receipt_digest").GetString());
        }
    }

    [Theory]
    [InlineData("application/pdf", "")]
    [InlineData("application/pdf", "Invoice café\nTOTAL 123\f")]
    [InlineData("image/jpeg", "")]
    [InlineData("image/jpeg", "Invoice café\nTOTAL 123\f")]
    public async Task Committed_pdf_and_jpeg_text_survives_materialization_after_admission_expiry(string media, string text)
    {
        var request = Request(media, text);
        var (status, body) = await Execute(request);
        Assert.Equal(200, status);
        Assert.Equal("materialized", body.GetProperty("status").GetString());
        Assert.Equal(text, body.GetProperty("result").GetProperty("text").GetString());
        Assert.Equal(32, body.GetProperty("result").GetProperty("working_archive").GetBytesFromBase64().Length);
        Assert.Contains(logs, line => line.Contains("TextCharacters=" + text.Length));
        Assert.DoesNotContain(logs, line => line.Contains("Invoice café"));
    }

    [Theory]
    [InlineData("application/pdf")]
    [InlineData("image/jpeg")]
    public async Task Django_options_intent_resolves_to_the_same_committed_snapshot(string media)
    {
        var request = Request(media, "saved service text");
        var snapshot = JsonNode.Parse(request.Intent.Snapshot)!;
        var options = snapshot["effective_options"]!.DeepClone();
        options["languages"] = string.Join('+', options["languages"]!.AsArray().Select(value => value!.GetValue<string>()));
        var supplied = JsonSerializer.Serialize(new { protocol = OcrRequestMapper.DocumentOptionsProtocol,
            effective_options = options, archive_intent = true });
        request = request with { Intent = request.Intent with { Snapshot = supplied } };
        var (status, response) = await Execute(request);
        Assert.Equal(200, status);
        Assert.Equal("saved service text", response.GetProperty("result").GetProperty("text").GetString());
        Assert.Equal(contracts.ReadSnapshot(snapshot.ToJsonString()).OptionsDigest,
            response.GetProperty("result").GetProperty("options_digest").GetString());
    }

    [Theory]
    [InlineData("receipt", "APPLICATION_RECEIPT", "execution")]
    [InlineData("engine", "ENGINE_BINDING", "execution")]
    [InlineData("artifact", "ARTIFACT_SIZE", "execution")]
    [InlineData("response", "MATERIALIZATION_RESPONSE_LIMIT", "response")]
    [InlineData("correlation", "REPROCESS_CORRELATION", "correlation")]
    [InlineData("contract", "REPROCESS_REQUEST", "envelope")]
    [InlineData("malformed", "REPROCESS_REQUEST", "envelope")]
    [InlineData("schema", "SCHEMA_INVALID", "execution")]
    public async Task Http_400_exposes_and_logs_the_exact_validation_without_payload(string defect, string code, string stage)
    {
        var request = Request("application/pdf", "private-text-do-not-log", defect == "response" ? 100000 : 32);
        if (defect == "receipt") request = request with { Receipt = request.Receipt! with { BodyDigest = new string('0', 64) } };
        if (defect == "schema")
        {
            var outcome = JsonNode.Parse(request.Outcome!)!;
            outcome["payload"]!["text"]!["artifact"]!["media_type"] = "application/pdf";
            var raw = outcome.ToJsonString();
            request = request with { Outcome = raw, Receipt = request.Receipt! with { BodyDigest = Digest(Encoding.UTF8.GetBytes(raw)) } };
        }
        var (status, body) = await Execute(request,
            maximumPdfBytes: defect == "artifact" ? 31 : 10485760,
            runtimeContracts: defect == "engine" ? new OcrEventContracts(Path.Combine(AppContext.BaseDirectory, "canonical-contracts"), new string('b', 64)) : null,
            correlation: defect == "correlation" ? "private-header-do-not-log" : null,
            body: defect == "contract" ? "{\"operation\":\"private-operation-do-not-log\"}" : defect == "malformed" ? "{private-body-do-not-log" : null);
        Assert.Equal(400, status);
        Assert.Equal(code, body.GetProperty("error").GetString());
        Assert.Contains(logs, line => line.Contains("SafeCode=" + code) && line.Contains("Stage=" + stage));
        if (defect is not ("contract" or "malformed")) Assert.Contains(logs, line => line.Contains(request.Intent.Context.RequestId));
        Assert.DoesNotContain(logs, line => line.Contains("do-not-log"));
    }

    [Fact]
    public async Task Connector_operation_timeout_is_504_with_its_own_safe_code()
    {
        using var body = new WaitingBody();
        var (status, response) = await Execute(Request("application/pdf", "synthetic"),
            bodyStream: body, operationTimeoutMilliseconds: 20);
        Assert.Equal(504, status);
        Assert.Equal("CONNECTOR_OPERATION_TIMEOUT", response.GetProperty("error").GetString());
        Assert.Contains(logs, line => line.Contains("Status=504") && line.Contains("SafeCode=CONNECTOR_OPERATION_TIMEOUT"));
    }

    private sealed class WaitingBody : MemoryStream
    {
        public override bool CanSeek => false;
        public override async ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken ct = default)
        {
            await Task.Delay(Timeout.Infinite, ct);
            return 0;
        }
    }

    private sealed class CaptureLogs(List<string> lines) : ILoggerProvider
    {
        public ILogger CreateLogger(string categoryName) => new CaptureLogger(lines);
        public void Dispose() { }
        private sealed class CaptureLogger(List<string> lines) : ILogger
        {
            public IDisposable? BeginScope<TState>(TState state) where TState : notnull => null;
            public bool IsEnabled(LogLevel level) => true;
            public void Log<TState>(LogLevel level, EventId id, TState state, Exception? error, Func<TState, Exception?, string> formatter)
                => lines.Add(formatter(state, error));
        }
    }

    private sealed class UnusedTransport : IOcrEventTransport
    {
        public string OutcomeStream => throw new InvalidOperationException();
        public string OutcomeGroup => throw new InvalidOperationException();
        public Task PublishAsync(string body, DateTimeOffset expires, CancellationToken ct) => throw new InvalidOperationException();
        public Task<IReadOnlyList<OcrDelivery>> ReceiveAsync(CancellationToken ct) => throw new InvalidOperationException();
        public string? Verify(OcrDelivery delivery) => throw new InvalidOperationException();
        public Task AcknowledgeAsync(string id, CancellationToken ct) => throw new InvalidOperationException();
    }

    public void Dispose() => Directory.Delete(root, true);
}
