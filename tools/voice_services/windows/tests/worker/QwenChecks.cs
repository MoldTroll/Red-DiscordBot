using RedVoice.Worker;

internal static class QwenChecks
{
    private const string Text = "안녕하세요. 오늘 날씨가 참 좋네요.";

    private static void CheckWave(byte[] wave, int seconds)
    {
        var pcm = Wave.Decode(wave, 24000, seconds);
        if (!pcm.Span.ContainsAnyExcept((byte)0)) throw new InvalidDataException("Qwen이 무음을 생성했습니다.");
    }

    internal static async Task RunAsync()
    {
        string[] tones = ["neutral", "happy", "sad", "angry"];
        if (Qwen.Instruction("neutral", true) != null || Qwen.Instruction("neutral", false) == null ||
            tones.Select(t => Qwen.Instruction(t, false)).Distinct().Count() != 4 ||
            tones.Skip(1).Any(t => string.IsNullOrEmpty(Qwen.Instruction(t, true)) ||
                Qwen.Instruction(t, true) != Qwen.Instruction(t, false)))
            throw new InvalidDataException("기본 화자 및 캐릭터의 감정 지시를 확인하세요.");
        using var deadline = new CancellationTokenSource(TimeSpan.FromMinutes(15));
        if (Environment.GetEnvironmentVariable("REDVOICE_CHECK_QWEN") == "1")
        {
            using var model = new Qwen();
            using var stop = CancellationTokenSource.CreateLinkedTokenSource(deadline.Token);
            int received = 0;
            try
            {
                await model.StreamAsync(Text, "neutral", (block, _) =>
                {
                    if (block.Length is 0 or > 65536 || block.Length % 2 != 0 || ++received != 1)
                        throw new InvalidDataException("Qwen 스트림 블록 크기 또는 취소 시점을 확인하세요.");
                    stop.Cancel();
                    return Task.CompletedTask;
                }, stop.Token);
                throw new InvalidOperationException("Qwen 스트리밍 취소가 반영되지 않았습니다.");
            }
            catch (OperationCanceledException) when (received == 1 && !deadline.IsCancellationRequested) { }

            // 취소 직후에도 같은 컨텍스트로 네 감정을 모두 생성할 수 있어야 한다.
            foreach (string tone in tones)
                CheckWave(await model.SynthesizeAsync(Text, tone, deadline.Token), 120);
            Console.WriteLine("Qwen CustomVoice 스트림 취소, 재사용 및 네 감정 WAV 검사 통과");
        }

        if (Environment.GetEnvironmentVariable("REDVOICE_CHECK_QWEN_CHARACTER") == "1")
        {
            byte[] reference = await Qwen.DesignAsync("상냥하고 차분한 한국어 여성 목소리.", Text, deadline.Token);
            CheckWave(reference, 60);
            using var model = new Qwen(reference, Text);
            foreach (string tone in tones)
                CheckWave(await model.SynthesizeAsync("봄이 왔어요.", tone, deadline.Token), 120);
            Console.WriteLine("Qwen VoiceDesign과 Base 캐릭터 네 감정 합성 검사 통과");
        }
    }
}
