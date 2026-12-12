using System.Buffers;
using System.Buffers.Binary;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using Microsoft.ML.OnnxRuntime;

namespace RedVoice.Worker;

// watchpen의 Piper Plus 한국어 모델과 감정 공명표를 사용한다.
// https://github.com/wacthpen/piper-plus (상업적 이용은 저작자 사전 허가 필요)
internal sealed class Piper : IDisposable
{
    private const int Rate = 22050;
    private const string Hangul = @"가-힣\u1100-\u1112\u1161-\u1175\u11a8-\u11c2";
    private static readonly string[] Letters =
        "에이 비 씨 디 이 에프 지 에이치 아이 제이 케이 엘 엠 엔 오 피 큐 알 에스 티 유 브이 더블유 엑스 와이 지".Split(' ');
    private readonly InferenceSession session;
    private readonly Dictionary<char, long[]> vocabulary;
    private readonly Dictionary<string, long> voices;
    private readonly Dictionary<string, float[]> resonance;
    private readonly float[] scales;
    private readonly string speaker;

    internal Piper() : this("piper-plus", Environment.GetEnvironmentVariable("TTS_PIPER_SPEAKER") ?? "nangdok") { }

    private Piper(string directory, string speaker)
    {
        PiperModels.Validate(directory, speaker);
        this.speaker = speaker;
        using var config = JsonDocument.Parse(PiperModels.Config.Read(directory));
        var settings = config.RootElement;
        vocabulary = settings.GetProperty("phoneme_id_map").EnumerateObject().ToDictionary(
            p => p.Name.Single(), p => p.Value.EnumerateArray().Select(v => v.GetInt64()).ToArray());
        voices = PiperModels.Speakers.ToDictionary(s => s, s => settings.GetProperty("speaker_id_map").GetProperty(s).GetInt64());
        var inference = settings.GetProperty("inference");
        scales = [inference.GetProperty("noise_scale").GetSingle(), inference.GetProperty("length_scale").GetSingle(),
            inference.GetProperty("noise_w").GetSingle()];
        using var table = JsonDocument.Parse(PiperModels.Resonance.Read(directory));
        resonance = new()
        {
            ["neutral"] = Vector(table.RootElement, null),
            ["happy"] = Vector(table.RootElement, "기쁨"),
            ["sad"] = Vector(table.RootElement, "비탄"),
            ["angry"] = Vector(table.RootElement, "분노")
        };

        using var options = new Microsoft.ML.OnnxRuntime.SessionOptions
        {
            IntraOpNumThreads = 4,
            LogSeverityLevel = OrtLoggingLevel.ORT_LOGGING_LEVEL_FATAL
        };
        options.AddSessionConfigEntry("session.intra_op.allow_spinning", "0");
        // 파일을 다시 열지 않고 검증을 통과한 바이트 그대로 초기화한다.
        session = new InferenceSession(PiperModels.Model.Read(directory), options);
    }

    internal static float[] Vector(JsonElement table, string? emotion)
    {
        var layout = table.GetProperty("res");
        var vector = new float[layout.GetProperty("길이").GetInt32()];
        if (emotion == null) return vector;
        string key = table.GetProperty("감정").GetProperty(emotion).GetRawText();
        foreach (var (field, name) in new[] { ("노브", "노브표"), ("감정꼬리", "꼬리표") })
        {
            var spec = layout.GetProperty(field);
            int offset = spec.GetProperty("자리").GetInt32();
            double scale = spec.GetProperty("배수").GetDouble();
            foreach (var value in table.GetProperty(name).GetProperty(key).EnumerateArray())
                vector[offset++] = (float)(value.GetDouble() * scale);
        }
        return vector;
    }

    internal static List<string> Chunks(string text)
    {
        if (text.EnumerateRunes().Count() is 0 or > 200) throw new ArgumentException("Piper Plus 입력 길이를 확인하세요.");
        // 모델의 제어 토큰과 사용자 정의 문자를 제거한 뒤 영숫자를 한국어 독음으로 바꾼다.
        text = Regex.Replace(text.Normalize(NormalizationForm.FormKC), $"[^{Hangul}a-zA-Z0-9,.!?]+", " ");
        text = Regex.Replace(text.ToLowerInvariant(), "[a-z]", m => Letters[m.Value[0] - 'a']);
        text = Regex.Replace(text, "[0-9]", m => "영일이삼사오육칠팔구"[m.Value[0] - '0'].ToString());
        text = Regex.Replace(text, "([,.!?])[,.!?]+", "$1").Trim();

        // 긴 어절만 나누고 나머지는 공백 경계까지 한 번에 합성한다.
        var parts = new List<string>();
        while (text.Length > 0)
        {
            int end = Math.Min(40, text.Length);
            if (text.Length > end)
            {
                int space = text.LastIndexOf(' ', end);
                int next = text.IndexOf(' ', end);
                if (space > 0 && (next < 0 ? text.Length : next) - space - 1 <= 40) end = space;
            }
            string part = text[..end].TrimEnd();
            if (Regex.IsMatch(part, $"[{Hangul}]")) parts.Add(part);
            text = text[end..].TrimStart();
        }
        if (parts.Count is 0 or > 12) throw new ArgumentException("Piper Plus로 읽을 짧은 문장이 필요합니다.");
        return parts;
    }

    private long[] Encode(string chunk)
    {
        var ids = new List<long>(256);
        ids.AddRange(vocabulary['^']);
        ids.AddRange(vocabulary['_']);
        foreach (char value in chunk.Normalize(NormalizationForm.FormD))
        {
            ids.AddRange(vocabulary[value]);
            ids.AddRange(vocabulary['_']);
        }
        ids.AddRange(vocabulary['$']);
        return ids.ToArray();
    }

    internal byte[] Synthesize(string text, string tone) => Synthesize(text, tone, speaker);

    private byte[] Synthesize(string text, string tone, string voice)
    {
        var parts = Chunks(text);
        if (!resonance.TryGetValue(tone, out var vector)) throw new ArgumentException("Piper Plus 감정을 확인하세요.");
        var pcm = new ArrayBufferWriter<byte>();
        using var options = new RunOptions();
        using var sid = OrtValue.CreateTensorValueFromMemory<long>([voices[voice]], [1]);
        using var res = OrtValue.CreateTensorValueFromMemory(vector, [1, vector.Length]);
        using var scale = OrtValue.CreateTensorValueFromMemory(scales, [3]);
        foreach (string chunk in parts)
        {
            long[] tokens = Encode(chunk);
            using var input = OrtValue.CreateTensorValueFromMemory(tokens, [1, tokens.Length]);
            using var size = OrtValue.CreateTensorValueFromMemory<long>([tokens.Length], [1]);
            using var result = session.Run(options,
                ["input", "input_lengths", "sid", "res", "scales"], [input, size, sid, res, scale], ["output"]);
            var samples = result.Single().GetTensorDataAsSpan<float>();
            if (samples.IsEmpty || samples.Length > Rate * 120 - pcm.WrittenCount / 2)
                throw new InvalidDataException("Piper Plus 음성 길이가 올바르지 않습니다.");
            var bytes = pcm.GetSpan(samples.Length * 2);
            for (int i = 0; i < samples.Length; i++)
            {
                if (!float.IsFinite(samples[i])) throw new InvalidDataException("Piper Plus 음성 값이 올바르지 않습니다.");
                var value = (short)(Math.Clamp(samples[i], -1, 1) * 32767);
                BinaryPrimitives.WriteInt16LittleEndian(bytes[(i * 2)..], value);
            }
            pcm.Advance(samples.Length * 2);
        }
        return Wave.Encode(pcm.WrittenSpan, Rate);
    }

    private static void Save(string path, byte[] data)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        string temp = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            using (var stream = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                stream.Write(data);
            File.Move(temp, path, true);
        }
        finally { File.Delete(temp); }
    }

    internal static async Task PrepareAsync(string directory)
    {
        const string source = "https://raw.githubusercontent.com/wacthpen/piper-plus/5328ff7434caaa638cb85fe2835529634b108f70/";
        Console.WriteLine("watchpen의 Piper Plus 및 감정 공명표는 상업적으로 사용하기 전에 저작자의 허가가 필요합니다.");
        using var client = new HttpClient { MaxResponseContentBufferSize = PiperModels.Model.Length };
        foreach (var file in new[] { PiperModels.Model, PiperModels.Config, PiperModels.Resonance })
        {
            try { file.Read(directory); continue; }
            catch (InvalidDataException) { }
            byte[] bytes = await client.GetByteArrayAsync(source + file.Name);
            file.Verify(bytes);
            Save(Path.Combine(directory, file.Name), bytes);
        }
        using var piper = new Piper(directory, "nangdok");
        foreach (var voice in PiperModels.Speakers)
        {
            foreach (var tone in piper.resonance.Keys)
            {
                byte[] wav = piper.Synthesize("정말 그런 일이 있었어? 나한테 조금 더 얘기해 줘.", tone, voice);
                Save(Path.Combine(directory, "previews", $"{voice}-{tone}.wav"), wav);
            }
            Console.WriteLine($"{voice} 미리듣기를 준비했습니다.");
        }
    }

    public void Dispose() => session.Dispose();
}
