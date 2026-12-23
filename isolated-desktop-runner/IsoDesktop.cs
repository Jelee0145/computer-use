using Microsoft.Win32.SafeHandles;
using System;
using System.Collections;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Net.WebSockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;

public class IsoDesktopHost : IDisposable
{
    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateDesktop(string name, IntPtr device, IntPtr mode, int flags, int access, IntPtr security);

    [DllImport("user32.dll", SetLastError = true)]
    static extern bool SetThreadDesktop(IntPtr desktop);

    [DllImport("user32.dll")]
    static extern bool CloseDesktop(IntPtr desktop);

    [DllImport("user32.dll")]
    static extern IntPtr GetThreadDesktop(int threadId);

    [DllImport("kernel32.dll")]
    static extern int GetCurrentThreadId();

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern bool GetUserObjectInformation(IntPtr handle, int index, StringBuilder buffer, int size, out int needed);

    [DllImport("user32.dll")]
    static extern IntPtr OpenInputDesktop(int flags, bool inherit, int access);

    [DllImport("user32.dll")]
    static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll")]
    static extern uint GetClipboardSequenceNumber();

    [DllImport("user32.dll")]
    static extern bool GetCursorPos(out long point);

    [DllImport("user32.dll")]
    static extern int GetWindowThreadProcessId(IntPtr hwnd, out int pid);

    [DllImport("user32.dll")]
    static extern bool EnumWindows(EnumWindowCallback callback, IntPtr data);

    [DllImport("user32.dll")]
    static extern bool EnumDesktopWindows(IntPtr desktop, EnumWindowCallback callback, IntPtr data);

    delegate bool EnumWindowCallback(IntPtr hwnd, IntPtr data);

    [DllImport("user32.dll")]
    static extern bool IsWindowVisible(IntPtr hwnd);

    [DllImport("user32.dll")]
    static extern bool GetWindowRect(IntPtr hwnd, out Rect rect);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int GetWindowText(IntPtr hwnd, StringBuilder buffer, int maxCount);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int GetClassName(IntPtr hwnd, StringBuilder buffer, int maxCount);

    [DllImport("user32.dll", SetLastError = true)]
    static extern bool PostMessage(IntPtr hwnd, uint msg, IntPtr wParam, IntPtr lParam);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CloseHandle(IntPtr handle);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern IntPtr CreateJobObject(IntPtr security, string name);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetInformationJobObject(IntPtr job, int infoClass, IntPtr info, int length);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint ResumeThread(IntPtr thread);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool TerminateProcess(IntPtr process, uint exitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool IsProcessInJob(IntPtr process, IntPtr job, out bool inJob);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CreatePipe(out IntPtr readPipe, out IntPtr writePipe, ref SecurityAttrs security, uint size);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetHandleInformation(IntPtr handle, uint mask, uint flags);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcess(
        string applicationName,
        StringBuilder commandLine,
        IntPtr processAttrs,
        IntPtr threadAttrs,
        bool inheritHandles,
        int creationFlags,
        IntPtr environment,
        string currentDir,
        ref StartupInfo startupInfo,
        out ProcessInfo processInfo);

    [StructLayout(LayoutKind.Sequential)]
    struct Rect { public int Left, Top, Right, Bottom; }

    [StructLayout(LayoutKind.Sequential)]
    struct SecurityAttrs { public int Length; public IntPtr SecurityDescriptor; public bool InheritHandle; }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct StartupInfo
    {
        public int Size;
        public string Reserved, Desktop, Title;
        public int X, Y, Width, Height, CountX, CountY, FillAttr, Flags;
        public short ShowWindow, Reserved2;
        public IntPtr ReservedPtr, StdInput, StdOutput, StdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct ProcessInfo { public IntPtr Process, Thread; public int ProcessId, ThreadId; }

    const int CREATE_NO_WINDOW = 0x08000000;
    const int CREATE_SUSPENDED = 0x00000004;
    const int STARTF_USESHOWWINDOW = 0x00000001;
    const int STARTF_USESTDHANDLES = 0x00000100;
    const short SW_SHOWNORMAL = 1;
    const uint HANDLE_FLAG_INHERIT = 0x00000001;
    const uint WM_CLOSE = 0x0010;
    const string DefaultCuaPath = @"<cua-driver>\bin\cua-driver.exe";
    const string DefaultCodePath = @"<vscode>\Code.exe";

    readonly JavaScriptSerializer json = new JavaScriptSerializer { MaxJsonLength = int.MaxValue, RecursionLimit = 64 };
    readonly string baseDir = AppDomain.CurrentDomain.BaseDirectory;
    readonly string desktopName;
    readonly string runDir;
    readonly bool ownsRunDir;
    readonly string statusFile;
    readonly string cursorFile;
    readonly string stopFile;
    readonly string cuaPath;
    readonly bool withPreview;
    readonly int previewWidth;
    readonly int previewHeight;
    readonly string selfCaptureDir;

    IntPtr desktopHandle;
    IntPtr jobHandle;
    Process previewProc;
    Process driverProc;
    StreamWriter driverIn;
    StreamReader driverOut;
    Thread stderrThread;
    string lastStderr = "";
    string driverVersion = "";
    int rpcSeq = 1;

    readonly BlockingCollection<DesktopJob> desktopQueue = new BlockingCollection<DesktopJob>();
    Thread desktopThread;
    Thread monitorThread;
    volatile bool shuttingDown;
    volatile bool disposed;

    readonly object metricsLock = new object();
    int metricSamples;
    int metricOtherDesktop;
    int metricFocusChanges;
    int metricTestFocus;
    int metricPreviewFocus;
    int metricMouseChanges;
    int metricClipboardChanges;
    readonly List<string> fgEvents = new List<string>();

    readonly object cursorLock = new object();
    double lastCursorX;
    double lastCursorY;

    ClientWebSocket cdpSocket;
    int cdpPort;
    int cdpSeq;
    long cdpHwnd;
    int cdpPid;

    public IsoDesktopHost(bool withPreview, int previewWidth, int previewHeight, string customRunDir, string cuaPath, string selfCaptureDir)
    {
        this.withPreview = withPreview;
        this.previewWidth = previewWidth;
        this.previewHeight = previewHeight;
        this.selfCaptureDir = selfCaptureDir;
        this.cuaPath = string.IsNullOrEmpty(cuaPath) ? DefaultCuaPath : cuaPath;
        desktopName = "CuaIso_" + Guid.NewGuid().ToString("N");
        if (string.IsNullOrEmpty(customRunDir))
        {
            runDir = Path.Combine(Path.GetTempPath(), desktopName);
            ownsRunDir = true;
        }
        else
        {
            runDir = Path.GetFullPath(customRunDir);
            ownsRunDir = false;
        }
        Directory.CreateDirectory(runDir);
        statusFile = Path.Combine(runDir, "status.txt");
        cursorFile = Path.Combine(runDir, "cursor.log");
        stopFile = Path.Combine(runDir, "preview.stop");
        File.WriteAllText(statusFile, "就绪", new UTF8Encoding(false));
    }

    public void Start()
    {
        if (GetInputDesktopName() != "Default" || GetDesktopName(GetThreadDesktop(GetCurrentThreadId())) != "Default")
            throw new InvalidOperationException("Host must start on the Default desktop");
        if (!File.Exists(cuaPath))
            throw new FileNotFoundException("cua-driver.exe not found", cuaPath);

        desktopHandle = CreateDesktop(desktopName, IntPtr.Zero, IntPtr.Zero, 0, 0x1ff, IntPtr.Zero);
        if (desktopHandle == IntPtr.Zero) throw new Win32Exception();

        jobHandle = CreateJobObject(IntPtr.Zero, null);
        IntPtr limitBuf = Marshal.AllocHGlobal(144);
        try
        {
            Marshal.Copy(new byte[144], 0, limitBuf, 144);
            Marshal.WriteInt32(limitBuf, 16, 0x2000);
            if (!SetInformationJobObject(jobHandle, 9, limitBuf, 144))
                throw new Win32Exception();
        }
        finally { Marshal.FreeHGlobal(limitBuf); }

        StartDesktopOpsThread();
        if (withPreview) StartPreviewWindow();
        StartMonitorThread();
        StartDriver();
    }

    static string GetDesktopName(IntPtr handle)
    {
        int needed;
        var sb = new StringBuilder(256);
        return GetUserObjectInformation(handle, 2, sb, sb.Capacity * 2, out needed) ? sb.ToString() : "?";
    }

    static string GetInputDesktopName()
    {
        IntPtr handle = OpenInputDesktop(0, false, 1);
        if (handle == IntPtr.Zero) return "?";
        try { return GetDesktopName(handle); } finally { CloseDesktop(handle); }
    }

    void StartDesktopOpsThread()
    {
        var ready = new ManualResetEventSlim(false);
        Exception startError = null;
        desktopThread = new Thread(delegate()
        {
            try
            {
                if (!SetThreadDesktop(desktopHandle))
                    throw new Win32Exception();
                if (GetDesktopName(GetThreadDesktop(GetCurrentThreadId())) != desktopName)
                    throw new InvalidOperationException("Failed to verify worker thread desktop");
            }
            catch (Exception ex)
            {
                startError = ex;
            }
            finally
            {
                ready.Set();
            }
            if (startError != null) return;
            foreach (var job in desktopQueue.GetConsumingEnumerable())
            {
                try { job.Result = job.Work(); }
                catch (Exception ex) { job.Error = ex; }
                finally { job.Done.Set(); }
            }
        }) { IsBackground = true, Name = "IsoDesktopOps" };
        desktopThread.Start();
        ready.Wait();
        if (startError != null) throw startError;
    }

    T RunOnDesktop<T>(Func<T> work)
    {
        var job = new DesktopJob { Work = delegate { return work(); } };
        desktopQueue.Add(job);
        job.Done.Wait();
        if (job.Error != null) throw job.Error;
        return (T)job.Result;
    }

    void StartPreviewWindow()
    {
        string previewExe = Path.Combine(baseDir, "DeskLiveView.exe");
        if (!File.Exists(previewExe))
            throw new FileNotFoundException("DeskLiveView.exe not found", previewExe);
        var args = new StringBuilder();
        args.Append("--attach ").Append(desktopName);
        args.Append(" --status-file \"").Append(statusFile).Append('"');
        args.Append(" --cursor-file \"").Append(cursorFile).Append('"');
        args.Append(" --stop-file \"").Append(stopFile).Append('"');
        args.Append(" --parent-pid ").Append(Process.GetCurrentProcess().Id);
        args.Append(" --width ").Append(previewWidth);
        args.Append(" --height ").Append(previewHeight);
        if (!string.IsNullOrEmpty(selfCaptureDir))
        {
            Directory.CreateDirectory(selfCaptureDir);
            args.Append(" --self-capture \"").Append(selfCaptureDir).Append('"');
        }
        var startInfo = new ProcessStartInfo
        {
            FileName = previewExe,
            Arguments = args.ToString(),
            UseShellExecute = false
        };
        previewProc = Process.Start(startInfo);
    }

    void StartMonitorThread()
    {
        monitorThread = new Thread(delegate()
        {
            IntPtr lastFg = GetForegroundWindow();
            uint lastClip = GetClipboardSequenceNumber();
            long lastPos;
            GetCursorPos(out lastPos);
            while (!shuttingDown)
            {
                Thread.Sleep(20);
                if (shuttingDown) break;
                bool inputChanged = GetInputDesktopName() != "Default";
                IntPtr fg = GetForegroundWindow();
                bool fgChanged = fg != lastFg;
                int fgPid = 0;
                string fgName = null;
                bool isTest = false;
                bool isPreview = false;
                if (fgChanged)
                {
                    lastFg = fg;
                    GetWindowThreadProcessId(fg, out fgPid);
                    try
                    {
                        if (previewProc != null && !previewProc.HasExited && fgPid == previewProc.Id) isPreview = true;
                        var fgProc = Process.GetProcessById(fgPid);
                        fgName = fgProc.ProcessName;
                        bool inJob;
                        if (IsProcessInJob(fgProc.Handle, jobHandle, out inJob) && inJob) isTest = true;
                    }
                    catch { fgName = "?"; }
                }
                long pos;
                GetCursorPos(out pos);
                bool mouseChanged = pos != lastPos;
                if (mouseChanged) lastPos = pos;
                uint clip = GetClipboardSequenceNumber();
                bool clipChanged = clip != lastClip;
                if (clipChanged) lastClip = clip;

                lock (metricsLock)
                {
                    metricSamples++;
                    if (inputChanged) metricOtherDesktop++;
                    if (fgChanged)
                    {
                        metricFocusChanges++;
                        if (isTest) metricTestFocus++;
                        if (isPreview) metricPreviewFocus++;
                        if (fgEvents.Count < 16) fgEvents.Add(fgName + "(" + fgPid + ")");
                    }
                    if (mouseChanged) metricMouseChanges++;
                    if (clipChanged) metricClipboardChanges++;
                }
            }
        }) { IsBackground = true, Name = "IsoDesktopMonitor" };
        monitorThread.Start();
    }

    Process SpawnOnDesktop(string exe, string arguments, string cwd, bool redirectStdio, out StreamWriter stdIn, out StreamReader stdOut, out StreamReader stdErr)
    {
        stdIn = null;
        stdOut = null;
        stdErr = null;
        IntPtr inRead = IntPtr.Zero, inWrite = IntPtr.Zero;
        IntPtr outRead = IntPtr.Zero, outWrite = IntPtr.Zero;
        IntPtr errRead = IntPtr.Zero, errWrite = IntPtr.Zero;

        var startInfo = new StartupInfo();
        startInfo.Size = Marshal.SizeOf(typeof(StartupInfo));
        startInfo.Desktop = @"WinSta0\" + desktopName;
        int flags = CREATE_SUSPENDED;

        if (redirectStdio)
        {
            var sa = new SecurityAttrs { Length = Marshal.SizeOf(typeof(SecurityAttrs)), InheritHandle = true };
            if (!CreatePipe(out inRead, out inWrite, ref sa, 0)) throw new Win32Exception();
            if (!CreatePipe(out outRead, out outWrite, ref sa, 0)) throw new Win32Exception();
            if (!CreatePipe(out errRead, out errWrite, ref sa, 0)) throw new Win32Exception();
            SetHandleInformation(inWrite, HANDLE_FLAG_INHERIT, 0);
            SetHandleInformation(outRead, HANDLE_FLAG_INHERIT, 0);
            SetHandleInformation(errRead, HANDLE_FLAG_INHERIT, 0);
            startInfo.Flags = STARTF_USESTDHANDLES;
            startInfo.StdInput = inRead;
            startInfo.StdOutput = outWrite;
            startInfo.StdError = errWrite;
            flags |= CREATE_NO_WINDOW;
        }
        else
        {
            startInfo.Flags = STARTF_USESHOWWINDOW;
            startInfo.ShowWindow = SW_SHOWNORMAL;
        }

        string cmd = string.IsNullOrEmpty(arguments) ? "\"" + exe + "\"" : "\"" + exe + "\" " + arguments;
        ProcessInfo procInfo;
        bool ok = CreateProcess(
            exe,
            new StringBuilder(cmd),
            IntPtr.Zero,
            IntPtr.Zero,
            redirectStdio,
            flags,
            IntPtr.Zero,
            string.IsNullOrEmpty(cwd) ? runDir : cwd,
            ref startInfo,
            out procInfo);

        if (redirectStdio)
        {
            CloseHandle(inRead);
            CloseHandle(outWrite);
            CloseHandle(errWrite);
        }
        if (!ok)
        {
            int err = Marshal.GetLastWin32Error();
            if (redirectStdio)
            {
                CloseHandle(inWrite);
                CloseHandle(outRead);
                CloseHandle(errRead);
            }
            throw new Win32Exception(err);
        }

        if (!AssignProcessToJobObject(jobHandle, procInfo.Process))
        {
            int err = Marshal.GetLastWin32Error();
            TerminateProcess(procInfo.Process, 1);
            CloseHandle(procInfo.Thread);
            CloseHandle(procInfo.Process);
            if (redirectStdio)
            {
                CloseHandle(inWrite);
                CloseHandle(outRead);
                CloseHandle(errRead);
            }
            throw new Win32Exception(err);
        }

        ResumeThread(procInfo.Thread);
        CloseHandle(procInfo.Thread);
        CloseHandle(procInfo.Process);

        if (redirectStdio)
        {
            var utf8 = new UTF8Encoding(false);
            stdIn = new StreamWriter(new FileStream(new SafeFileHandle(inWrite, true), FileAccess.Write), utf8) { AutoFlush = true, NewLine = "\n" };
            stdOut = new StreamReader(new FileStream(new SafeFileHandle(outRead, true), FileAccess.Read), utf8);
            stdErr = new StreamReader(new FileStream(new SafeFileHandle(errRead, true), FileAccess.Read), utf8);
        }
        return Process.GetProcessById(procInfo.ProcessId);
    }

    void StartDriver()
    {
        StreamReader errReader;
        driverProc = SpawnOnDesktop(cuaPath, "mcp --direct", runDir, true, out driverIn, out driverOut, out errReader);
        stderrThread = new Thread(delegate()
        {
            try
            {
                string line;
                while ((line = errReader.ReadLine()) != null) lastStderr = line;
            }
            catch { }
            finally { errReader.Dispose(); }
        }) { IsBackground = true, Name = "CuaStderrDrain" };
        stderrThread.Start();

        var initParams = new Dictionary<string, object>
        {
            { "protocolVersion", "2025-03-26" },
            { "capabilities", new Dictionary<string, object>() },
            { "clientInfo", new Dictionary<string, object> { { "name", "iso-desktop-runner" }, { "version", "1.0" } } }
        };
        var initRes = SendDriverRpc(1, "initialize", initParams);
        SendDriverRpc(0, "notifications/initialized", new Dictionary<string, object>());
        if (initRes != null && initRes.ContainsKey("serverInfo"))
        {
            var serverInfo = initRes["serverInfo"] as Dictionary<string, object>;
            if (serverInfo != null && serverInfo.ContainsKey("version"))
                driverVersion = Convert.ToString(serverInfo["version"]);
        }
        AssertDriverIsolated();
        var winCheck = SendDriverRpc(++rpcSeq, "tools/call", new Dictionary<string, object>
        {
            { "name", "list_windows" },
            { "arguments", new Dictionary<string, object>() }
        });
        string winText = ExtractContentText(winCheck);
        var defaultHwnds = CollectDesktopHwnds(IntPtr.Zero);
        foreach (Match match in Regex.Matches(winText, @"(?:window_id|hwnd)[="":\s]+(\d+)"))
        {
            long reportedHwnd;
            if (long.TryParse(match.Groups[1].Value, out reportedHwnd) && defaultHwnds.Contains(reportedHwnd))
                throw new InvalidOperationException("cua-driver sees Default desktop window " + reportedHwnd);
        }
        var isoWinCheck = ListWindowsOnDesktop();
        foreach (var item in isoWinCheck)
        {
            long isoHwnd = Convert.ToInt64(item["hwnd"]);
            if (defaultHwnds.Contains(isoHwnd))
                throw new InvalidOperationException("Desktop overlap detected for hwnd " + isoHwnd);
        }
    }

    static HashSet<long> CollectDesktopHwnds(IntPtr desktop)
    {
        var set = new HashSet<long>();
        EnumWindowCallback cb = delegate(IntPtr hwnd, IntPtr data)
        {
            set.Add(hwnd.ToInt64());
            return true;
        };
        if (desktop == IntPtr.Zero) EnumWindows(cb, IntPtr.Zero);
        else EnumDesktopWindows(desktop, cb, IntPtr.Zero);
        return set;
    }

    void AssertDriverIsolated()
    {
        if (driverProc == null || driverProc.HasExited)
            throw new InvalidOperationException("cua-driver process is not running. stderr=" + lastStderr);
        if (GetInputDesktopName() != "Default")
            throw new InvalidOperationException("Input desktop is no longer Default");
        int drvPid = driverProc.Id;
        bool onDefault = false;
        EnumWindows(delegate(IntPtr hwnd, IntPtr data)
        {
            int pid;
            GetWindowThreadProcessId(hwnd, out pid);
            if (pid == drvPid)
            {
                onDefault = true;
                return false;
            }
            return true;
        }, IntPtr.Zero);
        if (onDefault)
            throw new InvalidOperationException("cua-driver created a window on the Default desktop");
    }

    static string EscapeNonAscii(string input)
    {
        var sb = new StringBuilder(input.Length + 16);
        foreach (char ch in input)
        {
            if (ch > 127) sb.Append("\\u").Append(((int)ch).ToString("x4"));
            else sb.Append(ch);
        }
        return sb.ToString();
    }

    Dictionary<string, object> SendDriverRpc(int id, string method, Dictionary<string, object> parameters)
    {
        var payload = new Dictionary<string, object>
        {
            { "jsonrpc", "2.0" },
            { "method", method },
            { "params", parameters ?? new Dictionary<string, object>() }
        };
        if (id > 0) payload["id"] = id;
        driverIn.WriteLine(EscapeNonAscii(json.Serialize(payload)));
        if (id == 0) return null;

        while (true)
        {
            var readTask = driverOut.ReadLineAsync();
            if (!readTask.Wait(20000) || readTask.Result == null)
                throw new TimeoutException("MCP timeout waiting for " + method + ". stderr=" + lastStderr);
            var resp = json.Deserialize<Dictionary<string, object>>(readTask.Result);
            if (resp == null || !resp.ContainsKey("id")) continue;
            if (Convert.ToInt32(resp["id"]) != id) continue;
            if (resp.ContainsKey("error") && resp["error"] != null)
                throw new InvalidOperationException(json.Serialize(resp["error"]));
            return resp.ContainsKey("result") ? resp["result"] as Dictionary<string, object> : new Dictionary<string, object>();
        }
    }

    Dictionary<string, object> CallCua(string toolName, Dictionary<string, object> arguments, string cursorLabel)
    {
        AssertDriverIsolated();
        rpcSeq++;
        var callParams = new Dictionary<string, object>
        {
            { "name", toolName },
            { "arguments", arguments ?? new Dictionary<string, object>() }
        };
        var result = SendDriverRpc(rpcSeq, "tools/call", callParams);
        bool isError = result != null && result.ContainsKey("isError") && Convert.ToBoolean(result["isError"]);
        string textOut = ExtractContentText(result);
        if (!isError)
        {
            if (toolName == "click" || toolName == "double_click" || toolName == "right_click" || toolName == "move_cursor" || toolName == "run_steps")
            {
                var match = Regex.Match(textOut, @"screen \((-?\d+),(-?\d+)\)");
                if (match.Success)
                {
                    double sx = double.Parse(match.Groups[1].Value);
                    double sy = double.Parse(match.Groups[2].Value);
                    string kind = toolName == "move_cursor" ? "move" : "click";
                    EmitCursor(kind, sx, sy, string.IsNullOrEmpty(cursorLabel) ? toolName : cursorLabel);
                }
            }
            else if (!string.IsNullOrEmpty(cursorLabel))
            {
                double cx, cy;
                lock (cursorLock) { cx = lastCursorX; cy = lastCursorY; }
                if (cx > 0 || cy > 0) EmitCursor("move", cx, cy, cursorLabel);
            }
        }
        var structured = result != null && result.ContainsKey("structuredContent") ? result["structuredContent"] : null;
        return new Dictionary<string, object>
        {
            { "ok", !isError },
            { "text", textOut },
            { "structured", structured }
        };
    }

    static string ExtractContentText(Dictionary<string, object> result)
    {
        if (result == null || !result.ContainsKey("content")) return "";
        var list = result["content"] as ArrayList;
        if (list == null) return "";
        var parts = new List<string>();
        foreach (var item in list)
        {
            var dict = item as Dictionary<string, object>;
            if (dict != null && dict.ContainsKey("type") && Convert.ToString(dict["type"]) == "text" && dict.ContainsKey("text"))
                parts.Add(Convert.ToString(dict["text"]));
        }
        return string.Join("\n", parts.ToArray());
    }

    void SetStatus(string text)
    {
        try { File.WriteAllText(statusFile, text ?? "", new UTF8Encoding(false)); } catch { }
    }

    void EmitCursor(string kind, double px, double py, string label)
    {
        lock (cursorLock)
        {
            lastCursorX = px;
            lastCursorY = py;
            try { File.AppendAllText(cursorFile, kind + "|" + px + "|" + py + "|" + (label ?? "") + "\n", new UTF8Encoding(false)); } catch { }
        }
    }

    List<Dictionary<string, object>> ListWindowsOnDesktop()
    {
        return RunOnDesktop(delegate
        {
            var items = new List<Dictionary<string, object>>();
            EnumWindows(delegate(IntPtr hwnd, IntPtr data)
            {
                if (!IsWindowVisible(hwnd)) return true;
                int pid;
                GetWindowThreadProcessId(hwnd, out pid);
                Rect rect;
                if (!GetWindowRect(hwnd, out rect)) return true;
                var titleBuf = new StringBuilder(512);
                GetWindowText(hwnd, titleBuf, titleBuf.Capacity);
                var classBuf = new StringBuilder(256);
                GetClassName(hwnd, classBuf, classBuf.Capacity);
                items.Add(new Dictionary<string, object>
                {
                    { "hwnd", hwnd.ToInt64() },
                    { "pid", pid },
                    { "title", titleBuf.ToString() },
                    { "className", classBuf.ToString() },
                    { "left", rect.Left },
                    { "top", rect.Top },
                    { "right", rect.Right },
                    { "bottom", rect.Bottom }
                });
                return true;
            }, IntPtr.Zero);
            return items;
        });
    }

    Dictionary<string, object> GetWindowRectInfo(long hwndValue)
    {
        return RunOnDesktop(delegate
        {
            Rect rect;
            if (!GetWindowRect(new IntPtr(hwndValue), out rect)) return null;
            return new Dictionary<string, object>
            {
                { "left", rect.Left },
                { "top", rect.Top },
                { "right", rect.Right },
                { "bottom", rect.Bottom }
            };
        });
    }

    Dictionary<string, object> FindLargestWindow(int expectedPid, string titleContains)
    {
        return RunOnDesktop(delegate
        {
            long bestHwnd = 0;
            long bestArea = 0;
            string bestTitle = "";
            string bestClass = "";
            EnumWindows(delegate(IntPtr hwnd, IntPtr data)
            {
                if (!IsWindowVisible(hwnd)) return true;
                int pid;
                GetWindowThreadProcessId(hwnd, out pid);
                if (pid != expectedPid) return true;
                Rect rect;
                if (!GetWindowRect(hwnd, out rect)) return true;
                var titleBuf = new StringBuilder(512);
                GetWindowText(hwnd, titleBuf, titleBuf.Capacity);
                string title = titleBuf.ToString();
                if (!string.IsNullOrEmpty(titleContains) && title.IndexOf(titleContains, StringComparison.Ordinal) < 0) return true;
                long area = (long)(rect.Right - rect.Left) * (rect.Bottom - rect.Top);
                if (area > bestArea)
                {
                    var classBuf = new StringBuilder(256);
                    GetClassName(hwnd, classBuf, classBuf.Capacity);
                    bestArea = area;
                    bestHwnd = hwnd.ToInt64();
                    bestTitle = title;
                    bestClass = classBuf.ToString();
                }
                return true;
            }, IntPtr.Zero);
            if (bestHwnd == 0) return null;
            return new Dictionary<string, object>
            {
                { "hwnd", bestHwnd },
                { "pid", expectedPid },
                { "title", bestTitle },
                { "className", bestClass }
            };
        });
    }

    bool PostCloseWindow(long hwndValue, int expectedPid)
    {
        return RunOnDesktop(delegate
        {
            int pid;
            int tid = GetWindowThreadProcessId(new IntPtr(hwndValue), out pid);
            if (tid == 0 || pid != expectedPid) return false;
            return PostMessage(new IntPtr(hwndValue), WM_CLOSE, IntPtr.Zero, IntPtr.Zero);
        });
    }

    Dictionary<string, object> HandleCommand(string cmd, Dictionary<string, object> p)
    {
        p = p ?? new Dictionary<string, object>();
        if (cmd == "info")
        {
            return new Dictionary<string, object>
            {
                { "desktop", desktopName },
                { "runDir", runDir },
                { "driverVersion", driverVersion },
                { "driverPid", driverProc != null ? driverProc.Id : 0 },
                { "previewEnabled", withPreview },
                { "previewPid", previewProc != null && !previewProc.HasExited ? previewProc.Id : 0 },
                { "cdpPort", cdpPort }
            };
        }
        if (cmd == "status")
        {
            SetStatus(GetStr(p, "text", ""));
            return new Dictionary<string, object> { { "ok", true } };
        }
        if (cmd == "cursor")
        {
            EmitCursor(GetStr(p, "kind", "move"), GetDouble(p, "x", 0), GetDouble(p, "y", 0), GetStr(p, "label", ""));
            return new Dictionary<string, object> { { "ok", true } };
        }
        if (cmd == "list_windows")
        {
            return new Dictionary<string, object> { { "windows", ListWindowsOnDesktop() } };
        }
        if (cmd == "metrics")
        {
            lock (metricsLock)
            {
                return new Dictionary<string, object>
                {
                    { "samples", metricSamples },
                    { "otherInputDesktop", metricOtherDesktop },
                    { "testFocus", metricTestFocus },
                    { "previewFocus", metricPreviewFocus },
                    { "focusChanges", metricFocusChanges },
                    { "mouseChanges", metricMouseChanges },
                    { "clipboardChanges", metricClipboardChanges },
                    { "fgEvents", new List<string>(fgEvents) }
                };
            }
        }
        if (cmd == "launch")
        {
            string exe = GetStr(p, "exe", "");
            string arguments = GetStr(p, "args", "");
            string cwd = GetStr(p, "cwd", runDir);
            string titleContains = GetStr(p, "titleContains", "");
            int timeoutMs = GetInt(p, "timeoutMs", 20000);
            StreamWriter unusedIn;
            StreamReader unusedOut, unusedErr;
            var proc = SpawnOnDesktop(exe, arguments, cwd, false, out unusedIn, out unusedOut, out unusedErr);
            var clock = Stopwatch.StartNew();
            Dictionary<string, object> win = null;
            while (clock.ElapsedMilliseconds < timeoutMs)
            {
                if (proc.HasExited) throw new InvalidOperationException("Launched process exited early with code " + proc.ExitCode);
                win = FindLargestWindow(proc.Id, titleContains);
                if (win != null) break;
                Thread.Sleep(200);
            }
            if (win == null) throw new TimeoutException("Window did not appear within " + timeoutMs + " ms");
            return win;
        }
        if (cmd == "launch_vscode")
        {
            string exe = GetStr(p, "exe", DefaultCodePath);
            string filePath = GetStr(p, "file", "");
            string profileDir = GetStr(p, "profileDir", Path.Combine(runDir, "vscode-profile"));
            string extDir = GetStr(p, "extDir", Path.Combine(runDir, "vscode-ext"));
            bool enableCdp = GetBool(p, "enableCdp", true);
            int timeoutMs = GetInt(p, "timeoutMs", 25000);

            string userDir = Path.Combine(profileDir, "User");
            Directory.CreateDirectory(userDir);
            Directory.CreateDirectory(extDir);
            var settings = new Dictionary<string, object>
            {
                { "telemetry.telemetryLevel", "off" },
                { "update.mode", "none" },
                { "workbench.startupEditor", "none" },
                { "workbench.tips.enabled", false },
                { "editor.accessibilitySupport", "on" },
                { "files.autoSave", "off" },
                { "window.restoreWindows", "none" },
                { "security.workspace.trust.enabled", false }
            };
            File.WriteAllText(Path.Combine(userDir, "settings.json"), json.Serialize(settings), new UTF8Encoding(false));

            int chosenPort = 0;
            var argBuilder = new StringBuilder();
            argBuilder.Append("--new-window --disable-extensions --disable-gpu --force-renderer-accessibility");
            if (enableCdp)
            {
                var listener = new TcpListener(IPAddress.Loopback, 0);
                listener.Start();
                chosenPort = ((IPEndPoint)listener.LocalEndpoint).Port;
                listener.Stop();
                argBuilder.Append(" --remote-debugging-port=").Append(chosenPort);
            }
            argBuilder.Append(" --user-data-dir=\"").Append(profileDir).Append('"');
            argBuilder.Append(" --extensions-dir=\"").Append(extDir).Append('"');
            argBuilder.Append(" --skip-welcome --skip-release-notes");
            if (!string.IsNullOrEmpty(filePath)) argBuilder.Append(" \"").Append(filePath).Append('"');

            SetStatus("正在启动 VS Code");
            StreamWriter unusedIn;
            StreamReader unusedOut, unusedErr;
            var proc = SpawnOnDesktop(exe, argBuilder.ToString(), runDir, false, out unusedIn, out unusedOut, out unusedErr);
            string expectedTitle = string.IsNullOrEmpty(filePath) ? "Visual Studio Code" : Path.GetFileName(filePath);
            var clock = Stopwatch.StartNew();
            Dictionary<string, object> win = null;
            while (clock.ElapsedMilliseconds < timeoutMs)
            {
                if (proc.HasExited) throw new InvalidOperationException("VS Code exited early");
                win = FindLargestWindow(proc.Id, expectedTitle);
                if (win != null) break;
                Thread.Sleep(200);
            }
            if (win == null) throw new TimeoutException("VS Code window not found");

            bool cdpConnected = false;
            if (enableCdp && chosenPort > 0)
            {
                ConnectCdp(chosenPort, Convert.ToInt64(win["hwnd"]), proc.Id, timeoutMs);
                cdpConnected = true;
            }
            SetStatus("VS Code 已就绪");
            win["cdpPort"] = chosenPort;
            win["cdpConnected"] = cdpConnected;
            win["profileDir"] = profileDir;
            return win;
        }
        if (cmd == "cua")
        {
            string tool = GetStr(p, "tool", "");
            var args = p.ContainsKey("arguments") ? p["arguments"] as Dictionary<string, object> : new Dictionary<string, object>();
            string label = GetStr(p, "cursorLabel", "");
            return CallCua(tool, args, label);
        }
        if (cmd == "excel_write_cell")
        {
            return ExcelWriteCell(p);
        }
        if (cmd == "excel_save_and_close")
        {
            return ExcelSaveAndClose(p);
        }
        if (cmd == "cdp_eval")
        {
            string expr = GetStr(p, "expression", "");
            var res = CdpEval(expr);
            return new Dictionary<string, object> { { "value", res } };
        }
        if (cmd == "cdp_edit_and_save")
        {
            return CdpEditAndSave(p);
        }
        if (cmd == "close_window")
        {
            long hwnd = GetLong(p, "windowId", 0);
            int pid = GetInt(p, "pid", 0);
            int timeoutMs = GetInt(p, "timeoutMs", 5000);
            bool posted = PostCloseWindow(hwnd, pid);
            bool exited = false;
            if (pid > 0)
            {
                try
                {
                    var proc = Process.GetProcessById(pid);
                    exited = proc.WaitForExit(timeoutMs);
                }
                catch { exited = true; }
            }
            return new Dictionary<string, object> { { "posted", posted }, { "exited", exited } };
        }
        if (cmd == "shutdown")
        {
            Dispose();
            return new Dictionary<string, object> { { "ok", true } };
        }
        throw new InvalidOperationException("Unknown command: " + cmd);
    }

    Dictionary<string, object> ExcelWriteCell(Dictionary<string, object> p)
    {
        int pid = GetInt(p, "pid", 0);
        long windowId = GetLong(p, "windowId", 0);
        string cell = GetStr(p, "cell", "A1");
        string text = GetStr(p, "text", "");
        bool clearFirst = GetBool(p, "clearFirst", true);

        SetStatus("Excel 定位 " + cell);
        var snap1 = TakeExcelSnapshot(pid, windowId);
        string snap1Text = Convert.ToString(snap1["text"]);
        string snap1Id = GetSnapshotId(snap1);
        string prevValue = "";
        var cellMatch = Regex.Match(snap1Text, @"\[(\d+)\] DataItem """ + Regex.Escape(cell) + @""" \[[^\]]*id=" + Regex.Escape(cell) + @"\b[^\]]*\]");
        if (!cellMatch.Success) throw new InvalidOperationException("Excel cell not found: " + cell);
        var valMatch = Regex.Match(cellMatch.Value, @"value=""([^""]*)""");
        if (valMatch.Success) prevValue = valMatch.Groups[1].Value;
        string cellToken = snap1Id + ":" + cellMatch.Groups[1].Value;

        var clickCell = CallCua("click", new Dictionary<string, object> { { "element_token", cellToken }, { "delivery_mode", "background" } }, "点击 " + cell);
        if (!Convert.ToBoolean(clickCell["ok"])) throw new InvalidOperationException("Click cell failed: " + clickCell["text"]);
        Thread.Sleep(250);

        var snap2 = TakeExcelSnapshot(pid, windowId);
        string snap2Text = Convert.ToString(snap2["text"]);
        string snap2Id = GetSnapshotId(snap2);
        var fbMatch = Regex.Match(snap2Text, @"\[(\d+)\] Edit ""(编辑栏|Formula Bar)""");
        if (!fbMatch.Success) throw new InvalidOperationException("Excel formula bar not found");
        string fbToken = snap2Id + ":" + fbMatch.Groups[1].Value;

        SetStatus("Excel 写入编辑栏 " + cell);
        var clickFb = CallCua("click", new Dictionary<string, object> { { "element_token", fbToken }, { "delivery_mode", "background" } }, "点击编辑栏");
        if (!Convert.ToBoolean(clickFb["ok"])) throw new InvalidOperationException("Click formula bar failed: " + clickFb["text"]);
        Thread.Sleep(200);

        if (clearFirst && !string.IsNullOrEmpty(prevValue))
        {
            int remain = Math.Min(120, prevValue.Length + 4);
            while (remain > 0)
            {
                int batchCount = Math.Min(28, remain);
                var steps = new ArrayList();
                steps.Add(new Dictionary<string, object> { { "tool", "press_key" }, { "args", new Dictionary<string, object> { { "key", "home" } } } });
                for (int idx = 0; idx < batchCount; idx++)
                    steps.Add(new Dictionary<string, object> { { "tool", "press_key" }, { "args", new Dictionary<string, object> { { "key", "delete" } } } });
                steps.Add(new Dictionary<string, object> { { "tool", "press_key" }, { "args", new Dictionary<string, object> { { "key", "end" } } } });
                for (int idx = 0; idx < batchCount; idx++)
                    steps.Add(new Dictionary<string, object> { { "tool", "press_key" }, { "args", new Dictionary<string, object> { { "key", "backspace" } } } });
                CallCua("run_steps", new Dictionary<string, object>
                {
                    { "pid", pid },
                    { "window_id", windowId },
                    { "delivery_mode", "background" },
                    { "steps", steps }
                }, null);
                remain -= batchCount;
            }
        }

        var typed = CallCua("type_text", new Dictionary<string, object>
        {
            { "pid", pid },
            { "window_id", windowId },
            { "text", text },
            { "delay_ms", 0 },
            { "delivery_mode", "background" }
        }, "输入 " + text);
        if (!Convert.ToBoolean(typed["ok"])) throw new InvalidOperationException("type_text failed: " + typed["text"]);
        Thread.Sleep(180);

        CallCua("press_key", new Dictionary<string, object>
        {
            { "pid", pid },
            { "window_id", windowId },
            { "key", "enter" },
            { "delivery_mode", "background" }
        }, null);
        Thread.Sleep(550);

        var snap3 = TakeExcelSnapshot(pid, windowId);
        string snap3Text = Convert.ToString(snap3["text"]);
        string readBack = "";
        var checkMatch = Regex.Match(snap3Text, @"\[\d+\] DataItem """ + Regex.Escape(cell) + @""" \[[^\]]*value=""([^""]*)""");
        if (checkMatch.Success) readBack = checkMatch.Groups[1].Value;
        return new Dictionary<string, object>
        {
            { "ok", true },
            { "cell", cell },
            { "previousValue", prevValue },
            { "writtenText", text },
            { "newValue", readBack }
        };
    }

    Dictionary<string, object> ExcelSaveAndClose(Dictionary<string, object> p)
    {
        int pid = GetInt(p, "pid", 0);
        long windowId = GetLong(p, "windowId", 0);
        bool saveOnClose = GetBool(p, "saveOnClose", true);

        SetStatus("Excel 保存并退出");
        var snap = TakeExcelSnapshot(pid, windowId);
        string snapText = Convert.ToString(snap["text"]);
        string snapId = GetSnapshotId(snap);
        bool clickedSave = false;
        var saveMatch = Regex.Match(snapText, @"\[(\d+)\] Button ""(保存|Save)"" \[[^\]]*invoke");
        if (saveMatch.Success)
        {
            var res = CallCua("click", new Dictionary<string, object>
            {
                { "element_token", snapId + ":" + saveMatch.Groups[1].Value },
                { "delivery_mode", "background" }
            }, "点击保存");
            clickedSave = Convert.ToBoolean(res["ok"]);
            Thread.Sleep(900);
        }

        bool closePosted = PostCloseWindow(windowId, pid);
        Thread.Sleep(1200);
        bool exited = false;
        Process proc = null;
        try { proc = Process.GetProcessById(pid); exited = proc.HasExited; } catch { exited = true; }

        if (!exited)
        {
            foreach (var win in ListWindowsOnDesktop())
            {
                long wh = Convert.ToInt64(win["hwnd"]);
                int wp = Convert.ToInt32(win["pid"]);
                string cls = Convert.ToString(win["className"]);
                if (wh != windowId && wp == pid && Regex.IsMatch(cls, @"^(#32770|NUIDialog|bosa_sdm_)"))
                {
                    var dlgSnap = CallCua("get_window_state", new Dictionary<string, object>
                    {
                        { "pid", wp },
                        { "window_id", wh },
                        { "max_elements", 30 },
                        { "include_screenshot", false }
                    }, null);
                    string dlgText = Convert.ToString(dlgSnap["text"]);
                    string dlgId = GetSnapshotId(dlgSnap);
                    string pat = saveOnClose ? @"\[(\d+)\] Button ""(保存\(S\)|保存|Save)""" : @"\[(\d+)\] Button ""(不保存\(N\)|不保存|Don't Save)""";
                    var btnMatch = Regex.Match(dlgText, pat);
                    if (btnMatch.Success)
                    {
                        CallCua("click", new Dictionary<string, object>
                        {
                            { "element_token", dlgId + ":" + btnMatch.Groups[1].Value },
                            { "delivery_mode", "background" }
                        }, saveOnClose ? "确认保存" : "不保存");
                    }
                }
            }
            if (proc != null) exited = proc.WaitForExit(5000);
        }
        return new Dictionary<string, object>
        {
            { "clickedToolbarSave", clickedSave },
            { "closePosted", closePosted },
            { "exitedNormally", exited }
        };
    }

    Dictionary<string, object> TakeExcelSnapshot(int pid, long windowId)
    {
        var res = CallCua("get_window_state", new Dictionary<string, object>
        {
            { "pid", pid },
            { "window_id", windowId },
            { "max_elements", 1500 },
            { "max_depth", 30 },
            { "include_screenshot", false }
        }, null);
        if (!Convert.ToBoolean(res["ok"])) throw new InvalidOperationException("get_window_state failed: " + res["text"]);
        return res;
    }

    static string GetSnapshotId(Dictionary<string, object> snapResult)
    {
        if (snapResult != null && snapResult.ContainsKey("structured"))
        {
            var structured = snapResult["structured"] as Dictionary<string, object>;
            if (structured != null && structured.ContainsKey("snapshot_id"))
                return Convert.ToString(structured["snapshot_id"]);
        }
        var match = Regex.Match(Convert.ToString(snapResult["text"]), @"snapshot_id[="":\s]+([a-zA-Z0-9._:-]+)");
        return match.Success ? match.Groups[1].Value : "";
    }

    void ConnectCdp(int port, long hwnd, int pid, int timeoutMs)
    {
        string wsUrl = null;
        var clock = Stopwatch.StartNew();
        using (var client = new WebClient())
        {
            client.Proxy = null;
            while (clock.ElapsedMilliseconds < timeoutMs)
            {
                try
                {
                    string raw = client.DownloadString("http://127.0.0.1:" + port + "/json/list");
                    var list = json.Deserialize<ArrayList>(raw);
                    foreach (var entry in list)
                    {
                        var dict = entry as Dictionary<string, object>;
                        if (dict != null && dict.ContainsKey("type") && Convert.ToString(dict["type"]) == "page" && dict.ContainsKey("webSocketDebuggerUrl"))
                        {
                            wsUrl = Convert.ToString(dict["webSocketDebuggerUrl"]);
                            break;
                        }
                    }
                    if (!string.IsNullOrEmpty(wsUrl)) break;
                }
                catch { }
                Thread.Sleep(400);
            }
        }
        if (string.IsNullOrEmpty(wsUrl)) throw new TimeoutException("CDP page target not ready on port " + port);
        if (cdpSocket != null) { try { cdpSocket.Dispose(); } catch { } }
        cdpSocket = new ClientWebSocket();
        cdpSocket.ConnectAsync(new Uri(wsUrl), CancellationToken.None).GetAwaiter().GetResult();
        cdpPort = port;
        cdpHwnd = hwnd;
        cdpPid = pid;
        SendCdp("Runtime.enable", new Dictionary<string, object>());
    }

    Dictionary<string, object> SendCdp(string method, Dictionary<string, object> parameters)
    {
        if (cdpSocket == null || cdpSocket.State != WebSocketState.Open)
            throw new InvalidOperationException("CDP WebSocket is not connected");
        int id = Interlocked.Increment(ref cdpSeq);
        var payload = new Dictionary<string, object>
        {
            { "id", id },
            { "method", method },
            { "params", parameters ?? new Dictionary<string, object>() }
        };
        byte[] bytes = Encoding.UTF8.GetBytes(json.Serialize(payload));
        cdpSocket.SendAsync(new ArraySegment<byte>(bytes), WebSocketMessageType.Text, true, CancellationToken.None).GetAwaiter().GetResult();
        byte[] buffer = new byte[65536];
        while (true)
        {
            using (var ms = new MemoryStream())
            {
                WebSocketReceiveResult result;
                do
                {
                    result = cdpSocket.ReceiveAsync(new ArraySegment<byte>(buffer), CancellationToken.None).GetAwaiter().GetResult();
                    if (result.MessageType == WebSocketMessageType.Close)
                        throw new IOException("CDP socket closed");
                    ms.Write(buffer, 0, result.Count);
                } while (!result.EndOfMessage);
                var msg = json.Deserialize<Dictionary<string, object>>(Encoding.UTF8.GetString(ms.ToArray()));
                if (msg != null && msg.ContainsKey("id") && Convert.ToInt32(msg["id"]) == id)
                    return msg;
            }
        }
    }

    object CdpEval(string expression)
    {
        var resp = SendCdp("Runtime.evaluate", new Dictionary<string, object>
        {
            { "expression", expression },
            { "returnByValue", true }
        });
        if (resp != null && resp.ContainsKey("result"))
        {
            var outer = resp["result"] as Dictionary<string, object>;
            if (outer != null && outer.ContainsKey("result"))
            {
                var inner = outer["result"] as Dictionary<string, object>;
                if (inner != null && inner.ContainsKey("value"))
                    return inner["value"];
            }
        }
        return null;
    }

    Dictionary<string, object> CdpEditAndSave(Dictionary<string, object> p)
    {
        string text = GetStr(p, "text", "");
        string mode = GetStr(p, "mode", "append_line");
        int charDelayMs = GetInt(p, "charDelayMs", 0);

        string rectExpr = "(() => { const el = document.querySelector('.native-edit-context') || document.querySelector('textarea.inputarea') || document.querySelector('.monaco-editor .view-lines'); if (!el) return null; const r = el.getBoundingClientRect(); return JSON.stringify({ x: r.left + Math.min(80, r.width / 2), y: r.top + Math.min(28, r.height / 2), cls: el.className }); })()";
        object rawRect = CdpEval(rectExpr);
        var winRect = GetWindowRectInfo(cdpHwnd);
        if (rawRect != null && winRect != null)
        {
            var info = json.Deserialize<Dictionary<string, object>>(Convert.ToString(rawRect));
            double sx = Convert.ToDouble(winRect["left"]) + Convert.ToDouble(info["x"]);
            double sy = Convert.ToDouble(winRect["top"]) + Convert.ToDouble(info["y"]);
            EmitCursor("click", sx, sy, "聚焦编辑器");
            Thread.Sleep(350);
        }

        CdpEval("(() => { const el = document.querySelector('.native-edit-context') || document.querySelector('textarea.inputarea'); if (el) el.focus(); return true; })()");
        Thread.Sleep(150);

        SetStatus("CDP 写入并保存");
        if (mode == "append_line")
        {
            SendCdpKey("keyDown", 35, "End", "End", 0, null);
            SendCdpKey("keyUp", 35, "End", "End", 0, null);
            SendCdpKey("keyDown", 13, "Enter", "Enter", 0, "\r");
            SendCdpKey("keyUp", 13, "Enter", "Enter", 0, null);
        }
        else if (mode == "replace_all")
        {
            SendCdpKey("keyDown", 17, "ControlLeft", "Control", 2, null);
            SendCdpKey("keyDown", 65, "KeyA", "a", 2, null);
            SendCdpKey("keyUp", 65, "KeyA", "a", 2, null);
            SendCdpKey("keyUp", 17, "ControlLeft", "Control", 0, null);
            SendCdpKey("keyDown", 8, "Backspace", "Backspace", 0, null);
            SendCdpKey("keyUp", 8, "Backspace", "Backspace", 0, null);
        }

        if (charDelayMs > 0)
        {
            foreach (char ch in text)
            {
                SendCdp("Input.insertText", new Dictionary<string, object> { { "text", ch.ToString() } });
                Thread.Sleep(charDelayMs);
            }
        }
        else
        {
            SendCdp("Input.insertText", new Dictionary<string, object> { { "text", text } });
        }
        EmitCursor("move", lastCursorX, lastCursorY, "输入 " + (text.Length > 12 ? text.Substring(0, 12) + "..." : text));
        Thread.Sleep(350);

        SendCdpKey("keyDown", 17, "ControlLeft", "Control", 2, null);
        SendCdpKey("keyDown", 83, "KeyS", "s", 2, null);
        SendCdpKey("keyUp", 83, "KeyS", "s", 2, null);
        SendCdpKey("keyUp", 17, "ControlLeft", "Control", 0, null);
        EmitCursor("move", lastCursorX, lastCursorY, "已保存");
        Thread.Sleep(900);

        string viewText = Convert.ToString(CdpEval("(() => { const vl = document.querySelector('.view-lines'); return vl ? vl.innerText : ''; })()") ?? "");
        SetStatus("CDP 保存完成");
        return new Dictionary<string, object>
        {
            { "ok", true },
            { "viewText", viewText },
            { "containsText", viewText.Contains(text) }
        };
    }

    void SendCdpKey(string type, int vk, string code, string key, int modifiers, string text)
    {
        var args = new Dictionary<string, object>
        {
            { "type", type },
            { "windowsVirtualKeyCode", vk },
            { "code", code },
            { "key", key },
            { "modifiers", modifiers }
        };
        if (!string.IsNullOrEmpty(text)) args["text"] = text;
        SendCdp("Input.dispatchKeyEvent", args);
    }

    static string GetStr(Dictionary<string, object> dict, string key, string fallback)
    {
        if (dict == null || !dict.ContainsKey(key) || dict[key] == null) return fallback;
        return Convert.ToString(dict[key]);
    }

    static int GetInt(Dictionary<string, object> dict, string key, int fallback)
    {
        if (dict == null || !dict.ContainsKey(key) || dict[key] == null) return fallback;
        return Convert.ToInt32(dict[key]);
    }

    static long GetLong(Dictionary<string, object> dict, string key, long fallback)
    {
        if (dict == null || !dict.ContainsKey(key) || dict[key] == null) return fallback;
        return Convert.ToInt64(dict[key]);
    }

    static double GetDouble(Dictionary<string, object> dict, string key, double fallback)
    {
        if (dict == null || !dict.ContainsKey(key) || dict[key] == null) return fallback;
        return Convert.ToDouble(dict[key]);
    }

    static bool GetBool(Dictionary<string, object> dict, string key, bool fallback)
    {
        if (dict == null || !dict.ContainsKey(key) || dict[key] == null) return fallback;
        return Convert.ToBoolean(dict[key]);
    }

    public void RunServeLoop()
    {
        string line;
        while ((line = Console.In.ReadLine()) != null)
        {
            if (string.IsNullOrWhiteSpace(line)) continue;
            object id = null;
            try
            {
                var req = json.Deserialize<Dictionary<string, object>>(line);
                if (req != null && req.ContainsKey("id")) id = req["id"];
                string cmd = GetStr(req, "cmd", "");
                var parameters = req != null && req.ContainsKey("params") ? req["params"] as Dictionary<string, object> : null;
                var res = HandleCommand(cmd, parameters);
                WriteResponse(id, true, res, null);
                if (cmd == "shutdown") break;
            }
            catch (Exception ex)
            {
                WriteResponse(id, false, null, ex.Message);
            }
        }
    }

    void WriteResponse(object id, bool ok, object result, string error)
    {
        var resp = new Dictionary<string, object> { { "id", id }, { "ok", ok } };
        if (ok) resp["result"] = result;
        else resp["error"] = error;
        Console.Out.WriteLine(json.Serialize(resp));
        Console.Out.Flush();
    }

    public void Dispose()
    {
        if (disposed) return;
        disposed = true;
        shuttingDown = true;
        if (cdpSocket != null)
        {
            try { if (cdpSocket.State == WebSocketState.Open) cdpSocket.CloseAsync(WebSocketCloseStatus.NormalClosure, "shutdown", CancellationToken.None).Wait(1000); } catch { }
            try { cdpSocket.Dispose(); } catch { }
            cdpSocket = null;
        }
        if (driverIn != null)
        {
            try { driverIn.Close(); } catch { }
            driverIn = null;
        }
        if (driverProc != null && !driverProc.HasExited)
        {
            if (!driverProc.WaitForExit(2000)) { try { driverProc.Kill(); } catch { } }
        }
        if (previewProc != null && !previewProc.HasExited)
        {
            try { File.WriteAllText(stopFile, "done", new UTF8Encoding(false)); } catch { }
            if (!previewProc.WaitForExit(3000)) { try { previewProc.Kill(); } catch { } }
        }
        desktopQueue.CompleteAdding();
        if (desktopThread != null && desktopThread.IsAlive) desktopThread.Join(1500);
        if (monitorThread != null && monitorThread.IsAlive) monitorThread.Join(1000);
        if (jobHandle != IntPtr.Zero) { CloseHandle(jobHandle); jobHandle = IntPtr.Zero; }
        if (desktopHandle != IntPtr.Zero) { CloseDesktop(desktopHandle); desktopHandle = IntPtr.Zero; }
        if (ownsRunDir && Directory.Exists(runDir))
        {
            try { Directory.Delete(runDir, true); } catch { }
        }
    }

    class DesktopJob
    {
        public Func<object> Work;
        public object Result;
        public Exception Error;
        public readonly ManualResetEventSlim Done = new ManualResetEventSlim(false);
    }

    [STAThread]
    static int Main(string[] args)
    {
        Console.InputEncoding = new UTF8Encoding(false);
        Console.OutputEncoding = new UTF8Encoding(false);
        bool withPreview = false;
        int previewWidth = 640;
        int previewHeight = 410;
        string runDir = null;
        string cuaPath = null;
        string selfCaptureDir = null;

        for (int idx = 0; idx < args.Length; idx++)
        {
            if (args[idx] == "serve") continue;
            if (args[idx] == "--preview") withPreview = true;
            else if (args[idx] == "--preview-width" && idx + 1 < args.Length) int.TryParse(args[++idx], out previewWidth);
            else if (args[idx] == "--preview-height" && idx + 1 < args.Length) int.TryParse(args[++idx], out previewHeight);
            else if (args[idx] == "--run-dir" && idx + 1 < args.Length) runDir = args[++idx];
            else if (args[idx] == "--cua-path" && idx + 1 < args.Length) cuaPath = args[++idx];
            else if (args[idx] == "--self-capture" && idx + 1 < args.Length) selfCaptureDir = args[++idx];
        }

        try
        {
            using (var host = new IsoDesktopHost(withPreview, previewWidth, previewHeight, runDir, cuaPath, selfCaptureDir))
            {
                host.Start();
                host.RunServeLoop();
            }
            return 0;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine(ex.GetType().FullName + ": " + ex.Message);
            Console.Error.WriteLine(ex.StackTrace);
            return 1;
        }
    }
}
