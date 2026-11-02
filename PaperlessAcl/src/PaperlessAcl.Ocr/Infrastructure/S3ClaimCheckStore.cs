using Amazon.S3;
using Amazon.S3.Model;

namespace PaperlessAcl.Ocr.Infrastructure;

/// <summary>
/// Options for the S3 Claim Check. Credentials come from the AWS default
/// chain (variables, ~/.aws, role); they never belong in this file or repo.
/// </summary>
public sealed class S3Options
{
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
    private readonly IAmazonS3 _s3;
    private readonly string _bucket;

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

    public async Task DeleteAsync(string objectKey, CancellationToken ct = default)
    {
        await _s3.DeleteObjectAsync(_bucket, objectKey, ct);
    }
}
