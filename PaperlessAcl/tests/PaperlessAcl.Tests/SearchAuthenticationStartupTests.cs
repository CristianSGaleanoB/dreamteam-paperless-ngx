using System.Diagnostics;
using PaperlessAcl.Service;

namespace PaperlessAcl.Tests;

/// <summary>
/// Guards the host registration of the Search inbound authentication, which the
/// policy tests cannot see because they register it themselves.
/// </summary>
public sealed class SearchAuthenticationStartupTests
{
  [Fact]
  public async Task EnabledSearchAuthentication_IsValidatedByTheRealHost()
  {
	var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("DOTNET_HOST_PATH") ?? "dotnet")
	{
	  WorkingDirectory = AppContext.BaseDirectory,
	  RedirectStandardOutput = true,
	  RedirectStandardError = true,
	  UseShellExecute = false,
	};
	start.ArgumentList.Add(typeof(AclOptions).Assembly.Location);
	foreach (var name in start.Environment.Keys.Where(key => key.StartsWith("Acl__", StringComparison.OrdinalIgnoreCase)).ToList())
	  start.Environment.Remove(name);
	start.Environment["ASPNETCORE_ENVIRONMENT"] = "Testing";
	start.Environment["ASPNETCORE_URLS"] = "http://127.0.0.1:0";
	// Enabled without any of its required values: a registered policy must refuse to start.
	start.Environment["Acl__SearchInbound__Enabled"] = "true";

	using var process = Process.Start(start)!;
	var stderr = process.StandardError.ReadToEndAsync();
	using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(30));
	var output = new List<string>();
	try
	{
	  string? line;
	  while ((line = await process.StandardOutput.ReadLineAsync(deadline.Token)) is not null)
	  {
		output.Add(line);
		Assert.DoesNotContain("Now listening", line, StringComparison.Ordinal);
	  }

	  await process.WaitForExitAsync(deadline.Token);
	  Assert.NotEqual(0, process.ExitCode);
	  Assert.Contains("Invalid Search connector authentication configuration", string.Join('\n', output) + await stderr, StringComparison.Ordinal);
	}
	finally
	{
	  if (!process.HasExited)
		process.Kill(entireProcessTree: true);
	  await process.WaitForExitAsync();
	}
  }
}
