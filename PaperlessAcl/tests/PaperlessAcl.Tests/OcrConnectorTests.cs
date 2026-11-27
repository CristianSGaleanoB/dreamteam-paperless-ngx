using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Text.Json;
using System.Text.Json.Nodes;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.Events;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Tests;

public sealed class OcrConnectorTests
{
    private readonly FakeTransport transport = new();
    private readonly FakeArtifacts artifacts = new();
    private readonly OcrIntent intent;
    private readonly OcrEventContracts contracts;

    public OcrConnectorTests()
    {
        var catalog = Path.Combine(AppContext.BaseDirectory, "canonical-contracts");
        contracts = new(catalog, new string('a', 64));
        using var vectors = JsonDocument.Parse(File.ReadAllText(Path.Combine(catalog, "vectors/g5.v2.json")));
        var raw = vectors.RootElement.GetProperty("cases").EnumerateArray().Single(c =>
            c.GetProperty("id").GetString() == "valid-request").GetProperty("raw").GetString()!;
        using var doc = JsonDocument.Parse(raw);
        var r = doc.RootElement;
        intent = new(new(r.GetProperty("event_id").GetString()!, r.GetProperty("request_id").GetString()!,
            r.GetProperty("correlation_id").GetString()!, r.GetProperty("target").GetProperty("document_id").GetString()!,
            1, "compare"), r.GetProperty("snapshot").GetRawText(), JsonSerializer.SerializeToElement(new { artifact_id = r.GetProperty("payload").GetProperty("input").GetProperty("artifact_id").GetString(), role = "processing_input", media_type = "application/pdf", byte_length = FakeArtifacts.Input.Length, digest = Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(FakeArtifacts.Input)) }),
            120, DateTimeOffset.UtcNow.AddMinutes(2));
    }

    private OcrEventConnector Connector() => new(contracts, transport, artifacts, TimeSpan.FromSeconds(60), 8);

    [Fact]
    public async Task Truncated_pdf_is_rejected_before_transport_for_multiformat_intake()
    {
        var catalog = Path.Combine(AppContext.BaseDirectory, "canonical-contracts");
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(catalog, "vectors/g5.v5.json")));
        var root = vector.RootElement;
        var validation = new OcrEventContracts(catalog, root.GetProperty("engine_digest").GetString()!,
            root.GetProperty("multiformat_engine_digest").GetString());
        var request = root.GetProperty("request");
        artifacts.Content = Convert.FromBase64String("JVBERi0xLjQKJZOMi54gUmVwb3J0TGFiIEdlbmVyYXRlZCBQREYgZG9jdW1lbnQgaHR0cDovL3d3dy5yZXBvcg==");
        Assert.Equal("adf7e9cf1891b96a34d07fd5b86d699dae99d133301fd62906a1255c9a8f880e",
            Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(artifacts.Content)));
        var descriptor = JsonNode.Parse(request.GetProperty("payload").GetProperty("input").GetRawText())!;
        descriptor["media_type"] = "application/pdf";
        descriptor["byte_length"] = artifacts.Content.Length;
        descriptor["digest"] = Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(artifacts.Content));
        var intake = intent with
        {
            Context = intent.Context with { DocumentId = "intake:" + Guid.NewGuid(), Purpose = "authoritative" },
            Snapshot = request.GetProperty("snapshot").GetRawText(),
            Input = JsonSerializer.SerializeToElement(descriptor)
        };
        var connector = new OcrEventConnector(validation, transport, artifacts, TimeSpan.FromSeconds(60), 8);

        var result = await connector.ExecuteIntakeAsync(new(3, "dispatch", intake, Reservation), "paperless-django-ocr");

        Assert.Equal("rejected", result.Status);
        Assert.Equal("INPUT_CONTENT", result.SafeCode);
        Assert.Equal(1, artifacts.Reads);
        Assert.Equal(0, transport.Published);
        Assert.Equal(0, transport.Reads);
    }

    private (OcrIntent Other, OcrDelivery Delivery) OtherDelivery()
    {
        var other = intent with { Context = intent.Context with { RequestId = Guid.NewGuid().ToString(), EventId = Guid.NewGuid().ToString() } };
        var outcome = JsonNode.Parse(Outcome())!;
        outcome["request_id"] = other.Context.RequestId;
        outcome["causation_id"] = other.Context.EventId;
        return (other, new("1-0", outcome.ToJsonString(), 1, null));
    }

    [Fact]
    public async Task Deferred_capacity_preserves_the_matching_waiter_and_never_acknowledges_for_another_request()
    {
        var (other, delivery) = OtherDelivery();
        var connector = new OcrEventConnector(contracts, transport, artifacts, TimeSpan.FromSeconds(60), 1);
        transport.Deliveries = [delivery];
        Assert.Equal("none", (await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr")).Status);
        Assert.Equal("RECEIPT_CAPACITY", (await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr")).SafeCode);
        Assert.Equal("received", (await connector.ExecuteAsync(new(1, "receive", other), "paperless-django-ocr")).Disposition);
        Assert.Equal(0, transport.Acknowledged);
        Assert.Equal(1, artifacts.Validations);
    }

    [Fact]
    [Trait("Scope", "General")]
    public async Task Valid_general_result_can_be_received_after_more_than_three_broker_deliveries()
    {
        var catalog = Path.Combine(AppContext.BaseDirectory, "canonical-contracts");
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(catalog, "vectors/g5.v5.json")));
        var root = vector.RootElement;
        var generalContracts = new OcrEventContracts(catalog, root.GetProperty("engine_digest").GetString()!,
            root.GetProperty("multiformat_engine_digest").GetString());
        var request = root.GetProperty("request");
        var general = new OcrIntent(new(request.GetProperty("event_id").GetString()!,
            request.GetProperty("request_id").GetString()!, request.GetProperty("correlation_id").GetString()!,
            request.GetProperty("target").GetProperty("document_id").GetString()!,
            request.GetProperty("attempt_generation").GetInt64(), "authoritative"),
            request.GetProperty("snapshot").GetRawText(), request.GetProperty("payload").GetProperty("input").Clone(),
            request.GetProperty("payload").GetProperty("deadline_seconds").GetInt32(), DateTimeOffset.UtcNow.AddMinutes(2));
        artifacts.Content = Convert.FromBase64String(root.GetProperty("input_content_base64").GetString()!);
        var completed = JsonNode.Parse(root.GetProperty("completed").GetRawText())!;
        completed["purpose"] = general.Context.Purpose;
        transport.Deliveries = [new("7-0", completed.ToJsonString(), 7, null)];
        var connector = new OcrEventConnector(generalContracts, transport, artifacts, TimeSpan.FromSeconds(60), 8);

        var candidate = await connector.ExecuteReprocessAsync(new(2, "receive", general), "paperless-django-ocr");

        Assert.Equal("received", candidate.Disposition);
        Assert.Null(candidate.SafeCode);
        Assert.Equal(0, transport.Acknowledged);
        var confirmation = new OcrConnectorRequest(2, "confirm", general,
            ConfirmationHandle: candidate.ConfirmationHandle,
            Receipt: new(1, candidate.EventId, candidate.BodyDigest!, "received"));
        Assert.Equal("acknowledged", (await connector.ExecuteReprocessAsync(confirmation, "paperless-django-ocr")).Status);
        Assert.Equal(new[] { "7-0" }, transport.AcknowledgedIds);
    }

    [Fact]
    public async Task Full_deferred_buffer_does_not_block_a_new_matching_outcome()
    {
        var (_, foreign) = OtherDelivery();
        var connector = new OcrEventConnector(contracts, transport, artifacts, TimeSpan.FromSeconds(60), 1);
        transport.Deliveries = [foreign];
        Assert.Equal("none", (await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr")).Status);
        transport.Deliveries = [new("2-0", Outcome(), 1, null)];

        var candidate = await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");

        Assert.Equal("candidate", candidate.Status);
        Assert.Equal("received", candidate.Disposition);
        Assert.Equal("2-0", candidate.EntryId);
        Assert.Equal(2, transport.Reads);
        Assert.Equal(0, transport.Acknowledged);
        Assert.Equal("acknowledged", (await connector.ExecuteAsync(Confirmation(candidate), "paperless-django-ocr")).Status);
        Assert.Equal(new[] { "2-0" }, transport.AcknowledgedIds);
    }

    [Fact]
    public async Task Full_deferred_buffer_rotates_foreign_observations_without_acknowledging_them()
    {
        var (_, first) = OtherDelivery();
        var (other, second) = OtherDelivery();
        second = second with { Id = "2-0" };
        var connector = new OcrEventConnector(contracts, transport, artifacts, TimeSpan.FromSeconds(60), 1);
        transport.Deliveries = [first];
        Assert.Equal("none", (await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr")).Status);
        transport.Deliveries = [second];
        Assert.Equal("none", (await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr")).Status);
        transport.Deliveries = [];

        var candidate = await connector.ExecuteAsync(new(1, "receive", other), "paperless-django-ocr");

        Assert.Equal("candidate", candidate.Status);
        Assert.Equal("received", candidate.Disposition);
        Assert.Equal(second.Id, candidate.EntryId);
        Assert.Equal(2, transport.Reads);
        Assert.Equal(0, transport.Acknowledged);
    }

    [Fact]
    public async Task Capacity_eviction_keeps_the_foreign_delivery_reclaimable_with_the_same_identity()
    {
        var (other, foreign) = OtherDelivery();
        var clock = new ManualClock(DateTimeOffset.UtcNow);
        var connector = new OcrEventConnector(contracts, transport, artifacts, TimeSpan.FromSeconds(60), 1, clock);
        transport.Deliveries = [foreign];
        await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");
        transport.Deliveries = [new("2-0", Outcome(), 1, null)];
        var matching = await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");
        Assert.Equal("candidate", matching.Status);
        clock.Now += TimeSpan.FromSeconds(60);
        transport.Deliveries = [foreign with { DeliveryCount = 2 }];

        var reclaimed = await connector.ExecuteAsync(new(1, "receive", other), "paperless-django-ocr");

        Assert.Equal("candidate", reclaimed.Status);
        Assert.Equal("received", reclaimed.Disposition);
        Assert.Equal(foreign.Id, reclaimed.EntryId);
        Assert.Equal(foreign.Body, reclaimed.Body);
        Assert.Equal(0, transport.Acknowledged);
    }

    [Fact]
    public async Task Full_candidate_capacity_keeps_confirmation_valid_without_reading_more_deliveries()
    {
        transport.Deliveries = [new("1-0", Outcome(), 1, null)];
        var connector = new OcrEventConnector(contracts, transport, artifacts, TimeSpan.FromSeconds(60), 1);
        var candidate = await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");
        var (other, foreign) = OtherDelivery();
        transport.Deliveries = [foreign with { Id = "2-0" }];

        Assert.Equal("RECEIPT_CAPACITY", (await connector.ExecuteAsync(new(1, "receive", other), "paperless-django-ocr")).SafeCode);
        Assert.Equal(1, transport.Reads);
        Assert.Equal(0, transport.Acknowledged);
        Assert.Equal("acknowledged", (await connector.ExecuteAsync(Confirmation(candidate), "paperless-django-ocr")).Status);
        Assert.Equal(new[] { "1-0" }, transport.AcknowledgedIds);
    }

    [Theory]
    [InlineData("trust")]
    [InlineData("artifact")]
    public async Task Capacity_eviction_preserves_quarantine_and_commit_before_ack(string failure)
    {
        var (_, foreign) = OtherDelivery();
        var connector = new OcrEventConnector(contracts, transport, artifacts, TimeSpan.FromSeconds(60), 1);
        transport.Deliveries = [foreign];
        await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");
        transport.Deliveries = [new("2-0", Outcome(), 1, null)];
        transport.TrustFailure = failure == "trust" ? "TRUST_MISSING" : null;
        artifacts.OutcomeFailure = failure == "artifact" ? "ARTIFACT_INTEGRITY" : null;

        var candidate = await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");

        Assert.Equal("candidate", candidate.Status);
        Assert.Equal("quarantined", candidate.Disposition);
        Assert.Null(candidate.Body);
        Assert.Equal(0, transport.Acknowledged);
        Assert.Equal("acknowledged", (await connector.ExecuteAsync(Confirmation(candidate), "paperless-django-ocr")).Status);
        Assert.Equal(new[] { "2-0" }, transport.AcknowledgedIds);
    }

    [Fact]
    public async Task Losing_deferred_memory_requires_the_same_unacknowledged_delivery_to_be_reclaimed()
    {
        var (other, delivery) = OtherDelivery();
        transport.Deliveries = [delivery];
        Assert.Equal("none", (await Connector().ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr")).Status);
        transport.Deliveries = [delivery with { DeliveryCount = 2 }];
        var candidate = await Connector().ExecuteAsync(new(1, "receive", other), "paperless-django-ocr");
        Assert.Equal("received", candidate.Disposition);
        Assert.Equal(delivery.Id, candidate.EntryId);
        Assert.Equal(0, transport.Acknowledged);
    }

    [Fact]
    public async Task Concurrent_waiters_can_receive_their_own_deferred_outcome_without_broker_reclaim()
    {
        var other = intent with { Context = intent.Context with { RequestId = Guid.NewGuid().ToString(), EventId = Guid.NewGuid().ToString() } };
        var outcome = JsonNode.Parse(Outcome())!;
        outcome["request_id"] = other.Context.RequestId;
        outcome["causation_id"] = other.Context.EventId;
        transport.Deliveries = [new("1-0", outcome.ToJsonString(), 1, null)];
        var connector = Connector();
        Assert.Equal("none", (await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr")).Status);
        Assert.Equal(0, transport.Acknowledged);
        transport.Deliveries = [];
        var candidate = await connector.ExecuteAsync(new(1, "receive", other), "paperless-django-ocr");
        Assert.Equal("candidate", candidate.Status);
        Assert.Equal("received", candidate.Disposition);
        Assert.Equal("1-0", candidate.EntryId);
        Assert.Equal(0, transport.Acknowledged);
        var confirmation = new OcrConnectorRequest(1, "confirm", other, ConfirmationHandle: candidate.ConfirmationHandle,
            Receipt: new(1, candidate.EventId, candidate.BodyDigest!, "received"));
        Assert.Equal("acknowledged", (await connector.ExecuteAsync(confirmation, "paperless-django-ocr")).Status);
        Assert.Equal(new[] { "1-0" }, transport.AcknowledgedIds);
    }

    [Fact]
    public async Task Reservation_that_expires_during_artifact_preparation_cannot_publish()
    {
        var clock = new ManualClock(DateTimeOffset.UtcNow);
        artifacts.OnRead = () => clock.Now = clock.Now.AddMinutes(3);
        var connector = new OcrEventConnector(contracts, transport, artifacts, TimeSpan.FromSeconds(60), 8, clock);
        var result = await connector.ExecuteAsync(new(1, "dispatch", intent, Reservation), "paperless-django-ocr");
        Assert.Equal("rejected", result.Status);
        Assert.Equal("SEND_RESERVATION", result.SafeCode);
        Assert.Equal(0, transport.Published);
    }

    [Fact]
    public async Task Dispatch_without_committed_reservation_cannot_publish()
    {
        Assert.Equal("rejected", (await Connector().ExecuteAsync(new(1, "dispatch", intent), "paperless-django-ocr")).Status);
        Assert.Equal(0, transport.Published);
    }

    [Fact]
    public async Task Invalid_version_or_unapproved_purpose_cannot_read_artifacts()
    {
        Assert.Equal("rejected", (await Connector().ExecuteAsync(new(2, "receive", intent), "paperless-django-ocr")).Status);
        Assert.Equal("rejected", (await Connector().ExecuteAsync(new(1, "receive", intent with
            { Context = intent.Context with { Purpose = "authoritative" } }), "paperless-django-ocr")).Status);
        Assert.Equal(0, artifacts.Reads);
    }

    [Fact]
    public async Task Empty_receive_does_not_acknowledge()
    {
        Assert.Equal("none", (await Connector().ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr")).Status);
        Assert.Equal(0, transport.Acknowledged);
    }

    private OcrSendReservation Reservation => new(Guid.NewGuid(), 1, 1, DateTimeOffset.UtcNow.AddMinutes(1));

    private string Outcome()
    {
        var catalog = Path.Combine(AppContext.BaseDirectory, "canonical-contracts");
        using var vectors = JsonDocument.Parse(File.ReadAllText(Path.Combine(catalog, "vectors/g5.v2.json")));
        var outcome = JsonNode.Parse(vectors.RootElement.GetProperty("cases").EnumerateArray().Single(c =>
            c.GetProperty("id").GetString() == "valid-completed").GetProperty("raw").GetString()!)!;
        var request = JsonNode.Parse(new OcrRequestMapper(contracts).Prepare(intent.Context, intent.Snapshot,
            intent.Input, FakeArtifacts.Input, intent.DeadlineSeconds))!;
        foreach (var field in new[] { "request_id", "correlation_id", "purpose", "operation", "target",
            "attempt_generation", "checksum", "snapshot", "options_digest" })
            outcome[field] = request[field]!.DeepClone();
        outcome["causation_id"] = intent.Context.EventId;
        return contracts.Read(outcome.ToJsonString());
    }

    private OcrConnectorRequest Confirmation(OcrConnectorResponse candidate) => new(1, "confirm", intent,
        ConfirmationHandle: candidate.ConfirmationHandle,
        Receipt: new(1, candidate.EventId, candidate.BodyDigest!, candidate.Disposition!));

    [Fact]
    public async Task Repeated_dispatch_preserves_event_bytes_and_digest()
    {
        var connector = Connector();
        var request = new OcrConnectorRequest(1, "dispatch", intent, Reservation);
        var first = await connector.ExecuteAsync(request, "paperless-django-ocr");
        var second = await connector.ExecuteAsync(request with { Reservation = Reservation with { SendCount = 2 } },
            "paperless-django-ocr");
        Assert.Equal("confirmed", first.Status);
        Assert.Equal(first, second);
        Assert.Equal(new[] { first.RequestBody, first.RequestBody }, transport.Bodies);
        Assert.Equal(JsonCanonicalization.Digest(first.RequestBody!), first.RequestDigest);
    }

    [Theory]
    [InlineData("timeout")]
    [InlineData("io")]
    [InlineData("cancellation")]
    public async Task Uncertain_publication_preserves_canonical_identity(string failure)
    {
        transport.PublicationFailure = failure switch
        {
            "timeout" => new TimeoutException(), "io" => new IOException(), _ => new OperationCanceledException()
        };
        var result = await Connector().ExecuteAsync(new(1, "dispatch", intent, Reservation), "paperless-django-ocr");
        Assert.Equal("unknown", result.Status);
        Assert.Equal("PUBLICATION_UNKNOWN", result.SafeCode);
        Assert.Equal(JsonCanonicalization.Digest(result.RequestBody!), result.RequestDigest);
        Assert.Equal(1, transport.Published);
        Assert.Equal(0, transport.Acknowledged);
    }

    [Fact]
    public async Task Invalid_preparation_is_rejected_before_publication()
    {
        var result = await Connector().ExecuteAsync(new(1, "dispatch", intent with { Snapshot = "{}" }, Reservation),
            "paperless-django-ocr");
        Assert.Equal("rejected", result.Status);
        Assert.NotNull(result.SafeCode);
        Assert.Equal(0, transport.Published);
    }

    [Fact]
    public async Task Valid_candidate_requires_matching_commit_confirmation_before_ack()
    {
        var body = Outcome();
        transport.Deliveries = [new("1-0", body, 1, "signed-test-sidecar")];
        var connector = Connector();
        var candidate = await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");
        Assert.Equal("candidate", candidate.Status);
        Assert.Equal("received", candidate.Disposition);
        Assert.Equal(body, candidate.Body);
        Assert.Equal(JsonCanonicalization.Digest(body), candidate.BodyDigest);
        Assert.Equal("test.outcomes", candidate.Stream);
        Assert.Equal("test.acl", candidate.Group);
        Assert.Equal("1-0", candidate.EntryId);
        Assert.Equal(1, artifacts.Validations);
        Assert.Equal(0, transport.Acknowledged);
        Assert.Equal("acknowledged", (await connector.ExecuteAsync(Confirmation(candidate), "paperless-django-ocr")).Status);
        Assert.Equal(new[] { "1-0" }, transport.AcknowledgedIds);
    }

    [Theory]
    [InlineData("event")]
    [InlineData("digest")]
    [InlineData("disposition")]
    [InlineData("receipt")]
    [InlineData("handle")]
    [InlineData("intent")]
    [InlineData("client")]
    public async Task Mismatched_confirmation_leaves_candidate_pending(string field)
    {
        transport.Deliveries = [new("1-0", Outcome(), 1, "signed-test-sidecar")];
        var connector = Connector();
        var candidate = await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");
        var confirmation = Confirmation(candidate);
        confirmation = field switch
        {
            "event" => confirmation with { Receipt = confirmation.Receipt! with { EventId = Guid.NewGuid().ToString() } },
            "digest" => confirmation with { Receipt = confirmation.Receipt! with { BodyDigest = new string('f', 64) } },
            "disposition" => confirmation with { Receipt = confirmation.Receipt! with { Disposition = "quarantined" } },
            "receipt" => confirmation with { Receipt = confirmation.Receipt! with { ReceiptId = 0 } },
            "handle" => confirmation with { ConfirmationHandle = "unknown" },
            "intent" => confirmation with { Intent = intent with { DeadlineSeconds = 119 } },
            _ => confirmation
        };
        Assert.Equal("rejected", (await connector.ExecuteAsync(confirmation,
            field == "client" ? "diagnostic-client" : "paperless-django-ocr")).Status);
        Assert.Equal(0, transport.Acknowledged);
        Assert.Equal("acknowledged", (await connector.ExecuteAsync(Confirmation(candidate), "paperless-django-ocr")).Status);
    }

    [Theory]
    [InlineData("trust")]
    [InlineData("artifact")]
    [InlineData("delivery")]
    [InlineData("malformed")]
    public async Task Quarantine_exposes_no_untrusted_body_and_still_requires_confirmation(string failure)
    {
        transport.Deliveries = [new("1-0", failure == "malformed" ? "{}" : Outcome(), failure == "delivery" ? 4 : 1, null)];
        transport.TrustFailure = failure == "trust" ? "TRUST_MISSING" : null;
        artifacts.OutcomeFailure = failure == "artifact" ? "ARTIFACT_INTEGRITY" : null;
        var connector = Connector();
        var candidate = await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");
        Assert.Equal("candidate", candidate.Status);
        Assert.Equal("quarantined", candidate.Disposition);
        Assert.NotNull(candidate.SafeCode);
        Assert.Null(candidate.Body);
        Assert.Null(candidate.EventId);
        Assert.Equal(0, transport.Acknowledged);
        Assert.Equal("acknowledged", (await connector.ExecuteAsync(Confirmation(candidate), "paperless-django-ocr")).Status);
    }

    [Fact]
    public async Task Lost_acl_state_rejects_old_handle_and_allows_reclaimed_candidate()
    {
        transport.Deliveries = [new("1-0", Outcome(), 1, null)];
        var candidate = await Connector().ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");
        var restarted = Connector();
        Assert.Equal("rejected", (await restarted.ExecuteAsync(Confirmation(candidate), "paperless-django-ocr")).Status);
        Assert.Equal(0, transport.Acknowledged);
        var reclaimed = await restarted.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");
        Assert.NotEqual(candidate.ConfirmationHandle, reclaimed.ConfirmationHandle);
        Assert.Equal(candidate.BodyDigest, reclaimed.BodyDigest);
        Assert.Equal("acknowledged", (await restarted.ExecuteAsync(Confirmation(reclaimed), "paperless-django-ocr")).Status);
    }

    [Theory]
    [InlineData("token")]
    [InlineData("revision")]
    [InlineData("send-zero")]
    [InlineData("send-exhausted")]
    [InlineData("lease")]
    [InlineData("admission")]
    public async Task Invalid_or_exhausted_reservation_has_no_external_side_effect(string field)
    {
        var reservation = field switch
        {
            "token" => Reservation with { PublisherToken = Guid.Empty },
            "revision" => Reservation with { Revision = 0 },
            "send-zero" => Reservation with { SendCount = 0 },
            "send-exhausted" => Reservation with { SendCount = 4 },
            "lease" => Reservation with { LeaseUntil = DateTimeOffset.UtcNow.AddSeconds(-1) },
            _ => Reservation
        };
        var saved = field == "admission" ? intent with { AdmissionExpiresAt = DateTimeOffset.UtcNow.AddSeconds(-1) } : intent;
        var result = await Connector().ExecuteAsync(new(1, "dispatch", saved, reservation), "paperless-django-ocr");
        Assert.Equal("rejected", result.Status);
        Assert.Equal("SEND_RESERVATION", result.SafeCode);
        Assert.Equal(0, artifacts.Reads);
        Assert.Equal(0, transport.Published);
    }

    [Fact]
    public async Task Unknown_ack_keeps_same_confirmation_retryable()
    {
        transport.Deliveries = [new("1-0", Outcome(), 1, null)];
        var connector = Connector();
        var candidate = await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");
        transport.AcknowledgementFailure = new IOException();
        await Assert.ThrowsAsync<IOException>(() => connector.ExecuteAsync(Confirmation(candidate), "paperless-django-ocr"));
        transport.AcknowledgementFailure = null;
        Assert.Equal("acknowledged", (await connector.ExecuteAsync(Confirmation(candidate), "paperless-django-ocr")).Status);
        Assert.Equal(new[] { "1-0" }, transport.AcknowledgedIds);
    }

    [Fact]
    public async Task Expired_handle_cannot_ack_and_reclaim_preserves_receipt_identity()
    {
        var clock = new ManualClock(DateTimeOffset.UtcNow);
        transport.Deliveries = [new("1-0", Outcome(), 1, null)];
        var connector = new OcrEventConnector(contracts, transport, artifacts, TimeSpan.FromSeconds(60), 1, clock);
        var candidate = await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");
        Assert.Equal("RECEIPT_CAPACITY", (await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr")).SafeCode);
        clock.Now += TimeSpan.FromSeconds(60);
        Assert.Equal("rejected", (await connector.ExecuteAsync(Confirmation(candidate), "paperless-django-ocr")).Status);
        Assert.Equal(0, transport.Acknowledged);
        var reclaimed = await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");
        Assert.Equal("candidate", reclaimed.Status);
        Assert.Equal(candidate.BodyDigest, reclaimed.BodyDigest);
        Assert.Equal(candidate.EntryId, reclaimed.EntryId);
        Assert.Equal("acknowledged", (await connector.ExecuteAsync(Confirmation(reclaimed), "paperless-django-ocr")).Status);
    }

    [Theory]
    [InlineData(0, 1)]
    [InlineData(61, 1)]
    [InlineData(60, 0)]
    public void Unbounded_confirmation_policy_is_rejected(int lifetime, int capacity)
    {
        Assert.Throws<ArgumentException>(() => new OcrEventConnector(contracts, transport, artifacts,
            TimeSpan.FromSeconds(lifetime), capacity));
    }

    [Theory]
    [InlineData("operation")]
    [InlineData("intent")]
    [InlineData("context")]
    [InlineData("handle")]
    [InlineData("receipt")]
    [InlineData("reservation")]
    public async Task Invalid_operation_shape_is_rejected_before_artifact_access(string field)
    {
        var request = new OcrConnectorRequest(1, "receive", intent);
        request = field switch
        {
            "operation" => request with { Operation = "apply" },
            "intent" => request with { Intent = null! },
            "context" => request with { Intent = intent with { Context = null! } },
            "handle" => request with { ConfirmationHandle = "not-for-receive" },
            "receipt" => request with { Receipt = new(1, null, new string('a', 64), "quarantined") },
            _ => request with { Reservation = Reservation }
        };
        Assert.Equal("rejected", (await Connector().ExecuteAsync(request, "paperless-django-ocr")).Status);
        Assert.Equal(0, artifacts.Reads);
        Assert.Equal(0, transport.Published);
        Assert.Equal(0, transport.Acknowledged);
    }

    [Fact]
    public async Task Outcome_for_another_request_is_never_acknowledged_as_this_receipt()
    {
        var other = JsonNode.Parse(Outcome())!;
        other["request_id"] = Guid.NewGuid().ToString();
        transport.Deliveries = [new("1-0", other.ToJsonString(), 1, null), new("2-0", Outcome(), 1, null)];
        var connector = Connector();
        var candidate = await connector.ExecuteAsync(new(1, "receive", intent), "paperless-django-ocr");
        Assert.Equal("2-0", candidate.EntryId);
        Assert.Equal(0, transport.Acknowledged);
        Assert.Equal("acknowledged", (await connector.ExecuteAsync(Confirmation(candidate), "paperless-django-ocr")).Status);
        Assert.Equal(new[] { "2-0" }, transport.AcknowledgedIds);
    }

    private sealed class ManualClock(DateTimeOffset initial) : TimeProvider
    {
        public DateTimeOffset Now = initial;
        public override DateTimeOffset GetUtcNow() => Now;
    }

    private sealed class FakeArtifacts : IOcrConnectorArtifacts
    {
        public static readonly byte[] Input = "%PDF synthetic connector"u8.ToArray();
        public byte[] Content = Input;
        public int Reads;
        public int Validations;
        public string? OutcomeFailure;
        public Action? OnRead;
        public Task<byte[]> ReadInputAsync(OcrIntent i, CancellationToken ct) { Reads++; OnRead?.Invoke(); return Task.FromResult(Content); }
        public Task ValidateOutcomeAsync(OcrIntent i, string outcome, CancellationToken ct)
        {
            Validations++;
            if (OutcomeFailure is not null) throw new ContractException(OutcomeFailure);
            return Task.CompletedTask;
        }
    }
    private sealed class FakeTransport : IOcrEventTransport
    {
        public string OutcomeStream => "test.outcomes";
        public string OutcomeGroup => "test.acl";
        public int Published;
        public int Reads;
        public int Acknowledged;
        public readonly List<string> Bodies = [];
        public readonly List<string> AcknowledgedIds = [];
        public IReadOnlyList<OcrDelivery> Deliveries = [];
        public Exception? PublicationFailure;
        public Exception? AcknowledgementFailure;
        public string? TrustFailure;
        public Task PublishAsync(string b, DateTimeOffset e, CancellationToken ct)
        {
            Published++; Bodies.Add(b);
            if (PublicationFailure is not null) throw PublicationFailure;
            return Task.CompletedTask;
        }
        public Task<IReadOnlyList<OcrDelivery>> ReceiveAsync(CancellationToken ct)
        {
            Reads++;
            return Task.FromResult(Deliveries);
        }
        public string? Verify(OcrDelivery d) => TrustFailure;
        public Task AcknowledgeAsync(string id, CancellationToken ct)
        {
            if (AcknowledgementFailure is not null) throw AcknowledgementFailure;
            Acknowledged++; AcknowledgedIds.Add(id); return Task.CompletedTask;
        }
    }
}
