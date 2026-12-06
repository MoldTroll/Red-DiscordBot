using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text.Json;

namespace RedVoiceTray;

internal sealed record Snapshot(string Revision, Dictionary<string, string> Values);
internal sealed record SttOption(string Backend, string Device, string Label);

internal static class Settings
{
    internal static readonly string[] Speakers = ["vara", "vmikyung", "vdain", "vyuna", "vgoeun", "vdaeseong"];
    internal static readonly string[] QwenSpeakers = [
        "Sohee", "Vivian", "Serena", "Uncle_Fu", "Dylan", "Eric", "Ryan", "Aiden", "Ono_Anna"
    ];
    internal static readonly string[] PiperSpeakers = ["nangdok", "seungwoo", "joyjjang", "seungchul", "소라", "지우"];
    internal static readonly string[] ComputeTypes = [
        "int8", "float16", "float32", "auto", "default", "int16", "bfloat16",
        "int8_float16", "int8_float32", "int8_bfloat16"
    ];
    private const int SizeLimit = 65536;
    internal const string VulkanDirectory = "vulkan";
    internal const string VulkanModel = @"vulkan\ggml-small.bin";
    private static bool Stt => Tray.Role == "STT";
    internal static IEnumerable<string> Keys => Defaults(Stt ? "cpu" : "clova").Keys;
    internal static bool SupportsQwen => !Stt && Profile() == "local";
    internal static bool SupportsPiper => !Stt && Profile() is "local" or "piper";
    internal static bool PiperReady
    {
        get
        {
            // 설정 창에서는 설치 여부만 확인한다. 모델 검증과 로드는 워커가 담당한다.
            string[] files = [
                "piper_plus.py", ".venv/Lib/site-packages/numpy/__init__.py",
                ".venv/Lib/site-packages/onnxruntime/__init__.py", "piper-plus/piper-plus.onnx",
                "piper-plus/piper-plus.onnx.json", "piper-plus/emotion/emotion_resonance.json"
            ];
            return Array.TrueForAll(files, name =>
            {
                var file = new FileInfo(Path.Combine(Tray.DirectoryPath, name));
                return file.Exists && file.Length > 0;
            });
        }
    }
    private static string ConfigPath => Path.Combine(Tray.DirectoryPath, "voice-settings.json");

    private static string Profile()
    {
        string path = Path.Combine(Tray.DirectoryPath, "voice-profile.txt");
        if (!File.Exists(path)) return Stt ? "cpu" : "clova";
        string profile = File.ReadAllText(path).Trim().ToLowerInvariant();
        if (Stt ? profile is "cpu" or "cuda" or "whispercppcpu" or "whispercppvulkan" or "sparkcuda"
            : profile is "clova" or "local" or "piper")
            return profile;
        throw new SetupError("설치 폴더의 voice-profile.txt를 확인하세요.");
    }

    private static Dictionary<string, string> Defaults(string profile)
    {
        var values = new Dictionary<string, string>
        {
            ["VOICE_HOST"] = "127.0.0.1",
            ["VOICE_PORT"] = Tray.DefaultPort.ToString(CultureInfo.InvariantCulture),
            ["VOICE_SERVICE_TOKEN_FILE"] = ""
        };
        if (Stt)
        {
            values["STT_BACKEND"] = profile is "cpu" or "cuda" ? "faster-whisper" : "whisper.cpp";
            values["STT_DEVICE"] = profile switch
            {
                "cuda" or "sparkcuda" => "cuda",
                "whispercppvulkan" => "vulkan",
                _ => "cpu"
            };
            values["STT_MODEL"] = profile == "whispercppvulkan" ? VulkanModel : "";
            values["STT_ALTERNATE_MODEL"] = "";
            values["STT_COMPUTE_TYPE"] = "";
            values["STT_CPU_THREADS"] = "2";
            values["STT_MAX_CONCURRENCY"] = "1";
            values["STT_MAX_SECONDS"] = "30";
            values["STT_WHISPER_CPP_DIR"] = profile == "whispercppvulkan" ? VulkanDirectory : "";
        }
        else
        {
            values["TTS_BACKEND"] = profile == "local" ? "qwen" : profile;
            values["TTS_MAX_REQUESTS_PER_MINUTE"] = "30";
            values["TTS_TIMEOUT_SECONDS"] = "60";
            values["TTS_QWEN_SPEAKER"] = "Sohee";
            values["TTS_QWEN_CHARACTER"] = "";
            values["TTS_PIPER_SPEAKER"] = "nangdok";
            values["CLOVA_SPEAKER"] = "vara";
            values["CLOVA_CLIENT_ID_FILE"] = "";
            values["CLOVA_CLIENT_SECRET_FILE"] = "";
            values["HF_HOME"] = "";
            values["HF_HUB_OFFLINE"] = "0";
        }
        return values;
    }

    private static byte[] ReadFile(string path)
    {
        using var stream = File.Open(path, FileMode.Open, FileAccess.Read, FileShare.Read | FileShare.Delete);
        if (stream.Length is 0 or > SizeLimit)
            throw new SetupError("설정 파일은 64 KiB 이내의 JSON 객체여야 합니다.");
        byte[] bytes = new byte[stream.Length];
        stream.ReadExactly(bytes);
        return bytes;
    }

    private static byte[] ReadConfig()
    {
        try { return ReadFile(ConfigPath); }
        catch (FileNotFoundException) { return []; }
    }

    private static string Revision(byte[] bytes) => Convert.ToHexStringLower(SHA256.HashData(bytes));

    private static Dictionary<string, string> Parse(byte[] bytes)
    {
        try
        {
            using var doc = JsonDocument.Parse(new MemoryStream(bytes));
            var result = new Dictionary<string, string>();
            foreach (var field in doc.RootElement.EnumerateObject())
            {
                if (field.Value.ValueKind != JsonValueKind.String || !result.TryAdd(field.Name, field.Value.GetString()!))
                    throw new SetupError("설정값은 문자열로 지정하고 각 항목은 한 번만 입력하세요.");
            }
            return result;
        }
        catch (Exception ex) when (ex is JsonException or InvalidOperationException)
        {
            throw new SetupError("설정 파일의 JSON 형식을 확인하세요.");
        }
    }

    internal static Dictionary<string, string> LoadPatch(string path) => Parse(ReadFile(path));

    private static void Merge(Dictionary<string, string> values, IReadOnlyDictionary<string, string> patch)
    {
        foreach (var (key, value) in patch)
        {
            if (!values.ContainsKey(key)) throw new SetupError("이 역할에서 지원하지 않는 설정 항목입니다.");
            values[key] = value;
        }
    }

    private static Snapshot Effective(string revision, Dictionary<string, string> stored)
    {
        var values = Defaults(Profile());
        foreach (string key in values.Keys)
            if (key != "STT_ALTERNATE_MODEL")
                values[key] = Environment.GetEnvironmentVariable(key) ?? values[key];
        Merge(values, stored);
        if (Stt && values["STT_BACKEND"] == "faster-whisper" && values["STT_COMPUTE_TYPE"] == "")
            values["STT_COMPUTE_TYPE"] = FasterComputeType(values["STT_DEVICE"], "");
        return new Snapshot(revision, values);
    }

    internal static Snapshot Read(Snapshot previous = null)
    {
        byte[] bytes = ReadConfig();
        string revision = Revision(bytes);
        if (previous?.Revision == revision) return previous;
        return Effective(revision, bytes.Length == 0 ? new() : Parse(bytes));
    }

    internal static Snapshot Apply(string expectedRevision, IReadOnlyDictionary<string, string> patch)
    {
        const string conflict = "다른 창에서 설정이 변경되었습니다. 최신 설정을 다시 읽은 뒤 저장하세요.";
        // 잠금 파일은 프로세스가 중단돼도 핸들이 닫히면 제거된다.
        using var gate = new FileStream(ConfigPath + ".lock", FileMode.CreateNew, FileAccess.Write,
            FileShare.None, 4096, FileOptions.DeleteOnClose);
        if (Tray.InstallLocked) throw new SetupError("앱 설치나 업데이트가 끝난 뒤 다시 저장하세요.");
        byte[] before = ReadConfig();
        if (Revision(before) != expectedRevision) throw new SetupError(conflict);
        var stored = before.Length == 0 ? new Dictionary<string, string>() : Parse(before);
        if (Stt && (patch.ContainsKey("STT_BACKEND") || patch.ContainsKey("STT_DEVICE")))
        {
            var prior = Effective(expectedRevision, stored).Values;
            string backend = patch.GetValueOrDefault("STT_BACKEND", prior["STT_BACKEND"]);
            if (backend != prior["STT_BACKEND"]) SwapModels(stored, backend);
            if (backend == "faster-whisper" && patch.TryGetValue("STT_DEVICE", out string device) &&
                device != prior["STT_DEVICE"] && !patch.ContainsKey("STT_COMPUTE_TYPE"))
            {
                string previous = prior["STT_COMPUTE_TYPE"];
                string next = FasterComputeType(device, previous);
                if (previous != "" && next != previous) stored["STT_COMPUTE_TYPE"] = next;
            }
        }
        foreach (var (key, value) in patch) stored[key] = value;
        // 비활성 정밀도도 CPU 복귀에 사용한다. 기존 파일의 잘못된 값은 복귀할 때 정정한다.
        if (Stt && stored.TryGetValue("STT_COMPUTE_TYPE", out string precision) &&
            precision != "" && !ComputeTypes.Contains(precision))
            throw new SetupError("CTranslate2 연산 형식을 확인하세요.");
        // 작업과 트레이가 서로 다른 환경을 상속할 수 있다. 상속값은 검증에만 사용한다.
        var current = Effective(expectedRevision, stored);
        Validate(current);
        if (patch.Count == 0) return current;
        // 로컬 합성 엔진은 CLOVA 파일을 읽지 않는다. 저장할 때만 비활성 필드에 원문이 섞이지 않았는지 확인한다.
        if (!Stt && current.Values["TTS_BACKEND"] != "clova")
        {
            foreach (string field in new[] { "CLOVA_CLIENT_ID_FILE", "CLOVA_CLIENT_SECRET_FILE" })
                if (stored.TryGetValue(field, out string value) && value != "" && !File.Exists(LocalPath(field, value)))
                    throw new SetupError($"{field}에 파일 경로를 지정하거나 비워 두세요.");
        }

        byte[] data = JsonSerializer.SerializeToUtf8Bytes(stored, new JsonSerializerOptions { WriteIndented = true });
        if (data.Length > SizeLimit) throw new SetupError("설정 파일은 64 KiB까지 저장할 수 있습니다.");

        string pending = ConfigPath + "." + Guid.NewGuid().ToString("N");
        try
        {
            using (var file = File.Open(pending, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                file.Write(data);
                file.Flush(true);
            }
            byte[] original = ReadConfig();
            if (Revision(original) != expectedRevision) throw new SetupError(conflict);
            if (original.Length == 0) File.Move(pending, ConfigPath);
            else File.Replace(pending, ConfigPath, null);
        }
        finally { File.Delete(pending); }
        return current with { Revision = Revision(data) };
    }

    internal static IPAddress BindAddress(string host)
    {
        try
        {
            if (!string.IsNullOrWhiteSpace(host)) return Worker.BindAddress(host);
        }
        catch (SetupError) { }
        throw new SetupError("수신 주소에 localhost 또는 이 컴퓨터의 IP 주소를 지정하세요.");
    }

    private static string LocalPath(string key, string value)
    {
        if (string.IsNullOrWhiteSpace(value))
            throw new SetupError(key switch
            {
                "VOICE_SERVICE_TOKEN_FILE" => "연결 및 인증에서 서비스 토큰 파일을 선택하세요.",
                "STT_MODEL" => "음성 인식에서 한국어 모델을 선택하세요.",
                "CLOVA_CLIENT_ID_FILE" => "음성 합성에서 CLOVA 클라이언트 ID 파일을 선택하세요.",
                "CLOVA_CLIENT_SECRET_FILE" => "음성 합성에서 CLOVA 시크릿 파일을 선택하세요.",
                _ => $"{key} 경로를 지정하세요."
            });
        string full = Path.GetFullPath(value, Tray.DirectoryPath);
        if (full.StartsWith(@"\\") || full.IndexOf(':', 2) >= 0)
            throw new SetupError($"{key}에 로컬 경로를 지정하세요.");
        return full;
    }

    private static string Credential(Snapshot snapshot, string key, int limit)
    {
        if (Environment.GetEnvironmentVariable(key) != null)
            throw new SetupError($"{key} 환경 변수를 해제한 뒤 트레이를 다시 실행하세요.");
        string field = key + "_FILE";
        string path = LocalPath(field, snapshot.Values[field]);
        try { return Worker.ServiceToken(Tray.DirectoryPath, path, limit); }
        catch (SetupError)
        {
            throw new SetupError($"{field} 파일에는 공백 없는 ASCII 값 한 줄이 필요합니다 (최대 {limit}바이트).");
        }
    }

    internal static string ServiceToken(Snapshot snapshot) =>
        Credential(snapshot, "VOICE_SERVICE_TOKEN", Stt ? 8183 : 4096);

    private static string Bridge(string profile) => Path.Combine(Tray.DirectoryPath,
        profile == "sparkcuda" ? "RedVoiceWhisper-arm64.dll" : "RedVoiceWhisper.dll");

    internal static SttOption[] SttOptions() => SttOptions(Profile());

    internal static string FasterComputeType(string device, string previous)
    {
        if (!ComputeTypes.Contains(previous)) return device == "cuda" ? "float16" : "int8";
        // CUDA의 FP16만 CPU 기본값으로 바꾼다. BF16은 별개의 연산 형식이다.
        return device == "cpu" && previous is ("float16" or "int8_float16") ? "int8" : previous;
    }

    private static SttOption[] SttOptions(string profile)
    {
        var vulkan = new SttOption("whisper.cpp", "vulkan", "whisper.cpp · Vulkan0 (Radeon 등)");
        if (profile == "whispercppvulkan") return [vulkan];
        if (profile == "whispercppcpu") return [new("whisper.cpp", "cpu", "whisper.cpp · CPU")];
        if (profile == "sparkcuda") return [new("whisper.cpp", "cuda", "whisper.cpp · NVIDIA CUDA")];
        SttOption[] options = [
            new("faster-whisper", "cpu", "faster-whisper · CPU"),
            new("faster-whisper", "cuda", "faster-whisper · NVIDIA CUDA")
        ];
        if (RuntimeInformation.ProcessArchitecture == Architecture.X64 && File.Exists(Bridge(profile)) &&
            File.Exists(Path.Combine(Tray.DirectoryPath, "whisper_cpp_backend.py")))
            return [..options, vulkan];
        return options;
    }

    // 설정 창에서는 편집본만 교환한다. 저장 시에는 잠금 안에서 저장된 경로만 교환한다.
    internal static void SwapModels(Dictionary<string, string> values, string backend)
    {
        values.Remove("STT_MODEL", out string previous);
        values.Remove("STT_ALTERNATE_MODEL", out string next);
        if (previous != null) values["STT_ALTERNATE_MODEL"] = previous;
        if (backend == "whisper.cpp")
        {
            if (string.IsNullOrEmpty(next)) next = VulkanModel;
            if (string.IsNullOrEmpty(values.GetValueOrDefault("STT_WHISPER_CPP_DIR") ??
                Environment.GetEnvironmentVariable("STT_WHISPER_CPP_DIR")))
                values["STT_WHISPER_CPP_DIR"] = VulkanDirectory;
        }
        if (next != null) values["STT_MODEL"] = next;
    }

    internal static void Validate(Snapshot snapshot)
    {
        var values = snapshot.Values;
        string profile = Profile();
        var defaults = Defaults(profile);
        if (values.Count != defaults.Count) throw new SetupError("설정 항목을 확인하세요.");
        foreach (var (key, value) in values)
        {
            if (!defaults.ContainsKey(key) || value == null || value.IndexOfAny(['\0', '\r', '\n']) >= 0)
                throw new SetupError("설정 항목과 값을 확인하세요.");
        }

        int Positive(string key, int maximum = int.MaxValue)
        {
            if (!int.TryParse(values[key], NumberStyles.None, CultureInfo.InvariantCulture, out int n) ||
                n < 1 || n > maximum)
                throw new SetupError($"{key}에 1부터 {maximum}까지의 정수를 지정하세요.");
            return n;
        }

        int port = Positive("VOICE_PORT", 65535);
        if (Tray.Scheduled && (values["VOICE_HOST"] != "127.0.0.1" || port != Tray.DefaultPort))
            throw new SetupError($"부팅 작업의 수신 주소는 127.0.0.1:{Tray.DefaultPort}로 고정되어 있습니다.");
        BindAddress(values["VOICE_HOST"]);
        ServiceToken(snapshot);
        if (Stt)
        {
            Positive("STT_CPU_THREADS");
            Positive("STT_MAX_CONCURRENCY");
            Positive("STT_MAX_SECONDS");
            if (!SttOptions(profile).Any(o => o.Backend == values["STT_BACKEND"] && o.Device == values["STT_DEVICE"]))
                throw new SetupError("설치한 STT 엔진과 장치 설정을 확인하세요.");
            if (values["STT_ALTERNATE_MODEL"] != "") LocalPath("STT_ALTERNATE_MODEL", values["STT_ALTERNATE_MODEL"]);
            string model = LocalPath("STT_MODEL", values["STT_MODEL"]);
            if (values["STT_BACKEND"] == "whisper.cpp")
            {
                if (!File.Exists(Bridge(profile)))
                    throw new SetupError("장치에 맞는 whisper.cpp 프로필을 설치하세요.");
                if (!File.Exists(model)) throw new SetupError("다국어 GGML 모델 파일을 선택하세요.");
                string runtime = LocalPath("STT_WHISPER_CPP_DIR", values["STT_WHISPER_CPP_DIR"]);
                if (!File.Exists(Path.Combine(runtime, "whisper.dll")))
                    throw new SetupError("whisper.dll이 있는 폴더를 선택하세요.");
                if (values["STT_DEVICE"] == "vulkan")
                {
                    if (RuntimeInformation.ProcessArchitecture != Architecture.X64 ||
                        !File.Exists(Path.Combine(Tray.DirectoryPath, "whisper_cpp_backend.py")) ||
                        !File.Exists(Path.Combine(Tray.DirectoryPath, "ggml-silero-v6.2.0.bin")))
                        throw new SetupError("Vulkan에는 Windows x64용 whisper.cpp 확장 STT 설치본이 필요합니다.");
                    foreach (string name in new[] { "ggml.dll", "ggml-base.dll", "ggml-vulkan.dll" })
                        if (!File.Exists(Path.Combine(runtime, name)))
                            throw new SetupError($"Vulkan 런타임 폴더에서 {name} 파일을 찾을 수 없습니다.");
                    if (!File.Exists(Path.Combine(runtime, "ggml-cpu.dll")) &&
                        !Directory.EnumerateFiles(runtime, "ggml-cpu-*.dll").Any())
                        throw new SetupError("Vulkan 런타임 폴더에 음성 감지용 ggml CPU DLL이 필요합니다.");
                }
            }
            else
            {
                if (Array.IndexOf(ComputeTypes, values["STT_COMPUTE_TYPE"]) < 0)
                    throw new SetupError("CTranslate2 연산 형식을 확인하세요.");
                foreach (string name in new[] { "model.bin", "config.json", "tokenizer.json" })
                    if (!File.Exists(Path.Combine(model, name)))
                        throw new SetupError($"모델 폴더에서 {name} 파일을 찾을 수 없습니다.");
            }
            return;
        }
        Positive("TTS_MAX_REQUESTS_PER_MINUTE");
        Positive("TTS_TIMEOUT_SECONDS");
        if (profile == "piper" && values["TTS_BACKEND"] != "piper")
            throw new SetupError("Piper 프로필에서는 Piper Plus만 사용할 수 있습니다.");
        if (values["TTS_BACKEND"] == "clova")
        {
            if (Array.IndexOf(Speakers, values["CLOVA_SPEAKER"]) < 0)
                throw new SetupError("CLOVA 화자를 선택하세요.");
            Credential(snapshot, "CLOVA_CLIENT_ID", 4096);
            Credential(snapshot, "CLOVA_CLIENT_SECRET", 4096);
        }
        else if (values["TTS_BACKEND"] is "qwen" or "qwen-character")
        {
            if (profile != "local") throw new SetupError("Qwen3-TTS를 사용하려면 Local 프로필로 설치하세요.");
            if (values["TTS_BACKEND"] == "qwen-character")
            {
                if (!File.Exists(Path.Combine(Tray.DirectoryPath, "voice_character.py")))
                    throw new SetupError("Local 프로필에 voice_character.py를 설치하세요.");
                Character.Read(values["TTS_QWEN_CHARACTER"]);
            }
            else if (Array.IndexOf(QwenSpeakers, values["TTS_QWEN_SPEAKER"]) < 0)
                throw new SetupError("Qwen3-TTS 기본 화자를 선택하세요.");
            if (values["HF_HUB_OFFLINE"] is not ("0" or "1"))
                throw new SetupError("오프라인 모드를 0 또는 1로 지정하세요.");
            if (values["HF_HOME"] != "") LocalPath("HF_HOME", values["HF_HOME"]);
        }
        else if (values["TTS_BACKEND"] == "piper")
        {
            if (profile is not ("local" or "piper"))
                throw new SetupError("Piper Plus를 사용하려면 Piper 또는 Local 프로필로 설치하세요.");
            if (Array.IndexOf(PiperSpeakers, values["TTS_PIPER_SPEAKER"]) < 0)
                throw new SetupError("Piper Plus 한국어 화자를 선택하세요.");
            if (!PiperReady)
                throw new SetupError("Piper Plus 실행 환경과 한국어 모델을 먼저 설치하세요.");
        }
        else throw new SetupError("TTS 엔진을 CLOVA, Qwen 또는 Piper로 지정하세요.");
    }

    internal static SortedDictionary<string, string> EnvironmentFor(Snapshot snapshot)
    {
        Validate(snapshot);
        var result = new SortedDictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        foreach (DictionaryEntry entry in Environment.GetEnvironmentVariables())
            result[(string)entry.Key] = (string)entry.Value!;
        foreach (var (key, value) in snapshot.Values)
        {
            if (value.Length == 0) result.Remove(key);
            else result[key] = value;
        }
        if (Stt) result.Remove("STT_ALTERNATE_MODEL");
        if (Stt || snapshot.Values["TTS_BACKEND"] != "clova")
        {
            result.Remove("CLOVA_CLIENT_ID");
            result.Remove("CLOVA_CLIENT_SECRET");
            result.Remove("CLOVA_CLIENT_ID_FILE");
            result.Remove("CLOVA_CLIENT_SECRET_FILE");
        }
        if (Stt && snapshot.Values["STT_BACKEND"] == "whisper.cpp")
        {
            result.Remove("STT_COMPUTE_TYPE");
            result["STT_WHISPER_CPP_BRIDGE"] = Bridge(Profile());
            result["PYTHONDONTWRITEBYTECODE"] = "1";
        }
        return result;
    }
}
