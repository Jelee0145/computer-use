using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;

namespace SeatStream
{
    internal sealed class FrameHub
    {
        private readonly object _sync = new object();
        private FrameSnapshot _latest;
        private long _capturedFrames;
        private double _fps;
        private string _lastError = "";

        public void Publish(FrameSnapshot frame)
        {
            lock (_sync)
            {
                _latest = frame;
                _capturedFrames++;
                _lastError = "";
                Monitor.PulseAll(_sync);
            }
        }

        public void SetMetrics(double fps, string lastError)
        {
            lock (_sync)
            {
                _fps = fps;
                if (lastError != null) _lastError = lastError;
            }
        }

        public void GetState(out FrameSnapshot latest, out long captured, out double fps, out string lastError)
        {
            lock (_sync)
            {
                latest = _latest;
                captured = _capturedFrames;
                fps = _fps;
                lastError = _lastError;
            }
        }

        public FrameSnapshot WaitNext(long lastSeq, int timeoutMs, Func<bool> shouldStop)
        {
            var deadline = DateTime.UtcNow.AddMilliseconds(Math.Max(50, timeoutMs));
            lock (_sync)
            {
                while ((_latest == null || _latest.Sequence <= lastSeq) && (shouldStop == null || !shouldStop()))
                {
                    int rem = (int)(deadline - DateTime.UtcNow).TotalMilliseconds;
                    if (rem <= 0) return null;
                    Monitor.Wait(_sync, Math.Min(rem, 500));
                }
                return _latest;
            }
        }

        public void WakeAll()
        {
            lock (_sync) Monitor.PulseAll(_sync);
        }
    }

    internal sealed class HttpStreamServer : IDisposable
    {
        private readonly StreamConfig _cfg;
        private readonly FrameHub _frames;
        private readonly EventBus _events;
        private readonly int _sessionId;
        private readonly Action _requestStop;
        private readonly Logger _log;
        private readonly string _sourceKind;
        private readonly Func<bool> _shouldStop;
        private TcpListener _listener;
        private Thread _acceptThread;
        private volatile bool _running;

        public int BoundPort { get; private set; }

        public HttpStreamServer(
            StreamConfig cfg,
            FrameHub frames,
            EventBus events,
            int sessionId,
            string sourceKind,
            Func<bool> shouldStop,
            Action requestStop,
            Logger log)
        {
            _cfg = cfg;
            _frames = frames;
            _events = events;
            _sessionId = sessionId;
            _sourceKind = sourceKind;
            _shouldStop = shouldStop;
            _requestStop = requestStop;
            _log = log;
        }

        public void Start()
        {
            _listener = new TcpListener(IPAddress.Loopback, _cfg.Port);
            _listener.Start(32);
            BoundPort = ((IPEndPoint)_listener.LocalEndpoint).Port;
            _running = true;
            _acceptThread = new Thread(AcceptLoop) { IsBackground = true, Name = "HttpAccept" };
            _acceptThread.Start();
            _log.Info("HTTP listening on http://127.0.0.1:" + BoundPort);
        }

        private void AcceptLoop()
        {
            while (_running && !_shouldStop())
            {
                try
                {
                    TcpClient client = _listener.AcceptTcpClient();
                    ThreadPool.QueueUserWorkItem(_ => HandleClient(client));
                }
                catch (SocketException)
                {
                    if (!_running || _shouldStop()) break;
                }
                catch (ObjectDisposedException)
                {
                    break;
                }
                catch (Exception ex)
                {
                    _log.Info("Accept error: " + ex.Message);
                }
            }
        }

        private void HandleClient(TcpClient client)
        {
            using (client)
            {
                client.NoDelay = true;
                client.ReceiveTimeout = 5000;
                client.SendTimeout = 10000;
                NetworkStream stream = client.GetStream();
                try
                {
                    string method, rawTarget, hostHeader, tokenHeader;
                    int contentLength;
                    if (!ReadRequestHead(stream, out method, out rawTarget, out hostHeader, out tokenHeader, out contentLength))
                        return;

                    if (!IsValidHost(hostHeader))
                    {
                        SendText(stream, 403, "Forbidden", "text/plain; charset=utf-8", "Invalid Host header");
                        return;
                    }

                    string path;
                    Dictionary<string, string> query;
                    ParseTarget(rawTarget, out path, out query);

                    string provided = null;
                    if (!string.IsNullOrEmpty(tokenHeader)) provided = tokenHeader;
                    else if (query.ContainsKey("token")) provided = query["token"];
                    if (!ConstantTimeEquals(provided, _cfg.Token))
                    {
                        SendText(stream, 403, "Forbidden", "text/plain; charset=utf-8", "Missing or invalid token");
                        return;
                    }

                    if (method == "GET" && path == "/")
                    {
                        bool compact = query.ContainsKey("compact") && (query["compact"] == "1" || query["compact"].Equals("true", StringComparison.OrdinalIgnoreCase));
                        bool bare = query.ContainsKey("bare") && (query["bare"] == "1" || query["bare"].Equals("true", StringComparison.OrdinalIgnoreCase));
                        string html = ViewerHtml.BuildPage(Uri.EscapeDataString(_cfg.Token), compact, bare);
                        SendText(stream, 200, "OK", "text/html; charset=utf-8", html);
                        return;
                    }

                    if (method == "GET" && path == "/api/state")
                    {
                        SendText(stream, 200, "OK", "application/json; charset=utf-8", BuildStateJson());
                        return;
                    }

                    if (method == "GET" && path == "/frame.jpg")
                    {
                        FrameSnapshot latest;
                        long cap;
                        double fps;
                        string err;
                        _frames.GetState(out latest, out cap, out fps, out err);
                        if (latest == null)
                        {
                            latest = _frames.WaitNext(0, 2000, _shouldStop);
                        }
                        if (latest == null || latest.JpegBytes == null)
                        {
                            SendText(stream, 503, "Service Unavailable", "text/plain; charset=utf-8", "No frame captured yet");
                            return;
                        }
                        SendBytes(stream, 200, "OK", "image/jpeg", latest.JpegBytes);
                        return;
                    }

                    if (method == "GET" && path == "/stream.mjpg")
                    {
                        ServeMjpeg(stream);
                        return;
                    }

                    if (method == "GET" && path == "/api/events")
                    {
                        long afterSeq = 0;
                        if (query.ContainsKey("after")) long.TryParse(query["after"], out afterSeq);
                        ServeSse(stream, afterSeq);
                        return;
                    }

                    if (method == "POST" && path == "/api/event")
                    {
                        string body = ReadBody(stream, contentLength, 16384);
                        string kind = JsonUtil.ExtractString(body, "kind") ?? "note";
                        double x, y;
                        JsonUtil.TryExtractDouble(body, "x", out x);
                        JsonUtil.TryExtractDouble(body, "y", out y);
                        string label = JsonUtil.ExtractString(body, "label") ?? "";
                        StreamEvent ev = _events.Publish(kind, x, y, label);
                        SendText(stream, 200, "OK", "application/json; charset=utf-8", ev.ToJson());
                        return;
                    }

                    if (method == "POST" && path == "/api/stop")
                    {
                        SendText(stream, 200, "OK", "application/json; charset=utf-8", "{\"stopping\":true}");
                        _requestStop();
                        return;
                    }

                    SendText(stream, 404, "Not Found", "text/plain; charset=utf-8", "Not found");
                }
                catch
                {
                }
            }
        }

        private bool IsValidHost(string hostHeader)
        {
            if (string.IsNullOrEmpty(hostHeader)) return true;
            string h = hostHeader.Trim().ToLowerInvariant();
            return h == "127.0.0.1:" + BoundPort ||
                   h == "localhost:" + BoundPort ||
                   h == "127.0.0.1" ||
                   h == "localhost";
        }

        private static bool ConstantTimeEquals(string a, string b)
        {
            if (a == null || b == null) return false;
            if (a.Length != b.Length) return false;
            int diff = 0;
            for (int i = 0; i < a.Length; i++) diff |= a[i] ^ b[i];
            return diff == 0;
        }

        private string BuildStateJson()
        {
            FrameSnapshot latest;
            long captured;
            double fps;
            string err;
            _frames.GetState(out latest, out captured, out fps, out err);
            bool hasCursor;
            int cx, cy;
            _events.GetCursor(out hasCursor, out cx, out cy);
            StreamEvent lastEv = _events.LastEvent;
            long age = latest != null ? Math.Max(0, TimeUtil.NowUnixMs() - latest.CapturedAtUnixMs) : -1;

            var sb = new StringBuilder(320);
            sb.Append("{\"source\":").Append(JsonUtil.Quote(_sourceKind));
            sb.Append(",\"sessionId\":").Append(_sessionId);
            sb.Append(",\"port\":").Append(BoundPort);
            sb.Append(",\"targetFps\":").Append(_cfg.Fps);
            sb.Append(",\"fps\":").Append(fps.ToString("0.00", System.Globalization.CultureInfo.InvariantCulture));
            sb.Append(",\"capturedFrames\":").Append(captured);
            sb.Append(",\"lastFrameAgeMs\":").Append(age);
            sb.Append(",\"sourceWidth\":").Append(latest != null ? latest.SourceWidth : 0);
            sb.Append(",\"sourceHeight\":").Append(latest != null ? latest.SourceHeight : 0);
            sb.Append(",\"outputWidth\":").Append(latest != null ? latest.OutputWidth : 0);
            sb.Append(",\"outputHeight\":").Append(latest != null ? latest.OutputHeight : 0);
            sb.Append(",\"lastFrameBytes\":").Append(latest != null && latest.JpegBytes != null ? latest.JpegBytes.Length : 0);
            sb.Append(",\"hasCursor\":").Append(hasCursor ? "true" : "false");
            sb.Append(",\"cursorX\":").Append(cx);
            sb.Append(",\"cursorY\":").Append(cy);
            sb.Append(",\"eventSeq\":").Append(_events.CurrentSeq);
            sb.Append(",\"lastEvent\":").Append(lastEv != null ? lastEv.ToJson() : "null");
            sb.Append(",\"lastError\":").Append(JsonUtil.Quote(err ?? ""));
            sb.Append('}');
            return sb.ToString();
        }

        private void ServeMjpeg(NetworkStream stream)
        {
            string boundary = "seatframe";
            string head =
                "HTTP/1.1 200 OK\r\n" +
                "Content-Type: multipart/x-mixed-replace; boundary=" + boundary + "\r\n" +
                "Cache-Control: no-store, no-cache, must-revalidate\r\n" +
                "X-Content-Type-Options: nosniff\r\n" +
                "Connection: close\r\n\r\n";
            byte[] headBytes = Encoding.ASCII.GetBytes(head);
            stream.Write(headBytes, 0, headBytes.Length);
            stream.Flush();

            long lastSeq = 0;
            while (_running && !_shouldStop())
            {
                FrameSnapshot frame = _frames.WaitNext(lastSeq, 2000, _shouldStop);
                if (frame == null) continue;
                lastSeq = frame.Sequence;
                byte[] jpg = frame.JpegBytes;
                if (jpg == null || jpg.Length == 0) continue;
                string partHead =
                    "--" + boundary + "\r\n" +
                    "Content-Type: image/jpeg\r\n" +
                    "Content-Length: " + jpg.Length + "\r\n\r\n";
                byte[] partBytes = Encoding.ASCII.GetBytes(partHead);
                stream.Write(partBytes, 0, partBytes.Length);
                stream.Write(jpg, 0, jpg.Length);
                stream.Write(new byte[] { 13, 10 }, 0, 2);
                stream.Flush();
            }
        }

        private void ServeSse(NetworkStream stream, long afterSeq)
        {
            string head =
                "HTTP/1.1 200 OK\r\n" +
                "Content-Type: text/event-stream; charset=utf-8\r\n" +
                "Cache-Control: no-store\r\n" +
                "X-Content-Type-Options: nosniff\r\n" +
                "Connection: close\r\n\r\n";
            byte[] headBytes = Encoding.ASCII.GetBytes(head);
            stream.Write(headBytes, 0, headBytes.Length);
            stream.Flush();

            long cursor = afterSeq > 0 ? afterSeq : Math.Max(0, _events.CurrentSeq - 20);
            while (_running && !_shouldStop())
            {
                List<StreamEvent> batch = _events.WaitAfter(cursor, 5000, _shouldStop);
                if (batch.Count == 0)
                {
                    byte[] ping = Encoding.ASCII.GetBytes(": ping\n\n");
                    stream.Write(ping, 0, ping.Length);
                    stream.Flush();
                    continue;
                }
                var sb = new StringBuilder();
                foreach (var ev in batch)
                {
                    sb.Append("id: ").Append(ev.Seq).Append('\n');
                    sb.Append("data: ").Append(ev.ToJson()).Append("\n\n");
                    cursor = ev.Seq;
                }
                byte[] data = Encoding.UTF8.GetBytes(sb.ToString());
                stream.Write(data, 0, data.Length);
                stream.Flush();
            }
        }

        private static bool ReadRequestHead(
            NetworkStream stream,
            out string method,
            out string target,
            out string hostHeader,
            out string tokenHeader,
            out int contentLength)
        {
            method = null;
            target = null;
            hostHeader = "";
            tokenHeader = "";
            contentLength = 0;

            var headerBuf = new MemoryStream(1024);
            int state = 0;
            while (headerBuf.Length < 16384)
            {
                int b = stream.ReadByte();
                if (b < 0) return false;
                headerBuf.WriteByte((byte)b);
                if ((state == 0 || state == 2) && b == '\r') state++;
                else if ((state == 1 || state == 3) && b == '\n') state++;
                else state = b == '\r' ? 1 : 0;
                if (state == 4) break;
            }
            string text = Encoding.ASCII.GetString(headerBuf.ToArray());
            string[] lines = text.Split(new[] { "\r\n" }, StringSplitOptions.RemoveEmptyEntries);
            if (lines.Length == 0) return false;
            string[] req = lines[0].Split(' ');
            if (req.Length < 2) return false;
            method = req[0].ToUpperInvariant();
            target = req[1];

            for (int i = 1; i < lines.Length; i++)
            {
                int colon = lines[i].IndexOf(':');
                if (colon <= 0) continue;
                string k = lines[i].Substring(0, colon).Trim();
                string v = lines[i].Substring(colon + 1).Trim();
                if (k.Equals("Host", StringComparison.OrdinalIgnoreCase)) hostHeader = v;
                else if (k.Equals("X-Stream-Token", StringComparison.OrdinalIgnoreCase)) tokenHeader = v;
                else if (k.Equals("Content-Length", StringComparison.OrdinalIgnoreCase)) int.TryParse(v, out contentLength);
            }
            return true;
        }

        private static string ReadBody(NetworkStream stream, int contentLength, int maxBytes)
        {
            int len = Math.Max(0, Math.Min(contentLength, maxBytes));
            if (len == 0) return "";
            byte[] buf = new byte[len];
            int read = 0;
            while (read < len)
            {
                int n = stream.Read(buf, read, len - read);
                if (n <= 0) break;
                read += n;
            }
            return Encoding.UTF8.GetString(buf, 0, read);
        }

        private static void ParseTarget(string rawTarget, out string path, out Dictionary<string, string> query)
        {
            query = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            int q = rawTarget.IndexOf('?');
            if (q < 0)
            {
                path = rawTarget;
                return;
            }
            path = rawTarget.Substring(0, q);
            string qs = rawTarget.Substring(q + 1);
            string[] pairs = qs.Split(new[] { '&' }, StringSplitOptions.RemoveEmptyEntries);
            foreach (string pair in pairs)
            {
                int eq = pair.IndexOf('=');
                if (eq < 0)
                {
                    query[Uri.UnescapeDataString(pair)] = "";
                }
                else
                {
                    string k = Uri.UnescapeDataString(pair.Substring(0, eq));
                    string v = Uri.UnescapeDataString(pair.Substring(eq + 1).Replace('+', ' '));
                    query[k] = v;
                }
            }
        }

        private static void SendText(NetworkStream stream, int code, string reason, string contentType, string body)
        {
            SendBytes(stream, code, reason, contentType, Encoding.UTF8.GetBytes(body ?? ""));
        }

        private static void SendBytes(NetworkStream stream, int code, string reason, string contentType, byte[] body)
        {
            string head =
                "HTTP/1.1 " + code + " " + reason + "\r\n" +
                "Content-Type: " + contentType + "\r\n" +
                "Content-Length: " + body.Length + "\r\n" +
                "Cache-Control: no-store\r\n" +
                "X-Content-Type-Options: nosniff\r\n" +
                "Connection: close\r\n\r\n";
            byte[] hb = Encoding.ASCII.GetBytes(head);
            stream.Write(hb, 0, hb.Length);
            if (body.Length > 0) stream.Write(body, 0, body.Length);
            stream.Flush();
        }

        public void Dispose()
        {
            _running = false;
            try { if (_listener != null) _listener.Stop(); } catch { }
            _frames.WakeAll();
            _events.WakeAll();
        }
    }
}
