using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Windows.Media.Core;
using Windows.Media.Playback;
using Windows.Storage.Streams;

namespace RedVoiceTray;

internal sealed partial class SettingsWindow
{
#if TTS
    private static string SpeakerKey(bool piper) => piper ? "TTS_PIPER_SPEAKER" : "TTS_QWEN_SPEAKER";
    private static readonly (string Key, string Label)[] Tones =
        [("neutral", "기본"), ("happy", "기쁨"), ("sad", "슬픔"), ("angry", "분노")];
    private int previewTone;
    private bool? previewPiper;
    private string previewSpeaker;
    private MediaPlayer player;
    private MediaSource media;
    private IRandomAccessStream sample;
    private Action resetPlayback;

    private static string Description(string speaker) => speaker switch
    {
        "Sohee" => "한국어 · 여성 · 따뜻하고 감정이 풍부한 음색",
        "Vivian" => "중국어 · 여성 · 밝고 또렷한 음색",
        "Serena" => "중국어 · 여성 · 따뜻하고 부드러운 음색",
        "Uncle_Fu" => "중국어 · 남성 · 낮고 차분한 음색",
        "Dylan" => "중국어 · 남성 · 젊고 맑은 음색",
        "Eric" => "중국어 · 남성 · 살짝 허스키한 음색",
        "Ryan" => "영어 · 남성 · 활기차고 리듬감 있는 음색",
        "Aiden" => "영어 · 남성 · 밝고 선명한 중음",
        "Ono_Anna" => "일본어 · 여성 · 가볍고 장난스러운 음색",
        _ => "한국어 · Piper Plus"
    };

    private static string DisplayName(string speaker) => speaker switch
    {
        "nangdok" => "낭독",
        "seungwoo" => "승우",
        "joyjjang" => "조이짱",
        "seungchul" => "승철",
        "Uncle_Fu" => "Uncle Fu",
        "Ono_Anna" => "Ono Anna",
        _ => speaker
    };

    private static void PiperNotice(StackPanel card)
    {
        Hint(card, "Piper Plus는 비상업용입니다. 상업적 이용은 저작자의 사전 허가가 필요합니다.");
        card.Children.Add(new HyperlinkButton
        {
            Content = "watchpen · Piper Plus 이용 조건",
            NavigateUri = new Uri("https://github.com/wacthpen/piper-plus"),
            Padding = new Thickness(0)
        });
        if (!Settings.PiperReady)
            Hint(card, "모델을 준비하려면 설치 폴더의 WINDOWS.md에서 Piper Plus 설치 절차를 확인하세요.");
    }

    private void SpeakerPicker(StackPanel card, bool piper)
    {
        var row = new Grid { ColumnSpacing = 10 };
        row.ColumnDefinitions.Add(new() { Width = Fill });
        row.ColumnDefinitions.Add(new() { Width = GridLength.Auto });
        var picker = new StackPanel();
        var names = piper ? Settings.PiperSpeakers : Settings.QwenSpeakers;
        Choice(picker, SpeakerKey(piper), "봇 목소리", names, names.Select(DisplayName).ToArray());
        row.Children.Add(picker);
        var open = new Button
        {
            Content = Row(Glyph("\uE7F6"), Text("미리듣기")),
            VerticalAlignment = VerticalAlignment.Bottom
        };
        AutomationProperties.SetName(open, "목소리 미리듣기");
        open.Click += (_, _) =>
        {
            previewPiper = piper;
            previewSpeaker = edits[SpeakerKey(piper)];
            SelectPage(3);
        };
        Grid.SetColumn(open, 1);
        row.Children.Add(open);
        card.Children.Add(row);
        Hint(card, "저장 후 재시작하면 이 워커를 쓰는 모든 봇의 목소리가 바뀝니다. 감정은 봇이 답변마다 정합니다.");
    }

    private void Preview(StackPanel card)
    {
        bool piper = !Settings.SupportsQwen || (previewPiper ?? edits["TTS_BACKEND"] == "piper");
        string backend = piper ? "piper" : "qwen";
        string key = SpeakerKey(piper);
        var names = piper ? Settings.PiperSpeakers : Settings.QwenSpeakers;
        if (!names.Contains(previewSpeaker)) previewSpeaker = edits[key];
        if (!names.Contains(previewSpeaker)) previewSpeaker = names[0];
        card.Spacing = 12;
        if (Settings.SupportsQwen)
        {
            var model = new ComboBox
            {
                ItemsSource = new[] { "Qwen3-TTS · GPU", "Piper Plus · CPU" },
                SelectedIndex = piper ? 1 : 0
            };
            AutomationProperties.SetName(model, "미리듣기 모델");
            card.Children.Add(model);
            model.SelectionChanged += (_, _) =>
            {
                previewPiper = model.SelectedIndex == 1;
                DispatcherQueue.TryEnqueue(Render);
            };
        }
        if (piper && !Settings.PiperReady)
        {
            PiperNotice(card);
            return;
        }
        card.Children.Add(Text("“정말 그런 일이 있었어? 나한테 조금 더 얘기해 줘.”", 16, true));
        Hint(card, "감정을 고르고 목소리를 누르면 이 PC에서만 재생됩니다. 한 번 더 누르면 멈춥니다.");
        var tones = new Grid();
        AutomationProperties.SetName(tones, "미리듣기 감정");
        foreach (var (_, label) in Tones)
        {
            int i = tones.ColumnDefinitions.Count;
            tones.ColumnDefinitions.Add(new() { Width = Fill });
            var button = new RadioButton
            {
                GroupName = "Tone", Content = label, MinWidth = 0, IsChecked = i == previewTone
            };
            button.Checked += (_, _) =>
            {
                StopPreview();
                previewTone = i;
            };
            Grid.SetColumn(button, i);
            tones.Children.Add(button);
        }
        card.Children.Add(tones);

        var voices = new Grid { RowSpacing = 8, ColumnSpacing = 8 };
        var description = Text("");
        var select = new Button();
        var buttons = new Dictionary<string, Button>();
        for (int i = 0; i < 3; i++) voices.ColumnDefinitions.Add(new() { Width = Fill });
        void Highlight()
        {
            foreach (var (name, button) in buttons)
                button.Style = (Style)Application.Current.Resources[
                    name == previewSpeaker ? "AccentButtonStyle" : "DefaultButtonStyle"];
            description.Text = DisplayName(previewSpeaker) + " · " + Description(previewSpeaker);
            bool same = edits["TTS_BACKEND"] == backend && edits[key] == previewSpeaker;
            select.IsEnabled = !same;
            select.Content = same ? "이미 선택한 목소리" :
                (piper ? "Piper Plus" : "Qwen3-TTS") + " · " + DisplayName(previewSpeaker) + " 선택";
        }

        foreach (var name in names)
        {
            int index = buttons.Count;
            if (index % 3 == 0) voices.RowDefinitions.Add(new() { Height = GridLength.Auto });
            var glyph = Glyph("\uE768");
            glyph.FontSize = 12;
            string label = DisplayName(name);
            var content = Row(glyph, Text(label, 13));
            content.Spacing = 6;
            var button = new Button
            {
                Content = content, HorizontalAlignment = HorizontalAlignment.Stretch,
                MinHeight = 40, Padding = new Thickness(4, 6, 4, 6)
            };
            buttons[name] = button;
            ToolTipService.SetToolTip(button, Description(name));
            AutomationProperties.SetName(button, label + " 미리듣기");
            button.Click += (_, _) =>
            {
                bool stop = player != null && name == previewSpeaker;
                StopPreview();
                if (stop) return;
                previewSpeaker = name;
                Highlight();
                glyph.Glyph = "\uE71A";
                AutomationProperties.SetName(button, label + " 재생 중지");
                resetPlayback = () =>
                {
                    glyph.Glyph = "\uE768";
                    AutomationProperties.SetName(button, label + " 미리듣기");
                };
                PlaySample(piper, name, Tones[previewTone].Key);
            };
            Grid.SetRow(button, index / 3);
            Grid.SetColumn(button, index % 3);
            voices.Children.Add(button);
        }
        card.Children.Add(voices);
        card.Children.Add(description);
        if (!piper) Hint(card, "화자의 모국어를 표시합니다. 실제 답변의 억양은 문장마다 달라집니다.");
        Highlight();
        select.Click += (_, _) =>
        {
            Edit("TTS_BACKEND", backend);
            Edit(key, previewSpeaker);
            SelectPage(0);
        };
        card.Children.Add(select);
        Hint(card, "선택 후 음성 합성에서 저장 후 재시작을 눌러야 모든 봇에 적용됩니다.");
        if (piper) PiperNotice(card);
    }

    private void PlaySample(bool piper, string name, string tone)
    {
        // 정해진 로컬 샘플만 읽는다. 워커, 토큰, Discord에 접근하지 않는다.
        const string failure = "샘플을 재생할 수 없습니다. 오디오 출력 장치와 설치 파일을 확인하세요.";
        try
        {
            string file = $"{name}-{tone}.wav";
            Stream data = piper ? File.OpenRead(Path.Combine(Tray.DirectoryPath, "piper-plus", "previews", file))
                : typeof(SettingsWindow).Assembly.GetManifestResourceStream("Preview." + file);
            sample = data.AsRandomAccessStream();
            media = MediaSource.CreateFromStream(sample, "audio/wav");
            player = new MediaPlayer();
            player.CommandManager.IsEnabled = false;
            var active = player;
            var queue = DispatcherQueue;
            void End(bool failed) => queue.TryEnqueue(() =>
            {
                // 이전 재생의 콜백이 다음 샘플을 중지하지 않게 한다.
                if (player != active) return;
                StopPreview();
                if (failed) Notice(failure, true);
            });
            player.MediaEnded += (_, _) => End(false);
            player.MediaFailed += (_, _) => End(true);
            player.Source = media;
            player.Play();
            Notice(Dirty ? "저장하지 않은 변경 사항이 있습니다." : "");
        }
        catch (Exception)
        {
            StopPreview();
            Notice(failure, true);
        }
    }
#endif

    private void StopPreview()
    {
#if TTS
        player?.Dispose();
        player = null;
        media?.Dispose();
        media = null;
        sample?.Dispose();
        sample = null;
        resetPlayback?.Invoke();
        resetPlayback = null;
#endif
    }
}
