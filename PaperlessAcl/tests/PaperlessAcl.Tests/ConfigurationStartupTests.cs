using System.Diagnostics;
using PaperlessAcl.Service;

namespace PaperlessAcl.Tests;

/// <summary>
/// Verifies that permitted mock hosts start without inherited infrastructure settings.
/// </summary>
public sealed class ConfigurationStartupTests
{
  /// <summary>
  /// Starts the default mock host on ephemeral loopback without sending OCR requests.
  /// </summary>
  /// <param name="environment">The permitted local host environment.</param>
  /// <returns>A task that completes after startup is verified and the host is stopped.</returns>
  [Theory]
  [InlineData("Development")]
  [InlineData("Testing")]
  public async Task LocalMockHost_StartsWithoutInfrastructure(string environment)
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
	start.Environment["PATH"] = Environment.GetEnvironmentVariable("PATH");
	start.Environment["DOTNET_ENVIRONMENT"] = environment;
	start.Environment["ASPNETCORE_ENVIRONMENT"] = environment;
	start.Environment["ASPNETCORE_URLS"] = "http://127.0.0.1:0";
	// These must remain unused by the default Mock/Memory/Memory selection.
	start.Environment["Acl__Redis__ConnectionString"] = "synthetic-invalid:port";
	start.Environment["Acl__S3__Bucket"] = "";

	using var process = Process.Start(start)!;
	var stderr = process.StandardError.ReadToEndAsync();
	using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
	var output = new List<string>();
	try
	{
	  string? line;
	  while ((line = await process.StandardOutput.ReadLineAsync(deadline.Token)) is not null)
	  {
		output.Add(line);
		if (line.Contains("Now listening", StringComparison.Ordinal))
		  break;
	  }

	  Assert.Contains(output, line => line.Contains(
		  "Transport=Mock JobStore=Memory ClaimCheck=Memory", StringComparison.Ordinal));
	  Assert.Contains(output, line => line.Contains("Now listening", StringComparison.Ordinal));
	}
	finally
	{
	  if (!process.HasExited)
		process.Kill(entireProcessTree: true);
	  await process.WaitForExitAsync();
	  await stderr;
	}
  }
}
