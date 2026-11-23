using System.Globalization;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace PaperlessAcl.Contracts;

public sealed record DocumentMetadata(
    [property: JsonPropertyName("namespace")] string Namespace,
    [property: JsonPropertyName("prefix")] string Prefix,
    [property: JsonPropertyName("key")] string Key,
    [property: JsonPropertyName("value")] string Value);

public sealed record DocumentExtraction(
    [property: JsonPropertyName("source_media_type")] string SourceMediaType,
    [property: JsonPropertyName("date")] string? Date,
    [property: JsonPropertyName("metadata")] IReadOnlyList<DocumentMetadata> Metadata,
    [property: JsonPropertyName("source_page_count")] int? SourcePageCount,
    [property: JsonPropertyName("source_frame_count")] int? SourceFrameCount,
    [property: JsonPropertyName("rendition_page_count")] int? RenditionPageCount,
    [property: JsonPropertyName("canonical_page_count")] int? CanonicalPageCount,
    [property: JsonPropertyName("method")] string Method)
{
    [JsonPropertyName("archive_metadata")]
    public IReadOnlyList<DocumentMetadata> ArchiveMetadata { get; init; } = [];

    [JsonPropertyName("source_has_text")]
    public bool? SourceHasText { get; init; }

    public static bool RequiresArchive(JsonElement snapshot, DocumentExtraction extraction)
    {
        var policy = snapshot.GetProperty("document_options").GetProperty("archive_policy").GetString();
        return RequiresArchive(policy, extraction);
    }

    public static bool RequiresArchive(string? policy, DocumentExtraction extraction)
    {
        return policy switch
        {
            "required" or "always" => true,
            "never" or "text-only" => false,
            "auto" when extraction.SourceMediaType == "application/pdf" && extraction.SourceHasText is not null => !extraction.SourceHasText.Value,
            "auto" when extraction.SourceMediaType.StartsWith("image/", StringComparison.Ordinal) => true,
            _ => throw new ContractException("EXTRACTION_ARCHIVE_POLICY")
        };
    }

    public static DocumentExtraction Read(JsonElement value, bool archivePresent)
    {
        var result = value.Deserialize<DocumentExtraction>() ?? throw new ContractException("EXTRACTION_BINDING");
        if (result.Date is not null && !DateTimeOffset.TryParseExact(result.Date, "O", CultureInfo.InvariantCulture,
                DateTimeStyles.None, out _)) throw new ContractException("EXTRACTION_DATE");
        if (result.Metadata.Concat(result.ArchiveMetadata).Any(entry => new[] { entry.Namespace, entry.Prefix, entry.Key, entry.Value }
                .Any(text => text is null || text.Contains('\0')))) throw new ContractException("EXTRACTION_METADATA");
        var image = result.SourceMediaType.StartsWith("image/", StringComparison.Ordinal);
        var textInput = result.SourceMediaType is "text/plain" or "text/csv" or "application/csv" or "text/markdown";
        var pdf = result.SourceMediaType == "application/pdf";
        if (pdf && (result.SourcePageCount is null || result.CanonicalPageCount != result.SourcePageCount || result.SourceFrameCount is not null) ||
            image && (result.SourceFrameCount is null || result.SourcePageCount is not null || result.CanonicalPageCount is not null) ||
            textInput && (archivePresent || result.CanonicalPageCount is not null || result.RenditionPageCount is not null ||
                result.SourcePageCount is not null || result.SourceFrameCount is not null) ||
            !pdf && !image && !textInput && (!archivePresent || result.RenditionPageCount is null ||
                result.CanonicalPageCount != result.RenditionPageCount))
            throw new ContractException("EXTRACTION_PAGES");
        if (archivePresent && (result.RenditionPageCount is null ||
                pdf && result.RenditionPageCount != result.SourcePageCount || image && result.RenditionPageCount != result.SourceFrameCount) ||
            !archivePresent && result.ArchiveMetadata.Count != 0 || !pdf && result.SourceHasText is not null)
            throw new ContractException("EXTRACTION_PAGES");
        return result;
    }
}
