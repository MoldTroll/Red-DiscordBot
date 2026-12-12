using System.Diagnostics;

namespace RedVoice.Update;

internal class Tray(string root, string role) : IDisposable
{
    private Process? ui;
    internal bool Scheduled { get; } = File.Exists(Path.Combine(root, "scheduled.mode"));
    internal virtual bool Started => ui != null;
    internal virtual bool Running => ui is { HasExited: false };

    private Process Launch(string flag) => Process.Start(new ProcessStartInfo(
        Path.Combine(root, "desktop", $"RedVoice{role}.exe"))
    {
        WorkingDirectory = root, UseShellExecute = false, CreateNoWindow = true, ArgumentList = { flag }
    }) ?? throw new InvalidOperationException();

    internal virtual int Command(string flag)
    {
        using var process = Launch(flag);
        if (process.WaitForExit(45000)) return process.ExitCode;
        process.Kill();
        throw new TimeoutException();
    }

    internal void Require(string flag)
    {
        if (Command(flag) != 0) throw new InvalidOperationException();
    }

    internal virtual void Start()
    {
        ui = Launch("--tray");
        if (Scheduled)
        {
            // 이전 작업의 종료를 스케줄러가 반영할 때까지 잠시 기다린다.
            for (int attempt = 0; Command("--start") != 0; attempt++)
            {
                if (attempt == 2) throw new InvalidOperationException();
                Thread.Sleep(1000);
            }
        }
        var clock = Stopwatch.StartNew();
        while (Running && clock.Elapsed < TimeSpan.FromMinutes(3))
        {
            int status = Command("--update-ready");
            if (status == 0 && Running) return;
            if (status == 4) break;
            Thread.Sleep(1000);
        }
        throw new InvalidOperationException();
    }

    internal virtual void Stop()
    {
        if (ui is { HasExited: false })
        {
            try
            {
                Require("--exit");
                if (!ui.WaitForExit(30000)) throw new TimeoutException();
            }
            catch when (!ui.HasExited)
            {
                // 이 도우미가 직접 시작한 창만 강제 종료한다.
                ui.Kill();
                if (!ui.WaitForExit(10000)) throw new TimeoutException();
            }
        }
        ui?.Dispose();
        ui = null;
        Require("--update-stop");
    }

    public void Dispose() => ui?.Dispose();
}

internal static class Install
{
    private static void Move(string source, string target)
    {
        bool directory = Directory.Exists(source);
        Package.Plain(source, directory);
        var clock = Stopwatch.StartNew();
        while (true)
        {
            try
            {
                if (directory) Directory.Move(source, target);
                else File.Move(source, target);
                return;
            }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException &&
                clock.Elapsed < TimeSpan.FromSeconds(8))
            {
                // MCP 종료와 바이러스 검사 때문에 파일 잠금이 잠시 남을 수 있다.
                Thread.Sleep(250);
            }
        }
    }

    internal static string Apply(string root, string stage, string backup, string[] files, Tray tray)
    {
        var undo = new Stack<(string From, string To, bool Worker)>();
        void Restore(bool includeWorker)
        {
            while (undo.TryPeek(out var item) && (includeWorker || !item.Worker))
            {
                Move(item.From, item.To);
                undo.Pop();
            }
        }
        Directory.CreateDirectory(Path.Combine(backup, "desktop"));
        try
        {
            tray.Stop();
            foreach (string name in files)
            {
                string installed = Path.Combine(root, name);
                string saved = Path.Combine(backup, name);
                string incoming = Path.Combine(stage, name);
                if (Path.Exists(installed))
                {
                    Move(installed, saved);
                    undo.Push((saved, installed, name == Package.Worker));
                }
                Move(incoming, installed);
                undo.Push((installed, incoming, name == Package.Worker));
            }
            if (!tray.Scheduled) tray.Require("--check");
            tray.Start();
            return "ok";
        }
        catch
        {
            if (tray.Started)
            {
                try { tray.Stop(); }
                catch when (!tray.Running)
                {
                    // 새 앱의 명령이 고장 나도 이전 실행 파일로 워커 종료를 확인한 뒤 교체한다.
                    Restore(includeWorker: false);
                    tray.Require("--update-stop");
                }
            }
            Restore(includeWorker: true);
            tray.Start();
            return "rollback";
        }
    }
}
