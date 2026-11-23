using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.Win32.SafeHandles;

namespace PaperlessAcl.Ocr.Infrastructure.EventIntegration;

/// <summary>Private Linux integration records, never canonical document authority.
/// File flush + atomic rename + parent-directory fsync precede receipt acknowledgment.
/// Production storage suitability/quota/backup and multi-host coordination remain unqualified.</summary>
public sealed class FileEventJournal
{
    private const int OpenDirectory = 0x10000;
    private readonly string directory;
    public FileEventJournal(string directory)
    {
        if (!OperatingSystem.IsLinux()) throw new PlatformNotSupportedException("Linux journal qualification required");
        this.directory = Path.GetFullPath(directory);
        Directory.CreateDirectory(this.directory);
    }
    private string PathFor(string key, string extension = ".json") => Path.Combine(directory,
        Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(key))) + extension);

    public JsonElement? Read(string key)
    {
        var path = PathFor(key);
        if (!File.Exists(path)) return null;
        using var value = JsonDocument.Parse(File.ReadAllText(path));
        return value.RootElement.Clone();
    }
    public void Save<T>(string key, T value)
    {
        var path = PathFor(key);
        var temporary = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            using (var file = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                JsonSerializer.Serialize(file, value);
                file.Flush(flushToDisk: true);
            }
            File.Move(temporary, path, overwrite: true);
            using var handle = new SafeFileHandle(Open(directory, OpenDirectory), ownsHandle: true);
            if (handle.IsInvalid || Fsync(handle) != 0) throw new IOException("JOURNAL_SYNC_FAILED");
        }
        finally { if (File.Exists(temporary)) File.Delete(temporary); }
    }
    public FileStream Acquire(string key) => new(PathFor(key, ".lock"), FileMode.OpenOrCreate,
        FileAccess.ReadWrite, FileShare.None);

    public IEnumerable<JsonElement> Records()
    {
        foreach (var path in Directory.EnumerateFiles(directory, "*.json"))
        {
            using var value = JsonDocument.Parse(File.ReadAllText(path));
            yield return value.RootElement.Clone();
        }
    }
    [DllImport("libc", EntryPoint = "open", SetLastError = true)]
    private static extern IntPtr Open(string path, int flags);
    [DllImport("libc", EntryPoint = "fsync", SetLastError = true)]
    private static extern int Fsync(SafeFileHandle handle);
}
