namespace PaperlessAcl.Service;

/// <summary>
/// Defines the exact, case-sensitive backend identifiers accepted by the ACL host.
/// </summary>
internal static class AclBackends
{
  internal const string MockTransport = "Mock";
  internal const string StreamsTransport = "Streams";
  internal const string MemoryStore = "Memory";
  internal const string RedisStore = "Redis";
  internal const string S3ClaimCheck = "S3";
}
