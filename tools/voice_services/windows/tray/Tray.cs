using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.MemoryMappedFiles;
using System.Text;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace RedVoiceTray
{
    internal sealed class Tray : ApplicationContext
    {
#if STT
        internal const string Role = "STT";
        internal const string Script = "service_stt.py";
        internal const int DefaultPort = 8765;
#else
        internal const string Role = "TTS";
        internal const string Script = "service_tts.py";
        internal const int DefaultPort = 8766;
#endif
        private static readonly string[] Actions = { "start", "stop", "restart", "exit" };
        private static readonly SecurityIdentifier User = WindowsIdentity.GetCurrent().User;
        private static readonly string Prefix = @"Local\RedDiscordBot.Voice." + Role + "." + User.Value + ".";
        private const int DetailOffset = 16;
        private const int DetailCapacity = 256;
        private readonly Stopwatch clock = Stopwatch.StartNew();
        private readonly Mutex commandLock;
        private readonly MemoryMappedFile commands;
        private readonly MemoryMappedViewAccessor mailbox;
        private readonly EventWaitHandle completed;
        private bool ready;
        private readonly ToolStripMenuItem status = new ToolStripMenuItem();
        private readonly ContextMenuStrip menu = new ContextMenuStrip();
        private readonly NotifyIcon icon = new NotifyIcon();
        private readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer();
        private Worker worker;
        private Worker probing;
        private long nextProbe;

        [STAThread]
        private static int Main(string[] args)
        {
            if (args.Length != 0)
                return args.Length == 1 ? SendCommand(args[0]) : 3;
            var security = new MutexSecurity();
            security.AddAccessRule(new MutexAccessRule(User, MutexRights.FullControl, AccessControlType.Allow));
            bool created;
            using (var single = new Mutex(false, Prefix + "instance", out created, security))
            {
                if (!created) return 2;
                Application.EnableVisualStyles();
                using (var tray = new Tray()) Application.Run(tray);
                return 0;
            }
        }

        private static int SendCommand(string argument)
        {
            if (!argument.StartsWith("--", StringComparison.Ordinal)) return 3;
            string action = argument.Substring(2);
            int index = Array.IndexOf(Actions, action);
            if (index < 0 && action != "status") return 3;
            int command = index < 0 ? Actions.Length : index;
            try
            {
                using (var gate = Mutex.OpenExisting(Prefix + "command-lock", MutexRights.Synchronize | MutexRights.Modify))
                using (var memory = MemoryMappedFile.OpenExisting(Prefix + "commands", MemoryMappedFileRights.ReadWrite))
                using (var data = memory.CreateViewAccessor())
                using (var signal = EventWaitHandle.OpenExisting(Prefix + "done", EventWaitHandleRights.Synchronize))
                {
                    try { if (!gate.WaitOne(6000)) return 1; }
                    catch (AbandonedMutexException) { /* 종료된 클라이언트의 잠금을 인수했다. */ }
                    try
                    {
                        // 하위 세 비트는 명령, 상위 비트는 요청 번호다. 중단된 요청의 응답을 구별한다.
                        int ticket = unchecked((data.ReadInt32(0) & ~7) + 8) | command;
                        data.Write(0, ticket);
                        var wait = Stopwatch.StartNew();
                        while (data.ReadInt32(4) != ticket)
                        {
                            int remaining = 6000 - (int)wait.ElapsedMilliseconds;
                            if (remaining <= 0 || !signal.WaitOne(remaining)) return 1;
                        }
                        if (action == "status")
                        {
                            int length = data.ReadInt32(12);
                            if (length < 0 || length > DetailCapacity) return 1;
                            byte[] detail = new byte[length];
                            data.ReadArray(DetailOffset, detail, 0, length);
                            Console.WriteLine(Encoding.UTF8.GetString(detail));
                        }
                        return data.ReadInt32(8);
                    }
                    finally { gate.ReleaseMutex(); }
                }
            }
            catch (WaitHandleCannotBeOpenedException) { return 1; }
            catch (IOException) { return 1; }
            catch (UnauthorizedAccessException) { return 1; }
        }

        private Tray()
        {
            var lockSecurity = new MutexSecurity();
            lockSecurity.AddAccessRule(new MutexAccessRule(User, MutexRights.FullControl, AccessControlType.Allow));
            bool created;
            commandLock = new Mutex(false, Prefix + "command-lock", out created, lockSecurity);
            var mapSecurity = new MemoryMappedFileSecurity();
            mapSecurity.AddAccessRule(new AccessRule<MemoryMappedFileRights>(User,
                MemoryMappedFileRights.FullControl, AccessControlType.Allow));
            commands = MemoryMappedFile.CreateOrOpen(Prefix + "commands", DetailOffset + DetailCapacity,
                MemoryMappedFileAccess.ReadWrite, MemoryMappedFileOptions.None, mapSecurity, HandleInheritability.None);
            mailbox = commands.CreateViewAccessor();
            mailbox.Write(0, 0);
            mailbox.Write(4, 0);
            var eventSecurity = new EventWaitHandleSecurity();
            eventSecurity.AddAccessRule(new EventWaitHandleAccessRule(User, EventWaitHandleRights.FullControl,
                AccessControlType.Allow));
            completed = new EventWaitHandle(false, EventResetMode.AutoReset, Prefix + "done", out created, eventSecurity);
            status.Enabled = false;
            menu.Items.Add(status);
            menu.Items.Add(new ToolStripSeparator());
            for (int i = 0; i < Actions.Length; i++)
            {
                string action = Actions[i];
                menu.Items.Add(char.ToUpperInvariant(action[0]) + action.Substring(1), null, delegate { Act(action); });
            }
            icon.Icon = SystemIcons.Application;
            icon.ContextMenuStrip = menu;
            icon.Visible = true;
            timer.Interval = 300;
            timer.Tick += Tick;
            Start();
            timer.Start();
        }

        private void State(string message, bool ready)
        {
            this.ready = ready;
            status.Text = message;
            string tip = "Red " + Role + " - " + message;
            icon.Text = tip.Substring(0, Math.Min(63, tip.Length));
        }

        private void Start()
        {
            if (worker != null) return;
            try
            {
                worker = Worker.Start();
                nextProbe = 0;
                State("Starting; waiting for health", false);
            }
            catch (SetupError e) { State(e.Message, false); }
            catch (System.ComponentModel.Win32Exception e) { State("Launch failed (Windows " + e.NativeErrorCode + ")", false); }
            catch (Exception) { State("Launch failed; check installation and permissions", false); }
        }

        private void Stop()
        {
            Worker current = worker;
            worker = null;
            State("Stopped", false);
            if (current != null) current.Dispose();
        }

        private bool Act(string action)
        {
            switch (action)
            {
                case "start": Start(); return worker != null;
                case "stop": Stop(); return true;
                case "restart": Stop(); Start(); return worker != null;
                case "exit": ExitThread(); return true;
                default: return false;
            }
        }

        private async void Tick(object sender, EventArgs args)
        {
            // UI와 CLI 모두 Act를 사용한다. 처리 완료를 기록한 뒤 다음 요청을 받을 수 있다.
            int ticket = mailbox.ReadInt32(0);
            if (ticket != mailbox.ReadInt32(4))
            {
                int command = ticket & 7;
                bool exit = command == Array.IndexOf(Actions, "exit");
                bool query = command == Actions.Length;
                bool success = query ? ready : exit || (command < Actions.Length && Act(Actions[command]));
                if (query)
                {
                    byte[] detail = Encoding.UTF8.GetBytes(status.Text);
                    int length = Math.Min(DetailCapacity, detail.Length);
                    mailbox.WriteArray(DetailOffset, detail, 0, length);
                    mailbox.Write(12, length);
                }
                mailbox.Write(8, success ? 0 : 1);
                Thread.MemoryBarrier();
                mailbox.Write(4, ticket);
                completed.Set();
                if (exit) { ExitThread(); return; }
            }
            Worker current = worker;
            if (current == null) return;
            uint code;
            if (current.Job.HasExited(out code))
            {
                Stop();
                State("Worker exited (code " + code + "); select Start", false);
                return;
            }
            if (probing != null || clock.ElapsedMilliseconds < nextProbe) return;
            probing = current;
            try
            {
                string error = await Task.Run(() => current.HealthError());
                if (worker == current) State(error ?? "Healthy", error == null);
            }
            finally
            {
                probing = null;
                nextProbe = clock.ElapsedMilliseconds + 1000;
            }
        }

        protected override void ExitThreadCore()
        {
            timer.Stop();
            Stop();
            icon.Visible = false;
            base.ExitThreadCore();
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing)
            {
                if (worker != null) { worker.Dispose(); worker = null; }
                timer.Dispose();
                icon.Dispose();
                menu.Dispose();
                completed.Dispose();
                mailbox.Dispose();
                commands.Dispose();
                commandLock.Dispose();
            }
            base.Dispose(disposing);
        }
    }
}
