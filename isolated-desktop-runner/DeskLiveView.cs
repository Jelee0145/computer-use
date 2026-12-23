using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

public class PreviewForm : Form
{
    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr OpenDesktop(string name, uint flags, bool inherit, uint access);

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
    static extern bool EnumWindows(EnumWindowProc callback, IntPtr lParam);

    delegate bool EnumWindowProc(IntPtr hwnd, IntPtr lParam);

    [DllImport("user32.dll")]
    static extern bool IsWindowVisible(IntPtr hwnd);

    [DllImport("user32.dll")]
    static extern bool IsIconic(IntPtr hwnd);

    [DllImport("user32.dll")]
    static extern bool GetWindowRect(IntPtr hwnd, out Rect rect);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int GetWindowText(IntPtr hwnd, StringBuilder buffer, int maxCount);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int GetClassName(IntPtr hwnd, StringBuilder buffer, int maxCount);

    [DllImport("user32.dll")]
    static extern int GetWindowLong(IntPtr hwnd, int index);

    [DllImport("user32.dll")]
    static extern bool PrintWindow(IntPtr hwnd, IntPtr hdcBlt, uint flags);

    [StructLayout(LayoutKind.Sequential)]
    struct Rect { public int Left, Top, Right, Bottom; }

    const int GWL_EXSTYLE = -20;
    const int WS_EX_NOACTIVATE = 0x08000000;
    const int WS_EX_TOPMOST = 0x00000008;
    const int WS_EX_TOOLWINDOW = 0x00000080;
    const uint PW_RENDERFULLCONTENT = 0x00000002;
    const int StatusHeight = 28;

    readonly string desktopName;
    readonly string statusFile;
    readonly string captureDir;
    readonly string stopFile;
    readonly string cursorFile;
    readonly int parentPid;
    readonly int maxSeconds;
    readonly object frameLock = new object();
    readonly Stopwatch uptime = Stopwatch.StartNew();
    readonly System.Windows.Forms.Timer lifecycleTimer;
    readonly System.Windows.Forms.Timer animTimer;
    volatile bool stopping;
    Thread captureThread;
    Bitmap latestFrame;
    int canvasMinX;
    int canvasMinY;
    int canvasWidth = 1280;
    int canvasHeight = 800;
    string activeTitle = "等待窗口";
    string statusText = "已连接";
    int totalFrames;
    double measuredFps;
    int captureSavedCount;
    int lastSaveSec = -1;
    string lastFrameSig = "";
    int distinctFrames;
    string firstCapturePath = "";
    string lastCapturePath = "";
    long lastCursorByteOffset;
    bool hasCursor;
    double curX;
    double curY;
    double startX;
    double startY;
    double targetX;
    double targetY;
    double moveStartMs;
    double moveDurationMs = 380;
    double clickRippleMs = -9999;
    double clickRippleX;
    double clickRippleY;
    string cursorLabel = "";
    readonly List<TrailPoint> trail = new List<TrailPoint>();

    protected override bool ShowWithoutActivation { get { return true; } }

    protected override CreateParams CreateParams
    {
        get
        {
            var cp = base.CreateParams;
            cp.ExStyle |= WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW;
            return cp;
        }
    }

    public PreviewForm(string desktopName, string statusFile, string captureDir, string stopFile, string cursorFile, int parentPid, int maxSeconds, int width, int height)
    {
        this.desktopName = desktopName;
        this.statusFile = statusFile;
        this.captureDir = captureDir;
        this.stopFile = stopFile;
        this.cursorFile = cursorFile;
        this.parentPid = parentPid;
        this.maxSeconds = maxSeconds;

        Text = "虚拟桌面实时预览";
        FormBorderStyle = FormBorderStyle.SizableToolWindow;
        StartPosition = FormStartPosition.Manual;
        DoubleBuffered = true;
        ShowInTaskbar = false;
        BackColor = Color.FromArgb(18, 22, 28);
        MinimumSize = new Size(320, 220);
        Size = new Size(width, height);
        var workArea = Screen.PrimaryScreen.WorkingArea;
        Location = new Point(workArea.Right - width - 20, workArea.Bottom - height - 20);

        lifecycleTimer = new System.Windows.Forms.Timer { Interval = 250 };
        lifecycleTimer.Tick += OnLifecycleTick;
        animTimer = new System.Windows.Forms.Timer { Interval = 33 };
        animTimer.Tick += OnAnimTick;
    }

    protected override void OnShown(EventArgs e)
    {
        base.OnShown(e);
        captureThread = new Thread(CaptureLoop) { IsBackground = true, Name = "IsolatedDesktopCapture" };
        captureThread.Start();
        lifecycleTimer.Start();
        animTimer.Start();
    }

    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        stopping = true;
        lifecycleTimer.Stop();
        animTimer.Stop();
        if (captureThread != null && captureThread.IsAlive)
            captureThread.Join(1500);
        if (!string.IsNullOrEmpty(captureDir))
        {
            try
            {
                string summary = "previewFrames=" + totalFrames +
                    " distinctFrames=" + distinctFrames +
                    " fps=" + measuredFps.ToString("0.0") +
                    " savedCaptures=" + captureSavedCount +
                    " first=" + firstCapturePath +
                    " last=" + lastCapturePath +
                    " lastTitle=" + activeTitle;
                File.WriteAllText(Path.Combine(captureDir, "preview_summary.txt"), summary, Encoding.UTF8);
            }
            catch { }
        }
        lock (frameLock)
        {
            if (latestFrame != null) { latestFrame.Dispose(); latestFrame = null; }
        }
        base.OnFormClosing(e);
    }

    void OnLifecycleTick(object sender, EventArgs e)
    {
        if (!string.IsNullOrEmpty(stopFile) && File.Exists(stopFile))
        {
            Close();
            return;
        }
        if (maxSeconds > 0 && uptime.Elapsed.TotalSeconds >= maxSeconds)
        {
            Close();
            return;
        }
        if (parentPid > 0)
        {
            try
            {
                var proc = Process.GetProcessById(parentPid);
                if (proc.HasExited) { Close(); return; }
            }
            catch
            {
                Close();
                return;
            }
        }
        if (!string.IsNullOrEmpty(statusFile) && File.Exists(statusFile))
        {
            try
            {
                string text = File.ReadAllText(statusFile, Encoding.UTF8).Trim();
                if (!string.IsNullOrEmpty(text)) statusText = text;
            }
            catch { }
        }
        if (!string.IsNullOrEmpty(captureDir) && totalFrames > 0)
        {
            int sec = (int)uptime.Elapsed.TotalSeconds;
            if (sec != lastSaveSec && (captureSavedCount == 0 || (captureSavedCount < 10 && sec % 2 == 0)))
            {
                lastSaveSec = sec;
                SaveSelfCapture();
            }
        }
        Invalidate();
    }

    void OnAnimTick(object sender, EventArgs e)
    {
        ReadCursorEvents();
        if (!hasCursor) return;

        double nowMs = uptime.Elapsed.TotalMilliseconds;
        double progress = moveDurationMs <= 1 ? 1.0 : Math.Min(1.0, Math.Max(0.0, (nowMs - moveStartMs) / moveDurationMs));
        double eased = 1.0 - Math.Pow(1.0 - progress, 3.0);
        curX = startX + (targetX - startX) * eased;
        curY = startY + (targetY - startY) * eased;

        if (trail.Count == 0 || Math.Abs(trail[trail.Count - 1].X - curX) + Math.Abs(trail[trail.Count - 1].Y - curY) > 1.5)
        {
            trail.Add(new TrailPoint { X = curX, Y = curY, TimeMs = nowMs });
        }
        while (trail.Count > 0 && (nowMs - trail[0].TimeMs > 2000 || trail.Count > 90))
        {
            trail.RemoveAt(0);
        }
        Invalidate();
    }

    void ReadCursorEvents()
    {
        if (string.IsNullOrEmpty(cursorFile) || !File.Exists(cursorFile)) return;
        try
        {
            using (var fs = new FileStream(cursorFile, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
            {
                if (fs.Length <= lastCursorByteOffset) return;
                fs.Seek(lastCursorByteOffset, SeekOrigin.Begin);
                using (var sr = new StreamReader(fs, Encoding.UTF8))
                {
                    string chunk = sr.ReadToEnd();
                    lastCursorByteOffset = fs.Position;
                    string[] lines = chunk.Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries);
                    foreach (string rawLine in lines)
                    {
                        string[] parts = rawLine.Split(new[] { '|' }, 4);
                        if (parts.Length < 3) continue;
                        string kind = parts[0];
                        double px, py;
                        if (!double.TryParse(parts[1], out px) || !double.TryParse(parts[2], out py)) continue;
                        string label = parts.Length >= 4 ? parts[3] : "";
                        double nowMs = uptime.Elapsed.TotalMilliseconds;
                        if (!hasCursor)
                        {
                            hasCursor = true;
                            curX = px;
                            curY = py;
                            startX = px;
                            startY = py;
                        }
                        else
                        {
                            startX = curX;
                            startY = curY;
                        }
                        targetX = px;
                        targetY = py;
                        moveStartMs = nowMs;
                        double dist = Math.Sqrt(Math.Pow(targetX - startX, 2) + Math.Pow(targetY - startY, 2));
                        moveDurationMs = Math.Max(160, Math.Min(500, dist * 0.55));
                        if (kind == "click")
                        {
                            clickRippleMs = nowMs;
                            clickRippleX = px;
                            clickRippleY = py;
                        }
                        if (!string.IsNullOrEmpty(label)) cursorLabel = label;
                    }
                }
            }
        }
        catch { }
    }

    void SaveSelfCapture()
    {
        try
        {
            if (!IsHandleCreated || ClientSize.Width <= 0 || ClientSize.Height <= 0) return;
            captureSavedCount++;
            string fileName = Path.Combine(captureDir, string.Format("preview_{0:00}.png", captureSavedCount));
            using (var bmp = new Bitmap(Width, Height, PixelFormat.Format32bppArgb))
            {
                using (var gfx = Graphics.FromImage(bmp))
                {
                    IntPtr hdc = gfx.GetHdc();
                    try { PrintWindow(Handle, hdc, PW_RENDERFULLCONTENT); }
                    finally { gfx.ReleaseHdc(hdc); }
                }
                bmp.Save(fileName, ImageFormat.Png);
            }
            if (string.IsNullOrEmpty(firstCapturePath)) firstCapturePath = fileName;
            lastCapturePath = fileName;
        }
        catch { }
    }

    static string GetDesktopName(IntPtr handle)
    {
        int needed;
        var sb = new StringBuilder(256);
        return GetUserObjectInformation(handle, 2, sb, sb.Capacity * 2, out needed) ? sb.ToString() : "?";
    }

    void CaptureLoop()
    {
        IntPtr deskHandle = OpenDesktop(desktopName, 0, false, 0x01FF);
        if (deskHandle == IntPtr.Zero)
        {
            statusText = "无法打开桌面";
            return;
        }
        try
        {
            if (!SetThreadDesktop(deskHandle))
            {
                statusText = "线程绑定桌面失败";
                return;
            }
            if (GetDesktopName(GetThreadDesktop(GetCurrentThreadId())) != desktopName)
            {
                statusText = "桌面校验失败";
                return;
            }

            var fpsClock = Stopwatch.StartNew();
            int fpsFrames = 0;

            while (!stopping)
            {
                var loopClock = Stopwatch.StartNew();
                var windows = new List<WindowItem>();
                EnumWindows(delegate(IntPtr hwnd, IntPtr lParam)
                {
                    if (!IsWindowVisible(hwnd) || IsIconic(hwnd)) return true;
                    int exStyle = GetWindowLong(hwnd, GWL_EXSTYLE);
                    var classBuf = new StringBuilder(256);
                    GetClassName(hwnd, classBuf, classBuf.Capacity);
                    string className = classBuf.ToString();
                    if (className == "UAC_InputIndicatorOverlayWnd" || className == "UAC Input Indicator" || className.StartsWith("Cua.AgentCursorOverlay"))
                        return true;
                    if ((exStyle & WS_EX_TOOLWINDOW) != 0 && className == "tooltips_class32")
                        return true;
                    Rect rect;
                    if (!GetWindowRect(hwnd, out rect)) return true;
                    int winW = rect.Right - rect.Left;
                    int winH = rect.Bottom - rect.Top;
                    if (winW < 80 || winH < 60) return true;
                    var titleBuf = new StringBuilder(512);
                    GetWindowText(hwnd, titleBuf, titleBuf.Capacity);
                    windows.Add(new WindowItem { Hwnd = hwnd, Rect = rect, Width = winW, Height = winH, Title = titleBuf.ToString(), ClassName = className });
                    return true;
                }, IntPtr.Zero);

                if (windows.Count > 0)
                {
                    int minX = int.MaxValue, minY = int.MaxValue, maxX = int.MinValue, maxY = int.MinValue;
                    foreach (var item in windows)
                    {
                        if (item.Rect.Left < minX) minX = item.Rect.Left;
                        if (item.Rect.Top < minY) minY = item.Rect.Top;
                        if (item.Rect.Right > maxX) maxX = item.Rect.Right;
                        if (item.Rect.Bottom > maxY) maxY = item.Rect.Bottom;
                    }
                    int canvasW = Math.Max(320, Math.Min(1920, maxX - minX));
                    int canvasH = Math.Max(200, Math.Min(1200, maxY - minY));
                    var composed = new Bitmap(canvasW, canvasH, PixelFormat.Format32bppPArgb);
                    using (var gfx = Graphics.FromImage(composed))
                    {
                        gfx.Clear(Color.FromArgb(24, 28, 36));
                        for (int idx = windows.Count - 1; idx >= 0; idx--)
                        {
                            var win = windows[idx];
                            using (var winBmp = new Bitmap(win.Width, win.Height, PixelFormat.Format32bppPArgb))
                            {
                                bool rendered;
                                using (var wg = Graphics.FromImage(winBmp))
                                {
                                    IntPtr hdc = wg.GetHdc();
                                    try
                                    {
                                        rendered = PrintWindow(win.Hwnd, hdc, PW_RENDERFULLCONTENT);
                                        if (!rendered) rendered = PrintWindow(win.Hwnd, hdc, 0);
                                    }
                                    finally { wg.ReleaseHdc(hdc); }
                                }
                                if (rendered)
                                    gfx.DrawImageUnscaled(winBmp, win.Rect.Left - minX, win.Rect.Top - minY);
                            }
                        }
                    }

                    string sig = ComputeQuickSignature(composed);
                    if (sig != lastFrameSig) { lastFrameSig = sig; distinctFrames++; }

                    string topTitle = windows[0].Title;
                    if (string.IsNullOrEmpty(topTitle)) topTitle = windows[0].ClassName;

                    lock (frameLock)
                    {
                        if (latestFrame != null) latestFrame.Dispose();
                        latestFrame = composed;
                        canvasMinX = minX;
                        canvasMinY = minY;
                        canvasWidth = canvasW;
                        canvasHeight = canvasH;
                        activeTitle = topTitle;
                        totalFrames++;
                    }
                    fpsFrames++;
                    if (fpsClock.ElapsedMilliseconds >= 1000)
                    {
                        measuredFps = fpsFrames * 1000.0 / fpsClock.ElapsedMilliseconds;
                        fpsFrames = 0;
                        fpsClock.Restart();
                    }
                }

                int sleepMs = 140 - (int)loopClock.ElapsedMilliseconds;
                if (sleepMs > 10) Thread.Sleep(sleepMs);
            }
        }
        catch (Exception ex)
        {
            statusText = ex.Message;
        }
        finally
        {
            CloseDesktop(deskHandle);
        }
    }

    static string ComputeQuickSignature(Bitmap bmp)
    {
        var sb = new StringBuilder();
        sb.Append(bmp.Width).Append('x').Append(bmp.Height).Append(':');
        int stepX = Math.Max(1, bmp.Width / 8);
        int stepY = Math.Max(1, bmp.Height / 6);
        long hash = 17;
        for (int py = stepY / 2; py < bmp.Height; py += stepY)
        {
            for (int px = stepX / 2; px < bmp.Width; px += stepX)
            {
                hash = hash * 31 + bmp.GetPixel(px, py).ToArgb();
            }
        }
        sb.Append(hash.ToString("X"));
        return sb.ToString();
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        base.OnPaint(e);
        var gfx = e.Graphics;
        gfx.Clear(Color.FromArgb(18, 22, 28));
        int viewH = Math.Max(1, ClientSize.Height - StatusHeight);
        int drawX = 0, drawY = 0, drawW = ClientSize.Width, drawH = viewH;
        int localMinX = 0, localMinY = 0, localW = 1280, localH = 800;
        bool drewFrame = false;

        lock (frameLock)
        {
            if (latestFrame != null)
            {
                double scale = Math.Min((double)ClientSize.Width / latestFrame.Width, (double)viewH / latestFrame.Height);
                drawW = Math.Max(1, (int)(latestFrame.Width * scale));
                drawH = Math.Max(1, (int)(latestFrame.Height * scale));
                drawX = (ClientSize.Width - drawW) / 2;
                drawY = (viewH - drawH) / 2;
                localMinX = canvasMinX;
                localMinY = canvasMinY;
                localW = canvasWidth;
                localH = canvasHeight;
                drewFrame = true;
                gfx.InterpolationMode = InterpolationMode.HighQualityBilinear;
                gfx.DrawImage(latestFrame, new Rectangle(drawX, drawY, drawW, drawH));
            }
            else
            {
                using (var brush = new SolidBrush(Color.FromArgb(180, 190, 205)))
                using (var font = new Font("Microsoft YaHei UI", 10f))
                {
                    var sf = new StringFormat { Alignment = StringAlignment.Center, LineAlignment = StringAlignment.Center };
                    gfx.DrawString("正在等待隔离桌面画面...", font, brush, new RectangleF(0, 0, ClientSize.Width, viewH), sf);
                }
            }
        }

        if (drewFrame && hasCursor && localW > 0 && localH > 0)
        {
            double sx = (double)drawW / localW;
            double sy = (double)drawH / localH;
            double nowMs = uptime.Elapsed.TotalMilliseconds;
            gfx.SmoothingMode = SmoothingMode.AntiAlias;

            for (int idx = 1; idx < trail.Count; idx++)
            {
                var prev = trail[idx - 1];
                var curr = trail[idx];
                double age = nowMs - curr.TimeMs;
                int alpha = (int)Math.Max(0, Math.Min(220, (1.0 - age / 2000.0) * 220.0));
                if (alpha <= 4) continue;
                float thickness = (float)Math.Max(1.5, 4.0 * (1.0 - age / 2000.0));
                float x0 = (float)(drawX + (prev.X - localMinX) * sx);
                float y0 = (float)(drawY + (prev.Y - localMinY) * sy);
                float x1 = (float)(drawX + (curr.X - localMinX) * sx);
                float y1 = (float)(drawY + (curr.Y - localMinY) * sy);
                using (var pen = new Pen(Color.FromArgb(alpha, 56, 211, 159), thickness))
                {
                    pen.StartCap = LineCap.Round;
                    pen.EndCap = LineCap.Round;
                    gfx.DrawLine(pen, x0, y0, x1, y1);
                }
            }

            double rippleAge = nowMs - clickRippleMs;
            if (rippleAge >= 0 && rippleAge < 850)
            {
                double ratio = rippleAge / 850.0;
                float rx = (float)(drawX + (clickRippleX - localMinX) * sx);
                float ry = (float)(drawY + (clickRippleY - localMinY) * sy);
                float rad = (float)(6.0 + ratio * 24.0);
                int rAlpha = (int)((1.0 - ratio) * 230.0);
                using (var rPen = new Pen(Color.FromArgb(rAlpha, 255, 168, 52), 2.5f))
                {
                    gfx.DrawEllipse(rPen, rx - rad, ry - rad, rad * 2, rad * 2);
                }
            }

            float cx = (float)(drawX + (curX - localMinX) * sx);
            float cy = (float)(drawY + (curY - localMinY) * sy);
            var arrow = new[]
            {
                new PointF(cx, cy),
                new PointF(cx, cy + 16),
                new PointF(cx + 4.5f, cy + 12),
                new PointF(cx + 8f, cy + 19),
                new PointF(cx + 11f, cy + 17.5f),
                new PointF(cx + 7.5f, cy + 10.5f),
                new PointF(cx + 12.5f, cy + 10.5f)
            };
            using (var halo = new SolidBrush(Color.FromArgb(95, 56, 211, 159)))
                gfx.FillEllipse(halo, cx - 9, cy - 9, 18, 18);
            using (var fill = new SolidBrush(Color.White))
            using (var edge = new Pen(Color.FromArgb(240, 20, 26, 36), 1.6f))
            {
                gfx.FillPolygon(fill, arrow);
                gfx.DrawPolygon(edge, arrow);
            }
            if (!string.IsNullOrEmpty(cursorLabel))
            {
                using (var font = new Font("Microsoft YaHei UI", 7.8f, FontStyle.Bold))
                {
                    var sz = gfx.MeasureString(cursorLabel, font);
                    float bx = Math.Min(ClientSize.Width - sz.Width - 12, cx + 15);
                    float by = Math.Max(4, Math.Min(viewH - sz.Height - 6, cy + 12));
                    var badge = new RectangleF(bx, by, sz.Width + 8, sz.Height + 2);
                    using (var bBg = new SolidBrush(Color.FromArgb(220, 22, 30, 42)))
                    using (var bEdge = new Pen(Color.FromArgb(200, 56, 211, 159), 1f))
                    using (var bFg = new SolidBrush(Color.FromArgb(240, 248, 252)))
                    {
                        gfx.FillRectangle(bBg, badge);
                        gfx.DrawRectangle(bEdge, badge.X, badge.Y, badge.Width, badge.Height);
                        gfx.DrawString(cursorLabel, font, bFg, bx + 4, by + 1);
                    }
                }
            }
        }

        var barRect = new Rectangle(0, viewH, ClientSize.Width, StatusHeight);
        using (var bg = new SolidBrush(Color.FromArgb(28, 34, 44)))
        using (var fg = new SolidBrush(Color.FromArgb(228, 234, 242)))
        using (var accent = new SolidBrush(Color.FromArgb(72, 199, 142)))
        using (var font = new Font("Microsoft YaHei UI", 8.5f))
        {
            gfx.FillRectangle(bg, barRect);
            gfx.FillEllipse(accent, 10, viewH + 10, 8, 8);
            string line = string.Format("{0}  |  {1}  |  {2:0.0} fps  |  {3} 帧", statusText, activeTitle, measuredFps, totalFrames);
            var sf = new StringFormat { Trimming = StringTrimming.EllipsisCharacter, FormatFlags = StringFormatFlags.NoWrap, LineAlignment = StringAlignment.Center };
            gfx.DrawString(line, font, fg, new RectangleF(24, viewH, Math.Max(10, ClientSize.Width - 32), StatusHeight), sf);
        }
    }

    class TrailPoint
    {
        public double X;
        public double Y;
        public double TimeMs;
    }

    class WindowItem
    {
        public IntPtr Hwnd;
        public Rect Rect;
        public int Width;
        public int Height;
        public string Title;
        public string ClassName;
    }

    [STAThread]
    static int Main(string[] args)
    {
        string desk = null;
        string statusFile = null;
        string captureDir = null;
        string stopFile = null;
        string cursorFile = null;
        int parentPid = 0;
        int maxSeconds = 0;
        int width = 640;
        int height = 410;

        for (int idx = 0; idx < args.Length; idx++)
        {
            if (args[idx] == "--attach" && idx + 1 < args.Length) desk = args[++idx];
            else if (args[idx] == "--status-file" && idx + 1 < args.Length) statusFile = args[++idx];
            else if (args[idx] == "--self-capture" && idx + 1 < args.Length) captureDir = args[++idx];
            else if (args[idx] == "--stop-file" && idx + 1 < args.Length) stopFile = args[++idx];
            else if (args[idx] == "--cursor-file" && idx + 1 < args.Length) cursorFile = args[++idx];
            else if (args[idx] == "--parent-pid" && idx + 1 < args.Length) int.TryParse(args[++idx], out parentPid);
            else if (args[idx] == "--max-seconds" && idx + 1 < args.Length) int.TryParse(args[++idx], out maxSeconds);
            else if (args[idx] == "--width" && idx + 1 < args.Length) int.TryParse(args[++idx], out width);
            else if (args[idx] == "--height" && idx + 1 < args.Length) int.TryParse(args[++idx], out height);
        }

        if (string.IsNullOrEmpty(desk)) return 2;
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Application.Run(new PreviewForm(desk, statusFile, captureDir, stopFile, cursorFile, parentPid, maxSeconds, width, height));
        return 0;
    }
}
