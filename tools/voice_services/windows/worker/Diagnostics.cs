using System.Globalization;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.RegularExpressions;
using Microsoft.Win32.SafeHandles;

namespace RedVoice.Worker;

// 시작과 완료가 모두 같은 10분 구간에 속하고 발화별 동의가 있을 때만 원문을 남긴다.
internal sealed class Diagnostics(string root, TimeProvider clock) : IDisposable
{
    private static readonly TimeSpan Window = TimeSpan.FromMinutes(10);
    private static readonly JsonSerializerOptions JsonLines = new() { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping };
    private readonly object gate = new();
    private readonly CancellationTokenSource stop = new();
    private Task? server;
    private ITimer? expiry;
    private SafeFileHandle? parent, directory;
    private FileStream? output;
    private string filename = "";
    private bool failed;
    private long start;

    [DllImport("kernel32.dll")]
    private static extern bool GetNamedPipeClientProcessId(SafePipeHandle pipe, out int pid);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern SafeFileHandle CreateFileW(string path, uint access, FileShare share,
        nint security, FileMode mode, uint flags, nint template);

    private static SecurityIdentifier Account()
    {
        using var identity = WindowsIdentity.GetCurrent();
        return identity.User ?? throw new UnauthorizedAccessException();
    }

    internal static Diagnostics? TryAttach()
    {
        string? name = Environment.GetEnvironmentVariable("REDVOICE_STT_TRACE_PIPE");
        string? pid = Environment.GetEnvironmentVariable("REDVOICE_STT_TRACE_PID");
        Environment.SetEnvironmentVariable("REDVOICE_STT_TRACE_PIPE", null);
        Environment.SetEnvironmentVariable("REDVOICE_STT_TRACE_PID", null);
        if (!Regex.IsMatch(name ?? "", @"\ARedVoice\.Trace\.[0-9a-f]{32}\z") ||
            !int.TryParse(pid, NumberStyles.None, CultureInfo.InvariantCulture, out int supervisor) ||
            supervisor <= 0) return null;

        try
        {
            string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            if (!Path.IsPathFullyQualified(local)) return null;
            var account = Account();
            var acl = new PipeSecurity();
            acl.SetOwner(account);
            acl.SetAccessRuleProtection(true, false);
            acl.AddAccessRule(new(new SecurityIdentifier(WellKnownSidType.NetworkSid, null),
                PipeAccessRights.FullControl, AccessControlType.Deny));
            acl.AddAccessRule(new(account, PipeAccessRights.FullControl, AccessControlType.Allow));
            var pipe = NamedPipeServerStreamAcl.Create(name!, PipeDirection.InOut, 1,
                PipeTransmissionMode.Message, PipeOptions.Asynchronous | PipeOptions.FirstPipeInstance,
                16, 512, acl);
            var trace = new Diagnostics(Path.Combine(local, "RedVoice"), TimeProvider.System);
            trace.server = trace.ServeAsync(pipe, supervisor);
            return trace;
        }
        catch
        {
            // 진단을 열지 못해도 전사 자체는 제공한다. 트레이가 제어 연결 실패를 표시한다.
            return null;
        }
    }

    private async Task ServeAsync(NamedPipeServerStream pipe, int supervisor)
    {
        using (pipe)
        try
        {
            byte[] command = new byte[16];
            while (!stop.IsCancellationRequested)
            {
                await pipe.WaitForConnectionAsync(stop.Token);
                try
                {
                    if (!GetNamedPipeClientProcessId(pipe.SafePipeHandle, out int pid) || pid != supervisor)
                        continue;
                    using var timeout = CancellationTokenSource.CreateLinkedTokenSource(stop.Token);
                    timeout.CancelAfter(2000);
                    int count = await pipe.ReadAsync(command, timeout.Token);
                    if (count == 0 || !pipe.IsMessageComplete) continue;
                    byte[]? reply = Command(Encoding.ASCII.GetString(command, 0, count));
                    if (reply == null) continue;
                    await pipe.WriteAsync(reply, timeout.Token);
                    // 클라이언트가 응답을 읽고 닫기 전에 Disconnect하면 메시지가 사라진다.
                    _ = await pipe.ReadAsync(command, timeout.Token);
                }
                catch (Exception ex) when (ex is IOException or OperationCanceledException) { }
                finally { pipe.Disconnect(); }
            }
        }
        catch (Exception ex) when (ex is IOException or OperationCanceledException) { }
        finally { lock (gate) Close(); }
    }

    private static SafeFileHandle LockDirectory(DirectoryInfo path, DirectorySecurity acl)
    {
        path.Create(acl);
        // 반환한 핸들을 기록 종료까지 유지하고 삭제 공유를 금지해 디렉터리 교체를 막는다.
        const uint genericRead = 0x80000000, backupSemantics = 0x02000000, openReparsePoint = 0x00200000;
        var handle = CreateFileW(path.FullName, genericRead, FileShare.ReadWrite, 0, FileMode.Open,
            backupSemantics | openReparsePoint, 0);
        try
        {
            const FileAttributes mask = FileAttributes.Directory | FileAttributes.ReparsePoint;
            if (handle.IsInvalid || (File.GetAttributes(handle) & mask) != FileAttributes.Directory)
                throw new UnauthorizedAccessException();
            return handle;
        }
        catch
        {
            handle.Dispose();
            throw;
        }
    }

    private static void Verify(FileSystemSecurity acl, SecurityIdentifier user)
    {
        var descriptor = new RawSecurityDescriptor(acl.GetSecurityDescriptorBinaryForm(), 0);
        if (descriptor.Owner != user || !acl.AreAccessRulesProtected ||
            descriptor.DiscretionaryAcl is not { Count: 1 } rules ||
            rules[0] is not CommonAce { AceType: AceType.AccessAllowed } rule ||
            !user.Equals(rule.SecurityIdentifier))
            throw new UnauthorizedAccessException();
    }

    private void Open()
    {
        var account = Account();
        string sddl = $"O:{account.Value}D:P(A;;FA;;;{account.Value})";
        var acl = new DirectorySecurity();
        acl.SetSecurityDescriptorSddlForm(sddl);
        var child = new DirectoryInfo(Path.Combine(root, "STT-Diagnostics"));
        parent = LockDirectory(new DirectoryInfo(root), acl);
        directory = LockDirectory(child, acl);
        Verify(child.GetAccessControl(), account);

        string date = clock.GetUtcNow().ToString("yyyyMMdd'T'HHmmss'Z'", CultureInfo.InvariantCulture);
        string name = $"{date}-{Guid.NewGuid():N}.jsonl";
        var fileAcl = new FileSecurity();
        fileAcl.SetSecurityDescriptorSddlForm(sddl);
        output = new FileInfo(Path.Combine(child.FullName, name)).Create(FileMode.CreateNew,
            FileSystemRights.Write | FileSystemRights.ReadPermissions, FileShare.None, 1,
            FileOptions.None, fileAcl);
        Verify(output.GetAccessControl(), account);
        File.SetAttributes(output.SafeFileHandle, FileAttributes.NotContentIndexed);
        filename = name;
        start = clock.GetTimestamp();
        expiry = clock.CreateTimer(_ => Ticket(), null, Window, TimeSpan.FromSeconds(1));
    }

    private void Close()
    {
        expiry?.Dispose();
        expiry = null;
        output?.Dispose();
        output = null;
        directory?.Dispose();
        directory = null;
        parent?.Dispose();
        parent = null;
    }

    private TimeSpan Remaining()
    {
        if (output == null) return TimeSpan.Zero;
        var left = Window - clock.GetElapsedTime(start);
        if (left > TimeSpan.Zero) return left;
        Close();
        return TimeSpan.Zero;
    }

    internal byte[]? Command(string action)
    {
        lock (gate)
        {
            if (action == "debug-stop") Close();
            else if (action == "debug-start")
            {
                if (Remaining() == TimeSpan.Zero)
                {
                    failed = false;
                    filename = "";
                    try { Open(); }
                    catch { failed = true; Close(); }
                }
            }
            else if (action != "debug-status") return null;
            return JsonSerializer.SerializeToUtf8Bytes(new
            {
                seconds = (int)Math.Ceiling(Remaining().TotalSeconds), file = filename, error = failed
            });
        }
    }

    internal string? Ticket()
    {
        lock (gate) return Remaining() == TimeSpan.Zero ? null : filename;
    }

    internal void Record(string? ticket, int pcmBytes, string text)
    {
        if (ticket == null) return;
        lock (gate)
        {
            if (ticket != Ticket()) return;
            try
            {
                var row = new { timestamp = clock.GetUtcNow(), duration_ms = pcmBytes / 32d, text };
                byte[] data = Encoding.UTF8.GetBytes(JsonSerializer.Serialize(row, JsonLines) + "\n");
                if (ticket == Ticket()) output!.Write(data);
            }
            catch { failed = true; Close(); }
        }
    }

    public void Dispose()
    {
        stop.Cancel();
        server?.GetAwaiter().GetResult();
        stop.Dispose();
        lock (gate) Close();
    }
}
