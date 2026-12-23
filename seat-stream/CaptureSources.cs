using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
using System.Text;

namespace SeatStream
{
    internal interface IFrameSource : IDisposable
    {
        string Kind { get; }
        string Description { get; }
        bool TryCapture(int maxWidth, int quality, out FrameSnapshot frame, out string error);
        bool TryGetCursor(out int x, out int y);
    }

    internal static class NativeGdi
    {
        public const int SM_CXSCREEN = 0;
        public const int SM_CYSCREEN = 1;
        public const int SM_XVIRTUALSCREEN = 76;
        public const int SM_YVIRTUALSCREEN = 77;
        public const int SM_CXVIRTUALSCREEN = 78;
        public const int SM_CYVIRTUALSCREEN = 79;
        public const int SRCCOPY = 0x00CC0020;
        public const int CAPTUREBLT = 0x40000000;
        public const uint PW_RENDERFULLCONTENT = 0x00000002;
        public const uint DESKTOP_READOBJECTS = 0x0001;
        public const uint DESKTOP_ENUMERATE = 0x0040;
        public const int GWL_EXSTYLE = -20;
        public const int WS_EX_TOOLWINDOW = 0x00000080;

        [StructLayout(LayoutKind.Sequential)]
        public struct POINT
        {
            public int X;
            public int Y;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct RECT
        {
            public int Left;
            public int Top;
            public int Right;
            public int Bottom;
        }

        public delegate bool EnumWindowProc(IntPtr hwnd, IntPtr lParam);

        [DllImport("user32.dll")]
        public static extern bool SetProcessDPIAware();

        [DllImport("user32.dll")]
        public static extern int GetSystemMetrics(int nIndex);

        [DllImport("user32.dll")]
        public static extern IntPtr GetDC(IntPtr hWnd);

        [DllImport("user32.dll")]
        public static extern int ReleaseDC(IntPtr hWnd, IntPtr hDC);

        [DllImport("gdi32.dll")]
        public static extern IntPtr CreateCompatibleDC(IntPtr hdc);

        [DllImport("gdi32.dll")]
        public static extern bool DeleteDC(IntPtr hdc);

        [DllImport("gdi32.dll")]
        public static extern IntPtr CreateCompatibleBitmap(IntPtr hdc, int nWidth, int nHeight);

        [DllImport("gdi32.dll")]
        public static extern IntPtr SelectObject(IntPtr hdc, IntPtr hObject);

        [DllImport("gdi32.dll")]
        public static extern bool DeleteObject(IntPtr hObject);

        [DllImport("gdi32.dll", SetLastError = true)]
        public static extern bool BitBlt(
            IntPtr hdcDest, int nXDest, int nYDest, int nWidth, int nHeight,
            IntPtr hdcSrc, int nXSrc, int nYSrc, int dwRop);

        [DllImport("user32.dll")]
        public static extern bool GetCursorPos(out POINT lpPoint);

        [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr OpenDesktop(string lpszDesktop, uint dwFlags, bool fInherit, uint dwDesiredAccess);

        [DllImport("user32.dll", SetLastError = true)]
        public static extern bool SetThreadDesktop(IntPtr hDesktop);

        [DllImport("user32.dll")]
        public static extern bool CloseDesktop(IntPtr hDesktop);

        [DllImport("user32.dll")]
        public static extern bool EnumWindows(EnumWindowProc lpEnumFunc, IntPtr lParam);

        [DllImport("user32.dll")]
        public static extern bool IsWindowVisible(IntPtr hwnd);

        [DllImport("user32.dll")]
        public static extern bool IsIconic(IntPtr hwnd);

        [DllImport("user32.dll")]
        public static extern bool GetWindowRect(IntPtr hwnd, out RECT rect);

        [DllImport("user32.dll")]
        public static extern int GetWindowLong(IntPtr hwnd, int index);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        public static extern int GetClassName(IntPtr hwnd, StringBuilder buffer, int maxCount);

        [DllImport("user32.dll")]
        public static extern bool PrintWindow(IntPtr hwnd, IntPtr hdcBlt, uint flags);
    }

    internal sealed class ScreenBitBltSource : IFrameSource
    {
        private Bitmap _rawBitmap;
        private Bitmap _scaledBitmap;
        private int _rawW;
        private int _rawH;
        private int _scaledW;
        private int _scaledH;
        private long _seq;

        public string Kind { get { return "screen"; } }
        public string Description { get { return "GDI BitBlt primary session desktop"; } }

        public bool TryGetCursor(out int x, out int y)
        {
            NativeGdi.POINT pt;
            if (NativeGdi.GetCursorPos(out pt))
            {
                x = pt.X;
                y = pt.Y;
                return true;
            }
            x = 0;
            y = 0;
            return false;
        }

        public bool TryCapture(int maxWidth, int quality, out FrameSnapshot frame, out string error)
        {
            frame = null;
            error = null;

            int srcW = NativeGdi.GetSystemMetrics(NativeGdi.SM_CXSCREEN);
            int srcH = NativeGdi.GetSystemMetrics(NativeGdi.SM_CYSCREEN);
            if (srcW <= 0 || srcH <= 0)
            {
                error = "Invalid screen dimensions " + srcW + "x" + srcH;
                return false;
            }

            EnsureBitmap(ref _rawBitmap, ref _rawW, ref _rawH, srcW, srcH);

            IntPtr screenDc = NativeGdi.GetDC(IntPtr.Zero);
            if (screenDc == IntPtr.Zero)
            {
                error = "GetDC(NULL) returned zero";
                return false;
            }

            try
            {
                using (var gfx = Graphics.FromImage(_rawBitmap))
                {
                    IntPtr destDc = gfx.GetHdc();
                    try
                    {
                        bool ok = NativeGdi.BitBlt(destDc, 0, 0, srcW, srcH, screenDc, 0, 0, NativeGdi.SRCCOPY | NativeGdi.CAPTUREBLT);
                        if (!ok)
                        {
                            int err = Marshal.GetLastWin32Error();
                            ok = NativeGdi.BitBlt(destDc, 0, 0, srcW, srcH, screenDc, 0, 0, NativeGdi.SRCCOPY);
                            if (!ok)
                            {
                                error = "BitBlt failed win32=" + err + "/" + Marshal.GetLastWin32Error();
                                return false;
                            }
                        }
                    }
                    finally
                    {
                        gfx.ReleaseHdc(destDc);
                    }
                }
            }
            finally
            {
                NativeGdi.ReleaseDC(IntPtr.Zero, screenDc);
            }

            Bitmap target = _rawBitmap;
            int outW = srcW;
            int outH = srcH;
            if (maxWidth > 0 && srcW > maxWidth)
            {
                outW = maxWidth;
                outH = Math.Max(1, (int)Math.Round(srcH * (maxWidth / (double)srcW)));
                EnsureBitmap(ref _scaledBitmap, ref _scaledW, ref _scaledH, outW, outH);
                using (var sg = Graphics.FromImage(_scaledBitmap))
                {
                    sg.InterpolationMode = InterpolationMode.Bilinear;
                    sg.CompositingMode = CompositingMode.SourceCopy;
                    sg.DrawImage(_rawBitmap, 0, 0, outW, outH);
                }
                target = _scaledBitmap;
            }

            byte[] jpeg = ImageEncoder.EncodeJpeg(target, quality);
            frame = new FrameSnapshot
            {
                Sequence = System.Threading.Interlocked.Increment(ref _seq),
                JpegBytes = jpeg,
                SourceWidth = srcW,
                SourceHeight = srcH,
                OutputWidth = outW,
                OutputHeight = outH,
                CapturedAtUnixMs = TimeUtil.NowUnixMs()
            };
            return true;
        }

        private static void EnsureBitmap(ref Bitmap bmp, ref int curW, ref int curH, int w, int h)
        {
            if (bmp == null || curW != w || curH != h)
            {
                if (bmp != null) bmp.Dispose();
                bmp = new Bitmap(w, h, PixelFormat.Format24bppRgb);
                curW = w;
                curH = h;
            }
        }

        public void Dispose()
        {
            if (_rawBitmap != null) { _rawBitmap.Dispose(); _rawBitmap = null; }
            if (_scaledBitmap != null) { _scaledBitmap.Dispose(); _scaledBitmap = null; }
        }
    }

    internal sealed class IsolatedDesktopSource : IFrameSource
    {
        private readonly string _desktopName;
        private IntPtr _desktopHandle = IntPtr.Zero;
        private bool _attached;
        private Bitmap _canvas;
        private int _canvasW;
        private int _canvasH;
        private long _seq;

        public IsolatedDesktopSource(string desktopName)
        {
            _desktopName = desktopName;
        }

        public string Kind { get { return "desktop"; } }
        public string Description { get { return "Win32 isolated desktop PrintWindow (" + _desktopName + ")"; } }

        public bool TryGetCursor(out int x, out int y)
        {
            x = 0;
            y = 0;
            return false;
        }

        private bool EnsureAttached(out string error)
        {
            error = null;
            if (_attached) return true;
            if (string.IsNullOrEmpty(_desktopName))
            {
                error = "Desktop name is required for --source desktop";
                return false;
            }
            _desktopHandle = NativeGdi.OpenDesktop(_desktopName, 0, false, NativeGdi.DESKTOP_READOBJECTS | NativeGdi.DESKTOP_ENUMERATE);
            if (_desktopHandle == IntPtr.Zero)
            {
                error = "OpenDesktop failed win32=" + Marshal.GetLastWin32Error();
                return false;
            }
            if (!NativeGdi.SetThreadDesktop(_desktopHandle))
            {
                error = "SetThreadDesktop failed win32=" + Marshal.GetLastWin32Error();
                NativeGdi.CloseDesktop(_desktopHandle);
                _desktopHandle = IntPtr.Zero;
                return false;
            }
            _attached = true;
            return true;
        }

        private struct WinItem
        {
            public IntPtr Hwnd;
            public NativeGdi.RECT Rect;
        }

        public bool TryCapture(int maxWidth, int quality, out FrameSnapshot frame, out string error)
        {
            frame = null;
            if (!EnsureAttached(out error)) return false;

            var windows = new List<WinItem>();
            NativeGdi.EnumWindows((hwnd, lParam) =>
            {
                if (!NativeGdi.IsWindowVisible(hwnd) || NativeGdi.IsIconic(hwnd)) return true;
                int ex = NativeGdi.GetWindowLong(hwnd, NativeGdi.GWL_EXSTYLE);
                if ((ex & NativeGdi.WS_EX_TOOLWINDOW) != 0) return true;
                var cls = new StringBuilder(64);
                NativeGdi.GetClassName(hwnd, cls, cls.Capacity);
                string cname = cls.ToString();
                if (cname == "Shell_TrayWnd" || cname == "Progman" || cname == "WorkerW") return true;
                NativeGdi.RECT r;
                if (!NativeGdi.GetWindowRect(hwnd, out r)) return true;
                int w = r.Right - r.Left;
                int h = r.Bottom - r.Top;
                if (w < 40 || h < 30 || w > 4096 || h > 4096) return true;
                windows.Add(new WinItem { Hwnd = hwnd, Rect = r });
                return true;
            }, IntPtr.Zero);

            int srcW = NativeGdi.GetSystemMetrics(NativeGdi.SM_CXSCREEN);
            int srcH = NativeGdi.GetSystemMetrics(NativeGdi.SM_CYSCREEN);
            if (srcW <= 0 || srcH <= 0) { srcW = 1280; srcH = 720; }

            int outW = (maxWidth > 0 && srcW > maxWidth) ? maxWidth : srcW;
            int outH = Math.Max(1, (int)Math.Round(srcH * (outW / (double)srcW)));
            double scale = outW / (double)srcW;

            if (_canvas == null || _canvasW != outW || _canvasH != outH)
            {
                if (_canvas != null) _canvas.Dispose();
                _canvas = new Bitmap(outW, outH, PixelFormat.Format24bppRgb);
                _canvasW = outW;
                _canvasH = outH;
            }

            using (var gfx = Graphics.FromImage(_canvas))
            {
                gfx.Clear(Color.FromArgb(24, 28, 36));
                gfx.InterpolationMode = InterpolationMode.Bilinear;
                for (int i = windows.Count - 1; i >= 0; i--)
                {
                    var win = windows[i];
                    int ww = win.Rect.Right - win.Rect.Left;
                    int wh = win.Rect.Bottom - win.Rect.Top;
                    using (var wb = new Bitmap(ww, wh, PixelFormat.Format32bppArgb))
                    {
                        bool ok = false;
                        using (var wg = Graphics.FromImage(wb))
                        {
                            IntPtr hdc = wg.GetHdc();
                            try
                            {
                                ok = NativeGdi.PrintWindow(win.Hwnd, hdc, NativeGdi.PW_RENDERFULLCONTENT);
                                if (!ok) ok = NativeGdi.PrintWindow(win.Hwnd, hdc, 0);
                            }
                            finally
                            {
                                wg.ReleaseHdc(hdc);
                            }
                        }
                        if (ok)
                        {
                            float dx = (float)(win.Rect.Left * scale);
                            float dy = (float)(win.Rect.Top * scale);
                            float dw = (float)(ww * scale);
                            float dh = (float)(wh * scale);
                            gfx.DrawImage(wb, dx, dy, dw, dh);
                        }
                    }
                }
            }

            byte[] jpeg = ImageEncoder.EncodeJpeg(_canvas, quality);
            frame = new FrameSnapshot
            {
                Sequence = System.Threading.Interlocked.Increment(ref _seq),
                JpegBytes = jpeg,
                SourceWidth = srcW,
                SourceHeight = srcH,
                OutputWidth = outW,
                OutputHeight = outH,
                CapturedAtUnixMs = TimeUtil.NowUnixMs()
            };
            return true;
        }

        public void Dispose()
        {
            if (_canvas != null) { _canvas.Dispose(); _canvas = null; }
            if (_desktopHandle != IntPtr.Zero) { NativeGdi.CloseDesktop(_desktopHandle); _desktopHandle = IntPtr.Zero; }
        }
    }
}
