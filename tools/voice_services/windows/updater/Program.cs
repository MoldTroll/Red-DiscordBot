using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;

namespace RedVoice.Update;

internal static class Program
{
    private static FileStream Lock(string file)
    {
        try
        {
            return new(file, FileMode.CreateNew, FileAccess.Write, FileShare.None, 4096, FileOptions.DeleteOnClose);
        }
        catch (IOException) when (Path.Exists(file)) { throw new Refused("BUSY"); }
    }

    private static int Main(string[] args)
    {
        if (args is not ["--zip", var zip, "--sha256", var sha, "--version", var version, "--role", var role,
            "--arch", var arch, "--pid", var id] || role is not ("STT" or "TTS") || arch is not ("x64" or "arm64") ||
            arch != RuntimeInformation.ProcessArchitecture.ToString().ToLowerInvariant() || !int.TryParse(id, out int pid))
            return 2;
        string path = Environment.ProcessPath!;
        var helper = Directory.GetParent(path)!;
        return Run(new Package(helper.Parent!.FullName, zip, sha, role, arch, version), pid, helper.Name);
    }

    internal static int Run(Package package, int pid, string helperName)
    {
        bool ready = false;
        string root = package.Root;
        try
        {
            Package.NoLinks(root);
            using var install = Lock(Path.Combine(root, ".install-redvoice.lock"));
            using var settings = Lock(Path.Combine(root, "voice-settings.json.lock"));
            string work = Path.Combine(root, $".voice-update-{Guid.NewGuid():N}");
            string stage = Path.Combine(work, "stage");
            string backup = Path.Combine(work, "backup");
            string? result = null;
            Directory.CreateDirectory(stage);
            try
            {
                string[] files = package.Stage(stage);
                using var tray = new Tray(root, package.Role);
                // 부모가 끝나기 전에 프로세스 핸들을 열어 PID 재사용을 피한다.
                using var parent = Process.GetProcessById(pid);
                _ = parent.SafeHandle;
                Console.WriteLine("READY");
                Console.Out.Flush();
                ready = true;
                if (Task.Run(Console.ReadLine).WaitAsync(TimeSpan.FromMinutes(2)).GetAwaiter().GetResult() != "APPLY")
                    return 1;
                result = "failed";
                if (parent.WaitForExit(45000)) result = Install.Apply(root, stage, backup, files, tray);
                return result == "ok" ? 0 : 1;
            }
            finally
            {
                if (result != null)
                {
                    string temporary = Path.Combine(work, "result");
                    File.WriteAllText(temporary, result + "\n" + helperName, Encoding.ASCII);
                    File.Move(temporary, Path.Combine(root, ".voice-update-result"), overwrite: true);
                }
                // 복원을 확인하지 못한 경우 남은 백업과 작업본을 수동 복구용으로 보존한다.
                if (result != "failed" || !Directory.Exists(backup))
                    try { Directory.Delete(work, recursive: true); }
                    catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
            }
        }
        catch (Exception error)
        {
            if (!ready)
                Console.WriteLine("FAILED:" + (error switch
                {
                    Refused refused => refused.Message,
                    JsonException or InvalidDataException => "ARCHIVE",
                    _ => "INSTALL"
                }));
            return 1;
        }
    }
}
