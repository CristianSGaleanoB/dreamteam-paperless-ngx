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
    /// <summary>Linux directory-open flag used for parent-directory durability.</summary>
    private const int OpenDirectory = 0x10000;
    /// <summary>Private journal root holding hashed-key records and process lock files.</summary>
    private readonly string directory;
    /// <summary>Requires Linux and creates the private integration journal directory.</summary>
    /// <param name="directory">Private Linux journal directory.</param>
    public FileEventJournal(string directory)
    {
        if (!OperatingSystem.IsLinux()) throw new PlatformNotSupportedException("Linux journal qualification required");
        this.directory = Path.GetFullPath(directory);
        Directory.CreateDirectory(this.directory);
    }
    /// <summary>Hashes the logical key to a local record or lock filename.</summary>
    /// <param name="key">Logical isolated-integration journal key hashed into the local filename.</param>
    /// <param name="extension">Fixed journal record or lock-file extension.</param>
    /// <returns>The private hashed-key journal path.</returns>
    private string PathFor(string key, string extension = ".json") => Path.Combine(directory,
        Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(key))) + extension);

    /// <summary>Reads and clones a journal JSON record or returns null when absent.</summary>
    /// <param name="key">Logical isolated-integration journal key hashed into the local filename.</param>
    /// <returns>The cloned journal record, or null when it has not been recorded.</returns>
    public JsonElement? Read(string key)
    {
        var path = PathFor(key);
        if (!File.Exists(path)) return null;
        using var value = JsonDocument.Parse(File.ReadAllText(path));
        return value.RootElement.Clone();
    }
    /// <summary>Flushes a temporary JSON record, atomically replaces its target and fsyncs the parent directory.</summary>
    /// <param name="key">Logical isolated-integration journal key hashed into the local filename.</param>
    /// <param name="value">Journal record serialized before atomic replacement and parent-directory flush.</param>
    /// <typeparam name="T">Result type returned by the owned boundary.</typeparam>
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
    /// <summary>Acquires an exclusive file handle for the logical coordination key.</summary>
    /// <param name="key">Logical isolated-integration journal key hashed into the local filename.</param>
    /// <returns>An exclusive owned journal-lock handle that the caller must dispose.</returns>
    public FileStream Acquire(string key) => new(PathFor(key, ".lock"), FileMode.OpenOrCreate,
        FileAccess.ReadWrite, FileShare.None);

    /// <summary>Enumerates cloned journal JSON records for explicit synthetic replay.</summary>
    /// <returns>Cloned journal records suitable for explicit isolated replay.</returns>
    public IEnumerable<JsonElement> Records()
    {
        foreach (var path in Directory.EnumerateFiles(directory, "*.json"))
        {
            using var value = JsonDocument.Parse(File.ReadAllText(path));
            yield return value.RootElement.Clone();
        }
    }
    /// <summary>Opens the Linux journal directory for a subsequent fsync.</summary>
    /// <param name="path">Private file path read or measured by this operation.</param>
    /// <param name="flags">Linux open flags for parent-directory durability.</param>
    /// <returns>The native directory descriptor; the caller must check validity and own its close.</returns>
    [DllImport("libc", EntryPoint = "open", SetLastError = true)]
    private static extern IntPtr Open(string path, int flags);
    /// <summary>Flushes the parent-directory entry after atomic journal replacement.</summary>
    /// <param name="handle">Owned parent-directory handle to fsync.</param>
    /// <returns>The native fsync result checked by the journal writer.</returns>
    [DllImport("libc", EntryPoint = "fsync", SetLastError = true)]
    private static extern int Fsync(SafeFileHandle handle);
}
