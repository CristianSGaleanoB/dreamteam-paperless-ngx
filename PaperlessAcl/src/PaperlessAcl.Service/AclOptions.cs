using PaperlessAcl.Ocr.Infrastructure;

namespace PaperlessAcl.Service;

/// <summary>
/// ACL options. Each port picks Mock or real; tests and local development
/// use the defaults with no infrastructure.
/// </summary>
public sealed class AclOptions
{
    public int MaxRetries { get; set; } = 2;

    public int TimeoutSeconds { get; set; } = 120;

    /// <summary>Mock | Streams</summary>
    public string Transport { get; set; } = "Mock";

    /// <summary>Memory | Redis</summary>
    public string JobStore { get; set; } = "Memory";

    /// <summary>Memory | S3</summary>
    public string ClaimCheck { get; set; } = "Memory";

    public RedisOptions Redis { get; set; } = new();

    public S3Options S3 { get; set; } = new();
}
