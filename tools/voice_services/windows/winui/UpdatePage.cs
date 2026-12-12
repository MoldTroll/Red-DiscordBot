using System.Diagnostics;
using System.Runtime.InteropServices;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace RedVoiceTray;

internal sealed partial class SettingsWindow
{
    private static string UpdatePath(string file) => Path.Combine(Tray.DirectoryPath, file);
    private static readonly string Disabled = UpdatePath(".voice-updates-disabled");
    private readonly CancellationTokenSource updateLifetime = new();
    private DateTime nextCheck = DateTime.MinValue;
    private VoiceRelease release;
    private Version notified;
    private bool checkingUpdate, installingUpdate;
    private string updateMessage = "아직 확인하지 않았습니다.";
    private string updateResult;
    private const string HelperExe = "RedVoice.Update.exe";

    private static void RemoveHelper(string directory)
    {
        if (!Directory.Exists(directory) || File.GetAttributes(directory).HasFlag(FileAttributes.ReparsePoint)) return;
        File.Delete(Path.Combine(directory, HelperExe));
        Directory.Delete(directory);
    }

    private void UpdateTick()
    {
        if (Tray.InstallLocked || closing || installingUpdate) return;
        string file = UpdatePath(".voice-update-result");
        if (File.Exists(file))
        {
            try
            {
                var info = new FileInfo(file);
                string[] lines = info.Length <= 128 && !info.Attributes.HasFlag(FileAttributes.ReparsePoint)
                    ? File.ReadAllLines(file) : [];
                string code = lines.FirstOrDefault();
                string message = code switch
                {
                    "ok" => $"{VoiceReleases.CurrentVersion} 업데이트와 워커 시작을 확인했습니다.",
                    "rollback" => "업데이트에 실패해 이전 버전으로 복구했습니다.",
                    "failed" => "업데이트를 완료하지 못했습니다. 워커 상태와 설치 폴더를 확인하세요.",
                    _ => null
                };
                if (message != null)
                {
                    // 도우미가 종료되기 전에 파일이 잠겨 있으면 다음 상태 검사에서 다시 시도한다.
                    const string prefix = ".voice-updater-";
                    if (lines is [_, var helper] && helper.StartsWith(prefix, StringComparison.Ordinal) &&
                        Guid.TryParseExact(helper[prefix.Length..], "N", out var id))
                        RemoveHelper(UpdatePath($"{prefix}{id:N}"));
                    File.Delete(file);
                    updateResult = message;
                    icon.NotifyUpdate(message);
                    RefreshUpdates();
                }
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }
        if (DateTime.UtcNow >= nextCheck && !checkingUpdate)
        {
            nextCheck = DateTime.UtcNow.AddHours(6);
            // 패키지 검사·시험 실행에서는 GitHub에 자동 접속하지 않는다.
            if (!File.Exists(Disabled) && File.Exists(UpdatePath("voice-profile.txt")))
                _ = CheckRelease();
        }
    }

    private void RefreshUpdates()
    {
        if (!closing && PageIndex == 4) Render();
    }

    private async Task CheckRelease()
    {
        if (checkingUpdate || installingUpdate || closing) return;
        checkingUpdate = true;
        updateMessage = "GitHub에서 정식 버전을 확인하고 있습니다…";
        RefreshUpdates();
        try
        {
            var latest = await VoiceReleases.CheckAsync(updateLifetime.Token);
            if (closing) return;
            release = latest;
            icon.NewVersion = latest?.Version;
            updates.InfoBadge = latest == null ? null : new InfoBadge();
            updateMessage = latest == null ? "이 설치본에 맞는 새 배포본이 없습니다."
                : $"새 버전 {latest.Version} · {latest.Size / 1048576.0:N1} MB";
            if (latest != null && notified != latest.Version)
            {
                notified = latest.Version;
                icon.NotifyUpdate($"{latest.Version} 버전이 나왔습니다. 클릭하면 업데이트 화면이 열립니다.");
            }
        }
        catch (SetupError error) { updateMessage = error.Message; }
        catch (Exception) { updateMessage = "업데이트를 확인하지 못했습니다. 잠시 후 다시 시도하세요."; }
        finally
        {
            checkingUpdate = false;
            nextCheck = DateTime.UtcNow.AddHours(6);
            RefreshUpdates();
        }
    }

    private void Updates(StackPanel card)
    {
        card.Children.Add(Text($"Red {Tray.Role} {VoiceReleases.CurrentVersion} · Windows {RuntimeInformation.ProcessArchitecture}", 18, true));
        if (updateResult != null) card.Children.Add(Text(updateResult));
        card.Children.Add(Text(updateMessage));
        bool idle = !checkingUpdate && !installingUpdate;
        if (!idle) card.Children.Add(new ProgressBar { IsIndeterminate = true });
        var check = new Button { Content = "업데이트 확인", IsEnabled = idle };
        var install = new Button
        {
            Content = "지금 업데이트", IsEnabled = idle && release != null,
            Style = (Style)Application.Current.Resources["AccentButtonStyle"]
        };
        check.Click += async (_, _) => await CheckRelease();
        install.Click += async (_, _) => await InstallRelease();
        card.Children.Add(Row(check, install));
        if (release != null)
            card.Children.Add(new HyperlinkButton
            {
                Content = $"{release.Version} 변경 내용 보기",
                NavigateUri = new Uri("https://github.com/MoldTroll/Red-DiscordBot/releases/tag/" + release.Tag)
            });
        var automatic = new CheckBox
        {
            Content = "시작 시와 6시간마다 새 버전 알림", IsChecked = !File.Exists(Disabled),
            IsEnabled = idle
        };
        automatic.Click += (_, _) =>
        {
            try
            {
                if (automatic.IsChecked == true)
                {
                    File.Delete(Disabled);
                    nextCheck = DateTime.MinValue;
                }
                else File.Open(Disabled, FileMode.CreateNew).Dispose();
            }
            catch (Exception)
            {
                automatic.IsChecked = !File.Exists(Disabled);
                updateMessage = "알림 설정을 저장할 수 없습니다.";
                RefreshUpdates();
            }
        };
        card.Children.Add(automatic);
        Hint(card, "GitHub의 MoldTroll/Red-DiscordBot에서 이 역할의 정식 배포만 확인합니다. 설치는 직접 승인해야 시작됩니다.");
    }

    private async Task ValidateUpdate()
    {
        if (!VoiceReleases.InstalledVersionMatches())
            throw new SetupError("설치된 앱과 배포 버전 정보가 일치하지 않습니다.");
        var status = await Controller.SendAsync("status");
        if (saved == null || Dirty || saved.Revision != Settings.Read().Revision || status.Revision != saved.Revision)
            throw new SetupError("설정을 저장하고 재시작하거나 다시 읽은 뒤 업데이트하세요.");
        if (status.State != "ready")
            throw new SetupError("워커가 정상 실행 중일 때 업데이트할 수 있습니다.");
        if (!Tray.Scheduled) Settings.Validate(saved);
#if STT
        if (status.DebugSeconds > 0 || status.DebugError.Length != 0)
            throw new SetupError("공용 전사 기록을 중지하고 상태를 확인한 뒤 업데이트하세요.");
#endif
        Tray.CheckUpdateTask();
    }

    private async Task InstallRelease()
    {
        if (busy || closing || release == null || installingUpdate || checkingUpdate) return;
        var target = release;
        string zip = null;
        string temporary = null;
        busy = installingUpdate = true;
        Buttons();
        try
        {
            await ValidateUpdate();
            var dialog = new ContentDialog
            {
                XamlRoot = layout.XamlRoot, Title = $"Red {Tray.Role} {target.Version} 버전을 설치할까요?",
                Content = Text($"파일을 검증한 뒤 {RoleName} 워커와 트레이를 재시작합니다. 진행 중인 요청과 이 역할의 MCP 연결이 끊길 수 있습니다. 설정과 모델은 유지합니다."),
                CloseButtonText = "취소", PrimaryButtonText = "업데이트", DefaultButton = ContentDialogButton.Close
            };
            if (await dialog.ShowAsync() != ContentDialogResult.Primary) return;
            updateResult = null;
            updateMessage = $"{target.Version} 다운로드 및 검증 중…";
            RefreshUpdates();
            zip = await VoiceReleases.DownloadAsync(target, updateLifetime.Token);
            updateMessage = "설치 파일 검사 중…";
            RefreshUpdates();
            // 실행 중인 업데이터가 desktop 교체를 막지 않게 설치 루트의 고유한 파일에서 실행한다.
            temporary = Directory.CreateDirectory(UpdatePath($".voice-updater-{Guid.NewGuid():N}")).FullName;
            string copy = Path.Combine(temporary, HelperExe);
            File.Copy(UpdatePath(Path.Combine("desktop", "updater", HelperExe)), copy);
            var start = new ProcessStartInfo(copy)
            {
                WorkingDirectory = Tray.DirectoryPath, UseShellExecute = false, CreateNoWindow = true,
                RedirectStandardInput = true, RedirectStandardOutput = true
            };
            string[] args = ["--zip", zip,
                "--sha256", target.Sha256, "--version", target.Version.ToString(), "--role", Tray.Role,
                "--arch", RuntimeInformation.ProcessArchitecture.ToString().ToLowerInvariant(),
                "--pid", Environment.ProcessId.ToString()];
            foreach (string arg in args) start.ArgumentList.Add(arg);
            using var helper = Process.Start(start);
            using var input = helper.StandardInput;
            var result = await helper.StandardOutput.ReadLineAsync().WaitAsync(TimeSpan.FromMinutes(3));
            if (result != "READY") throw new SetupError(result switch
            {
                "FAILED:ABI" => "기존 whisper.cpp 어댑터와 호환되지 않습니다. 릴리스의 수동 설치 안내를 확인하세요.",
                "FAILED:BUSY" => "이미 다른 설치 또는 업데이트가 진행 중입니다.",
                "FAILED:ARCHIVE" => "설치 파일 검증에 실패했습니다. 새 배포본을 확인하세요.",
                _ => "설치를 준비할 수 없습니다. 설치 폴더, 쓰기 권한과 남은 용량을 확인하세요."
            });
            File.Delete(zip);
            zip = null;
            // 다운로드 중 설정이나 전사 기록 상태가 바뀌었으면 기존 워커와 파일을 유지한다.
            await ValidateUpdate();
            input.WriteLine("APPLY");
            input.Flush();
            temporary = null;
            installingUpdate = false;
            Act("exit");
        }
        catch (SetupError error) { updateMessage = error.Message; }
        catch (Exception) { updateMessage = "업데이트를 시작하지 못했습니다. 설치 폴더와 워커 실행 권한을 확인하세요."; }
        finally
        {
            if (temporary != null)
            {
                // 승인되지 않은 설치의 도우미는 입력 파이프가 닫힌 후 임시 파일을 정리하고 종료한다.
                for (int attempt = 0; attempt < 30; attempt++)
                {
                    try { RemoveHelper(temporary); break; }
                    catch (Exception error) when (error is IOException or UnauthorizedAccessException)
                    { await Task.Delay(100); }
                }
            }
            if (zip != null) { try { File.Delete(zip); } catch (Exception) { } }
            if (!closing)
            {
                busy = installingUpdate = false;
                Buttons();
                RefreshUpdates();
            }
        }
    }
}
