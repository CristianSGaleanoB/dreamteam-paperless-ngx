namespace PaperlessAcl.Tests.Integration;

/// <summary>
/// Tests against real S3. They require PAPERLESS_ACL_TEST_S3_BUCKET and
/// AWS credentials in the default chain. Without them, they are skipped.
/// </summary>
public sealed class RequiresS3FactAttribute : FactAttribute
{
    public RequiresS3FactAttribute()
    {
        if (string.IsNullOrWhiteSpace(Environment.GetEnvironmentVariable("PAPERLESS_ACL_TEST_S3_BUCKET")))
        {
            Skip = "No PAPERLESS_ACL_TEST_S3_BUCKET: skipping the S3 integration.";
        }
    }
}

/// <summary>
/// Tests against real Valkey/Redis. They require PAPERLESS_ACL_TEST_REDIS
/// (connection string). Without it, they are skipped.
/// </summary>
public sealed class RequiresRedisFactAttribute : FactAttribute
{
    public RequiresRedisFactAttribute()
    {
        if (string.IsNullOrWhiteSpace(Environment.GetEnvironmentVariable("PAPERLESS_ACL_TEST_REDIS")))
        {
            Skip = "No PAPERLESS_ACL_TEST_REDIS: skipping the Valkey integration.";
        }
    }
}
