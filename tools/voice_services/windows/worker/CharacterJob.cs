using System.Diagnostics;
using System.Globalization;
using System.Text.Json;

namespace RedVoice.Worker;

internal static class CharacterJob
{
    private static string Root => Path.GetFullPath("characters");

    internal static CharacterProfile Selected(out byte[] reference)
    {
        var profile = CharacterProfile.Read(Root, Environment.GetEnvironmentVariable("TTS_QWEN_CHARACTER"), out reference);
        if (Environment.GetEnvironmentVariable("REDVOICE_CHARACTER_TUNING") is string expected &&
            (JsonSerializer.Deserialize<double[]>(expected) is not [var pitch, var speed] ||
             pitch != profile.Pitch || speed != profile.Speed))
            throw new InvalidDataException();
        return profile;
    }

    internal static async Task<int> RunAsync()
    {
        int error = 2;
        try
        {
            string raw = Environment.GetEnvironmentVariable("REDVOICE_CHARACTER_REQUEST") ?? "";
            Environment.SetEnvironmentVariable("REDVOICE_CHARACTER_REQUEST", null);
            using var json = JsonDocument.Parse(raw, new() { AllowDuplicateProperties = false });
            var obj = json.RootElement;
            string id = obj.GetProperty("id").GetString() ?? "";
            if (!CharacterProfile.ValidId(id)) return 2;
            double pitch = obj.GetProperty("pitch").GetDouble(), speed = obj.GetProperty("speed").GetDouble();
            CharacterProfile.CheckRange(pitch, speed);
            string description, text;
            byte[] reference;
            if (obj.GetProperty("action").ValueEquals("design") && obj.EnumerateObject().Count() == 6)
            {
                description = CharacterProfile.Line(obj.GetProperty("description").GetString(), 800);
                text = CharacterProfile.Line(obj.GetProperty("text").GetString(), 200);
                error = 4;
                QwenModels.Validate("qwen-design", null, Environment.GetEnvironmentVariable("HF_HOME"));
                error = 5;
                reference = await Qwen.DesignAsync(description, text, CancellationToken.None);
                if (!Wave.Decode(reference, 24000, 60).Span.ContainsAnyExcept((byte)0)) return 5;
            }
            else if (obj.GetProperty("action").ValueEquals("adjust") && obj.EnumerateObject().Count() == 5)
            {
                var prior = CharacterProfile.Read(Root, obj.GetProperty("source").GetString(), out reference);
                description = prior.Description;
                text = prior.Text;
            }
            else return 2;

            error = 3;
            var preview = await AdjustAsync(reference, pitch, speed, CancellationToken.None);
            error = 6;
            Directory.CreateDirectory(Root);
            CharacterProfile.CheckPath(Root);
            string staging = Path.Combine(Root, "." + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(staging);
            try
            {
                File.WriteAllBytes(Path.Combine(staging, "reference.wav"), reference);
                File.WriteAllBytes(Path.Combine(staging, "preview.wav"), preview);
                File.WriteAllBytes(Path.Combine(staging, "profile.json"),
                    JsonSerializer.SerializeToUtf8Bytes(new { id, description, text, pitch, speed }));
                Directory.Move(staging, Path.Combine(Root, id));
            }
            finally { if (Directory.Exists(staging)) Directory.Delete(staging, true); }
            return 0;
        }
        catch (Exception) { return error; }
    }

    private static string Sox()
    {
        foreach (string dir in (Environment.GetEnvironmentVariable("PATH") ?? "").Split(Path.PathSeparator))
        {
            if (!Path.IsPathFullyQualified(dir)) continue;
            string file = Path.Combine(dir, "sox.exe");
            if (File.Exists(file)) return file;
        }
        throw new FileNotFoundException();
    }

    internal static async Task<byte[]> AdjustAsync(byte[] wav, double pitch, double speed, CancellationToken token)
    {
        if (pitch == 0 && speed == 1) return wav;
        var pcm = Wave.Decode(wav, 24000, 120);
        var info = new ProcessStartInfo(Sox())
        {
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true, RedirectStandardOutput = true
        };
        info.Environment.Remove("SOX_OPTS");
        double factor = Math.Pow(2, pitch / 12);
        string[] format = ["-t", "s16", "-L", "-r", "24000", "-c", "1", "-"];
        string[] args = ["-D", ..format, ..format, "tempo", "-s", (speed / factor).ToString(CultureInfo.InvariantCulture),
            "speed", factor.ToString(CultureInfo.InvariantCulture)];
        foreach (var arg in args) info.ArgumentList.Add(arg);
        using var timer = CancellationTokenSource.CreateLinkedTokenSource(token);
        timer.CancelAfter(TimeSpan.FromSeconds(15));
        using var process = Process.Start(info) ?? throw new IOException();
        using var stop = timer.Token.Register(() => { try { process.Kill(); } catch (InvalidOperationException) { } });
        async Task SendAsync()
        {
            await process.StandardInput.BaseStream.WriteAsync(pcm, timer.Token);
            process.StandardInput.Close();
        }
        var send = SendAsync();
        try
        {
            var output = new byte[48000 * 120 + 1];
            int size = await process.StandardOutput.BaseStream.ReadAtLeastAsync(output, output.Length, false, timer.Token);
            if (size == output.Length || !output.AsSpan(0, size).ContainsAnyExcept((byte)0))
                throw new InvalidDataException();
            await process.WaitForExitAsync(timer.Token);
            if (process.ExitCode != 0) throw new IOException();
            return Wave.Encode(output.AsSpan(0, size), 24000);
        }
        finally
        {
            if (!process.HasExited) process.Kill();
            await send;
        }
    }
}
