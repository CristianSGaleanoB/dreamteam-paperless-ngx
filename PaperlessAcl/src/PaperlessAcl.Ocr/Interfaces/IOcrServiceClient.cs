using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Models.Contract;

namespace PaperlessAcl.Ocr.Interfaces;

/// <summary>
/// Transport channel between the ACL and the OCR service, broker or mock.
/// </summary>
public interface IOcrServiceClient
{
    Task<EventEnvelope<OcrCompletedPayload>> ProcessOcrJobAsync(
        EventEnvelope<DocumentReceivedPayload> requestEvent,
        CancellationToken ct = default);
}
