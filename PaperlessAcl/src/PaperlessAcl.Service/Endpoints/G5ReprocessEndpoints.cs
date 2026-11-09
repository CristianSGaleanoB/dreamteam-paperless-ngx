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
        IOptionsMonitor<G5ReprocessOptions> options, CancellationToken ct)
        => Execute(context, reprocess, options.Get("intake"), true, ct);

    private static Task<IResult> ExecuteAsync(HttpContext context, G5Reprocess reprocess,
        IOptions<G5ReprocessOptions> options, CancellationToken ct)
        => Execute(context, reprocess, options.Value, false, ct);

    private static async Task<IResult> Execute(HttpContext context, G5Reprocess reprocess,
        G5ReprocessOptions options, bool intake, CancellationToken ct)
    {
        if (!context.Request.IsHttps) return Results.BadRequest(new { error = "CONNECTOR_HTTPS_REQUIRED" });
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
                return Results.BadRequest(new { error = "REPROCESS_REQUEST" });
            string[] allowed = operationName.GetString() switch
            {
                "dispatch" => ["version", "operation", "intent", "reservation"],
                "receive" => ["version", "operation", "intent"],
                "confirm" => ["version", "operation", "intent", "confirmation_handle", "receipt"],
                "materialize" => ["version", "operation", "intent", "receipt", "outcome"],
                _ => []
            };
            var names = root.EnumerateObject().Select(p => p.Name).ToArray();
            if (names.Length != allowed.Length || names.Distinct(StringComparer.Ordinal).Count() != allowed.Length ||
                names.Any(name => !allowed.Contains(name, StringComparer.Ordinal)))
                return Results.BadRequest(new { error = "REPROCESS_REQUEST" });
            var request = root.Deserialize<G5ReprocessRequest>(G5ConnectorJson.Options);
            if (request?.Intent?.Context is not { } identity ||
                context.Request.Headers["X-Correlation-ID"].ToString() != identity.CorrelationId ||
                !Guid.TryParseExact(identity.CorrelationId, "D", out var correlation) || correlation.ToString() != identity.CorrelationId)
                return Results.BadRequest(new { error = "REPROCESS_CORRELATION" });
            var result = intake
                ? await reprocess.ExecuteIntakeAsync(request, context.User.FindFirst("azp")!.Value, operation.Token)
                : await reprocess.ExecuteAsync(request, context.User.FindFirst("azp")!.Value, operation.Token);
            var raw = JsonSerializer.SerializeToUtf8Bytes(result, G5ConnectorJson.Options);
            if (raw.Length > options.MaximumResponseBytes) throw new ContractException("MATERIALIZATION_RESPONSE_LIMIT");
            operation.Token.ThrowIfCancellationRequested();
            return Results.Bytes(raw, "application/json");
        }
        catch (ContractException error) { return Results.BadRequest(new { error = error.Code }); }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        { return Results.StatusCode(StatusCodes.Status504GatewayTimeout); }
        catch (Exception error) when (error is JsonException or KeyNotFoundException or InvalidOperationException or ArgumentException)
        { return Results.BadRequest(new { error = "REPROCESS_REQUEST" }); }
    }
}
