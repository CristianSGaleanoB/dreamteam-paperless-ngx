using System.Text.Json;
using System.Text.Json.Nodes;
using OcrService.Application;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.EventIntegration;

var directory = args[0];
var contracts = new EventContracts(directory);
var vectors = JsonNode.Parse(File.ReadAllText(Path.Combine(directory, "vectors", "events.v1.json")))!.AsArray();
var checks = 0;
void Check(bool condition, string label)
{
    if (!condition) throw new InvalidOperationException("FAILED: " + label);
    checks++;
}
var roundtrips = new JsonArray();
foreach (var item in vectors)
{
    var valid = item!["valid"]!.GetValue<bool>();
    OcrEvent? value = null;
    try { value = contracts.Read(item["instance"]!.ToJsonString()); }
    catch (ContractException) { }
    Check((value is not null) == valid, item["id"]!.GetValue<string>());
    if (value is not null) roundtrips.Add(new JsonObject
    {
        ["id"] = item["id"]!.DeepClone(), ["instance"] = JsonNode.Parse(contracts.Write(value))
    });
}
File.WriteAllText("/tmp/f048-roundtrips.json", roundtrips.ToJsonString());
var request = contracts.Read(vectors[0]!["instance"]!.ToJsonString());
if (args.Length > 1 && args[1] == "security")
{
    // Characterization only: schema producer strings are claims, not authenticated principals.
    const string marker = "SYNTHETIC_CREDENTIAL_CANARY_F052";
    var securityBroker = new DeterministicStreams();
    var securityJournal = new FileEventJournal("/tmp/f052-service");
    var securityService = new EventExchange(contracts, securityBroker, securityJournal, true);
    var securityAclJournal = new FileEventJournal("/tmp/f052-acl");
    var securityAcl = new EventExchange(contracts, securityBroker, securityAclJournal, true);
    var securityProcessor = new TransportTestProcessor(contracts, true);
    var processCalls = 0;
    Task<OcrEvent> ProcessSynthetic(OcrEvent value, CancellationToken ct)
    {
        processCalls++;
        return securityProcessor.ProcessAsync(value, ct);
    }
    var raw = contracts.Write(request);
    var invalid = new List<JsonObject>();
    foreach (var field in new[] { "producer", "event_id", "correlation_id", "schema_id" })
    {
        var missing = JsonNode.Parse(raw)!.AsObject();
        missing.Remove(field);
        invalid.Add(missing);
    }
    var wrongProducer = JsonNode.Parse(raw)!.AsObject();
    wrongProducer["producer"] = "ocr-service";
    invalid.Add(wrongProducer);
    var credential = JsonNode.Parse(raw)!.AsObject();
    credential["authorization"] = marker;
    invalid.Add(credential);
    var scope = JsonNode.Parse(raw)!.AsObject();
    scope["scope"] = "ocr.admin";
    invalid.Add(scope);
    var artifactUrl = JsonNode.Parse(raw)!.AsObject();
    artifactUrl["payload"]!["input"]!["url"] = "https://invalid.example/" + marker;
    invalid.Add(artifactUrl);
    foreach (var node in invalid)
        Check(await securityService.ReceiveRequestAsync(new("invalid", node.ToJsonString()), "service", ProcessSynthetic)
            == ReceiptDisposition.Quarantined, "invalid metadata/extra credential/scope/URL rejected");
    Check(processCalls == 0, "invalid requests never invoke processing");
    Check(securityJournal.Read("processed:" + request.RequestId) is null, "invalid requests create no outcome");
    var quarantines = securityJournal.Records().ToArray();
    Check(quarantines.Length == invalid.Count && quarantines.All(r =>
        r.EnumerateObject().Select(p => p.Name).Order().SequenceEqual(new[] { "Digest", "Kind", "Reason" })),
        "quarantine stores only digest/kind/safe reason");
    Check(quarantines.All(r => !r.GetRawText().Contains(marker, StringComparison.Ordinal)), "canary absent from quarantine");
    // No token or verified sender is supplied: accepting this synthetic request exposes the trust gap.
    Check((await securityAcl.SubmitAsync(request)).Status == PublicationStatus.Accepted, "synthetic intent admitted");
    Check(await securityService.ReceiveRequestAsync(new("claimed-producer", raw), "service", ProcessSynthetic)
        == ReceiptDisposition.Recorded, "claimed producer alone accepted in isolated path; not authentication");
    Check(await securityService.ReceiveRequestAsync(new("duplicate", raw), "service", ProcessSynthetic)
        == ReceiptDisposition.Duplicate && processCalls == 1, "legitimate duplicate reuses outcome");
    var conflict = request with { CorrelationId = Guid.NewGuid().ToString() };
    Check(await securityService.ReceiveRequestAsync(new("conflict", contracts.Write(conflict)), "service", ProcessSynthetic)
        == ReceiptDisposition.Quarantined && processCalls == 1, "conflicting replay does not process");
    var claimedOutcome = await securityProcessor.ProcessAsync(request, default);
    var unknown = claimedOutcome with { RequestId = Guid.NewGuid().ToString() };
    Check(await securityAcl.ReceiveOutcomeAsync(new("unknown", contracts.Write(unknown)), "acl")
        == ReceiptDisposition.Quarantined, "unknown request rejected");
    Check(securityAclJournal.Read("terminal:" + unknown.RequestId) is null, "unknown request has no terminal receipt");
    Check(await securityAcl.ReceiveOutcomeAsync(new("forged", contracts.Write(claimedOutcome)), "acl")
        == ReceiptDisposition.Recorded, "schema-valid bound outcome accepted without authenticated origin; trust gap");
    Check(await securityAcl.ReceiveOutcomeAsync(new("duplicate", contracts.Write(claimedOutcome)), "acl")
        == ReceiptDisposition.Duplicate, "identical terminal replay remains valid");
    var changedOutcome = claimedOutcome with { EventId = Guid.NewGuid().ToString() };
    Check(await securityAcl.ReceiveOutcomeAsync(new("conflict", contracts.Write(changedOutcome)), "acl")
        == ReceiptDisposition.Quarantined, "conflicting terminal replay rejected");
    Console.WriteLine(JsonSerializer.Serialize(new { security_checks = checks - vectors.Count,
        authenticated_origin = false, scope_authorization = "not implemented; extra field rejected structurally",
        artifact_access = "not exercised; URL field rejected structurally", canonical_application = "not wired" }));
    return;
}
if (args.Length > 1 && args[1] == "valkey")
{
    try { await LiveValkey.RunAsync(contracts, request, args[2], args[3], args.Length > 4); }
    catch (Exception exception)
    {
        // Connection/provider errors may contain credentials; report only type.
        Console.Error.WriteLine("LIVE VALKEY FAILED: " + exception.GetType().Name);
        Environment.ExitCode = 1;
    }
    return;
}
if (args.Length > 1 && args[1] == "restart")
{
    var restartBroker = new DeterministicStreams();
    var restartedService = new EventExchange(contracts, restartBroker, new FileEventJournal("/tmp/f048-service"), true);
    var disposition = await restartedService.ReceiveRequestAsync(new("restart", contracts.Write(request)), "service",
        (_, _) => throw new InvalidOperationException("A restart duplicate must not invoke processing"));
    Check(disposition == ReceiptDisposition.Duplicate, "fresh-process duplicate replay");
    Console.WriteLine("{\"fresh_process_restart\":\"duplicate reused durable outcome without processing\"}");
    return;
}
Check(IntegrationPolicy.Select() == IntegrationBackend.Legacy, "legacy default");
try { IntegrationPolicy.Select("typo"); Check(false, "unknown route"); }
catch (ContractException e) { Check(e.Code == "UNKNOWN_BACKEND", "explicit invalid route"); }
try { IntegrationPolicy.Select("transport-test", false, request); Check(false, "isolation gate"); }
catch (ContractException e) { Check(e.Code == "ISOLATION_REQUIRED", "isolation gate"); }
var unsupported = request with { Profile = JsonSerializer.SerializeToElement(new { id = "real-engine", revision = 1, semantic_digest = new string('c', 64) }) };
Check(IntegrationPolicy.Select("transport-test", true, unsupported) == IntegrationBackend.Legacy, "unsupported stays legacy");
var broker = new DeterministicStreams();
var aclDirectory = "/tmp/f048-acl";
var serviceDirectory = "/tmp/f048-service";
var acl = new EventExchange(contracts, broker, new FileEventJournal(aclDirectory), true);
var service = new EventExchange(contracts, broker, new FileEventJournal(serviceDirectory), true);
var processor = new TransportTestProcessor(contracts, true);
var calls = 0;
async Task<OcrEvent> Process(OcrEvent e, CancellationToken ct) { calls++; return await processor.ProcessAsync(e, ct); }
Check((await acl.SubmitAsync(request)).Status == PublicationStatus.Accepted, "ACL publishes request");
Check((await acl.SubmitAsync(unsupported)).Status == PublicationStatus.Rejected, "unsupported not published");
var delivery = (await broker.ReadAsync(IntegrationStreams.Requests, "service", "worker-1", 1, default)).Single();
// Simulate worker death before receipt: the next consumer reclaims the pending entry.
var reclaimed = (await broker.ReadAsync(IntegrationStreams.Requests, "service", "worker-2", 1, default)).Single();
Check(reclaimed.Id == delivery.Id, "pending entry reclaim");
Check(await service.ReceiveRequestAsync(reclaimed, "service", Process) == ReceiptDisposition.Recorded, "service durable receipt and outcome");
Check(broker.Acknowledged.Contains((IntegrationStreams.Requests, "service", delivery.Id)), "request ack after receipt");
var result = (await broker.ReadAsync(IntegrationStreams.Outcomes, "acl", "receiver", 1, default)).Single();
Check(await acl.ReceiveOutcomeAsync(result, "acl") == ReceiptDisposition.Recorded, "ACL validates terminal receipt");
var outcome = contracts.Read(result.Body);
Check(outcome.Payload.GetProperty("processor_kind").GetString() == "synthetic", "synthetic not recognition");
Check(outcome.CausationId == request.EventId, "causation preserved");
// Fresh coordinator/journal instances model restart without process-local dedup state.
service = new EventExchange(contracts, broker, new FileEventJournal(serviceDirectory), true);
acl = new EventExchange(contracts, broker, new FileEventJournal(aclDirectory), true);
Check(await service.ReceiveRequestAsync(delivery, "service", Process) == ReceiptDisposition.Duplicate, "restart duplicate request");
Check(calls == 1, "duplicate does not process twice");
Check(await acl.ReceiveOutcomeAsync(result, "acl") == ReceiptDisposition.Duplicate, "restart duplicate terminal");
await service.ReplayOutcomesAsync();
await acl.ReplayRequestsAsync();
Check(calls == 1, "outbox replay never invokes processor");
var changed = request with { EventId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa" };
Check((await acl.SubmitAsync(changed)).SafeCode == "REQUEST_CONFLICT", "same request conflicting input");
Check(await service.ReceiveRequestAsync(new("conflict", contracts.Write(changed)), "service", Process) == ReceiptDisposition.Quarantined, "conflicting request quarantined");
var wrongCorrelation = outcome with { CorrelationId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa" };
Check(await acl.ReceiveOutcomeAsync(new("wrong-correlation", contracts.Write(wrongCorrelation)), "acl") == ReceiptDisposition.Quarantined, "wrong correlation quarantined");
foreach (var mutated in new[] {
    outcome with { CausationId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa" },
    outcome with { OptionsDigest = new string('d', 64) },
    outcome with { AttemptGeneration = 2 },
    outcome with { Target = JsonSerializer.SerializeToElement(new { document_id = "18", document_version = "row:18:index:root" }) },
    outcome with { EventId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa" } })
    Check(await acl.ReceiveOutcomeAsync(new("bad", contracts.Write(mutated)), "acl") == ReceiptDisposition.Quarantined, "binding/conflicting terminal quarantined");
Check(await service.ReceiveRequestAsync(new("poison", "{bad json"), "service", Process) == ReceiptDisposition.Quarantined, "poison quarantined");
var reusedEvent = request with { RequestId = "80000000-0000-4000-8000-000000000001" };
Check(await service.ReceiveRequestAsync(new("reused-event", contracts.Write(reusedEvent)), "service", Process) == ReceiptDisposition.Quarantined, "event ID cannot bind another request");
var duplicateKey = contracts.Write(request).Replace("\"event_version\":1", "\"event_version\":1,\"event_version\":1");
Check(await service.ReceiveRequestAsync(new("duplicate-key", duplicateKey), "service", Process) == ReceiptDisposition.Quarantined, "duplicate JSON keys rejected");
var failureRequest = request with { RequestId = "60000000-0000-4000-8000-000000000001", EventId = "70000000-0000-4000-8000-000000000001" };
Check((await acl.SubmitAsync(failureRequest)).Status == PublicationStatus.Accepted, "failure request published");
var fail = new TransportTestProcessor(contracts, true, fail: true);
Check(await service.ReceiveRequestAsync(new("failure", contracts.Write(failureRequest)), "service", fail.ProcessAsync) == ReceiptDisposition.Recorded, "typed synthetic failure");
var failing = await fail.ProcessAsync(failureRequest, default);
var savedFailure = new FileEventJournal(serviceDirectory).Read("processed:" + failureRequest.RequestId)!.Value.GetProperty("Body").GetString()!;
Check(await acl.ReceiveOutcomeAsync(new("saved-failure", savedFailure), "acl") == ReceiptDisposition.Recorded, "correlated failure receipt");
Check(await acl.ReceiveOutcomeAsync(new("failure-outcome", contracts.Write(failing)), "acl") == ReceiptDisposition.Quarantined, "conflicting regenerated outcome rejected");
// Verify publication ambiguity has bounded attempts, retaining durable original intent.
var unavailable = new DeterministicStreams { FailPublications = true };
var publication = await new EventPublisher(unavailable, contracts, attempts: 2).PublishAsync(IntegrationStreams.Requests, contracts.Write(request));
Check(publication.Status == PublicationStatus.Unknown && unavailable.PublicationCalls == 2, "bounded unknown publication");
var lostConfirm = new DeterministicStreams { TimeoutAfterAppend = true };
Check((await new EventPublisher(lostConfirm, contracts, attempts: 2).PublishAsync(IntegrationStreams.Requests, contracts.Write(request))).Status == PublicationStatus.Unknown,
    "lost publication confirmation stays unknown");
Check(lostConfirm.StoredCount == 2, "same immutable event redelivered after lost confirmation");
Check((await new EventPublisher(broker, contracts).PublishAsync(IntegrationStreams.Requests, "{}")).Status == PublicationStatus.Rejected, "invalid publication rejected");
var timeoutNode = JsonNode.Parse(request.Payload.GetRawText())!;
timeoutNode["deadline_seconds"] = 1;
var timeoutRequest = request with
{
    RequestId = "90000000-0000-4000-8000-000000000001", EventId = "90000000-0000-4000-8000-000000000002",
    Payload = JsonSerializer.SerializeToElement(timeoutNode)
};
Check((await acl.SubmitAsync(timeoutRequest)).Status == PublicationStatus.Accepted, "deadline request published");
async Task<OcrEvent> SlowProcessor(OcrEvent e, CancellationToken ct)
{
    await Task.Delay(Timeout.InfiniteTimeSpan, ct);
    throw new InvalidOperationException("unreachable");
}
Check(await service.ReceiveRequestAsync(new("deadline", contracts.Write(timeoutRequest)), "service", SlowProcessor) == ReceiptDisposition.Recorded,
    "synthetic processing deadline bounded");
var deadlineOutcome = new FileEventJournal(serviceDirectory).Read("processed:" + timeoutRequest.RequestId)!.Value.GetProperty("Body").GetString()!;
Check(contracts.Read(deadlineOutcome).Payload.GetProperty("category").GetString() == "deadline_exceeded", "typed deadline failure");
Check(await acl.ReceiveOutcomeAsync(new("deadline-outcome", deadlineOutcome), "acl") == ReceiptDisposition.Recorded, "correlated deadline receipt");
var canceledRequest = request with
{
    RequestId = "91000000-0000-4000-8000-000000000001", EventId = "91000000-0000-4000-8000-000000000002"
};
Check((await acl.SubmitAsync(canceledRequest)).Status == PublicationStatus.Accepted, "cancel test intent published");
using (var cancellation = new CancellationTokenSource())
{
    cancellation.Cancel();
    var acknowledgments = broker.AcknowledgmentCalls;
    try
    {
        await service.ReceiveRequestAsync(new("canceled", contracts.Write(canceledRequest)), "service", processor.ProcessAsync, cancellation.Token);
        Check(false, "caller cancellation must propagate");
    }
    catch (OperationCanceledException)
    {
        Check(broker.AcknowledgmentCalls == acknowledgments, "cancellation leaves request unacknowledged");
        Check(new FileEventJournal(serviceDirectory).Read("processed:" + canceledRequest.RequestId) is null,
            "cancellation does not invent a terminal result");
    }
}
// Durable receipt failure must leave delivery unacknowledged.
var ackBefore = broker.AcknowledgmentCalls;
using (new FileEventJournal(aclDirectory).Acquire("receipt:" + request.RequestId))
{
    try { await acl.ReceiveOutcomeAsync(result, "acl"); Check(false, "receipt lock failure"); }
    catch (IOException) { Check(broker.AcknowledgmentCalls == ackBefore, "no ack without durable receipt"); }
}
var quarantine = new FileEventJournal(aclDirectory).Records().Where(r => r.GetProperty("Kind").GetString() == "quarantine").ToArray();
Check(quarantine.Length > 0 && quarantine.All(r => !r.TryGetProperty("Body", out _)), "quarantine excludes raw payload");
Check(!Directory.Exists("/workspace/paperless-ngx/src") && !Directory.Exists("/workspace/paperless-ngx/media"),
    "monolith source/media absent from namespace");
Console.WriteLine(JsonSerializer.Serialize(new { checks, vectors = vectors.Count, processor_calls = calls,
    service = "OcrService.Application.TransportTestProcessor", broker = "deterministic consumer-group double; NOT Valkey runtime",
    canonical_writer_wired = false, roundtrips = roundtrips.Count }));

sealed class DeterministicStreams : IEventStreams
{
    private readonly Dictionary<string, List<StreamDelivery>> entries = [];
    private readonly Dictionary<(string, string), HashSet<string>> pending = [];
    private readonly Dictionary<(string, string), int> cursors = [];
    public HashSet<(string, string, string)> Acknowledged { get; } = [];
    public bool FailPublications { get; init; }
    public bool TimeoutAfterAppend { get; init; }
    public int StoredCount => entries.Values.Sum(list => list.Count);
    public int PublicationCalls { get; private set; }
    public int AcknowledgmentCalls { get; private set; }
    public Task<string> AddAsync(string stream, string body, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested(); PublicationCalls++;
        if (FailPublications) throw new TimeoutException();
        if (!entries.TryGetValue(stream, out var list)) entries[stream] = list = [];
        var id = (list.Count + 1).ToString(); list.Add(new(id, body));
        if (TimeoutAfterAppend) throw new TimeoutException();
        return Task.FromResult(id);
    }
    public Task<IReadOnlyList<StreamDelivery>> ReadAsync(string stream, string group, string consumer, long idle, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        var key = (stream, group);
        if (!pending.TryGetValue(key, out var ids)) pending[key] = ids = [];
        if (!entries.TryGetValue(stream, out var list)) return Task.FromResult<IReadOnlyList<StreamDelivery>>([]);
        if (ids.Count > 0) return Task.FromResult<IReadOnlyList<StreamDelivery>>(list.Where(e => ids.Contains(e.Id)).ToArray());
        var position = cursors.GetValueOrDefault(key);
        var next = list.Skip(position).ToArray(); cursors[key] = list.Count;
        foreach (var e in next) ids.Add(e.Id);
        return Task.FromResult<IReadOnlyList<StreamDelivery>>(next);
    }
    public Task AckAsync(string stream, string group, string id, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        AcknowledgmentCalls++;
        Acknowledged.Add((stream, group, id));
        if (pending.TryGetValue((stream, group), out var ids)) ids.Remove(id);
        return Task.CompletedTask;
    }
}
