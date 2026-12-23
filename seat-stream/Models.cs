using System;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Text;

namespace SeatStream
{
    internal sealed class StreamConfig
    {
        public string Source = "screen";
        public string DesktopName = "";
        public string Host = "127.0.0.1";
        public int Port = 18920;
        public int Fps = 8;
        public int Quality = 75;
        public int MaxWidth = 1280;
        public string Token = "";
        public string StateFile = "";
        public string StopFile = "";
        public string CursorFile = "";
        public string LogFile = "";
        public int MaxSeconds = 0;
        public int ParentPid = 0;
    }

    internal sealed class FrameSnapshot
    {
        public long Sequence;
        public byte[] JpegBytes;
        public int SourceWidth;
        public int SourceHeight;
        public int OutputWidth;
        public int OutputHeight;
        public long CapturedAtUnixMs;
    }

    internal sealed class StreamEvent
    {
        public long Seq;
        public string Kind;
        public double X;
        public double Y;
        public string Label;
        public long TimeUnixMs;

        public string ToJson()
        {
            var sb = new StringBuilder(160);
            sb.Append("{\"seq\":").Append(Seq);
            sb.Append(",\"kind\":").Append(JsonUtil.Quote(Kind ?? "note"));
            sb.Append(",\"x\":").Append(X.ToString("0.##", System.Globalization.CultureInfo.InvariantCulture));
            sb.Append(",\"y\":").Append(Y.ToString("0.##", System.Globalization.CultureInfo.InvariantCulture));
            sb.Append(",\"label\":").Append(JsonUtil.Quote(Label ?? ""));
            sb.Append(",\"ts\":").Append(TimeUnixMs);
            sb.Append('}');
            return sb.ToString();
        }
    }

    internal static class JsonUtil
    {
        public static string Quote(string value)
        {
            if (value == null) return "\"\"";
            var sb = new StringBuilder(value.Length + 2);
            sb.Append('"');
            for (int i = 0; i < value.Length; i++)
            {
                char c = value[i];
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
                        if (c < 0x20)
                            sb.Append("\\u").Append(((int)c).ToString("x4"));
                        else
                            sb.Append(c);
                        break;
                }
            }
            sb.Append('"');
            return sb.ToString();
        }

        public static string ExtractString(string json, string key)
        {
            if (string.IsNullOrEmpty(json)) return null;
            string pattern = "\"" + key + "\"";
            int idx = json.IndexOf(pattern, StringComparison.Ordinal);
            if (idx < 0) return null;
            idx = json.IndexOf(':', idx + pattern.Length);
            if (idx < 0) return null;
            idx++;
            while (idx < json.Length && char.IsWhiteSpace(json[idx])) idx++;
            if (idx >= json.Length || json[idx] != '"') return null;
            idx++;
            var sb = new StringBuilder();
            while (idx < json.Length)
            {
                char c = json[idx++];
                if (c == '\\' && idx < json.Length)
                {
                    char esc = json[idx++];
                    switch (esc)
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
                        default: sb.Append(esc); break;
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

        public static bool TryExtractDouble(string json, string key, out double result)
        {
            result = 0;
            if (string.IsNullOrEmpty(json)) return false;
            string pattern = "\"" + key + "\"";
            int idx = json.IndexOf(pattern, StringComparison.Ordinal);
            if (idx < 0) return false;
            idx = json.IndexOf(':', idx + pattern.Length);
            if (idx < 0) return false;
            idx++;
            while (idx < json.Length && char.IsWhiteSpace(json[idx])) idx++;
            int start = idx;
            while (idx < json.Length && (char.IsDigit(json[idx]) || json[idx] == '-' || json[idx] == '+' || json[idx] == '.' || json[idx] == 'e' || json[idx] == 'E'))
            {
                idx++;
            }
            if (idx == start) return false;
            return double.TryParse(json.Substring(start, idx - start), System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture, out result);
        }
    }

    internal static class TimeUtil
    {
        private static readonly DateTime Epoch = new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc);
        public static long NowUnixMs()
        {
            return (long)(DateTime.UtcNow - Epoch).TotalMilliseconds;
        }
    }

    internal static class ImageEncoder
    {
        private static readonly ImageCodecInfo JpegCodec = FindJpegCodec();

        private static ImageCodecInfo FindJpegCodec()
        {
            ImageCodecInfo[] codecs = ImageCodecInfo.GetImageEncoders();
            foreach (var c in codecs)
            {
                if (c.FormatID == ImageFormat.Jpeg.Guid) return c;
            }
            return null;
        }

        public static byte[] EncodeJpeg(Bitmap bitmap, int quality)
        {
            int q = Math.Max(20, Math.Min(95, quality));
            using (var ms = new MemoryStream(64 * 1024))
            {
                if (JpegCodec != null)
                {
                    using (var ep = new EncoderParameters(1))
                    {
                        ep.Param[0] = new EncoderParameter(System.Drawing.Imaging.Encoder.Quality, (long)q);
                        bitmap.Save(ms, JpegCodec, ep);
                    }
                }
                else
                {
                    bitmap.Save(ms, ImageFormat.Jpeg);
                }
                return ms.ToArray();
            }
        }
    }

    internal sealed class Logger
    {
        private readonly string _path;
        private readonly object _sync = new object();
        private static readonly Encoding Utf8NoBom = new UTF8Encoding(false);

        public Logger(string path)
        {
            _path = path;
        }

        public void Info(string message)
        {
            if (string.IsNullOrEmpty(_path)) return;
            string line = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss.fff") + " " + message + Environment.NewLine;
            lock (_sync)
            {
                try
                {
                    string dir = Path.GetDirectoryName(_path);
                    if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir)) Directory.CreateDirectory(dir);
                    File.AppendAllText(_path, line, Utf8NoBom);
                }
                catch
                {
                }
            }
        }
    }
}
