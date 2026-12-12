using System.Security.Principal;
using System.Text;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.Win32;

namespace RedVoiceTray;

internal static class Tray
{
#if STT
    internal const string Role = "STT";
    internal const int DefaultPort = 8765;
#else
    internal const string Role = "TTS";
    internal const int DefaultPort = 8766;
#endif
    internal static readonly string DirectoryPath = Path.GetDirectoryName(Path.TrimEndingDirectorySeparator(AppContext.BaseDirectory));
    internal static readonly bool Scheduled = File.Exists(Path.Combine(DirectoryPath, "scheduled.mode"));
    private static string TaskName => "RedVoice-" + Role;
    private static string EventName => @"Local\" + Controller.Name;
    internal static string UpdatingMcp => @"Global\" + Controller.Name + ".update";
    internal static bool InstallLocked => File.Exists(Path.Combine(DirectoryPath, ".install-redvoice.lock"));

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
                case ["--version"]:
                    Console.WriteLine(VoiceReleases.CurrentVersion);
                    return 0;
                case ["--update-check"]:
                    var release = VoiceReleases.CheckAsync().GetAwaiter().GetResult();
                    Console.WriteLine(System.Text.Json.JsonSerializer.Serialize(new
                    {
                        current = VoiceReleases.CurrentVersion.ToString(),
                        available = release?.Version.ToString(),
                        asset = VoiceReleases.AssetName
                    }));
                    return 0;
                case ["--update-ready"]:
                    if (!EventWaitHandle.TryOpenExisting(EventName + ".ready", out var ready)) return 1;
                    using (ready) if (!ready.WaitOne(0)) return 1;
                    if (!VoiceReleases.InstalledVersionMatches()) return 4;
                    var health = Controller.SendAsync("status").GetAwaiter().GetResult();
                    if (health.State == "error") return 4;
                    return health.State == "ready" && health.Revision == Settings.Read().Revision ? 0 : 1;
                case ["--update-stop"]:
                    return StopForUpdate().GetAwaiter().GetResult();
#if STT
                case ["--debug-start"] or ["--debug-stop"] or ["--debug-status"]:
                    var debug = Controller.SendAsync(args[0][2..]).GetAwaiter().GetResult();
                    Console.WriteLine(System.Text.Json.JsonSerializer.Serialize(new
                    {
                        active = debug.Success ? debug.DebugSeconds > 0 : (bool?)null,
                        remaining_seconds = debug.Success ? debug.DebugSeconds : (int?)null,
                        file = debug.DebugFile,
                        error = !debug.Success && debug.DebugError.Length == 0 ? debug.Message : debug.DebugError
                    }));
                    return debug.Success ? 0 : 1;
#endif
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
        try
        {
            await Task.Run(() => { CheckedTask().Run(null); });
            return await Controller.SendAsync("start");
        }
        catch (Exception)
        {
            return new(false, "예약 작업의 설치 경로, 계정 및 실행 권한을 확인하세요.", "", "error");
        }
    }

    private static async Task<int> StopForUpdate()
    {
        if (!InstallLocked) return 1;
        if (EventWaitHandle.TryOpenExisting(EventName, out var desktop))
        {
            desktop.Dispose();
            return 1;
        }
        using var signal = new EventWaitHandle(false, EventResetMode.ManualReset, UpdatingMcp);
        signal.Set();
        static (int, int) InspectTask()
        {
            var task = CheckedTask();
            return ((int)task.State, (int)task.GetInstances(0).Count);
        }

        // 상태 요청이 시간 초과된 것만으로는 종료를 확인할 수 없다.
        var state = await Controller.SendAsync("status");
        if (state.State != "offline" && !(await Controller.SendAsync("update-exit")).Success) return 1;
        for (int i = 0; i < 6; i++)
        {
            if (UpdateStop.Confirmed(state.State, Controller.CreatePipe, Scheduled ? InspectTask : null)) return 0;
            if (i == 5) break;
            await Task.Delay(250);
            state = await Controller.SendAsync("status");
        }
        return 1;
    }

    internal static void CheckUpdateTask()
    {
        if (!Scheduled) return;
        var task = CheckedTask();
        if (!task.Enabled || !task.Definition.Settings.AllowDemandStart)
            throw new SetupError("예약 작업이 꺼져 있거나 요청 시 시작할 수 없습니다. 작업 설정을 확인하세요.");
    }

    private static dynamic CheckedTask()
    {
        dynamic scheduler = Activator.CreateInstance(Type.GetTypeFromProgID("Schedule.Service", true));
        scheduler.Connect();
        dynamic task = scheduler.GetFolder(@"\").GetTask(TaskName);
        dynamic definition = task.Definition;
        string account = definition.Principal.UserId;
        var user = account.StartsWith("S-1-", StringComparison.Ordinal)
            ? new SecurityIdentifier(account)
            : (SecurityIdentifier)new NTAccount(account).Translate(typeof(SecurityIdentifier));
        if (user != WindowsIdentity.GetCurrent().User || definition.Principal.RunLevel != 0 ||
            definition.Actions.Count != 1)
            throw new UnauthorizedAccessException();

        dynamic action = definition.Actions.Item(1);
        string program = action.Path;
        string args = action.Arguments;
        bool direct = string.Equals(program, Environment.ProcessPath, StringComparison.OrdinalIgnoreCase)
            && args == "--background";
        if (!direct) throw new UnauthorizedAccessException();
        return task;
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
        // 같은 계정의 모든 설치본과 세션이 공유하는 로그인 항목을 직렬로 갱신한다.
        var appData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        using var gate = new FileStream(Path.Combine(appData, TaskName + ".lock"), FileMode.CreateNew,
            FileAccess.Write, FileShare.None, 4096, FileOptions.DeleteOnClose);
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
        using var ready = new EventWaitHandle(false, EventResetMode.ManualReset, EventName + ".ready");
        using var stop = new CancellationTokenSource();
        var host = Scheduled ? null : Task.Run(() => Controller.HostAsync(stop.Token));
        try
        {
            WinRT.ComWrappersSupport.InitializeComWrappers();
            Application.Start(_ =>
            {
                var queue = DispatcherQueue.GetForCurrentThread();
                SynchronizationContext.SetSynchronizationContext(new DispatcherQueueSynchronizationContext(queue));
                new App(hidden, show, exit, ready);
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
    private readonly EventWaitHandle show, exit, ready;
    private SettingsWindow window;

    internal App(bool hidden, EventWaitHandle show, EventWaitHandle exit, EventWaitHandle ready)
    {
        this.hidden = hidden;
        this.show = show;
        this.exit = exit;
        this.ready = ready;
        InitializeComponent();
    }

    protected override void OnLaunched(LaunchActivatedEventArgs args)
    {
        window = new SettingsWindow(show, exit);
        if (!hidden) window.Open();
        ready.Set();
    }
}
