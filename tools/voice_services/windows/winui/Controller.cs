using System.ComponentModel;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using Microsoft.Win32.SafeHandles;

namespace RedVoiceTray;

#if TTS
internal sealed record VoiceSummary(string Backend, string Speaker, string CharacterId, double? Pitch, double? Speed)
{
    internal static VoiceSummary From(Dictionary<string, string> values)
    {
        string backend = values.GetValueOrDefault("TTS_BACKEND");
        if (backend == "qwen-character")
        {
            try
            {
                var profile = Character.Read(values.GetValueOrDefault("TTS_QWEN_CHARACTER"));
                return new(backend, null, profile.Id, profile.Pitch, profile.Speed);
            }
            catch (SetupError) { return null; }
        }

        VoiceSummary Preset(string key, string[] speakers)
        {
            string name = values.GetValueOrDefault(key);
            return speakers.Contains(name) ? new(backend, name, null, null, null) : null;
        }
        return backend switch
        {
            "qwen" => Preset("TTS_QWEN_SPEAKER", Settings.QwenSpeakers),
            "piper" => Preset("TTS_PIPER_SPEAKER", Settings.PiperSpeakers),
            "clova" => Preset("CLOVA_SPEAKER", Settings.Speakers),
            _ => null
        };
    }
}
#endif

internal sealed record Result(bool Success, string Message, string Revision, string State)
{
#if STT
    internal const string TraceUnavailable = "전사 기록 상태를 확인할 수 없습니다.";
    public int DebugSeconds { get; init; }
    public string DebugFile { get; init; } = "";
    public string DebugError { get; init; } = "";
#elif TTS
    public VoiceSummary Voice { get; init; }
#endif
}

internal static class Controller
{
    private static readonly SecurityIdentifier User = WindowsIdentity.GetCurrent().User;
    internal static readonly string Name = "RedVoice." + Tray.Role + "." + User.Value + "." +
        Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(
            Path.TrimEndingDirectorySeparator(Path.GetFullPath(Tray.DirectoryPath)).ToUpperInvariant())));

    // 로그인 세션과 부팅 작업이 같은 설치본을 제어한다. 다른 계정과 네트워크 로그온은 차단한다.
    private static NamedPipeServerStream CreatePipe()
    {
        var security = new PipeSecurity();
        security.SetOwner(User);
        security.AddAccessRule(new PipeAccessRule(new SecurityIdentifier(WellKnownSidType.NetworkSid, null),
            PipeAccessRights.FullControl, AccessControlType.Deny));
        security.AddAccessRule(new PipeAccessRule(User, PipeAccessRights.FullControl, AccessControlType.Allow));
        return NamedPipeServerStreamAcl.Create(Name, PipeDirection.InOut, 1,
            PipeTransmissionMode.Message, PipeOptions.Asynchronous, 0, 0, security);
    }

    [DllImport("kernel32.dll")]
    private static extern bool GetNamedPipeServerProcessId(SafePipeHandle pipe, out int pid);

    private static async Task<ReadOnlyMemory<byte>> ExchangeAsync(string name, string command, NativeJob job = null)
    {
        using var pipe = new NamedPipeClientStream(".", name, PipeDirection.InOut,
            PipeOptions.Asynchronous, TokenImpersonationLevel.Identification);
        int connectTimeout = command == "status" ? 1200 : 6000;
        await pipe.ConnectAsync(job == null ? connectTimeout : 500);
        if (!User.Equals(pipe.GetAccessControl().GetOwner(typeof(SecurityIdentifier))))
            throw new UnauthorizedAccessException();
        // 전사 기록 명령은 이번에 시작한 워커의 파이프에만 보낸다.
        if (job != null && (!GetNamedPipeServerProcessId(pipe.SafePipeHandle, out int pid) || !job.ContainsProcess(pid)))
            throw new UnauthorizedAccessException();
        pipe.ReadMode = PipeTransmissionMode.Message;
        using var timeout = new CancellationTokenSource(job == null ? 8000 : 1000);
        await pipe.WriteAsync(Encoding.ASCII.GetBytes(command), timeout.Token);
        var response = new byte[job == null ? 4096 : 256];
        int count = await pipe.ReadAsync(response, timeout.Token);
        if (count == 0 || !pipe.IsMessageComplete) throw new IOException();
        return response.AsMemory(0, count);
    }

    internal static async Task<Result> SendAsync(string command)
    {
        bool supported = command is "start" or "stop" or "restart" or "status" or "exit" or "update-exit";
#if STT
        supported |= command is "debug-start" or "debug-stop" or "debug-status";
#endif
        if (!supported)
            return new(false, "지원하지 않는 명령입니다.", "", "error");
        try
        {
            var response = await ExchangeAsync(Name, command);
            var result = JsonSerializer.Deserialize<Result>(response.Span);
            if (result != null) return result;
        }
        catch (TimeoutException) { return new(false, "백그라운드 작업에 연결할 수 없습니다.", "", "offline"); }
        catch (UnauthorizedAccessException) { return new(false, "작업을 실행한 Windows 계정을 확인하세요.", "", "error"); }
        catch (Exception e) when (e is IOException or OperationCanceledException or JsonException) { }
        return new(false, "제어 명령의 결과를 확인할 수 없습니다.", "", "error");
    }

    internal static async Task<int> HostAsync(CancellationToken stop)
    {
        NamedPipeServerStream pipe;
        try { pipe = CreatePipe(); }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException) { return 2; }
        using (pipe)
        using (var service = new Supervisor())
        {
            service.Start();
            while (!stop.IsCancellationRequested)
            {
                try
                {
                    var connection = pipe.WaitForConnectionAsync(stop);
                    while (!connection.IsCompleted)
                    {
                        service.Refresh();
                        await Task.WhenAny(connection, Task.Delay(1000, stop));
                    }
                    await connection;
                    if (await RespondAsync(pipe, service, stop)) break;
                }
                catch (OperationCanceledException) when (stop.IsCancellationRequested) { break; }
            }
        }
        return 0;
    }

    private static async Task<bool> RespondAsync(NamedPipeServerStream pipe, Supervisor service, CancellationToken stop)
    {
        bool exit = false;
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(stop);
        try
        {
            timeout.CancelAfter(2000);
            var buffer = new byte[16];
            int count = await pipe.ReadAsync(buffer, timeout.Token);
            if (count == 0 || !pipe.IsMessageComplete) return false;
            timeout.CancelAfter(Timeout.Infinite);
            string command = Encoding.ASCII.GetString(buffer, 0, count);
            service.Refresh();
            var result = await service.ActAsync(command);
            exit = result.Success && command is ("exit" or "update-exit");
            timeout.CancelAfter(2000);
            await pipe.WriteAsync(JsonSerializer.SerializeToUtf8Bytes(result), timeout.Token);
            // Disconnect는 아직 읽지 않은 응답을 버리므로 클라이언트가 읽고 닫을 때까지 기다린다.
            _ = await pipe.ReadAsync(buffer, timeout.Token);
        }
        catch (Exception e) when (e is IOException or OperationCanceledException) { }
        finally { pipe.Disconnect(); }
        return exit;
    }

    private sealed class Supervisor : IDisposable
    {
        private Worker worker;
        private Task<string> health;
        private long nextProbe;
        private long retryAt;
        private Result status = new(false, "중지됨", "", "stopped");

        internal async ValueTask<Result> ActAsync(string command)
        {
            switch (command)
            {
#if STT
                case "debug-start":
                case "debug-stop":
                case "debug-status":
                    if (command == "debug-start" && !status.Success)
                        return status with { Success = false, DebugError = "워커가 준비된 뒤 다시 시작하세요." };
                    if (worker != null) await UpdateTraceAsync(command);
                    return status with { Success = status.DebugError.Length == 0 };
#endif
                case "status":
#if STT
                    if (status.DebugSeconds > 0 || status.DebugError == Result.TraceUnavailable)
                        await UpdateTraceAsync("debug-status");
#endif
                    return status;
                case "update-exit":
                    if (!Tray.InstallLocked) return status with { Success = false };
#if STT
                    if (status.DebugSeconds > 0 || status.DebugError == Result.TraceUnavailable)
                        return status with { Success = false };
#endif
                    goto case "exit";
                case "exit":
                case "stop":
                    Stop();
                    return status with { Success = true };
                case "restart":
                    Stop();
                    goto case "start";
                case "start":
                    if (worker == null) Start();
                    return status with { Success = worker != null };
                default:
                    return new(false, "지원하지 않는 명령입니다.", "", "error");
            }
        }

#if STT
        private async Task UpdateTraceAsync(string command)
        {
            try
            {
                var response = await ExchangeAsync(worker.TracePipe, command, worker.Job);
                using var doc = JsonDocument.Parse(response);
                var data = doc.RootElement;
                int seconds = data.GetProperty("seconds").GetInt32();
                string file = data.GetProperty("file").GetString();
                bool error = data.GetProperty("error").GetBoolean();
                if (data.EnumerateObject().Count() != 3 || seconds is < 0 or > 600 ||
                    file == null || (seconds > 0 && file.Length == 0) ||
                    (file.Length != 0 && !Regex.IsMatch(file, @"\A[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}\.jsonl\z")))
                    throw new FormatException();
                status = status with
                {
                    DebugSeconds = seconds,
                    DebugFile = file,
                    DebugError = error ? "전사 기록에 실패했습니다. 파일과 권한을 확인하세요." : ""
                };
            }
            catch (Exception)
            {
                // 제어 응답이 유실되면 다음 조회에서 기록 여부만 다시 확인한다.
                status = status with { DebugError = Result.TraceUnavailable };
            }
        }
#endif

        internal void Start()
        {
            retryAt = 0;
            try
            {
                var snapshot = Settings.Read();
#if TTS
                // 실행 중에 새 설정을 저장해도 이 워커를 시작할 때의 목소리를 표시한다.
                var voice = VoiceSummary.From(snapshot.Values);
#endif
                worker = Worker.Start(snapshot);
                status = new(false, "워커를 시작하고 있습니다.", snapshot.Revision, "starting");
#if TTS
                status = status with { Voice = voice };
#endif
                nextProbe = 0;
            }
            catch (SetupError e)
            {
                Failed(e.Message switch
                {
                    "Missing worker or .venv; run the role installer" => "워커 또는 Python 가상환경이 없습니다. 설치 경로를 확인하세요.",
                    "Worker port is already in use" => "다른 프로그램이 포트를 사용 중입니다.",
                    "Cannot check worker port" => "워커 포트를 확인할 수 없습니다.",
                    _ => e.Message
                });
            }
            catch (Win32Exception e) { Failed($"워커를 실행할 수 없습니다. (Windows 오류 {e.NativeErrorCode})"); }
            catch (Exception) { Failed("설치 파일과 읽기 권한을 확인하세요."); }
        }

        private void Failed(string message)
        {
            status = new(false, message, "", "error");
            if (Tray.Scheduled) retryAt = Environment.TickCount64 + 60000;
        }

        private void Stop()
        {
            worker?.Dispose();
            worker = null;
            health = null;
            retryAt = 0;
            status = new(false, "중지됨", "", "stopped");
        }

        internal void Refresh()
        {
            if (retryAt != 0 && Environment.TickCount64 >= retryAt) Start();
            if (worker == null) return;
            if (worker.Job.HasExited(out uint code))
            {
                Stop();
                Failed($"워커가 종료됐습니다. 모델과 실행 환경을 확인하세요. (코드 {code})");
                return;
            }

            // 워커 응답이 느려도 중지 명령은 처리한다. 재시작하면 이전 검사의 결과를 폐기한다.
            if (health != null && health.IsCompleted)
            {
                string error = health.Result;
                if (error == null)
                    status = status with { Success = true, Message = "정상 동작 중", State = "ready" };
                else if (error != "Waiting for worker listener" || status.State != "starting")
                    status = status with { Success = false, Message = HealthMessage(error), State = "error" };
                health = null;
            }
            if (health == null && Environment.TickCount64 >= nextProbe)
            {
                health = Task.Run(worker.HealthError);
                nextProbe = Environment.TickCount64 + 1000;
            }
        }

        private static string HealthMessage(string error)
        {
            if (error.StartsWith("Health returned HTTP ", StringComparison.Ordinal))
                return $"워커 상태 확인에 실패했습니다. (HTTP {error[^3..]})";
            return error == "Could not verify worker connection"
                ? "워커가 소유한 연결인지 확인할 수 없습니다."
                : "워커에서 정상 응답을 받지 못했습니다.";
        }

        public void Dispose() => Stop();
    }
}
