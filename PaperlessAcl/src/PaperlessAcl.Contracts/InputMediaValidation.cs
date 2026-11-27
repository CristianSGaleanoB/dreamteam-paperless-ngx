namespace PaperlessAcl.Contracts;

/// <summary>Admission screening only. Full content decoding and resource validation belong
/// to the service preparation boundary; a valid marker does not establish a valid document.</summary>
public static class InputMediaValidation
{
    private delegate void Validator(ReadOnlySpan<byte> content);

    private static readonly IReadOnlyDictionary<string, Validator> Validators = new Dictionary<string, Validator>(StringComparer.Ordinal)
    {
        ["application/pdf"] = G5Contracts.ValidatePdfInput,
        ["image/jpeg"] = ValidateJpeg
    };

    public static void Validate(string mediaType, ReadOnlySpan<byte> content)
    {
        if (!Validators.TryGetValue(mediaType, out var validate)) throw new ContractException("UNSUPPORTED_PROFILE");
        validate(content);
    }

    private static void ValidateJpeg(ReadOnlySpan<byte> content)
    {
        if (content.Length < 4 || content[0] != 0xff || content[1] != 0xd8 || content[2] != 0xff)
            throw new ContractException("INPUT_CONTENT");
    }
}
