using System.Text.Json;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Ocr.Interfaces;
using PaperlessAcl.Ocr.Models.Legacy;

namespace PaperlessAcl.Service.Endpoints;

public static class OcrEndpoints
{
    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        PropertyNameCaseInsensitive = true,
    };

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

    private static async Task<IResult> GetJobStatusAsync(
        Guid jobId,
        IOcrStatusClient statusClient,
        CancellationToken ct)
    {
        var status = await statusClient.GetJobStatusAsync(jobId, ct);
        return status is null ? Results.NotFound() : Results.Ok(status);
    }
}
