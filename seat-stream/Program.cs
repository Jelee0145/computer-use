using System;
using System.Diagnostics;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using CuSeat;

namespace SeatStream
{
    internal static class Program
    {
        private static volatile bool _stopRequested;

        public static int Main(string[] args)
        {
            StreamConfig cfg = ParseArgs(args);
            if (cfg == null) return 1;

            NativeGdi.SetProcessDPIAware();
            if (string.IsNullOrEmpty(cfg.Token))
            {
                cfg.Token = GenerateToken();
            }

            var log = new Logger(cfg.LogFile);
            int sessionId = Process.GetCurrentProcess().SessionId;
            int pid = Process.GetCurrentProcess().Id;
            IFrameSource source = CreateSource(cfg);
            var frames = new FrameHub();
            var events = new EventBus(256);
            var tailer = new CursorFileTailer(cfg.CursorFile, events);

            Func<bool> shouldStop = () => _stopRequested;
            Action requestStop = () => { _stopRequested = true; frames.WakeAll(); events.WakeAll(); };

            using (source)
            using (var server = new HttpStreamServer(cfg, frames, events, sessionId, source.Kind, shouldStop, requestStop, log))
            {
                server.Start();
                WriteStateFile(cfg, pid, sessionId, server.BoundPort, source.Kind, log);
                log.Info("Started pid=" + pid + " session=" + sessionId + " source=" + source.Kind + " fps=" + cfg.Fps + " maxWidth=" + cfg.MaxWidth + " quality=" + cfg.Quality);

                var uptime = Stopwatch.StartNew();
                var fpsClock = Stopwatch.StartNew();
                int fpsCount = 0;
                double intervalMs = 1000.0 / Math.Max(1, Math.Min(30, cfg.Fps));
                int errorLogged = 0;

                while (!_stopRequested)
                {
                    var tick = Stopwatch.StartNew();

                    if (cfg.MaxSeconds > 0 && uptime.Elapsed.TotalSeconds >= cfg.MaxSeconds)
                    {
                        log.Info("MaxSeconds reached, stopping");
                        break;
                    }
                    if (!string.IsNullOrEmpty(cfg.StopFile) && File.Exists(cfg.StopFile))
                    {
                        log.Info("Stop file detected, stopping");
                        break;
                    }
                    if (cfg.ParentPid > 0)
                    {
                        try
                        {
                            var pp = Process.GetProcessById(cfg.ParentPid);
                            if (pp.HasExited)
                            {
                                log.Info("Parent exited, stopping");
                                break;
                            }
                        }
                        catch
                        {
                            log.Info("Parent missing, stopping");
                            break;
                        }
                    }

                    tailer.Poll();

                    int cx, cy;
                    if (source.TryGetCursor(out cx, out cy))
                    {
                        events.UpdateCursorSample(cx, cy);
                    }

                    FrameSnapshot snap;
                    string err;
                    if (source.TryCapture(cfg.MaxWidth, cfg.Quality, out snap, out err))
                    {
                        frames.Publish(snap);
                        fpsCount++;
                        errorLogged = 0;
                    }
                    else
                    {
                        frames.SetMetrics(0, err ?? "capture failed");
                        if (errorLogged < 5)
                        {
                            log.Info("Capture error: " + err);
                            errorLogged++;
                        }
                    }

                    if (fpsClock.Elapsed.TotalMilliseconds >= 1000)
                    {
                        double fps = fpsCount * 1000.0 / fpsClock.Elapsed.TotalMilliseconds;
                        frames.SetMetrics(fps, null);
                        fpsCount = 0;
                        fpsClock.Restart();
                    }

                    int sleepMs = (int)Math.Floor(intervalMs - tick.Elapsed.TotalMilliseconds);
                    if (sleepMs > 0) Thread.Sleep(sleepMs);
                }
            }

            if (!string.IsNullOrEmpty(cfg.StateFile))
            {
                try { if (File.Exists(cfg.StateFile)) File.Delete(cfg.StateFile); } catch { }
            }
            log.Info("Stopped cleanly");
            return 0;
        }

        private static IFrameSource CreateSource(StreamConfig cfg)
        {
            if (cfg.Source.Equals("desktop", StringComparison.OrdinalIgnoreCase))
                return new IsolatedDesktopSource(cfg.DesktopName);
            return new ScreenBitBltSource();
        }

        private static string GenerateToken()
        {
            byte[] buf = new byte[16];
            using (var rng = new RNGCryptoServiceProvider())
            {
                rng.GetBytes(buf);
            }
            var sb = new StringBuilder(32);
            for (int i = 0; i < buf.Length; i++) sb.Append(buf[i].ToString("x2"));
            return sb.ToString();
        }

        private static void WriteStateFile(StreamConfig cfg, int pid, int sessionId, int port, string sourceKind, Logger log)
        {
            if (string.IsNullOrEmpty(cfg.StateFile)) return;
            try
            {
                string dir = Path.GetDirectoryName(cfg.StateFile);
                if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir)) Directory.CreateDirectory(dir);
                string qs = "?token=" + Uri.EscapeDataString(cfg.Token);
                string compactQs = "?token=" + Uri.EscapeDataString(cfg.Token) + "&compact=1";
                string bareQs = "?token=" + Uri.EscapeDataString(cfg.Token) + "&bare=1";
                string baseUrl = "http://127.0.0.1:" + port;
                var sb = new StringBuilder(384);
                sb.Append("{\"pid\":").Append(pid);
                sb.Append(",\"sessionId\":").Append(sessionId);
                sb.Append(",\"port\":").Append(port);
                sb.Append(",\"source\":").Append(JsonUtil.Quote(sourceKind));
                sb.Append(",\"token\":").Append(JsonUtil.Quote(cfg.Token));
                sb.Append(",\"url\":").Append(JsonUtil.Quote(baseUrl + "/" + qs));
                sb.Append(",\"compactUrl\":").Append(JsonUtil.Quote(baseUrl + "/" + compactQs));
                sb.Append(",\"bareUrl\":").Append(JsonUtil.Quote(baseUrl + "/" + bareQs));
                sb.Append(",\"mjpegUrl\":").Append(JsonUtil.Quote(baseUrl + "/stream.mjpg" + qs));
                sb.Append(",\"frameUrl\":").Append(JsonUtil.Quote(baseUrl + "/frame.jpg" + qs));
                sb.Append(",\"stateUrl\":").Append(JsonUtil.Quote(baseUrl + "/api/state" + qs));
                sb.Append(",\"eventsUrl\":").Append(JsonUtil.Quote(baseUrl + "/api/events" + qs));
                sb.Append(",\"startedAt\":").Append(JsonUtil.Quote(DateTime.Now.ToString("o")));
                sb.Append('}');
                AtomicFile.WriteAllText(cfg.StateFile, sb.ToString(), new UTF8Encoding(false));
            }
            catch (Exception ex)
            {
                log.Info("WriteStateFile error: " + ex.Message);
            }
        }

        private static StreamConfig ParseArgs(string[] args)
        {
            var cfg = new StreamConfig();
            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i];
                if (a == "--source" && i + 1 < args.Length) cfg.Source = args[++i];
                else if (a == "--desktop" && i + 1 < args.Length) cfg.DesktopName = args[++i];
                else if (a == "--port" && i + 1 < args.Length) cfg.Port = int.Parse(args[++i]);
                else if (a == "--fps" && i + 1 < args.Length) cfg.Fps = int.Parse(args[++i]);
                else if (a == "--quality" && i + 1 < args.Length) cfg.Quality = int.Parse(args[++i]);
                else if (a == "--max-width" && i + 1 < args.Length) cfg.MaxWidth = int.Parse(args[++i]);
                else if (a == "--token" && i + 1 < args.Length) cfg.Token = args[++i];
                else if (a == "--state-file" && i + 1 < args.Length) cfg.StateFile = args[++i];
                else if (a == "--stop-file" && i + 1 < args.Length) cfg.StopFile = args[++i];
                else if (a == "--cursor-file" && i + 1 < args.Length) cfg.CursorFile = args[++i];
                else if (a == "--log" && i + 1 < args.Length) cfg.LogFile = args[++i];
                else if (a == "--max-seconds" && i + 1 < args.Length) cfg.MaxSeconds = int.Parse(args[++i]);
                else if (a == "--parent-pid" && i + 1 < args.Length) cfg.ParentPid = int.Parse(args[++i]);
                else return null;
            }
            return cfg;
        }
    }
}
