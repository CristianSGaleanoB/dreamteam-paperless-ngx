namespace PaperlessAcl.Ocr.Models.Contract;

/// <summary>
/// Closed vocabulary of triggers, outcomes, and errors for the v1 contract.
/// </summary>
public static class OcrTriggers
{
    public const string Consume = "CONSUME";
    public const string Reprocess = "REPROCESS";
}

public static class OcrOutcomes
{
    public const string Success = "SUCCESS";
    public const string EmptyText = "EMPTY_TEXT";
    public const string Corrupt = "CORRUPT";
    public const string Unsupported = "UNSUPPORTED";
    public const string Timeout = "TIMEOUT";
}

public static class OcrErrorCodes
{
    public const string Timeout = "TIMEOUT";
    public const string ServiceUnavailable = "SERVICE_UNAVAILABLE";
    public const string NoResponse = "NO_RESPONSE";
    public const string DuplicateEvent = "DUPLICATE_EVENT";
    public const string InvalidEvent = "INVALID_EVENT";
    public const string ArchiveMissing = "ARCHIVE_MISSING";
}
