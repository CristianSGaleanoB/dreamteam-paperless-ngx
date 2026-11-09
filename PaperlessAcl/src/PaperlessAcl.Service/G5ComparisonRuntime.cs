using System.Diagnostics;
using System.Globalization;
using System.Text;
using Microsoft.Extensions.Options;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Comparison;

namespace PaperlessAcl.Service;

public sealed class G5ComparisonOptions
{
    public bool Enabled { get; set; }
    public string PdfValidationExecutable { get; set; } = "";
    public string PdfTextExecutable { get; set; } = "";
    public string ScratchRoot { get; set; } = "";
    public int DeadlineMilliseconds { get; set; }
    public int MaximumCapturedBytes { get; set; }
    public int MaximumConcurrency { get; set; }

    public bool IsValid() => Path.IsPathFullyQualified(PdfValidationExecutable) && File.Exists(PdfValidationExecutable) &&
        Path.IsPathFullyQualified(PdfTextExecutable) && File.Exists(PdfTextExecutable) &&
        Path.IsPathFullyQualified(ScratchRoot) && ScratchRoot != Path.GetPathRoot(ScratchRoot) &&
        DeadlineMilliseconds is > 0 and <= 1500 && MaximumCapturedBytes is > 0 and <= 2097152 &&
        MaximumConcurrency is > 0 and <= 8;
}

public static class G5ComparisonRuntime
{
    public static bool AddG5Comparison(this IServiceCollection services, IConfiguration configuration, bool g5Enabled)
    {
        var enabled = configuration.GetValue<bool>("Acl:G5:Comparison:Enabled");
        if (!enabled) return false;
        if (!g5Enabled) throw new InvalidOperationException("Comparison requires the authenticated G5 runtime.");
        services.AddOptions<G5ComparisonOptions>().BindConfiguration("Acl:G5:Comparison")
            .Validate(o => o.IsValid(), "Explicit finite I6 PDF diagnostic configuration required.").ValidateOnStart();
        services.AddSingleton<IComparisonArtifacts>(sp => sp.GetRequiredService<G5FileArtifacts>());
        services.AddSingleton<IComparisonPdfInspector, G5ComparisonPdfInspector>();
        services.AddSingleton<G5Comparison>();
        return true;
    }
}

/// <summary>Bounded read-only diagnostics over checked PDF bytes, with owned scratch
/// and child cleanup. This adapter cannot dispatch OCR, publish events or apply documents.</summary>
public sealed class G5ComparisonPdfInspector(IOptions<G5ComparisonOptions> options) : IComparisonPdfInspector, IDisposable
{
    private readonly SemaphoreSlim slots = new(options.Value.MaximumConcurrency, options.Value.MaximumConcurrency);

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

    private async Task<(int ExitCode, byte[] Output)> Run(string executable, string[] arguments, string scratch, CancellationToken ct)
    {
        var start = new ProcessStartInfo(executable)
        {
            UseShellExecute = false, RedirectStandardOutput = true, RedirectStandardError = true,
            WorkingDirectory = scratch
        };
        foreach (var argument in arguments) start.ArgumentList.Add(argument);
        using var process = Process.Start(start) ?? throw new IOException("COMPARISON_TOOL_START");
        void Kill()
        {
            try { if (!process.HasExited) process.Kill(entireProcessTree: true); }
            catch (InvalidOperationException) { }
        }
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

    public void Dispose() => slots.Dispose();
}
