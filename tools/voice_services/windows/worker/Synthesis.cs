namespace RedVoice.Worker;

internal sealed class Synthesis : IDisposable
{
    private readonly CharacterProfile? character;
    private readonly Qwen? qwen;
    private readonly Piper? piper;
    private readonly Clova? clova;

    internal Synthesis()
    {
        switch (Environment.GetEnvironmentVariable("TTS_BACKEND") ?? "clova")
        {
            case "qwen": qwen = new Qwen(); break;
            case "qwen-character":
                character = CharacterJob.Selected(out var reference);
                qwen = new Qwen(reference, character.Text);
                break;
            case "piper": piper = new Piper(); break;
            case "clova": clova = new Clova(); break;
            default: throw new ArgumentException();
        }
    }

    internal bool Streaming => qwen != null && character?.Adjusted != true;

    internal Task StreamAsync(string text, string tone, Func<ReadOnlyMemory<byte>, CancellationToken, Task> write,
        CancellationToken token) => qwen!.StreamAsync(text, tone, write, token);

    internal async Task<byte[]> SynthesizeAsync(string text, string tone, CancellationToken token)
    {
        if (clova != null) return await clova.SynthesizeAsync(text, tone, token);
        if (piper != null) return await Task.Run(() => piper.Synthesize(text, tone), token);
        var wav = await qwen!.SynthesizeAsync(text, tone, token);
        return character is { Adjusted: true }
            ? await CharacterJob.AdjustAsync(wav, character.Pitch, character.Speed, token) : wav;
    }

    public void Dispose()
    {
        clova?.Dispose();
        piper?.Dispose();
        qwen?.Dispose();
    }
}
