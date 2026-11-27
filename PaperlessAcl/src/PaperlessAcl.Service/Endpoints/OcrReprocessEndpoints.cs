using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.Extensions.Options;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.Events;

namespace PaperlessAcl.Service.Endpoints;

/// <summary>Protected HTTPS JSON entries for authoritative intake/reprocess exchange and receipt materialization.</summary>
public static class OcrReprocessEndpoints
{
    /// <summary>Maps the separately enabled existing-document connector route.</summary>
    /// <param name="app">Existing host whose separately gated OCR routes are mapped.</param>
    /// <param name="enabled">Explicit capability gate for this endpoint group.</param>
    public static void MapOcrReprocessing(this WebApplication app, bool enabled)
    {
        if (enabled) app.MapPost("/api/ocr/g5/reprocess", ExecuteAsync).RequireAuthorization(OcrConnectorAuthentication.Policy);
    }

    /// <summary>Maps the separately enabled intake connector route.</summary>
    /// <param name="app">Existing host whose separately gated OCR routes are mapped.</param>
    /// <param name="enabled">Explicit capability gate for this endpoint group.</param>
    public static void MapG4Intake(this WebApplication app, bool enabled)
    {
        if (enabled) app.MapPost("/api/ocr/g5/intake", ExecuteIntakeAsync).RequireAuthorization(OcrConnectorAuthentication.Policy);
    }

    /// <summary>Uses named intake limits for an authoritative intake connector operation.</summary>
    /// <param name="context">Authenticated HTTP request context and bounded response destination.</param>
    /// <param name="reprocess">Authoritative connector and receipt materialization service.</param>
    /// <param name="options">Named authoritative connector enablement and finite request/execution limits.</param>
    /// <param name="logger">Structured logger used for payload-free processing and failure observations.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the bounded HTTP status or JSON response described by this endpoint.</returns>
    private static Task<IResult> ExecuteIntakeAsync(HttpContext context, OcrReprocessingService reprocess,
        IOptionsMonitor<OcrReprocessOptions> options, ILogger<OcrReprocessingService> logger, CancellationToken ct)
        => Execute(context, reprocess, options.Get("intake"), true, logger, ct);

    /// <summary>Uses existing-document limits for an authoritative reprocess connector operation.</summary>
    /// <param name="context">Authenticated HTTP request context and bounded response destination.</param>
    /// <param name="reprocess">Authoritative connector and receipt materialization service.</param>
    /// <param name="options">Named authoritative connector enablement and finite request/execution limits.</param>
    /// <param name="logger">Structured logger used for payload-free processing and failure observations.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the bounded HTTP status or JSON response described by this endpoint.</returns>
    private static Task<IResult> ExecuteAsync(HttpContext context, OcrReprocessingService reprocess,
        IOptions<OcrReprocessOptions> options, ILogger<OcrReprocessingService> logger, CancellationToken ct)
        => Execute(context, reprocess, options.Value, false, logger, ct);

    /// <summary>Enforces exact operation fields, correlation header, finite execution and response bounds before returning receipt-bound evidence.</summary>
    /// <param name="context">Authenticated HTTP request context and bounded response destination.</param>
    /// <param name="reprocess">Authoritative connector and receipt materialization service.</param>
    /// <param name="options">Named authoritative connector enablement and finite request/execution limits.</param>
    /// <param name="logger">Structured logger used for payload-free processing and failure observations.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <param name="intake">Whether the operation targets pre-document intake rather than an existing document.</param>
    /// <returns>A task yielding the bounded HTTP status or JSON response described by this endpoint.</returns>
    private static async Task<IResult> Execute(HttpContext context, OcrReprocessingService reprocess,
        OcrReprocessOptions options, bool intake, ILogger<OcrReprocessingService> logger, CancellationToken ct)
    {
        var name = "unknown";
        var stage = "envelope";
        var requestId = "invalid";
        var correlationId = "invalid";
        int? responseBytes = null;
        if (!context.Request.IsHttps) return Reject("CONNECTOR_HTTPS_REQUIRED");
        if (!context.Request.HasJsonContentType()) return Results.StatusCode(StatusCodes.Status415UnsupportedMediaType);
        var limit = context.Features.Get<Microsoft.AspNetCore.Http.Features.IHttpMaxRequestBodySizeFeature>();
        if (limit is not null) limit.MaxRequestBodySize = 131072;
        using var operation = CancellationTokenSource.CreateLinkedTokenSource(ct);
        operation.CancelAfter(options.OperationTimeoutMilliseconds);
        try
        {
            using var document = await JsonDocument.ParseAsync(context.Request.Body, cancellationToken: operation.Token);
            var root = document.RootElement;
            if (root.ValueKind != JsonValueKind.Object || !root.TryGetProperty("operation", out var operationName))
                return Reject("REPROCESS_REQUEST");
            string[] allowed = operationName.GetString() switch
            {
                "dispatch" => ["version", "operation", "intent", "reservation"],
                "receive" => ["version", "operation", "intent"],
                "confirm" => ["version", "operation", "intent", "confirmation_handle", "receipt"],
                "materialize" => ["version", "operation", "intent", "receipt", "outcome"],
                _ => []
            };
            if (allowed.Length > 0) name = operationName.GetString()!;
            var names = root.EnumerateObject().Select(p => p.Name).ToArray();
            if (names.Length != allowed.Length || names.Distinct(StringComparer.Ordinal).Count() != allowed.Length ||
                names.Any(name => !allowed.Contains(name, StringComparer.Ordinal)))
                return Reject("REPROCESS_REQUEST");
            var request = root.Deserialize<OcrReprocessRequest>(OcrConnectorJson.Options);
            requestId = SafeIdentity(request?.Intent?.Context?.RequestId);
            correlationId = SafeIdentity(request?.Intent?.Context?.CorrelationId);
            stage = "correlation";
            if (request?.Intent?.Context is not { } identity ||
                context.Request.Headers["X-Correlation-ID"].ToString() != identity.CorrelationId ||
                !Guid.TryParseExact(identity.CorrelationId, "D", out var correlation) || correlation.ToString() != identity.CorrelationId)
                return Reject("REPROCESS_CORRELATION");
            stage = "execution";
            var result = intake
                ? await reprocess.ExecuteIntakeAsync(request, context.User.FindFirst("azp")!.Value, operation.Token)
                : await reprocess.ExecuteAsync(request, context.User.FindFirst("azp")!.Value, operation.Token);
            stage = "response";
            var raw = JsonSerializer.SerializeToUtf8Bytes(result, OcrConnectorJson.Options);
            responseBytes = raw.Length;
            if (raw.Length > options.MaximumResponseBytes) throw new ContractException("MATERIALIZATION_RESPONSE_LIMIT");
            operation.Token.ThrowIfCancellationRequested();
            if (result is OcrMaterializedResponse materialized)
            {
                var value = materialized.Result;
                var text = Encoding.UTF8.GetBytes(value.Text);
                logger.LogInformation("G5 materialized: RequestId={RequestId} CorrelationId={CorrelationId} ReceiptId={ReceiptId} TextCharacters={TextCharacters} TextBytes={TextBytes} TextSha256={TextSha256} ArchiveBytes={ArchiveBytes}",
                    requestId, correlationId, value.ReceiptId, value.Text.Length, text.Length,
                    Convert.ToHexStringLower(SHA256.HashData(text)), value.WorkingArchive?.Length);
            }
            else if (result is OcrFailedResponse failed)
            {
                logger.LogWarning("G5 terminal failure: RequestId={RequestId} CorrelationId={CorrelationId} ReceiptId={ReceiptId} Category={Category} SafeCode={SafeCode} Retryable={Retryable}",
                    requestId, correlationId, failed.Failure.ReceiptId, failed.Failure.Category,
                    failed.Failure.SafeCode, failed.Failure.Retryable);
            }
            return Results.Bytes(raw, "application/json");
        }
        catch (ContractException error) { return Reject(error.Code); }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        { return Reject("CONNECTOR_OPERATION_TIMEOUT", StatusCodes.Status504GatewayTimeout); }
        catch (Exception error) when (error is JsonException or KeyNotFoundException or InvalidOperationException or ArgumentException)
        { return Reject("REPROCESS_REQUEST"); }

        // Returns and logs a bounded safe rejection with operation-stage identity only.
        IResult Reject(string code, int status = StatusCodes.Status400BadRequest)
        {
            logger.LogWarning("G5 connector rejected: Operation={Operation} Stage={Stage} Status={Status} SafeCode={SafeCode} RequestId={RequestId} CorrelationId={CorrelationId} ResponseBytes={ResponseBytes} MaximumResponseBytes={MaximumResponseBytes}",
                name, stage, status, code, requestId, correlationId, responseBytes, options.MaximumResponseBytes);
            return Results.Json(new { error = code }, statusCode: status);
        }
    }

    /// <summary>Returns a canonical GUID or the fixed invalid marker for safe structured diagnostics.</summary>
    /// <param name="value">Supplied request identity to validate for safe diagnostic logging.</param>
    /// <returns>A canonical GUID or the fixed invalid diagnostic marker.</returns>
    private static string SafeIdentity(string? value) => Guid.TryParseExact(value, "D", out var id) && id.ToString() == value
        ? value : "invalid";
}
