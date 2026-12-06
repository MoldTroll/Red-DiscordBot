#nullable enable
using System;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;

namespace RedVoiceTray;

internal sealed class TrayIcon : IDisposable
{
    private const uint IconId = 1;
    private const uint CallbackMessage = 0x8051;
    private const uint WmNcDestroy = 0x0082;
    private const uint WmContextMenu = 0x007B;
    private const uint NinSelect = 0x0400;
    private const uint NinKeySelect = 0x0401;
    private const uint NinBalloonClick = 0x0405;
    private const uint NimAdd = 0, NimModify = 1, NimDelete = 2, NimSetFocus = 3, NimSetVersion = 4;
    private const uint NotifyFlags = 0x01 | 0x02 | 0x04 | 0x80; // 메시지, 아이콘, 설명, 기본 툴팁
    private const uint MenuDisabled = 1, MenuSeparator = 0x800;
    private const uint MenuFlags = 0x100 | 0x80 | 0x20 | 0x02; // 명령 반환, 알림 생략, 아래 정렬, 우클릭 허용

    private readonly nint window;
    private readonly Action<string> action;
    private readonly SubclassProc callback;
    private readonly uint taskbarCreated = RegisterWindowMessageW("TaskbarCreated");
    private readonly string iconPath = Path.Combine(AppContext.BaseDirectory, Tray.Role + ".ico");
    private IconData data;
    private Result current = new(false, "", "", "offline");
    private int iconSize;
    private bool registered;
    private bool disposed;
    internal Version? NewVersion { get; set; }

    internal TrayIcon(nint hwnd, Action<string> action)
    {
        window = hwnd;
        this.action = action;
        callback = WindowMessage;
        data = new IconData
        {
            Size = (uint)Marshal.SizeOf<IconData>(),
            Window = hwnd,
            Id = IconId,
            Flags = NotifyFlags,
            Callback = CallbackMessage,
            Version = 4,
            Tip = "Red " + Tray.Role
        };
        if (taskbarCreated == 0 || !SetWindowSubclass(window, callback, IconId, 0))
            throw new InvalidOperationException("알림 영역의 제어 메뉴를 준비할 수 없습니다.");
        try { Refresh(true); }
        catch
        {
            Dispose();
            throw;
        }
    }

#if STT
    internal static string DebugLabel(Result value)
    {
        if (value.DebugError.Length > 0 || (value.State is "offline" or "error" && value.Revision.Length == 0))
            return "전사 기록 확인 필요";
        if (value.DebugSeconds > 0)
            return $"전사 기록 중 · {value.DebugSeconds / 60:00}:{value.DebugSeconds % 60:00}";
        return "전사 기록 꺼짐";
    }
#endif

    internal void SetState(Result value)
    {
        if (disposed) return;
        current = value;
#if STT
        string tip = $"Red {Tray.Role} · {DebugLabel(value)} · {value.Message}";
#else
        string tip = $"Red {Tray.Role} · {value.Message}";
        if (value.State == "ready" && value.Voice != null)
            tip += " · " + SettingsWindow.VoiceLabel(value.Voice);
#endif
        if (tip.Length > 127) tip = tip[..127];
        bool changed = tip != data.Tip;
        data.Tip = tip;
        Refresh(changed);
    }

    internal void NotifyUpdate(string message)
    {
        if (disposed) return;
        // NIF_INFO는 이번 알림에만 지정한다. 서비스 상태를 갱신할 때는 다시 띄우지 않는다.
        var notice = data;
        notice.Flags = 0x10;
        notice.InfoFlags = 0x01 | 0x80; // 정보 알림, Windows 조용한 시간 존중
        notice.InfoTitle = $"Red {Tray.Role} 업데이트";
        notice.Info = message;
        Shell_NotifyIconW(NimModify, ref notice);
    }

    private void Refresh(bool changed)
    {
        // 설정 창이 다른 모니터에 있어도 작업 표시줄의 배율에 맞는 원본 이미지를 선택한다.
        uint dpi = GetDpiForWindow(FindWindowW("Shell_TrayWnd", null));
        int size = GetSystemMetricsForDpi(49, dpi == 0 ? 96 : dpi); // SM_CXSMICON
        if (size != iconSize || data.Icon == 0)
        {
            nint icon = LoadImageW(0, iconPath, 1, size, size, 0x10); // IMAGE_ICON, LR_LOADFROMFILE
            if (icon == 0 && data.Icon == 0)
                throw new Win32Exception(Marshal.GetLastWin32Error(), "트레이 아이콘을 읽을 수 없습니다.");
            if (icon != 0)
            {
                if (data.Icon != 0) DestroyIcon(data.Icon);
                data.Icon = icon;
                iconSize = size;
                changed = true;
            }
        }
        if (registered && (!changed || Shell_NotifyIconW(NimModify, ref data))) return;
        // 탐색기가 아직 시작 중이면 다음 상태 갱신에서 다시 등록한다.
        registered = Shell_NotifyIconW(NimAdd, ref data) || Shell_NotifyIconW(NimModify, ref data);
        if (registered) Shell_NotifyIconW(NimSetVersion, ref data);
    }

    private nint WindowMessage(nint hwnd, uint message, nuint wParam, nint lParam, nuint id, nuint reference)
    {
        if (message == CallbackMessage)
        {
            // 버전 4에서 하위 워드는 이벤트이며 마우스와 키보드의 활성화 이벤트가 구분된다.
            switch ((uint)(lParam & 0xFFFF))
            {
                case NinSelect:
                case NinKeySelect:
                    action("settings");
                    break;
                case WmContextMenu:
                    ShowMenu();
                    break;
                case NinBalloonClick:
                    action("updates");
                    break;
            }
            return 0;
        }
        if (message == taskbarCreated)
        {
            registered = false;
            Refresh(true);
        }
        if (message == WmNcDestroy) Dispose();
        return DefSubclassProc(hwnd, message, wParam, lParam);
    }

    private void ShowMenu()
    {
        nint menu = CreatePopupMenu();
        if (menu == 0) return;
        uint command;
        try
        {
            string state = current.State;
            AppendMenuW(menu, MenuDisabled, 0, data.Tip.Replace("&", "&&"));
            AppendMenuW(menu, MenuSeparator, 0, null);
            AppendMenuW(menu, 0, 1, "설정 열기");
            AppendMenuW(menu, 0, 8, NewVersion == null ? "업데이트 확인…" : $"새 버전 {NewVersion} 설치…");
            AppendMenuW(menu, state is "ready" or "starting" ? MenuDisabled : 0, 2, "시작");
            AppendMenuW(menu, state is "stopped" or "offline" ? MenuDisabled : 0, 3, "중지");
            AppendMenuW(menu, 0, 4, "다시 시작");
#if STT
            bool recording = current.DebugSeconds > 0;
            AppendMenuW(menu, MenuSeparator, 0, null);
            AppendMenuW(menu, state == "ready" && !recording ? 0 : MenuDisabled, 6, "공용 전사 10분 기록 시작…");
            AppendMenuW(menu, recording || current.DebugError.Length > 0 ? 0 : MenuDisabled, 7, "전사 기록 중지");
#endif
            AppendMenuW(menu, MenuSeparator, 0, null);
            AppendMenuW(menu, 0, 5, Tray.Scheduled ? "트레이만 종료" : "워커와 트레이 종료");

            // 키보드로 열면 마우스 위치와 관계없이 아이콘에 메뉴를 붙인다.
            var item = new IconIdentifier { Size = (uint)Marshal.SizeOf<IconIdentifier>(), Window = window, Id = IconId };
            GetCursorPos(out var position);
            if (Shell_NotifyIconGetRect(ref item, out var rect) == 0)
                position = new Point { X = rect.Left, Y = rect.Top };
            SetForegroundWindow(window);
            command = TrackPopupMenuEx(menu, MenuFlags, position.X, position.Y, window, 0);
            PostMessageW(window, 0, 0, 0);
        }
        finally { DestroyMenu(menu); }

        if (disposed) return;
        switch (command)
        {
            case 1: action("settings"); break;
            case 2: action("start"); break;
            case 3: action("stop"); break;
            case 4: action("restart"); break;
            case 5: action("exit"); break;
            case 8: action("updates"); break;
#if STT
            case 6: action("debug-start"); break;
            case 7: action("debug-stop"); break;
#endif
            default: Shell_NotifyIconW(NimSetFocus, ref data); break;
        }
    }

    public void Dispose()
    {
        if (disposed) return;
        disposed = true;
        RemoveWindowSubclass(window, callback, IconId);
        if (registered) Shell_NotifyIconW(NimDelete, ref data);
        if (data.Icon != 0) DestroyIcon(data.Icon);
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct IconData
    {
        public uint Size;
        public nint Window;
        public uint Id, Flags, Callback;
        public nint Icon;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Tip;
        public uint State, StateMask;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 256)] public string Info;
        public uint Version;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 64)] public string InfoTitle;
        public uint InfoFlags;
        public Guid Item;
        public nint BalloonIcon;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct IconIdentifier
    {
        public uint Size;
        public nint Window;
        public uint Id;
        public Guid Item;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct Point { public int X, Y; }

    [StructLayout(LayoutKind.Sequential)]
    private struct Rect { public int Left, Top, Right, Bottom; }

    private delegate nint SubclassProc(nint hwnd, uint message, nuint wParam, nint lParam, nuint id, nuint reference);

    [DllImport("comctl32.dll")]
    private static extern bool SetWindowSubclass(nint hwnd, SubclassProc proc, nuint id, nuint reference);
    [DllImport("comctl32.dll")]
    private static extern bool RemoveWindowSubclass(nint hwnd, SubclassProc proc, nuint id);
    [DllImport("comctl32.dll")]
    private static extern nint DefSubclassProc(nint hwnd, uint message, nuint wParam, nint lParam);
    [DllImport("shell32.dll", ExactSpelling = true)]
    private static extern bool Shell_NotifyIconW(uint command, ref IconData data);
    [DllImport("shell32.dll")]
    private static extern int Shell_NotifyIconGetRect(ref IconIdentifier item, out Rect rect);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern uint RegisterWindowMessageW(string name);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern nint FindWindowW(string className, string? name);
    [DllImport("user32.dll")]
    private static extern uint GetDpiForWindow(nint hwnd);
    [DllImport("user32.dll")]
    private static extern int GetSystemMetricsForDpi(int index, uint dpi);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern nint LoadImageW(nint instance, string path, uint type, int width, int height, uint flags);
    [DllImport("user32.dll")]
    private static extern bool DestroyIcon(nint icon);
    [DllImport("user32.dll")]
    private static extern nint CreatePopupMenu();
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern bool AppendMenuW(nint menu, uint flags, nuint id, string? text);
    [DllImport("user32.dll")]
    private static extern bool GetCursorPos(out Point point);
    [DllImport("user32.dll")]
    private static extern bool SetForegroundWindow(nint hwnd);
    [DllImport("user32.dll")]
    private static extern uint TrackPopupMenuEx(nint menu, uint flags, int x, int y, nint hwnd, nint parameters);
    [DllImport("user32.dll")]
    private static extern bool PostMessageW(nint hwnd, uint message, nuint wParam, nint lParam);
    [DllImport("user32.dll")]
    private static extern bool DestroyMenu(nint menu);
}
