using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.Extensions.Options;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.G5;

namespace PaperlessAcl.Service.Endpoints;

public static class G5ReprocessEndpoints
{
    public static void MapG5Reprocess(this WebApplication app, bool enabled)
    {
        if (enabled) app.MapPost("/api/ocr/g5/reprocess", ExecuteAsync).RequireAuthorization(G5ConnectorAuthentication.Policy);
    }

    public static void MapG4Intake(this WebApplication app, bool enabled)
    {
        if (enabled) app.MapPost("/api/ocr/g5/intake", ExecuteIntakeAsync).RequireAuthorization(G5ConnectorAuthentication.Policy);
    }

    private static Task<IResult> ExecuteIntakeAsync(HttpContext context, G5Reprocess reprocess,
        IOptionsMonitor<G5ReprocessOptions> options, ILogger<G5Reprocess> logger, CancellationToken ct)
        => Execute(context, reprocess, options.Get("intake"), true, logger, ct);

    private static Task<IResult> ExecuteAsync(HttpContext context, G5Reprocess reprocess,
        IOptions<G5ReprocessOptions> options, ILogger<G5Reprocess> logger, CancellationToken ct)
        => Execute(context, reprocess, options.Value, false, logger, ct);

    private static async Task<IResult> Execute(HttpContext context, G5Reprocess reprocess,
        G5ReprocessOptions options, bool intake, ILogger<G5Reprocess> logger, CancellationToken ct)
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
            var request = root.Deserialize<G5ReprocessRequest>(G5ConnectorJson.Options);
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
            var raw = JsonSerializer.SerializeToUtf8Bytes(result, G5ConnectorJson.Options);
            responseBytes = raw.Length;
            if (raw.Length > options.MaximumResponseBytes) throw new ContractException("MATERIALIZATION_RESPONSE_LIMIT");
            operation.Token.ThrowIfCancellationRequested();
            if (result is G5MaterializedResponse materialized)
            {
                var value = materialized.Result;
                var text = Encoding.UTF8.GetBytes(value.Text);
                logger.LogInformation("G5 materialized: RequestId={RequestId} CorrelationId={CorrelationId} ReceiptId={ReceiptId} TextCharacters={TextCharacters} TextBytes={TextBytes} TextSha256={TextSha256} ArchiveBytes={ArchiveBytes}",
                    requestId, correlationId, value.ReceiptId, value.Text.Length, text.Length,
                    Convert.ToHexStringLower(SHA256.HashData(text)), value.WorkingArchive?.Length);
            }
            else if (result is G5FailedResponse failed)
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

        IResult Reject(string code, int status = StatusCodes.Status400BadRequest)
        {
            logger.LogWarning("G5 connector rejected: Operation={Operation} Stage={Stage} Status={Status} SafeCode={SafeCode} RequestId={RequestId} CorrelationId={CorrelationId} ResponseBytes={ResponseBytes} MaximumResponseBytes={MaximumResponseBytes}",
                name, stage, status, code, requestId, correlationId, responseBytes, options.MaximumResponseBytes);
            return Results.Json(new { error = code }, statusCode: status);
        }
    }

    private static string SafeIdentity(string? value) => Guid.TryParseExact(value, "D", out var id) && id.ToString() == value
        ? value : "invalid";
}
