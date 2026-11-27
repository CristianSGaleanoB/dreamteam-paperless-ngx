namespace PaperlessAcl.Ocr.Models.Contract;

/// <summary>
/// Closed vocabulary of triggers, outcomes, and errors for the v1 contract.
/// </summary>
public static class OcrTriggers
{
    /// <summary>Historical v1 new-document ingestion trigger.</summary>
    public const string Consume = "CONSUME";
    /// <summary>Historical v1 existing-document reprocessing trigger.</summary>
    public const string Reprocess = "REPROCESS";
}

/// <summary>Historical v1 outcome vocabulary; separate from versioned G5 event types.</summary>
public static class OcrOutcomes
{
    /// <summary>Historical processing success marker.</summary>
    public const string Success = "SUCCESS";
    /// <summary>Historical no-text outcome marker.</summary>
    public const string EmptyText = "EMPTY_TEXT";
    /// <summary>Historical corrupt-input marker.</summary>
    public const string Corrupt = "CORRUPT";
    /// <summary>Historical unsupported-input marker.</summary>
    public const string Unsupported = "UNSUPPORTED";
    /// <summary>Historical processing-timeout marker.</summary>
    public const string Timeout = "TIMEOUT";
}

/// <summary>Historical v1 adapter failure vocabulary.</summary>
public static class OcrErrorCodes
{
    /// <summary>Historical request/wait timeout code.</summary>
    public const string Timeout = "TIMEOUT";
    /// <summary>Historical communication failure code.</summary>
    public const string ServiceUnavailable = "SERVICE_UNAVAILABLE";
    /// <summary>Historical absent-response code.</summary>
    public const string NoResponse = "NO_RESPONSE";
    /// <summary>Historical already-terminal job code.</summary>
    public const string DuplicateEvent = "DUPLICATE_EVENT";
    /// <summary>Historical malformed-completion code.</summary>
    public const string InvalidEvent = "INVALID_EVENT";
    /// <summary>Historical announced claim-check archive was not found.</summary>
    public const string ArchiveMissing = "ARCHIVE_MISSING";
}
