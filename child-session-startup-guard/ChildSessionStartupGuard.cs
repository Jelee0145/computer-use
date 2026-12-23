using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

namespace ChildSessionStartupGuard {
    internal static class Native {
        public static readonly UIntPtr HKEY_CURRENT_USER = new UIntPtr(0x80000001u);
        public const uint REG_OPTION_VOLATILE = 0x00000001u;
        public const int KEY_ALL_ACCESS = 0x000F003F;
        public const int KEY_READ = 0x00020019;
        public const uint REG_CREATED_NEW_KEY = 1;
        public const int SM_REMOTESESSION = 0x1000;
        public const int WTSUserName = 5;
        public const uint INVALID_SESSION = 0xFFFFFFFFu;

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        public struct WTS_SESSION_INFO {
            public uint SessionId;
            public string pWinStationName;
            public int State;
        }

        [DllImport("advapi32.dll", CharSet = CharSet.Unicode)]
        public static extern int RegCreateKeyExW(
            UIntPtr hKey,
            string lpSubKey,
            uint Reserved,
            string lpClass,
            uint dwOptions,
            int samDesired,
            IntPtr lpSecurityAttributes,
            out IntPtr phkResult,
            out uint lpdwDisposition);

        [DllImport("advapi32.dll", CharSet = CharSet.Unicode)]
        public static extern int RegOpenKeyExW(
            UIntPtr hKey,
            string lpSubKey,
            uint ulOptions,
            int samDesired,
            out IntPtr phkResult);

        [DllImport("advapi32.dll")]
        public static extern int RegCloseKey(IntPtr hKey);

        [DllImport("advapi32.dll", CharSet = CharSet.Unicode)]
        public static extern int RegEnumKeyExW(
            IntPtr hKey,
            uint dwIndex,
            StringBuilder lpName,
            ref uint lpcchName,
            IntPtr lpReserved,
            IntPtr lpClass,
            IntPtr lpcchClass,
            IntPtr lpftLastWriteTime);

        [DllImport("wtsapi32.dll")]
        public static extern bool WTSGetChildSessionId(out uint pSessionId);

        [DllImport("wtsapi32.dll", CharSet = CharSet.Unicode)]
        public static extern bool WTSEnumerateSessionsW(
            IntPtr hServer,
            uint Reserved,
            uint Version,
            out IntPtr ppSessionInfo,
            out uint pCount);

        [DllImport("wtsapi32.dll", CharSet = CharSet.Unicode)]
        public static extern bool WTSQuerySessionInformationW(
            IntPtr hServer,
            uint SessionId,
            int WTSInfoClass,
            out IntPtr ppBuffer,
            out uint pBytesReturned);

        [DllImport("wtsapi32.dll")]
        public static extern void WTSFreeMemory(IntPtr pMemory);

        [DllImport("user32.dll")]
        public static extern int GetSystemMetrics(int nIndex);
    }

    internal static class Program {
        private const string SessionInfoRoot = @"Software\Microsoft\Windows\CurrentVersion\Explorer\SessionInfo";
        private static readonly string[] GuardSubKeys = new string[] {
            "RunStuffHasBeenRun",
            "StartupHasBeenRun",
            "LogonSoundHasBeenPlayed"
        };

        private static string _logPath;
        private static readonly object _logLock = new object();

        private static void Log(string msg) {
            string line = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss.fff") + " " + msg;
            Console.WriteLine(line);
            if (!string.IsNullOrEmpty(_logPath)) {
                lock (_logLock) {
                    try {
                        string dir = Path.GetDirectoryName(_logPath);
                        if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir)) {
                            Directory.CreateDirectory(dir);
                        }
                        File.AppendAllText(_logPath, line + Environment.NewLine, Encoding.UTF8);
                    } catch {
                    }
                }
            }
        }

        private static int GetCurrentSessionId() {
            using (Process p = Process.GetCurrentProcess()) {
                return p.SessionId;
            }
        }

        private static string QuerySessionUser(uint sessionId) {
            IntPtr buf = IntPtr.Zero;
            uint bytes = 0;
            try {
                if (Native.WTSQuerySessionInformationW(IntPtr.Zero, sessionId, Native.WTSUserName, out buf, out bytes) && buf != IntPtr.Zero) {
                    return Marshal.PtrToStringUni(buf) ?? string.Empty;
                }
            } finally {
                if (buf != IntPtr.Zero) {
                    Native.WTSFreeMemory(buf);
                }
            }
            return string.Empty;
        }

        private static List<uint> ListSessions() {
            List<uint> ids = new List<uint>();
            IntPtr pInfo = IntPtr.Zero;
            uint count = 0;
            try {
                if (Native.WTSEnumerateSessionsW(IntPtr.Zero, 0, 1, out pInfo, out count) && pInfo != IntPtr.Zero) {
                    int size = Marshal.SizeOf(typeof(Native.WTS_SESSION_INFO));
                    for (uint i = 0; i < count; i++) {
                        IntPtr itemPtr = new IntPtr(pInfo.ToInt64() + (long)i * size);
                        Native.WTS_SESSION_INFO info = (Native.WTS_SESSION_INFO)Marshal.PtrToStructure(itemPtr, typeof(Native.WTS_SESSION_INFO));
                        ids.Add(info.SessionId);
                    }
                }
            } finally {
                if (pInfo != IntPtr.Zero) {
                    Native.WTSFreeMemory(pInfo);
                }
            }
            return ids;
        }

        private static HashSet<string> ListExistingSessionInfoKeys() {
            HashSet<string> set = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            IntPtr hk = IntPtr.Zero;
            if (Native.RegOpenKeyExW(Native.HKEY_CURRENT_USER, SessionInfoRoot, 0, Native.KEY_READ, out hk) != 0) {
                return set;
            }
            try {
                uint idx = 0;
                while (true) {
                    StringBuilder sb = new StringBuilder(128);
                    uint len = (uint)sb.Capacity;
                    int rc = Native.RegEnumKeyExW(hk, idx, sb, ref len, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero);
                    if (rc != 0) {
                        break;
                    }
                    set.Add(sb.ToString());
                    idx++;
                }
            } finally {
                Native.RegCloseKey(hk);
            }
            return set;
        }

        private static bool IsSafeTargetSession(uint targetId, int parentId) {
            if (targetId == 0 || targetId == Native.INVALID_SESSION) {
                return false;
            }
            if ((int)targetId == parentId) {
                return false;
            }
            return true;
        }

        private static int CreateVolatileKey(string subKey, out string dispText) {
            IntPtr hk = IntPtr.Zero;
            uint disp = 0;
            int rc = Native.RegCreateKeyExW(
                Native.HKEY_CURRENT_USER,
                subKey,
                0,
                null,
                Native.REG_OPTION_VOLATILE,
                Native.KEY_ALL_ACCESS,
                IntPtr.Zero,
                out hk,
                out disp);
            if (rc == 0 && hk != IntPtr.Zero) {
                Native.RegCloseKey(hk);
            }
            dispText = (disp == Native.REG_CREATED_NEW_KEY) ? "created" : ("existed(" + disp + ")");
            return rc;
        }

        private static bool ProtectSession(uint childId, int parentId, string source) {
            if (!IsSafeTargetSession(childId, parentId)) {
                Log("SKIP unsafe target session=" + childId + " parent=" + parentId + " source=" + source);
                return false;
            }
            string baseKey = SessionInfoRoot + "\\" + childId;
            string disp;
            int rcBase = CreateVolatileKey(baseKey, out disp);
            Log("PROTECT start session=" + childId + " source=" + source + " baseRc=" + rcBase + " baseDisp=" + disp);
            bool allOk = (rcBase == 0);
            for (int i = 0; i < GuardSubKeys.Length; i++) {
                string keyName = GuardSubKeys[i];
                string fullSub = baseKey + "\\" + keyName;
                string subDisp;
                int rc = CreateVolatileKey(fullSub, out subDisp);
                Log("  KEY " + keyName + " rc=" + rc + " disp=" + subDisp);
                if (rc != 0) {
                    allOk = false;
                }
            }
            return allOk;
        }

        private static bool HasProcessInSession(string nameNoExt, uint sessionId) {
            Process[] procs = Process.GetProcessesByName(nameNoExt);
            try {
                for (int i = 0; i < procs.Length; i++) {
                    try {
                        if ((uint)procs[i].SessionId == sessionId) {
                            return true;
                        }
                    } catch {
                    }
                }
            } finally {
                for (int i = 0; i < procs.Length; i++) {
                    procs[i].Dispose();
                }
            }
            return false;
        }

        private static int RunCheck() {
            int mySid = GetCurrentSessionId();
            int isRemote = Native.GetSystemMetrics(Native.SM_REMOTESESSION);
            uint childId = 0;
            bool childOk = Native.WTSGetChildSessionId(out childId);
            List<uint> active = ListSessions();
            HashSet<string> keys = ListExistingSessionInfoKeys();
            Console.WriteLine("currentSession=" + mySid + " SM_REMOTESESSION=" + isRemote);
            Console.WriteLine("WTSGetChildSessionId ok=" + childOk + " id=" + childId);
            Console.WriteLine("activeSessions=" + string.Join(",", active.ConvertAll(delegate(uint u) { return u.ToString(); }).ToArray()));
            List<string> keyList = new List<string>(keys);
            keyList.Sort();
            Console.WriteLine("sessionInfoKeys=" + string.Join(",", keyList.ToArray()));
            return 0;
        }

        private static int RunWatch(int pollMs, int maxSeconds, string stopFile, bool exitAfterProtect) {
            int parentId = GetCurrentSessionId();
            string myUser = Environment.UserName;
            HashSet<uint> baselineSessions = new HashSet<uint>(ListSessions());
            HashSet<string> baselineKeys = ListExistingSessionInfoKeys();
            HashSet<uint> protectedSessions = new HashSet<uint>();
            HashSet<uint> explorerLogged = new HashSet<uint>();

            Log("WATCH started pid=" + Process.GetCurrentProcess().Id + " parentSession=" + parentId + " user=" + myUser + " pollMs=" + pollMs + " maxSeconds=" + maxSeconds);
            Log("BASELINE activeSessions=" + string.Join(",", new List<uint>(baselineSessions).ConvertAll(delegate(uint u) { return u.ToString(); }).ToArray()));
            List<string> bkl = new List<string>(baselineKeys);
            bkl.Sort();
            Log("BASELINE sessionInfoKeys=" + string.Join(",", bkl.ToArray()));

            Stopwatch sw = Stopwatch.StartNew();
            while (maxSeconds <= 0 || sw.Elapsed.TotalSeconds < maxSeconds) {
                if (!string.IsNullOrEmpty(stopFile) && File.Exists(stopFile)) {
                    Log("WATCH stop file detected, exiting");
                    break;
                }

                uint childId = 0;
                if (Native.WTSGetChildSessionId(out childId) && IsSafeTargetSession(childId, parentId)) {
                    if (!protectedSessions.Contains(childId)) {
                        string user = QuerySessionUser(childId);
                        Log("DETECTED via WTSGetChildSessionId id=" + childId + " user=" + user + " keyExistedBefore=" + baselineKeys.Contains(childId.ToString()));
                        ProtectSession(childId, parentId, "WTSGetChildSessionId");
                        protectedSessions.Add(childId);
                    }
                }

                List<uint> currentSessions = ListSessions();
                for (int i = 0; i < currentSessions.Count; i++) {
                    uint sid = currentSessions[i];
                    if (baselineSessions.Contains(sid) || !IsSafeTargetSession(sid, parentId)) {
                        continue;
                    }
                    if (!protectedSessions.Contains(sid)) {
                        string user = QuerySessionUser(sid);
                        if (string.IsNullOrEmpty(user) || string.Equals(user, myUser, StringComparison.OrdinalIgnoreCase)) {
                            Log("DETECTED via WTSEnumerateSessions id=" + sid + " user=" + user + " keyExistedBefore=" + baselineKeys.Contains(sid.ToString()));
                            ProtectSession(sid, parentId, "WTSEnumerateSessions");
                            protectedSessions.Add(sid);
                        }
                    }
                }

                foreach (uint sid in protectedSessions) {
                    if (!explorerLogged.Contains(sid) && HasProcessInSession("explorer", sid)) {
                        Log("EXPLORER_SEEN session=" + sid);
                        explorerLogged.Add(sid);
                        if (exitAfterProtect) {
                            Log("WATCH exit-after-protect complete");
                            return 0;
                        }
                    }
                }

                Thread.Sleep(pollMs);
            }

            Log("WATCH finished protectedCount=" + protectedSessions.Count);
            return 0;
        }

        private static void PrintHelp() {
            Console.WriteLine("ChildSessionStartupGuard");
            Console.WriteLine("  --check");
            Console.WriteLine("  --watch [--log PATH] [--poll-ms N] [--max-seconds N] [--stop-file PATH] [--exit-after-protect]");
            Console.WriteLine("  --protect-once <sessionId> [--log PATH]");
        }

        public static int Main(string[] args) {
            if (args.Length == 0 || args[0] == "--help" || args[0] == "-h") {
                PrintHelp();
                return 0;
            }

            string mode = args[0];
            int pollMs = 15;
            int maxSeconds = 600;
            string stopFile = null;
            bool exitAfterProtect = false;

            for (int i = 1; i < args.Length; i++) {
                if (args[i] == "--log" && i + 1 < args.Length) {
                    _logPath = args[++i];
                } else if (args[i] == "--poll-ms" && i + 1 < args.Length) {
                    pollMs = Math.Max(5, int.Parse(args[++i]));
                } else if (args[i] == "--max-seconds" && i + 1 < args.Length) {
                    maxSeconds = int.Parse(args[++i]);
                } else if (args[i] == "--stop-file" && i + 1 < args.Length) {
                    stopFile = args[++i];
                } else if (args[i] == "--exit-after-protect") {
                    exitAfterProtect = true;
                }
            }

            if (mode == "--check") {
                return RunCheck();
            }
            if (mode == "--watch") {
                return RunWatch(pollMs, maxSeconds, stopFile, exitAfterProtect);
            }
            if (mode == "--protect-once" && args.Length >= 2) {
                uint target = uint.Parse(args[1]);
                int parentId = GetCurrentSessionId();
                return ProtectSession(target, parentId, "manual") ? 0 : 2;
            }

            PrintHelp();
            return 1;
        }
    }
}