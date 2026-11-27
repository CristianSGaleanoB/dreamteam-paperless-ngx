using Microsoft.Extensions.Options;
using StackExchange.Redis;

namespace PaperlessAcl.Service;

/// <summary>
/// Validates host configuration without opening infrastructure connections.
/// </summary>
public static class AclConfigurationValidator
{
  /// <summary>Controlled test-host name allowed to use historical mock transport.</summary>
  private const string TestingEnvironment = "Testing";
  /// <summary>Largest retry count that leaves room for the initial signed attempt counter increment.</summary>
  private const int MaximumRetries = int.MaxValue - 1;
  /// <summary>Largest whole-second timeout supported by CancellationTokenSource.CancelAfter.</summary>
  private const int MaximumTimeoutSeconds = 4294967;

  /// <summary>
  /// Rejects unsupported backends, combinations and numeric values before startup.
  /// </summary>
  /// <param name="options">The configuration options to validate.</param>
  /// <param name="environment">The host environment used to restrict mock transport.</param>
  /// <exception cref="OptionsValidationException">
  /// Thrown when the configuration is invalid.
  /// </exception>
  public static void Validate(AclOptions options, string? environment)
  {
	var errors = new List<string>();
	if (options.Transport is not (AclBackends.MockTransport or AclBackends.StreamsTransport))
	  errors.Add("Acl:Transport must be exactly Mock or Streams.");
	if (options.JobStore is not (AclBackends.MemoryStore or AclBackends.RedisStore))
	  errors.Add("Acl:JobStore must be exactly Memory or Redis.");
	if (options.ClaimCheck is not (AclBackends.MemoryStore or AclBackends.S3ClaimCheck))
	  errors.Add("Acl:ClaimCheck must be exactly Memory or S3.");

	if (options.Transport == AclBackends.MockTransport &&
		environment != Environments.Development && environment != TestingEnvironment)
	  errors.Add("Acl:Transport Mock is restricted to controlled Development or Testing hosts.");
	if (options.Transport == AclBackends.StreamsTransport)
	{
	  if (options.ClaimCheck != AclBackends.S3ClaimCheck)
		errors.Add("Acl:ClaimCheck must be S3 for Streams; process-local artifacts cannot be shared.");
	  // An environment name is not evidence of isolation/non-authoritative use.
	  if (options.JobStore != AclBackends.RedisStore)
		errors.Add("Acl:JobStore must be Redis for Streams; no isolated Memory-store exception is approved.");
	}

	// The adapter increments a signed attempt counter before each attempt.
	if (options.MaxRetries < 0 || options.MaxRetries > MaximumRetries)
	  errors.Add("Acl:MaxRetries must be between 0 and 2147483646.");
	// CancelAfter(TimeSpan) supports at most UInt32.MaxValue - 1 milliseconds.
	if (options.TimeoutSeconds is < 1 or > MaximumTimeoutSeconds)
	  errors.Add("Acl:TimeoutSeconds must be between 1 and 4294967.");

	if (options.Transport == AclBackends.StreamsTransport || options.JobStore == AclBackends.RedisStore)
	{
	  if (string.IsNullOrWhiteSpace(options.Redis?.ConnectionString))
		errors.Add("Acl:Redis:ConnectionString is required when Redis is selected.");
	  else
	  {
		try
		{
		  if (ConfigurationOptions.Parse(options.Redis.ConnectionString).EndPoints.Count == 0)
			errors.Add("Acl:Redis:ConnectionString must contain an endpoint.");
		}
		catch (Exception ex) when (ex is ArgumentException or FormatException or OverflowException)
		{
		  // Parser exceptions can contain configuration values; do not retain them.
		  errors.Add("Acl:Redis:ConnectionString has invalid syntax.");
		}
	  }
	}
	if (options.ClaimCheck == AclBackends.S3ClaimCheck && string.IsNullOrWhiteSpace(options.S3?.Bucket))
	  errors.Add("Acl:S3:Bucket is required when S3 is selected.");

	if (errors.Count != 0)
	  throw new OptionsValidationException(Options.DefaultName, typeof(AclOptions), errors);
  }
}
