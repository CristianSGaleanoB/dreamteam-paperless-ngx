using OcrService.Application;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.EventIntegration;
using StackExchange.Redis;

// Test-only entry point. Endpoint must belong to the disposable loopback container.
internal static class LiveValkey
{
    public static async Task RunAsync(EventContracts contracts, OcrEvent request,
        string endpoint, string root, bool recovery)
    {
        if (!endpoint.StartsWith("127.0.0.1:", StringComparison.Ordinal))
            throw new InvalidOperationException("Disposable loopback endpoint required");
        ConfigurationOptions Options(string user, string variable) => new()
        {
            EndPoints = { endpoint }, User = user,
            Password = Environment.GetEnvironmentVariable(variable) ?? throw new InvalidOperationException("Missing test credential"),
            AbortOnConnectFail = true, ConnectRetry = 0, ConnectTimeout = 3000, AsyncTimeout = 5000,
            Ssl = true, SslHost = ValkeyTlsChecks.ServerName,
            SslClientAuthenticationOptions = host => ValkeyTlsChecks.ClientOptions(host),
            ClientName = user + "-initial",
            // Test probes must reach the server ACL, including forbidden admin commands.
            AllowAdmin = true
        };
        using var observer = await ConnectionMultiplexer.ConnectAsync(Options("observer", "SD6_VALKEY_OBSERVER_PASSWORD"));
        using var aclConnection = await ConnectionMultiplexer.ConnectAsync(Options("ocr-acl", "SD6_VALKEY_ACL_PASSWORD"));
        using var workerConnection = await ConnectionMultiplexer.ConnectAsync(Options("ocr-worker", "SD6_VALKEY_WORKER_PASSWORD"));
        var db = observer.GetDatabase();
        var aclDb = aclConnection.GetDatabase();
        var workerDb = workerConnection.GetDatabase();
        var aclStreams = new ValkeyEventStreams(aclDb);
        var workerStreams = new ValkeyEventStreams(workerDb);
        var acl = new EventExchange(contracts, aclStreams, new FileEventJournal(Path.Combine(root, "acl")), true);
        var service = new EventExchange(contracts, workerStreams, new FileEventJournal(Path.Combine(root, "service")), true);
        var processor = new TransportTestProcessor(contracts, true);
        var checks = 0;
        void Check(bool value, string label)
        {
            if (!value) { Console.Error.WriteLine("FAILED: " + label); throw new InvalidOperationException(); }
            checks++;
        }
        Check(aclConnection != workerConnection, "separate authenticated role connections");
        await ValkeyTlsChecks.RunAsync(endpoint, Options("observer", "SD6_VALKEY_OBSERVER_PASSWORD"), db, Check);
        await ValkeyTrustChecks.AuthenticationAsync(endpoint, Check);
        await ValkeyTrustChecks.RunAsync(aclDb, workerDb, Check);
        async Task DrainOutcomes()
        {
            var entries = await aclStreams.ReadAsync(IntegrationStreams.Outcomes, "acl", "receiver", 60000, default);
            Check(entries.Count > 0, "outcomes delivered");
            foreach (var entry in entries)
                Check(await acl.ReceiveOutcomeAsync(entry, "acl") is ReceiptDisposition.Recorded or ReceiptDisposition.Duplicate,
                    "outcome validated and persisted");
            Check((await db.StreamPendingAsync(IntegrationStreams.Outcomes, "acl")).PendingMessageCount == 0, "outcome ACK");
        }
        if (recovery)
        {
            // Separate invocation after restarting only the disposable broker.
            Check(await db.StreamLengthAsync(IntegrationStreams.Requests) > 0, "AOF stream survived restart");
            Check((await db.StreamPendingAsync(IntegrationStreams.Requests, "service")).PendingMessageCount == 1,
                "pending group state survived broker restart");
            await Task.Delay(100);
            await acl.ReplayRequestsAsync();
            var entries = await workerStreams.ReadAsync(IntegrationStreams.Requests, "service", "restarted", 1, default);
            Check(entries.Count > 0, "replayed request delivered after restart");
            foreach (var entry in entries)
                Check(await service.ReceiveRequestAsync(entry, "service", (_, _) =>
                    throw new InvalidOperationException("Durable duplicate must not process")) == ReceiptDisposition.Duplicate,
                    "fresh process reuses durable outcome");
            // ReadAsync returns the reclaimed page first; then drain new replay entries.
            foreach (var entry in await workerStreams.ReadAsync(IntegrationStreams.Requests, "service", "restarted", 60000, default))
                Check(await service.ReceiveRequestAsync(entry, "service", (_, _) =>
                    throw new InvalidOperationException("Replay processing forbidden")) == ReceiptDisposition.Duplicate,
                    "replayed duplicate ACKed");
            await DrainOutcomes();
            Check((await db.StreamPendingAsync(IntegrationStreams.Requests, "service")).PendingMessageCount == 0,
                "recovered requests ACKed");
        }
        else
        {
            Check(await db.StreamLengthAsync(IntegrationStreams.Requests) == 0, "fresh disposable broker");
            Check((await acl.SubmitAsync(request)).Status == PublicationStatus.Accepted, "request append");
            var abandoned = (await workerStreams.ReadAsync(IntegrationStreams.Requests, "service", "dead-worker", 60000, default)).Single();
            Check((await db.StreamPendingAsync(IntegrationStreams.Requests, "service")).PendingMessageCount == 1, "consumer group pending");
            Check((await workerStreams.ReadAsync(IntegrationStreams.Requests, "service", "early-worker", 60000, default)).Count == 0,
                "no premature reclaim");
            await Task.Delay(100);
            var reclaimed = (await workerStreams.ReadAsync(IntegrationStreams.Requests, "service", "replacement", 1, default)).Single();
            Check(reclaimed.Id == abandoned.Id, "XAUTOCLAIM abandoned delivery");
            // Processor failure must leave the request pending and recoverable.
            try
            {
                await service.ReceiveRequestAsync(reclaimed, "service", (_, _) => throw new IOException("synthetic crash"));
                throw new InvalidOperationException("Expected processor failure");
            }
            catch (IOException) { }
            Check((await db.StreamPendingAsync(IntegrationStreams.Requests, "service")).PendingMessageCount == 1, "failure leaves pending");
            Check(await service.ReceiveRequestAsync(reclaimed, "service", processor.ProcessAsync) == ReceiptDisposition.Recorded,
                "recovery processes and records");
            Check((await db.StreamPendingAsync(IntegrationStreams.Requests, "service")).PendingMessageCount == 0, "request ACK");
            await DrainOutcomes();
            var conflict = request with { CorrelationId = Guid.NewGuid().ToString() };
            Check((await acl.SubmitAsync(conflict)).SafeCode == "REQUEST_CONFLICT", "local conflicting request rejected");
            await aclStreams.AddAsync(IntegrationStreams.Requests, contracts.Write(conflict), default);
            var conflicting = (await workerStreams.ReadAsync(IntegrationStreams.Requests, "service", "conflict", 60000, default)).Single();
            Check(await service.ReceiveRequestAsync(conflicting, "service", (_, _) =>
                throw new InvalidOperationException("Conflicting replay must not process")) == ReceiptDisposition.Quarantined,
                "authorized publisher conflicting replay quarantined");
            // Leave a delivery owned by a dead worker across broker/process restart.
            await acl.ReplayRequestsAsync();
            Check((await workerStreams.ReadAsync(IntegrationStreams.Requests, "service", "dies-before-restart", 60000, default)).Count == 1,
                "pending delivery prepared for restart");
            await acl.ReplayRequestsAsync();
            var duplicate = (await workerStreams.ReadAsync(IntegrationStreams.Requests, "service", "duplicate-worker", 60000, default)).Single();
            Check(await service.ReceiveRequestAsync(duplicate, "service", (_, _) =>
                throw new InvalidOperationException("Duplicate processing forbidden")) == ReceiptDisposition.Duplicate, "duplicate reuse");
            await DrainOutcomes();
        }
        if (recovery)
            await ValkeyRotationChecks.RecoveryAsync(endpoint, workerConnection, Check);
        else
            await ValkeyRotationChecks.RunAsync(contracts, endpoint, root,
                Options("ocr-worker", "SD6_VALKEY_WORKER_PASSWORD"), workerConnection, db, aclDb, acl, Check);
        Console.WriteLine($"LIVE VALKEY: {checks} checks passed; recovery={recovery}");
    }
}
