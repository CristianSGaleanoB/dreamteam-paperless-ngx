using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Adapters;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Ocr.Models.Contract;
using PaperlessAcl.Ocr.Models.Legacy;

namespace PaperlessAcl.Tests;

public sealed class FailureAndTimeoutTests
{
    private static LegacyConsumableDocument Document() =>
        new("/tmp/a.pdf", "a.pdf", "application/pdf", "c");

    [Fact]
    public async Task SlowService_ReturnsTimeoutAfterBoundedRetries()
    {
        var store = new InMemoryJobStore();
        var adapter = new OcrAclAdapter(
            new MockOcrServiceClient(behavior: new MockOcrBehavior(Latency: TimeSpan.FromMilliseconds(800))),
            store,
            maxRetries: 2,
            timeout: TimeSpan.FromMilliseconds(150));

        var result = await adapter.ProcessDocumentAsync(Document(), new LegacyOcrConfig());

        Assert.False(result.IsSuccess);
        Assert.Equal(OcrErrorCodes.Timeout, result.ErrorCode);
        Assert.True(result.IsRetryable);
        Assert.Equal(3, result.Attempts);
    }

    [Fact]
    public async Task ThrowingService_ReturnsServiceUnavailable()
    {
        var store = new InMemoryJobStore();
        var adapter = new OcrAclAdapter(
            new MockOcrServiceClient(behavior: new MockOcrBehavior(Throw: new HttpRequestException("503"))),
            store,
            maxRetries: 1,
            timeout: TimeSpan.FromSeconds(5));

        var result = await adapter.ProcessDocumentAsync(Document(), new LegacyOcrConfig());

        Assert.False(result.IsSuccess);
        Assert.Equal(OcrErrorCodes.ServiceUnavailable, result.ErrorCode);
        Assert.True(result.IsRetryable);
        Assert.Equal(2, result.Attempts);
    }

    [Fact]
    public async Task FailedOutcome_MapsToTypedFailure()
    {
        var store = new InMemoryJobStore();
        var client = new RecordingOcrServiceClient((request, ct) =>
            Task.FromResult(TestEvents.Completed(request, OcrOutcomes.Corrupt)));
        var adapter = new OcrAclAdapter(client, store);

        var result = await adapter.ProcessDocumentAsync(Document(), new LegacyOcrConfig());

        Assert.False(result.IsSuccess);
        Assert.Equal(OcrOutcomes.Corrupt, result.ErrorCode);
    }

    [Fact]
    public async Task AnnouncedArchiveWithoutBytes_ReturnsArchiveMissing()
    {
        var store = new InMemoryJobStore();
        var claimCheck = new InMemoryClaimCheckStore();
        var client = new RecordingOcrServiceClient((request, ct) =>
            Task.FromResult(TestEvents.Completed(request)));
        var adapter = new OcrAclAdapter(client, store, claimCheck);

        var result = await adapter.ProcessDocumentAsync(Document(), new LegacyOcrConfig());

        Assert.False(result.IsSuccess);
        Assert.Equal(OcrErrorCodes.ArchiveMissing, result.ErrorCode);
        Assert.False(result.IsRetryable);
    }
}
