using System.ComponentModel;
using System.IO.Pipes;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.Json;

namespace RedVoiceTray;

internal sealed record Result(bool Success, string Message, string Revision, string State);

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

    internal static async Task<Result> SendAsync(string command)
    {
        if (command is not ("start" or "stop" or "restart" or "status" or "exit"))
            return new(false, "지원하지 않는 명령입니다.", "", "error");
        try
        {
            using var pipe = new NamedPipeClientStream(".", Name, PipeDirection.InOut,
                PipeOptions.Asynchronous, TokenImpersonationLevel.Identification);
            await pipe.ConnectAsync(command == "status" ? 1200 : 6000);
            if (!User.Equals(pipe.GetAccessControl().GetOwner(typeof(SecurityIdentifier))))
                throw new UnauthorizedAccessException();
            pipe.ReadMode = PipeTransmissionMode.Message;
            using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(8));
            await pipe.WriteAsync(Encoding.ASCII.GetBytes(command), timeout.Token);
            var response = new byte[4096];
            int count = await pipe.ReadAsync(response, timeout.Token);
            if (count > 0 && pipe.IsMessageComplete)
            {
                var result = JsonSerializer.Deserialize<Result>(response.AsSpan(0, count));
                if (result != null) return result;
            }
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
            service.Act("start");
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
            var result = service.Act(command);
            exit = command == "exit";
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

        internal Result Act(string command)
        {
            switch (command)
            {
                case "status":
                    return status;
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

        private void Start()
        {
            retryAt = 0;
            try
            {
                var snapshot = Settings.Read();
                worker = Worker.Start(snapshot);
                status = new(false, "워커를 시작하고 있습니다.", snapshot.Revision, "starting");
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
                    status = new(true, "정상 동작 중", status.Revision, "ready");
                else if (error != "Waiting for worker listener" || status.State != "starting")
                    status = new(false, HealthMessage(error), status.Revision, "error");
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
