using System.Collections.Concurrent;

namespace PaperlessAcl.Ocr.Infrastructure;

/// <summary>
/// In-memory Claim Check. For tests and local development only.
/// </summary>
public sealed class InMemoryClaimCheckStore : IClaimCheckStore
{
    /// <summary>Process-local object-key content; restart loses all retained bytes.</summary>
    private readonly ConcurrentDictionary<string, byte[]> _objects = new();

    /// <summary>Copies supplied content into process-local storage.</summary>
    /// <param name="objectKey">Historical contract object key; no new prefix is invented.</param>
    /// <param name="content">Caller-supplied document stream read by the historical claim-check adapter.</param>
    /// <param name="contentType">Optional declared historical object media type.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    public async Task PutAsync(string objectKey, Stream content, string? contentType = null, CancellationToken ct = default)
    {
        using var buffer = new MemoryStream();
        await content.CopyToAsync(buffer, ct);
        _objects[objectKey] = buffer.ToArray();
    }

    /// <summary>Returns a read-only memory stream for a stored object, or null.</summary>
    /// <param name="objectKey">Historical contract object key; no new prefix is invented.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding an owned historical object content stream, or null for a missing object.</returns>
    public Task<Stream?> GetAsync(string objectKey, CancellationToken ct = default)
    {
        if (_objects.TryGetValue(objectKey, out var bytes))
        {
            return Task.FromResult<Stream?>(new MemoryStream(bytes, writable: false));
        }

        return Task.FromResult<Stream?>(null);
    }

    /// <summary>Removes a process-local historical object if present.</summary>
    /// <param name="objectKey">Historical contract object key; no new prefix is invented.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    public Task DeleteAsync(string objectKey, CancellationToken ct = default)
    {
        _objects.TryRemove(objectKey, out _);
        return Task.CompletedTask;
    }
}
