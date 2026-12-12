using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text.Json;
using RedVoice.Worker;

internal static class EngineChecks
{
    private sealed class Clock : TimeProvider
    {
        public long Milliseconds { get; set; }
        public override long GetTimestamp() => Milliseconds;
        public override long TimestampFrequency => 1000;
    }

    private static void Check(bool passed)
    {
        if (!passed) throw new InvalidOperationException("음성 엔진 회귀 검사 실패");
    }

    internal static void Run()
    {
        var working = Directory.CreateTempSubdirectory();
        try
        {
            CheckPiper(working.FullName);
            CheckRecording(working.FullName);
        }
        finally { working.Delete(true); }
    }

    private static void CheckPiper(string path)
    {
        Check(Piper.Chunks("가$\ue103^😀 Ｂ2!!").SequenceEqual(["가 비이!"]));
        Check(Piper.Chunks(new string('각', 200)).SequenceEqual(Enumerable.Repeat(new string('각', 40), 5)));
        foreach (string invalid in new[] { "", "?!😄", "^$_\ue103", "\u115f", new string('가', 201), new string('W', 200) })
        {
            try { Piper.Chunks(invalid); }
            catch (ArgumentException) { continue; }
            throw new InvalidOperationException("Piper Plus가 잘못된 텍스트를 수락했습니다.");
        }

        using var table = JsonDocument.Parse("""
            {"res":{"길이":5,"노브":{"자리":0,"배수":0.5},"감정꼬리":{"자리":3,"배수":1}},
             "감정":{"기쁨":80},"노브표":{"80":[2,4]},"꼬리표":{"80":[-1,-2]}}
            """);
        Check(Piper.Vector(table.RootElement, null).All(v => v == 0));
        Check(Piper.Vector(table.RootElement, "기쁨").SequenceEqual([1f, 2, 0, -1, -2]));

        var sample = new PiperModels.Asset("sample", 4, Convert.ToHexString(SHA256.HashData("good"u8)));
        File.WriteAllBytes(Path.Combine(path, sample.Name), "good"u8);
        Check(sample.Read(path).AsSpan().SequenceEqual("good"u8));
        File.WriteAllBytes(Path.Combine(path, sample.Name), "evil"u8);
        try { sample.Read(path); }
        catch (InvalidDataException) { return; }
        throw new InvalidOperationException("Piper Plus가 변경된 파일을 허용했습니다.");
    }

    private static void CheckRecording(string path)
    {
        var clock = new Clock();
        string root = Path.Combine(path, "RedVoice");
        string directory = Path.Combine(root, "STT-Diagnostics");
        using var diagnostics = new Diagnostics(root, clock);
        JsonElement Command(string action) => JsonSerializer.Deserialize<JsonElement>(diagnostics.Command(action)!);
        Check(diagnostics.Ticket() == null && !Directory.Exists(directory));
        Check(diagnostics.Command("other") == null);
        Check(Command("debug-start").GetProperty("seconds").GetInt32() == 600);
        string ticket = diagnostics.Ticket()!;
        diagnostics.Record(null, 0, "동의 없음");
        diagnostics.Record(ticket, 2, "");
        const string spoken = "가상 입력?!\t\n끝…";
        diagnostics.Record(ticket, 6400, spoken);

        clock.Milliseconds = 599500;
        Check(Command("debug-start").GetProperty("seconds").GetInt32() == 1);
        clock.Milliseconds = 600000;
        diagnostics.Record(ticket, 0, "만료");
        Check(diagnostics.Ticket() == null);
        string file = Path.Combine(directory, ticket);
        using var account = WindowsIdentity.GetCurrent();
        foreach (FileSystemSecurity acl in new FileSystemSecurity[]
            { new DirectoryInfo(directory).GetAccessControl(), new FileInfo(file).GetAccessControl() })
        {
            var rules = acl.GetAccessRules(true, true, typeof(SecurityIdentifier));
            Check(acl.AreAccessRulesProtected && acl.GetOwner(typeof(SecurityIdentifier)) == account.User &&
                rules.Count == 1 && rules[0] is FileSystemAccessRule { AccessControlType: AccessControlType.Allow } rule &&
                rule.IdentityReference == account.User);
        }
        Check(File.GetAttributes(file).HasFlag(FileAttributes.NotContentIndexed));
        var rows = File.ReadAllLines(file).Select(line => JsonSerializer.Deserialize<JsonElement>(line)).ToArray();
        Check(rows.Length == 2 && rows[0].GetProperty("duration_ms").GetDouble() == 0.0625 &&
            rows[0].GetProperty("text").GetString() == "");
        Check(rows[1].EnumerateObject().Count() == 3 && rows[1].GetProperty("text").GetString() == spoken &&
            rows[1].GetProperty("timestamp").GetDateTimeOffset().Offset == TimeSpan.Zero &&
            rows[1].GetProperty("duration_ms").GetDouble() == 200);

        string restarted = Command("debug-start").GetProperty("file").GetString()!;
        diagnostics.Record(ticket, 2, "이전 구간");
        Check(Command("debug-stop").GetProperty("seconds").GetInt32() == 0);
        Check(ticket != restarted && new FileInfo(Path.Combine(directory, restarted)).Length == 0);

        // 일반 상속 권한으로 미리 만든 폴더에는 원문 파일을 만들지 않는다.
        string other = Path.Combine(path, "Other");
        var inherited = Directory.CreateDirectory(Path.Combine(other, "STT-Diagnostics"));
        using var untrusted = new Diagnostics(other, clock);
        var status = JsonSerializer.Deserialize<JsonElement>(untrusted.Command("debug-start")!);
        Check(status.GetProperty("error").GetBoolean() && untrusted.Ticket() == null && !inherited.EnumerateFiles().Any());
    }
}
