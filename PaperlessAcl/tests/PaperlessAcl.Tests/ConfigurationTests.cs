using System.Diagnostics;
using System.Text;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.Options;
using PaperlessAcl.Service;

namespace PaperlessAcl.Tests;

public sealed class ConfigurationTests
{
  [Theory]
  [InlineData("Development")]
  [InlineData("Testing")]
  public void LocalDefaults_ArePreserved(string environment)
  {
	var options = new AclOptions();
	AclConfigurationValidator.Validate(options, environment);
	Assert.Equal("Mock", options.Transport);
	Assert.Equal("Memory", options.JobStore);
	Assert.Equal("Memory", options.ClaimCheck);
	Assert.Equal(2, options.MaxRetries);
	Assert.Equal(120, options.TimeoutSeconds);
  }

  [Theory]
  [InlineData("Production")]
  [InlineData("Staging")]
  [InlineData("Custom")]
  [InlineData("")]
  [InlineData(null)]
  [InlineData("testing")]
  public void Mock_IsRejectedOutsideExplicitLocalEnvironments(string? environment)
  {
	AssertInvalid(new AclOptions(), environment, "Acl:Transport");
  }

  public static IEnumerable<object?[]> InvalidSelectors()
  {
	foreach (var key in new[] { "Transport", "JobStore", "ClaimCheck" })
	  foreach (var value in new[] { null, "", " ", "Unknown", "mock", "streams", "memory", "redis", "s3", " Mock " })
		yield return new object?[] { key, value };
  }

  [Theory]
  [MemberData(nameof(InvalidSelectors))]
  public void InvalidSelectors_NeverFallThrough(string key, string? value)
  {
	var options = new AclOptions();
	typeof(AclOptions).GetProperty(key)!.SetValue(options, value);
	AssertInvalid(options, "Development", $"Acl:{key}");
  }

  [Theory]
  [InlineData("Transport")]
  [InlineData("JobStore")]
  [InlineData("ClaimCheck")]
  public void ExplicitJsonNullSelectors_DoNotRestoreDefaults(string key)
  {
	using var json = new MemoryStream(Encoding.UTF8.GetBytes($"{{\"Acl\":{{\"{key}\":null}}}}"));
	var configuration = new ConfigurationBuilder().AddJsonStream(json).Build();
	var options = configuration.GetSection("Acl").Get<AclOptions>()!;
	AssertInvalid(options, "Development", $"Acl:{key}");
  }

  public static IEnumerable<object[]> BackendMatrix()
  {
	foreach (var environment in new[] { "Development", "Testing", "Production", "Staging", "Custom" })
	  foreach (var transport in new[] { "Mock", "Streams" })
		foreach (var jobStore in new[] { "Memory", "Redis" })
		  foreach (var claimCheck in new[] { "Memory", "S3" })
		  {
			var local = environment is "Development" or "Testing";
			// No approved isolation mechanism exists for Streams/Memory/S3.
			var allowed = transport == "Mock" ? local : jobStore == "Redis" && claimCheck == "S3";
			yield return new object[] { environment, transport, jobStore, claimCheck, allowed };
		  }
  }

  [Theory]
  [MemberData(nameof(BackendMatrix))]
  public void BackendCombinations_FollowApprovedHostPolicy(
	  string environment, string transport, string jobStore, string claimCheck, bool allowed)
  {
	var options = new AclOptions { Transport = transport, JobStore = jobStore, ClaimCheck = claimCheck };
	options.S3.Bucket = "synthetic-f051-bucket";
	if (allowed)
	  AclConfigurationValidator.Validate(options, environment);
	else
	  Assert.Throws<OptionsValidationException>(() => AclConfigurationValidator.Validate(options, environment));
  }

  [Theory]
  [InlineData(-1, 120, "Acl:MaxRetries")]
  [InlineData(int.MaxValue, 120, "Acl:MaxRetries")]
  [InlineData(2, 0, "Acl:TimeoutSeconds")]
  [InlineData(2, -1, "Acl:TimeoutSeconds")]
  [InlineData(2, 4294968, "Acl:TimeoutSeconds")]
  [InlineData(2, int.MaxValue, "Acl:TimeoutSeconds")]
  public void UnsupportedNumericValues_AreRejected(int retries, int seconds, string key)
  {
	AssertInvalid(new AclOptions { MaxRetries = retries, TimeoutSeconds = seconds }, "Development", key);
  }

  [Theory]
  [InlineData(0, 1)]
  [InlineData(int.MaxValue - 1, 4294967)]
  public void NumericRepresentationBoundaries_AreAccepted(int retries, int seconds)
  {
	AclConfigurationValidator.Validate(new AclOptions { MaxRetries = retries, TimeoutSeconds = seconds }, "Development");
	using var cancellation = new CancellationTokenSource();
	cancellation.CancelAfter(TimeSpan.FromSeconds(seconds));
  }

  [Theory]
  [InlineData(null)]
  [InlineData("")]
  [InlineData(" ")]
  public void SelectedRedis_RequiresConnectionString(string? connectionString)
  {
	var options = new AclOptions { JobStore = "Redis" };
	options.Redis.ConnectionString = connectionString!;
	AssertInvalid(options, "Development", "Acl:Redis:ConnectionString");
  }

  [Theory]
  [InlineData("localhost:invalid,password=synthetic-sentinel")]
  [InlineData("connectTimeout=not-a-number,password=synthetic-sentinel")]
  [InlineData("connectTimeout=999999999999999999999,password=synthetic-sentinel")]
  [InlineData("password=synthetic-sentinel")]
  public void MalformedRedisSettings_AreRejectedWithoutEchoingValues(string connectionString)
  {
	var options = new AclOptions { JobStore = "Redis" };
	options.Redis.ConnectionString = connectionString;
	var error = Assert.Throws<OptionsValidationException>(() => AclConfigurationValidator.Validate(options, "Development"));
	Assert.Contains(error.Failures, failure => failure.Contains("Acl:Redis:ConnectionString", StringComparison.Ordinal));
	Assert.DoesNotContain("synthetic-sentinel", error.ToString());
	Assert.DoesNotContain(connectionString, error.ToString());
  }

  [Theory]
  [InlineData(null)]
  [InlineData("")]
  [InlineData(" ")]
  public void SelectedS3_RequiresBucket(string? bucket)
  {
	var options = new AclOptions { ClaimCheck = "S3" };
	options.S3.Bucket = bucket!;
	AssertInvalid(options, "Development", "Acl:S3:Bucket");
  }

  [Fact]
  public void MissingSelectedOptionObjects_AreRejected()
  {
	AssertInvalid(new AclOptions { JobStore = "Redis", Redis = null! }, "Development", "Acl:Redis");
	AssertInvalid(new AclOptions { ClaimCheck = "S3", S3 = null! }, "Development", "Acl:S3");
  }

  [Fact]
  public void UnselectedInfrastructureSettings_AreNotRequired()
  {
	AclConfigurationValidator.Validate(new AclOptions { Redis = null!, S3 = null! }, "Development");
  }

  [Fact]
  public void Diagnostics_DoNotEchoConfigurationValues()
  {
	const string sentinel = "synthetic-sensitive-value";
	var options = new AclOptions { Transport = sentinel, JobStore = "Redis", ClaimCheck = "S3" };
	options.Redis.ConnectionString = sentinel;
	options.S3.Bucket = sentinel;
	var error = Assert.Throws<OptionsValidationException>(() => AclConfigurationValidator.Validate(options, "Production"));
	Assert.DoesNotContain(sentinel, error.ToString());
  }

  [Theory]
  [InlineData("Development", "Unknown", "Memory", "Memory", "Acl:Transport")]
  [InlineData("Production", "Mock", "Memory", "Memory", "Acl:Transport")]
  [InlineData("Development", "Streams", "Redis", "Memory", "Acl:ClaimCheck")]
  [InlineData("Testing", "Streams", "Memory", "S3", "Acl:JobStore")]
  public async Task InvalidHostConfiguration_ExitsBeforeInfrastructureOrListening(
	  string environment, string transport, string jobStore, string claimCheck, string expectedKey)
  {
	var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("DOTNET_HOST_PATH") ?? "dotnet")
	{
	  WorkingDirectory = AppContext.BaseDirectory,
	  RedirectStandardOutput = true,
	  RedirectStandardError = true,
	  UseShellExecute = false,
	};
	start.ArgumentList.Add(typeof(AclOptions).Assembly.Location);
	start.Environment.Clear();
	// Do not inherit infrastructure endpoints, credentials or test-service settings.
	start.Environment["PATH"] = Environment.GetEnvironmentVariable("PATH");
	start.Environment["DOTNET_ENVIRONMENT"] = environment;
	start.Environment["ASPNETCORE_ENVIRONMENT"] = environment;
	start.Environment["ASPNETCORE_URLS"] = "http://127.0.0.1:0";
	start.Environment["Acl__Transport"] = transport;
	start.Environment["Acl__JobStore"] = jobStore;
	start.Environment["Acl__ClaimCheck"] = claimCheck;
	// If initialization runs first, these produce a different diagnostic.
	start.Environment["Acl__Redis__ConnectionString"] = "synthetic-invalid:port,password=synthetic-sentinel";
	start.Environment["Acl__S3__Bucket"] = "synthetic-f051-bucket";
	using var process = Process.Start(start)!;
	var stdout = process.StandardOutput.ReadToEndAsync();
	var stderr = process.StandardError.ReadToEndAsync();
	try
	{
	  await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(15));
	}
	finally
	{
	  if (!process.HasExited)
	  {
		process.Kill(entireProcessTree: true);
		await process.WaitForExitAsync();
	  }
	}
	var output = await stdout + await stderr;
	Assert.NotEqual(0, process.ExitCode);
	Assert.Contains(nameof(OptionsValidationException), output);
	Assert.Contains(expectedKey, output);
	Assert.DoesNotContain("Now listening", output);
	Assert.DoesNotContain("ACL started", output);
	Assert.DoesNotContain("synthetic-sentinel", output);
  }

  private static void AssertInvalid(AclOptions options, string? environment, string key)
  {
	var error = Assert.Throws<OptionsValidationException>(() => AclConfigurationValidator.Validate(options, environment));
	Assert.Contains(error.Failures, failure => failure.Contains(key, StringComparison.Ordinal));
  }
}
