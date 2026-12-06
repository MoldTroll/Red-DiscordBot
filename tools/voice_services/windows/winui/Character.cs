using System.Buffers.Binary;
using System.Text.Json;

namespace RedVoiceTray;

internal sealed record CharacterInfo(string Id, string Description, string Text, double Pitch, double Speed, string Preview);

internal static class Character
{
    private static string Root => Path.Combine(Tray.DirectoryPath, "characters");
    private static readonly Lock Gate = new();
    private static string pending;
    private static Task<string> result;

    private static bool ValidId(string id) =>
        id is { Length: 32 } && id.All(char.IsAsciiHexDigitLower);

    private static string Line(string value, int maximum)
    {
        if (string.IsNullOrWhiteSpace(value) || value.Length > maximum || value.Any(char.IsControl))
            throw new SetupError($"공백뿐인 입력이나 제어 문자는 사용할 수 없습니다. 한 줄에 {maximum}자까지 입력하세요.");
        return value.Trim();
    }

    private static void CheckRange(double pitch, double speed)
    {
        if (!(pitch >= -3 && pitch <= 3 && speed >= 0.8 && speed <= 1.2))
            throw new SetupError("음높이는 -3~3반음, 속도는 0.8~1.2배로 지정하세요.");
    }

    private static void CheckPath(string path)
    {
        if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
            throw new SetupError("캐릭터 폴더와 파일에 링크를 사용할 수 없습니다.");
    }

    internal static CharacterInfo Read(string id)
    {
        if (!ValidId(id)) throw new SetupError("캐릭터 ID를 확인하세요.");
        try
        {
            string dir = Path.Combine(Root, id);
            CheckPath(Root);
            CheckPath(dir);
            string FilePath(string name, long min, long max)
            {
                string path = Path.Combine(dir, name);
                CheckPath(path);
                long size = new FileInfo(path).Length;
                if (size < min || size > max) throw new InvalidDataException();
                return path;
            }

            // Python이 저장한 24 kHz 모노 PCM16 파일만 재생·선택한다.
            string WavePath(string name, int seconds)
            {
                string path = FilePath(name, 46, seconds * 48000 + 44);
                using var file = File.OpenRead(path);
                Span<byte> header = stackalloc byte[44];
                file.ReadExactly(header);
                ReadOnlySpan<byte> format = [16, 0, 0, 0, 1, 0, 1, 0, 192, 93, 0, 0, 128, 187, 0, 0, 2, 0, 16, 0];
                if (file.Length % 2 != 0 || !header[..4].SequenceEqual("RIFF"u8) ||
                    BinaryPrimitives.ReadUInt32LittleEndian(header[4..]) != file.Length - 8 ||
                    !header[8..16].SequenceEqual("WAVEfmt "u8) || !header[16..36].SequenceEqual(format) ||
                    !header[36..40].SequenceEqual("data"u8) ||
                    BinaryPrimitives.ReadUInt32LittleEndian(header[40..]) != file.Length - 44)
                    throw new InvalidDataException();
                return path;
            }

            using var doc = JsonDocument.Parse(File.ReadAllBytes(FilePath("profile.json", 1, 16384)));
            var fields = doc.RootElement;
            if (fields.EnumerateObject().Count() != 5 || fields.GetProperty("id").GetString() != id)
                throw new InvalidDataException();
            var pitch = fields.GetProperty("pitch").GetDouble();
            var speed = fields.GetProperty("speed").GetDouble();
            CheckRange(pitch, speed);
            WavePath("reference.wav", 60);
            return new(id, Line(fields.GetProperty("description").GetString(), 800),
                Line(fields.GetProperty("text").GetString(), 200), pitch, speed,
                WavePath("preview.wav", 120));
        }
        catch (Exception e) when (e is IOException or InvalidDataException or UnauthorizedAccessException
            or JsonException or KeyNotFoundException or InvalidOperationException or FormatException)
        {
            throw new SetupError("캐릭터가 없거나 파일이 손상되었습니다. 목록과 미리듣기를 확인하세요.");
        }
    }

    internal static IEnumerable<CharacterInfo> List()
    {
        if (!Directory.Exists(Root)) yield break;
        CheckPath(Root);
        foreach (var dir in new DirectoryInfo(Root).EnumerateDirectories().Where(d => ValidId(d.Name))
            .OrderByDescending(d => d.LastWriteTimeUtc).ThenBy(d => d.Name))
        {
            CharacterInfo info;
            try { info = Read(dir.Name); }
            catch (SetupError) { continue; }
            yield return info;
        }
    }

    internal static object Preview(string id)
    {
        lock (Gate)
        {
            if (id != null && pending == id)
            {
                if (!result.IsCompleted) return new { state = "generating", id };
                if (result.Result is string error) throw new SetupError(error);
            }
        }
        var info = Read(id);
        return new { state = "ready", id, description = info.Description, text = info.Text,
            pitch = info.Pitch, speed = info.Speed, preview_path = info.Preview };
    }

    internal static object Design(string description, string text)
    {
        string id = Guid.NewGuid().ToString("N");
        return Start(id, new { action = "design", id, description = Line(description, 800),
            text = Line(text, 200), pitch = 0, speed = 1 });
    }

    internal static object Adjust(string source, double pitch, double speed)
    {
        Read(source);
        CheckRange(pitch, speed);
        string id = Guid.NewGuid().ToString("N");
        return Start(id, new { action = "adjust", id, source, pitch, speed });
    }

    private static object Start(string id, object request)
    {
        // 비활성 엔진의 미검증 경로와 서비스 자격 증명을 합성 프로세스에 넘기지 않는다.
        var snapshot = Settings.Read();
        snapshot.Values["TTS_BACKEND"] = "qwen";
        snapshot.Values["TTS_QWEN_SPEAKER"] = "Sohee";
        var env = Settings.EnvironmentFor(snapshot);
        env.Remove("VOICE_SERVICE_TOKEN_FILE");
        env["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1";
        env["REDVOICE_CHARACTER_REQUEST"] = JsonSerializer.Serialize(request);
        string block = string.Join('\0', env.Select(p => p.Key + "=" + p.Value)) + "\0\0";
        string dir = Tray.DirectoryPath;
        string python = Path.Combine(dir, ".venv", "Scripts", "python.exe");
        string script = Path.Combine(dir, "voice_character.py");
        if (!File.Exists(script) || !File.Exists(python))
            throw new SetupError("캐릭터 음성을 지원하는 Local 설치본이 필요합니다.");

        lock (Gate)
        {
            // MCP 연결이 여러 개여도 설치본마다 GPU 생성 작업은 하나씩만 시작한다.
            FileStream lease;
            try
            {
                lease = new FileStream(Path.Combine(dir, ".character.lock"), FileMode.CreateNew,
                    FileAccess.Write, FileShare.None, 4096, FileOptions.DeleteOnClose);
            }
            catch (IOException) { throw new SetupError("캐릭터 생성 작업이 진행 중입니다. 완료 후 다시 요청하세요."); }
            try
            {
                var job = NativeJob.Launch(python, script, dir, block, isolated: true);
                result = MonitorAsync(job, lease);
                pending = id;
            }
            catch { lease.Dispose(); throw; }
        }
        return new { state = "generating", id };
    }

    private static async Task<string> MonitorAsync(NativeJob job, FileStream lease)
    {
        // 연결이 종료되면 Windows 작업 개체가 자식 프로세스와 잠금을 정리한다.
        using (lease)
        using (job)
        {
            long deadline = Environment.TickCount64 + 900000;
            uint code;
            while (!job.HasExited(out code))
            {
                if (Environment.TickCount64 >= deadline) return "생성이 15분을 초과해 중단했습니다. 모델 캐시를 확인하세요.";
                await Task.Delay(250);
            }
            return code switch
            {
                0 => null,
                2 => "음성 지시문, 대사 또는 원본 캐릭터를 확인하세요.",
                3 => "음높이·속도 조정에 실패했습니다. SoX 설치와 PATH를 확인하세요.",
                4 => "VoiceDesign 모델을 읽을 수 없습니다. 고정 리비전 캐시와 오프라인 설정을 확인하세요.",
                5 => "음성 생성에 실패했습니다. GPU 여유 메모리와 모델, 대사 길이를 확인하세요.",
                6 => "캐릭터를 저장할 수 없습니다. 폴더 권한과 여유 공간을 확인하세요.",
                _ => "캐릭터 생성 프로세스가 중단되었습니다. Local 실행 환경을 확인하세요."
            };
        }
    }
}
