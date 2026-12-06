using System.Globalization;
using System.Net;
using System.Net.Http;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text.Json;

namespace RedVoiceTray;

internal sealed record VoiceRelease(Version Version, string Tag, string AssetName,
    long AssetId, long Size, string Sha256);

internal static class VoiceReleases
{
    private const string Repo = "MoldTroll/Red-DiscordBot";
    private const string Api = "https://api.github.com/repos/" + Repo + "/releases";
    private const string Download = "https://github.com/" + Repo + "/releases/download/";
    private const string Prefix = "redvoice-v";
    private const long MaxZip = 400L * 1024 * 1024;
    private const long MaxJson = 8L * 1024 * 1024;
    private static readonly HttpClient Client = new(new HttpClientHandler
    {
        AllowAutoRedirect = false, UseCookies = false, UseDefaultCredentials = false
    }) { Timeout = Timeout.InfiniteTimeSpan };

    internal static Version CurrentVersion { get; } =
        Version.Parse(typeof(VoiceReleases).Assembly.GetName().Version!.ToString(3));

    internal static bool InstalledVersionMatches()
    {
        try
        {
            using var file = File.OpenRead(Path.Combine(AppContext.BaseDirectory, "voice-release.json"));
            if (file.Length > 4096) return false;
            using var info = JsonDocument.Parse(file, new() { AllowDuplicateProperties = false });
            return Text(info.RootElement, "version") == CurrentVersion.ToString()
                && Text(info.RootElement, "role") == Tray.Role
                && Text(info.RootElement, "arch") == RuntimeInformation.ProcessArchitecture.ToString().ToLowerInvariant();
        }
        catch (Exception) { return false; }
    }

    internal static string AssetName => RuntimeInformation.ProcessArchitecture switch
    {
        Architecture.X64 => $"RedVoice{Tray.Role}-win-x64.zip",
        Architecture.Arm64 => $"RedVoice{Tray.Role}-win-arm64.zip",
        _ => throw new SetupError("이 CPU 아키텍처는 업데이트를 지원하지 않습니다.")
    };

    private static Version ParseVersion(string tag)
    {
        if (tag == null || tag.Length > Prefix.Length + 17 ||
            !tag.StartsWith(Prefix, StringComparison.Ordinal) ||
            !Version.TryParse(tag.AsSpan(Prefix.Length), out var version) ||
            version.Major > 65534 || version.Minor > 65534 || version.Build is < 0 or > 65534 ||
            version.Revision != -1 || tag != Prefix + version || version <= CurrentVersion)
            return null;
        return version;
    }

    private static JsonElement Field(JsonElement value, string name) =>
        value.ValueKind == JsonValueKind.Object && value.TryGetProperty(name, out var field) ? field : default;

    private static string Text(JsonElement value, string name) =>
        Field(value, name) is { ValueKind: JsonValueKind.String } field ? field.GetString() : null;

    private static long Number(JsonElement value, string name) =>
        Field(value, name) is { ValueKind: JsonValueKind.Number } field && field.TryGetInt64(out long n) ? n : 0;

    private static string AssetUrl(long id) => Api + "/assets/" + id.ToString(CultureInfo.InvariantCulture);

    private static VoiceRelease Candidate(JsonElement item)
    {
        string tag = Text(item, "tag_name");
        Version version = ParseVersion(tag);
        var assets = Field(item, "assets");
        if (version == null || Field(item, "draft").ValueKind != JsonValueKind.False ||
            Field(item, "prerelease").ValueKind != JsonValueKind.False ||
            assets.ValueKind != JsonValueKind.Array)
            return null;
        VoiceRelease found = null;
        string name = AssetName;
        foreach (var asset in assets.EnumerateArray())
        {
            if (Text(asset, "name") != name) continue;
            long id = Number(asset, "id"), size = Number(asset, "size");
            string digest = Text(asset, "digest");
            if (found != null || id <= 0 || size is <= 0 or > MaxZip ||
                Text(asset, "state") != "uploaded" || Text(asset, "url") != AssetUrl(id) ||
                Text(asset, "browser_download_url") != Download + tag + "/" + name ||
                digest == null || digest.Length != 71 || !digest.StartsWith("sha256:", StringComparison.Ordinal) ||
                !digest.Skip(7).All(Uri.IsHexDigit))
                return null;
            found = new(version, tag, name, id, size, digest[7..].ToLowerInvariant());
        }
        return found;
    }

    private static async Task<T> Bounded<T>(int seconds, CancellationToken cancel, Func<CancellationToken, Task<T>> work)
    {
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancel);
        deadline.CancelAfter(TimeSpan.FromSeconds(seconds));
        try { return await work(deadline.Token).ConfigureAwait(false); }
        catch (OperationCanceledException) when (!cancel.IsCancellationRequested)
        { throw new SetupError("GitHub 요청 시간이 초과됐습니다. 잠시 후 다시 시도하세요."); }
        catch (Exception error) when (error is HttpRequestException or IOException or UnauthorizedAccessException or JsonException)
        { throw new SetupError("업데이트를 가져올 수 없습니다. 네트워크와 임시 폴더를 확인하세요."); }
    }

    private static async Task<HttpResponseMessage> Get(HttpClient client, Uri url, bool binary, CancellationToken cancel)
    {
        using var request = new HttpRequestMessage(HttpMethod.Get, url);
        request.Headers.UserAgent.ParseAdd("RedVoice/" + CurrentVersion);
        request.Headers.Accept.ParseAdd(binary ? "application/octet-stream" : "application/vnd.github+json");
        return await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, cancel).ConfigureAwait(false);
    }

    private static async Task<JsonDocument> Metadata(HttpClient client, string suffix, CancellationToken cancel)
    {
        using var response = await Get(client, new Uri(Api + suffix), false, cancel).ConfigureAwait(false);
        if (response.StatusCode != HttpStatusCode.OK)
            throw new SetupError($"GitHub 릴리스를 확인할 수 없습니다 (HTTP {(int)response.StatusCode}).");
        await response.Content.LoadIntoBufferAsync(MaxJson, cancel).ConfigureAwait(false);
        using var stream = await response.Content.ReadAsStreamAsync(cancel).ConfigureAwait(false);
        return await JsonDocument.ParseAsync(stream, new() { MaxDepth = 24, AllowDuplicateProperties = false }, cancel)
            .ConfigureAwait(false);
    }

    internal static Task<VoiceRelease> CheckAsync(CancellationToken cancellationToken = default) =>
        CheckAsync(Client, cancellationToken);

    internal static Task<VoiceRelease> CheckAsync(HttpClient client, CancellationToken cancel) =>
        Bounded(20, cancel, async token =>
        {
            // 일반 Red 릴리스도 게시되는 저장소이므로 최근 100개 중 호환되는 최고 버전을 찾는다.
            using var list = await Metadata(client, "?per_page=100", token).ConfigureAwait(false);
            if (list.RootElement.ValueKind != JsonValueKind.Array || list.RootElement.GetArrayLength() > 100)
                throw new SetupError("GitHub 릴리스 목록의 형식을 확인하세요.");
            return list.RootElement.EnumerateArray().Select(Candidate)
                .Where(r => r != null).MaxBy(r => r.Version);
        });

    internal static Task<string> DownloadAsync(VoiceRelease release, CancellationToken cancellationToken = default) =>
        DownloadAsync(Client, release, cancellationToken);

    internal static Task<string> DownloadAsync(HttpClient client, VoiceRelease release, CancellationToken cancel) =>
        Bounded(300, cancel, async token =>
        {
            // 조회 이후 파일이 교체되거나 릴리스가 철회됐다면 다운로드를 중단한다.
            if (release == null || ParseVersion(release.Tag) == null)
                throw new SetupError("업데이트를 다시 확인하세요.");
            using var metadata = await Metadata(client, "/tags/" + release.Tag, token).ConfigureAwait(false);
            if (Candidate(metadata.RootElement) != release)
                throw new SetupError("GitHub 릴리스가 변경됐습니다. 업데이트를 다시 확인하세요.");

            using var api = await Get(client, new Uri(AssetUrl(release.AssetId)), true, token).ConfigureAwait(false);
            // GitHub가 서명한 파일 주소로 보내는 302 한 번만 허용한다.
            using var redirected = api.StatusCode == HttpStatusCode.Found
                ? await Get(client, AssetLocation(api), true, token).ConfigureAwait(false) : null;
            var file = redirected ?? api;
            if (file.StatusCode != HttpStatusCode.OK)
                throw new SetupError($"릴리스 파일을 받을 수 없습니다 (HTTP {(int)file.StatusCode}).");
            return await Save(file.Content, release, token).ConfigureAwait(false);
        });

    private static Uri AssetLocation(HttpResponseMessage response)
    {
        var url = response.Headers.Location;
        if (url == null || !url.IsAbsoluteUri || !url.IsWellFormedOriginalString() ||
            url.Scheme != "https" || !url.IsDefaultPort || url.UserInfo != "" || url.Fragment != "" ||
            url.Host != "release-assets.githubusercontent.com" ||
            !url.AbsolutePath.StartsWith("/github-production-release-asset/", StringComparison.Ordinal))
            throw new SetupError("허용된 GitHub 릴리스 파일 주소가 아닙니다.");
        return url;
    }

    private static async Task<string> Save(HttpContent content, VoiceRelease release, CancellationToken cancel)
    {
        if (content.Headers.ContentLength is long length && length != release.Size)
            throw new SetupError("다운로드 크기가 릴리스 정보와 일치하지 않습니다.");
        using var input = await content.ReadAsStreamAsync(cancel).ConfigureAwait(false);
        using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        string path = Path.Combine(Path.GetTempPath(), $"RedVoice-{Guid.NewGuid():N}.zip");
        var output = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None, 65536, true);
        try
        {
            using (output)
            {
                byte[] block = new byte[65536];
                long remaining = release.Size;
                int count;
                while ((count = await input.ReadAsync(block, cancel).ConfigureAwait(false)) != 0)
                {
                    remaining -= count;
                    if (remaining < 0) throw new SetupError("릴리스 파일의 크기를 초과했습니다.");
                    hash.AppendData(block, 0, count);
                    await output.WriteAsync(block.AsMemory(0, count), cancel).ConfigureAwait(false);
                }
                if (remaining != 0 || Convert.ToHexStringLower(hash.GetHashAndReset()) != release.Sha256)
                    throw new SetupError("릴리스 파일의 크기 또는 SHA-256이 일치하지 않습니다.");
                cancel.ThrowIfCancellationRequested();
            }
            return path;
        }
        catch
        {
            File.Delete(path);
            throw;
        }
    }
}
