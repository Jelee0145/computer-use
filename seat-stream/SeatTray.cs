using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Windows.Forms;

namespace SeatFloatView
{
    internal sealed class TrayPanelForm : Form
    {
        private readonly FloatForm _owner;
        private readonly Font _titleFont = new Font("Microsoft YaHei UI", 9.0f, FontStyle.Bold);
        private readonly Font _btnFont = new Font("Microsoft YaHei UI", 9.0f, FontStyle.Regular);
        private readonly Font _smallFont = new Font("Microsoft YaHei UI", 8.0f, FontStyle.Regular);
        private readonly Panel _header;
        private readonly Label _statusLabel;
        private readonly Panel _dot;
        private readonly Button _closeBtn;
        private readonly Button _desktopBtn;
        private readonly Button _popupBtn;
        private readonly Button _browserBtn;
        private readonly Button _modeBtn;
        private readonly Button _credentialBtn;
        private readonly Label _streamLabel;
        private readonly Label _errorLabel;
        private readonly Button _exitBtn;
        private bool _dragging = false;
        private Point _dragStartScreen;
        private Point _dragStartForm;
        private int _lastDeactivateTick = 0;

        private static readonly Color Bg = Color.FromArgb(18, 22, 30);
        private static readonly Color HeaderBg = Color.FromArgb(24, 30, 41);
        private static readonly Color BorderCol = Color.FromArgb(46, 56, 75);
        private static readonly Color BtnBg = Color.FromArgb(30, 38, 52);
        private static readonly Color BtnHover = Color.FromArgb(42, 53, 72);
        private static readonly Color AccentBg = Color.FromArgb(34, 102, 184);
        private static readonly Color AccentHover = Color.FromArgb(48, 122, 212);
        private static readonly Color DangerBg = Color.FromArgb(62, 34, 40);
        private static readonly Color DangerHover = Color.FromArgb(92, 42, 52);
        private static readonly Color TextMain = Color.FromArgb(234, 239, 247);
        private static readonly Color TextMuted = Color.FromArgb(148, 160, 178);
        private static readonly Color OkCol = Color.FromArgb(60, 208, 112);
        private static readonly Color BlueCol = Color.FromArgb(74, 163, 255);
        private static readonly Color IdleCol = Color.FromArgb(120, 132, 150);
        private static readonly Color WarnCol = Color.FromArgb(244, 166, 62);
        private static readonly Color ErrCol = Color.FromArgb(240, 112, 112);

        public event Action CredentialRequested;

        public bool WasRecentlyDeactivated
        {
            get { return unchecked(Environment.TickCount - _lastDeactivateTick) < 260; }
        }

        public TrayPanelForm(FloatForm owner)
        {
            _owner = owner;
            FormBorderStyle = FormBorderStyle.None;
            ShowInTaskbar = false;
            TopMost = true;
            StartPosition = FormStartPosition.Manual;
            BackColor = Bg;
            ForeColor = TextMain;
            ClientSize = new Size(268, 186);
            KeyPreview = true;
            DoubleBuffered = true;
            Text = "CU 控制台";

            Paint += delegate (object s, PaintEventArgs e)
            {
                using (var pen = new Pen(BorderCol, 1))
                {
                    e.Graphics.DrawRectangle(pen, 0, 0, Width - 1, Height - 1);
                }
            };

            _header = new Panel();
            _header.Location = new Point(1, 1);
            _header.Size = new Size(Width - 2, 34);
            _header.BackColor = HeaderBg;
            _header.MouseDown += OnHeaderMouseDown;
            _header.MouseMove += OnHeaderMouseMove;
            _header.MouseUp += OnHeaderMouseUp;
            _header.Paint += delegate (object s, PaintEventArgs e)
            {
                using (var pen = new Pen(BorderCol, 1))
                {
                    e.Graphics.DrawLine(pen, 0, _header.Height - 1, _header.Width, _header.Height - 1);
                }
            };

            _dot = new Panel();
            _dot.Location = new Point(12, 13);
            _dot.Size = new Size(8, 8);
            _dot.BackColor = IdleCol;
            _dot.Paint += delegate (object s, PaintEventArgs e)
            {
                e.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
                e.Graphics.Clear(HeaderBg);
                using (var b = new SolidBrush(_dot.ForeColor))
                {
                    e.Graphics.FillEllipse(b, 0, 0, 7, 7);
                }
            };

            _statusLabel = new Label();
            _statusLabel.Location = new Point(26, 0);
            _statusLabel.Size = new Size(Width - 62, 33);
            _statusLabel.Font = _titleFont;
            _statusLabel.ForeColor = TextMain;
            _statusLabel.TextAlign = ContentAlignment.MiddleLeft;
            _statusLabel.AutoEllipsis = true;
            _statusLabel.MouseDown += OnHeaderMouseDown;
            _statusLabel.MouseMove += OnHeaderMouseMove;
            _statusLabel.MouseUp += OnHeaderMouseUp;

            _closeBtn = MakeFlatButton("×", new Point(Width - 34, 4), new Size(28, 25), HeaderBg, Color.FromArgb(46, 54, 70), TextMuted);
            _closeBtn.Font = new Font("Microsoft YaHei UI", 10.0f, FontStyle.Regular);
            _closeBtn.FlatAppearance.BorderSize = 0;
            _closeBtn.Click += delegate { Hide(); };

            _header.Controls.Add(_dot);
            _header.Controls.Add(_statusLabel);
            _header.Controls.Add(_closeBtn);

            int pad = 12;
            int gap = 8;
            int bw = (Width - pad * 2 - gap) / 2;
            int bh = 38;

            _desktopBtn = MakeFlatButton("启动桌面", new Point(pad, 48), new Size(bw, bh), AccentBg, AccentHover, Color.White);
            _desktopBtn.Click += delegate { _owner.ToggleDesktopFromTray(); RefreshState(); };

            _popupBtn = MakeFlatButton("打开小窗", new Point(pad + bw + gap, 48), new Size(bw, bh), BtnBg, BtnHover, TextMain);
            _popupBtn.Click += delegate { _owner.TogglePopupFromTray(); RefreshState(); };

            _browserBtn = MakeFlatButton("打开浏览器", new Point(pad, 48 + bh + gap), new Size(bw, bh), BtnBg, BtnHover, TextMain);
            _browserBtn.Paint += OnCustomDisabledButtonPaint;
            _browserBtn.Click += delegate { _owner.OpenBrowserFromTray(); RefreshState(); };

            _desktopBtn.Paint += OnCustomDisabledButtonPaint;

            _modeBtn = MakeFlatButton("自动显隐", new Point(pad + bw + gap, 48 + bh + gap), new Size(bw, bh), BtnBg, BtnHover, TextMain);
            _modeBtn.Click += delegate { _owner.TogglePinModeFromTray(); RefreshState(); };

            _credentialBtn = MakeFlatButton("保存凭据", new Point(118, 154), new Size(82, 24), BtnBg, BtnHover, TextMain);
            _credentialBtn.Font = _smallFont;
            _credentialBtn.FlatAppearance.BorderSize = 0;
            _credentialBtn.AccessibleName = "管理后台桌面登录凭据";
            _credentialBtn.Click += delegate
            {
                Action handler = CredentialRequested;
                if (handler != null) handler();
            };

            _errorLabel = new Label();
            _errorLabel.Location = new Point(pad, 136);
            _errorLabel.Size = new Size(Width - pad * 2, 16);
            _errorLabel.Font = _smallFont;
            _errorLabel.ForeColor = ErrCol;
            _errorLabel.TextAlign = ContentAlignment.MiddleLeft;
            _errorLabel.AutoEllipsis = true;
            _errorLabel.Visible = false;

            _streamLabel = new Label();
            _streamLabel.Location = new Point(pad, 156);
            _streamLabel.Size = new Size(104, 22);
            _streamLabel.Font = _smallFont;
            _streamLabel.ForeColor = TextMuted;
            _streamLabel.TextAlign = ContentAlignment.MiddleLeft;
            _streamLabel.AutoEllipsis = true;

            _exitBtn = MakeFlatButton("退出", new Point(Width - pad - 48, 154), new Size(48, 24), Bg, Color.FromArgb(44, 34, 40), TextMuted);
            _exitBtn.Font = _smallFont;
            _exitBtn.FlatAppearance.BorderSize = 0;
            _exitBtn.Click += delegate { _owner.RequestExit(); };

            Controls.Add(_header);
            Controls.Add(_desktopBtn);
            Controls.Add(_popupBtn);
            Controls.Add(_browserBtn);
            Controls.Add(_modeBtn);
            Controls.Add(_credentialBtn);
            Controls.Add(_errorLabel);
            Controls.Add(_streamLabel);
            Controls.Add(_exitBtn);

            Deactivate += delegate
            {
                _lastDeactivateTick = Environment.TickCount;
                if (!_dragging) Hide();
            };
            KeyDown += delegate (object s, KeyEventArgs e)
            {
                if (e.KeyCode == Keys.Escape) Hide();
            };
        }

        private Button MakeFlatButton(string text, Point loc, Size size, Color bg, Color hover, Color fg)
        {
            var b = new Button();
            b.Text = text;
            b.Location = loc;
            b.Size = size;
            b.Font = _btnFont;
            b.BackColor = bg;
            b.ForeColor = fg;
            b.FlatStyle = FlatStyle.Flat;
            b.FlatAppearance.BorderColor = BorderCol;
            b.FlatAppearance.BorderSize = 1;
            b.FlatAppearance.MouseOverBackColor = hover;
            b.FlatAppearance.MouseDownBackColor = hover;
            b.Cursor = Cursors.Hand;
            b.TabStop = false;
            return b;
        }

        private void OnCustomDisabledButtonPaint(object sender, PaintEventArgs e)
        {
            var b = sender as Button;
            if (b == null || b.Enabled) return;
            using (var bg = new SolidBrush(Color.FromArgb(24, 30, 40)))
            using (var pen = new Pen(Color.FromArgb(40, 48, 64), 1))
            {
                e.Graphics.FillRectangle(bg, 0, 0, b.Width, b.Height);
                e.Graphics.DrawRectangle(pen, 0, 0, b.Width - 1, b.Height - 1);
            }
            TextRenderer.DrawText(
                e.Graphics,
                b.Text,
                b.Font,
                new Rectangle(0, 0, b.Width, b.Height),
                Color.FromArgb(110, 122, 140),
                TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter | TextFormatFlags.NoPrefix);
        }

        private void OnHeaderMouseDown(object sender, MouseEventArgs e)
        {
            if (e.Button != MouseButtons.Left) return;
            _dragging = true;
            _dragStartScreen = Cursor.Position;
            _dragStartForm = Location;
        }

        private void OnHeaderMouseMove(object sender, MouseEventArgs e)
        {
            if (!_dragging) return;
            Point cur = Cursor.Position;
            Location = new Point(_dragStartForm.X + (cur.X - _dragStartScreen.X), _dragStartForm.Y + (cur.Y - _dragStartScreen.Y));
        }

        private void OnHeaderMouseUp(object sender, MouseEventArgs e)
        {
            _dragging = false;
        }

        public void ShowNearTray()
        {
            RefreshState();
            Screen scr = Screen.FromPoint(Cursor.Position);
            if (scr == null) scr = Screen.PrimaryScreen;
            Rectangle wa = scr.WorkingArea;
            int x = wa.Right - Width - 12;
            int y = wa.Bottom - Height - 12;
            Location = new Point(x, y);
            Show();
            Activate();
            BringToFront();
        }

        public void RefreshState()
        {
            PollSnapshot snap = _owner.CurrentSnapshot;
            bool ready = snap.AnodeState == "ready";
            bool busy = _owner.IsBusy;
            bool startingBusy = _owner.IsStartingDesktop;
            bool stoppingBusy = _owner.IsStoppingDesktop;
            bool otherBusy = busy && !startingBusy && !stoppingBusy;
            bool active = FloatForm.IsDesktopActiveOrStarting(snap);
            bool streamAlive = _owner.HasLiveStream;
            bool popupVis = _owner.IsPopupVisible;
            bool pinned = _owner.IsPinned;
            string err = _owner.CurrentErrorText;

            if (stoppingBusy)
            {
                _dot.ForeColor = WarnCol;
                _statusLabel.Text = "正在关闭…";
            }
            else if (startingBusy)
            {
                _dot.ForeColor = WarnCol;
                int attempts = snap.CredentialRetryAttempts;
                _statusLabel.Text = attempts > 0
                    ? "正在重试登录（第 " + attempts + " 次）"
                    : "正在启动后台桌面";
            }
            else if (otherBusy)
            {
                _dot.ForeColor = WarnCol;
                _statusLabel.Text = _owner.BusyText;
            }
            else if (ready && snap.LeaseActive)
            {
                _dot.ForeColor = OkCol;
                _statusLabel.Text = "会话 " + snap.SessionId + " · " + snap.OwnerName;
            }
            else if (ready)
            {
                _dot.ForeColor = BlueCol;
                _statusLabel.Text = "会话 " + snap.SessionId + " · 空闲";
            }
            else if (snap.CredentialRetryActive)
            {
                _dot.ForeColor = WarnCol;
                int attempts = snap.CredentialRetryAttempts;
                _statusLabel.Text = attempts > 0
                    ? "正在重试登录（第 " + attempts + " 次）"
                    : "正在重试登录";
            }
            else if (snap.AnodeState == "starting" || snap.AnodeState == "connecting"
                || snap.AnodeState == "signing-in" || snap.AnodeState == "starting-agent")
            {
                _dot.ForeColor = WarnCol;
                _statusLabel.Text = "正在启动后台桌面";
            }
            else if (FloatForm.IsFailedRetryOutcome(snap.CredentialRetryOutcome))
            {
                _dot.ForeColor = ErrCol;
                int attempts = snap.CredentialRetryAttempts;
                _statusLabel.Text = attempts > 0
                    ? "上次启动未完成（" + attempts + " 次）"
                    : "上次启动未完成";
            }
            else if (snap.CredentialRejected)
            {
                _dot.ForeColor = ErrCol;
                _statusLabel.Text = "登录未完成";
            }
            else
            {
                _dot.ForeColor = IdleCol;
                _statusLabel.Text = "桌面已关闭";
            }
            _dot.Invalidate();

            _desktopBtn.Enabled = !stoppingBusy && !otherBusy;
            if (stoppingBusy)
            {
                _desktopBtn.Text = "关闭中…";
                _desktopBtn.BackColor = BtnBg;
                _desktopBtn.FlatAppearance.MouseOverBackColor = BtnBg;
                _desktopBtn.ForeColor = TextMuted;
            }
            else if (startingBusy || (active && !ready))
            {
                _desktopBtn.Text = "停止重试";
                _desktopBtn.BackColor = DangerBg;
                _desktopBtn.FlatAppearance.MouseOverBackColor = DangerHover;
                _desktopBtn.ForeColor = Color.FromArgb(255, 224, 228);
            }
            else if (otherBusy)
            {
                _desktopBtn.Text = _owner.BusyText;
                _desktopBtn.BackColor = BtnBg;
                _desktopBtn.FlatAppearance.MouseOverBackColor = BtnBg;
                _desktopBtn.ForeColor = TextMuted;
            }
            else if (ready)
            {
                _desktopBtn.Text = "关闭桌面";
                _desktopBtn.BackColor = DangerBg;
                _desktopBtn.FlatAppearance.MouseOverBackColor = DangerHover;
                _desktopBtn.ForeColor = Color.FromArgb(255, 224, 228);
            }
            else
            {
                _desktopBtn.Text = "启动桌面";
                _desktopBtn.BackColor = AccentBg;
                _desktopBtn.FlatAppearance.MouseOverBackColor = AccentHover;
                _desktopBtn.ForeColor = Color.White;
            }

            _popupBtn.Text = popupVis ? "收起小窗" : "打开小窗";

            _browserBtn.Enabled = !busy && (streamAlive || ready);
            _browserBtn.ForeColor = _browserBtn.Enabled ? TextMain : TextMuted;

            _modeBtn.Text = pinned ? "固定显示" : "自动显隐";
            _modeBtn.BackColor = pinned ? Color.FromArgb(32, 68, 108) : BtnBg;
            _modeBtn.FlatAppearance.MouseOverBackColor = pinned ? Color.FromArgb(40, 82, 130) : BtnHover;
            DesktopCredentialStatus credential = _owner.CredentialStatus;
            _credentialBtn.Text = credential.Exists
                ? ((snap.CredentialRejected && !snap.CredentialRetryActive) ? "凭据待更新" : "凭据：已保存")
                : (credential.IsError ? "凭据读取失败" : "保存凭据");
            _credentialBtn.ForeColor = credential.Exists ? TextMain : BlueCol;
            _credentialBtn.Enabled = !stoppingBusy;

            if (!string.IsNullOrEmpty(err))
            {
                _errorLabel.Text = err;
                _errorLabel.Visible = true;
            }
            else
            {
                _errorLabel.Visible = false;
            }

            _streamLabel.Text = streamAlive ? ("画面流在线 · " + snap.StreamPort) : (ready ? "画面流未启动" : "画面流离线");
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing)
            {
                _titleFont.Dispose();
                _btnFont.Dispose();
                _smallFont.Dispose();
            }
            base.Dispose(disposing);
        }
    }

    internal sealed class SecretTextBox : TextBox
    {
        private const int WmCut = 0x0300;
        private const int WmCopy = 0x0301;

        protected override void WndProc(ref Message message)
        {
            if (message.Msg == WmCut || message.Msg == WmCopy)
            {
                message.Result = IntPtr.Zero;
                return;
            }
            base.WndProc(ref message);
        }
    }

    internal sealed class DesktopCredentialForm : Form
    {
        private readonly FloatForm _owner;
        private readonly Action _onCleared;
        private readonly Action _onSaved;
        private readonly bool _closeAfterSave;
        private readonly Font _titleFont = new Font("Microsoft YaHei UI", 12.0f, FontStyle.Bold);
        private readonly Font _bodyFont = new Font("Microsoft YaHei UI", 9.0f, FontStyle.Regular);
        private readonly Font _smallFont = new Font("Microsoft YaHei UI", 8.0f, FontStyle.Regular);
        private readonly Panel _statusPanel;
        private readonly Label _statusLabel;
        private readonly Label _attemptLabel;
        private readonly TextBox _accountBox;
        private readonly TextBox _passwordBox;
        private readonly CheckBox _showPassword;
        private readonly Label _messageLabel;
        private readonly Button _saveBtn;
        private readonly Button _clearBtn;
        private readonly Button _closeBtn;
        private readonly System.Windows.Forms.Timer _refreshTimer;
        private DesktopCredentialStatus _status;
        private bool _busy = false;

        private static readonly Color Bg = Color.FromArgb(18, 22, 30);
        private static readonly Color HeaderBg = Color.FromArgb(24, 30, 41);
        private static readonly Color InputBg = Color.FromArgb(12, 16, 23);
        private static readonly Color BorderCol = Color.FromArgb(52, 63, 82);
        private static readonly Color BtnBg = Color.FromArgb(30, 38, 52);
        private static readonly Color BtnHover = Color.FromArgb(42, 53, 72);
        private static readonly Color AccentBg = Color.FromArgb(34, 102, 184);
        private static readonly Color AccentHover = Color.FromArgb(48, 122, 212);
        private static readonly Color DangerBg = Color.FromArgb(62, 34, 40);
        private static readonly Color DangerHover = Color.FromArgb(92, 42, 52);
        private static readonly Color TextMain = Color.FromArgb(234, 239, 247);
        private static readonly Color TextMuted = Color.FromArgb(158, 171, 190);
        private static readonly Color OkCol = Color.FromArgb(70, 211, 126);
        private static readonly Color WarnCol = Color.FromArgb(244, 166, 62);
        private static readonly Color ErrCol = Color.FromArgb(240, 112, 112);

        public DesktopCredentialForm(FloatForm owner, Action onCleared)
            : this(owner, onCleared, null, false)
        {
        }

        public DesktopCredentialForm(
            FloatForm owner,
            Action onCleared,
            Action onSaved,
            bool closeAfterSave)
        {
            _owner = owner;
            _onCleared = onCleared;
            _onSaved = onSaved;
            _closeAfterSave = closeAfterSave;
            _status = DesktopCredential.CheckStatus();

            Text = "后台桌面登录凭据";
            FormBorderStyle = FormBorderStyle.FixedDialog;
            MaximizeBox = false;
            MinimizeBox = false;
            ShowInTaskbar = true;
            TopMost = true;
            StartPosition = FormStartPosition.CenterScreen;
            ClientSize = new Size(460, 412);
            BackColor = Bg;
            ForeColor = TextMain;
            Font = _bodyFont;
            AutoScaleMode = AutoScaleMode.None;

            var title = new Label();
            title.Text = "后台桌面登录凭据";
            title.Location = new Point(20, 16);
            title.Size = new Size(420, 28);
            title.Font = _titleFont;
            title.ForeColor = TextMain;

            var intro = new Label();
            intro.Text = "保存一次，启动后台桌面时自动登录。密码只保存在本机 Windows 凭据管理器，不会写入项目文件或日志。";
            intro.Location = new Point(20, 50);
            intro.Size = new Size(420, 42);
            intro.Font = _bodyFont;
            intro.ForeColor = TextMuted;

            _statusPanel = new Panel();
            _statusPanel.Location = new Point(20, 100);
            _statusPanel.Size = new Size(420, 54);
            _statusPanel.BackColor = HeaderBg;
            _statusPanel.Paint += delegate (object s, PaintEventArgs e)
            {
                using (var pen = new Pen(BorderCol, 1))
                {
                    e.Graphics.DrawRectangle(pen, 0, 0, _statusPanel.Width - 1, _statusPanel.Height - 1);
                }
            };

            _statusLabel = new Label();
            _statusLabel.Location = new Point(12, 7);
            _statusLabel.Size = new Size(396, 20);
            _statusLabel.Font = _bodyFont;
            _statusLabel.ForeColor = TextMain;
            _statusLabel.AutoEllipsis = true;

            _attemptLabel = new Label();
            _attemptLabel.Location = new Point(12, 29);
            _attemptLabel.Size = new Size(396, 18);
            _attemptLabel.Font = _smallFont;
            _attemptLabel.ForeColor = TextMuted;
            _attemptLabel.AutoEllipsis = true;
            _statusPanel.Controls.Add(_statusLabel);
            _statusPanel.Controls.Add(_attemptLabel);

            var accountLabel = new Label();
            accountLabel.Text = "Windows 账号";
            accountLabel.Location = new Point(20, 170);
            accountLabel.Size = new Size(420, 20);
            accountLabel.ForeColor = TextMain;

            _accountBox = new TextBox();
            _accountBox.Location = new Point(20, 192);
            _accountBox.Size = new Size(420, 26);
            _accountBox.MaxLength = 256;
            _accountBox.BackColor = InputBg;
            _accountBox.ForeColor = TextMain;
            _accountBox.BorderStyle = BorderStyle.FixedSingle;
            _accountBox.AccessibleName = "Windows 账号";

            var accountHint = new Label();
            accountHint.Text = "可填 MicrosoftAccount\\邮箱，或 域\\用户名。";
            accountHint.Location = new Point(20, 223);
            accountHint.Size = new Size(420, 18);
            accountHint.Font = _smallFont;
            accountHint.ForeColor = TextMuted;

            var passwordLabel = new Label();
            passwordLabel.Text = "Windows 密码";
            passwordLabel.Location = new Point(20, 252);
            passwordLabel.Size = new Size(420, 20);
            passwordLabel.ForeColor = TextMain;

            _passwordBox = new SecretTextBox();
            _passwordBox.Location = new Point(20, 274);
            _passwordBox.Size = new Size(420, 26);
            _passwordBox.MaxLength = 512;
            _passwordBox.UseSystemPasswordChar = true;
            _passwordBox.BackColor = InputBg;
            _passwordBox.ForeColor = TextMain;
            _passwordBox.BorderStyle = BorderStyle.FixedSingle;
            _passwordBox.AccessibleName = "Windows 密码";

            _showPassword = new CheckBox();
            _showPassword.Text = "显示密码";
            _showPassword.Location = new Point(20, 307);
            _showPassword.Size = new Size(100, 22);
            _showPassword.Font = _smallFont;
            _showPassword.ForeColor = TextMuted;
            _showPassword.BackColor = Bg;
            _showPassword.FlatStyle = FlatStyle.Flat;
            _showPassword.UseVisualStyleBackColor = false;
            _showPassword.CheckedChanged += delegate
            {
                _passwordBox.UseSystemPasswordChar = !_showPassword.Checked;
            };

            _messageLabel = new Label();
            _messageLabel.Location = new Point(20, 337);
            _messageLabel.Size = new Size(420, 20);
            _messageLabel.Font = _smallFont;
            _messageLabel.ForeColor = TextMuted;
            _messageLabel.AutoEllipsis = true;

            _clearBtn = MakeButton("清除", new Point(144, 366), new Size(82, 32), DangerBg, DangerHover, Color.FromArgb(255, 224, 228));
            _saveBtn = MakeButton("保存密码", new Point(236, 366), new Size(108, 32), AccentBg, AccentHover, Color.White);
            _closeBtn = MakeButton("关闭", new Point(354, 366), new Size(86, 32), BtnBg, BtnHover, TextMain);
            _saveBtn.Click += delegate { SaveCredential(); };
            _clearBtn.Click += delegate { ClearCredential(); };
            _closeBtn.Click += delegate { Close(); };

            Controls.Add(title);
            Controls.Add(intro);
            Controls.Add(_statusPanel);
            Controls.Add(accountLabel);
            Controls.Add(_accountBox);
            Controls.Add(accountHint);
            Controls.Add(passwordLabel);
            Controls.Add(_passwordBox);
            Controls.Add(_showPassword);
            Controls.Add(_messageLabel);
            Controls.Add(_clearBtn);
            Controls.Add(_saveBtn);
            Controls.Add(_closeBtn);

            AcceptButton = _saveBtn;
            CancelButton = _closeBtn;
            Shown += delegate
            {
                _passwordBox.Focus();
            };
            FormClosing += delegate
            {
                _refreshTimer.Stop();
                ClearPasswordInput();
            };

            _refreshTimer = new System.Windows.Forms.Timer();
            _refreshTimer.Interval = 1000;
            _refreshTimer.Tick += delegate { RefreshAttemptState(); };
            _refreshTimer.Start();

            InitializeUi();
        }

        private Button MakeButton(string text, Point location, Size size, Color back, Color hover, Color fore)
        {
            var button = new Button();
            button.Text = text;
            button.Location = location;
            button.Size = size;
            button.Font = _bodyFont;
            button.BackColor = back;
            button.ForeColor = fore;
            button.FlatStyle = FlatStyle.Flat;
            button.FlatAppearance.BorderColor = BorderCol;
            button.FlatAppearance.BorderSize = 1;
            button.FlatAppearance.MouseOverBackColor = hover;
            button.FlatAppearance.MouseDownBackColor = hover;
            button.Cursor = Cursors.Hand;
            button.UseVisualStyleBackColor = false;
            return button;
        }

        private void InitializeUi()
        {
            string account = "";
            if (_status.Exists)
            {
                account = _status.Account;
            }
            else
            {
                try
                {
                    account = DesktopCredential.GetDefaultAccount().DisplayName;
                }
                catch
                {
                    account = "";
                }
            }
            _accountBox.Text = account;
            UpdateStatusUi();
            RefreshAttemptState();
            if (_status.IsError)
            {
                SetMessage(_status.Error, ErrCol);
            }
        }

        private void RefreshAttemptState()
        {
            PollSnapshot snap = _owner != null ? _owner.CurrentSnapshot : null;
            string text = "";
            Color color = TextMuted;
            if (_status.Exists)
            {
                if (snap != null && snap.CredentialRetryActive)
                {
                    int attempts = snap.CredentialRetryAttempts;
                    text = attempts > 0
                        ? "后台桌面正在重试登录（已尝试 " + attempts + " 次）。"
                        : "后台桌面正在准备重试登录。";
                    if (!string.IsNullOrEmpty(snap.LastError))
                    {
                        text = (attempts > 0
                            ? "正在重试登录（已尝试 " + attempts + " 次）："
                            : "正在准备重试登录：") + snap.LastError;
                    }
                    color = WarnCol;
                }
                else if (snap != null && FloatForm.IsFailedRetryOutcome(snap.CredentialRetryOutcome))
                {
                    int attempts = snap.CredentialRetryAttempts;
                    text = attempts > 0
                        ? "上次启动未完成（已尝试 " + attempts + " 次）"
                        : "上次启动未完成";
                    if (!string.IsNullOrEmpty(snap.LastError)) text += "：" + snap.LastError;
                    text += "；可再次启动。";
                    color = WarnCol;
                }
                else if (snap != null && snap.CredentialRejected)
                {
                    text = string.IsNullOrEmpty(snap.LastError)
                        ? "上次登录未完成；启动后台桌面后会继续尝试。"
                        : "上次登录未完成：" + snap.LastError + "；可更新后重试。";
                    color = WarnCol;
                }
                else
                {
                    text = "启动后台桌面时会自动使用此凭据。";
                }
            }
            else
            {
                text = "输入一次密码后即可启动后台桌面。";
            }
            _attemptLabel.Text = text;
            _attemptLabel.ForeColor = color;
        }

        private void UpdateStatusUi()
        {
            if (_status.Exists)
            {
                _statusLabel.Text = "凭据状态：已保存 · " + _status.Account;
                _saveBtn.Text = "更新密码";
            }
            else if (_status.IsError)
            {
                _statusLabel.Text = "凭据状态：读取失败";
                _saveBtn.Text = "保存密码";
            }
            else
            {
                _statusLabel.Text = "凭据状态：未保存";
                _saveBtn.Text = "保存密码";
            }
            _statusLabel.ForeColor = _status.Exists ? OkCol : (_status.IsError ? ErrCol : TextMain);
            _clearBtn.Enabled = _status.Exists && !_busy;
            _saveBtn.Enabled = !_busy;
            _accountBox.Enabled = !_busy;
            _passwordBox.Enabled = !_busy;
            _showPassword.Enabled = !_busy;
        }

        private void SaveCredential()
        {
            if (_busy) return;
            _busy = true;
            UpdateStatusUi();
            SetMessage("正在保存…", TextMuted);
            char[] password = _passwordBox.Text.ToCharArray();
            ClearPasswordInput();
            DesktopCredentialStatus result;
            try
            {
                result = DesktopCredential.Save(_accountBox.Text, password);
            }
            catch (Exception ex)
            {
                Array.Clear(password, 0, password.Length);
                result = new DesktopCredentialStatus
                {
                    Exists = false,
                    State = "error",
                    Error = "保存凭据失败：" + ex.Message
                };
            }
            _busy = false;
            _status = result;
            if (_status.Exists)
            {
                _accountBox.Text = _status.Account;
                UpdateStatusUi();
                RefreshAttemptState();
                SetMessage(
                    _closeAfterSave
                        ? "已保存，正在启动后台桌面…"
                        : "已保存，启动后台桌面时会自动使用。",
                    OkCol);
                if (_owner != null)
                {
                    try { _owner.NotifyCredentialChanged(); } catch { }
                }
                if (_onSaved != null)
                {
                    try { _onSaved(); } catch { }
                }
                if (_closeAfterSave)
                {
                    Close();
                    return;
                }
            }
            else
            {
                UpdateStatusUi();
                SetMessage(string.IsNullOrEmpty(_status.Error) ? "保存凭据失败" : _status.Error, ErrCol);
            }
        }

        private void ClearCredential()
        {
            if (_busy || !_status.Exists) return;
            DialogResult confirm = MessageBox.Show(
                this,
                "清除后，后台桌面启动需要重新输入密码。确定清除？",
                "清除后台桌面凭据",
                MessageBoxButtons.YesNo,
                MessageBoxIcon.Warning,
                MessageBoxDefaultButton.Button2);
            if (confirm != DialogResult.Yes) return;

            _busy = true;
            UpdateStatusUi();
            SetMessage("正在清除…", TextMuted);
            DesktopCredentialStatus result = DesktopCredential.Delete();
            _busy = false;
            _status = result;
            if (_status.IsError)
            {
                UpdateStatusUi();
                SetMessage(_status.Error, ErrCol);
                return;
            }
            ClearPasswordInput();
            UpdateStatusUi();
            RefreshAttemptState();
            SetMessage("已清除。", OkCol);
            if (_onCleared != null)
            {
                try { _onCleared(); } catch { }
            }
        }

        private void ClearPasswordInput()
        {
            _passwordBox.Text = "";
            try { _passwordBox.ClearUndo(); } catch { }
        }

        private void SetMessage(string text, Color color)
        {
            _messageLabel.Text = text ?? "";
            _messageLabel.ForeColor = color;
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing)
            {
                try { _refreshTimer.Dispose(); } catch { }
                _titleFont.Dispose();
                _bodyFont.Dispose();
                _smallFont.Dispose();
            }
            base.Dispose(disposing);
        }
    }

    internal sealed class TrayController : IDisposable
    {
        [DllImport("user32.dll", SetLastError = true)]
        private static extern bool DestroyIcon(IntPtr hIcon);

        private readonly FloatForm _owner;
        private readonly NotifyIcon _notifyIcon;
        private readonly ContextMenuStrip _menu;
        private readonly ToolStripMenuItem _miPanel;
        private readonly ToolStripMenuItem _miDesktop;
        private readonly ToolStripMenuItem _miPopup;
        private readonly ToolStripMenuItem _miBrowser;
        private readonly ToolStripMenuItem _miMode;
        private readonly ToolStripMenuItem _miCredential;
        private readonly ToolStripMenuItem _miExit;
        private readonly TrayPanelForm _panel;
        private string _iconKey = "";
        private Icon _currentIcon;
        private bool _disposed = false;

        public bool IsPanelVisible
        {
            get { return _panel != null && !_panel.IsDisposed && _panel.Visible; }
        }

        public IntPtr PanelHandle
        {
            get { return (_panel != null && !_panel.IsDisposed && _panel.IsHandleCreated) ? _panel.Handle : IntPtr.Zero; }
        }

        public TrayController(FloatForm owner)
        {
            _owner = owner;
            _panel = new TrayPanelForm(owner);
            _panel.CredentialRequested += OpenCredentialDialog;

            _menu = new ContextMenuStrip();
            _menu.ShowImageMargin = false;
            _miPanel = new ToolStripMenuItem("控制面板");
            _miDesktop = new ToolStripMenuItem("启动桌面");
            _miPopup = new ToolStripMenuItem("打开小窗");
            _miBrowser = new ToolStripMenuItem("打开浏览器");
            _miMode = new ToolStripMenuItem("固定显示");
            _miCredential = new ToolStripMenuItem("后台桌面凭据");
            _miExit = new ToolStripMenuItem("退出");

            _miPanel.Click += delegate { ShowPanel(); };
            _miDesktop.Click += delegate { _owner.ToggleDesktopFromTray(); Refresh(); };
            _miPopup.Click += delegate { _owner.TogglePopupFromTray(); Refresh(); };
            _miBrowser.Click += delegate { _owner.OpenBrowserFromTray(); Refresh(); };
            _miMode.Click += delegate { _owner.TogglePinModeFromTray(); Refresh(); };
            _miCredential.Click += delegate { OpenCredentialDialog(); };
            _miExit.Click += delegate { _owner.RequestExit(); };

            _menu.Items.Add(_miPanel);
            _menu.Items.Add(new ToolStripSeparator());
            _menu.Items.Add(_miDesktop);
            _menu.Items.Add(_miPopup);
            _menu.Items.Add(_miBrowser);
            _menu.Items.Add(_miMode);
            _menu.Items.Add(_miCredential);
            _menu.Items.Add(new ToolStripSeparator());
            _menu.Items.Add(_miExit);
            _menu.Opening += delegate { Refresh(); };

            _notifyIcon = new NotifyIcon();
            _notifyIcon.ContextMenuStrip = _menu;
            _notifyIcon.Text = "CU 后台桌面";
            _notifyIcon.Icon = BuildTrayIcon("stopped");
            _currentIcon = _notifyIcon.Icon;
            _iconKey = "stopped";
            _notifyIcon.Visible = true;
            _notifyIcon.MouseClick += OnTrayMouseClick;
        }

        private void OnTrayMouseClick(object sender, MouseEventArgs e)
        {
            if (e.Button != MouseButtons.Left) return;
            if (_panel.Visible || _panel.WasRecentlyDeactivated)
            {
                _panel.Hide();
            }
            else
            {
                ShowPanel();
            }
        }

        public void ShowPanel()
        {
            if (_disposed) return;
            _panel.ShowNearTray();
        }

        public void HidePanel()
        {
            if (_disposed) return;
            if (_panel.Visible) _panel.Hide();
        }

        private void OpenCredentialDialog()
        {
            if (_disposed) return;
            _owner.OpenCredentialDialog();
            Refresh();
        }

        public void Refresh()
        {
            if (_disposed) return;
            PollSnapshot snap = _owner.CurrentSnapshot;
            bool ready = snap.AnodeState == "ready";
            bool busy = _owner.IsBusy;
            bool startingBusy = _owner.IsStartingDesktop;
            bool stoppingBusy = _owner.IsStoppingDesktop;
            bool otherBusy = busy && !startingBusy && !stoppingBusy;
            bool active = FloatForm.IsDesktopActiveOrStarting(snap);
            bool streamAlive = _owner.HasLiveStream;
            bool popupVis = _owner.IsPopupVisible;
            bool pinned = _owner.IsPinned;

            bool starting = active && !ready;
            bool failedAttempt = FloatForm.IsFailedRetryOutcome(snap.CredentialRetryOutcome);
            string key = (busy || starting || snap.CredentialRejected || failedAttempt)
                ? "busy"
                : (ready ? (snap.LeaseActive ? "active" : "ready") : "stopped");
            if (key != _iconKey)
            {
                Icon next = BuildTrayIcon(key);
                _notifyIcon.Icon = next;
                if (_currentIcon != null) _currentIcon.Dispose();
                _currentIcon = next;
                _iconKey = key;
            }

            string tip;
            if (stoppingBusy) tip = "CU 后台桌面 · 正在关闭";
            else if (startingBusy)
            {
                int attempts = snap.CredentialRetryAttempts;
                tip = attempts > 0
                    ? "CU 后台桌面 · 正在重试登录（第 " + attempts + " 次）"
                    : "CU 后台桌面 · 正在启动";
            }
            else if (otherBusy) tip = "CU 后台桌面 · " + _owner.BusyText;
            else if (ready && snap.LeaseActive) tip = "CU 会话 " + snap.SessionId + " · " + snap.OwnerName;
            else if (ready) tip = "CU 会话 " + snap.SessionId + " · 空闲";
            else if (snap.CredentialRetryActive)
            {
                int attempts = snap.CredentialRetryAttempts;
                tip = attempts > 0
                    ? "CU 后台桌面 · 正在重试登录（第 " + attempts + " 次）"
                    : "CU 后台桌面 · 正在重试登录";
            }
            else if (FloatForm.IsFailedRetryOutcome(snap.CredentialRetryOutcome))
            {
                int attempts = snap.CredentialRetryAttempts;
                tip = attempts > 0
                    ? "CU 后台桌面 · 上次启动未完成（" + attempts + " 次）"
                    : "CU 后台桌面 · 上次启动未完成";
            }
            else if (starting) tip = "CU 后台桌面 · 正在启动";
            else if (snap.CredentialRejected) tip = "CU 后台桌面 · 登录未完成";
            else tip = "CU 后台桌面 · 已关闭";
            if (tip.Length > 63) tip = tip.Substring(0, 63);
            _notifyIcon.Text = tip;

            _miDesktop.Enabled = !stoppingBusy && !otherBusy;
            if (stoppingBusy) _miDesktop.Text = "关闭中…";
            else if (startingBusy || (active && !ready)) _miDesktop.Text = "停止重试";
            else if (otherBusy) _miDesktop.Text = _owner.BusyText;
            else _miDesktop.Text = ready ? "关闭桌面" : "启动桌面";
            _miPopup.Text = popupVis ? "收起小窗" : "打开小窗";
            _miBrowser.Enabled = !busy && (streamAlive || ready);
            _miMode.Text = pinned ? "切换自动显隐" : "切换固定显示";
            DesktopCredentialStatus credential = _owner.CredentialStatus;
            if (credential.Exists)
            {
                _miCredential.Text = (snap.CredentialRejected && !snap.CredentialRetryActive)
                    ? "后台桌面凭据（需更新）"
                    : "后台桌面凭据（已保存）";
            }
            else
            {
                _miCredential.Text = credential.IsError
                    ? "后台桌面凭据（读取失败）"
                    : "后台桌面凭据（未保存）";
            }
            _miCredential.ToolTipText = "保存、更新或清除后台桌面登录凭据";
            _miCredential.Enabled = !stoppingBusy;
            _miDesktop.ToolTipText = FloatForm.IsFailedRetryOutcome(snap.CredentialRetryOutcome)
                && !string.IsNullOrEmpty(snap.LastError)
                ? ("已尝试 " + snap.CredentialRetryAttempts + " 次：" + snap.LastError)
                : "";

            if (_panel.Visible) _panel.RefreshState();
        }

        private static Icon BuildTrayIcon(string key)
        {
            Color accent = Color.FromArgb(120, 132, 150);
            if (key == "active") accent = Color.FromArgb(60, 208, 112);
            else if (key == "ready") accent = Color.FromArgb(74, 163, 255);
            else if (key == "busy") accent = Color.FromArgb(244, 166, 62);

            using (var bmp = new Bitmap(32, 32))
            using (var g = Graphics.FromImage(bmp))
            {
                g.SmoothingMode = SmoothingMode.AntiAlias;
                g.Clear(Color.Transparent);

                using (var bodyBrush = new SolidBrush(Color.FromArgb(24, 31, 44)))
                using (var borderPen = new Pen(accent, 2.4f))
                {
                    var screenRect = new RectangleF(3, 5, 26, 18);
                    using (var path = RoundedRect(screenRect, 4))
                    {
                        g.FillPath(bodyBrush, path);
                        g.DrawPath(borderPen, path);
                    }
                }

                using (var innerBrush = new SolidBrush(Color.FromArgb(46, 62, 88)))
                {
                    g.FillRectangle(innerBrush, 7, 9, 18, 10);
                }

                using (var standPen = new Pen(Color.FromArgb(170, 182, 200), 2.4f))
                {
                    standPen.StartCap = LineCap.Round;
                    standPen.EndCap = LineCap.Round;
                    g.DrawLine(standPen, 16, 23, 16, 27);
                    g.DrawLine(standPen, 10, 27, 22, 27);
                }

                using (var dotBg = new SolidBrush(Color.FromArgb(16, 19, 25)))
                using (var dotBrush = new SolidBrush(accent))
                {
                    g.FillEllipse(dotBg, 20, 17, 11, 11);
                    g.FillEllipse(dotBrush, 22, 19, 7, 7);
                }

                IntPtr hIcon = bmp.GetHicon();
                try
                {
                    using (Icon tmp = Icon.FromHandle(hIcon))
                    {
                        return (Icon)tmp.Clone();
                    }
                }
                finally
                {
                    DestroyIcon(hIcon);
                }
            }
        }

        private static GraphicsPath RoundedRect(RectangleF r, float radius)
        {
            float d = radius * 2;
            var p = new GraphicsPath();
            p.AddArc(r.X, r.Y, d, d, 180, 90);
            p.AddArc(r.Right - d, r.Y, d, d, 270, 90);
            p.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
            p.AddArc(r.X, r.Bottom - d, d, d, 90, 90);
            p.CloseFigure();
            return p;
        }

        public void Dispose()
        {
            if (_disposed) return;
            _disposed = true;
            try { _notifyIcon.Visible = false; } catch { }
            try { _notifyIcon.Dispose(); } catch { }
            try { if (_currentIcon != null) _currentIcon.Dispose(); } catch { }
            try { _menu.Dispose(); } catch { }
            try { if (!_panel.IsDisposed) _panel.Dispose(); } catch { }
        }
    }
}
