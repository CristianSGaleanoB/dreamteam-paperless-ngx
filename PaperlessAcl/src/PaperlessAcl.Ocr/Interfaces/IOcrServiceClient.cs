using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Models.Contract;

namespace PaperlessAcl.Ocr.Interfaces;

/// <summary>
/// Transport channel between the ACL and the OCR service, broker or mock.
/// </summary>
public interface IOcrServiceClient
{
    /// <summary>Exchanges a historical v1 request for a correlated completion under caller cancellation.</summary>
    /// <param name="requestEvent">Historical v1 request envelope.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding a historical v1 completion correlated with the supplied job identity.</returns>
    Task<EventEnvelope<OcrCompletedPayload>> ProcessOcrJobAsync(
        EventEnvelope<DocumentReceivedPayload> requestEvent,
        CancellationToken ct = default);
}
