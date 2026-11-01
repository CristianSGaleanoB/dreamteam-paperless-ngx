using System.Collections.Concurrent;

namespace PaperlessAcl.Ocr.Infrastructure;

/// <summary>
/// In-memory Claim Check. For tests and local development only.
/// </summary>
public sealed class InMemoryClaimCheckStore : IClaimCheckStore
{
    private readonly ConcurrentDictionary<string, byte[]> _objects = new();

    public async Task PutAsync(string objectKey, Stream content, string? contentType = null, CancellationToken ct = default)
    {
        using var buffer = new MemoryStream();
        await content.CopyToAsync(buffer, ct);
        _objects[objectKey] = buffer.ToArray();
    }

    public Task<Stream?> GetAsync(string objectKey, CancellationToken ct = default)
    {
        if (_objects.TryGetValue(objectKey, out var bytes))
        {
            return Task.FromResult<Stream?>(new MemoryStream(bytes, writable: false));
        }

        return Task.FromResult<Stream?>(null);
    }

    public Task DeleteAsync(string objectKey, CancellationToken ct = default)
    {
        _objects.TryRemove(objectKey, out _);
        return Task.CompletedTask;
    }
}
