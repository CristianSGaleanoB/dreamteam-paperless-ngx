using Amazon.S3;
using Amazon.S3.Model;

namespace PaperlessAcl.Ocr.Infrastructure;

/// <summary>
/// Options for the S3 Claim Check. Credentials come from the AWS default
/// chain (variables, ~/.aws, role); they never belong in this file or repo.
/// </summary>
public sealed class S3Options
{
    /// <summary>Configured historical S3 bucket identity; credentials remain SDK-owned.</summary>
    public string Bucket { get; set; } = string.Empty;

    /// <summary>
    /// Region (us-east-1). Empty = whatever the SDK resolves via default chain.
    /// </summary>
    public string? Region { get; set; }
}

/// <summary>
/// Claim Check on real S3. Keys are the contract ones
/// (jobs/{jobId}/input|output); this adapter invents no prefixes.
/// </summary>
public sealed class S3ClaimCheckStore : IClaimCheckStore
{
    /// <summary>Configured historical AWS S3 client; no runtime activation is implied.</summary>
    private readonly IAmazonS3 _s3;
    /// <summary>Explicit historical claim-check bucket, with no invented key prefix.</summary>
    private readonly string _bucket;

    /// <summary>Requires an existing S3 client and nonempty bucket identity.</summary>
    /// <param name="s3">Existing configured S3 client used only by the historical path.</param>
    /// <param name="bucket">Explicit historical claim-check bucket.</param>
    public S3ClaimCheckStore(IAmazonS3 s3, string bucket)
    {
        _s3 = s3 ?? throw new ArgumentNullException(nameof(s3));
        _bucket = !string.IsNullOrWhiteSpace(bucket)
            ? bucket
            : throw new ArgumentException("An S3 bucket is required.", nameof(bucket));
    }

    /// <summary>
    /// Fails fast when the bucket does not exist, with the command to create it.
    /// </summary>
    /// <param name="region">Configured historical AWS region used in a missing-bucket diagnostic.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    public async Task EnsureBucketExistsAsync(string region, CancellationToken ct = default)
    {
        try
        {
            await _s3.ListObjectsV2Async(
                new ListObjectsV2Request { BucketName = _bucket, MaxKeys = 1 }, ct);
        }
        catch (AmazonS3Exception ex) when (ex.StatusCode == System.Net.HttpStatusCode.NotFound)
        {
            throw new InvalidOperationException(
                $"The S3 bucket '{_bucket}' does not exist. Create it with: " +
                $"aws s3api create-bucket --bucket {_bucket} --region {region}", ex);
        }
    }

    /// <summary>Uploads the historical input stream under its contract object key.</summary>
    /// <param name="objectKey">Historical contract object key; no new prefix is invented.</param>
    /// <param name="content">Caller-supplied document stream read by the historical claim-check adapter.</param>
    /// <param name="contentType">Optional declared historical object media type.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    public async Task PutAsync(string objectKey, Stream content, string? contentType = null, CancellationToken ct = default)
    {
        await _s3.PutObjectAsync(
            new PutObjectRequest
            {
                BucketName = _bucket,
                Key = objectKey,
                InputStream = content,
                ContentType = contentType ?? "application/octet-stream",
            }, ct);
    }

    /// <summary>Copies a historical object into an owned memory stream, returning null on a definite missing object.</summary>
    /// <param name="objectKey">Historical contract object key; no new prefix is invented.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding an owned historical object content stream, or null for a missing object.</returns>
    public async Task<Stream?> GetAsync(string objectKey, CancellationToken ct = default)
    {
        try
        {
            using var response = await _s3.GetObjectAsync(
                new GetObjectRequest { BucketName = _bucket, Key = objectKey }, ct);
            var buffer = new MemoryStream();
            await response.ResponseStream.CopyToAsync(buffer, ct);
            buffer.Position = 0;
            return buffer;
        }
        catch (AmazonS3Exception ex) when (ex.StatusCode == System.Net.HttpStatusCode.NotFound)
        {
            return null;
        }
    }

    /// <summary>Deletes the historical object using its exact contract key.</summary>
    /// <param name="objectKey">Historical contract object key; no new prefix is invented.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    public async Task DeleteAsync(string objectKey, CancellationToken ct = default)
    {
        await _s3.DeleteObjectAsync(_bucket, objectKey, ct);
    }
}
