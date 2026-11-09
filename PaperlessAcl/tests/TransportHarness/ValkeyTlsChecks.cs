using System.Net.Security;
using System.Security.Authentication;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using StackExchange.Redis;

internal static class ValkeyTlsChecks
{
    public const string ServerName = "valkey.poc.invalid";

    public static SslClientAuthenticationOptions ClientOptions(string host, X509Certificate2? root = null)
    {
        root ??= X509CertificateLoader.LoadCertificateFromFile(
            Environment.GetEnvironmentVariable("SD6_VALKEY_CA_FILE") ?? throw new InvalidOperationException("Missing test CA"));
        var policy = new X509ChainPolicy
        {
            TrustMode = X509ChainTrustMode.CustomRootTrust,
            // Ephemeral test PKI has no CRL/OCSP. Chain, name, EKU and dates remain checked.
            RevocationMode = X509RevocationMode.NoCheck,
            VerificationFlags = X509VerificationFlags.NoFlag
        };
        policy.CustomTrustStore.Add(root);
        policy.ApplicationPolicy.Add(new Oid("1.3.6.1.5.5.7.3.1"));
        return new SslClientAuthenticationOptions
        {
            TargetHost = host, CertificateChainPolicy = policy,
            EnabledSslProtocols = SslProtocols.Tls12 | SslProtocols.Tls13
        };
    }

    public static async Task<SslStream> OpenAsync(Stream transport)
    {
        var tls = new SslStream(transport, leaveInnerStreamOpen: true);
        try { await tls.AuthenticateAsClientAsync(ClientOptions(ServerName)).WaitAsync(TimeSpan.FromSeconds(5)); return tls; }
        catch { await tls.DisposeAsync(); throw; }
    }

    public static async Task RunAsync(string endpoint, ConfigurationOptions valid, IDatabase observer, Action<bool, string> check)
    {
        check(valid.Ssl == true && valid.SslClientAuthenticationOptions is not null, "TLS required by role connection options");
        var port = (RedisResult[])(await observer.ExecuteAsync("CONFIG", "GET", "port"))!;
        check(port[1].ToString() == "0", "broker plaintext listener disabled");
        async Task Rejected(ConfigurationOptions options, string label)
        {
            try
            {
                using var unexpected = await ConnectionMultiplexer.ConnectAsync(options);
                check(false, label);
            }
            catch (RedisConnectionException) { check(true, label); }
        }
        var mismatch = valid.Clone();
        mismatch.SslHost = "wrong.poc.invalid";
        await Rejected(mismatch, "hostname mismatch rejected by StackExchange.Redis");
        await RejectHandshakeAsync(endpoint, ClientOptions(mismatch.SslHost), check, "hostname mismatch produces TLS authentication failure");
        using var wrongKey = RSA.Create(2048);
        var wrongRequest = new CertificateRequest("CN=Untrusted test CA", wrongKey, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
        wrongRequest.CertificateExtensions.Add(new X509BasicConstraintsExtension(true, false, 0, true));
        using var wrongRoot = wrongRequest.CreateSelfSigned(DateTimeOffset.UtcNow.AddDays(-1), DateTimeOffset.UtcNow.AddDays(1));
        var untrusted = valid.Clone();
        untrusted.SslClientAuthenticationOptions = host => ClientOptions(host, wrongRoot);
        await Rejected(untrusted, "untrusted CA rejected by StackExchange.Redis");
        await RejectHandshakeAsync(endpoint, ClientOptions(ServerName, wrongRoot), check, "untrusted CA produces TLS authentication failure");
        var parts = endpoint.Split(':');
        using (var socket = new System.Net.Sockets.TcpClient())
        {
            await socket.ConnectAsync(parts[0], int.Parse(parts[1], System.Globalization.CultureInfo.InvariantCulture));
            await socket.GetStream().WriteAsync("*1\r\n$4\r\nPING\r\n"u8.ToArray());
            var buffer = new byte[1];
            var closed = false;
            try { closed = await socket.GetStream().ReadAsync(buffer).AsTask().WaitAsync(TimeSpan.FromSeconds(5)) == 0; }
            catch (IOException) { closed = true; }
            check(closed, "plaintext RESP rejected without sending a credential");
        }
        check(await observer.PingAsync() >= TimeSpan.Zero, "valid TLS still works after negative probes; no plaintext fallback");
        await ExpiredCertificateAsync(check);
    }

    private static async Task RejectHandshakeAsync(string endpoint, SslClientAuthenticationOptions options,
        Action<bool, string> check, string label)
    {
        var parts = endpoint.Split(':');
        using var socket = new System.Net.Sockets.TcpClient();
        await socket.ConnectAsync(parts[0], int.Parse(parts[1], System.Globalization.CultureInfo.InvariantCulture));
        using var tls = new SslStream(socket.GetStream());
        var rejected = false;
        try { await tls.AuthenticateAsClientAsync(options).WaitAsync(TimeSpan.FromSeconds(5)); }
        catch (AuthenticationException) { rejected = true; }
        check(rejected, label);
    }

    private static async Task ExpiredCertificateAsync(Action<bool, string> check)
    {
        // Local TLS peer presents an actually expired, correctly signed server leaf.
        // Uses the same platform policy factory; no Valkey protocol or custom validator.
        using var caKey = RSA.Create(2048);
        var caRequest = new CertificateRequest("CN=Expiry fixture CA", caKey, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
        caRequest.CertificateExtensions.Add(new X509BasicConstraintsExtension(true, false, 0, true));
        using var ca = caRequest.CreateSelfSigned(DateTimeOffset.UtcNow.AddDays(-3), DateTimeOffset.UtcNow.AddDays(1));
        using var leafKey = RSA.Create(2048);
        var leafRequest = new CertificateRequest("CN=" + ServerName, leafKey, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
        var san = new SubjectAlternativeNameBuilder(); san.AddDnsName(ServerName);
        leafRequest.CertificateExtensions.Add(san.Build());
        leafRequest.CertificateExtensions.Add(new X509EnhancedKeyUsageExtension(new OidCollection { new("1.3.6.1.5.5.7.3.1") }, true));
        using var publicLeaf = leafRequest.Create(ca, DateTimeOffset.UtcNow.AddDays(-2), DateTimeOffset.UtcNow.AddDays(-1), RandomNumberGenerator.GetBytes(16));
        using var leaf = publicLeaf.CopyWithPrivateKey(leafKey);
        using var listener = new System.Net.Sockets.TcpListener(System.Net.IPAddress.Loopback, 0);
        listener.Start();
        var endpoint = (System.Net.IPEndPoint)listener.LocalEndpoint;
        async Task Peer()
        {
            using var peer = await listener.AcceptTcpClientAsync();
            using var server = new SslStream(peer.GetStream());
            try { await server.AuthenticateAsServerAsync(leaf).WaitAsync(TimeSpan.FromSeconds(5)); }
            catch (Exception ex) when (ex is AuthenticationException or IOException) { }
        }
        var serving = Peer();
        using var socket = new System.Net.Sockets.TcpClient();
        await socket.ConnectAsync(endpoint.Address, endpoint.Port);
        using var client = new SslStream(socket.GetStream());
        var rejected = false;
        try { await client.AuthenticateAsClientAsync(ClientOptions(ServerName, ca)).WaitAsync(TimeSpan.FromSeconds(5)); }
        catch (AuthenticationException) { rejected = true; }
        await serving;
        using var chain = new X509Chain();
        chain.ChainPolicy = ClientOptions(ServerName, ca).CertificateChainPolicy!;
        check(!chain.Build(publicLeaf) && chain.ChainStatus.Any(s => s.Status.HasFlag(X509ChainStatusFlags.NotTimeValid)),
            "expired test leaf has NotTimeValid chain status");
        check(rejected, "expired signed server certificate rejected by platform TLS policy");
    }
}
