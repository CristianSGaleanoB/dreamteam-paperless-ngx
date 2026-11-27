using System.Text.Json;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Ocr.Interfaces;
using PaperlessAcl.Ocr.Models.Legacy;

namespace PaperlessAcl.Service.Endpoints;

/// <summary>Separately enabled historical v1 processing/status routes plus static host health responses.</summary>
public static class OcrEndpoints
{
    /// <summary>Case-insensitive JSON options retained for historical multipart fields.</summary>
    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        PropertyNameCaseInsensitive = true,
    };

    /// <summary>Maps historical process/status routes conditionally and static live/ready responses unconditionally.</summary>
    /// <param name="app">Existing host whose separately gated OCR routes are mapped.</param>
    /// <param name="historicalEnabled">Whether retained historical processing/status routes should be mapped.</param>
    public static void MapOcrEndpoints(this WebApplication app, bool historicalEnabled = true)
    {
        if (historicalEnabled)
        {
            app.MapPost("/api/ocr/process", ProcessAsync).DisableAntiforgery();
            app.MapGet("/api/ocr/jobs/{jobId:guid}", GetJobStatusAsync);
        }
        app.MapGet("/health/live", () => Results.Ok(new { status = "Healthy" }));
        app.MapGet("/health/ready", () => Results.Ok(new { status = "Ready" }));
    }

    /// <summary>Reads historical multipart document/config/file fields and delegates to the retained v1 adapter.</summary>
    /// <param name="request">Historical multipart HTTP request containing legacy document, configuration and optional input file fields.</param>
    /// <param name="adapter">Retained historical v1 ACL adapter.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the bounded HTTP status or JSON response described by this endpoint.</returns>
    private static async Task<IResult> ProcessAsync(
        HttpRequest request,
        IOcrAclAdapter adapter,
        CancellationToken ct)
    {
        if (!request.HasFormContentType)
        {
            return Results.BadRequest(new { error = "Expected multipart/form-data with file and document." });
        }

        var form = await request.ReadFormAsync(ct);
        var file = form.Files.GetFile("file");
        var documentJson = form["document"].ToString();
        var configJson = form["config"].ToString();

        if (file is null || string.IsNullOrWhiteSpace(documentJson))
        {
            return Results.BadRequest(new { error = "Missing file or document in the form." });
        }

        LegacyConsumableDocument? document;
        try
        {
            document = JsonSerializer.Deserialize<LegacyConsumableDocument>(documentJson, JsonOptions);
        }
        catch (JsonException)
        {
            return Results.BadRequest(new { error = "The document field is not valid JSON." });
        }

        if (document is null || string.IsNullOrWhiteSpace(document.MimeType))
        {
            return Results.BadRequest(new { error = "The document is missing required fields." });
        }

        LegacyOcrConfig config;
        try
        {
            config = string.IsNullOrWhiteSpace(configJson)
                ? new LegacyOcrConfig()
                : JsonSerializer.Deserialize<LegacyOcrConfig>(configJson, JsonOptions) ?? new LegacyOcrConfig();
        }
        catch (JsonException)
        {
            return Results.BadRequest(new { error = "The config field is not valid JSON." });
        }

        await using var input = file.OpenReadStream();
        var result = await adapter.ProcessDocumentAsync(document, config, input, ct);
        return Results.Ok(result);
    }

    /// <summary>Returns historical local job status or not-found without using it as active OCR result authority.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="statusClient">Historical read-only local job-status adapter.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the bounded HTTP status or JSON response described by this endpoint.</returns>
    private static async Task<IResult> GetJobStatusAsync(
        Guid jobId,
        IOcrStatusClient statusClient,
        CancellationToken ct)
    {
        var status = await statusClient.GetJobStatusAsync(jobId, ct);
        return status is null ? Results.NotFound() : Results.Ok(status);
    }
}
