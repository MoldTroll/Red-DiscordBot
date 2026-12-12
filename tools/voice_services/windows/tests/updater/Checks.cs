using System.Diagnostics;
using System.IO.Compression;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace RedVoice.Update;

internal static class Checks
{
    private static void Require(bool ok, string reason)
    {
        if (!ok) throw new InvalidOperationException(reason);
    }

    private static string Hash(string file)
    {
        using var stream = File.OpenRead(file);
        return Convert.ToHexStringLower(SHA256.HashData(stream));
    }

    private sealed class Fixture : IDisposable
    {
        private readonly DirectoryInfo directory = Directory.CreateTempSubdirectory("RedVoice Update ");
        internal readonly Package Target;
        internal readonly Dictionary<string, string> Entries;
        internal string Root => Target.Root;
        internal string Backup => Path.Combine(directory.FullName, "backup");
        internal string Stage => Path.Combine(directory.FullName, "stage");
        internal string Read(string name) => File.ReadAllText(Path.Combine(Root, name));
        internal void Write(string name, string data = "old")
        {
            string path = Path.Combine(Root, name);
            Directory.CreateDirectory(Path.GetDirectoryName(path)!);
            File.WriteAllText(path, data);
        }

        internal Fixture(string role = "TTS", string arch = "x64", string version = "0.10.0")
        {
            string Manifest(string value) => role == "STT"
                ? JsonSerializer.Serialize(new { role, arch, version = value, whisperAbi = 1 })
                : JsonSerializer.Serialize(new { role, arch, version = value });
            Target = new(Path.Combine(directory.FullName, role), Path.Combine(directory.FullName, "bundle.zip"),
                "", role, arch, version);
            Entries = Target.Required().ToDictionary(name => name, _ => "new");
            Entries[Package.Manifest] = Manifest(version);
            Entries[Package.Dependencies] = JsonSerializer.Serialize(new { runtimeTarget = new { name = "test/win-" + arch } });
            Write(Package.Manifest, Manifest("0.0.0"));
            Write("desktop/RedVoice" + role + ".exe");
            Write(Package.Worker + "/RedVoice.Worker.exe");
            Write("voice-settings.json", """{"VOICE_SERVICE_TOKEN_FILE":"secrets/token"}""");
            Write("secrets/token");
            Write("LICENSE");
            if (role == "STT")
            {
                Write("voice-profile.txt", arch == "arm64" ? "SparkCUDA" : "WhisperCppVulkan");
                Write("RedVoiceWhisper.dll");
                Write("ggml-silero-v6.2.0.bin");
                Write("ggml-small.bin");
            }
            else
            {
                Write("voice-profile.txt", "Local");
                Write("characters/example/reference.wav");
                Write("piper-plus/piper-plus.onnx");
            }
        }

        internal Package Bundle()
        {
            using (var archive = new ZipArchive(File.Create(Target.Zip), ZipArchiveMode.Create))
            foreach ((string name, string data) in Entries)
            {
                var entry = archive.CreateEntry(name);
                if (name == "desktop/link.dll") entry.ExternalAttributes = unchecked((int)0xa1ff0000);
                using var stream = entry.Open();
                stream.Write(Encoding.UTF8.GetBytes(data));
            }
            return Target with { Digest = Hash(Target.Zip) };
        }

        internal void Reject(string reason = "ARCHIVE", bool wrongHash = false)
        {
            string stage = Path.Combine(directory.FullName, Guid.NewGuid().ToString("N"));
            try { (wrongHash ? Target : Bundle()).Stage(stage); }
            catch (Refused rejected) when (rejected.Message == reason) { return; }
            catch (JsonException) when (reason == "ARCHIVE") { return; }
            throw new InvalidOperationException("올바르지 않은 설치본을 받아들였습니다.");
        }

        public void Dispose() => directory.Delete(true);
    }

    private static void Invalid()
    {
        using var env = new Fixture();
        foreach (string name in new[]
        {
            "../file", "C:/test", "desktop/../test", @"desktop\..\test", "//test/path", "desktop/CON.dll",
            "desktop/LPT1.dll", "desktop/./x.dll", "desktop/x.dll:data", "desktop/x./y.dll", "desktop/CoreCLR.dll",
            "desktop/coreclr.dll/sub.dll", "desktop/.venv/x.dll", "desktop/key.txt", "voice-settings.json",
            "characters/example/reference.wav", "desktop/link.dll", "desktop/worker/service_tts.py",
            "desktop/worker/other.exe", "desktop/updater/other.exe"
        })
        {
            env.Entries.Add(name, "bad");
            env.Reject();
            env.Entries.Remove(name);
        }
        string manifest = env.Entries[Package.Manifest];
        foreach (string value in new[]
        {
            manifest.Replace("TTS", "STT"), manifest.Replace("x64", "arm64"), manifest.Replace("0.10.0", "1.0.0"),
            manifest.Replace("0.10.0", "0.0.0"), manifest.Replace("{", """{"role":"TTS",""")
        })
        {
            env.Entries[Package.Manifest] = value;
            env.Reject();
        }
        env.Entries[Package.Manifest] = manifest;
        env.Reject(wrongHash: true);
        using var downgrade = new Fixture(version: "0.0.0");
        downgrade.Reject();
        foreach (string item in new[] { "desktop/coreclr.dll", "desktop/updater/RedVoice.Update.exe",
            Package.Worker + "/RedVoice.Worker.exe", Package.Dependencies, Package.Worker + "/qwen.dll",
            Package.Worker + "/onnxruntime.dll", Package.Worker + "/ggml-LICENSE.txt" })
        {
            string original = env.Entries[item];
            env.Entries.Remove(item);
            env.Reject();
            env.Entries.Add(item, original);
        }
        string deps = env.Entries[Package.Dependencies];
        env.Entries[Package.Dependencies] = deps.Replace("win-x64", "win-arm64");
        env.Reject();
        env.Entries[Package.Dependencies] = deps;
        env.Write("desktop/photo.png", "mine");
        env.Reject("INSTALL");
        Require(env.Read("desktop/photo.png") == "mine", "개인 파일 손상");
        using var stt = new Fixture("STT");
        string valid = stt.Entries[Package.Manifest];
        stt.Entries[Package.Manifest] = valid.Replace("whisperAbi", "unknown");
        stt.Reject("ABI");
        stt.Entries[Package.Manifest] = valid;
        foreach (string key in new[] { "VOICE_SERVICE_TOKEN_FILE", "STT_MODEL", "STT_ALTERNATE_MODEL", "STT_WHISPER_CPP_DIR" })
        {
            stt.Write("voice-settings.json", JsonSerializer.Serialize(new Dictionary<string, string> { [key] = "desktop/coreclr.dll" }));
            stt.Reject("INSTALL");
        }
        stt.Write("voice-settings.json", "{}");
        string? previous = Environment.GetEnvironmentVariable("CLOVA_CLIENT_ID_FILE");
        try
        {
            Environment.SetEnvironmentVariable("CLOVA_CLIENT_ID_FILE", "secrets/../LICENSE");
            stt.Reject("INSTALL");
        }
        finally { Environment.SetEnvironmentVariable("CLOVA_CLIENT_ID_FILE", previous); }
    }

    private sealed class Mock(Fixture env, string failure) : Tray(env.Root, env.Target.Role)
    {
        internal int Starts, CheckCount;
        internal override bool Started => Starts != 0;
        internal override bool Running => false;
        internal override int Command(string flag)
        {
            if (flag == "--check")
            {
                CheckCount++;
                return failure == "check" ? 1 : 0;
            }
            Checks.Require(flag == "--update-stop" && env.Read("desktop/RedVoiceTTS.exe") == "old" &&
                env.Read(Package.Worker + "/RedVoice.Worker.exe") == "new", "워커 종료 확인 순서 오류");
            return failure == "unconfirmed" ? 1 : 0;
        }
        internal override void Start()
        {
            if (++Starts == 1 && failure is "start" or "broken" or "unconfirmed")
                throw new InvalidOperationException();
        }
        internal override void Stop()
        {
            if (Started && failure is "broken" or "unconfirmed") throw new InvalidOperationException();
        }
    }

    private static void Apply(string role, string failure = "")
    {
        using var env = new Fixture(role);
        if (failure is "broken" or "unconfirmed") env.Write("scheduled.mode");
        using var tray = new Mock(env, failure);
        string[] files = env.Bundle().Stage(env.Stage);
        if (failure == "move") File.Delete(Path.Combine(env.Stage, "LICENSE"));
        string result;
        try { result = Install.Apply(env.Root, env.Stage, env.Backup, files, tray); }
        catch (InvalidOperationException) when (failure == "unconfirmed")
        {
            Require(tray.Starts == 1 && env.Read(Package.Worker + "/RedVoice.Worker.exe") == "new" &&
                File.ReadAllText(Path.Combine(env.Backup, Package.Worker, "RedVoice.Worker.exe")) == "old",
                "종료 미확인 상태에서 워커 또는 백업 변경");
            return;
        }
        Require(result == (failure == "" ? "ok" : "rollback"), "설치 또는 복구 결과 오류");
        string expected = failure == "" ? "new" : "old";
        Require(env.Read("desktop/RedVoice" + role + ".exe") == expected && env.Read("LICENSE") == expected &&
            env.Read(Package.Worker + "/RedVoice.Worker.exe") == expected, "실행 파일 일부만 교체됨");
        Require(tray.CheckCount == (tray.Scheduled || failure == "move" ? 0 : 1), "예약 작업 검사 오류");
        Require(env.Read("secrets/token") == "old", "인증 파일 손상");
        if (role == "STT")
            Require(env.Read("RedVoiceWhisper.dll") == "old" && env.Read("ggml-silero-v6.2.0.bin") == "old" &&
                env.Read("ggml-small.bin") == "old" && !File.Exists(Path.Combine(env.Root, "RedVoiceWhisper-x64.dll")),
                "네이티브 어댑터 또는 모델 손상");
        else Require(env.Read("characters/example/reference.wav") == "old" && env.Read("piper-plus/piper-plus.onnx") == "old",
            "캐릭터 또는 모델 손상");
    }

    private static async Task Handshake(string executable)
    {
        using var env = new Fixture(arch: RuntimeInformation.ProcessArchitecture.ToString().ToLowerInvariant());
        var target = env.Bundle();
        string helper = Path.Combine(env.Root, ".voice-updater-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(helper);
        string copy = Path.Combine(helper, "RedVoice.Update.exe");
        File.Copy(executable, copy);
        Process Launch() => Process.Start(new ProcessStartInfo(copy)
        {
            WorkingDirectory = env.Root, UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardInput = true, RedirectStandardOutput = true,
            ArgumentList = { "--zip", target.Zip, "--sha256", target.Digest, "--version", target.Version,
                "--role", target.Role, "--arch", target.Arch, "--pid", Environment.ProcessId.ToString() }
        })!;
        async Task Busy()
        {
            using var process = Launch();
            await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(20));
            Require(process.ExitCode == 1 && process.StandardOutput.ReadLine() == "FAILED:BUSY", "동시 설치 잠금 오류");
        }

        string settings = Path.Combine(env.Root, "voice-settings.json.lock");
        string installation = Path.Combine(env.Root, ".install-redvoice.lock");
        using (File.Create(settings)) await Busy();
        File.Delete(settings);
        using var first = Launch();
        try
        {
            Require(await first.StandardOutput.ReadLineAsync().WaitAsync(TimeSpan.FromSeconds(20)) == "READY" &&
                File.Exists(settings) && File.Exists(installation), "승인 대기 중 잠금 누락");
            await Busy();
        }
        finally
        {
            first.StandardInput.WriteLine("CANCEL");
            first.StandardInput.Close();
            await first.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(20));
        }
        Require(!File.Exists(settings) && !File.Exists(installation) && env.Read("desktop/RedVoiceTTS.exe") == "old" &&
            !File.Exists(Path.Combine(env.Root, ".voice-update-result")), "취소 뒤 잠금 또는 파일 변경");
    }

    private static async Task Main(string[] args)
    {
        if (args is ["--package", var zip, var role, var arch, var version])
        {
            using var env = new Fixture(role, arch, version);
            (env.Target with { Zip = Path.GetFullPath(zip), Digest = Hash(zip) }).Stage(env.Stage);
            string notice = File.ReadAllText(Path.Combine(env.Stage, "desktop/THIRD-PARTY-NOTICES.html"));
            foreach (string package in new[] { "Microsoft.ML.OnnxRuntime", "Microsoft.NETCore.App.Runtime",
                     "Microsoft.AspNetCore.App.Runtime", "ModelContextProtocol.Core" })
                Require(notice.Contains(package, StringComparison.OrdinalIgnoreCase), "배포 고지 누락 " + package);
            if (role == "TTS")
            {
                var dll = File.ReadAllBytes(Path.Combine(env.Stage, "desktop/worker/qwen.dll"));
                string local = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile).Replace('\\', '/');
                foreach (Encoding encoding in new[] { Encoding.UTF8, Encoding.Unicode })
                    Require(local.Length > 0 && !encoding.GetString(dll).Replace('\\', '/')
                        .Contains(local, StringComparison.OrdinalIgnoreCase), "Qwen DLL에 로컬 경로 포함");
            }
            Console.WriteLine($"{role} {arch} {version} 설치 파일 검사 통과");
            return;
        }
        if (args.Length != 1) throw new ArgumentException("게시된 RedVoice.Update.exe 경로를 지정하세요.");
        Invalid();
        Apply("STT");
        foreach (string failure in new[] { "", "move", "check", "start", "broken", "unconfirmed" }) Apply("TTS", failure);
        await Handshake(args[0]);
        Console.WriteLine("설치 파일 검증·보호·복구와 실제 도우미 잠금 및 취소 검사 통과");
    }
}
