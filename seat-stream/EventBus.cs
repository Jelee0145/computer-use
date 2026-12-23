using System;
using System.Collections.Generic;
using System.IO;
using System.Text;
using System.Threading;

namespace SeatStream
{
    internal sealed class EventBus
    {
        private readonly object _sync = new object();
        private readonly Queue<StreamEvent> _ring = new Queue<StreamEvent>();
        private readonly int _capacity;
        private long _seq;
        private StreamEvent _lastEvent;
        private int _lastCursorX;
        private int _lastCursorY;
        private bool _hasCursor;

        public EventBus(int capacity)
        {
            _capacity = Math.Max(32, capacity);
        }

        public long CurrentSeq
        {
            get { lock (_sync) return _seq; }
        }

        public StreamEvent LastEvent
        {
            get { lock (_sync) return _lastEvent; }
        }

        public void GetCursor(out bool hasCursor, out int x, out int y)
        {
            lock (_sync)
            {
                hasCursor = _hasCursor;
                x = _lastCursorX;
                y = _lastCursorY;
            }
        }

        public void UpdateCursorSample(int x, int y)
        {
            bool emit = false;
            lock (_sync)
            {
                if (!_hasCursor || Math.Abs(_lastCursorX - x) + Math.Abs(_lastCursorY - y) >= 2)
                {
                    _hasCursor = true;
                    _lastCursorX = x;
                    _lastCursorY = y;
                    emit = true;
                }
            }
            if (emit)
            {
                Publish("move", x, y, "");
            }
        }

        public StreamEvent Publish(string kind, double x, double y, string label)
        {
            lock (_sync)
            {
                var ev = new StreamEvent
                {
                    Seq = ++_seq,
                    Kind = string.IsNullOrEmpty(kind) ? "note" : kind.Trim().ToLowerInvariant(),
                    X = x,
                    Y = y,
                    Label = label ?? "",
                    TimeUnixMs = TimeUtil.NowUnixMs()
                };
                if (ev.Kind == "move" || ev.Kind == "click" || ev.Kind == "rightclick" || ev.Kind == "doubleclick")
                {
                    _hasCursor = true;
                    _lastCursorX = (int)Math.Round(x);
                    _lastCursorY = (int)Math.Round(y);
                }
                _lastEvent = ev;
                _ring.Enqueue(ev);
                while (_ring.Count > _capacity) _ring.Dequeue();
                Monitor.PulseAll(_sync);
                return ev;
            }
        }

        public List<StreamEvent> GetAfter(long afterSeq)
        {
            var list = new List<StreamEvent>();
            lock (_sync)
            {
                foreach (var ev in _ring)
                {
                    if (ev.Seq > afterSeq) list.Add(ev);
                }
            }
            return list;
        }

        public List<StreamEvent> WaitAfter(long afterSeq, int timeoutMs, Func<bool> shouldStop)
        {
            var deadline = DateTime.UtcNow.AddMilliseconds(Math.Max(50, timeoutMs));
            lock (_sync)
            {
                while (_seq <= afterSeq && (shouldStop == null || !shouldStop()))
                {
                    int rem = (int)(deadline - DateTime.UtcNow).TotalMilliseconds;
                    if (rem <= 0) break;
                    Monitor.Wait(_sync, Math.Min(rem, 500));
                }
                var list = new List<StreamEvent>();
                foreach (var ev in _ring)
                {
                    if (ev.Seq > afterSeq) list.Add(ev);
                }
                return list;
            }
        }

        public void WakeAll()
        {
            lock (_sync) Monitor.PulseAll(_sync);
        }
    }

    internal sealed class CursorFileTailer
    {
        private readonly string _path;
        private readonly EventBus _bus;
        private long _offset;

        public CursorFileTailer(string path, EventBus bus)
        {
            _path = path;
            _bus = bus;
        }

        public void Poll()
        {
            if (string.IsNullOrEmpty(_path) || !File.Exists(_path)) return;
            try
            {
                using (var fs = new FileStream(_path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
                {
                    if (fs.Length < _offset) _offset = 0;
                    if (fs.Length == _offset) return;
                    fs.Seek(_offset, SeekOrigin.Begin);
                    using (var sr = new StreamReader(fs, Encoding.UTF8))
                    {
                        string chunk = sr.ReadToEnd();
                        _offset = fs.Position;
                        string[] lines = chunk.Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries);
                        foreach (string raw in lines)
                        {
                            string[] parts = raw.Split(new[] { '|' }, 4);
                            if (parts.Length < 3) continue;
                            double x, y;
                            if (!double.TryParse(parts[1], System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture, out x)) continue;
                            if (!double.TryParse(parts[2], System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture, out y)) continue;
                            string label = parts.Length >= 4 ? parts[3] : "";
                            _bus.Publish(parts[0], x, y, label);
                        }
                    }
                }
            }
            catch
            {
            }
        }
    }
}
