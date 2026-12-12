using System.Buffers.Binary;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Text.Json;
using RedVoice.Worker;

internal static class VadChecks
{
    private const int Rate = 16000;

    private static byte[] Noise(Func<int, double> sample)
    {
        var pcm = new byte[Rate * 4 * 2];
        for (int i = 0; i < pcm.Length / 2; i++)
            BinaryPrimitives.WriteInt16LittleEndian(pcm.AsSpan(i * 2), checked((short)Math.Round(sample(i))));
        return Wave.Encode(pcm, Rate);
    }

    private static byte[] QuietSpeech(string path)
    {
        using var input = File.OpenRead(path);
        if (input.Length is < 44 or > 1025536) throw new InvalidDataException("30초 이내의 WAV를 사용하세요.");
        var wav = new byte[input.Length];
        input.ReadExactly(wav);
        var pcm = Wave.Decode(wav, Rate, 30).ToArray();
        int peak = 0;
        for (int i = 0; i < pcm.Length; i += 2)
            peak = Math.Max(peak, Math.Abs((int)BinaryPrimitives.ReadInt16LittleEndian(pcm.AsSpan(i))));
        if (peak == 0) throw new InvalidDataException("한국어 발화가 있는 합성 WAV를 지정하세요.");
        // 최대 20 dB만 줄이고 이미 -24 dBFS 이하라면 증폭하지 않는다.
        double gain = Math.Clamp(32768 * Math.Pow(10, -24 / 20d) / peak, 0.1, 1);
        for (int i = 0; i < pcm.Length; i += 2)
        {
            int sample = BinaryPrimitives.ReadInt16LittleEndian(pcm.AsSpan(i));
            BinaryPrimitives.WriteInt16LittleEndian(pcm.AsSpan(i), (short)Math.Round(sample * gain));
        }
        return Wave.Encode(pcm, Rate);
    }

    internal static async Task RunAsync()
    {
        if (Environment.GetEnvironmentVariable("REDVOICE_CHECK_VAD") != "1") return;
        string word = Environment.GetEnvironmentVariable("REDVOICE_CHECK_WORD")?.Trim() ?? "";
        string path = Environment.GetEnvironmentVariable("REDVOICE_CHECK_WAV") ?? "";
        string url = Environment.GetEnvironmentVariable("REDVOICE_CHECK_URL") ?? "http://127.0.0.1:8765";
        if (!Uri.TryCreate(url.TrimEnd('/') + "/", UriKind.Absolute, out var endpoint) ||
            !(endpoint.Scheme == Uri.UriSchemeHttps || endpoint.IsLoopback && endpoint.Scheme == Uri.UriSchemeHttp) ||
            endpoint.UserInfo != "" || endpoint.Query != "" || endpoint.Fragment != "" ||
            word.Length == 0 || !File.Exists(path))
            throw new ArgumentException("VAD 검사 주소, 합성 WAV 경로와 예상 단어를 확인하세요.");
        var quiet = QuietSpeech(path);
        using var client = new HttpClient(new HttpClientHandler
        {
            AllowAutoRedirect = false, UseCookies = false, UseProxy = false
        }) { BaseAddress = endpoint, Timeout = TimeSpan.FromSeconds(120) };
        client.DefaultRequestHeaders.Authorization = new AuthenticationHeaderValue("Bearer",
            RedVoice.Worker.Program.Credential("VOICE_SERVICE_TOKEN", 8183));

        async Task CheckAsync(string label, byte[] wave, bool speech = false)
        {
            var health = await client.GetFromJsonAsync<JsonElement>("health");
            if (!health.GetProperty("status").ValueEquals("ok") ||
                !health.GetProperty("transcription").ValueEquals("redvoice-v2")) throw new InvalidDataException();
            using var request = new HttpRequestMessage(HttpMethod.Post, "v2/transcribe");
            request.Headers.Add("X-RedVoice-Record", "0");
            request.Content = new ByteArrayContent(wave);
            request.Content.Headers.ContentType = new MediaTypeHeaderValue("application/vnd.redvoice.wav-v2");
            using var response = await client.SendAsync(request);
            response.EnsureSuccessStatusCode();
            var json = await response.Content.ReadFromJsonAsync<JsonElement>();
            string? result = json.GetProperty("text").GetString();
            if (result == null || (speech ? !result.Contains(word, StringComparison.Ordinal) : result != ""))
                throw new InvalidDataException($"VAD 전사 판정 오류 ({label})");
            Console.WriteLine($"VAD 검사 통과 ({label})");
        }

        await CheckAsync("DC", Noise(_ => 4000));
        foreach (int hz in new[] { 60, 440 })
            await CheckAsync($"{hz} Hz", Noise(i => 4000 * Math.Sin(i * Math.Tau * hz / Rate)));
        var random = new Random(2026);
        await CheckAsync("백색 잡음", Noise(_ => random.Next(-4500, 4501)));
        double filtered = 0;
        await CheckAsync("팬 소음", Noise(i =>
        {
            filtered = 0.94 * filtered + 0.06 * random.Next(-10000, 10001);
            double phase = i * Math.Tau / Rate;
            return filtered + 2400 * Math.Sin(120 * phase) * (1 + 0.15 * Math.Sin(phase));
        }));
        await CheckAsync("저음량 음성 1", quiet, true);
        await CheckAsync("저음량 음성 2", quiet, true);
    }
}
