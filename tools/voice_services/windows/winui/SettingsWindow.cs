using Microsoft.UI.Windowing;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using Windows.Graphics;
using Windows.Storage.Pickers;

namespace RedVoiceTray;

internal sealed partial class SettingsWindow : Window
{
    private static readonly bool SpeechInput = Tray.Role == "STT";
    private static readonly string RoleName = SpeechInput ? "음성 인식" : "음성 합성";
    private static readonly string[] Pages = [RoleName, "연결 및 인증", "서비스 설정", "목소리 미리듣기", "업데이트"];
    private readonly NavigationViewItem updates = new() { Content = Pages[4], Icon = Glyph("\uE895") };
    private readonly Grid layout = new();
    private readonly NavigationView navigation = new()
    {
        IsPaneToggleButtonVisible = false, IsBackButtonVisible = NavigationViewBackButtonVisible.Collapsed,
        IsSettingsVisible = false, IsTitleBarAutoPaddingEnabled = false,
        OpenPaneLength = 192, ExpandedModeThresholdWidth = 720, CompactModeThresholdWidth = 460
    };
    private readonly ScrollViewer scroll = new();
    private readonly StackPanel form = new() { Spacing = 16, Margin = new Thickness(20, 12, 20, 24) };
    private readonly TextBlock state = Text("확인 중", 16, true);
    private readonly TextBlock detail = Text("", 13);
    private readonly Border dot = new() { Width = 10, Height = 10, CornerRadius = new(5) };
    private readonly TextBlock feedback = Text("", 13);
    private readonly TextBlock conflict = Text("", 13);
    private readonly Button toggle = new();
    private readonly Button restart = new();
#if STT
    private const string DebugDirectory = @"%LOCALAPPDATA%\RedVoice\STT-Diagnostics";
    private readonly TextBlock debugState = Text("전사 기록 확인 중", 14, true);
    private readonly Button debugToggle = new() { IsEnabled = false };
    private bool CanStopDebug => current?.DebugSeconds > 0 || current?.DebugError == Result.TraceUnavailable;
#endif
    private readonly Button reload = new() { Content = "다시 읽기" };
    private readonly Button save = new() { Content = "저장" };
    private readonly Button apply = new() { Content = "저장 후 재시작" };
    private readonly DispatcherTimer timer = new() { Interval = TimeSpan.FromMilliseconds(500) };
    private readonly TrayIcon icon;
    private readonly nint handle;
    private Dictionary<string, string> edits = new();
    private Snapshot saved;
    private Snapshot latest;
    private Result current;
    private bool busy, polling, closing, picking;
    private int generation;

    private static Brush Resource(string name) => (Brush)Application.Current.Resources[name];
    private static TextBlock Text(string value, double size = 14, bool bold = false) => new()
    {
        Text = value, FontSize = size, TextWrapping = TextWrapping.Wrap,
        FontWeight = bold ? Microsoft.UI.Text.FontWeights.SemiBold : Microsoft.UI.Text.FontWeights.Normal,
        VerticalAlignment = VerticalAlignment.Center
    };

    private static StackPanel Row(params UIElement[] children)
    {
        var row = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 10 };
        foreach (var child in children) row.Children.Add(child);
        return row;
    }

    private static FontIcon Glyph(string code) => new() { Glyph = code, FontSize = 16 };
    private static GridLength Fill => new(1, GridUnitType.Star);

    [System.Runtime.InteropServices.DllImport("user32.dll")]
    private static extern uint GetDpiForWindow(nint hwnd);

    internal SettingsWindow(EventWaitHandle show, EventWaitHandle exit)
    {
        Title = "Red Voice 설정 · " + RoleName + " (" + Tray.Role + ")";
        handle = WinRT.Interop.WindowNative.GetWindowHandle(this);
        string asset = Path.Combine(AppContext.BaseDirectory, Tray.Role + ".ico");
        AppWindow.SetIcon(asset);
        double scale = GetDpiForWindow(handle) / 96.0;
        var area = DisplayArea.GetFromWindowId(AppWindow.Id, DisplayAreaFallback.Nearest).WorkArea;
        int width = Math.Min(area.Width, (int)(920 * scale));
        int height = Math.Min(area.Height, (int)(680 * scale));
        AppWindow.MoveAndResize(new RectInt32(area.X + (area.Width - width) / 2,
            area.Y + (area.Height - height) / 2, width, height));
        if (AppWindow.Presenter is OverlappedPresenter frame)
        {
            frame.PreferredMinimumWidth = Math.Min(width, (int)(540 * scale));
            frame.PreferredMinimumHeight = Math.Min(height, (int)(480 * scale));
        }
        Content = layout;
        Layout();
        icon = new TrayIcon(handle, Act);
        AppWindow.Closing += (_, e) =>
        {
            StopPreview();
            if (closing) return;
            e.Cancel = true;
            AppWindow.Hide();
        };
        SelectPage(0);
        Read();
        timer.Tick += async (_, _) =>
        {
            if (exit.WaitOne(0)) { Act("exit"); return; }
            if (show.WaitOne(0)) Open();
            UpdateTick();
            if (!busy && !picking) SyncSettings();
            if (busy || polling) return;
            polling = true;
            int expected = generation;
            try
            {
                var result = await Controller.SendAsync("status");
                if (!closing && expected == generation) Update(result);
            }
            catch (Exception) { if (!closing) Notice("서비스 상태를 읽을 수 없습니다.", true); }
            finally { polling = false; }
        };
        timer.Start();
    }

    internal void Open()
    {
        if (!busy && !picking) SyncSettings();
        AppWindow.Show();
        if (AppWindow.Presenter is OverlappedPresenter { State: OverlappedPresenterState.Minimized } frame)
            frame.Restore();
        Activate();
    }

    private int PageIndex => Equals(navigation.SelectedItem, updates) ? 4 : navigation.MenuItems.IndexOf(navigation.SelectedItem);

    private void SelectPage(int index) => navigation.SelectedItem = index == 4 ? updates : navigation.MenuItems[index];

    private void AddPage(int index, string glyph)
    {
        navigation.MenuItems.Add(new NavigationViewItem { Content = Pages[index], Icon = Glyph(glyph) });
    }

    private void UpdatePreviewPage()
    {
        bool available = Settings.SupportsQwen || Settings.SupportsPiper;
        if (available && navigation.MenuItems.Count == 3) AddPage(3, "\uE7F6");
        if (!available && navigation.MenuItems.Count > 3)
        {
            if (PageIndex == 3) SelectPage(0);
            navigation.MenuItems.RemoveAt(3);
        }
    }

    private void Layout()
    {
        layout.Background = Resource("SolidBackgroundFillColorBaseBrush");
        layout.ActualThemeChanged += (_, _) => layout.Background = Resource("SolidBackgroundFillColorBaseBrush");
        layout.RowDefinitions.Add(new() { Height = GridLength.Auto });
        layout.RowDefinitions.Add(new() { Height = Fill });
        var titleBar = new TitleBar { Title = Title, IsPaneToggleButtonVisible = true };
        titleBar.PaneToggleRequested += (_, _) => navigation.IsPaneOpen = !navigation.IsPaneOpen;
        layout.Children.Add(titleBar);
        ExtendsContentIntoTitleBar = true;
        SetTitleBar(titleBar);

        Grid.SetRow(navigation, 1);
        layout.Children.Add(navigation);
        AddPage(0, SpeechInput ? "\uE720" : "\uE767");
        AddPage(1, "\uE72E");
        AddPage(2, "\uE713");
        navigation.FooterMenuItems.Add(updates);
        navigation.SelectionChanged += (_, _) => Render();
        var controls = new StackPanel { Spacing = 10, Margin = new Thickness(16, 8, 12, 16) };
        navigation.PaneFooter = controls;
        navigation.PaneOpening += (_, _) => controls.Visibility = Visibility.Visible;
        navigation.PaneClosing += (_, _) => controls.Visibility = Visibility.Collapsed;
        controls.Children.Add(Row(dot, state));
        detail.Foreground = Resource("TextFillColorSecondaryBrush");
        controls.Children.Add(detail);
        controls.Children.Add(Row(toggle, restart));
        toggle.Click += (_, _) => Act(Running ? "stop" : "start");
        restart.Content = Glyph("\uE777");
        ToolTipService.SetToolTip(restart, "재시작");
        AutomationProperties.SetName(restart, "서비스 재시작");
        restart.Click += (_, _) => Act("restart");
#if STT
        debugState.Margin = new Thickness(0, 8, 0, 0);
        controls.Children.Add(debugState);
        controls.Children.Add(debugToggle);
        debugToggle.Click += (_, _) => Act(CanStopDebug ? "debug-stop" : "debug-start");
#endif

        var pane = new Grid();
        navigation.Content = pane;
        pane.RowDefinitions.Add(new() { Height = Fill });
        pane.RowDefinitions.Add(new() { Height = GridLength.Auto });
        scroll.Content = form;
        scroll.HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled;
        pane.Children.Add(scroll);
        var footer = new StackPanel
        {
            Spacing = 8, Padding = new Thickness(20, 12, 20, 16),
            BorderThickness = new Thickness(0, 1, 0, 0), BorderBrush = Resource("CardStrokeColorDefaultBrush")
        };
        Grid.SetRow(footer, 1);
        pane.Children.Add(footer);
        conflict.Foreground = Resource("SystemFillColorCautionBrush");
        footer.Children.Add(conflict);
        footer.Children.Add(feedback);
        var buttons = Row(reload, save, apply);
        buttons.HorizontalAlignment = HorizontalAlignment.Right;
        footer.Children.Add(buttons);
        apply.Style = (Style)Application.Current.Resources["AccentButtonStyle"];
        reload.Click += async (_, _) =>
        {
            if (Dirty)
            {
                bool changed = ExternalChange;
                var prompt = new ContentDialog
                {
                    XamlRoot = layout.XamlRoot, Title = "저장한 설정을 다시 읽을까요?",
                    Content = changed
                        ? "내가 바꾼 항목은 이 창의 값을 쓰고 나머지는 최신 저장값을 불러옵니다." +
                            (SpeechInput ? "" : " 목소리를 바꾼 경우 합성 방식도 함께 유지합니다.") +
                            " 저장 전에 결과를 확인하세요."
                        : "이 창에서 편집한 내용은 사라집니다.",
                    CloseButtonText = "취소", PrimaryButtonText = changed ? "내 편집 유지" : "편집 버리기",
                    SecondaryButtonText = changed ? "편집 버리기" : "",
                    DefaultButton = changed ? ContentDialogButton.Primary : ContentDialogButton.Close
                };
                var choice = await prompt.ShowAsync();
                if (choice == ContentDialogResult.None) return;
                Read(keepEdits: changed && choice == ContentDialogResult.Primary);
                return;
            }
            Read();
        };
        save.Click += (_, _) => Save(false);
        apply.Click += (_, _) => Save(true);
    }

    private bool Running => current?.State is "ready" or "starting" || !string.IsNullOrEmpty(current?.Revision);
    private bool Dirty => saved != null && edits.Any(pair => saved.Values[pair.Key] != pair.Value);
    private bool ExternalChange => latest != null && latest.Revision != saved?.Revision;

    private void Update(Result value)
    {
        icon.SetState(value);
        if (current == value) return;
        current = value;
        (state.Text, string brush) = value.State switch
        {
            "ready" => ("서비스 실행 중", "SystemFillColorSuccessBrush"),
            "starting" => ("시작 중", "SystemFillColorAttentionBrush"),
            "stopped" => ("중지됨", "TextFillColorSecondaryBrush"),
            "offline" => ("연결 대기", "SystemFillColorCautionBrush"),
            _ => ("확인 필요", "SystemFillColorCriticalBrush")
        };
        dot.Background = Resource(brush);
        UpdateDetails();
        toggle.Content = Row(Glyph(Running ? "\uE71A" : "\uE768"), Text(Running ? "중지" : "시작"));
#if STT
        debugState.Text = TrayIcon.DebugLabel(value);
        debugState.Foreground = Resource(value.DebugSeconds > 0 || value.DebugError.Length > 0
            ? "SystemFillColorCriticalBrush" : "TextFillColorSecondaryBrush");
        debugToggle.Content = CanStopDebug ? "전사 기록 중지" : "10분 기록 시작…";
        ToolTipService.SetToolTip(debugState, value.DebugError.Length > 0 ? value.DebugError :
            Path.Combine(DebugDirectory, value.DebugFile));
        Buttons();
#endif
    }

    private void UpdateDetails()
    {
        detail.Text = current?.State == "ready" && latest != null
            ? current.Revision == latest.Revision
                ? latest.Values["VOICE_HOST"] + " · " + latest.Values["VOICE_PORT"]
                : SpeechInput ? "실행 중인 설정과 이 창의 설정이 다릅니다. 다시 읽기로 확인하세요."
                    : "저장한 설정은 재시작 후 적용됩니다."
            : current?.Message ?? "";
#if TTS
        UpdateVoices();
#endif
    }

    private void Notice(string text, bool error = false)
    {
        feedback.Text = text;
        feedback.Foreground = Resource(error ? "SystemFillColorCriticalBrush" : "TextFillColorSecondaryBrush");
    }

    private void Buttons()
    {
        toggle.IsEnabled = restart.IsEnabled = reload.IsEnabled = !busy;
        save.IsEnabled = apply.IsEnabled = latest != null && !ExternalChange && !busy;
        conflict.Text = latest == null ? "저장한 설정을 읽을 수 없습니다. 파일과 접근 권한을 확인하세요."
            : ExternalChange ? "외부에서 설정을 저장했습니다. ‘다시 읽기’에서 내 편집을 유지하거나 버릴 수 있습니다." : "";
        conflict.Visibility = conflict.Text.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
#if STT
        debugToggle.IsEnabled = !busy && (current?.State == "ready" || CanStopDebug);
#endif
    }

    private async void Act(string command)
    {
        if (closing) return;
        if (command == "settings") { Open(); return; }
        if (command == "updates") { Open(); SelectPage(4); return; }
        if (command == "exit")
        {
            if (installingUpdate) { Open(); SelectPage(4); return; }
            closing = true;
            updateLifetime.Cancel();
            timer.Stop();
            icon.Dispose();
            Close();
            Application.Current.Exit();
            return;
        }
        if (busy) return;
        busy = true;
        generation++;
        Buttons();
        try
        {
#if STT
            if (command == "debug-start")
            {
                Open();
                var prompt = new ContentDialog
                {
                    XamlRoot = layout.XamlRoot,
                    Title = "공용 전사 원문을 기록할까요?",
                    Content = Text("봇이 기록 동의를 표시한 요청만 저장합니다. 다른 채널의 발화와 호출명이 없는 발화도 포함될 수 있습니다. 응답 시각, 오디오 길이, 전사 원문을 현재 계정 전용 파일에 저장합니다.\n\n" +
                        "10분 뒤 또는 워커를 다시 시작하면 기록이 꺼집니다. 언제든 기록을 중지할 수 있습니다. " +
                        "저장한 파일은 직접 삭제할 때까지 남습니다.\n\n" + DebugDirectory),
                    PrimaryButtonText = "10분 기록 시작",
                    CloseButtonText = "취소",
                    DefaultButton = ContentDialogButton.Close
                };
                if (await prompt.ShowAsync() != ContentDialogResult.Primary || closing) return;
            }
#endif
            var result = await Tray.Command(command);
            if (closing) return;
            Update(result);
#if STT
            if (!result.Success && command is ("debug-start" or "debug-stop"))
            {
                Open();
                Notice(result.DebugError.Length > 0 ? result.DebugError : result.Message, true);
                return;
            }
#endif
            if (!result.Success) Notice(result.Message, true);
            else if (!Dirty) Notice("");
        }
        catch (Exception) { Notice("서비스 제어 권한과 설치 상태를 확인하세요.", true); }
        finally { busy = false; Buttons(); }
    }

    private Dictionary<string, string> Changes()
    {
        var before = new Dictionary<string, string>(saved.Values);
        if (SpeechInput && before["STT_BACKEND"] != edits["STT_BACKEND"])
            Settings.SwapModels(before, edits["STT_BACKEND"]);
        return edits.Where(pair => before[pair.Key] != pair.Value).ToDictionary();
    }

    private void Load(Snapshot value, bool keepEdits = false)
    {
        var next = new Dictionary<string, string>(value.Values);
        if (keepEdits)
        {
            var changes = Changes();
#if TTS
            // 합성 방식과 선택한 화자는 한 쌍이다. 병합 중 다른 엔진의 화자로 바뀌지 않게 한다.
            string key = edits["TTS_BACKEND"] switch
            {
                "qwen-character" => "TTS_QWEN_CHARACTER",
                "qwen" => "TTS_QWEN_SPEAKER",
                "piper" => "TTS_PIPER_SPEAKER",
                _ => "CLOVA_SPEAKER"
            };
            if (changes.ContainsKey(key) || changes.ContainsKey("TTS_BACKEND"))
            {
                next["TTS_BACKEND"] = edits["TTS_BACKEND"];
                next[key] = edits[key];
            }
#endif
            foreach (var pair in changes) next[pair.Key] = pair.Value;
        }
        saved = latest = value;
        edits = next;
#if TTS
        previewBackend = previewSpeaker = null;
#endif
        UpdatePreviewPage();
        Render();
        UpdateDetails();
        Buttons();
    }

    // 워커 재시작 없이 저장만 할 수도 있으므로 상태 응답과 독립적으로 비교한다.
    private void SyncSettings()
    {
        if (SpeechInput) return;
        Snapshot disk;
        try { disk = Settings.Read(latest); }
        catch (Exception) { disk = null; }
        if (disk != null && disk.Revision != saved?.Revision && !Dirty)
        {
            Load(disk);
            Notice("외부에서 저장한 설정을 불러왔습니다.");
        }
        else if (disk != latest)
        {
            latest = disk;
            UpdateDetails();
            Buttons();
        }
    }

    private void Read(bool keepEdits = false)
    {
        try
        {
            Load(Settings.Read(), keepEdits);
            Notice(Dirty ? "내 편집을 유지했습니다. 저장할 내용을 확인하세요." : "");
        }
        catch (SetupError error) { Notice(error.Message, true); }
        catch (Exception) { Notice("설정 파일과 설치 폴더의 접근 권한을 확인하세요.", true); }
        Buttons();
    }

    private void Save(bool restartWorker)
    {
        try
        {
            Load(Settings.Apply(saved.Revision, Changes()));
            Notice("저장했습니다.");
            if (restartWorker) Act("restart");
        }
        catch (SetupError error) { Notice(error.Message, true); }
        catch (Exception) { Notice("설정을 저장할 수 없습니다. 폴더의 쓰기 권한을 확인하세요.", true); }
    }

    private void Edit(string key, string value, bool textChanging = false)
    {
        if (edits[key] == value) return;
        bool wasDirty = Dirty;
        edits[key] = value;
        void ShowEdit()
        {
#if TTS
            if (!textChanging || wasDirty != Dirty) UpdateVoices();
#endif
            Notice(Dirty ? "저장하지 않은 변경 사항이 있습니다." : "");
        }
        // 입력은 외부 변경 감지보다 먼저 기록하고, 화면은 텍스트 입력 이벤트가 끝난 뒤 갱신한다.
        if (textChanging) DispatcherQueue.TryEnqueue(ShowEdit);
        else ShowEdit();
    }

    private StackPanel Card()
    {
        var card = new StackPanel
        {
            Spacing = 16, Padding = new Thickness(20), CornerRadius = new(10),
            Background = Resource("CardBackgroundFillColorDefaultBrush"),
            BorderThickness = new Thickness(1), BorderBrush = Resource("CardStrokeColorDefaultBrush")
        };
        form.Children.Add(card);
        return card;
    }

    private static void Hint(StackPanel card, string value)
    {
        var label = Text(value, 13);
        label.Foreground = Resource("TextFillColorSecondaryBrush");
        card.Children.Add(label);
    }

    private TextBox Field(StackPanel card, string key, string title, bool locked = false)
    {
        var box = new TextBox { Header = title, Text = edits[key], IsReadOnly = locked };
        box.TextChanging += (_, _) => Edit(key, box.Text, textChanging: true);
        card.Children.Add(box);
        return box;
    }

    private void Pick(StackPanel card, string key, string title, bool folder = false)
    {
        var grid = new Grid { ColumnSpacing = 8 };
        grid.ColumnDefinitions.Add(new() { Width = Fill });
        grid.ColumnDefinitions.Add(new() { Width = GridLength.Auto });
        var box = Field(card, key, title);
        card.Children.Remove(box);
        grid.Children.Add(box);
        box.PlaceholderText = folder ? "폴더 경로" : "파일 경로";
        var button = new Button { Content = Glyph("\uE838"), VerticalAlignment = VerticalAlignment.Bottom };
        ToolTipService.SetToolTip(button, title + " 선택");
        AutomationProperties.SetName(button, title + " 선택");
        Grid.SetColumn(button, 1);
        grid.Children.Add(button);
        card.Children.Add(grid);
        button.Click += async (_, _) =>
        {
            picking = true;
            try
            {
                string path;
                if (folder)
                {
                    var picker = new FolderPicker();
                    WinRT.Interop.InitializeWithWindow.Initialize(picker, handle);
                    picker.FileTypeFilter.Add("*");
                    path = (await picker.PickSingleFolderAsync())?.Path;
                }
                else
                {
                    var picker = new FileOpenPicker();
                    WinRT.Interop.InitializeWithWindow.Initialize(picker, handle);
                    picker.FileTypeFilter.Add("*");
                    path = (await picker.PickSingleFileAsync())?.Path;
                }
                if (path != null) box.Text = path;
            }
            catch (Exception) { Notice("선택 창을 열 수 없습니다. 경로를 직접 입력하세요.", true); }
            finally { picking = false; }
        };
    }

    private void Choice(StackPanel card, string key, string title, string[] values, string[] labels = null,
        Action<string> change = null)
    {
        var choice = new ComboBox
        {
            Header = title, ItemsSource = labels ?? values, HorizontalAlignment = HorizontalAlignment.Stretch,
            SelectedIndex = Array.IndexOf(values, edits[key]), PlaceholderText = "선택"
        };
        choice.SelectionChanged += (_, _) =>
        {
            if (choice.SelectedIndex < 0) return;
            var value = values[choice.SelectedIndex];
            Edit(key, value);
            if (change != null)
            {
                change(value);
                DispatcherQueue.TryEnqueue(Render);
            }
        };
        card.Children.Add(choice);
    }

    private void Render()
    {
        StopPreview();
        var index = PageIndex;
        if (index < 0 || saved == null && index != 4) return;
        save.Visibility = apply.Visibility = reload.Visibility =
            index >= 3 ? Visibility.Collapsed : Visibility.Visible;
        scroll.ChangeView(null, 0, null, true);
        form.Children.Clear();
        form.Children.Add(Text(Pages[index], 28, true));
        var card = Card();
        switch (index)
        {
            case 0:
                if (SpeechInput) Recognition(card);
                else Synthesis(card);
                break;
            case 1:
                Field(card, "VOICE_HOST", "수신 주소", Tray.Scheduled);
                Field(card, "VOICE_PORT", "포트", Tray.Scheduled);
                Hint(card, Tray.Scheduled ? "예약 작업의 터널 연결에는 고정된 로컬 주소와 포트를 사용합니다."
                    : "다른 PC에서 접속하려면 사설 VPN 주소 또는 HTTPS 프록시를 사용하세요.");
                var auth = Card();
                Pick(auth, "VOICE_SERVICE_TOKEN_FILE", "서비스 토큰 파일");
                Hint(auth, "봇에 등록된 토큰과 일치해야 합니다. 토큰을 교체하면 서비스를 재시작하세요.");
                break;
            case 2:
                if (SpeechInput)
                {
                    Field(card, "STT_MAX_CONCURRENCY", "동시 요청 수");
                    Field(card, "STT_MAX_SECONDS", "발화 최대 길이 (초)");
                }
                else
                {
                    Field(card, "TTS_MAX_REQUESTS_PER_MINUTE", "분당 최대 요청 수");
                    Field(card, "TTS_TIMEOUT_SECONDS", "합성 제한 시간 (초)");
                }
                Login(Card());
                break;
#if TTS
            case 3:
                Preview(card);
                break;
#endif
            case 4:
                Updates(card);
                break;
        }
    }

    private void Recognition(StackPanel card)
    {
        var options = Settings.SttOptions();
        Choice(card, "STT_DEVICE", "인식 엔진과 연산 장치",
            options.Select(o => o.Device).ToArray(), options.Select(o => o.Label).ToArray(),
            device => SelectRecognition(options.Single(o => o.Device == device)));
        bool native = edits["STT_BACKEND"] == "whisper.cpp";
        if (native)
        {
            Pick(card, "STT_MODEL", "whisper.cpp 모델 파일");
            Pick(card, "STT_WHISPER_CPP_DIR", "whisper.dll 폴더", true);
            if (edits["STT_DEVICE"] == "vulkan")
                Hint(card, "whisper.cpp가 찾은 첫 번째 Vulkan GPU(Vulkan0)를 사용합니다. GPU가 여러 개면 Radeon이 아닐 수 있습니다. " +
                    "다국어 GGML 모델과 ggml-vulkan.dll이 필요하며 GPU 초기화 실패 시 서비스가 시작되지 않습니다.");
        }
        else
        {
            Pick(card, "STT_MODEL", "Whisper 모델 폴더", true);
            Hint(card, "model.bin, config.json, tokenizer.json이 포함된 한국어 지원 모델을 선택하세요.");
            if (!options.Any(o => o.Device == "vulkan"))
                Hint(card, "Vulkan을 사용하려면 Windows x64용 확장 STT ZIP을 새 폴더에 설치하세요.");
            card = Card();
            Choice(card, "STT_COMPUTE_TYPE", "연산 정밀도", Settings.ComputeTypes);
        }
        Field(card, "STT_CPU_THREADS", "CPU 스레드 수");
    }

    private void SelectRecognition(SttOption option)
    {
        bool fromNative = edits["STT_BACKEND"] == "whisper.cpp";
        if (option.Backend != edits["STT_BACKEND"])
        {
            Settings.SwapModels(edits, option.Backend);
            // 저장 전에 원래 엔진으로 돌아오면 자동으로 채운 경로도 원래대로 돌린다.
            if (option.Backend == "faster-whisper" && saved.Values["STT_BACKEND"] == option.Backend)
            {
                if (saved.Values["STT_ALTERNATE_MODEL"] == "" && edits["STT_ALTERNATE_MODEL"] == Settings.VulkanModel)
                    edits["STT_ALTERNATE_MODEL"] = "";
                if (saved.Values["STT_WHISPER_CPP_DIR"] == "" && edits["STT_WHISPER_CPP_DIR"] == Settings.VulkanDirectory)
                    edits["STT_WHISPER_CPP_DIR"] = "";
            }
            Edit("STT_BACKEND", option.Backend);
        }
        if (option.Backend == "faster-whisper")
        {
            string previous = fromNative ? edits["STT_COMPUTE_TYPE"] :
                option.Device == saved.Values["STT_DEVICE"] ? saved.Values["STT_COMPUTE_TYPE"] : "";
            Edit("STT_COMPUTE_TYPE", Settings.FasterComputeType(option.Device, previous));
        }
    }

    private void Synthesis(StackPanel card)
    {
#if TTS
        VoiceStatus(card);
#endif
        if (Settings.SupportsQwen)
            Choice(card, "TTS_BACKEND", "합성 방식", ["qwen", "qwen-character", "piper", "clova"],
                ["Qwen3-TTS · 로컬 GPU", "Qwen3-TTS 캐릭터 · 로컬 GPU", "Piper Plus · 로컬 CPU", "CLOVA Voice"], _ => { });
        else if (Settings.SupportsPiper)
            Choice(card, "TTS_BACKEND", "합성 방식", ["piper"], ["Piper Plus · 로컬 CPU"], _ => { });
        else
        {
            Choice(card, "TTS_BACKEND", "합성 방식", ["clova"], ["CLOVA Voice"], _ => { });
            Hint(card, "Qwen3-TTS는 Local 프로필, Piper Plus는 Piper 또는 Local 프로필로 설치하세요.");
        }
        if (edits["TTS_BACKEND"] == "clova")
        {
            Choice(card, "CLOVA_SPEAKER", "화자", Settings.Speakers);
            card = Card();
            Pick(card, "CLOVA_CLIENT_ID_FILE", "CLOVA 클라이언트 ID 파일");
            Pick(card, "CLOVA_CLIENT_SECRET_FILE", "CLOVA 클라이언트 시크릿 파일");
            Hint(card, "음성 합성 요청에는 CLOVA 요금이 적용될 수 있습니다.");
        }
        else
        {
#if TTS
            bool piper = edits["TTS_BACKEND"] == "piper";
            if (edits["TTS_BACKEND"] == "qwen-character") CharacterPicker(card);
            else SpeakerPicker(card, piper);
            if (piper)
            {
                PiperNotice(card);
                return;
            }
#endif
            card = Card();
            Pick(card, "HF_HOME", "Hugging Face 캐시 폴더 (선택)", true);
            Choice(card, "HF_HUB_OFFLINE", "모델 다운로드", ["0", "1"], ["허용", "캐시만 사용"]);
        }
    }

    private void Login(StackPanel card)
    {
        var login = new CheckBox { Content = "Windows 로그인 시 트레이 실행" };
        try { login.IsChecked = Tray.StartsAtLogin(); }
        catch (Exception) { login.IsEnabled = false; }
        login.Click += (_, _) =>
        {
            try { Tray.SetLogin(login.IsChecked == true); }
            catch (Exception error)
            {
                login.IsChecked = login.IsChecked != true;
                Notice(error is SetupError ? error.Message : "로그인 설정을 바꿀 수 없습니다.", true);
            }
        };
        card.Children.Add(login);
        Hint(card, Tray.Scheduled
            ? "즉시 적용됩니다. 서비스는 부팅 시 예약 작업으로 시작되며 트레이를 종료해도 계속 실행됩니다."
            : "즉시 적용됩니다. 트레이가 서비스를 시작합니다. 설정 창을 닫으면 트레이에 남습니다.");
    }
}
