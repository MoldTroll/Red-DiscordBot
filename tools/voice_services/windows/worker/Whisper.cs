using System.Globalization;
using System.Runtime.InteropServices;
using System.Text;

namespace RedVoice.Worker;

internal sealed unsafe class Whisper : IDisposable
{
    private readonly object gate = new();
    private readonly Diagnostics? diagnostics;
    private readonly delegate* unmanaged[Cdecl]<nint, byte*, nuint, byte*> transcribe;
    private readonly delegate* unmanaged[Cdecl]<nint, void> close;
    private static readonly Encoding Utf8 = new UTF8Encoding(false, true);
    private nint directory, runtime, bridge, session;

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern nint AddDllDirectory(string path);

    [DllImport("kernel32.dll")]
    private static extern bool RemoveDllDirectory(nint cookie);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern nint LoadLibraryExW(string path, nint file, DllImportSearchPath flags);

    private static nint Load(string path)
    {
        // 작업 디렉터리와 PATH의 동명 DLL을 배제하고 등록한 런타임과 시스템 폴더만 사용한다.
        var module = LoadLibraryExW(path, 0, DllImportSearchPath.UserDirectories | DllImportSearchPath.System32);
        if (module == 0) throw new DllNotFoundException("whisper.cpp 런타임과 어댑터를 확인하세요.");
        return module;
    }

    private static void ConfigureDevice(int device)
    {
        if (device == 1) Environment.SetEnvironmentVariable("CUDA_CACHE_DISABLE", "1");
        foreach (var variable in new[]
        {
            "GGML_SCHED_DEBUG", "GGML_SCHED_DEBUG_REALLOC",
            "CUBLAS_LOGINFO_DBG", "CUBLAS_LOGWARN_DBG", "CUBLAS_LOGERR_DBG", "CUBLAS_LOGDEST_DBG",
            "CUBLASLT_LOG_LEVEL", "CUBLASLT_LOG_MASK", "CUBLASLT_LOG_FILE",
            "GGML_VK_DEBUG_MARKERS", "GGML_VK_PERF_LOGGER", "GGML_VK_PERF_LOGGER_CONCURRENT",
            "GGML_VK_PERF_LOGGER_FREQUENCY", "GGML_VK_SYNC_LOGGER", "GGML_VK_MEMORY_LOGGER"
        }) Environment.SetEnvironmentVariable(variable, null);
    }

    internal Whisper()
    {
        static string Required(string key) => Environment.GetEnvironmentVariable(key) is { Length: > 0 } value
            ? value : throw new ArgumentException($"{key} 경로가 필요합니다.");

        if (Environment.GetEnvironmentVariable("STT_BACKEND") is not (null or "whisper.cpp"))
            throw new ArgumentException("STT_BACKEND에는 whisper.cpp를 지정하세요.");
        int device = Environment.GetEnvironmentVariable("STT_DEVICE") switch
        {
            null or "cpu" => 0,
            "cuda" => 1,
            "vulkan" when RuntimeInformation.ProcessArchitecture == Architecture.X64 => 2,
            _ => throw new ArgumentException("STT 장치와 프로세서 아키텍처를 확인하세요.")
        };
        if (!int.TryParse(Environment.GetEnvironmentVariable("STT_CPU_THREADS") ?? "2",
                NumberStyles.None, CultureInfo.InvariantCulture, out int threads) || threads < 1)
            throw new ArgumentException("STT_CPU_THREADS에는 양의 정수를 지정하세요.");

        string model = Path.GetFullPath(Required("STT_MODEL"));
        string folder = Path.GetFullPath(Required("STT_WHISPER_CPP_DIR"));
        string adapter = Required("STT_WHISPER_CPP_BRIDGE");
        if (!Path.IsPathFullyQualified(adapter) || !File.Exists(adapter) || !File.Exists(model))
            throw new ArgumentException("로컬 GGML 모델 파일과 어댑터 DLL 경로를 확인하세요.");
        string vad = Path.Combine(Path.GetDirectoryName(adapter)!, "ggml-silero-v6.2.0.bin");
        if (!File.Exists(vad) || !File.Exists(Path.Combine(folder, "whisper.dll")) ||
            device == 2 && !File.Exists(Path.Combine(folder, "ggml-vulkan.dll")))
            throw new ArgumentException("Silero VAD 모델과 whisper.cpp 런타임을 확인하세요.");

        ConfigureDevice(device);
        try
        {
            directory = AddDllDirectory(folder);
            if (directory == 0) throw new DllNotFoundException("whisper.cpp 폴더를 등록하지 못했습니다.");
            runtime = Load(Path.Combine(folder, "whisper.dll"));
            bridge = Load(adapter);
            var open = (delegate* unmanaged[Cdecl]<char*, char*, int, int, nint>)
                NativeLibrary.GetExport(bridge, "stt_open_v2");
            close = (delegate* unmanaged[Cdecl]<nint, void>)NativeLibrary.GetExport(bridge, "stt_close");
            transcribe = (delegate* unmanaged[Cdecl]<nint, byte*, nuint, byte*>)
                NativeLibrary.GetExport(bridge, "stt_transcribe");

            // 어댑터가 다국어 모델과 장치를 확인하고 VAD와 디코더를 모두 예열한다.
            fixed (char* path = model, detection = vad)
                session = open(path, detection, device, threads);
            if (session == 0) throw new InvalidOperationException("whisper.cpp 장치 또는 모델 초기화 실패");
            diagnostics = Diagnostics.TryAttach();
        }
        catch
        {
            Dispose();
            throw;
        }
    }

    internal string? Ticket() => diagnostics?.Ticket();

    internal void Record(string? ticket, int pcmBytes, string text) =>
        diagnostics?.Record(ticket, pcmBytes, text);

    internal string Transcribe(byte[] pcm)
    {
        lock (gate)
        {
            ObjectDisposedException.ThrowIf(session == 0, this);
            if (pcm.Length % 2 != 0) throw new ArgumentException("PCM16 샘플 경계가 맞지 않습니다.");
            if (!pcm.AsSpan().ContainsAnyExcept((byte)0)) return "";
            // 다음 호출이 덮어쓰는 어댑터의 문자열을 잠금 안에서 복사한다.
            // 긴 발화를 임의로 잘라 호출로 오인하지 않도록 길이는 봇이 판정한다.
            fixed (byte* samples = pcm)
            {
                var text = transcribe(session, samples, (nuint)(pcm.Length / 2));
                if (text == null) throw new InvalidOperationException("whisper.cpp 전사 실패");
                return Utf8.GetString(MemoryMarshal.CreateReadOnlySpanFromNullTerminated(text)).Trim();
            }
        }
    }

    public void Dispose()
    {
        lock (gate)
        {
            if (directory == 0) return;
            diagnostics?.Dispose();
            if (session != 0) close(session);
            session = 0;
            if (bridge != 0) NativeLibrary.Free(bridge);
            if (runtime != 0) NativeLibrary.Free(runtime);
            RemoveDllDirectory(directory);
            directory = 0;
        }
    }
}
