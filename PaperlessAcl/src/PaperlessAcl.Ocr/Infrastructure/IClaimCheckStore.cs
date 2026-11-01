namespace PaperlessAcl.Ocr.Infrastructure;

/// <summary>
/// Claim Check store for file exchange by objectKey.
/// The production implementation uses S3.
/// </summary>
public interface IClaimCheckStore
{
    Task PutAsync(string objectKey, Stream content, string? contentType = null, CancellationToken ct = default);

    Task<Stream?> GetAsync(string objectKey, CancellationToken ct = default);

    Task DeleteAsync(string objectKey, CancellationToken ct = default);
}
