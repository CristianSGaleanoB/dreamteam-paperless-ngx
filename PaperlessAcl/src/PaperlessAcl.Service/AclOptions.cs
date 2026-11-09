using PaperlessAcl.Ocr.Infrastructure;

namespace PaperlessAcl.Service;

/// <summary>
/// Holds the ACL host configuration validated once at startup.
/// Mock requires controlled Development or Testing; Streams requires Redis and S3.
/// </summary>
public sealed class AclOptions
{
  /// <summary>
  /// Identifies the configuration section containing the ACL host options.
  /// </summary>
  public const string SectionName = "Acl";

  /// <summary>
  /// Gets or sets the maximum number of retries after the initial attempt.
  /// </summary>
  public int MaxRetries { get; set; } = 2;

  /// <summary>
  /// Gets or sets the timeout in seconds for each processing attempt.
  /// </summary>
  public int TimeoutSeconds { get; set; } = 120;

  /// <summary>
  /// Gets or sets the transport identifier: Mock or Streams.
  /// </summary>
  public string Transport { get; set; } = AclBackends.MockTransport;

  /// <summary>
  /// Gets or sets the job store identifier: Memory or Redis.
  /// </summary>
  public string JobStore { get; set; } = AclBackends.MemoryStore;

  /// <summary>
  /// Gets or sets the artifact store identifier: Memory or S3.
  /// </summary>
  public string ClaimCheck { get; set; } = AclBackends.MemoryStore;

  /// <summary>
  /// Gets or sets the Redis connection options used when Redis is selected.
  /// </summary>
  public RedisOptions Redis { get; set; } = new();

  /// <summary>
  /// Gets or sets the S3 artifact options used when S3 is selected.
  /// </summary>
  public S3Options S3 { get; set; } = new();
}
