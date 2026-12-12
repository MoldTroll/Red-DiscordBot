namespace RedVoice.Worker;

internal sealed class Clova : IDisposable
{
    private readonly HttpClient client;
    private readonly string speaker;

    internal Clova()
    {
        speaker = Environment.GetEnvironmentVariable("CLOVA_SPEAKER") ?? "vara";
        if (speaker is not ("vara" or "vmikyung" or "vdain" or "vyuna" or "vgoeun" or "vdaeseong"))
            throw new ArgumentException();
        string id = Program.Credential("CLOVA_CLIENT_ID", 4096);
        string secret = Program.Credential("CLOVA_CLIENT_SECRET", 4096);
        client = new HttpClient(new SocketsHttpHandler { AllowAutoRedirect = false, UseCookies = false, UseProxy = false });
        client.DefaultRequestHeaders.Add("X-NCP-APIGW-API-KEY-ID", id);
        client.DefaultRequestHeaders.Add("X-NCP-APIGW-API-KEY", secret);
        client.DefaultRequestHeaders.AcceptEncoding.ParseAdd("identity");
    }

    internal async Task<byte[]> SynthesizeAsync(string text, string tone, CancellationToken token)
    {
        using var request = new HttpRequestMessage(HttpMethod.Post, "https://naveropenapi.apigw.ntruss.com/tts-premium/v1/tts");
        request.Content = new FormUrlEncodedContent(new Dictionary<string, string>
        {
            ["text"] = text, ["speaker"] = speaker, ["speed"] = "0", ["volume"] = "0", ["pitch"] = "0",
            ["format"] = "wav", ["sampling-rate"] = "24000",
            ["emotion"] = tone switch { "neutral" => "0", "sad" => "1", "happy" => "2", "angry" => "3", _ => throw new ArgumentException() }
        });
        using var response = await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, token);
        if ((int)response.StatusCode != 200)
            throw new HttpRequestException(null, null, response.StatusCode);
        await response.Content.LoadIntoBufferAsync(8 * 1024 * 1024, token);
        return Wave.Encode(Wave.Decode(await response.Content.ReadAsByteArrayAsync(token), 24000, 120).Span, 24000);
    }

    public void Dispose() => client.Dispose();
}
