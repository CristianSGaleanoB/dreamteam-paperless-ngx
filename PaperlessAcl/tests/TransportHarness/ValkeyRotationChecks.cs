using System.Security.Cryptography;
using System.Text;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.EventIntegration;
using StackExchange.Redis;

internal static class ValkeyRotationChecks
{
    private static string Secret(string name) => Environment.GetEnvironmentVariable(name)
        ?? throw new InvalidOperationException("Missing disposable credential");

    private static async Task<bool> CredentialRejected(string endpoint, string password)
    {
        var parts = endpoint.Split(':');
        using var socket = new System.Net.Sockets.TcpClient();
        await socket.ConnectAsync(parts[0], int.Parse(parts[1], System.Globalization.CultureInfo.InvariantCulture));
        using var tls = await ValkeyTlsChecks.OpenAsync(socket.GetStream());
        var command = $"*3\r\n$4\r\nAUTH\r\n$10\r\nocr-worker\r\n${Encoding.UTF8.GetByteCount(password)}\r\n{password}\r\n";
        await tls.WriteAsync(Encoding.UTF8.GetBytes(command));
        using var reader = new StreamReader(tls);
        var response = await reader.ReadLineAsync().WaitAsync(TimeSpan.FromSeconds(3));
        return response?.StartsWith("-WRONGPASS", StringComparison.Ordinal) == true;
    }

    private static async Task<HashSet<string>> WorkerIds(IDatabase administrator, string? name = null)
    {
        var list = (await administrator.ExecuteAsync("CLIENT", "LIST")).ToString();
        return list.Split('\n', StringSplitOptions.RemoveEmptyEntries)
            .Select(line => line.Split(' ', StringSplitOptions.RemoveEmptyEntries)
                .Select(field => field.Split('=', 2)).Where(p => p.Length == 2).ToDictionary(p => p[0], p => p[1]))
            .Where(fields => fields.GetValueOrDefault("user") == "ocr-worker" &&
                (name is null || fields.GetValueOrDefault("name") == name))
            .Select(fields => fields["id"]).ToHashSet(StringComparer.Ordinal);
    }

    public static async Task RunAsync(EventContracts contracts, string endpoint, string root,
        ConfigurationOptions originalOptions, IConnectionMultiplexer originalWorker,
        IDatabase administrator, IDatabase aclDb, EventExchange acl, Action<bool, string> check)
    {
        var oldPassword = Secret("SD6_VALKEY_WORKER_PASSWORD");
        var newPassword = Secret("SD6_VALKEY_WORKER_NEXT_PASSWORD");
        check(oldPassword != newPassword, "rotation uses distinct temporary credentials");
        var workerDb = originalWorker.GetDatabase();
        var oldIds = await WorkerIds(administrator, originalOptions.ClientName);
        check(oldIds.Count > 0, "administrator identifies original worker sessions");
        var originalStreams = new ValkeyEventStreams(workerDb);
        await Task.Delay(100);
        var pending = (await originalStreams.ReadAsync(IntegrationStreams.Requests, "service", "rotation-old", 1, default)).Single();
        check((await administrator.StreamPendingAsync(IntegrationStreams.Requests, "service")).PendingMessageCount == 1,
            "one pending delivery held before rotation");

        // Administrative connection only; changing passwords does not reset grants.
        var digest = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(newPassword)));
        await administrator.ExecuteAsync("ACL", "SETUSER", "ocr-worker", "resetpass", "#" + digest);
        check(await workerDb.PingAsync() >= TimeSpan.Zero, "existing authenticated session works after password replacement");
        check(oldIds.Overlaps(await WorkerIds(administrator, originalOptions.ClientName)),
            "password replacement did not replace original session identity");
        check(await CredentialRejected(endpoint, oldPassword), "fresh TLS AUTH with removed credential rejected");

        var rotatedOptions = originalOptions.Clone();
        rotatedOptions.Password = newPassword;
        rotatedOptions.ClientName = "ocr-worker-rotated";
        using var rotated = await ConnectionMultiplexer.ConnectAsync(rotatedOptions);
        var rotatedDb = rotated.GetDatabase();
        check(await rotatedDb.PingAsync() >= TimeSpan.Zero, "fresh TLS connection with rotated credential succeeds");
        await ValkeyTrustChecks.RunAsync(aclDb, rotatedDb, check);
        check(await aclDb.PingAsync() >= TimeSpan.Zero, "unaffected ACL role remains connected during rotation");

        var beforeKill = await WorkerIds(administrator);
        var rotatedIds = await WorkerIds(administrator, rotatedOptions.ClientName);
        check(rotatedIds.Count > 0 && !oldIds.Overlaps(rotatedIds), "rotated credential establishes separate sessions");
        var killed = (long)await administrator.ExecuteAsync("CLIENT", "KILL", "USER", "ocr-worker");
        check(killed > 0, "administrator explicitly terminates worker sessions");
        for (var attempt = 0; attempt < 50 && beforeKill.Overlaps(await WorkerIds(administrator)); attempt++)
            await Task.Delay(100);
        check(!beforeKill.Overlaps(await WorkerIds(administrator)), "all pre-revocation worker session IDs removed");
        check(await CredentialRejected(endpoint, oldPassword), "old credential still rejected after session termination");
        var originalUsable = true;
        try { await workerDb.PingAsync().WaitAsync(TimeSpan.FromSeconds(8)); }
        catch (Exception ex) when (ex is RedisConnectionException or RedisTimeoutException or TimeoutException)
        { originalUsable = false; }
        check(!originalUsable, "old-credential multiplexer cannot resume authorized work after kill");
        for (var attempt = 0; attempt < 50 && !rotated.IsConnected; attempt++) await Task.Delay(100);
        check(await rotatedDb.PingAsync().WaitAsync(TimeSpan.FromSeconds(8)) >= TimeSpan.Zero,
            "rotated-credential multiplexer reconnects successfully over TLS");
        var reconnected = await WorkerIds(administrator, rotatedOptions.ClientName);
        check(reconnected.Count > 0 && !beforeKill.Overlaps(reconnected), "reconnected sessions have new IDs");
        check(await aclDb.PingAsync() >= TimeSpan.Zero, "unaffected ACL role remains usable after worker revocation");
        check((await administrator.StreamPendingAsync(IntegrationStreams.Requests, "service")).PendingMessageCount == 1,
            "session termination neither ACKs nor loses pending delivery");
        var newStreams = new ValkeyEventStreams(rotatedDb);
        var reclaimed = (await newStreams.ReadAsync(IntegrationStreams.Requests, "service", "rotation-new", 1, default)).Single();
        check(reclaimed.Id == pending.Id, "reconnected worker reclaims the identical pending stream entry");
        var service = new EventExchange(contracts, newStreams, new FileEventJournal(Path.Combine(root, "service")), true);
        check(await service.ReceiveRequestAsync(reclaimed, "service", (_, _) =>
            throw new InvalidOperationException("Duplicate must not execute processor")) == ReceiptDisposition.Duplicate,
            "rotation recovery reuses durable outcome without duplicate processing");
        var outcomes = await new ValkeyEventStreams(aclDb).ReadAsync(IntegrationStreams.Outcomes, "acl", "rotation-receiver", 60000, default);
        check(outcomes.Count > 0, "unaffected ACL role consumes replayed outcome");
        foreach (var outcome in outcomes)
            check(await acl.ReceiveOutcomeAsync(outcome, "acl") == ReceiptDisposition.Duplicate,
                "replayed outcome creates no new terminal receipt");
        check((await administrator.StreamPendingAsync(IntegrationStreams.Requests, "service")).PendingMessageCount == 0,
            "rotation recovery durably handles and ACKs pending request");
        check((await administrator.StreamPendingAsync(IntegrationStreams.Outcomes, "acl")).PendingMessageCount == 0,
            "unaffected ACL role ACKs duplicate outcome");
        var conflict = contracts.Read(reclaimed.Body) with { CorrelationId = Guid.NewGuid().ToString() };
        await new ValkeyEventStreams(aclDb).AddAsync(IntegrationStreams.Requests, contracts.Write(conflict), default);
        var conflicting = (await newStreams.ReadAsync(IntegrationStreams.Requests, "service", "rotation-conflict", 60000, default)).Single();
        check(await service.ReceiveRequestAsync(conflicting, "service", (_, _) =>
            throw new InvalidOperationException("Conflict must not execute processor")) == ReceiptDisposition.Quarantined,
            "rotated and reconnected worker quarantines conflicting replay without processing");
        check((await administrator.StreamPendingAsync(IntegrationStreams.Requests, "service")).PendingMessageCount == 0,
            "rotated worker ACKs quarantined conflict");
        await ValkeyTrustChecks.RunAsync(aclDb, rotatedDb, check);
        // Preserve the original fresh-process restart/reclaim scenario.
        await acl.ReplayRequestsAsync();
        check((await newStreams.ReadAsync(IntegrationStreams.Requests, "service", "rotated-before-restart", 60000, default)).Count == 1,
            "rotated worker leaves one original-identity delivery pending across broker restart");
    }

    public static async Task RecoveryAsync(string endpoint, IConnectionMultiplexer worker, Action<bool, string> check)
    {
        check(Secret("SD6_VALKEY_WORKER_PASSWORD") == Secret("SD6_VALKEY_WORKER_NEXT_PASSWORD"),
            "fresh process uses rotated credential after broker restart");
        check(await CredentialRejected(endpoint, Secret("SD6_VALKEY_WORKER_PREVIOUS_PASSWORD")),
            "old credential remains rejected after persisted ACL restart");
        check(await worker.GetDatabase().PingAsync() >= TimeSpan.Zero,
            "rotated credential remains usable after persisted ACL restart");
    }
}
