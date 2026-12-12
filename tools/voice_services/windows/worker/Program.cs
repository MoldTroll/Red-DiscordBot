using System.Globalization;
using System.Net;
using System.Text;

namespace RedVoice.Worker;

internal static class Program
{
    internal static string Credential(string key, int limit)
    {
        if (Environment.GetEnvironmentVariable(key) != null) throw new ArgumentException();
        using var input = File.OpenRead(Environment.GetEnvironmentVariable(key + "_FILE") ?? "");
        using var reader = new BinaryReader(input);
        var value = reader.ReadBytes(limit + 3).AsSpan();
        if (value.EndsWith("\r\n"u8)) value = value[..^2];
        else if (value.EndsWith("\n"u8)) value = value[..^1];
        if (value.Length == 0 || value.Length > limit || value.ContainsAnyExceptInRange((byte)33, (byte)126))
            throw new ArgumentException();
        return Encoding.ASCII.GetString(value);
    }

    private static int Number(string key, int fallback, int max = int.MaxValue)
    {
        if (Environment.GetEnvironmentVariable(key) is not string value) return fallback;
        if (!int.TryParse(value, NumberStyles.None, CultureInfo.InvariantCulture, out var n) || n < 1 || n > max)
            throw new ArgumentException();
        return n;
    }

    internal static WebApplication Server(IPAddress address, int port, string secret, int maxBody)
    {
        // 환경 변수나 작업 폴더의 appsettings 파일에서 별도 수신 주소·요청 로그를 활성화하지 않는다.
        var builder = WebApplication.CreateEmptyBuilder(new WebApplicationOptions());
        builder.WebHost.UseKestrelCore().ConfigureKestrel(options =>
        {
            options.AddServerHeader = false;
            options.Listen(address, port);
            options.Limits.MaxRequestBodySize = maxBody;
        });
        builder.Services.AddRouting();
        builder.Services.AddLogging();
        builder.Services.Configure<HostOptions>(options => options.ShutdownTimeout = Timeout.InfiniteTimeSpan);
        builder.Logging.ClearProviders();
        var app = builder.Build();
        Endpoints.Authorize(app, secret);
        return app;
    }

    private static async Task<int> Main(string[] args)
    {
        try
        {
            if (args is ["--character"]) return await CharacterJob.RunAsync();
            if (args is ["--previews"] or ["--previews", _])
            {
                await Piper.PrepareAsync(Path.GetFullPath(args.Length == 2 ? args[1] : "piper-plus"));
                return 0;
            }
            if (args is not (["STT"] or ["TTS"])) return 2;
            bool stt = args[0] == "STT";
            string secret = Credential("VOICE_SERVICE_TOKEN", stt ? 8183 : 4096);
            string host = Environment.GetEnvironmentVariable("VOICE_HOST") ?? "127.0.0.1";
            var address = host.Equals("localhost", StringComparison.OrdinalIgnoreCase) ? IPAddress.Loopback : IPAddress.Parse(host);
            int port = Number("VOICE_PORT", stt ? 8765 : 8766, 65535);
            int seconds = stt ? Number("STT_MAX_SECONDS", 30, 120) : 0;
            await using var app = Server(address, port, secret, stt ? seconds * 32000 + 65536 : 8192);
            if (stt)
            {
                if (Environment.GetEnvironmentVariable("STT_BACKEND") is not (null or "whisper.cpp"))
                    throw new ArgumentException();
                using var model = new Whisper();
                Endpoints.Recognition(app, seconds, Number("STT_MAX_CONCURRENCY", 1, 64),
                    model.Transcribe, model.Ticket, model.Record);
                await app.RunAsync();
            }
            else
            {
                int limit = Number("TTS_MAX_REQUESTS_PER_MINUTE", 30);
                int timeout = Number("TTS_TIMEOUT_SECONDS", 60, 3600);
                using var engine = new Synthesis();
                Endpoints.Speech(app, limit, TimeSpan.FromSeconds(timeout), engine.SynthesizeAsync,
                    engine.Streaming ? engine.StreamAsync : null);
                await app.RunAsync();
            }
            return 0;
        }
        catch (Exception)
        {
            Console.Error.WriteLine("워커 설정, 모델과 네이티브 런타임을 확인하세요.");
            return 1;
        }
    }
}
