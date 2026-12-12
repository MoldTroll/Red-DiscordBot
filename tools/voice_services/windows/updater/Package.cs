using System.IO.Compression;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace RedVoice.Update;

internal sealed class Refused(string reason = "INSTALL") : Exception(reason);

internal sealed record Package(string Root, string Zip, string Digest, string Role, string Arch, string Version)
{
    internal const string Manifest = "desktop/voice-release.json";
    internal const string Worker = "desktop/worker";
    internal const string Dependencies = Worker + "/RedVoice.Worker.deps.json";
    private const long MaxArchive = 400L * 1024 * 1024;
    private const long MaxExpanded = 1024L * 1024 * 1024;

    internal static void Plain(string path, bool directory = false)
    {
        var attributes = File.GetAttributes(path);
        if (attributes.HasFlag(FileAttributes.ReparsePoint) ||
            attributes.HasFlag(FileAttributes.Directory) != directory)
            throw new Refused();
    }

    internal static void NoLinks(string path)
    {
        if (path.StartsWith(@"\\", StringComparison.Ordinal)) throw new Refused();
        for (string? part = path; part != null; part = Path.GetDirectoryName(part))
            if (Path.Exists(part) && File.GetAttributes(part).HasFlag(FileAttributes.ReparsePoint))
                throw new Refused();
    }

    private static string Read(string path)
    {
        Plain(path);
        using var file = File.OpenRead(path);
        if (file.Length > 65536) throw new Refused();
        using var input = new StreamReader(file);
        return input.ReadToEnd().Trim();
    }

    private Version ReadVersion(string directory)
    {
        using var json = JsonDocument.Parse(Read(Path.Combine(directory, Manifest)),
            new JsonDocumentOptions { AllowDuplicateProperties = false });
        var data = json.RootElement;
        if (data.ValueKind != JsonValueKind.Object ||
            !data.TryGetProperty("role", out var role) || role.ValueKind != JsonValueKind.String || !role.ValueEquals(Role) ||
            !data.TryGetProperty("arch", out var arch) || arch.ValueKind != JsonValueKind.String || !arch.ValueEquals(Arch) ||
            !data.TryGetProperty("version", out var version) || version.ValueKind != JsonValueKind.String ||
            !System.Version.TryParse(version.GetString(), out var value) || !version.ValueEquals(value.ToString()) ||
            value.Major > 65534 || value.Minor > 65534 || value.Build is < 0 or > 65534 || value.Revision != -1)
            throw new Refused("ARCHIVE");
        // 설치된 어댑터와 VAD 파일을 그대로 사용하므로 새 워커의 호환 선언을 확인한다.
        if (Role == "STT" && (!data.TryGetProperty("whisperAbi", out var abi) ||
            abi.ValueKind != JsonValueKind.Number || !abi.TryGetInt32(out int revision) || revision != 1))
            throw new Refused("ABI");
        if (data.EnumerateObject().Count() != (Role == "STT" ? 4 : 3)) throw new Refused("ARCHIVE");
        return value;
    }

    internal string[] Required()
    {
        string app = "desktop/RedVoice" + Role;
        return [
            app + ".exe", app + ".dll", app + ".pri", app + ".deps.json", app + ".runtimeconfig.json",
            "desktop/" + Role + ".ico", "desktop/App.xbf", "desktop/coreclr.dll", "desktop/hostfxr.dll",
            "desktop/Microsoft.WinUI.dll", "desktop/Microsoft.ui.xaml.dll", Manifest,
            "desktop/updater/RedVoice.Update.exe", Worker + "/RedVoice.Worker.exe",
            Worker + "/RedVoice.Worker.dll", Dependencies,
            Worker + "/RedVoice.Worker.runtimeconfig.json", Worker + "/coreclr.dll", Worker + "/hostfxr.dll",
            "Install-VoiceTray.ps1", "LICENSE", "WINDOWS.md", $"README-{Role.ToLowerInvariant()}.md",
            .. Role == "STT"
                ? new[] { $"RedVoiceWhisper-{Arch}.dll", "ggml-silero-v6.2.0.bin", "silero-vad.psd1",
                          "whisper-LICENSE.txt", "silero-LICENSE.txt" }
                : new[] { "Prepare-Piper.ps1", "Prepare-Qwen.ps1", "README-qwen.md",
                          Worker + "/qwen.dll", Worker + "/qwen-LICENSE.txt", Worker + "/ggml-LICENSE.txt",
                          Worker + "/onnxruntime.dll", Worker + "/Microsoft.ML.OnnxRuntime.dll" }
        ];
    }

    private static bool DesktopFile(string name) =>
        name is "desktop/createdump.exe" or "desktop/RestartAgent.exe" or Worker + "/createdump.exe" or
            Worker + "/RedVoice.Worker.staticwebassets.endpoints.json" ||
        Path.GetExtension(name).ToLowerInvariant() is ".dll" or ".pri" or ".html" or ".mui" or ".png" or ".winmd" or ".xbf";

    private static void CheckPath(ZipArchiveEntry entry, Dictionary<string, (string, bool)> paths,
        HashSet<string> seen, HashSet<string> required)
    {
        string name = entry.FullName;
        bool directory = name.EndsWith('/');
        int kind = (entry.ExternalAttributes >> 16) & 0xf000;
        if (name.Length > 240 || !seen.Add(name) || entry.IsEncrypted ||
            (entry.ExternalAttributes & (int)FileAttributes.ReparsePoint) != 0 ||
            kind != 0 && kind != (directory ? 0x4000 : 0x8000) ||
            directory && (entry.Length != 0 || !name.StartsWith("desktop/", StringComparison.Ordinal)))
            throw new Refused("ARCHIVE");
        string[] parts = (directory ? name[..^1] : name).Split('/');
        string prefix = "";
        for (int i = 0; i < parts.Length; i++)
        {
            string part = parts[i];
            if (!Regex.IsMatch(part, @"\A[A-Za-z0-9_+-][A-Za-z0-9_.+-]*\z") || part.EndsWith('.') ||
                Regex.IsMatch(part.Split('.')[0].ToUpperInvariant(), @"\A(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])\z"))
                throw new Refused("ARCHIVE");
            prefix = i == 0 ? part : prefix + "/" + part;
            // Windows 파일명 대소문자 충돌과 파일·폴더가 같은 경로를 쓰는 ZIP을 거부한다.
            var identity = (prefix, directory || i < parts.Length - 1);
            if (!paths.TryAdd(prefix, identity) && paths[prefix] != identity) throw new Refused("ARCHIVE");
        }
        if (directory) return;
        if (required.Remove(name))
        {
            if (entry.Length == 0) throw new Refused("ARCHIVE");
        }
        else if (!name.StartsWith("desktop/", StringComparison.Ordinal) || !DesktopFile(name))
            throw new Refused("ARCHIVE");
    }

    private void Extract(string stage)
    {
        // 같은 읽기 전용 핸들에서 해시를 검사하고 압축을 풀어 중간에 다른 파일을 열지 않는다.
        using var input = File.OpenRead(Zip);
        if (input.Length > MaxArchive ||
            !Convert.ToHexStringLower(SHA256.HashData(input)).Equals(Digest, StringComparison.OrdinalIgnoreCase))
            throw new Refused("ARCHIVE");
        input.Position = 0;
        using var archive = new ZipArchive(input);
        if (archive.Entries.Count > 4096) throw new Refused("ARCHIVE");
        long remaining = MaxExpanded;
        var required = Required().ToHashSet(StringComparer.Ordinal);
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var paths = new Dictionary<string, (string, bool)>(StringComparer.OrdinalIgnoreCase);
        foreach (var entry in archive.Entries)
        {
            if (entry.Length < 0 || entry.Length > remaining) throw new Refused("ARCHIVE");
            remaining -= entry.Length;
            CheckPath(entry, paths, seen, required);
        }
        if (required.Count != 0) throw new Refused("ARCHIVE");
        byte[] block = new byte[65536];
        foreach (var entry in archive.Entries)
        {
            string name = entry.FullName;
            // 설치 스크립트와 네이티브 자산은 압축에서 실행하거나 설치본에 덮어쓰지 않는다.
            if (name.EndsWith('/') || !(name.StartsWith("desktop/", StringComparison.Ordinal) ||
                name.EndsWith(".md", StringComparison.Ordinal) || name == "LICENSE")) continue;
            string target = Path.Combine(stage, name);
            Directory.CreateDirectory(Path.GetDirectoryName(target)!);
            using var source = entry.Open();
            using var file = File.Open(target, FileMode.CreateNew, FileAccess.Write, FileShare.None);
            int count;
            while ((count = source.Read(block)) > 0)
            {
                if (count > entry.Length - file.Position) throw new Refused("ARCHIVE");
                file.Write(block, 0, count);
            }
            if (file.Position != entry.Length) throw new Refused("ARCHIVE");
        }
    }

    private void CheckWorker(string stage)
    {
        // 트레이의 아키텍처와 배포 ZIP의 실제 워커 런타임이 일치해야 한다.
        using var stream = File.OpenRead(Path.Combine(stage, Dependencies));
        if (stream.Length > 4 * 1024 * 1024) throw new Refused("ARCHIVE");
        using var deps = JsonDocument.Parse(stream, new() { AllowDuplicateProperties = false });
        if (deps.RootElement.ValueKind != JsonValueKind.Object ||
            !deps.RootElement.TryGetProperty("runtimeTarget", out var target) || target.ValueKind != JsonValueKind.Object ||
            !target.TryGetProperty("name", out var name) || name.ValueKind != JsonValueKind.String ||
            !name.GetString()!.EndsWith("/win-" + Arch, StringComparison.Ordinal))
            throw new Refused("ARCHIVE");
    }

    private void ProtectData(IEnumerable<string> files)
    {
        string config = Path.Combine(Root, "voice-settings.json");
        using var saved = JsonDocument.Parse(Path.Exists(config) ? Read(config) : "{}",
            new JsonDocumentOptions { AllowDuplicateProperties = false });
        var replaced = files.Append(".voice-update-result")
            .Select(name => Path.GetFullPath(name, Root)).ToHashSet(StringComparer.OrdinalIgnoreCase);
        string desktop = Path.Combine(Root, "desktop");
        foreach (string key in new[] { "VOICE_SERVICE_TOKEN_FILE", "CLOVA_CLIENT_ID_FILE", "CLOVA_CLIENT_SECRET_FILE",
            "STT_MODEL", "STT_ALTERNATE_MODEL", "STT_WHISPER_CPP_DIR", "HF_HOME" })
        foreach (string? value in new[] { saved.RootElement.TryGetProperty(key, out var stored) ? stored.GetString() : null,
            Environment.GetEnvironmentVariable(key) })
        {
            if (string.IsNullOrEmpty(value)) continue;
            var path = Path.GetFullPath(value, Root);
            NoLinks(path);
            if (replaced.Contains(path) || path.Equals(desktop, StringComparison.OrdinalIgnoreCase) ||
                path.StartsWith(desktop + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                throw new Refused();
        }
    }

    private static void CheckTree(string current, string staged)
    {
        Plain(current, true);
        foreach (string path in Directory.EnumerateFileSystemEntries(current))
        {
            string next = Path.Combine(staged, Path.GetFileName(path));
            if (Directory.Exists(path)) CheckTree(path, next);
            else
            {
                Plain(path);
                // 배포본에 없는 사용자의 추가 파일을 삭제하지 않는다.
                if (!File.Exists(next)) throw new Refused();
            }
        }
    }

    internal string[] Stage(string stage)
    {
        string desktop = Path.Combine(Root, "desktop");
        Plain(desktop, true);
        var current = ReadVersion(Root);
        string profile = Read(Path.Combine(Root, "voice-profile.txt")).ToLowerInvariant();
        if (Role == "STT")
        {
            if (profile is not ("cpu" or "cuda" or "whispercppcpu" or "whispercppvulkan" or "sparkcuda") ||
                profile == "sparkcuda" && Arch != "arm64" || profile == "whispercppvulkan" && Arch != "x64")
                throw new Refused();
            Plain(Path.Combine(Root, "RedVoiceWhisper.dll"));
            Plain(Path.Combine(Root, "ggml-silero-v6.2.0.bin"));
        }
        else if (profile is not ("local" or "clova" or "piper")) throw new Refused();
        Extract(stage);
        var next = ReadVersion(stage);
        if (next <= current || next.ToString() != Version) throw new Refused("ARCHIVE");
        CheckWorker(stage);
        var files = Directory.GetFiles(stage).Select(path => Path.GetFileName(path)).Order().ToArray();
        ProtectData(files);
        string incoming = Path.Combine(stage, "desktop");
        CheckTree(desktop, incoming);
        foreach (string name in files.Append(".voice-update-result"))
        {
            string target = Path.Combine(Root, name);
            if (Path.Exists(target)) Plain(target);
        }
        // 역순으로 복원할 때 트레이를 먼저 되돌리고 워커는 종료를 확인한 뒤 마지막에 바꾼다.
        return [Worker, .. files, .. Directory.EnumerateFileSystemEntries(incoming)
            .Select(path => "desktop/" + Path.GetFileName(path)).Where(path => path != Worker).Order()];
    }
}
