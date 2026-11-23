using StackExchange.Redis;

internal static class ValkeyTrustChecks
{
    public static async Task AuthenticationAsync(string endpoint, Action<bool, string> check)
    {
        var parts = endpoint.Split(':');
        foreach (var (command, expected, label) in new[]
        {
            ("*1\r\n$4\r\nPING\r\n", "-NOAUTH", "unauthenticated connection rejected"),
            ("*3\r\n$4\r\nAUTH\r\n$7\r\nocr-acl\r\n$5\r\nwrong\r\n", "-WRONGPASS", "wrong role credential rejected")
        })
        {
            using var socket = new System.Net.Sockets.TcpClient();
            await socket.ConnectAsync(parts[0], int.Parse(parts[1], System.Globalization.CultureInfo.InvariantCulture));
            using var tls = await ValkeyTlsChecks.OpenAsync(socket.GetStream());
            await tls.WriteAsync(System.Text.Encoding.UTF8.GetBytes(command));
            using var reader = new StreamReader(tls);
            var response = await reader.ReadLineAsync().WaitAsync(TimeSpan.FromSeconds(3));
            check(response?.StartsWith(expected, StringComparison.Ordinal) == true, label);
        }
    }

    public static async Task RunAsync(IDatabase acl, IDatabase worker, Action<bool, string> check)
    {
        const string requests = "ocr.integration.document-received.v1";
        const string outcomes = "ocr.integration.outcomes.v1";
        async Task Denied(IDatabase role, string label, string command, params object[] arguments)
        {
            try { await role.ExecuteAsync(command, arguments); check(false, label); }
            catch (RedisServerException ex) when (ex.Message.StartsWith("NOPERM", StringComparison.Ordinal))
            { check(true, label); }
        }
        foreach (var (role, name, publish, forbidden) in new[]
        {
            (acl, "ACL", requests, outcomes), (worker, "worker", outcomes, requests)
        })
        {
            await Denied(role, name + " forbidden publish", "XADD", forbidden, "*", "envelope", "synthetic-denied");
            await Denied(role, name + " forbidden foreign-key publish", "XADD", "unrelated:test", "*", "envelope", "synthetic-denied");
            await Denied(role, name + " forbidden read", "XREADGROUP", "GROUP", "service", "denied", "STREAMS", publish, ">");
            await Denied(role, name + " forbidden reclaim", "XAUTOCLAIM", publish, "service", "denied", 1, "0-0");
            await Denied(role, name + " forbidden ACK", "XACK", publish, "service", "1-0");
            await Denied(role, name + " forbidden group creation", "XGROUP", "CREATE", publish, "denied", "0-0");
            await Denied(role, name + " forbidden raw range", "XRANGE", forbidden, "-", "+");
            await Denied(role, name + " forbidden deletion", "DEL", publish);
            await Denied(role, name + " forbidden trim command", "XTRIM", publish, "MAXLEN", 0);
            await Denied(role, name + " forbidden entry deletion", "XDEL", publish, "1-0");
            await Denied(role, name + " forbidden group destroy", "XGROUP", "DESTROY", forbidden, "service");
            await Denied(role, name + " forbidden flush", "FLUSHALL");
            await Denied(role, name + " forbidden config", "CONFIG", "GET", "timeout");
            await Denied(role, name + " forbidden ACL administration", "ACL", "WHOAMI");
            await Denied(role, name + " forbidden credential mutation", "ACL", "SETUSER", "ocr-worker", "on");
            await Denied(role, name + " forbidden session revocation", "CLIENT", "KILL", "USER", "ocr-worker");
            await Denied(role, name + " forbidden script", "EVAL", "return 1", 0);
            await Denied(role, name + " forbidden PubSub", "PUBLISH", "unrelated", "synthetic-denied");
            await Denied(role, name + " forbidden job-store access", "HGETALL", "acl:job:synthetic");
            await Denied(role, name + " forbidden database switch", "SELECT", 1);
        }
    }
}
