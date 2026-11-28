namespace PaperlessAcl.Ocr.Infrastructure;

/// <summary>
/// Historical v1 file exchange by object key, implemented by memory or S3 adapters.
/// The active G5 connector instead reads held artifacts from the configured shared volume.
/// </summary>
public interface IClaimCheckStore
{
    /// <summary>Stores historical claim-check content at the supplied object key.</summary>
    /// <param name="objectKey">Historical contract object key; no new prefix is invented.</param>
    /// <param name="content">Caller-supplied document stream read by the historical claim-check adapter.</param>
    /// <param name="contentType">Optional declared historical object media type.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    Task PutAsync(string objectKey, Stream content, string? contentType = null, CancellationToken ct = default);

    /// <summary>Returns an owned historical content stream, or null when absent.</summary>
    /// <param name="objectKey">Historical contract object key; no new prefix is invented.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding an owned historical object content stream, or null for a missing object.</returns>
    Task<Stream?> GetAsync(string objectKey, CancellationToken ct = default);

    /// <summary>Deletes the historical claim-check object selected by key.</summary>
    /// <param name="objectKey">Historical contract object key; no new prefix is invented.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    Task DeleteAsync(string objectKey, CancellationToken ct = default);
}
