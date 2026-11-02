using System.Text.Json;
using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Models.Contract;

namespace PaperlessAcl.Tests;

/// <summary>
/// The versioned contract examples must deserialize into the v1 models.
/// If a required field changes, these tests fail.
/// </summary>
public sealed class ContractTests
{
    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        PropertyNameCaseInsensitive = true,
    };

    [Fact]
    public void DocumentReceivedExample_MatchesV1Models()
    {
        var json = File.ReadAllText(Path.Combine("contracts", "document-received.example.json"));

        var envelope = JsonSerializer.Deserialize<EventEnvelope<DocumentReceivedPayload>>(json, JsonOptions);

        Assert.NotNull(envelope);
        Assert.Equal("ocr.document-received", envelope.EventType);
        Assert.Equal("1.0", envelope.SchemaVersion);
        Assert.Equal(OcrTriggers.Consume, envelope.Payload.Trigger);
        Assert.Equal("application/pdf", envelope.Payload.MimeType);
        Assert.Equal("eng", envelope.Payload.Options.Language);
        Assert.True(envelope.Payload.Options.ProduceArchive);
        Assert.StartsWith($"jobs/{envelope.JobId}/input/", envelope.Payload.ObjectKey);
    }

    [Fact]
    public void OcrCompletedExample_MatchesV1Models()
    {
        var json = File.ReadAllText(Path.Combine("contracts", "ocr-completed.example.json"));

        var envelope = JsonSerializer.Deserialize<EventEnvelope<OcrCompletedPayload>>(json, JsonOptions);

        Assert.NotNull(envelope);
        Assert.Equal("ocr.completed", envelope.EventType);
        Assert.Equal("1.0", envelope.SchemaVersion);
        Assert.Equal(OcrOutcomes.Success, envelope.Payload.Outcome);
        Assert.NotNull(envelope.Payload.ExtractedText);
        Assert.StartsWith($"jobs/{envelope.JobId}/output/", envelope.Payload.ArchiveObjectKey);
        Assert.False(envelope.Payload.Retryable);
    }
}
