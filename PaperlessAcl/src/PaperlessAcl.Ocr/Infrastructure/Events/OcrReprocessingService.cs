using System.Text.Json;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Ocr.Infrastructure.Events;

/// <summary>Authoritative dispatch/receive/confirm/materialize connector request for existing documents or intake.</summary>
/// <param name="Version">Connector or comparison protocol revision.</param>
/// <param name="Operation">Dispatch, receive, confirm or materialize operation.</param>
/// <param name="Intent">Django-owned stable intent carried unchanged across calls.</param>
/// <param name="Reservation">Committed send reservation required only for dispatch.</param>
/// <param name="ConfirmationHandle">Ephemeral ACL handle required only for receipt confirmation.</param>
/// <param name="Receipt">Already committed Django receipt assertion.</param>
/// <param name="Outcome">Retained terminal envelope or configured historical mock outcome.</param>
public sealed record OcrReprocessRequest(int Version, string Operation, OcrIntent Intent,
    OcrSendReservation? Reservation = null, string? ConfirmationHandle = null,
    OcrCommittedReceipt? Receipt = null, string? Outcome = null);
/// <summary>Successful receipt-bound materialization response, granting no canonical writer authority.</summary>
/// <param name="Status">Connector materialization disposition for the receipt-bound successful outcome.</param>
/// <param name="Result">Receipt-bound materialized result.</param>
public sealed record OcrMaterializedResponse(string Status, OcrMaterializedResult Result);
/// <summary>Receipt-bound safe remote failure projected for Django recovery coordination.</summary>
/// <param name="RequestId">Stable integration request identifier.</param>
/// <param name="Generation">Positive attempt generation distinguishing reprocessing work.</param>
/// <param name="ReceiptId">Committed Django receipt row identity.</param>
/// <param name="ReceiptDigest">Digest of the committed terminal receipt bytes.</param>
/// <param name="InputDigest">Digest of the original held processing input.</param>
/// <param name="OptionsDigest">Digest of the immutable effective options snapshot.</param>
/// <param name="Category">Safe terminal processing failure category.</param>
/// <param name="SafeCode">Bounded non-sensitive rejection/failure code.</param>
/// <param name="Retryable">Terminal retry recommendation; not authority to replay locally.</param>
public sealed record OcrFailedResult(string RequestId, long Generation, long ReceiptId,
    string ReceiptDigest, string InputDigest, string OptionsDigest, string Category, string SafeCode, bool Retryable);
/// <summary>Authoritative materialization response for a checked OcrFailed event.</summary>
/// <param name="Status">Receipt-bound terminal failure disposition.</param>
/// <param name="Failure">Receipt-bound safe terminal failure result.</param>
public sealed record OcrFailedResponse(string Status, OcrFailedResult Failure);

/// <summary>The additive authoritative connector reuses the I5 event/receipt protocol.
/// Materialization trusts Django's committed-receipt assertion and never grants a writer.</summary>
/// <param name="connector">Active signed-event/receipt connector.</param>
/// <param name="materializer">Receipt-bound held-artifact reader and legacy result mapper.</param>
public sealed class OcrReprocessingService(OcrEventConnector connector, OcrReceiptMaterializer materializer)
{
    /// <summary>Processes a version-2 authoritative existing-document connector operation.</summary>
    /// <param name="request">Validated request envelope to process.</param>
    /// <param name="client">Authenticated machine-client identity or existing service client.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding a connector response, checked materialized result or bound safe remote-failure response.</returns>
    public async Task<object> ExecuteAsync(OcrReprocessRequest request, string client, CancellationToken ct = default)
        => await Execute(request, client, false, ct);

    /// <summary>Processes a version-3 authoritative intake connector operation.</summary>
    /// <param name="request">Validated request envelope to process.</param>
    /// <param name="client">Authenticated machine-client identity or existing service client.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding a connector response, checked materialized result or bound safe remote-failure response.</returns>
    public async Task<object> ExecuteIntakeAsync(OcrReprocessRequest request, string client, CancellationToken ct = default)
        => await Execute(request, client, true, ct);

    /// <summary>Checks operation-specific context, delegates event exchange or materializes a committed receipt and safe terminal failure.</summary>
    /// <param name="request">Validated request envelope to process.</param>
    /// <param name="client">Authenticated machine-client identity or existing service client.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <param name="intake">Whether the operation targets pre-document intake rather than an existing document.</param>
    /// <returns>A task yielding a connector response, checked materialized result or bound safe remote-failure response.</returns>
    private async Task<object> Execute(OcrReprocessRequest request, string client, bool intake, CancellationToken ct)
    {
        if (client != "paperless-django-ocr" || request.Version != (intake ? 3 : 2) || request.Intent?.Context?.Purpose != "authoritative" ||
            intake != request.Intent.Context.DocumentId.StartsWith("intake:", StringComparison.Ordinal))
            return new OcrConnectorResponse("rejected", SafeCode: "REPROCESS_REQUEST");
        if (request.Operation == "materialize")
        {
            if (request.Receipt is null || request.Outcome is null || request.Reservation is not null || request.ConfirmationHandle is not null)
                throw new ContractException("APPLICATION_RECEIPT");
            try
            {
                return new OcrMaterializedResponse("materialized",
                    await materializer.MaterializeAsync(request.Intent, request.Receipt, request.Outcome, ct));
            }
            catch (ContractException error) when (error.Code == "APPLICATION_OUTCOME_FAILED")
            {
                using var parsed = JsonDocument.Parse(request.Outcome);
                var outcome = parsed.RootElement;
                if (outcome.GetProperty("event_type").GetString() != "OcrFailed") throw;
                var payload = outcome.GetProperty("payload");
                return new OcrFailedResponse("failed", new(request.Intent.Context.RequestId,
                    request.Intent.Context.AttemptGeneration, request.Receipt.ReceiptId, request.Receipt.BodyDigest,
                    request.Intent.Input.GetProperty("digest").GetString()!, outcome.GetProperty("options_digest").GetString()!,
                    payload.GetProperty("category").GetString()!, payload.GetProperty("safe_code").GetString()!,
                    payload.GetProperty("retryable").GetBoolean()));
            }
        }
        if (request.Outcome is not null) return new OcrConnectorResponse("rejected", SafeCode: "REPROCESS_REQUEST");
        var forwarded = new OcrConnectorRequest(request.Version, request.Operation, request.Intent,
            request.Reservation, request.ConfirmationHandle, request.Receipt);
        return intake ? await connector.ExecuteIntakeAsync(forwarded, client, ct)
            : await connector.ExecuteReprocessAsync(forwarded, client, ct);
    }
}
