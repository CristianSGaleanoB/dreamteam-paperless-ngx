using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Adapters;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Ocr.Models.Contract;
using PaperlessAcl.Ocr.Models.Legacy;

namespace PaperlessAcl.Tests;

public sealed class IdempotencyTests
{
    [Fact]
    public async Task RedeliveredCompletion_IsRejectedAsDuplicate()
    {
        var store = new InMemoryJobStore();
        var claimCheck = new InMemoryClaimCheckStore();
        EventEnvelope<OcrCompletedPayload>? completion = null;
        var client = new RecordingOcrServiceClient((request, ct) =>
        {
            completion = TestEvents.Completed(request, archiveObjectKey: null);
            return Task.FromResult(completion);
        });
        var adapter = new OcrAclAdapter(client, store, claimCheck);
        var document = new LegacyConsumableDocument(
            "/tmp/a.pdf", "a.pdf", "application/pdf", "c", DocumentId: 1024);

        var first = await adapter.ProcessDocumentAsync(document, new LegacyOcrConfig());
        Assert.True(first.IsSuccess);

        var second = await adapter.HandleOcrCompletedEventAsync(completion!, document.DocumentId);

        Assert.False(second.IsSuccess);
        Assert.Equal(OcrErrorCodes.DuplicateEvent, second.ErrorCode);
        Assert.False(second.IsRetryable);
    }

    [Fact]
    public async Task CompletionWithoutOutcome_IsRejectedAsInvalid()
    {
        var adapter = new OcrAclAdapter(
            new MockOcrServiceClient(), new InMemoryJobStore());
        var broken = new EventEnvelope<OcrCompletedPayload>(
            Guid.NewGuid(), "ocr.completed", "1.0", Guid.NewGuid(), Guid.NewGuid(),
            "00-trace", DateTimeOffset.UtcNow,
            new OcrCompletedPayload("", null, null, null, 0, 0, "mock"));

        var result = await adapter.HandleOcrCompletedEventAsync(broken);

        Assert.False(result.IsSuccess);
        Assert.Equal(OcrErrorCodes.InvalidEvent, result.ErrorCode);
    }
}
