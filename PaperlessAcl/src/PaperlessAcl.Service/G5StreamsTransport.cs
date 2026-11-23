using System.Net.Security;
using System.Security.Authentication;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text.Json;
using Microsoft.Extensions.Options;
using OcrService.Infrastructure.Trust;
using PaperlessAcl.Ocr.Infrastructure.G5;
using StackExchange.Redis;

namespace PaperlessAcl.Service;

public sealed class G5StreamsTransport : IG5ConnectorTransport, IAsyncDisposable
{
    private readonly G5RuntimeOptions options;
    private readonly EventSigner signer;
    private readonly EventVerifier verifier;
    private readonly X509Certificate2 authority;
    private readonly ConfigurationOptions configuration;
    private readonly object connectionGate = new();
    private Task<ConnectionMultiplexer>? connection;
    private RedisValue cursor = "0-0";
    public string OutcomeStream => options.OutcomeStream;
    public string OutcomeGroup => options.OutcomeGroup;

    public G5StreamsTransport(IOptions<G5RuntimeOptions> settings)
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

    private Task<ConnectionMultiplexer> Connect()
    {
        lock (connectionGate)
        {
            if (connection is null || connection.IsFaulted || connection.IsCanceled)
                connection = ConnectionMultiplexer.ConnectAsync(configuration);
            return connection;
        }
    }

    private async Task<T> Invoke<T>(Func<IDatabase, CancellationToken, Task<T>> action, CancellationToken ct)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(options.OperationTimeoutMilliseconds);
        try { return await action((await Connect().WaitAsync(timeout.Token)).GetDatabase(), timeout.Token); }
        catch (RedisException) { throw new IOException("G5_TRANSPORT_UNCONFIRMED"); }
    }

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

    public Task<IReadOnlyList<G5Delivery>> ReceiveAsync(CancellationToken ct) => Invoke<IReadOnlyList<G5Delivery>>(async (db, token) =>
    {
        try { await db.StreamCreateConsumerGroupAsync(OutcomeStream, OutcomeGroup, "0-0", true).WaitAsync(token); }
        catch (RedisServerException error) when (error.Message.StartsWith("BUSYGROUP", StringComparison.Ordinal)) { }
        var reclaimed = await db.StreamAutoClaimAsync(OutcomeStream, OutcomeGroup, options.Consumer,
            options.ReclaimMilliseconds, cursor, 1).WaitAsync(token);
        cursor = reclaimed.NextStartId;
        var entries = reclaimed.ClaimedEntries.Length > 0 ? reclaimed.ClaimedEntries :
            await db.StreamReadGroupAsync(OutcomeStream, OutcomeGroup, options.Consumer, ">", 1).WaitAsync(token);
        var deliveries = new List<G5Delivery>();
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

    public string? Verify(G5Delivery delivery)
    {
        try { lock (verifier) verifier.Verify(delivery.Body, delivery.Trust, DateTimeOffset.UtcNow, TrustParties.Service); return null; }
        catch (TrustException error) { return error.Code; }
    }

    public async Task AcknowledgeAsync(string id, CancellationToken ct) =>
        await Invoke(async (db, token) => await db.StreamAcknowledgeAsync(OutcomeStream, OutcomeGroup, id).WaitAsync(token), ct);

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
