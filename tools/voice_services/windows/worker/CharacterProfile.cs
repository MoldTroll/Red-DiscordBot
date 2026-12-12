#nullable enable
using System.Text.Json;

namespace RedVoice.Worker;

internal sealed record CharacterProfile(string Id, string Description, string Text, double Pitch, double Speed, string Preview)
{
    internal bool Adjusted => Pitch != 0 || Speed != 1;

    internal static bool ValidId(string? id) => id is { Length: 32 } && id.All(char.IsAsciiHexDigitLower);

    internal static string Line(string? value, int maximum)
    {
        if (string.IsNullOrWhiteSpace(value) || value.Length > maximum || value.Any(char.IsControl))
            throw new InvalidDataException($"공백뿐인 입력이나 제어 문자는 사용할 수 없습니다. 한 줄에 {maximum}자까지 입력하세요.");
        return value.Trim();
    }

    internal static void CheckRange(double pitch, double speed)
    {
        if (!(pitch >= -3 && pitch <= 3 && speed >= 0.8 && speed <= 1.2))
            throw new InvalidDataException("음높이는 -3~3반음, 속도는 0.8~1.2배로 지정하세요.");
    }

    internal static void CheckPath(string path)
    {
        if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
            throw new InvalidDataException("캐릭터 폴더와 파일에 링크를 사용할 수 없습니다.");
    }

    internal static CharacterProfile Read(string root, string? id, out byte[] reference)
    {
        if (!ValidId(id)) throw new InvalidDataException("캐릭터 ID를 확인하세요.");
        string directory = Path.Combine(root, id!);
        CheckPath(root);
        CheckPath(directory);
        byte[] ReadFile(string name, int max)
        {
            string path = Path.Combine(directory, name);
            CheckPath(path);
            using var file = File.OpenRead(path);
            if (file.Length < 1 || file.Length > max) throw new InvalidDataException();
            byte[] bytes = new byte[file.Length];
            file.ReadExactly(bytes);
            return bytes;
        }
        byte[] ReadWave(string name, int seconds)
        {
            var wav = ReadFile(name, 44 + seconds * 48000);
            var pcm = Wave.Decode(wav, 24000, seconds);
            if (pcm.Length + 44 != wav.Length || !pcm.Span.ContainsAnyExcept((byte)0)) throw new InvalidDataException();
            return wav;
        }
        using var json = JsonDocument.Parse(ReadFile("profile.json", 16384), new() { AllowDuplicateProperties = false });
        var fields = json.RootElement;
        if (fields.EnumerateObject().Count() != 5 || fields.GetProperty("id").GetString() != id)
            throw new InvalidDataException();
        double pitch = fields.GetProperty("pitch").GetDouble(), speed = fields.GetProperty("speed").GetDouble();
        CheckRange(pitch, speed);
        reference = ReadWave("reference.wav", 60);
        ReadWave("preview.wav", 120);
        return new(id!, Line(fields.GetProperty("description").GetString(), 800),
            Line(fields.GetProperty("text").GetString(), 200), pitch, speed, Path.Combine(directory, "preview.wav"));
    }
}
