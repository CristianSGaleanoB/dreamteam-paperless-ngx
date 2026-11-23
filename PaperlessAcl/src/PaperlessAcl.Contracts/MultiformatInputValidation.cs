namespace PaperlessAcl.Contracts;

/// <summary>Only screens original-byte markers. Service-owned parsers and decoders must
/// still validate structure, resource limits and the claimed document format.</summary>
public static class MultiformatInputValidation
{
    public static void Validate(string media, ReadOnlySpan<byte> content)
    {
        if (media is "application/pdf" or "image/jpeg")
        {
            InputMediaValidation.Validate(media, content);
            return;
        }
        var valid = media switch
        {
            "image/png" => content.Length >= 24 && content[..8].SequenceEqual(new byte[] { 0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a }),
            "image/tiff" => content.Length >= 8 && (content.StartsWith("II*\0"u8) || content.StartsWith("MM\0*"u8) ||
                content.StartsWith("II+\0"u8) || content.StartsWith("MM\0+"u8)),
            "image/gif" => content.Length >= 13 && (content.StartsWith("GIF87a"u8) || content.StartsWith("GIF89a"u8)),
            "image/bmp" => content.Length >= 26 && content.StartsWith("BM"u8),
            "image/webp" => content.Length >= 16 && content.StartsWith("RIFF"u8) && content[8..12].SequenceEqual("WEBP"u8),
            "image/heic" => content.Length >= 16 && content[4..8].SequenceEqual("ftyp"u8),
            "application/msword" or "application/vnd.ms-excel" or "application/vnd.ms-powerpoint" =>
                content.Length >= 8 && content[..8].SequenceEqual(new byte[] { 0xd0, 0xcf, 0x11, 0xe0, 0xa1, 0xb1, 0x1a, 0xe1 }),
            "text/rtf" => content.StartsWith("{\\rtf"u8),
            "message/rfc822" => content.Length > 0 && content.IndexOf((byte)':') > 0,
            "text/plain" or "text/csv" or "application/csv" or "text/markdown" => content.Length > 0,
            _ => content.Length >= 4 && content.StartsWith("PK\x03\x04"u8) &&
                (media.StartsWith("application/vnd.openxmlformats-officedocument.", StringComparison.Ordinal) ||
                 media.StartsWith("application/vnd.oasis.opendocument.", StringComparison.Ordinal))
        };
        if (!valid) throw new ContractException("INPUT_CONTENT");
    }
}
