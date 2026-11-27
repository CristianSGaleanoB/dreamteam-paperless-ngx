using System.Text.Json;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Comparison;
using PaperlessAcl.Ocr.Infrastructure.Events;

namespace PaperlessAcl.Service.Endpoints;

/// <summary>Protected HTTPS JSON entry for receipt-bound synthetic comparison.</summary>
public static class OcrComparisonEndpoints
{
    /// <summary>Maps compare-only diagnostics when explicitly enabled.</summary>
    /// <param name="app">Existing host whose separately gated OCR routes are mapped.</param>
    /// <param name="enabled">Explicit capability gate for this endpoint group.</param>
    public static void MapOcrComparison(this WebApplication app, bool enabled)
    {
        if (!enabled) return;
        app.MapPost("/api/ocr/g5/comparison", ExecuteAsync).RequireAuthorization(OcrConnectorAuthentication.Policy);
    }

    /// <summary>Validates bounded HTTPS comparison JSON and returns checked evidence or a safe contract rejection.</summary>
    /// <param name="context">Authenticated HTTP request context and bounded response destination.</param>
    /// <param name="comparison">Receipt-bound synthetic evidence comparator.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the bounded HTTP status or JSON response described by this endpoint.</returns>
    private static async Task<IResult> ExecuteAsync(HttpContext context, OcrComparison comparison, CancellationToken ct)
    {
        if (!context.Request.IsHttps) return Results.BadRequest(new { error = "CONNECTOR_HTTPS_REQUIRED" });
        if (!context.Request.HasJsonContentType()) return Results.StatusCode(StatusCodes.Status415UnsupportedMediaType);
        var limit = context.Features.Get<Microsoft.AspNetCore.Http.Features.IHttpMaxRequestBodySizeFeature>();
        if (limit is not null) limit.MaxRequestBodySize = 131072;
        try
        {
            var request = await JsonSerializer.DeserializeAsync<OcrComparisonRequest>(context.Request.Body, OcrConnectorJson.Options, ct);
            if (request is null || request.Intent?.Context is null || request.Receipt is null || request.Reference is null ||
                request.Outcome is null || request.Reference.EngineManifestDigest is null)
                return Results.BadRequest(new { error = "COMPARISON_REQUEST" });
            return Results.Json(await comparison.CompareAsync(request, ct), OcrConnectorJson.Options);
        }
        catch (ContractException error) { return Results.BadRequest(new { error = error.Code }); }
        catch (Exception error) when (error is JsonException or KeyNotFoundException or InvalidOperationException or ArgumentException)
        { return Results.BadRequest(new { error = "COMPARISON_REQUEST" }); }
    }
}
