using System.Diagnostics;
using System.Globalization;
using System.Text;
using Microsoft.Extensions.Options;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Comparison;

namespace PaperlessAcl.Service;

/// <summary>Finite process and workspace policy for read-only synthetic comparison.</summary>
public sealed class OcrComparisonOptions
{
    /// <summary>Whether compare-only diagnostics are explicitly enabled.</summary>
    public bool Enabled { get; set; }
    /// <summary>Absolute structural PDF inspector path.</summary>
    public string PdfValidationExecutable { get; set; } = "";
    /// <summary>Absolute diagnostic PDF text extractor path.</summary>
    public string PdfTextExecutable { get; set; } = "";
    /// <summary>Private comparison workspace root.</summary>
    public string ScratchRoot { get; set; } = "";
    /// <summary>Maximum diagnostic inspection duration, in milliseconds.</summary>
    public int DeadlineMilliseconds { get; set; }
    /// <summary>Maximum captured bytes per child output stream.</summary>
    public int MaximumCapturedBytes { get; set; }
    /// <summary>Maximum concurrent diagnostic PDF inspections.</summary>
    public int MaximumConcurrency { get; set; }

    /// <summary>Checks required diagnostic tools and positive bounded time, output and concurrency limits.</summary>
    /// <returns>True when the documented configuration constraints hold without external service qualification.</returns>
    public bool IsValid() => Path.IsPathFullyQualified(PdfValidationExecutable) && File.Exists(PdfValidationExecutable) &&
        Path.IsPathFullyQualified(PdfTextExecutable) && File.Exists(PdfTextExecutable) &&
        Path.IsPathFullyQualified(ScratchRoot) && ScratchRoot != Path.GetPathRoot(ScratchRoot) &&
        DeadlineMilliseconds is > 0 and <= 1500 && MaximumCapturedBytes is > 0 and <= 2097152 &&
        MaximumConcurrency is > 0 and <= 8;
}

/// <summary>Registers optional read-only comparison after authenticated processing is enabled.</summary>
public static class OcrComparisonServices
{
    /// <summary>Validates finite comparison limits and binds held-artifact and PDF inspection adapters.</summary>
    /// <param name="services">Existing dependency-injection collection to extend within the selected capability.</param>
    /// <param name="configuration">Host configuration read without changing deployment settings.</param>
    /// <param name="processingEnabled">Whether the authenticated active connector runtime was already registered.</param>
    /// <returns>True when authenticated compare-only diagnostics were explicitly enabled and registered.</returns>
    public static bool AddOcrComparison(this IServiceCollection services, IConfiguration configuration, bool processingEnabled)
    {
        var enabled = configuration.GetValue<bool>("Acl:G5:Comparison:Enabled");
        if (!enabled) return false;
        if (!processingEnabled) throw new InvalidOperationException("Comparison requires the authenticated G5 runtime.");
        services.AddOptions<OcrComparisonOptions>().BindConfiguration("Acl:G5:Comparison")
            .Validate(o => o.IsValid(), "Explicit finite I6 PDF diagnostic configuration required.").ValidateOnStart();
        services.AddSingleton<IComparisonArtifacts>(sp => sp.GetRequiredService<OcrFileArtifacts>());
        services.AddSingleton<IComparisonPdfInspector, OcrComparisonPdfInspector>();
        services.AddSingleton<OcrComparison>();
        return true;
    }
}

/// <summary>Bounded read-only diagnostics over checked PDF bytes, with owned scratch
/// and child cleanup. This adapter cannot dispatch OCR, publish events or apply documents.</summary>
/// <param name="options">Read-only comparison utility locations and finite inspection limits.</param>
public sealed class OcrComparisonPdfInspector(IOptions<OcrComparisonOptions> options) : IComparisonPdfInspector, IDisposable
{
    /// <summary>Semaphore rejecting inspection when configured diagnostic capacity is full.</summary>
    private readonly SemaphoreSlim slots = new(options.Value.MaximumConcurrency, options.Value.MaximumConcurrency);

    /// <summary>Validates structure and page count and extracts bounded PDF text inside an owned cancellable workspace.</summary>
    /// <param name="pdf">Held candidate or reference PDF bytes to inspect without modifying them.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding read-only structural validity, page count and diagnostic text.</returns>
    public async Task<ComparisonPdf> InspectAsync(byte[] pdf, CancellationToken ct)
    {
        if (!await slots.WaitAsync(0, ct)) throw new ContractException("COMPARISON_TOOL_LIMIT");
        var settings = options.Value;
        var scratch = Path.Combine(settings.ScratchRoot, Guid.NewGuid().ToString("N"));
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(settings.DeadlineMilliseconds);
        try
        {
            if (OperatingSystem.IsLinux()) Directory.CreateDirectory(scratch, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
            else Directory.CreateDirectory(scratch);
            var path = Path.Combine(scratch, "working.pdf");
            await File.WriteAllBytesAsync(path, pdf, deadline.Token);
            var valid = await Run(settings.PdfValidationExecutable, ["--check", path], scratch, deadline.Token);
            if (valid.ExitCode != 0) return new(false, 0, "");
            var count = await Run(settings.PdfValidationExecutable, ["--show-npages", path], scratch, deadline.Token);
            if (count.ExitCode != 0 || !int.TryParse(Encoding.UTF8.GetString(count.Output).Trim(), NumberStyles.None,
                CultureInfo.InvariantCulture, out var pages)) return new(false, 0, "");
            var text = await Run(settings.PdfTextExecutable, ["-q", "-layout", "-enc", "UTF-8", path, "-"], scratch, deadline.Token);
            return new(text.ExitCode == 0, pages, new UTF8Encoding(false, true).GetString(text.Output));
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        { throw new ContractException("COMPARISON_TOOL_TIMEOUT"); }
        catch (DecoderFallbackException) { throw new ContractException("COMPARISON_TOOL_LIMIT"); }
        finally
        {
            try { if (Directory.Exists(scratch)) Directory.Delete(scratch, recursive: true); }
            finally { slots.Release(); }
        }
    }

    /// <summary>Runs one diagnostic utility without a shell, bounds both output streams and terminates owned descendants on exit.</summary>
    /// <param name="executable">Absolute path to the measured tool executable.</param>
    /// <param name="arguments">Individual process arguments passed without a shell.</param>
    /// <param name="scratch">Caller-owned private processing workspace.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the diagnostic tool exit code and bounded captured standard output.</returns>
    private async Task<(int ExitCode, byte[] Output)> Run(string executable, string[] arguments, string scratch, CancellationToken ct)
    {
        var start = new ProcessStartInfo(executable)
        {
            UseShellExecute = false, RedirectStandardOutput = true, RedirectStandardError = true,
            WorkingDirectory = scratch
        };
        foreach (var argument in arguments) start.ArgumentList.Add(argument);
        using var process = Process.Start(start) ?? throw new IOException("COMPARISON_TOOL_START");
        // Terminates the owned diagnostic process tree if it is still running.
        void Kill()
        {
            try { if (!process.HasExited) process.Kill(entireProcessTree: true); }
            catch (InvalidOperationException) { }
        }
        // Reads one child stream within its byte limit, killing the child on overflow.
        async Task<byte[]> Capture(Stream stream)
        {
            using var content = new MemoryStream();
            var buffer = new byte[4096];
            while (true)
            {
                var read = await stream.ReadAsync(buffer, ct);
                if (read == 0) return content.ToArray();
                if (content.Length + read > options.Value.MaximumCapturedBytes)
                {
                    Kill();
                    throw new ContractException("COMPARISON_TOOL_LIMIT");
                }
                await content.WriteAsync(buffer.AsMemory(0, read), ct);
            }
        }
        using var cancellation = ct.Register(Kill);
        var output = Capture(process.StandardOutput.BaseStream);
        var errors = Capture(process.StandardError.BaseStream);
        try
        {
            await Task.WhenAll(output, errors, process.WaitForExitAsync(ct));
            return (process.ExitCode, await output);
        }
        finally
        {
            Kill();
            await process.WaitForExitAsync(CancellationToken.None);
            try { await Task.WhenAll(output, errors); }
            catch (Exception error) when (error is OperationCanceledException or ContractException or IOException) { }
        }
    }

    /// <summary>Disposes the diagnostic concurrency semaphore.</summary>
    public void Dispose() => slots.Dispose();
}
