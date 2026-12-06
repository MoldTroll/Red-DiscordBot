using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using Microsoft.Win32.SafeHandles;

namespace RedVoiceTray
{
    internal sealed class KernelHandle : SafeHandleZeroOrMinusOneIsInvalid
    {
        private KernelHandle() : base(true) { }
        internal KernelHandle(IntPtr handle) : base(true) { SetHandle(handle); }

        [DllImport("kernel32.dll")]
        private static extern bool CloseHandle(IntPtr handle);
        protected override bool ReleaseHandle() { return CloseHandle(handle); }
    }

    internal sealed class NativeJob : IDisposable
    {
        private readonly KernelHandle job;
        private readonly KernelHandle process;

        private NativeJob(KernelHandle job, KernelHandle process)
        {
            this.job = job;
            this.process = process;
        }

        internal static NativeJob Launch(string python, string script, string directory, string environment, bool isolated = false)
        {
            var job = CreateJobObject(IntPtr.Zero, null);
            try
            {
                if (job.IsInvalid) throw new Win32Exception();
                var limits = new ExtendedLimits();
                limits.Basic.LimitFlags = 0x2000; // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if (!SetInformationJobObject(job, 9, ref limits, Marshal.SizeOf(limits))) throw new Win32Exception();
                var sa = new SecurityAttributes();
                sa.Length = Marshal.SizeOf(sa);
                sa.Inherit = true;
                // 워커 라이브러리가 원문이나 자격 증명을 진단 출력에 쓸 수 있어 NUL로 보낸다.
                using (var nul = CreateFile("NUL", 0xc0000000, 3, ref sa, 3, 0, IntPtr.Zero))
                {
                    if (nul.IsInvalid) throw new Win32Exception();
                    return CreateWorker(job, nul, python, script, directory, environment, isolated);
                }
            }
            catch
            {
                job.Dispose();
                throw;
            }
        }

        private static NativeJob CreateWorker(KernelHandle job, KernelHandle nul,
            string python, string script, string directory, string environment, bool isolated)
        {
            // PROC_THREAD_ATTRIBUTE_JOB_LIST로 프로세스가 생성되는 순간부터 작업 개체에 포함한다.
            IntPtr size = IntPtr.Zero;
            InitializeProcThreadAttributeList(IntPtr.Zero, 2, 0, ref size);
            if (size == IntPtr.Zero) throw new Win32Exception();
            IntPtr list = Marshal.AllocHGlobal(size);
            IntPtr values = Marshal.AllocHGlobal(IntPtr.Size * 2);
            bool initialized = false;
            try
            {
                initialized = InitializeProcThreadAttributeList(list, 2, 0, ref size);
                if (!initialized) throw new Win32Exception();
                Marshal.WriteIntPtr(values, job.DangerousGetHandle());
                Marshal.WriteIntPtr(values, IntPtr.Size, nul.DangerousGetHandle());
                SetAttribute(list, 0x2000d, values);                          // JOB_LIST
                SetAttribute(list, 0x20002, IntPtr.Add(values, IntPtr.Size)); // HANDLE_LIST
                var start = new StartupEx();
                start.Info.Size = Marshal.SizeOf(start);
                start.Info.Flags = 0x100; // STARTF_USESTDHANDLES
                start.Info.Input = start.Info.Output = start.Info.Error = nul.DangerousGetHandle();
                start.Attributes = list;
                var command = new StringBuilder("\"" + python + (isolated ? "\" -I \"" : "\" \"") + script + "\"");
                ProcessInfo info;
                // 콘솔 없이 시작하고 확장 시작 정보와 UTF-16 환경 블록을 함께 적용한다.
                if (!CreateProcess(python, command, IntPtr.Zero, IntPtr.Zero, true,
                        0x08080400, environment, directory, ref start, out info))
                    throw new Win32Exception();
                using (var thread = new KernelHandle(info.Thread))
                    return new NativeJob(job, new KernelHandle(info.Process));
            }
            finally
            {
                if (initialized) DeleteProcThreadAttributeList(list);
                Marshal.FreeHGlobal(values);
                Marshal.FreeHGlobal(list);
                GC.KeepAlive(nul);
                GC.KeepAlive(job);
            }
        }

        private static void SetAttribute(IntPtr list, int key, IntPtr value)
        {
            if (!UpdateProcThreadAttribute(list, 0, new IntPtr(key), value, new IntPtr(IntPtr.Size),
                    IntPtr.Zero, IntPtr.Zero)) throw new Win32Exception();
        }

        internal bool HasExited(out uint code)
        {
            code = 0;
            return WaitForSingleObject(process, 0) == 0 && GetExitCodeProcess(process, out code);
        }

        internal bool OwnsConnection(IPEndPoint server, IPEndPoint client)
        {
            bool v6 = server.AddressFamily == AddressFamily.InterNetworkV6;
            int family = v6 ? 23 : 2;
            int size = 0;
            // 연결과 PID를 포함하는 IPv4·IPv6 TCP 테이블을 조회한다.
            const int connections = 4;
            if (GetExtendedTcpTable(IntPtr.Zero, ref size, false, family, connections, 0) != 122) return false;
            IntPtr table = Marshal.AllocHGlobal(size);
            try
            {
                if (GetExtendedTcpTable(table, ref size, false, family, connections, 0) != 0) return false;
                int count = Marshal.ReadInt32(table);
                for (int i = 0; i < count; i++)
                {
                    IntPtr row = IntPtr.Add(table, 4 + i * (v6 ? 56 : 24));
                    if (Marshal.ReadInt32(row, v6 ? 48 : 0) != 5) continue; // ESTABLISHED
                    if (!MatchesEndpoint(row, v6 ? 0 : 4, server, v6) ||
                        !MatchesEndpoint(row, v6 ? 24 : 12, client, v6)) continue;
                    return ContainsProcess(Marshal.ReadInt32(row, v6 ? 52 : 20));
                }
                return false;
            }
            finally { Marshal.FreeHGlobal(table); }
        }

        internal bool ContainsProcess(int pid)
        {
            using (var owner = OpenProcess(0x400, false, pid))
            {
                bool member;
                return !owner.IsInvalid && IsProcessInJob(owner, job, out member) && member;
            }
        }

        private static bool MatchesEndpoint(IntPtr row, int offset, IPEndPoint endpoint, bool v6)
        {
            int portOffset = offset + (v6 ? 20 : 4);
            int port = Marshal.ReadByte(row, portOffset) * 256 + Marshal.ReadByte(row, portOffset + 1);
            if (port != endpoint.Port) return false;
            byte[] bytes = endpoint.Address.GetAddressBytes();
            for (int i = 0; i < bytes.Length; i++)
                if (Marshal.ReadByte(row, offset + i) != bytes[i]) return false;
            return !v6 || endpoint.Address.ScopeId == (uint)IPAddress.NetworkToHostOrder(Marshal.ReadInt32(row, offset + 16));
        }

        public void Dispose()
        {
            try
            {
                // 가상환경 런처가 종료된 뒤에도 실제 워커가 포트를 점유할 수 있다.
                if (TerminateJobObject(job, 1))
                {
                    var wait = Stopwatch.StartNew();
                    var counts = new JobAccounting();
                    while (wait.ElapsedMilliseconds < 2500 &&
                           QueryInformationJobObject(job, 1, out counts, Marshal.SizeOf(counts), IntPtr.Zero) &&
                           counts.ActiveProcesses != 0)
                        Thread.Sleep(20);
                }
            }
            finally
            {
                job.Dispose();
                process.Dispose();
            }
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct SecurityAttributes { public int Length; public IntPtr Descriptor; public bool Inherit; }
        [StructLayout(LayoutKind.Sequential)]
        private struct BasicLimits
        {
            public long ProcessTime, JobTime;
            public uint LimitFlags;
            public UIntPtr MinimumWorkingSet, MaximumWorkingSet;
            public uint ActiveProcessLimit;
            public UIntPtr Affinity;
            public uint PriorityClass, SchedulingClass;
        }
        [StructLayout(LayoutKind.Sequential)]
        private struct ExtendedLimits
        {
            public BasicLimits Basic;
            public ulong ReadOps, WriteOps, OtherOps, ReadBytes, WriteBytes, OtherBytes;
            public UIntPtr ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemory, PeakJobMemory;
        }
        [StructLayout(LayoutKind.Sequential)]
        private struct JobAccounting
        {
            public long UserTime, KernelTime, UserPeriod, KernelPeriod;
            public uint PageFaults, TotalProcesses, ActiveProcesses, TerminatedProcesses;
        }
        [StructLayout(LayoutKind.Sequential)]
        private struct StartupInfo
        {
            public int Size;
            public IntPtr Reserved, Desktop, Title;
            public int X, Y, XSize, YSize, XChars, YChars, Fill, Flags;
            public short Show, ReservedCount;
            public IntPtr ReservedBytes, Input, Output, Error;
        }
        [StructLayout(LayoutKind.Sequential)]
        private struct StartupEx { public StartupInfo Info; public IntPtr Attributes; }
        [StructLayout(LayoutKind.Sequential)]
        private struct ProcessInfo { public IntPtr Process, Thread; public uint ProcessId, ThreadId; }

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern KernelHandle CreateJobObject(IntPtr security, string name);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool SetInformationJobObject(KernelHandle job, int infoClass, ref ExtendedLimits info, int size);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool QueryInformationJobObject(KernelHandle job, int infoClass,
            out JobAccounting info, int size, IntPtr returned);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool TerminateJobObject(KernelHandle job, uint code);
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern KernelHandle CreateFile(string path, uint access, uint share, ref SecurityAttributes sa,
            uint disposition, uint attributes, IntPtr template);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool InitializeProcThreadAttributeList(IntPtr list, int count, int flags, ref IntPtr size);
        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool UpdateProcThreadAttribute(IntPtr list, int flags, IntPtr key, IntPtr value,
            IntPtr size, IntPtr previous, IntPtr returned);
        [DllImport("kernel32.dll")]
        private static extern void DeleteProcThreadAttributeList(IntPtr list);
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern bool CreateProcess(string app, StringBuilder command, IntPtr processSecurity,
            IntPtr threadSecurity, bool inherit, uint flags, string env, string directory, ref StartupEx start,
            out ProcessInfo info);
        [DllImport("kernel32.dll")]
        private static extern uint WaitForSingleObject(KernelHandle handle, uint timeout);
        [DllImport("kernel32.dll")]
        private static extern bool GetExitCodeProcess(KernelHandle handle, out uint code);
        [DllImport("kernel32.dll")]
        private static extern KernelHandle OpenProcess(uint access, bool inherit, int pid);
        [DllImport("kernel32.dll")]
        private static extern bool IsProcessInJob(KernelHandle process, KernelHandle job, out bool member);
        [DllImport("iphlpapi.dll")]
        private static extern uint GetExtendedTcpTable(IntPtr table, ref int size, bool sorted,
            int family, int tableClass, int reserved);
    }
}
