using System.Text;
using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Adapters;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Ocr.Models.Legacy;

namespace PaperlessAcl.Tests;

public sealed class HappyPathTests
{
    [Fact]
    public async Task ProcessDocumentAsync_ReturnsTranslatedLegacyResult()
    {
        var store = new InMemoryJobStore();
        var claimCheck = new InMemoryClaimCheckStore();
        var adapter = new OcrAclAdapter(
            new MockOcrServiceClient(claimCheck),
            store,
            claimCheck);
        var document = new LegacyConsumableDocument(
            "/tmp/subido.pdf", "subido.pdf", "application/pdf", "checksum-1", SizeBytes: 11);
        using var input = new MemoryStream(Encoding.UTF8.GetBytes("fake-bytes!"));

        var result = await adapter.ProcessDocumentAsync(
            document, new LegacyOcrConfig(Mode: "skip_noarchive"), input);

        Assert.True(result.IsSuccess);
        Assert.NotEqual(Guid.Empty, result.JobId);
        Assert.Equal("mock extracted text", result.Value!.ExtractedText);
        Assert.Equal("SUCCESS", result.Value.TaskStatus);
        Assert.NotNull(result.Value.ArchiveFilename);
        Assert.NotNull(result.Value.ArchiveChecksum);

        var archiveBytes = Convert.FromBase64String(result.Value.ArchiveContentBase64!);
        Assert.Equal("%PDF-1.4", Encoding.ASCII.GetString(archiveBytes, 0, 8));
    }

    [Fact]
    public async Task ProcessDocumentAsync_UploadsInputAndCleansUpOnSuccess()
    {
        var store = new InMemoryJobStore();
        var claimCheck = new RecordingClaimCheckStore();
        var client = new RecordingOcrServiceClient((request, ct) =>
            Task.FromResult(TestEvents.Completed(request, archiveObjectKey: null)));
        var adapter = new OcrAclAdapter(client, store, claimCheck);
        var document = new LegacyConsumableDocument(
            "/tmp/a.pdf", "a.pdf", "application/pdf", "c", SizeBytes: 3);
        using var input = new MemoryStream("abc"u8.ToArray());

        var result = await adapter.ProcessDocumentAsync(document, new LegacyOcrConfig(), input);

        Assert.True(result.IsSuccess);
        Assert.Single(client.Requests);
        Assert.Equal("1.0", client.Requests[0].SchemaVersion);
        Assert.Equal("auto", client.Requests[0].Payload.Options.Mode);

        var objectKey = client.Requests[0].Payload.ObjectKey;
        Assert.Equal([objectKey], claimCheck.Puts);
        Assert.Equal([objectKey], claimCheck.Deletes);
        Assert.Null(await claimCheck.GetAsync(objectKey));
    }
}
