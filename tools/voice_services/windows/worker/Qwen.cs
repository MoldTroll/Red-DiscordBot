using System.Buffers.Binary;
using System.Runtime.InteropServices;
using System.Threading.Channels;

namespace RedVoice.Worker;

internal sealed class Qwen : IDisposable
{
    private const int Rate = 24000;
    private readonly Lock gate = new();
    private readonly string? speaker, referenceText;
    private Native.Voice voice;
    private nint context;

    internal Qwen() : this("qwen", Environment.GetEnvironmentVariable("TTS_QWEN_SPEAKER") ?? "Sohee") { }

    internal Qwen(byte[] referenceWav, string referenceText) : this("qwen-character", null)
    {
        try
        {
            this.referenceText = CheckText(referenceText, 200);
            var pcm = Wave.Decode(referenceWav, Rate, 60).Span;
            if (pcm.Length < 1920 * 2 || !pcm.ContainsAnyExcept((byte)0))
                throw new InvalidDataException("Qwen 기준 음성이 너무 짧거나 무음입니다.");
            var samples = new float[pcm.Length / 2];
            for (int i = 0; i < samples.Length; ++i)
                samples[i] = BinaryPrimitives.ReadInt16LittleEndian(pcm[(2 * i)..]) / 32768f;

            // 시작 시 한 번만 기준 음성의 화자 임베딩과 코드를 추출한다.
            if (Native.qt_extract_voice_ref(context, samples, samples.Length, ref voice) != 0)
                throw new InvalidDataException("Qwen 기준 음성을 분석하지 못했습니다.");
        }
        catch
        {
            Dispose();
            throw;
        }
    }

    private Qwen(string backend, string? speaker)
    {
        var cache = Environment.GetEnvironmentVariable("HF_HOME");
        QwenModels.Validate(backend, speaker, cache);
        this.speaker = speaker?.ToLowerInvariant();
        var (talker, codec) = QwenModels.Resolve(backend, cache);
        // 두 GGUF를 검증하고 네이티브 로더가 파일을 모두 열 때까지 교체를 막는다.
        using var talkerLock = talker.OpenVerified();
        using var codecLock = codec.OpenVerified();
        Native.qt_log_set(Native.Silent, 0);
        var init = new Native.Init
        {
            Abi = 6, Talker = talker.Path, Codec = codec.Path, FlashAttention = 1, MaxBatch = 1, ChunkSeconds = 24
        };
        context = Native.qt_init(in init);
        if (context == 0) throw new InvalidOperationException("Qwen 모델을 불러오지 못했습니다.");
    }

    private static string CheckText(string text, int max)
    {
        if (string.IsNullOrWhiteSpace(text) || text.Contains('\0') || text.EnumerateRunes().Count() > max)
            throw new InvalidDataException("Qwen 입력을 확인하세요.");
        return text;
    }

    internal static Task<byte[]> DesignAsync(string description, string text, CancellationToken token) =>
        Task.Run(async () =>
        {
            CheckText(description, 800);
            CheckText(text, 200);
            using var model = new Qwen("qwen-design", null);
            return await model.WaveAsync(text, description, token);
        }, token);

    internal static string? Instruction(string tone, bool character)
    {
        string instruction = tone switch
        {
            "neutral" => "Speak calmly in a natural, neutral tone.",
            "happy" => "Speak with a bright and joyful voice.",
            "sad" => "Speak softly with sadness in your voice.",
            "angry" => "Speak in a firm, angry tone.",
            _ => throw new InvalidDataException("지원하지 않는 감정입니다.")
        };
        // 캐릭터의 기본 말투는 기준 음성에서 가져오며 나머지 감정만 추가 지시한다.
        return character && tone == "neutral" ? null : instruction;
    }

    internal Task<byte[]> SynthesizeAsync(string text, string tone, CancellationToken token) =>
        WaveAsync(text, Instruction(tone, referenceText != null), token);

    private async Task<byte[]> WaveAsync(string text, string? instruction, CancellationToken token)
    {
        using var pcm = new MemoryStream();
        await GenerateAsync(text, instruction, (block, ct) => pcm.WriteAsync(block, ct).AsTask(), token);
        return Wave.Encode(pcm.GetBuffer().AsSpan(0, (int)pcm.Length), Rate);
    }

    internal Task StreamAsync(string text, string tone, Func<ReadOnlyMemory<byte>, CancellationToken, Task> write,
        CancellationToken token) => GenerateAsync(text, Instruction(tone, referenceText != null), write, token);

    private async Task GenerateAsync(string text, string? instruction,
        Func<ReadOnlyMemory<byte>, CancellationToken, Task> write, CancellationToken token)
    {
        CheckText(text, 200);
        token.ThrowIfCancellationRequested();
        using var stop = CancellationTokenSource.CreateLinkedTokenSource(token);
        // 네이티브 콜백은 네트워크를 기다리지 않는다. 총 PCM 크기는 120초로 제한한다.
        var blocks = Channel.CreateUnbounded<byte[]>(new() { SingleReader = true, SingleWriter = true });
        var producer = Task.Run(() =>
        {
            try
            {
                lock (gate)
                {
                    ObjectDisposedException.ThrowIf(context == 0, this);
                    Generate(text, instruction, blocks.Writer, stop.Token);
                }
                blocks.Writer.TryComplete();
            }
            catch (Exception e)
            {
                blocks.Writer.TryComplete(e);
            }
        });
        try
        {
            await foreach (var block in blocks.Reader.ReadAllAsync(token))
            {
                token.ThrowIfCancellationRequested();
                await write(block, token);
            }
            token.ThrowIfCancellationRequested();
        }
        finally
        {
            // 클라이언트가 먼저 끊어져도 콜백이 종료될 때까지 모델과 추론 슬롯을 유지한다.
            stop.Cancel();
            await producer;
        }
    }

    private void Generate(string text, string? instruction, ChannelWriter<byte[]> writer, CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        int total = 0;
        byte OnChunk(nint data, int count, nint _)
        {
            try
            {
                if (token.IsCancellationRequested || data == 0 || count <= 0 || count > 32768 ||
                    count > Rate * 120 - total) return 0;
                total += count;
                unsafe
                {
                    var samples = new ReadOnlySpan<float>((void*)data, count);
                    var pcm = new byte[count * 2];
                    for (int i = 0; i < count; i++)
                    {
                        if (!float.IsFinite(samples[i])) return 0;
                        var sample = (short)(Math.Clamp(samples[i], -1f, 1f) * 32767);
                        BinaryPrimitives.WriteInt16LittleEndian(pcm.AsSpan(2 * i), sample);
                    }
                    return writer.TryWrite(pcm) ? (byte)1 : (byte)0;
                }
            }
            catch
            {
                // 관리 예외가 네이티브 연산 스레드로 넘어가지 않게 합성을 중지한다.
                return 0;
            }
        }

        var request = new Native.Request
        {
            Abi = 6, Text = text, Language = "korean", Speaker = speaker, Instruction = instruction,
            RefText = referenceText, Embedding = voice.Embedding, Dimension = voice.Dimension,
            Codes = voice.Codes, Frames = voice.Frames,
            Seed = -1, MaxTokens = 1501, Temperature = 0.9f, TopK = 50, TopP = 1, Repetition = 1.05f,
            SubTemperature = 0.9f, SubTopK = 50, SubTopP = 1,
            Cancel = _ => token.IsCancellationRequested ? (byte)1 : (byte)0, Chunk = OnChunk
        };
        // 콜백 모드에서는 qt_synthesize가 출력 버퍼를 할당하지 않는다.
        int result = Native.qt_synthesize(context, in request, 0);
        // 네이티브 연산 스레드가 두 콜백을 모두 반납한 뒤에만 수거를 허용한다.
        GC.KeepAlive(request.Cancel);
        GC.KeepAlive(request.Chunk);
        token.ThrowIfCancellationRequested();
        if (result != 0 || total == 0) throw new InvalidDataException("Qwen 합성이 완료되지 않았습니다.");
    }

    public void Dispose()
    {
        lock (gate)
        {
            if (context == 0) return;
            Native.qt_voice_ref_free(ref voice);
            Native.qt_free(context);
            context = 0;
        }
    }

    // qwentts.cpp의 src/qwen.h ABI 6. C의 bool은 한 바이트이고 문자열은 UTF-8이다.
    private static class Native
    {
        private const DllImportSearchPath Search = DllImportSearchPath.AssemblyDirectory |
            DllImportSearchPath.UseDllDirectoryForDependencies | DllImportSearchPath.System32;
        [UnmanagedFunctionPointer(CallingConvention.Cdecl)] internal delegate void Log(int level, nint message, nint data);
        [UnmanagedFunctionPointer(CallingConvention.Cdecl)] internal delegate byte Cancel(nint data);
        [UnmanagedFunctionPointer(CallingConvention.Cdecl)] internal delegate byte Chunk(nint samples, int count, nint data);
        internal static readonly Log Silent = (_, _, _) => { };

        [StructLayout(LayoutKind.Sequential)]
        internal struct Init
        {
            internal int Abi;
            [MarshalAs(UnmanagedType.LPUTF8Str)] internal string Talker;
            [MarshalAs(UnmanagedType.LPUTF8Str)] internal string Codec;
            internal byte FlashAttention, Clamp;
            internal int MaxBatch;
            internal float ChunkSeconds;
            internal nint Device;
        }

        [StructLayout(LayoutKind.Sequential)]
        internal struct Voice
        {
            internal nint Embedding;
            internal int Dimension;
            internal nint Codes;
            internal int Frames, Codebooks;
        }

        [StructLayout(LayoutKind.Sequential)]
        internal struct Request
        {
            internal int Abi;
            [MarshalAs(UnmanagedType.LPUTF8Str)] internal string Text;
            [MarshalAs(UnmanagedType.LPUTF8Str)] internal string Language;
            [MarshalAs(UnmanagedType.LPUTF8Str)] internal string? Instruction;
            [MarshalAs(UnmanagedType.LPUTF8Str)] internal string? Speaker;
            internal nint RefAudio;
            internal int RefSamples;
            [MarshalAs(UnmanagedType.LPUTF8Str)] internal string? RefText;
            internal long Seed;
            internal int MaxTokens;
            internal float Temperature;
            internal int TopK;
            internal float TopP, Repetition, SubTemperature;
            internal int SubTopK;
            internal float SubTopP;
            internal nint DumpDirectory;
            internal Cancel Cancel;
            internal nint CancelData;
            internal Chunk Chunk;
            internal nint ChunkData;
            internal nint Embedding;
            internal int Dimension;
            internal nint Codes;
            internal int Frames;
        }

        [DefaultDllImportSearchPaths(Search), DllImport("qwen.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern void qt_log_set(Log log, nint data);

        [DefaultDllImportSearchPaths(Search), DllImport("qwen.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern nint qt_init(in Init init);

        [DefaultDllImportSearchPaths(Search), DllImport("qwen.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern int qt_extract_voice_ref(nint context, float[] audio, int count, ref Voice voice);

        [DefaultDllImportSearchPaths(Search), DllImport("qwen.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern int qt_synthesize(nint context, in Request request, nint output);

        [DefaultDllImportSearchPaths(Search), DllImport("qwen.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern void qt_voice_ref_free(ref Voice voice);

        [DefaultDllImportSearchPaths(Search), DllImport("qwen.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern void qt_free(nint context);
    }
}
