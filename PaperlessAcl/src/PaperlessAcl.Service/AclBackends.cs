namespace PaperlessAcl.Service;

/// <summary>
/// Defines the exact, case-sensitive backend identifiers accepted by the ACL host.
/// </summary>
internal static class AclBackends
{
  /// <summary>Historical development/test mock transport identifier.</summary>
  internal const string MockTransport = "Mock";
  /// <summary>Historical v1 Streams transport identifier.</summary>
  internal const string StreamsTransport = "Streams";
  /// <summary>Historical process-local store identifier.</summary>
  internal const string MemoryStore = "Memory";
  /// <summary>Historical Valkey/Redis job-store identifier.</summary>
  internal const string RedisStore = "Redis";
  /// <summary>Historical S3 object exchange identifier.</summary>
  internal const string S3ClaimCheck = "S3";
}
