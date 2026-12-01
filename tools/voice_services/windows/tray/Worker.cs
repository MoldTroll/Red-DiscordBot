using System;
using System.IO;
using System.Collections;
using System.Collections.Generic;
using System.Net;
using System.Net.NetworkInformation;
using System.Net.Sockets;
using System.Text;

namespace RedVoiceTray
{
    internal sealed class SetupError : Exception
    {
        internal SetupError(string message) : base(message) { }
    }

    internal sealed class Worker : IDisposable
    {
        internal readonly NativeJob Job;
        private readonly IPEndPoint endpoint;
        private readonly byte[] healthRequest;

        private Worker(NativeJob job, IPEndPoint endpoint, byte[] healthRequest)
        {
            Job = job;
            this.endpoint = endpoint;
            this.healthRequest = healthRequest;
        }

        internal static Worker Start()
        {
            string dir = AppDomain.CurrentDomain.BaseDirectory;
            string python = Path.Combine(dir, @".venv\Scripts\python.exe");
            string script = Path.Combine(dir, Tray.Script);
            if (!File.Exists(python) || !File.Exists(script))
                throw new SetupError("Missing worker or .venv; run the role installer");
            var environment = new SortedDictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (DictionaryEntry entry in Environment.GetEnvironmentVariables())
                environment.Add((string)entry.Key, (string)entry.Value);
            string token = ServiceToken(dir);
            string configured = Environment.GetEnvironmentVariable("VOICE_PORT");
            int port = Tray.DefaultPort;
            if (configured != null && (!int.TryParse(configured, out port) || port < 1 || port > 65535))
                throw new SetupError("Invalid VOICE_PORT");
            IPAddress bind = BindAddress(Environment.GetEnvironmentVariable("VOICE_HOST"));
            IPAddress probe = bind.Equals(IPAddress.Any) ? IPAddress.Loopback :
                bind.Equals(IPAddress.IPv6Any) ? IPAddress.IPv6Loopback : bind;
            var endpoint = new IPEndPoint(probe, port);
            // Windows TCP 테이블에는 종료 직후 이전 리스너가 잠시 남을 수 있다.
            // 실제 연결이 수락되는지 자격 증명을 보내지 않고 확인한다.
            var retiring = System.Diagnostics.Stopwatch.StartNew();
            while (AcceptsConnections(endpoint))
            {
                if (retiring.ElapsedMilliseconds >= 1600) throw new SetupError("Worker port is already in use");
                System.Threading.Thread.Sleep(40);
            }
            string request = "GET /health HTTP/1.1\r\nHost: " + endpoint +
                "\r\nAuthorization: Bearer " + token + "\r\nConnection: close\r\n\r\n";
            byte[] requestBytes = Encoding.ASCII.GetBytes(request);
            ApplyProfile(dir, environment);
            var block = new StringBuilder();
            foreach (var pair in environment)
                block.Append(pair.Key).Append('=').Append(pair.Value).Append('\0');
            block.Append('\0');
            return new Worker(NativeJob.Launch(python, script, dir, block.ToString()), endpoint, requestBytes);
        }

        private static bool AcceptsConnections(IPEndPoint endpoint)
        {
            using (var check = new TcpClient(endpoint.AddressFamily))
            {
                var connect = check.BeginConnect(endpoint.Address, endpoint.Port, null, null);
                using (var done = connect.AsyncWaitHandle)
                {
                    if (!done.WaitOne(250)) return false;
                    try { check.EndConnect(connect); return true; }
                    catch (SocketException ex)
                    {
                        if (ex.SocketErrorCode == SocketError.ConnectionRefused) return false;
                        throw new SetupError("Cannot check worker port");
                    }
                }
            }
        }

        private static string ServiceToken(string directory)
        {
            const string name = "VOICE_SERVICE_TOKEN";
            string value = Environment.GetEnvironmentVariable(name);
            string path = Environment.GetEnvironmentVariable(name + "_FILE");
#if STT
            const int limit = 8183;
#else
            const int limit = 4096;
            if (path == null) throw new SetupError("Set VOICE_SERVICE_TOKEN_FILE and relaunch");
#endif
            if (path != null)
            {
                if (value != null) throw new SetupError("Choose only one service token setting");
                try
                {
                    if (!Path.IsPathRooted(path)) path = Path.Combine(directory, path);
                    if (!File.Exists(path)) throw new IOException();
                    using (var reader = new BinaryReader(File.OpenRead(path)))
                    {
                        byte[] raw = reader.ReadBytes(limit + 3);
                        int length = raw.Length;
                        if (length != 0 && raw[length - 1] == '\n')
                        {
                            length--;
                            if (length != 0 && raw[length - 1] == '\r') length--;
                        }
                        if (length == 0 || length > limit) throw new IOException();
                        for (int i = 0; i < length; i++)
                            if (raw[i] < 33 || raw[i] > 126) throw new IOException();
                        value = Encoding.ASCII.GetString(raw, 0, length);
                    }
                }
                catch (Exception) { throw new SetupError("Check VOICE_SERVICE_TOKEN_FILE"); }
            }
            if (string.IsNullOrEmpty(value) || value.Length > limit) throw new SetupError("Invalid service token");
            foreach (char c in value)
                if (c <= 32 || c >= 127) throw new SetupError("Invalid service token");
            return value;
        }

        private static IPAddress BindAddress(string host)
        {
            if (string.IsNullOrEmpty(host) || string.Equals(host, "localhost", StringComparison.OrdinalIgnoreCase))
                return IPAddress.Loopback;
            IPAddress ip;
            if (IPAddress.TryParse(host, out ip))
            {
                if (ip.Equals(IPAddress.Any) || ip.Equals(IPAddress.IPv6Any) || IPAddress.IsLoopback(ip)) return ip;
                foreach (var adapter in NetworkInterface.GetAllNetworkInterfaces())
                    foreach (var entry in adapter.GetIPProperties().UnicastAddresses)
                        if (ip.Equals(entry.Address)) return ip;
            }
            throw new SetupError("VOICE_HOST must be localhost or a local IP address");
        }

        private static void ApplyProfile(string dir, IDictionary<string, string> environment)
        {
#if STT
            const string variable = "STT_DEVICE";
#else
            const string variable = "TTS_BACKEND";
#endif
            if (!string.IsNullOrEmpty(Environment.GetEnvironmentVariable(variable))) return;
            string path = Path.Combine(dir, "voice-profile.txt");
            if (!File.Exists(path)) return;
            string profile = File.ReadAllText(path).Trim().ToLowerInvariant();
#if STT
            if (profile != "cpu" && profile != "cuda") throw new SetupError("Invalid STT voice-profile.txt");
#else
            if (profile == "local") profile = "qwen";
            else if (profile != "clova") throw new SetupError("Invalid TTS voice-profile.txt");
#endif
            environment[variable] = profile;
        }

        internal string HealthError()
        {
            try
            {
                using (var client = new TcpClient(endpoint.AddressFamily))
                {
                    client.SendTimeout = client.ReceiveTimeout = 1200;
                    var connect = client.BeginConnect(endpoint.Address, endpoint.Port, null, null);
                    using (var complete = connect.AsyncWaitHandle)
                    {
                        if (!complete.WaitOne(1200)) return "Waiting for worker listener";
                        client.EndConnect(connect);
                    }
                    // 자격 증명을 보내기 전에 이미 연결된 소켓의 서버 쪽 소유자를 확인한다.
                    var local = (IPEndPoint)client.Client.LocalEndPoint;
                    if (!Job.OwnsConnection(endpoint, local)) return "Could not verify worker connection";
                    using (var stream = client.GetStream())
                    {
                        stream.Write(healthRequest, 0, healthRequest.Length);
                        // 응답 본문과 리디렉션 목적지 대신 상태 코드만 읽는다.
                        byte[] prefix = new byte[13];
                        int count = 0;
                        while (count < prefix.Length)
                        {
                            int read = stream.Read(prefix, count, prefix.Length - count);
                            if (read == 0) return "Incomplete health response";
                            count += read;
                        }
                        string header = Encoding.ASCII.GetString(prefix);
                        if ((!header.StartsWith("HTTP/1.0 ", StringComparison.Ordinal) &&
                             !header.StartsWith("HTTP/1.1 ", StringComparison.Ordinal)) ||
                            (prefix[12] != ' ' && prefix[12] != '\r')) return "Invalid health response";
                        for (int i = 9; i <= 11; i++)
                            if (prefix[i] < '0' || prefix[i] > '9') return "Invalid health response";
                        string code = header.Substring(9, 3);
                        return code == "200" ? null : "Health returned HTTP " + code;
                    }
                }
            }
            catch (SocketException) { return "Waiting for worker listener"; }
            catch (IOException) { return "Worker health unavailable"; }
            catch (Exception) { return "Could not verify worker health"; }
        }

        public void Dispose() { Job.Dispose(); }
    }
}
