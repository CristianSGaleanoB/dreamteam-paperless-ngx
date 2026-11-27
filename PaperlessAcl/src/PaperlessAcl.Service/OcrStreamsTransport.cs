using System.Net.Security;
using System.Security.Authentication;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text.Json;
using Microsoft.Extensions.Options;
using OcrService.Infrastructure.Trust;
using PaperlessAcl.Ocr.Infrastructure.Events;
using StackExchange.Redis;

namespace PaperlessAcl.Service;

/// <summary>Active signed request/outcome Streams transport with consumer-group reclaim and explicit receipt confirmation.</summary>
public sealed class OcrStreamsTransport : IOcrEventTransport, IAsyncDisposable
{
    /// <summary>Validated exact stream/group identities and finite transport limits.</summary>
    private readonly OcrConnectorOptions options;
    /// <summary>ACL request signer; use is serialized around its cryptographic object.</summary>
    private readonly EventSigner signer;
    /// <summary>Pinned service-origin verifier; use is serialized around its public keys.</summary>
    private readonly EventVerifier verifier;
    /// <summary>Owned broker custom-root trust anchor.</summary>
    private readonly X509Certificate2 authority;
    /// <summary>Private role-authenticated TLS connection settings.</summary>
    private readonly ConfigurationOptions configuration;
    /// <summary>Synchronizes lazy broker connection-task creation.</summary>
    private readonly object connectionGate = new();
    /// <summary>Shared connection task, recreated after failed or canceled establishment.</summary>
    private Task<ConnectionMultiplexer>? connection;
    /// <summary>Bounded pending-entry reclaim hint; it grants no receipt or application authority.</summary>
    private RedisValue cursor = "0-0";
    /// <summary>Configured terminal-outcome stream.</summary>
    public string OutcomeStream => options.OutcomeStream;
    /// <summary>Configured consumer group whose deliveries remain pending until receipt confirmation.</summary>
    public string OutcomeGroup => options.OutcomeGroup;

    /// <summary>Loads request signing, service verification and TLS material without opening the lazy broker connection.</summary>
    /// <param name="settings">Active connector broker, exact stream/group and detached event-trust configuration.</param>
    public OcrStreamsTransport(IOptions<OcrConnectorOptions> settings)
    {
        options = settings.Value;
        signer = new(options.SigningKeyFile, options.KeyId, TrustParties.Acl, options.Environment);
        verifier = new(TrustKeyRegistry.Load(options.RegistryFile, options.RegistryDigest), options.Environment, TrustParties.Acl);
        authority = X509CertificateLoader.LoadCertificateFromFile(options.CertificateAuthorityFile);
        var config = new ConfigurationOptions
        {
            User = options.BrokerUser, Password = File.ReadAllText(options.BrokerPasswordFile).Trim(),
            Ssl = true, SslHost = options.BrokerHost, AbortOnConnectFail = true, ConnectRetry = 0,
            ConnectTimeout = options.OperationTimeoutMilliseconds, AsyncTimeout = options.OperationTimeoutMilliseconds,
            BacklogPolicy = BacklogPolicy.FailFast,
            SslClientAuthenticationOptions = host =>
            {
                var policy = new X509ChainPolicy { TrustMode = X509ChainTrustMode.CustomRootTrust,
                    RevocationMode = X509RevocationMode.NoCheck, VerificationFlags = X509VerificationFlags.NoFlag };
                policy.CustomTrustStore.Add(authority);
                policy.ApplicationPolicy.Add(new Oid("1.3.6.1.5.5.7.3.1"));
                return new SslClientAuthenticationOptions { TargetHost = host, CertificateChainPolicy = policy,
                    EnabledSslProtocols = SslProtocols.Tls12 | SslProtocols.Tls13 };
            }
        };
        config.EndPoints.Add(options.BrokerHost, options.BrokerPort);
        configuration = config;
    }

    /// <summary>Shares one connection-establishment task and replaces failed or canceled tasks on later calls.</summary>
    /// <returns>A task yielding the shared broker connection-establishment result.</returns>
    private Task<ConnectionMultiplexer> Connect()
    {
        lock (connectionGate)
        {
            if (connection is null || connection.IsFaulted || connection.IsCanceled)
                connection = ConnectionMultiplexer.ConnectAsync(configuration);
            return connection;
        }
    }

    /// <summary>Bounds connection and command execution and maps broker failures to unconfirmed transport knowledge.</summary>
    /// <param name="action">Broker operation executed against the existing database with the bounded cancellation scope.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <typeparam name="T">Result type returned by the owned boundary.</typeparam>
    /// <returns>A task yielding the value returned by the operation executed inside this owned boundary.</returns>
    private async Task<T> Invoke<T>(Func<IDatabase, CancellationToken, Task<T>> action, CancellationToken ct)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(options.OperationTimeoutMilliseconds);
        try { return await action((await Connect().WaitAsync(timeout.Token)).GetDatabase(), timeout.Token); }
        catch (RedisException) { throw new IOException("G5_TRANSPORT_UNCONFIRMED"); }
    }

    /// <summary>Signs and appends the unchanged request envelope with its first-admission expiry.</summary>
    /// <param name="body">Serialized event envelope to validate or retain.</param>
    /// <param name="admissionExpiresAt">Required first-admission expiry for requests; absent for terminal outcomes.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    public async Task PublishAsync(string body, DateTimeOffset admissionExpiresAt, CancellationToken ct)
    {
        using var parsed = JsonDocument.Parse(body);
        var e = parsed.RootElement;
        string trust;
        lock (signer)
            trust = signer.Sign(body, e.GetProperty("event_type").GetString()!, e.GetProperty("event_id").GetString()!,
                e.GetProperty("request_id").GetString()!, e.GetProperty("producer").GetString()!, TrustParties.Service,
                DateTimeOffset.UtcNow, admissionExpiresAt);
        await Invoke(async (db, token) => await db.StreamAddAsync(options.RequestStream,
            [new("envelope", body), new("trust", trust)]).WaitAsync(token), ct);
    }

    /// <summary>Reclaims one idle outcome before reading a new group entry and requires exactly envelope plus trust fields.</summary>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding pending or new broker outcomes that remain unacknowledged.</returns>
    public Task<IReadOnlyList<OcrDelivery>> ReceiveAsync(CancellationToken ct) => Invoke<IReadOnlyList<OcrDelivery>>(async (db, token) =>
    {
        try { await db.StreamCreateConsumerGroupAsync(OutcomeStream, OutcomeGroup, "0-0", true).WaitAsync(token); }
        catch (RedisServerException error) when (error.Message.StartsWith("BUSYGROUP", StringComparison.Ordinal)) { }
        var reclaimed = await db.StreamAutoClaimAsync(OutcomeStream, OutcomeGroup, options.Consumer,
            options.ReclaimMilliseconds, cursor, 1).WaitAsync(token);
        cursor = reclaimed.NextStartId;
        var entries = reclaimed.ClaimedEntries.Length > 0 ? reclaimed.ClaimedEntries :
            await db.StreamReadGroupAsync(OutcomeStream, OutcomeGroup, options.Consumer, ">", 1).WaitAsync(token);
        var deliveries = new List<OcrDelivery>();
        foreach (var entry in entries)
        {
            var pending = await db.StreamPendingMessagesAsync(OutcomeStream, OutcomeGroup, 1, RedisValue.Null,
                entry.Id, entry.Id).WaitAsync(token);
            var envelopes = entry.Values.Where(v => v.Name == "envelope").ToArray();
            var signatures = entry.Values.Where(v => v.Name == "trust").ToArray();
            var valid = envelopes.Length == 1 && signatures.Length == 1 && entry.Values.Length == 2;
            deliveries.Add(new(entry.Id.ToString(), valid ? envelopes[0].Value.ToString() : "",
                pending.Length == 1 ? pending[0].DeliveryCount : 0, valid ? signatures[0].Value.ToString() : null));
        }
        return deliveries;
    }, ct);

    /// <summary>Checks detached origin for the OCR service and returns only a safe rejection code.</summary>
    /// <param name="delivery">Observed stream delivery to consume or quarantine.</param>
    /// <returns>Null when the detached service-origin signature verifies; otherwise a safe trust rejection code.</returns>
    public string? Verify(OcrDelivery delivery)
    {
        try { lock (verifier) verifier.Verify(delivery.Body, delivery.Trust, DateTimeOffset.UtcNow, TrustParties.Service); return null; }
        catch (TrustException error) { return error.Code; }
    }

    /// <summary>Acknowledges the exact outcome entry after the connector verifies Django's committed-receipt assertion.</summary>
    /// <param name="id">Exact broker entry identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    public async Task AcknowledgeAsync(string id, CancellationToken ct) =>
        await Invoke(async (db, token) => await db.StreamAcknowledgeAsync(OutcomeStream, OutcomeGroup, id).WaitAsync(token), ct);

    /// <summary>Disposes any owned broker connection and the custom root certificate.</summary>
    public async ValueTask DisposeAsync()
    {
        Task<ConnectionMultiplexer>? pending;
        lock (connectionGate) pending = connection;
        try
        {
            if (pending is not null)
            {
                try { await (await pending).DisposeAsync(); }
                catch (RedisException) { }
            }
        }
        finally { authority.Dispose(); }
    }
}
