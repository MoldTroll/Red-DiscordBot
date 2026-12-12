using System.Net;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Text;
using System.Text.Json;
using RedVoice.Worker;
using Worker = RedVoice.Worker.Program;

internal static class Checks
{
    private static readonly string Token = Guid.NewGuid().ToString("N");

    private static void Require(bool condition)
    {
        if (!condition) throw new InvalidOperationException("음성 워커 회귀 검사 실패");
    }

    private static async Task Main()
    {
        EngineChecks.Run();
        await Recognition();
        await Speech();
        await VadChecks.RunAsync();
        await QwenChecks.RunAsync();
        Console.WriteLine("STT·TTS 워커 회귀 검사 통과");
    }

    private static async Task Recognition()
    {
        await using var app = Worker.Server(IPAddress.Loopback, 0, Token, 32000 + 65536);
        int recorded = 0, called = 0;
        using var gate = new ManualResetEventSlim();
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        Endpoints.Recognition(app, 1, 1, pcm =>
        {
            called++;
            if (pcm.Length == 4)
            {
                entered.TrySetResult();
                gate.Wait(TimeSpan.FromSeconds(5));
            }
            return "안녕";
        }, () => "window", (ticket, size, text) =>
        {
            Require(ticket == "window" && size == 2 && text == "안녕");
            recorded++;
        });
        await app.StartAsync();
        using var client = new HttpClient { BaseAddress = new Uri(app.Urls.Single()) };
        using var rejected = await client.GetAsync("/health");
        Require(rejected.StatusCode == HttpStatusCode.Unauthorized);
        client.DefaultRequestHeaders.Authorization = new AuthenticationHeaderValue("Bearer", Token);
        var health = await client.GetFromJsonAsync<JsonElement>("/health");
        Require(health.GetProperty("transcription").ValueEquals("redvoice-v2"));

        async Task<int> Listen(byte[] wav, string? flag = "0", bool legacy = false)
        {
            using var request = new HttpRequestMessage(HttpMethod.Post, legacy ? "/transcribe" : "/v2/transcribe");
            request.Content = new ByteArrayContent(wav);
            request.Content.Headers.ContentType = new(legacy ? "audio/wav" : "application/vnd.redvoice.wav-v2");
            if (flag != null) request.Headers.Add("X-RedVoice-Record", flag);
            using var response = await client.SendAsync(request);
            if (response.IsSuccessStatusCode)
                Require((await response.Content.ReadFromJsonAsync<JsonElement>()).GetProperty("text").ValueEquals("안녕"));
            return (int)response.StatusCode;
        }

        var sample = Wave.Encode([1, 0], 16000);
        Require(await Listen(sample, "1", true) == 200 && recorded == 0);
        Require(await Listen(sample, null) == 200 && await Listen(sample) == 200 && recorded == 0);
        Require(await Listen(sample, "1") == 200 && recorded == 1);
        Require(await Listen(sample, "1, 1") == 400 && await Listen(sample[..^1]) == 400);
        Require(await Listen(Wave.Encode([0, 1], 24000)) == 400);
        Require(await Listen(Wave.Encode(new byte[32002], 16000)) == 413 && called == 4);
        var active = Listen(Wave.Encode([1, 2, 3, 4], 16000));
        await entered.Task.WaitAsync(TimeSpan.FromSeconds(5));
        Require(await Listen(sample) == 503);
        gate.Set();
        Require(await active == 200 && called == 5 && recorded == 1);
        await app.StopAsync();
    }

    private static async Task Speech()
    {
        await using var app = Worker.Server(IPAddress.Loopback, 0, Token, 8192);
        int called = 0;
        Endpoints.Speech(app, 3, TimeSpan.FromMilliseconds(500), async (text, tone, token) =>
        {
            called++;
            if (tone == "sad") await Task.Delay(Timeout.InfiniteTimeSpan, token);
            return Wave.Encode([2, 1], 24000);
        }, (text, tone, write, token) => write(new byte[] { 4, 2 }, token));
        await app.StartAsync();
        using var client = new HttpClient { BaseAddress = new Uri(app.Urls.Single()) };
        client.DefaultRequestHeaders.Authorization = new AuthenticationHeaderValue("Bearer", Token);
        async Task<int> Post(string json)
        {
            using var content = new StringContent(json, Encoding.UTF8, "application/json");
            using var r = await client.PostAsync("/synthesize", content);
            return (int)r.StatusCode;
        }
        Require(await Post("""{"text":"문장","tone":"happy","extra":true}""") == 400);
        Require(await Post("""{"text":"문장","tone":"loud"}""") == 400);
        Require(await Post(new string('a', 8193)) == 413 && called == 0);
        Require(await Post("""{"text":"안녕","tone":"sad"}""") == 504);
        var text = string.Concat(Enumerable.Repeat("😀", 200));
        using var wav = await client.PostAsJsonAsync("/synthesize", new { text, tone = "happy" });
        Require(wav.Content.Headers.ContentType?.MediaType == "audio/wav" && called == 2);
        Require(Wave.Decode(await wav.Content.ReadAsByteArrayAsync(), 24000, 1).Length == 2);
        client.DefaultRequestHeaders.Accept.ParseAdd(Endpoints.Pcm + ", audio/wav;q=0.9");
        using var pcm = await client.PostAsJsonAsync("/synthesize", new { text = "안녕", tone = "neutral" });
        Require(pcm.Content.Headers.ContentType?.MediaType == Endpoints.Pcm);
        Require((await pcm.Content.ReadAsByteArrayAsync()).SequenceEqual(new byte[] { 0, 0, 0, 2, 4, 2, 0, 0, 0, 0 }));
        Require(await Post("""{"text":"안녕","tone":"angry"}""") == 429);
        await app.StopAsync();
    }
}
