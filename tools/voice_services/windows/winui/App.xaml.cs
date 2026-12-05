using System.Diagnostics;
using System.Text;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.Win32;

namespace RedVoiceTray;

internal static class Tray
{
#if STT
    internal const string Role = "STT", Script = "service_stt.py";
    internal const int DefaultPort = 8765;
#else
    internal const string Role = "TTS", Script = "service_tts.py";
    internal const int DefaultPort = 8766;
#endif
    internal static readonly string DirectoryPath = Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, ".."));
    internal static readonly bool Scheduled = File.Exists(Path.Combine(DirectoryPath, "scheduled.mode"));
    private static string TaskName => "RedVoice-" + Role;
    private static string EventName => @"Local\" + Controller.Name;

    [STAThread]
    private static int Main(string[] args)
    {
        try
        {
            if (args.Length == 0 || args is ["--settings"] or ["--tray"])
                return Desktop(args is ["--tray"]);
            if (Console.IsOutputRedirected && args is not ["--background"])
                Console.OutputEncoding = new UTF8Encoding(false);
            switch (args)
            {
                case ["--mcp"] or ["--mcp", "--write"]:
                    return Mcp.RunAsync(args.Length == 2).GetAwaiter().GetResult();
                case ["--background"]:
                    return Controller.HostAsync(CancellationToken.None).GetAwaiter().GetResult();
                case ["--revision"]:
                    Console.WriteLine(Settings.Read().Revision);
                    return 0;
                case ["--check"]:
                    Settings.Validate(Settings.Read());
                    return 0;
                case ["--apply", var file, "--expect", var revision]:
                    Console.WriteLine(Settings.Apply(revision, Settings.LoadPatch(file)).Revision);
                    return 0;
                case ["--login-on"] or ["--login-off"]:
                    SetLogin(args[0] == "--login-on");
                    return 0;
                case ["--exit"]:
                    if (EventWaitHandle.TryOpenExisting(EventName + ".exit", out var exit))
                    {
                        using (exit) exit.Set();
                        return 0;
                    }
                    if (Scheduled) return 1;
                    break;
                case ["--status"] or ["--start"] or ["--restart"] or ["--stop"]:
                    break;
                default: return 3;
            }
            var result = Command(args[0][2..]).GetAwaiter().GetResult();
            Console.WriteLine(result.Message);
            return result.Success ? 0 : 1;
        }
        catch (SetupError error) { Console.Error.WriteLine(error.Message); }
        catch (Exception) { Console.Error.WriteLine("설치 폴더와 실행 권한을 확인하세요."); }
        return 1;
    }

    internal static async Task<Result> Command(string command)
    {
        var result = await Controller.SendAsync(command);
        if (!Scheduled || result.State != "offline" || command is not ("start" or "restart"))
            return result;
        var info = new ProcessStartInfo(Path.Combine(Environment.SystemDirectory, "schtasks.exe"))
        {
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            ArgumentList = { "/Run", "/TN", TaskName }
        };
        using var process = Process.Start(info);
        await Task.WhenAll(process.WaitForExitAsync(), process.StandardOutput.BaseStream.CopyToAsync(Stream.Null),
            process.StandardError.BaseStream.CopyToAsync(Stream.Null));
        if (process.ExitCode != 0) return new(false, "Windows 예약 작업과 실행 권한을 확인하세요.", "", "error");
        return new(true, "예약 작업을 시작하고 있습니다.", "", "starting");
    }

    private const string Run = @"Software\Microsoft\Windows\CurrentVersion\Run";
    private static string LoginCommand => "\"" + Environment.ProcessPath + "\" --tray";

    internal static bool StartsAtLogin()
    {
        using var key = Registry.CurrentUser.OpenSubKey(Run);
        return string.Equals(key?.GetValue(TaskName) as string, LoginCommand, StringComparison.OrdinalIgnoreCase);
    }

    internal static void SetLogin(bool enabled)
    {
        using var key = Registry.CurrentUser.CreateSubKey(Run);
        if (key.GetValue(TaskName) != null && !StartsAtLogin())
            throw new SetupError("다른 설치 폴더에서 로그인 자동 시작을 사용 중입니다.");
        if (enabled) key.SetValue(TaskName, LoginCommand);
        else key.DeleteValue(TaskName, false);
    }

    private static int Desktop(bool hidden)
    {
        using var show = new EventWaitHandle(false, EventResetMode.AutoReset, EventName, out bool first);
        if (!first)
        {
            if (!hidden) show.Set();
            return 2;
        }
        using var exit = new EventWaitHandle(false, EventResetMode.AutoReset, EventName + ".exit");
        using var stop = new CancellationTokenSource();
        var host = Scheduled ? null : Task.Run(() => Controller.HostAsync(stop.Token));
        try
        {
            WinRT.ComWrappersSupport.InitializeComWrappers();
            Application.Start(_ =>
            {
                var queue = DispatcherQueue.GetForCurrentThread();
                SynchronizationContext.SetSynchronizationContext(new DispatcherQueueSynchronizationContext(queue));
                new App(hidden, show, exit);
            });
        }
        finally
        {
            stop.Cancel();
            host?.Wait(TimeSpan.FromSeconds(5));
        }
        return 0;
    }
}

public partial class App : Application
{
    private readonly bool hidden;
    private readonly EventWaitHandle show, exit;
    private SettingsWindow window;

    internal App(bool hidden, EventWaitHandle show, EventWaitHandle exit)
    {
        this.hidden = hidden;
        this.show = show;
        this.exit = exit;
        InitializeComponent();
    }

    protected override void OnLaunched(LaunchActivatedEventArgs args)
    {
        window = new SettingsWindow(show, exit);
        if (!hidden) window.Open();
    }
}
