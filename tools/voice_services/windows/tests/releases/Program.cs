using System.Net;
using System.IO.Pipes;
using System.Security.Cryptography;
using System.Text.Json.Nodes;

namespace RedVoiceTray;

internal static class Tray { internal const string Role = "TTS"; }
internal sealed class SetupError(string message) : Exception(message);

internal sealed class Handler : HttpMessageHandler
{
    internal Func<HttpRequestMessage, HttpResponseMessage> Reply;

    protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancel)
    {
        cancel.ThrowIfCancellationRequested();
        if (request.Headers.Contains("Cookie") || request.Headers.Authorization != null ||
            request.Headers.UserAgent.Count == 0 || request.Method != HttpMethod.Get)
            throw new Exception("예상하지 못한 요청 헤더입니다.");
        return Task.FromResult(Reply(request));
    }
}

internal static class Program
{
    private const string Api = "https://api.github.com/repos/MoldTroll/Red-DiscordBot/releases";
    private const string Web = "https://github.com/MoldTroll/Red-DiscordBot/releases/download/";
    private const string Cdn = "https://release-assets.githubusercontent.com/github-production-release-asset/123/test?sig=private";
    private const string Tag = "redvoice-v1.10.0";
    private static readonly byte[] Payload = [80, 75, 3, 4];
    private static readonly string Digest = Convert.ToHexStringLower(SHA256.HashData(Payload));

    private static JsonObject Release(string tag = Tag, string name = null)
    {
        name ??= VoiceReleases.AssetName;
        return new()
        {
            ["tag_name"] = tag, ["draft"] = false, ["prerelease"] = false,
            ["assets"] = new JsonArray(new JsonObject
            {
                ["id"] = 42, ["name"] = name, ["digest"] = "sha256:" + Digest,
                ["url"] = Api + "/assets/42", ["browser_download_url"] = Web + tag + "/" + name,
                ["size"] = Payload.Length, ["state"] = "uploaded"
            })
        };
    }

    private static HttpResponseMessage Json(string json) => new() { Content = new StringContent(json) };
    private static HttpResponseMessage Zip(byte[] bytes) => new() { Content = new ByteArrayContent(bytes) };
    private static HttpResponseMessage Redirect(string location) => new(HttpStatusCode.Found)
    {
        Headers = { Location = new Uri(location, UriKind.RelativeOrAbsolute) }
    };

    private static void Require(bool ok)
    {
        if (!ok) throw new Exception("릴리스 검사 결과가 예상과 다릅니다.");
    }

    private static async Task Reject(Func<Task> run)
    {
        try { await run(); }
        catch (SetupError error) when (!error.Message.Contains("private")) { return; }
        throw new Exception("잘못된 업데이트 요청을 거부하지 않았습니다.");
    }

    private static void CheckControllerExit()
    {
        string name = "RedVoice.Tests." + Guid.NewGuid().ToString("N");
        IDisposable Claim() => new NamedPipeServerStream(name, PipeDirection.InOut, 1);
        bool Confirm(int state, int instances) => UpdateStop.Confirmed("offline", Claim, () => (state, instances));
        Require(!UpdateStop.Confirmed("ready", Claim, null));
        if (OperatingSystem.IsWindows())
        {
            // 다른 정상 요청이 유일한 제어 파이프를 쓰는 동안에는 시간 초과가 나도 중지 상태가 아니다.
            using var server = (NamedPipeServerStream)Claim();
            using var client = new NamedPipeClientStream(".", name, PipeDirection.InOut);
            client.Connect(3000);
            server.WaitForConnection();
            Require(!Confirm(3, 0) && !UpdateStop.Confirmed("offline", Claim, null));
        }
        Require(!Confirm(4, 1) && !Confirm(2, 0) && !Confirm(3, 1));
        Require(!UpdateStop.Confirmed("offline", Claim, () => throw new UnauthorizedAccessException()));
        Require(Confirm(3, 0) && UpdateStop.Confirmed("offline", Claim, null));
    }

    static async Task Main()
    {
        CheckControllerExit();
        var handler = new Handler();
        using var client = new HttpClient(handler);
        Task<VoiceRelease> Check() => VoiceReleases.CheckAsync(client, default);
        Require(VoiceReleases.CurrentVersion.ToString() == "1.2.3");
        var list = new JsonArray();
        handler.Reply = r =>
        {
            Require(r.RequestUri.AbsoluteUri == Api + "?per_page=100");
            Require(r.Headers.Accept.Single().MediaType == "application/vnd.github+json");
            return Json(list.ToJsonString());
        };
        Require(await Check() == null);
        foreach (string tag in new[] { "redvoice-v1.2.3", "redvoice-v1.1.9", "v9.9.9", "redvoice-v2.0.0-rc",
            "redvoice-v2.0", "redvoice-v2.0.0.0", "redvoice-v2.00.1", "redvoice-v65535.0.0", "redvoice-v2.0.1\n" })
            list.Add(Release(tag));
        foreach (string key in new[] { "draft", "prerelease" })
        {
            var item = Release();
            item[key] = true;
            list.Add(item);
        }
        string name = VoiceReleases.AssetName;
        list.Add(Release(Tag, name.Replace("TTS", "STT")));
        list.Add(Release(Tag, name.EndsWith("x64.zip") ? "RedVoiceTTS-win-arm64.zip" : "RedVoiceTTS-win-x64.zip"));
        foreach (var (key, value) in new (string, JsonNode)[] {
            ("digest", null), ("digest", "sha256:" + new string('x', 64)), ("state", "deleted"),
            ("id", 0), ("size", 0), ("size", 400 * 1024 * 1024 + 1), ("name", "../" + name),
            ("url", Api + "/assets/43"), ("url", Api.Replace("github.com", "github.com.evil") + "/assets/42"),
            ("browser_download_url", Web + "other/" + name) })
        {
            var item = Release();
            item["assets"][0][key] = value;
            list.Add(item);
        }
        var duplicate = Release();
        duplicate["assets"].AsArray().Add(duplicate["assets"][0].DeepClone());
        list.Add(duplicate);
        Require(await Check() == null);
        list.Add(Release("redvoice-v1.9.9"));
        list.Add(Release());
        var release = await Check();
        Require(release.Tag == Tag && release.AssetId == 42 && release.Sha256 == Digest);

        handler.Reply = _ => throw new HttpRequestException("private");
        await Reject(Check);
        handler.Reply = _ => new(HttpStatusCode.Forbidden);
        await Reject(Check);
        handler.Reply = _ => Redirect(Cdn);
        await Reject(Check);
        handler.Reply = _ => Json("[{\"draft\":true,\"draft\":false}]");
        await Reject(Check);
        handler.Reply = _ => Json(new string(' ', 8 * 1024 * 1024) + "[]");
        await Reject(Check);
        try
        {
            await VoiceReleases.CheckAsync(client, new CancellationToken(true));
            throw new Exception("취소한 요청이 성공했습니다.");
        }
        catch (OperationCanceledException) { }

        Task<string> Download() => VoiceReleases.DownloadAsync(client, release, default);
        handler.Reply = _ => new(HttpStatusCode.NotFound);
        await Reject(Download);
        var metadata = Release();
        Func<HttpResponseMessage> api = () => Zip(Payload), cdn = () => Zip(Payload);
        handler.Reply = r =>
        {
            if (r.RequestUri.AbsoluteUri == Api + "/tags/" + Tag) return Json(metadata.ToJsonString());
            Require(r.Headers.Accept.Single().MediaType == "application/octet-stream");
            if (r.RequestUri.AbsoluteUri == Api + "/assets/42") return api();
            Require(r.RequestUri.AbsoluteUri == Cdn);
            return cdn();
        };
        metadata["assets"][0]["digest"] = "sha256:" + new string('f', 64);
        await Reject(Download);
        metadata = Release();
        string first = await Download();
        try
        {
            api = () => Redirect(Cdn);
            string second = await Download();
            try { Require(first != second && File.ReadAllBytes(second).SequenceEqual(Payload)); }
            finally { File.Delete(second); }
        }
        finally { File.Delete(first); }
        cdn = () => Redirect(Cdn);
        await Reject(Download);
        foreach (string url in new[] { Cdn.Replace("https:", "http:"), Cdn.Replace(".com/", ".com.evil/"),
            Cdn.Replace(".com/", ".com:444/"), Cdn.Replace("https://", "https://user@"),
            Cdn + "#x", "/asset", "https://127.0.0.1/test", "https://github.com/private" })
        {
            api = () => Redirect(url);
            await Reject(Download);
        }
        foreach (int length in new[] { 3, 4, 5 })
        {
            api = () =>
            {
                var reply = Zip(new byte[length]);
                reply.Content.Headers.ContentLength = Payload.Length;
                return reply;
            };
            await Reject(Download);
        }
        Console.WriteLine("RedVoice release tests passed.");
    }
}
