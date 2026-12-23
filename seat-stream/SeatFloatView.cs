using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;
using CuSeat;

namespace SeatFloatView
{
    internal sealed class Config
    {
        public string AnodeExe = Path.GetFullPath(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "..", "work", "anode-portable", "app", "anode.exe"));
        public string Channel = "main";
        public string StreamStateFile = "";
        public string StateFile = "";
        public string StopFile = "";
        public string LogFile = "";
        public string UserDataDir = "";
        public string CaptureTriggerFile = "";
        public string CaptureOutputFile = "";
        public int Width = 480;
        public int Height = 296;
        public int Margin = 18;
        public string Corner = "bottom-right";
        public int PollMs = 500;
        public int HideDelayMs = 4000;
        public int MaxSeconds = 0;
        public bool Pin = false;
        public bool NoAuto = false;
        public bool NoTray = false;
        public bool ShowPanel = false;
        public bool CredentialDialog = false;
        public bool CredentialEnsure = false;
    }

    internal static class JsonHelper
    {
        public static string Quote(string s)
        {
            if (s == null) return "\"\"";
            var sb = new StringBuilder(s.Length + 2);
            sb.Append('"');
            for (int i = 0; i < s.Length; i++)
            {
                char c = s[i];
                switch (c)
                {
                    case '"': sb.Append("\\\""); break;
                    case '\\': sb.Append("\\\\"); break;
                    case '\b': sb.Append("\\b"); break;
                    case '\f': sb.Append("\\f"); break;
                    case '\n': sb.Append("\\n"); break;
                    case '\r': sb.Append("\\r"); break;
                    case '\t': sb.Append("\\t"); break;
                    default:
                        if (c < 0x20) sb.Append("\\u").Append(((int)c).ToString("x4"));
                        else sb.Append(c);
                        break;
                }
            }
            sb.Append('"');
            return sb.ToString();
        }

        public static string ExtractString(string json, string key)
        {
            if (string.IsNullOrEmpty(json)) return null;
            string pat = "\"" + key + "\"";
            int idx = json.IndexOf(pat, StringComparison.Ordinal);
            if (idx < 0) return null;
            idx = json.IndexOf(':', idx + pat.Length);
            if (idx < 0) return null;
            idx++;
            while (idx < json.Length && char.IsWhiteSpace(json[idx])) idx++;
            if (idx >= json.Length) return null;
            if (json[idx] == 'n') return null; // null
            if (json[idx] != '"') return null;
            idx++;
            var sb = new StringBuilder();
            while (idx < json.Length)
            {
                char c = json[idx++];
                if (c == '\\' && idx < json.Length)
                {
                    char e = json[idx++];
                    switch (e)
                    {
                        case '"': sb.Append('"'); break;
                        case '\\': sb.Append('\\'); break;
                        case '/': sb.Append('/'); break;
                        case 'b': sb.Append('\b'); break;
                        case 'f': sb.Append('\f'); break;
                        case 'n': sb.Append('\n'); break;
                        case 'r': sb.Append('\r'); break;
                        case 't': sb.Append('\t'); break;
                        case 'u':
                            if (idx + 4 <= json.Length)
                            {
                                int code;
                                if (int.TryParse(json.Substring(idx, 4), System.Globalization.NumberStyles.HexNumber, null, out code))
                                {
                                    sb.Append((char)code);
                                    idx += 4;
                                }
                            }
                            break;
                        default: sb.Append(e); break;
                    }
                }
                else if (c == '"')
                {
                    return sb.ToString();
                }
                else
                {
                    sb.Append(c);
                }
            }
            return null;
        }

        public static string ExtractObject(string json, string key)
        {
            if (string.IsNullOrEmpty(json)) return null;
            string pat = "\"" + key + "\"";
            int idx = json.IndexOf(pat, StringComparison.Ordinal);
            if (idx < 0) return null;
            idx = json.IndexOf(':', idx + pat.Length);
            if (idx < 0) return null;
            idx++;
            while (idx < json.Length && char.IsWhiteSpace(json[idx])) idx++;
            if (idx >= json.Length || json[idx] != '{') return null;
            int depth = 0;
            bool inStr = false;
            int start = idx;
            for (; idx < json.Length; idx++)
            {
                char c = json[idx];
                if (inStr)
                {
                    if (c == '\\') idx++;
                    else if (c == '"') inStr = false;
                }
                else
                {
                    if (c == '"') inStr = true;
                    else if (c == '{') depth++;
                    else if (c == '}')
                    {
                        depth--;
                        if (depth == 0) return json.Substring(start, idx - start + 1);
                    }
                }
            }
            return null;
        }

        public static int ExtractInt(string json, string key, int fallback)
        {
            if (string.IsNullOrEmpty(json)) return fallback;
            string pat = "\"" + key + "\"";
            int idx = json.IndexOf(pat, StringComparison.Ordinal);
            if (idx < 0) return fallback;
            idx = json.IndexOf(':', idx + pat.Length);
            if (idx < 0) return fallback;
            idx++;
            while (idx < json.Length && char.IsWhiteSpace(json[idx])) idx++;
            int end = idx;
            while (end < json.Length && (char.IsDigit(json[end]) || json[end] == '-')) end++;
            int v;
            if (end > idx && int.TryParse(json.Substring(idx, end - idx), out v)) return v;
            return fallback;
        }

        public static bool ExtractBool(string json, string key, bool fallback)
        {
            if (string.IsNullOrEmpty(json)) return fallback;
            string pat = "\"" + key + "\"";
            int idx = json.IndexOf(pat, StringComparison.Ordinal);
            if (idx < 0) return fallback;
            idx = json.IndexOf(':', idx + pat.Length);
            if (idx < 0) return fallback;
            idx++;
            while (idx < json.Length && char.IsWhiteSpace(json[idx])) idx++;
            if (idx + 4 <= json.Length && string.Compare(json, idx, "true", 0, 4, StringComparison.OrdinalIgnoreCase) == 0) return true;
            if (idx + 5 <= json.Length && string.Compare(json, idx, "false", 0, 5, StringComparison.OrdinalIgnoreCase) == 0) return false;
            return fallback;
        }

        public static string ExtractTextValue(string json, string key)
        {
            string value = ExtractString(json, key);
            if (!string.IsNullOrEmpty(value)) return value;
            string obj = ExtractObject(json, key);
            if (string.IsNullOrEmpty(obj)) return "";
            string message = ExtractString(obj, "message") ?? "";
            string code = ExtractString(obj, "code") ?? "";
            if (!string.IsNullOrEmpty(message) && !string.IsNullOrEmpty(code)) return message + "（" + code + "）";
            if (!string.IsNullOrEmpty(message)) return message;
            return code;
        }
    }

    internal sealed class SimpleLog
    {
        private readonly string _path;
        private readonly object _sync = new object();
        private static readonly Encoding Utf8NoBom = new UTF8Encoding(false);

        public SimpleLog(string path)
        {
            _path = path;
        }

        public void Info(string msg)
        {
            if (string.IsNullOrEmpty(_path)) return;
            string line = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss.fff") + " " + msg + Environment.NewLine;
            lock (_sync)
            {
                try
                {
                    string dir = Path.GetDirectoryName(_path);
                    if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir)) Directory.CreateDirectory(dir);
                    File.AppendAllText(_path, line, Utf8NoBom);
                }
                catch { }
            }
        }
    }

    internal sealed class PollSnapshot
    {
        public string AnodeState = "unknown";
        public int SessionId = 0;
        public bool LeaseActive = false;
        public string OwnerAgentId = "";
        public string OwnerName = "";
        public string StreamUrl = "";
        public string StreamFullUrl = "";
        public int StreamPort = 0;
        public int StreamPid = 0;
        public int StreamSessionId = 0;
        public bool StreamAlive = false;
        public string CredentialState = "";
        public string CredentialUser = "";
        public bool CredentialRejected = false;
        public string LastError = "";
        public bool CredentialRetryActive = false;
        public int CredentialRetryAttempts = 0;
        public string CredentialRetryOutcome = "";
    }

    internal sealed class FloatForm : Form
    {
        private const int HeaderHeight = 26;
        private const int WS_EX_NOACTIVATE = 0x08000000;
        private const int WS_EX_TOPMOST = 0x00000008;
        private const int WS_EX_TOOLWINDOW = 0x00000080;
        private const int WM_MOUSEACTIVATE = 0x0021;
        private const int MA_NOACTIVATE = 3;
        private const int SW_HIDE = 0;
        private const int SW_SHOWNOACTIVATE = 4;
        private const uint SWP_NOSIZE = 0x0001;
        private const uint SWP_NOMOVE = 0x0002;
        private const uint SWP_NOZORDER = 0x0004;
        private const uint SWP_NOACTIVATE = 0x0010;
        private const uint SWP_SHOWWINDOW = 0x0040;
        private const uint SWP_NOOWNERZORDER = 0x0200;
        private const uint PW_RENDERFULLCONTENT = 0x00000002;
        private static readonly IntPtr HWND_TOPMOST = new IntPtr(-1);
        private static readonly Encoding Utf8NoBom = new UTF8Encoding(false);

        [DllImport("user32.dll", SetLastError = true)]
        private static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);

        [DllImport("user32.dll")]
        private static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

        [DllImport("user32.dll")]
        private static extern bool PrintWindow(IntPtr hwnd, IntPtr hdcBlt, uint nFlags);

        [DllImport("user32.dll")]
        private static extern bool IsWindowVisible(IntPtr hwnd);

        [DllImport("user32.dll")]
        private static extern IntPtr GetForegroundWindow();

        private readonly Config _cfg;
        private readonly SimpleLog _log;
        private readonly Panel _header;
        private readonly WebView2 _webView;
        private readonly Font _titleFont = new Font("Microsoft YaHei UI", 8.5f, FontStyle.Regular);
        private readonly Font _btnFont = new Font("Microsoft YaHei UI", 7.8f, FontStyle.Regular);
        private readonly System.Windows.Forms.Timer _uiTimer;
        private readonly Stopwatch _uptime = Stopwatch.StartNew();
        private readonly Stopwatch _idleClock = new Stopwatch();
        private Thread _pollThread;
        private volatile bool _stopping = false;
        private volatile bool _webViewReady = false;
        private volatile bool _pinned;
        private volatile bool _userHiddenForCurrentLease = false;
        private string _lastLeaseKey = "";
        private string _activeUrl = "";
        private string _lastError = "";
        private bool _popupShown = false;
        private int _showCount = 0;
        private int _hideCount = 0;
        private bool _dragging = false;
        private Point _dragStartScreen;
        private Point _dragStartForm;
        private Rectangle _pinRect = Rectangle.Empty;
        private Rectangle _hideRect = Rectangle.Empty;
        private PollSnapshot _latest = new PollSnapshot();
        private bool _positionInitialized = false;
        private bool _placeholderShown = false;
        private bool _capturing = false;
        private long _lastStateWriteMs = -10000;
        private readonly TrayController _tray;
        private volatile bool _startDesktopBusy = false;
        private volatile bool _stopDesktopBusy = false;
        private volatile bool _openBrowserBusy = false;
        private volatile bool _cancelDesktopStart = false;
        private volatile string _lastActionError = "";
        private DesktopCredentialStatus _credentialStatus = new DesktopCredentialStatus();
        private readonly string _processStartedAt;
        private int _lastCredentialCheckTick = 0;
        private bool _credentialDialogOpen = false;
        private EventWaitHandle _credentialDialogEvent;
        private Thread _credentialDialogThread;
        private int _credentialDialogPending = 0;

        public PollSnapshot CurrentSnapshot { get { return _latest; } }
        public DesktopCredentialStatus CredentialStatus { get { return _credentialStatus; } }
        public bool IsPopupVisible { get { return _popupShown; } }
        public bool IsPinned { get { return _pinned; } }
        public bool HasLiveStream { get { return _latest.StreamAlive && !string.IsNullOrEmpty(_latest.StreamFullUrl); } }
        public bool IsBusy { get { return _startDesktopBusy || _stopDesktopBusy || _openBrowserBusy; } }
        public bool IsStartingDesktop { get { return _startDesktopBusy; } }
        public bool IsStoppingDesktop { get { return _stopDesktopBusy; } }
        public bool IsOpeningBrowser { get { return _openBrowserBusy; } }
        public string BusyText
        {
            get
            {
                if (_stopDesktopBusy) return "关闭中…";
                if (_startDesktopBusy) return "启动中…";
                if (_openBrowserBusy) return "开流中…";
                return "";
            }
        }
        public string LastActionError { get { return _lastActionError; } }
        public string CurrentErrorText
        {
            get
            {
                if (!string.IsNullOrEmpty(_latest.LastError)
                    && (_latest.CredentialRejected
                        || _latest.CredentialRetryActive
                        || IsFailedRetryOutcome(_latest.CredentialRetryOutcome)))
                    return "上次失败：" + _latest.LastError;
                if (!string.IsNullOrEmpty(_lastActionError)) return _lastActionError;
                return "";
            }
        }

        public static bool IsFailedRetryOutcome(string outcome)
        {
            string value = (outcome ?? "").ToLowerInvariant();
            return value.Length > 0 && value != "ready" && value != "cancelled";
        }

        public static bool IsDesktopActiveOrStarting(PollSnapshot snap)
        {
            if (snap == null) return false;
            string state = (snap.AnodeState ?? "").ToLowerInvariant();
            return state == "ready"
                || snap.CredentialRetryActive
                || state == "starting"
                || state == "connecting"
                || state == "signing-in"
                || state == "starting-agent";
        }

        protected override bool ShowWithoutActivation
        {
            get { return true; }
        }

        protected override CreateParams CreateParams
        {
            get
            {
                CreateParams cp = base.CreateParams;
                cp.ExStyle |= WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW;
                return cp;
            }
        }

        protected override void WndProc(ref Message m)
        {
            if (m.Msg == WM_MOUSEACTIVATE)
            {
                m.Result = (IntPtr)MA_NOACTIVATE;
                return;
            }
            base.WndProc(ref m);
        }

        public FloatForm(Config cfg, SimpleLog log)
        {
            _cfg = cfg;
            _log = log;
            _pinned = cfg.Pin;
            _processStartedAt = Process.GetCurrentProcess().StartTime.ToString("o");

            FormBorderStyle = FormBorderStyle.None;
            ShowInTaskbar = false;
            TopMost = true;
            StartPosition = FormStartPosition.Manual;
            BackColor = Color.FromArgb(16, 19, 25);
            Size = new Size(Math.Max(280, cfg.Width), Math.Max(180, cfg.Height));
            DoubleBuffered = true;
            Text = "SeatFloatView";

            _header = new Panel();
            _header.Dock = DockStyle.Top;
            _header.Height = HeaderHeight;
            _header.BackColor = Color.FromArgb(23, 28, 37);
            _header.Paint += OnHeaderPaint;
            _header.MouseDown += OnHeaderMouseDown;
            _header.MouseMove += OnHeaderMouseMove;
            _header.MouseUp += OnHeaderMouseUp;
            _header.DoubleClick += delegate { TogglePin(); };
            typeof(Panel).InvokeMember("DoubleBuffered",
                BindingFlags.SetProperty | BindingFlags.Instance | BindingFlags.NonPublic,
                null, _header, new object[] { true });

            _webView = new WebView2();
            _webView.Dock = DockStyle.Fill;
            _webView.DefaultBackgroundColor = Color.FromArgb(11, 14, 19);
            _webView.Enabled = false; // Prevent WebView2 Chromium child window from grabbing focus on clicks.

            Controls.Add(_webView);
            Controls.Add(_header);

            PositionToCorner();
            IntPtr h = Handle;

            _uiTimer = new System.Windows.Forms.Timer();
            _uiTimer.Interval = 200;
            _uiTimer.Tick += OnUiTick;
            _uiTimer.Start();

            InitWebViewAsync();
            StartPollThread();
            RefreshCredentialStatus();
            StartCredentialDialogListener();
            if (!cfg.NoTray)
            {
                _tray = new TrayController(this);
                if (cfg.ShowPanel) _tray.ShowPanel();
            }
            if (cfg.CredentialDialog) Interlocked.Exchange(ref _credentialDialogPending, 1);
            WriteStateFile(true);
            _log.Info("FloatForm initialized hwnd=0x" + h.ToString("X") + " pin=" + _pinned + " corner=" + _cfg.Corner + " size=" + Width + "x" + Height);
        }

        private void PositionToCorner()
        {
            Rectangle wa = Screen.PrimaryScreen.WorkingArea;
            int x = wa.Right - Width - _cfg.Margin;
            int y = wa.Bottom - Height - _cfg.Margin;
            string c = (_cfg.Corner ?? "bottom-right").ToLowerInvariant();
            if (c == "bottom-left") { x = wa.Left + _cfg.Margin; y = wa.Bottom - Height - _cfg.Margin; }
            else if (c == "top-right") { x = wa.Right - Width - _cfg.Margin; y = wa.Top + _cfg.Margin; }
            else if (c == "top-left") { x = wa.Left + _cfg.Margin; y = wa.Top + _cfg.Margin; }
            Location = new Point(x, y);
            _positionInitialized = true;
        }

        private void InitWebViewAsync()
        {
            try
            {
                string udf = _cfg.UserDataDir;
                if (string.IsNullOrEmpty(udf))
                {
                    udf = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Anode", "seat-floatview-webview2");
                }
                if (!Directory.Exists(udf)) Directory.CreateDirectory(udf);
                var envOpts = new CoreWebView2EnvironmentOptions("--disable-features=msSmartScreenProtection --autoplay-policy=no-user-gesture-required");
                Task<CoreWebView2Environment> envTask = CoreWebView2Environment.CreateAsync(null, udf, envOpts);
                envTask.ContinueWith(delegate (Task<CoreWebView2Environment> t)
                {
                    if (t.IsFaulted || t.IsCanceled)
                    {
                        string err = t.Exception != null ? t.Exception.GetBaseException().Message : "canceled";
                        _lastError = "WebView2Env: " + err;
                        _log.Info(_lastError);
                        return;
                    }
                    CoreWebView2Environment env = t.Result;
                    BeginInvoke((Action)delegate
                    {
                        if (_stopping || IsDisposed) return;
                        EnsureController(env);
                    });
                });
            }
            catch (Exception ex)
            {
                _lastError = "InitWebViewAsync: " + ex.Message;
                _log.Info(_lastError);
            }
        }

        private void EnsureController(CoreWebView2Environment env)
        {
            try
            {
                IntPtr fgBefore = GetForegroundWindow();
                Task initTask = _webView.EnsureCoreWebView2Async(env);
                initTask.ContinueWith(delegate (Task t)
                {
                    if (t.IsFaulted || t.IsCanceled)
                    {
                        string err = t.Exception != null ? t.Exception.GetBaseException().Message : "canceled";
                        _lastError = "EnsureCoreWebView2: " + err;
                        _log.Info(_lastError);
                        return;
                    }
                    BeginInvoke((Action)delegate
                    {
                        if (_stopping || IsDisposed || _webView.CoreWebView2 == null) return;
                        try
                        {
                            CoreWebView2Settings s = _webView.CoreWebView2.Settings;
                            s.AreDevToolsEnabled = false;
                            s.AreDefaultContextMenusEnabled = false;
                            s.IsStatusBarEnabled = false;
                            s.AreHostObjectsAllowed = false;
                            s.IsZoomControlEnabled = false;
                            s.IsPinchZoomEnabled = false;
                            _webView.AllowExternalDrop = false;
                            _webViewReady = true;
                            IntPtr fgAfter = GetForegroundWindow();
                            _log.Info("WebView2 ready fgUnchanged=" + (fgBefore == fgAfter) + " ver=" + env.BrowserVersionString);
                            SyncNavigation(_latest);
                            WriteStateFile(true);
                        }
                        catch (Exception ex)
                        {
                            _lastError = "ConfigureWebView2: " + ex.Message;
                            _log.Info(_lastError);
                        }
                    });
                });
            }
            catch (Exception ex)
            {
                _lastError = "EnsureController: " + ex.Message;
                _log.Info(_lastError);
            }
        }

        private void StartPollThread()
        {
            _pollThread = new Thread(PollLoop);
            _pollThread.IsBackground = true;
            _pollThread.Name = "SeatFloatViewPoll";
            _pollThread.Start();
        }

        private void PollLoop()
        {
            while (!_stopping)
            {
                PollSnapshot snap = ReadSnapshot();
                _latest = snap;
                int sleepMs = Math.Max(200, _cfg.PollMs);
                int waited = 0;
                while (!_stopping && waited < sleepMs)
                {
                    Thread.Sleep(50);
                    waited += 50;
                }
            }
        }

        private PollSnapshot ReadSnapshot()
        {
            var snap = new PollSnapshot();
            if (TryReadDaemonSnapshot(snap))
            {
                return snap;
            }
            // 1. Read SeatStream state file (no lease needed)
            if (!string.IsNullOrEmpty(_cfg.StreamStateFile) && File.Exists(_cfg.StreamStateFile))
            {
                try
                {
                    string json = File.ReadAllText(_cfg.StreamStateFile, Encoding.UTF8);
                    snap.StreamPid = JsonHelper.ExtractInt(json, "pid", 0);
                    snap.StreamSessionId = JsonHelper.ExtractInt(json, "sessionId", 0);
                    snap.StreamPort = JsonHelper.ExtractInt(json, "port", 0);
                    string bare = JsonHelper.ExtractString(json, "bareUrl");
                    string compact = JsonHelper.ExtractString(json, "compactUrl");
                    string full = JsonHelper.ExtractString(json, "url");
                    snap.StreamUrl = !string.IsNullOrEmpty(bare) ? bare : (!string.IsNullOrEmpty(compact) ? compact : (full ?? ""));
                    snap.StreamFullUrl = !string.IsNullOrEmpty(full) ? full : (!string.IsNullOrEmpty(compact) ? compact : (bare ?? ""));
                    if (snap.StreamPid > 0 && !string.IsNullOrEmpty(snap.StreamFullUrl))
                    {
                        try
                        {
                            using (var sp = Process.GetProcessById(snap.StreamPid))
                            {
                                snap.StreamAlive = !sp.HasExited;
                            }
                        }
                        catch
                        {
                            snap.StreamAlive = false;
                        }
                    }
                }
                catch { }
            }

            // 2. Query Anode status --json (no lease needed)
            if (!string.IsNullOrEmpty(_cfg.AnodeExe) && File.Exists(_cfg.AnodeExe))
            {
                try
                {
                    var psi = new ProcessStartInfo();
                    psi.FileName = _cfg.AnodeExe;
                    psi.Arguments = "--channel " + _cfg.Channel + " status --json";
                    psi.UseShellExecute = false;
                    psi.CreateNoWindow = true;
                    psi.RedirectStandardOutput = true;
                    psi.RedirectStandardError = true;
                    psi.StandardOutputEncoding = Encoding.UTF8;
                    using (var p = Process.Start(psi))
                    {
                        if (p != null && p.WaitForExit(5000))
                        {
                            string outJson = p.StandardOutput.ReadToEnd();
                            if (!string.IsNullOrEmpty(outJson))
                            {
                                snap.AnodeState = JsonHelper.ExtractString(outJson, "state") ?? "unknown";
                                snap.SessionId = JsonHelper.ExtractInt(outJson, "session", 0);
                                snap.CredentialState = JsonHelper.ExtractString(outJson, "credentialState") ?? "";
                                snap.CredentialUser = JsonHelper.ExtractString(outJson, "credentialUser") ?? "";
                                snap.CredentialRejected = JsonHelper.ExtractBool(outJson, "credentialRejected", false);
                                snap.LastError = JsonHelper.ExtractTextValue(outJson, "lastError");
                                string leaseObj = JsonHelper.ExtractObject(outJson, "lease");
                                if (!string.IsNullOrEmpty(leaseObj))
                                {
                                    string ownerId = JsonHelper.ExtractString(leaseObj, "ownerAgentId");
                                    string ownerName = JsonHelper.ExtractString(leaseObj, "ownerName");
                                    if (!string.IsNullOrEmpty(ownerId))
                                    {
                                        snap.LeaseActive = true;
                                        snap.OwnerAgentId = ownerId;
                                        snap.OwnerName = !string.IsNullOrEmpty(ownerName) ? ownerName : ownerId;
                                    }
                                }
                            }
                        }
                        else if (p != null)
                        {
                            try { p.Kill(); } catch { }
                        }
                    }
                }
                catch (Exception ex)
                {
                    _lastError = "AnodePoll: " + ex.Message;
                }
            }
            return snap;
        }

        private string SafeChannelName()
        {
            return ChannelName.SafeChannel(_cfg.Channel);
        }

        private string DaemonFile(string prefix, string ext)
        {
            string safe = SafeChannelName();
            string suffix = safe == "main" ? "" : "-" + safe;
            return Path.Combine(GetStateDir(), prefix + suffix + ext);
        }

        private bool TryReadDaemonSnapshot(PollSnapshot snap)
        {
            string path = DaemonFile("cu-seat-status", ".json");
            if (!File.Exists(path)) return false;
            try
            {
                string json = File.ReadAllText(path, Encoding.UTF8);
                string daemonObj = JsonHelper.ExtractObject(json, "daemon");
                if (string.IsNullOrEmpty(daemonObj)) return false;
                int daemonPid = JsonHelper.ExtractInt(daemonObj, "pid", 0);
                bool daemonAlive = false;
                if (daemonPid > 0)
                {
                    try
                    {
                        using (var dp = Process.GetProcessById(daemonPid))
                        {
                            daemonAlive = !dp.HasExited;
                        }
                    }
                    catch
                    {
                        daemonAlive = false;
                    }
                }
                if (!daemonAlive) return false;

                string anodeObj = JsonHelper.ExtractObject(json, "anode");
                if (!string.IsNullOrEmpty(anodeObj))
                {
                    string anodeState = JsonHelper.ExtractString(anodeObj, "state");
                    snap.AnodeState = !string.IsNullOrEmpty(anodeState) ? anodeState : "unknown";
                    snap.SessionId = JsonHelper.ExtractInt(anodeObj, "session", 0);
                    ApplyCredentialFields(anodeObj, snap, true);
                    string leaseObj = JsonHelper.ExtractObject(anodeObj, "lease");
                    if (!string.IsNullOrEmpty(leaseObj))
                    {
                        string ownerId = JsonHelper.ExtractString(leaseObj, "ownerAgentId");
                        string ownerName = JsonHelper.ExtractString(leaseObj, "ownerName");
                        if (!string.IsNullOrEmpty(ownerId))
                        {
                            snap.LeaseActive = true;
                            snap.OwnerAgentId = ownerId;
                            snap.OwnerName = !string.IsNullOrEmpty(ownerName) ? ownerName : ownerId;
                        }
                    }
                }
                bool anodeHasCredentialFields = !string.IsNullOrEmpty(anodeObj)
                    && HasJsonKey(anodeObj, "credentialState");
                string retryObj = JsonHelper.ExtractObject(json, "credentialRetry");
                if (!string.IsNullOrEmpty(retryObj))
                {
                    snap.CredentialRetryActive = JsonHelper.ExtractBool(retryObj, "active", false);
                    snap.CredentialRetryAttempts = JsonHelper.ExtractInt(retryObj, "attempts", 0);
                    snap.CredentialRetryOutcome = JsonHelper.ExtractString(retryObj, "outcome") ?? "";
                    if (!anodeHasCredentialFields || snap.CredentialRetryActive)
                    {
                        ApplyCredentialFallbackFields(retryObj, snap, true, false);
                    }
                }
                string credentialObj = JsonHelper.ExtractObject(json, "credential");
                if (!string.IsNullOrEmpty(credentialObj)
                    && (!anodeHasCredentialFields || snap.CredentialRetryActive))
                {
                    ApplyCredentialFallbackFields(credentialObj, snap, false, true);
                }
                if (HasJsonKey(json, "credentialState"))
                {
                    ApplyCredentialFields(json, snap, string.IsNullOrEmpty(retryObj));
                }
                string streamObj = JsonHelper.ExtractObject(json, "seatStream");
                if (!string.IsNullOrEmpty(streamObj))
                {
                    snap.StreamPid = JsonHelper.ExtractInt(streamObj, "pid", 0);
                    snap.StreamSessionId = JsonHelper.ExtractInt(streamObj, "sessionId", 0);
                    snap.StreamPort = JsonHelper.ExtractInt(streamObj, "port", 0);
                    string bare = JsonHelper.ExtractString(streamObj, "bareUrl");
                    string compact = JsonHelper.ExtractString(streamObj, "compactUrl");
                    string full = JsonHelper.ExtractString(streamObj, "url");
                    snap.StreamUrl = !string.IsNullOrEmpty(bare) ? bare : (!string.IsNullOrEmpty(compact) ? compact : (full ?? ""));
                    snap.StreamFullUrl = !string.IsNullOrEmpty(full) ? full : (!string.IsNullOrEmpty(compact) ? compact : (bare ?? ""));
                    if (snap.StreamPid > 0 && !string.IsNullOrEmpty(snap.StreamFullUrl))
                    {
                        try
                        {
                            using (var sp = Process.GetProcessById(snap.StreamPid))
                            {
                                snap.StreamAlive = !sp.HasExited;
                            }
                        }
                        catch
                        {
                            snap.StreamAlive = false;
                        }
                    }
                }
                return true;
            }
            catch
            {
                return false;
            }
        }

        private static void ApplyCredentialFallbackFields(
            string json,
            PollSnapshot snap,
            bool includeLastError,
            bool aliasKeys)
        {
            if (string.IsNullOrEmpty(json) || snap == null) return;
            string stateKey = aliasKeys ? "state" : "credentialState";
            string userKey = aliasKeys ? "user" : "credentialUser";
            string rejectedKey = aliasKeys ? "rejected" : "credentialRejected";
            string state = JsonHelper.ExtractString(json, stateKey);
            string user = JsonHelper.ExtractString(json, userKey);
            if (!string.IsNullOrEmpty(state)) snap.CredentialState = state;
            if (!string.IsNullOrEmpty(user)) snap.CredentialUser = user;
            if (HasJsonKey(json, rejectedKey) && JsonHelper.ExtractBool(json, rejectedKey, false))
            {
                snap.CredentialRejected = true;
            }
            if (includeLastError && HasJsonKey(json, "lastError"))
            {
                string lastError = JsonHelper.ExtractTextValue(json, "lastError");
                if (!string.IsNullOrEmpty(lastError)) snap.LastError = lastError;
            }
        }

        private static void ApplyCredentialFields(string json, PollSnapshot snap, bool includeLastError)
        {
            if (string.IsNullOrEmpty(json) || snap == null) return;
            if (HasJsonKey(json, "credentialState"))
            {
                snap.CredentialState = JsonHelper.ExtractString(json, "credentialState") ?? "";
            }
            if (HasJsonKey(json, "credentialUser"))
            {
                snap.CredentialUser = JsonHelper.ExtractString(json, "credentialUser") ?? "";
            }
            if (HasJsonKey(json, "credentialRejected"))
            {
                snap.CredentialRejected = JsonHelper.ExtractBool(json, "credentialRejected", false);
            }
            if (includeLastError && HasJsonKey(json, "lastError"))
            {
                snap.LastError = JsonHelper.ExtractTextValue(json, "lastError");
            }
        }

        private static bool HasJsonKey(string json, string key)
        {
            return !string.IsNullOrEmpty(json)
                && json.IndexOf("\"" + key + "\"", StringComparison.Ordinal) >= 0;
        }

        private void OnUiTick(object sender, EventArgs e)
        {
            if (_stopping) return;

            if (!string.IsNullOrEmpty(_cfg.StopFile) && File.Exists(_cfg.StopFile))
            {
                _log.Info("Stop file detected, exiting");
                Shutdown();
                return;
            }

            if (_cfg.MaxSeconds > 0 && _uptime.Elapsed.TotalSeconds >= _cfg.MaxSeconds)
            {
                _log.Info("MaxSeconds reached, exiting");
                Shutdown();
                return;
            }

            unchecked
            {
                if (Environment.TickCount - _lastCredentialCheckTick >= 2000)
                {
                    RefreshCredentialStatus();
                }
            }
            if (Interlocked.Exchange(ref _credentialDialogPending, 0) == 1)
            {
                OpenCredentialDialog();
                if (_stopping) return;
            }

            PollSnapshot snap = _latest;
            SyncNavigation(snap);

            string leaseKey = snap.LeaseActive ? (snap.OwnerAgentId + "|" + snap.OwnerName) : "";
            if (!snap.LeaseActive)
            {
                _userHiddenForCurrentLease = false;
            }
            else if (leaseKey != _lastLeaseKey)
            {
                _userHiddenForCurrentLease = false;
            }
            _lastLeaseKey = leaseKey;

            bool wantVisible = _pinned;
            if (!_cfg.NoAuto)
            {
                if (snap.LeaseActive && !_userHiddenForCurrentLease)
                {
                    _idleClock.Reset();
                    wantVisible = true;
                }
                else if (_popupShown && !_pinned)
                {
                    if (!_idleClock.IsRunning) _idleClock.Start();
                    if (_idleClock.ElapsedMilliseconds >= Math.Max(0, _cfg.HideDelayMs))
                    {
                        wantVisible = false;
                    }
                    else
                    {
                        wantVisible = true;
                    }
                }
            }

            if (wantVisible && !_popupShown) ShowNoActivate();
            else if (!wantVisible && _popupShown) HidePopup();

            if (_popupShown) _header.Invalidate();
            if (_tray != null) _tray.Refresh();

            if (!_capturing && !string.IsNullOrEmpty(_cfg.CaptureTriggerFile) && File.Exists(_cfg.CaptureTriggerFile))
            {
                try { File.Delete(_cfg.CaptureTriggerFile); } catch { }
                CaptureCompositeSnapshot();
            }

            if (_uptime.ElapsedMilliseconds - _lastStateWriteMs >= 1000)
            {
                WriteStateFile(false);
            }
        }

        private void SyncNavigation(PollSnapshot snap)
        {
            if (!_webViewReady || _webView.CoreWebView2 == null) return;
            string target = snap.StreamUrl ?? "";
            if (!string.IsNullOrEmpty(target))
            {
                if (target != _activeUrl)
                {
                    _activeUrl = target;
                    _placeholderShown = false;
                    try
                    {
                        IntPtr fgBefore = GetForegroundWindow();
                        _webView.CoreWebView2.Navigate(target);
                        IntPtr fgAfter = GetForegroundWindow();
                        _log.Info("Navigate stream fgUnchanged=" + (fgBefore == fgAfter));
                    }
                    catch (Exception ex)
                    {
                        _lastError = "Navigate: " + ex.Message;
                        _log.Info(_lastError);
                    }
                }
            }
            else if (!_placeholderShown)
            {
                _activeUrl = "";
                _placeholderShown = true;
                try
                {
                    string html = "<!doctype html><html><head><meta charset='utf-8'><style>" +
                                  "html,body{margin:0;width:100%;height:100%;display:flex;align-items:center;justify-content:center;" +
                                  "background:#0b0e13;color:#9aa5b5;font:13px/1.4 'Microsoft YaHei UI',sans-serif;}" +
                                  "</style></head><body>等待画面流连接</body></html>";
                    _webView.CoreWebView2.NavigateToString(html);
                }
                catch { }
            }
        }

        private void ShowNoActivate()
        {
            if (!_positionInitialized) PositionToCorner();
            IntPtr fgBefore = GetForegroundWindow();
            // Use WinForms Show() so child controls (_header) and WebView2 receive OnVisibleChanged and show their HWNDs.
            // ShowWithoutActivation + WS_EX_NOACTIVATE keep focus on the user's active window.
            Show();
            _header.Visible = true;
            _webView.Visible = true;
            PerformLayout();
            SetWindowPos(Handle, HWND_TOPMOST, Left, Top, Width, Height, SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE | SWP_NOOWNERZORDER);
            _header.Invalidate();
            _header.Update();
            _webView.Invalidate();
            _popupShown = true;
            _showCount++;
            IntPtr fgAfter = GetForegroundWindow();
            _log.Info("SHOW_NOACTIVATE count=" + _showCount + " lease=" + _latest.LeaseActive + " owner=" + _latest.OwnerName + " fgUnchanged=" + (fgBefore == fgAfter));
            WriteStateFile(true);
        }

        private void HidePopup()
        {
            _idleClock.Reset();
            Hide();
            _popupShown = false;
            _hideCount++;
            _log.Info("HIDE count=" + _hideCount);
            WriteStateFile(true);
        }

        private void TogglePin()
        {
            _pinned = !_pinned;
            if (_pinned)
            {
                _userHiddenForCurrentLease = false;
                if (!_popupShown) ShowNoActivate();
            }
            else if (!_latest.LeaseActive && _popupShown)
            {
                HidePopup();
            }
            _header.Invalidate();
            WriteStateFile(true);
        }

        public void OpenFromTray()
        {
            _pinned = true;
            _userHiddenForCurrentLease = false;
            if (!_popupShown) ShowNoActivate();
            _header.Invalidate();
            WriteStateFile(true);
            if (_tray != null) _tray.Refresh();
        }

        public void HideFromTray()
        {
            _pinned = false;
            if (_latest.LeaseActive) _userHiddenForCurrentLease = true;
            if (_popupShown) HidePopup();
            WriteStateFile(true);
            if (_tray != null) _tray.Refresh();
        }

        public void TogglePopupFromTray()
        {
            if (_popupShown) HideFromTray();
            else OpenFromTray();
        }

        public void TogglePinModeFromTray()
        {
            TogglePin();
            if (_tray != null) _tray.Refresh();
        }

        private void StartCredentialDialogListener()
        {
            try
            {
                _credentialDialogEvent = new EventWaitHandle(
                    false,
                    EventResetMode.AutoReset,
                    Program.CredentialDialogEventName(_cfg.Channel));
                _credentialDialogThread = new Thread(CredentialDialogLoop);
                _credentialDialogThread.IsBackground = true;
                _credentialDialogThread.Name = "SeatFloatViewCredentialDialog";
                _credentialDialogThread.Start();
            }
            catch (Exception ex)
            {
                _log.Info("CREDENTIAL_DIALOG_LISTENER_ERR " + ex.Message);
            }
        }

        private void CredentialDialogLoop()
        {
            while (!_stopping && _credentialDialogEvent != null)
            {
                try
                {
                    if (_credentialDialogEvent.WaitOne(250))
                    {
                        Interlocked.Exchange(ref _credentialDialogPending, 1);
                    }
                }
                catch
                {
                    if (_stopping) return;
                    try { Thread.Sleep(50); } catch { }
                }
            }
        }

        public void RefreshCredentialStatus()
        {
            DesktopCredentialStatus previous = _credentialStatus;
            DesktopCredentialStatus next = DesktopCredential.CheckStatus();
            _credentialStatus = next;
            _lastCredentialCheckTick = Environment.TickCount;
            if (previous == null
                || previous.Exists != next.Exists
                || !string.Equals(previous.State, next.State, StringComparison.Ordinal)
                || !string.Equals(previous.Account, next.Account, StringComparison.Ordinal))
            {
                _log.Info("CREDENTIAL_STATUS state=" + next.State
                    + (string.IsNullOrEmpty(next.Account) ? "" : " user=" + next.Account));
            }
        }

        public void NotifyCredentialChanged()
        {
            RefreshCredentialStatus();
            if (_credentialStatus.Exists) _lastActionError = "";
            if (_tray != null) _tray.Refresh();
            WriteStateFile(true);
        }

        public void OpenCredentialDialog()
        {
            OpenCredentialDialog(false);
        }

        private void OpenCredentialDialog(bool startAfterSave)
        {
            if (_credentialDialogOpen) return;
            _credentialDialogOpen = true;
            DesktopCredentialStatus before = DesktopCredential.CheckStatus();
            bool clearedInDialog = false;
            bool savedInDialog = false;
            Action onSaved = null;
            if (startAfterSave)
            {
                onSaved = delegate { savedInDialog = true; };
                _log.Info("TRAY_CREDENTIAL_SETUP_REQUESTED");
            }
            try
            {
                if (_tray != null) _tray.HidePanel();
                using (var form = new DesktopCredentialForm(
                    this,
                    delegate
                    {
                        clearedInDialog = true;
                        HandleCredentialCleared();
                    },
                    onSaved,
                    startAfterSave))
                {
                    form.ShowDialog();
                }
            }
            catch (Exception ex)
            {
                _lastActionError = ShortErr("打开凭据设置失败", ex.Message);
                _log.Info("CREDENTIAL_DIALOG_ERR " + ex.Message);
            }
            finally
            {
                _credentialDialogOpen = false;
                RefreshCredentialStatus();
                if (!clearedInDialog && before != null && before.Exists && _credentialStatus.IsMissing)
                {
                    HandleCredentialCleared();
                }
                if (_tray != null) _tray.Refresh();
                WriteStateFile(true);
            }
            if (startAfterSave && savedInDialog && _credentialStatus.Exists && !_stopping)
            {
                _log.Info("TRAY_CREDENTIAL_SAVED_STARTING");
                StartDesktopAsync();
            }
        }

        private void HandleCredentialCleared()
        {
            _log.Info("CREDENTIAL_CLEARED");
            if (_startDesktopBusy || (_latest.CredentialRetryActive && _latest.AnodeState != "ready"))
            {
                StopDesktopAsync();
            }
            else
            {
                RefreshCredentialStatus();
                if (_tray != null) _tray.Refresh();
                WriteStateFile(true);
            }
        }

        public void ToggleDesktopFromTray()
        {
            if (_startDesktopBusy)
            {
                StopDesktopAsync();
                return;
            }
            if (IsBusy) return;
            if (_latest.AnodeState == "ready" || IsDesktopActiveOrStarting(_latest)) StopDesktopAsync();
            else StartDesktopAsync();
        }

        public void StartDesktopAsync()
        {
            if (_startDesktopBusy || _stopDesktopBusy || _openBrowserBusy) return;
            RefreshCredentialStatus();
            if (!_credentialStatus.Exists)
            {
                _lastActionError = _credentialStatus.IsError
                    ? "无法读取后台桌面凭据"
                    : "请先保存后台桌面登录凭据";
                _log.Info("TRAY_START_DESKTOP_BLOCKED state=" + _credentialStatus.State);
                if (_tray != null) _tray.Refresh();
                if (!_credentialStatus.IsError) OpenCredentialDialog(true);
                return;
            }

            _startDesktopBusy = true;
            _cancelDesktopStart = false;
            _lastActionError = "";
            if (_tray != null) _tray.Refresh();
            string scriptDir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
            string ensureScript = Path.Combine(scriptDir, "Ensure-PersistentSeat.ps1");
            string stateDir = GetStateDir();
            ThreadPool.QueueUserWorkItem(delegate
            {
                string err = "";
                try
                {
                    if (!File.Exists(ensureScript)) throw new FileNotFoundException("Missing Ensure-PersistentSeat.ps1");
                    string args = "-NoProfile -ExecutionPolicy Bypass -File " + QuoteArg(ensureScript)
                                + " -AnodeExe " + QuoteArg(_cfg.AnodeExe)
                                + " -Channel " + QuoteArg(_cfg.Channel)
                                + " -StateDir " + QuoteArg(stateDir)
                                + " -WithStream -UseSavedCredential";
                    int rc = RunHidden("powershell.exe", args, 180000, out err);
                    if (_cancelDesktopStart)
                    {
                        _log.Info("TRAY_START_DESKTOP_CANCELLED rc=" + rc);
                    }
                    else if (rc != 0)
                    {
                        _lastActionError = ShortErr("启动失败(" + rc + ")", err);
                        _log.Info("TRAY_START_DESKTOP_FAIL rc=" + rc);
                    }
                    else
                    {
                        _log.Info("TRAY_START_DESKTOP_REQUESTED");
                    }
                }
                catch (Exception ex)
                {
                    if (!_cancelDesktopStart)
                    {
                        _lastActionError = ShortErr("启动失败", ex.Message);
                        _log.Info("TRAY_START_DESKTOP_ERR " + ex.Message);
                    }
                }
                finally
                {
                    _startDesktopBusy = false;
                    _cancelDesktopStart = false;
                    try { if (!IsDisposed) BeginInvoke((Action)delegate { if (_tray != null) _tray.Refresh(); WriteStateFile(true); }); } catch { }
                }
            });
        }

        public void StopDesktopAsync()
        {
            if (_stopDesktopBusy) return;
            if (_startDesktopBusy) _cancelDesktopStart = true;
            _stopDesktopBusy = true;
            _lastActionError = "";
            if (_tray != null) _tray.Refresh();
            string scriptDir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
            string ensureScript = Path.Combine(scriptDir, "Ensure-PersistentSeat.ps1");
            string stateDir = GetStateDir();
            ThreadPool.QueueUserWorkItem(delegate
            {
                string err = "";
                try
                {
                    if (!File.Exists(ensureScript)) throw new FileNotFoundException("Missing Ensure-PersistentSeat.ps1");
                    string args = "-NoProfile -ExecutionPolicy Bypass -File " + QuoteArg(ensureScript)
                                + " -AnodeExe " + QuoteArg(_cfg.AnodeExe)
                                + " -Channel " + QuoteArg(_cfg.Channel)
                                + " -StateDir " + QuoteArg(stateDir)
                                + " -StopDesktop";
                    int rc = RunHidden("powershell.exe", args, 120000, out err);
                    if (rc != 0)
                    {
                        _lastActionError = ShortErr("关闭失败(" + rc + ")", err);
                        _log.Info("TRAY_STOP_DESKTOP_FAIL rc=" + rc);
                    }
                    else
                    {
                        _log.Info("TRAY_STOP_DESKTOP_OK");
                    }
                }
                catch (Exception ex)
                {
                    _lastActionError = ShortErr("关闭失败", ex.Message);
                    _log.Info("TRAY_STOP_DESKTOP_ERR " + ex.Message);
                }
                finally
                {
                    _stopDesktopBusy = false;
                    try
                    {
                        if (!IsDisposed)
                        {
                            BeginInvoke((Action)delegate
                            {
                                if (_popupShown && !_pinned) HidePopup();
                                if (_tray != null) _tray.Refresh();
                                WriteStateFile(true);
                            });
                        }
                    }
                    catch { }
                }
            });
        }

        public void OpenBrowserFromTray()
        {
            _lastActionError = "";
            PollSnapshot snap = _latest;
            if (snap.StreamAlive && !string.IsNullOrEmpty(snap.StreamFullUrl))
            {
                LaunchBrowserUrl(snap.StreamFullUrl);
                return;
            }
            if (snap.AnodeState != "ready")
            {
                _lastActionError = "请先启动桌面";
                if (_tray != null) _tray.Refresh();
                return;
            }
            if (IsBusy) return;
            _openBrowserBusy = true;
            if (_tray != null) _tray.Refresh();
            string scriptDir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
            string startStreamScript = Path.Combine(scriptDir, "Start-SeatStream.ps1");
            string stateDir = GetStateDir();
            ThreadPool.QueueUserWorkItem(delegate
            {
                string err = "";
                try
                {
                    string args = "-NoProfile -ExecutionPolicy Bypass -File " + QuoteArg(startStreamScript)
                                + " -Mode anode -AnodeExe " + QuoteArg(_cfg.AnodeExe)
                                + " -Channel " + QuoteArg(_cfg.Channel)
                                + " -StateDir " + QuoteArg(stateDir);
                    int rc = RunHidden("powershell.exe", args, 30000, out err);
                    if (rc != 0)
                    {
                        _lastActionError = ShortErr("画面流启动失败", err);
                        return;
                    }
                    string url = ReadStreamFullUrlFromFile(_cfg.StreamStateFile);
                    if (string.IsNullOrEmpty(url))
                    {
                        _lastActionError = "未获取到流地址";
                        return;
                    }
                    LaunchBrowserUrl(url);
                }
                catch (Exception ex)
                {
                    _lastActionError = ShortErr("打开浏览器失败", ex.Message);
                }
                finally
                {
                    _openBrowserBusy = false;
                    try { if (!IsDisposed) BeginInvoke((Action)delegate { if (_tray != null) _tray.Refresh(); }); } catch { }
                }
            });
        }

        public void RequestExit()
        {
            try
            {
                string stopPath = DaemonFile("cu-seat-daemon", ".stop");
                string dir = Path.GetDirectoryName(stopPath);
                if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir)) Directory.CreateDirectory(dir);
                File.WriteAllText(stopPath, "stop", Utf8NoBom);
            }
            catch { }
            Shutdown();
        }

        private string GetStateDir()
        {
            try
            {
                if (!string.IsNullOrEmpty(_cfg.StateFile))
                {
                    string d = Path.GetDirectoryName(_cfg.StateFile);
                    if (!string.IsNullOrEmpty(d)) return d;
                }
            }
            catch { }
            return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Anode");
        }

        private static string QuoteArg(string s)
        {
            if (s == null) return "\"\"";
            return "\"" + s.Replace("\"", "\\\"") + "\"";
        }

        private static string ShortErr(string prefix, string detail)
        {
            if (string.IsNullOrEmpty(detail)) return prefix;
            string one = detail.Replace("\r", " ").Replace("\n", " ").Trim();
            if (one.Length > 42) one = one.Substring(0, 42) + "…";
            return prefix + " " + one;
        }

        private static int RunHidden(string fileName, string arguments, int timeoutMs, out string stderr)
        {
            stderr = "";
            // Do not redirect stdout/stderr pipes here: child scripts may spawn long-lived daemons
            // (like anode.exe) that inherit pipe handles and cause ReadToEnd() to block indefinitely.
            var psi = new ProcessStartInfo();
            psi.FileName = fileName;
            psi.Arguments = arguments;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.RedirectStandardOutput = false;
            psi.RedirectStandardError = false;
            using (var p = Process.Start(psi))
            {
                if (p == null) return -1;
                if (!p.WaitForExit(timeoutMs))
                {
                    try { p.Kill(); } catch { }
                    stderr = "timeout";
                    return -2;
                }
                return p.ExitCode;
            }
        }

        private static string ReadStreamFullUrlFromFile(string path)
        {
            if (string.IsNullOrEmpty(path) || !File.Exists(path)) return "";
            try
            {
                string json = File.ReadAllText(path, Encoding.UTF8);
                string full = JsonHelper.ExtractString(json, "url");
                if (!string.IsNullOrEmpty(full)) return full;
                string compact = JsonHelper.ExtractString(json, "compactUrl");
                if (!string.IsNullOrEmpty(compact)) return compact;
                return JsonHelper.ExtractString(json, "bareUrl") ?? "";
            }
            catch { return ""; }
        }

        private void LaunchBrowserUrl(string url)
        {
            try
            {
                // Open the link through the user's existing default browser. Do not
                // force Chrome, create a second profile, or spawn a browser server.
                var psi = new ProcessStartInfo(url) { UseShellExecute = true };
                Process.Start(psi);
                _log.Info("TRAY_OPEN_BROWSER_OK");
            }
            catch (Exception ex)
            {
                _lastActionError = ShortErr("打开浏览器失败", ex.Message);
                _log.Info("TRAY_OPEN_BROWSER_ERR " + ex.Message);
            }
        }

        private void OnHeaderPaint(object sender, PaintEventArgs e)
        {
            Graphics g = e.Graphics;
            g.Clear(Color.FromArgb(23, 28, 37));
            using (var border = new Pen(Color.FromArgb(40, 48, 62)))
            {
                g.DrawLine(border, 0, HeaderHeight - 1, _header.Width, HeaderHeight - 1);
            }

            PollSnapshot snap = _latest;
            Color dotColor = snap.LeaseActive ? Color.FromArgb(60, 208, 112)
                           : (_pinned ? Color.FromArgb(74, 163, 255) : Color.FromArgb(108, 118, 135));
            using (var b = new SolidBrush(dotColor))
            {
                g.SmoothingMode = System.Drawing.Drawing2D.SmoothingMode.AntiAlias;
                g.FillEllipse(b, 9, 9, 8, 8);
            }

            string sessionTxt = snap.SessionId > 0 ? ("会话 " + snap.SessionId) : "后台桌面";
            string statusTxt = snap.LeaseActive ? (sessionTxt + " · " + snap.OwnerName)
                             : (_pinned ? (sessionTxt + " · 固定预览") : (sessionTxt + " · 空闲"));
            if (!snap.LeaseActive && _idleClock.IsRunning && !_pinned)
            {
                long leftSec = Math.Max(0, (_cfg.HideDelayMs - _idleClock.ElapsedMilliseconds + 999) / 1000);
                statusTxt = sessionTxt + " · " + leftSec + "秒后收起";
            }

            int btnW = 38;
            int btnH = 18;
            int top = (HeaderHeight - btnH) / 2;
            _hideRect = new Rectangle(_header.Width - btnW - 6, top, btnW, btnH);
            _pinRect = new Rectangle(_hideRect.Left - btnW - 5, top, btnW, btnH);

            DrawHeaderButton(g, _pinRect, _pinned ? "自动" : "固定", _pinned);
            DrawHeaderButton(g, _hideRect, "收起", false);

            Rectangle textRect = new Rectangle(23, 0, Math.Max(10, _pinRect.Left - 28), HeaderHeight);
            TextRenderer.DrawText(g, statusTxt, _titleFont,
                textRect, Color.FromArgb(232, 237, 245),
                TextFormatFlags.VerticalCenter | TextFormatFlags.EndEllipsis | TextFormatFlags.NoPrefix);
        }

        private void DrawHeaderButton(Graphics g, Rectangle r, string text, bool active)
        {
            Color bg = active ? Color.FromArgb(38, 79, 125) : Color.FromArgb(32, 39, 53);
            Color fg = active ? Color.FromArgb(224, 240, 255) : Color.FromArgb(200, 210, 224);
            using (var br = new SolidBrush(bg))
            using (var pen = new Pen(Color.FromArgb(52, 62, 78)))
            {
                g.FillRectangle(br, r);
                g.DrawRectangle(pen, r);
            }
            TextRenderer.DrawText(g, text, _btnFont,
                r, fg, TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter | TextFormatFlags.NoPrefix);
        }

        private void OnHeaderMouseDown(object sender, MouseEventArgs e)
        {
            if (e.Button != MouseButtons.Left) return;
            if (_pinRect.Contains(e.Location))
            {
                TogglePin();
                return;
            }
            if (_hideRect.Contains(e.Location))
            {
                if (_latest.LeaseActive) _userHiddenForCurrentLease = true;
                _pinned = false;
                HidePopup();
                return;
            }
            _dragging = true;
            _dragStartScreen = Cursor.Position;
            _dragStartForm = Location;
        }

        private void OnHeaderMouseMove(object sender, MouseEventArgs e)
        {
            if (!_dragging) return;
            Point cur = Cursor.Position;
            int nx = _dragStartForm.X + (cur.X - _dragStartScreen.X);
            int ny = _dragStartForm.Y + (cur.Y - _dragStartScreen.Y);
            SetWindowPos(Handle, HWND_TOPMOST, nx, ny, Width, Height, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE);
            Location = new Point(nx, ny);
        }

        private void OnHeaderMouseUp(object sender, MouseEventArgs e)
        {
            _dragging = false;
        }

        private void CaptureCompositeSnapshot()
        {
            if (string.IsNullOrEmpty(_cfg.CaptureOutputFile)) return;
            _capturing = true;
            string outPath = _cfg.CaptureOutputFile;
            try
            {
                string dir = Path.GetDirectoryName(outPath);
                if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir)) Directory.CreateDirectory(dir);

                var bmp = new Bitmap(Width, Height, PixelFormat.Format32bppArgb);
                using (var g = Graphics.FromImage(bmp))
                {
                    g.Clear(Color.FromArgb(16, 19, 25));
                    using (var hdrBmp = new Bitmap(_header.Width, _header.Height))
                    {
                        _header.DrawToBitmap(hdrBmp, new Rectangle(0, 0, hdrBmp.Width, hdrBmp.Height));
                        g.DrawImage(hdrBmp, 0, 0);
                    }
                }

                if (_webViewReady && _webView.CoreWebView2 != null)
                {
                    var ms = new MemoryStream();
                    Task capTask = _webView.CoreWebView2.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, ms);
                    capTask.ContinueWith(delegate (Task t)
                    {
                        BeginInvoke((Action)delegate
                        {
                            try
                            {
                                if (!t.IsFaulted && !t.IsCanceled && ms.Length > 0)
                                {
                                    ms.Position = 0;
                                    using (var wvImg = Image.FromStream(ms))
                                    using (var g = Graphics.FromImage(bmp))
                                    {
                                        g.DrawImage(wvImg, 0, HeaderHeight, Width, Math.Max(1, Height - HeaderHeight));
                                    }
                                }
                                bmp.Save(outPath, ImageFormat.Png);
                                _log.Info("CAPTURE_SAVED path=" + outPath + " bytes=" + new FileInfo(outPath).Length);
                            }
                            catch (Exception ex)
                            {
                                _log.Info("CAPTURE_ERR " + ex.Message);
                            }
                            finally
                            {
                                ms.Dispose();
                                bmp.Dispose();
                                _capturing = false;
                            }
                        });
                    });
                }
                else
                {
                    bmp.Save(outPath, ImageFormat.Png);
                    bmp.Dispose();
                    _capturing = false;
                }
            }
            catch (Exception ex)
            {
                _log.Info("CAPTURE_OUTER_ERR " + ex.Message);
                _capturing = false;
            }
        }

        private void WriteStateFile(bool force)
        {
            if (string.IsNullOrEmpty(_cfg.StateFile)) return;
            long nowMs = _uptime.ElapsedMilliseconds;
            if (!force && nowMs - _lastStateWriteMs < 800) return;
            _lastStateWriteMs = nowMs;
            try
            {
                string dir = Path.GetDirectoryName(_cfg.StateFile);
                if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir)) Directory.CreateDirectory(dir);
                PollSnapshot s = _latest;
                var sb = new StringBuilder(384);
                sb.Append("{\"pid\":").Append(Process.GetCurrentProcess().Id);
                sb.Append(",\"startedAt\":").Append(JsonHelper.Quote(_processStartedAt));
                sb.Append(",\"hwnd\":").Append(JsonHelper.Quote("0x" + Handle.ToString("X")));
                sb.Append(",\"visible\":").Append((_popupShown && IsWindowVisible(Handle)) ? "true" : "false");
                sb.Append(",\"pinned\":").Append(_pinned ? "true" : "false");
                sb.Append(",\"webviewReady\":").Append(_webViewReady ? "true" : "false");
                sb.Append(",\"sessionId\":").Append(s.SessionId);
                sb.Append(",\"anodeState\":").Append(JsonHelper.Quote(s.AnodeState));
                sb.Append(",\"leaseActive\":").Append(s.LeaseActive ? "true" : "false");
                sb.Append(",\"ownerAgentId\":").Append(JsonHelper.Quote(s.OwnerAgentId));
                sb.Append(",\"ownerName\":").Append(JsonHelper.Quote(s.OwnerName));
                sb.Append(",\"hasStreamUrl\":").Append(!string.IsNullOrEmpty(s.StreamUrl) ? "true" : "false");
                sb.Append(",\"showCount\":").Append(_showCount);
                sb.Append(",\"hideCount\":").Append(_hideCount);
                sb.Append(",\"x\":").Append(Left);
                sb.Append(",\"y\":").Append(Top);
                sb.Append(",\"width\":").Append(Width);
                sb.Append(",\"height\":").Append(Height);
                sb.Append(",\"trayEnabled\":").Append(_tray != null ? "true" : "false");
                sb.Append(",\"panelVisible\":").Append((_tray != null && _tray.IsPanelVisible) ? "true" : "false");
                sb.Append(",\"panelHwnd\":").Append(JsonHelper.Quote(_tray != null && _tray.PanelHandle != IntPtr.Zero ? ("0x" + _tray.PanelHandle.ToString("X")) : ""));
                sb.Append(",\"streamAlive\":").Append(s.StreamAlive ? "true" : "false");
                sb.Append(",\"lastError\":").Append(JsonHelper.Quote(_lastError));
                DesktopCredentialStatus credential = _credentialStatus ?? new DesktopCredentialStatus();
                string credentialState = credential.IsMissing
                    ? "missing"
                    : (!string.IsNullOrEmpty(s.CredentialState) ? s.CredentialState : credential.State);
                string credentialUser = credential.Exists ? credential.Account : s.CredentialUser;
                sb.Append(",\"credentialState\":").Append(JsonHelper.Quote(credentialState ?? ""));
                sb.Append(",\"credentialUser\":").Append(JsonHelper.Quote(credentialUser ?? ""));
                sb.Append(",\"credentialRejected\":").Append(s.CredentialRejected ? "true" : "false");
                sb.Append(",\"credentialRetryActive\":").Append(s.CredentialRetryActive ? "true" : "false");
                sb.Append(",\"credentialAttempts\":").Append(s.CredentialRetryAttempts);
                sb.Append(",\"credentialRetryOutcome\":").Append(JsonHelper.Quote(s.CredentialRetryOutcome ?? ""));
                sb.Append(",\"desktopLastError\":").Append(JsonHelper.Quote(CurrentErrorText ?? ""));
                sb.Append(",\"lastActionError\":").Append(JsonHelper.Quote(_lastActionError ?? ""));
                sb.Append('}');
                AtomicFile.WriteAllText(_cfg.StateFile, sb.ToString(), Utf8NoBom);
            }
            catch { }
        }

        private void Shutdown()
        {
            if (_stopping) return;
            _stopping = true;
            try { _uiTimer.Stop(); } catch { }
            try { if (_popupShown) Hide(); } catch { }
            try { if (_tray != null) _tray.Dispose(); } catch { }
            try { if (_credentialDialogEvent != null) _credentialDialogEvent.Set(); } catch { }
            try { if (_credentialDialogEvent != null) _credentialDialogEvent.Dispose(); } catch { }
            try
            {
                if (!string.IsNullOrEmpty(_cfg.StateFile) && File.Exists(_cfg.StateFile))
                    File.Delete(_cfg.StateFile);
            }
            catch { }
            try { _webView.Dispose(); } catch { }
            try { _titleFont.Dispose(); } catch { }
            try { _btnFont.Dispose(); } catch { }
            _log.Info("FloatForm stopped cleanly");
            Application.ExitThread();
        }
    }

    internal static class Program
    {
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern IntPtr LoadLibrary(string lpFileName);

        [DllImport("user32.dll")]
        private static extern bool SetProcessDPIAware();

        private static string _libDir = "";

        [STAThread]
        private static void Main(string[] args)
        {
            try { SetProcessDPIAware(); } catch { }
            string exeDir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
            _libDir = Path.Combine(exeDir, "lib");
            AppDomain.CurrentDomain.AssemblyResolve += OnAssemblyResolve;
            Run(args);
        }

        private static Assembly OnAssemblyResolve(object sender, ResolveEventArgs args)
        {
            string name = new AssemblyName(args.Name).Name + ".dll";
            string path = Path.Combine(_libDir, name);
            if (File.Exists(path)) return Assembly.LoadFrom(path);
            return null;
        }

        private static void Run(string[] args)
        {
            string loader = Path.Combine(_libDir, "WebView2Loader.dll");
            if (File.Exists(loader)) LoadLibrary(loader);

            Config cfg = ParseArgs(args);
            if (cfg.CredentialEnsure)
            {
                string stateDir = Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                    "Anode");
                string logPath = string.IsNullOrEmpty(cfg.LogFile)
                    ? Path.Combine(stateDir, "seat-floatview.log")
                    : cfg.LogFile;
                RunCredentialEnsure(logPath);
                return;
            }
            if (string.IsNullOrEmpty(cfg.StreamStateFile))
            {
                string suffix = ChannelName.SafeChannel(cfg.Channel) == "main" ? "" : "-" + ChannelName.SafeChannel(cfg.Channel);
                cfg.StreamStateFile = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Anode", "seat-stream-state" + suffix + ".json");
            }
            if (cfg.CredentialDialog)
            {
                string defaultStateDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Anode");
                string suffix = ChannelName.SafeChannel(cfg.Channel) == "main" ? "" : "-" + ChannelName.SafeChannel(cfg.Channel);
                if (string.IsNullOrEmpty(cfg.StateFile)) cfg.StateFile = Path.Combine(defaultStateDir, "seat-floatview-state" + suffix + ".json");
                if (string.IsNullOrEmpty(cfg.StopFile)) cfg.StopFile = Path.Combine(defaultStateDir, "seat-floatview" + suffix + ".stop");
                if (string.IsNullOrEmpty(cfg.LogFile)) cfg.LogFile = Path.Combine(defaultStateDir, "seat-floatview" + suffix + ".log");
                if (string.IsNullOrEmpty(cfg.UserDataDir)) cfg.UserDataDir = Path.Combine(defaultStateDir, "seat-floatview-webview2" + suffix);
            }
            var log = new SimpleLog(cfg.LogFile);
            Mutex singleMutex = null;
            bool createdNew = true;
            if (!cfg.NoTray)
            {
                try
                {
                    singleMutex = new Mutex(
                        true,
                        @"Local\CuSeatFloatView_" + ChannelName.SafeChannel(cfg.Channel),
                        out createdNew
                    );
                    if (!createdNew)
                    {
                        log.Info("Another tray instance is already running for channel=" + cfg.Channel);
                        if (cfg.CredentialDialog)
                        {
                            for (int attempt = 0; attempt < 20; attempt++)
                            {
                                try
                                {
                                    using (EventWaitHandle credentialEvent = EventWaitHandle.OpenExisting(
                                        CredentialDialogEventName(cfg.Channel)))
                                    {
                                        credentialEvent.Set();
                                    }
                                    log.Info("Credential dialog request forwarded to running tray");
                                    break;
                                }
                                catch (WaitHandleCannotBeOpenedException)
                                {
                                    if (attempt == 19)
                                    {
                                        log.Info("Unable to forward credential dialog request: event unavailable");
                                    }
                                    else
                                    {
                                        Thread.Sleep(100);
                                    }
                                }
                                catch (Exception ex)
                                {
                                    log.Info("Unable to forward credential dialog request: " + ex.Message);
                                    break;
                                }
                            }
                        }
                        singleMutex.Dispose();
                        return;
                    }
                }
                catch { }
            }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            var form = new FloatForm(cfg, log);
            GC.KeepAlive(form);
            Application.Run(new ApplicationContext());
            if (singleMutex != null)
            {
                try { singleMutex.ReleaseMutex(); } catch { }
                singleMutex.Dispose();
            }
        }

        private static void RunCredentialEnsure(string logPath)
        {
            var log = new SimpleLog(logPath);
            DesktopCredentialStatus status = DesktopCredential.CheckStatus();
            log.Info("CREDENTIAL_ENSURE status=" + status.State);
            if (status.Exists)
            {
                log.Info("CREDENTIAL_ENSURE_READY");
                Environment.ExitCode = 0;
                return;
            }

            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            log.Info("CREDENTIAL_ENSURE_DIALOG_OPEN");
            using (var form = new DesktopCredentialForm(null, null, null, true))
            {
                Application.Run(form);
            }
            DesktopCredentialStatus after = DesktopCredential.CheckStatus();
            log.Info("CREDENTIAL_ENSURE_DIALOG_CLOSED state=" + after.State);
            Environment.ExitCode = after.Exists ? 0 : 2;
            log.Info(after.Exists ? "CREDENTIAL_ENSURE_SAVED" : "CREDENTIAL_ENSURE_CANCELLED");
        }

        internal static string CredentialDialogEventName(string channel)
        {
            return @"Local\CuSeatFloatView_Credential_" + ChannelName.SafeChannel(channel);
        }

        private static Config ParseArgs(string[] args)
        {
            var cfg = new Config();
            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i];
                if (a == "--anode-exe" && i + 1 < args.Length) cfg.AnodeExe = args[++i];
                else if (a == "--channel" && i + 1 < args.Length) cfg.Channel = args[++i];
                else if (a == "--stream-state-file" && i + 1 < args.Length) cfg.StreamStateFile = args[++i];
                else if (a == "--state-file" && i + 1 < args.Length) cfg.StateFile = args[++i];
                else if (a == "--stop-file" && i + 1 < args.Length) cfg.StopFile = args[++i];
                else if (a == "--log" && i + 1 < args.Length) cfg.LogFile = args[++i];
                else if (a == "--user-data-dir" && i + 1 < args.Length) cfg.UserDataDir = args[++i];
                else if (a == "--capture-trigger" && i + 1 < args.Length) cfg.CaptureTriggerFile = args[++i];
                else if (a == "--capture-output" && i + 1 < args.Length) cfg.CaptureOutputFile = args[++i];
                else if (a == "--width" && i + 1 < args.Length) cfg.Width = int.Parse(args[++i]);
                else if (a == "--height" && i + 1 < args.Length) cfg.Height = int.Parse(args[++i]);
                else if (a == "--margin" && i + 1 < args.Length) cfg.Margin = int.Parse(args[++i]);
                else if (a == "--corner" && i + 1 < args.Length) cfg.Corner = args[++i];
                else if (a == "--poll-ms" && i + 1 < args.Length) cfg.PollMs = int.Parse(args[++i]);
                else if (a == "--hide-delay-ms" && i + 1 < args.Length) cfg.HideDelayMs = int.Parse(args[++i]);
                else if (a == "--max-seconds" && i + 1 < args.Length) cfg.MaxSeconds = int.Parse(args[++i]);
                else if (a == "--pin") cfg.Pin = true;
                else if (a == "--no-auto") cfg.NoAuto = true;
                else if (a == "--no-tray") cfg.NoTray = true;
                else if (a == "--show-panel") cfg.ShowPanel = true;
                else if (a == "--credential-dialog") cfg.CredentialDialog = true;
                else if (a == "--credential-ensure") cfg.CredentialEnsure = true;
            }
            return cfg;
        }
    }
}
