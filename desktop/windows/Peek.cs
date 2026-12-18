using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;
using Microsoft.Win32.SafeHandles;

[assembly: AssemblyTitle("Peek")]
[assembly: AssemblyProduct("Peek")]
[assembly: AssemblyVersion("2.2.1.0")]

sealed class Peek : Form
{
    static readonly string DataDir = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Peek Desktop Data");
    const string Instance = @"Local\io.github.liuxiazzz.peek.desktop";
    readonly WebView2 view = new WebView2 { Dock = DockStyle.Fill };
    readonly Label loading = new Label { Text = "Opening Peek...", Dock = DockStyle.Fill, TextAlign = ContentAlignment.MiddleCenter };
    readonly Stopwatch clock = Stopwatch.StartNew();
    readonly Desktop desktop;
    readonly string id = Guid.NewGuid().ToString("N");
    readonly bool initial;
    readonly string compare;
    Uri home;
    bool loaded, finishing, saving, failed;
    long saveStarted;
    FormWindowState previousState;
    Rectangle previousBounds;
    bool fullScreen;
    Keys shortcutDown;

    [STAThread]
    static int Main(string[] args)
    {
        bool smoke = Array.IndexOf(args, "--smoke-test") >= 0;
        try {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Directory.CreateDirectory(DataDir);
            bool first;
            // A second launch activates the most recent window of this application.
            using (var signal = new EventWaitHandle(false, EventResetMode.AutoReset, Instance, out first)) {
                if (!first) {
                    if (smoke) throw new InvalidOperationException("Peek is already running.");
                    signal.Set();
                    return 0;
                }
                using (var app = new Desktop(signal, smoke)) {
                    Application.ThreadException += delegate(object sender, ThreadExceptionEventArgs e) { app.Fail(e.Exception); };
                    app.Start();
                    Application.Run(app);
                    return app.Result;
                }
            }
        } catch (Exception ex) {
            Report(ex, smoke);
            return 1;
        }
    }

    static void Report(Exception ex, bool smoke)
    {
        try { File.WriteAllText(Path.Combine(DataDir, "startup.log"), ex.ToString()); }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
        if (!smoke) MessageBox.Show(ex.Message, "Peek", MessageBoxButtons.OK, MessageBoxIcon.Error);
    }

    // Keep the message loop, browser profile and job alive until the last window closes.
    // A Form passed directly to Application.Run would terminate all the other windows.
    sealed class Desktop : ApplicationContext
    {
        readonly List<Peek> windows = new List<Peek>();
        readonly Worker worker = new Worker();
        readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer { Interval = 250 };
        readonly EventWaitHandle activate;
        readonly string profile;
        Task<CoreWebView2Environment> environment;
        bool stopping, smokeComplete, disposed;
        public readonly bool Smoke;
        public Task<Uri> Ready { get; private set; }
        public int Result = 1;

        public Desktop(EventWaitHandle signal, bool smoke)
        {
            activate = signal;
            Smoke = smoke;
            profile = Path.Combine(DataDir, smoke ? "Smoke" : "Profile");
        }

        public void Start()
        {
            Directory.CreateDirectory(profile);
            Ready = worker.Start(Smoke ? profile : null);
            Open(null, null);
            timer.Tick += Poll;
            timer.Start();
        }

        public Task<CoreWebView2Environment> BrowserEnvironment()
        {
            if (environment == null) environment = CoreWebView2Environment.CreateAsync(null, profile);
            return environment;
        }

        public void Open(Peek source, string ticket)
        {
            if (stopping || (source != null && (source.finishing || source.saving))) return;
            var win = new Peek(this, source == null, ticket);
            if (source != null) {
                var area = Screen.FromControl(source).WorkingArea;
                win.StartPosition = FormStartPosition.Manual;
                if (ticket != null) {
                    source.SetFullScreen(false);
                    source.WindowState = FormWindowState.Normal;
                    int half = area.Width / 2;
                    if (half < source.MinimumSize.Width)
                        source.MinimumSize = win.MinimumSize = new Size(half, source.MinimumSize.Height);
                    source.Bounds = new Rectangle(area.Left, area.Top, half, area.Height);
                    win.Bounds = new Rectangle(area.Left + half, area.Top, area.Width - half, area.Height);
                } else {
                    int width = Math.Min(source.Width, area.Width - 32);
                    int height = Math.Min(source.Height, area.Height - 32);
                    int x = source.Left + 32, y = source.Top + 32;
                    win.Bounds = new Rectangle(x + width > area.Right ? area.Left : Math.Max(area.Left, x),
                        y + height > area.Bottom ? area.Top : Math.Max(area.Top, y), width, height);
                }
            }
            windows.Add(win);
            win.Activated += delegate { windows.Remove(win); windows.Add(win); };
            win.FormClosed += delegate { Closed(win); };
            win.Show();
        }

        void Closed(Peek win)
        {
            windows.Remove(win);
            if (stopping) return;
            if (windows.Count == 0) {
                // Closing the worker pipe below releases all remaining sessions.
                stopping = true;
                timer.Stop();
                if (!win.failed && (!Smoke || smokeComplete)) Result = 0;
                ExitThread();
                return;
            }
            if (win.home != null) Task.Run((Action)win.ReleaseSession);
            if (Smoke && win.initial) {
                var survivor = windows[0];
                survivor.BeginInvoke(new Action(survivor.CheckSurvivor));
            }
        }

        public void CloseFirst(Peek second)
        {
            if (windows.Count != 2 || second.initial) throw new IOException("Expected two desktop windows.");
            var first = windows.Find(w => w.initial);
            if (first == null || first.id == second.id) throw new IOException("Missing original workspace.");
            first.BeginInvoke(new Action(first.Close));
        }

        public void EndSmokeTest()
        {
            if (windows.Count != 1 || windows[0].initial || worker.Exited)
                throw new IOException("Closing the original window interrupted the second workspace.");
            smokeComplete = true;
            windows[0].Close();
        }

        void Poll(object sender, EventArgs e)
        {
            if (stopping || windows.Count == 0) return;
            if (activate.WaitOne(0)) {
                var active = windows[windows.Count - 1];
                if (active.WindowState == FormWindowState.Minimized) active.WindowState = FormWindowState.Normal;
                active.Activate();
            }
            if (worker.Exited) {
                Fail(new IOException("Peek's local service stopped unexpectedly. " + worker.Error));
                return;
            }
            foreach (var win in windows.ToArray()) win.Poll();
        }

        public void Fail(Exception error)
        {
            if (stopping) return;
            stopping = true;
            timer.Stop();
            Result = 1;
            Report(error, Smoke);
            ExitThread();
        }

        protected override void Dispose(bool disposing)
        {
            // Both the WinForms message loop and Main own a disposal path.
            if (disposing && !disposed) {
                disposed = true;
                timer.Dispose();
                worker.Dispose();
            }
            base.Dispose(disposing);
        }
    }

    Peek(Desktop owner, bool first, string ticket)
    {
        desktop = owner;
        initial = first;
        compare = ticket;
        Text = "Peek";
        Icon = System.Drawing.Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        StartPosition = FormStartPosition.CenterScreen;
        var area = Screen.PrimaryScreen.WorkingArea;
        Size = new Size(Math.Min(1320, area.Width), Math.Min(900, area.Height));
        MinimumSize = new Size(480, 400);
        BackColor = Color.White;
        Controls.Add(loading);
        Controls.Add(view);
        Shown += Start;
    }

    async void Start(object sender, EventArgs args)
    {
        try {
            var environment = await desktop.BrowserEnvironment();
            if (finishing) return;
            await view.EnsureCoreWebView2Async(environment);
            home = await desktop.Ready;
            if (finishing) return;
            var browser = view.CoreWebView2;
            browser.Settings.AreBrowserAcceleratorKeysEnabled = false;
            browser.Settings.AreDefaultContextMenusEnabled = false;
            browser.Settings.AreDevToolsEnabled = false;
            browser.NavigationStarting += delegate(object s, CoreWebView2NavigationStartingEventArgs e) {
                if (!IsHub(e.Uri)) e.Cancel = true;
            };
            browser.FrameNavigationStarting += delegate(object s, CoreWebView2NavigationStartingEventArgs e) {
                Uri url;
                if (e.Uri != "about:blank" && !IsLoopback(e.Uri, out url)) e.Cancel = true;
            };
            browser.NewWindowRequested += delegate(object s, CoreWebView2NewWindowRequestedEventArgs e) { e.Handled = true; };
            browser.DocumentTitleChanged += delegate {
                string title = browser.DocumentTitle;
                Text = title != null && title.StartsWith("Peek", StringComparison.Ordinal) ? title : "Peek";
            };
            browser.ContainsFullScreenElementChanged += delegate { SetFullScreen(browser.ContainsFullScreenElement); };
            view.KeyDown += delegate(object s, KeyEventArgs e) {
                if (e.KeyData != Keys.F11 && e.KeyData != (Keys.Control | Keys.N) && e.KeyData != (Keys.Control | Keys.W)) return;
                e.Handled = true;
                if (shortcutDown == e.KeyCode) return;
                shortcutDown = e.KeyCode;
                // WebView2 blocks browser calls inside an accelerator callback.
                if (e.KeyCode == Keys.F11) BeginInvoke(new Action(ToggleFullScreen));
                else if (e.KeyCode == Keys.W) BeginInvoke(new Action(Close));
                else OpenWindow(null);
            };
            view.KeyUp += delegate(object s, KeyEventArgs e) { if (shortcutDown == e.KeyCode) shortcutDown = Keys.None; };
            view.LostFocus += delegate { shortcutDown = Keys.None; };
            browser.WebMessageReceived += OnMessage;
            browser.NavigationCompleted += Loaded;
            browser.Navigate(home.AbsoluteUri + "&w=" + id + (initial ? "" : "&pick=1")
                             + (compare == null ? "" : "&compare=" + compare));
        } catch (WebView2RuntimeNotFoundException) {
            Fail(new InvalidOperationException("Install Microsoft Edge WebView2 Runtime, then reopen Peek."));
        } catch (Exception ex) { Fail(ex); }
    }

    async void ToggleFullScreen()
    {
        if (finishing) return;
        var browser = view.CoreWebView2;
        if (browser.ContainsFullScreenElement) {
            // Keep the viewer's full-screen button and Escape handling in sync.
            await browser.ExecuteScriptAsync("if (document.fullscreenElement) document.exitFullscreen()");
        } else SetFullScreen(!fullScreen);
    }

    void SetFullScreen(bool enabled)
    {
        if (fullScreen == enabled) return;
        fullScreen = enabled;
        if (enabled) {
            var screen = Screen.FromControl(this);
            previousState = WindowState;
            // A maximized window caches the working area, excluding the taskbar.
            WindowState = FormWindowState.Normal;
            previousBounds = Bounds;
            FormBorderStyle = FormBorderStyle.None;
            Bounds = screen.Bounds;
        } else {
            WindowState = FormWindowState.Normal;
            FormBorderStyle = FormBorderStyle.Sizable;
            Bounds = previousBounds;
            WindowState = previousState;
        }
    }

    static bool IsLoopback(string address, out Uri url)
    {
        return Uri.TryCreate(address, UriKind.Absolute, out url) && url.Scheme == "http"
            && url.Host == "127.0.0.1" && url.Port > 0 && url.UserInfo.Length == 0;
    }

    bool IsHub(string address)
    {
        Uri url;
        return IsLoopback(address, out url) && url.Port == home.Port && url.AbsolutePath == "/";
    }

    void ReleaseSession()
    {
        // Only the native window knows its close actually completed. Use the worker's
        // initial address, never a URL supplied by the page or a nested viewer.
        try {
            var endpoint = new Uri(home, "/api/hub/bye" + home.Query + "&w=" + id);
            var req = (HttpWebRequest)WebRequest.Create(endpoint);
            req.Proxy = null;
            req.AllowAutoRedirect = false;
            req.Method = "POST";
            req.ContentLength = 0;
            req.Timeout = 5000;
            using (req.GetResponse()) { }
        } catch (WebException) { } // The last window may already have stopped the worker.
    }

    void OpenWindow(string ticket)
    {
        if (saving || finishing) return;
        BeginInvoke((Action)async delegate {
            if (finishing) return;
            try {
                var browser = view.CoreWebView2;
                if (ticket != null && browser.ContainsFullScreenElement)
                    await browser.ExecuteScriptAsync("if (document.fullscreenElement) document.exitFullscreen()");
                desktop.Open(this, ticket);
            } catch (Exception ex) {
                // A new window failing to open must not discard the current one.
                if (desktop.Smoke) desktop.Fail(ex);
                else if (!finishing) Report(ex, false);
            }
        });
    }

    async void Loaded(object sender, CoreWebView2NavigationCompletedEventArgs e)
    {
        if (finishing) return;
        try {
            if (!e.IsSuccess) {
                if (loaded && e.WebErrorStatus == CoreWebView2WebErrorStatus.OperationCanceled) return;
                throw new IOException("Peek could not load the workspace: " + e.WebErrorStatus);
            }
            if (!loading.IsDisposed) loading.Dispose();
            view.BringToFront();
            view.Focus();
            loaded = true;
            if (desktop.Smoke) {
                string ok = await view.CoreWebView2.ExecuteScriptAsync("!!document.querySelector('#openLocalBtn')?.getClientRects().length");
                if (ok != "true" || Controls.Contains(loading)) throw new IOException("Workspace unavailable or covered.");
                if (!initial) {
                    desktop.CloseFirst(this);
                    return;
                }
                WindowState = FormWindowState.Maximized;
                var screen = Screen.FromControl(this);
                SetFullScreen(true);
                if (Bounds != screen.Bounds) throw new IOException("Full screen did not cover the monitor.");
                SetFullScreen(false);
                if (WindowState != FormWindowState.Maximized) throw new IOException("Maximized state lost.");
                string opened = await view.CoreWebView2.ExecuteScriptAsync(
                    "(() => { const b = document.getElementById('newWindowBtn'); " +
                    "if (!b || !b.getClientRects().length || !b.innerText.trim()) return false; b.click(); return true; })()");
                if (opened != "true") throw new IOException("New Window unavailable on the home screen.");
            }
        } catch (Exception ex) { Fail(ex); }
    }

    async void CheckSurvivor()
    {
        try {
            string ok = await view.CoreWebView2.ExecuteScriptAsync(
                "new URLSearchParams(location.search).get('w') === '" + id + "' && " +
                "new URLSearchParams(location.search).get('pick') === '1' && " +
                "typeof peekPrepareClose === 'function' && !!document.querySelector('#openLocalBtn')?.getClientRects().length");
            if (ok != "true") throw new IOException("Second window unavailable after closing first window.");
            desktop.EndSmokeTest();
        } catch (Exception ex) { Fail(ex); }
    }

    void Poll()
    {
        if (finishing) return;
        if ((!loaded || desktop.Smoke) && clock.ElapsedMilliseconds > 60000) Fail(new TimeoutException("Peek did not start in 60 seconds."));
        else if (saving && clock.ElapsedMilliseconds - saveStarted > 30000) ConfirmExit();
    }

    // Blocking the UI thread here would prevent WebView2 from acknowledging the save.
    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        if (!finishing && loaded && e.CloseReason == CloseReason.UserClosing) {
            e.Cancel = true;
            if (!saving) PrepareClose();
        } else if (!finishing) {
            finishing = true;
        }
        base.OnFormClosing(e);
    }

    async void PrepareClose()
    {
        saving = true;
        saveStarted = clock.ElapsedMilliseconds;
        try {
            string invoked = await view.CoreWebView2.ExecuteScriptAsync(
                "(typeof window.peekPrepareClose === 'function') && (window.peekPrepareClose(), true)");
            if (invoked != "true" && saving) ConfirmExit();
        } catch (Exception) { if (saving) ConfirmExit(); }
    }

    void OnMessage(object sender, CoreWebView2WebMessageReceivedEventArgs e)
    {
        // The top-level CoreWebView2 event excludes messages from child frames.
        if (finishing || !IsHub(e.Source)) return;
        string json = e.WebMessageAsJson;
        if (saving) {
            if (json == "true") Finish();
            else if (json == "false") saving = false;
        } else if (json == "\"new\"") {
            OpenWindow(null);
        } else {
            var match = Regex.Match(json, "\\A\"compare:([a-f0-9]{32})\"\\z");
            if (match.Success) OpenWindow(match.Groups[1].Value);
        }
    }

    void ConfirmExit()
    {
        if (finishing) return;
        saving = false;
        if (desktop.Smoke) { Fail(new IOException("Window save handshake failed.")); return; }
        if (MessageBox.Show(this, "Peek could not confirm that your changes were saved. Close anyway?",
            "Peek", MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) == DialogResult.Yes)
            Finish();
    }

    void Fail(Exception ex) { Finish(ex); }

    void Finish(Exception error = null)
    {
        if (finishing) return;
        finishing = true;
        saving = false;
        failed = error != null;
        // Leave WebView2's callback before opening a modal dialog or disposing the control.
        BeginInvoke((Action)delegate {
            if (error != null) {
                if (desktop.Smoke) { desktop.Fail(error); return; }
                Report(error, false);
            }
            Close();
        });
    }

    sealed class Worker : IDisposable
    {
        readonly TaskCompletionSource<Uri> ready = new TaskCompletionSource<Uri>();
        Process process;
        SafeFileHandle job;
        public volatile string Error = "";
        public bool Exited { get { return process != null && process.HasExited; } }

        public Task<Uri> Start(string smokeDir)
        {
            string core = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "core");
            var info = new ProcessStartInfo(Path.Combine(core, "peek-core.exe"), "--hub --port 0") {
                WorkingDirectory = core, UseShellExecute = false, CreateNoWindow = true,
                RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
            };
            if (smokeDir != null) info.EnvironmentVariables["PEEK_CONFIG_DIR"] = smokeDir;
            job = CreateJobObject(IntPtr.Zero, null);
            var limits = new JobLimits { LimitFlags = 0x2000 }; // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if (job.IsInvalid || !SetInformationJobObject(job, 9, ref limits, Marshal.SizeOf(limits)))
                throw new Win32Exception();
            process = Process.Start(info);
            if (!AssignProcessToJobObject(job, process.Handle)) throw new Win32Exception();
            process.ErrorDataReceived += delegate(object s, DataReceivedEventArgs e) {
                if (!String.IsNullOrEmpty(e.Data)) Error = e.Data;
            };
            process.OutputDataReceived += delegate(object s, DataReceivedEventArgs e) {
                const string prefix = "PEEK_HUB_READY ";
                if (e.Data == null || !e.Data.StartsWith(prefix, StringComparison.Ordinal)) return;
                Uri url;
                if (IsLoopback(e.Data.Substring(prefix.Length).Trim(), out url) && url.AbsolutePath == "/"
                    && url.Query.StartsWith("?t=", StringComparison.Ordinal) && url.Query.Length > 3)
                    ready.TrySetResult(url);
                else ready.TrySetException(new IOException("Invalid local workspace address."));
            };
            process.BeginErrorReadLine();
            process.BeginOutputReadLine();
            return ready.Task;
        }

        public void Dispose()
        {
            try {
                if (process == null) return;
                if (!process.HasExited) {
                    // EOF lets the service stop the viewer, SSH and metadata before the job is reaped.
                    try { process.StandardInput.Close(); } catch (IOException) { }
                    if (!process.WaitForExit(5000)) process.Kill();
                }
            } finally {
                if (job != null) job.Dispose();
                if (process != null) process.Dispose();
            }
        }

        // JOBOBJECT_EXTENDED_LIMIT_INFORMATION. Descendants are cleaned up even after a crash.
        [StructLayout(LayoutKind.Sequential)]
        struct JobLimits
        {
            public long ProcessTime, JobTime;
            public uint LimitFlags;
            public UIntPtr MinWorkingSet, MaxWorkingSet;
            public uint ActiveProcesses;
            public UIntPtr Affinity;
            public uint Priority, Scheduling;
            public ulong ReadOps, WriteOps, OtherOps, ReadBytes, WriteBytes, OtherBytes;
            public UIntPtr ProcessMemory, JobMemory, PeakProcessMemory, PeakJobMemory;
        }

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern SafeFileHandle CreateJobObject(IntPtr attributes, string name);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool SetInformationJobObject(SafeFileHandle job, int kind, ref JobLimits info, int size);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool AssignProcessToJobObject(SafeFileHandle job, IntPtr process);
    }
}
