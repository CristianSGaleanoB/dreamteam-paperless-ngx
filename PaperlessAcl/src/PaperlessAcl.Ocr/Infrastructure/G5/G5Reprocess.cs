using System.Text.Json;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Ocr.Infrastructure.G5;

public sealed record G5ReprocessRequest(int Version, string Operation, G5Intent Intent,
    G5SendReservation? Reservation = null, string? ConfirmationHandle = null,
    G5CommittedReceipt? Receipt = null, string? Outcome = null);
public sealed record G5MaterializedResponse(string Status, G5MaterializedResult Result);
public sealed record G5FailedResult(string RequestId, long Generation, long ReceiptId,
    string ReceiptDigest, string InputDigest, string OptionsDigest, string Category, string SafeCode, bool Retryable);
public sealed record G5FailedResponse(string Status, G5FailedResult Failure);

/// <summary>The additive authoritative connector reuses the I5 event/receipt protocol.
/// Materialization trusts Django's committed-receipt assertion and never grants a writer.</summary>
public sealed class G5Reprocess(G5Connector connector, G5ResultMaterializer materializer)
{
    public async Task<object> ExecuteAsync(G5ReprocessRequest request, string client, CancellationToken ct = default)
        => await Execute(request, client, false, ct);

    public async Task<object> ExecuteIntakeAsync(G5ReprocessRequest request, string client, CancellationToken ct = default)
        => await Execute(request, client, true, ct);

    private async Task<object> Execute(G5ReprocessRequest request, string client, bool intake, CancellationToken ct)
    {
        if (client != "paperless-django-ocr" || request.Version != (intake ? 3 : 2) || request.Intent?.Context?.Purpose != "authoritative" ||
            intake != request.Intent.Context.DocumentId.StartsWith("intake:", StringComparison.Ordinal))
            return new G5ConnectorResponse("rejected", SafeCode: "REPROCESS_REQUEST");
        if (request.Operation == "materialize")
        {
            if (request.Receipt is null || request.Outcome is null || request.Reservation is not null || request.ConfirmationHandle is not null)
                throw new ContractException("APPLICATION_RECEIPT");
            try
            {
                return new G5MaterializedResponse("materialized",
                    await materializer.MaterializeAsync(request.Intent, request.Receipt, request.Outcome, ct));
            }
            catch (ContractException error) when (error.Code == "APPLICATION_OUTCOME_FAILED")
            {
                using var parsed = JsonDocument.Parse(request.Outcome);
                var outcome = parsed.RootElement;
                if (outcome.GetProperty("event_type").GetString() != "OcrFailed") throw;
                var payload = outcome.GetProperty("payload");
                return new G5FailedResponse("failed", new(request.Intent.Context.RequestId,
                    request.Intent.Context.AttemptGeneration, request.Receipt.ReceiptId, request.Receipt.BodyDigest,
                    request.Intent.Input.GetProperty("digest").GetString()!, outcome.GetProperty("options_digest").GetString()!,
                    payload.GetProperty("category").GetString()!, payload.GetProperty("safe_code").GetString()!,
                    payload.GetProperty("retryable").GetBoolean()));
            }
        }
        if (request.Outcome is not null) return new G5ConnectorResponse("rejected", SafeCode: "REPROCESS_REQUEST");
        var forwarded = new G5ConnectorRequest(request.Version, request.Operation, request.Intent,
            request.Reservation, request.ConfirmationHandle, request.Receipt);
        return intake ? await connector.ExecuteIntakeAsync(forwarded, client, ct)
            : await connector.ExecuteReprocessAsync(forwarded, client, ct);
    }
}
