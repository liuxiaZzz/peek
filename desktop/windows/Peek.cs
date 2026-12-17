using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;
using Microsoft.Win32.SafeHandles;

[assembly: AssemblyTitle("Peek")]
[assembly: AssemblyProduct("Peek")]
[assembly: AssemblyVersion("2.2.0.0")]

sealed class Peek : Form
{
    static readonly string DataDir = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Peek Desktop Data");
    const string Instance = @"Local\io.github.liuxiazzz.peek.desktop";
    readonly WebView2 view = new WebView2 { Dock = DockStyle.Fill };
    readonly Label loading = new Label { Text = "Opening Peek...", Dock = DockStyle.Fill, TextAlign = ContentAlignment.MiddleCenter };
    readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer { Interval = 250 };
    readonly Stopwatch clock = Stopwatch.StartNew();
    readonly EventWaitHandle activate;
    readonly bool smoke;
    readonly Worker worker = new Worker();
    Uri home;
    bool loaded, finishing, saving;
    long saveStarted;
    int result = 1;
    FormWindowState previousState;
    Rectangle previousBounds;
    bool fullScreen, f11Down;

    [STAThread]
    static int Main(string[] args)
    {
        bool smoke = Array.IndexOf(args, "--smoke-test") >= 0;
        try {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Directory.CreateDirectory(DataDir);
            bool first;
            // The named event lives exactly as long as the window. A second launch focuses it.
            using (var signal = new EventWaitHandle(false, EventResetMode.AutoReset, Instance, out first)) {
                if (!first) {
                    if (smoke) throw new InvalidOperationException("Peek is already running.");
                    signal.Set();
                    return 0;
                }
                using (var app = new Peek(signal, smoke)) {
                    Application.ThreadException += delegate(object sender, ThreadExceptionEventArgs e) { app.Fail(e.Exception); };
                    try { Application.Run(app); }
                    finally { app.timer.Dispose(); app.worker.Dispose(); }
                    return app.result;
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

    Peek(EventWaitHandle signal, bool smokeTest)
    {
        activate = signal;
        smoke = smokeTest;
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
        timer.Tick += Poll;
        timer.Start();
    }

    async void Start(object sender, EventArgs args)
    {
        try {
            var folder = Path.Combine(DataDir, smoke ? "Smoke" : "Profile");
            var ready = worker.Start(smoke ? folder : null);
            var environment = await CoreWebView2Environment.CreateAsync(null, folder);
            if (finishing) return;
            await view.EnsureCoreWebView2Async(environment);
            home = await ready;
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
            browser.ContainsFullScreenElementChanged += delegate { SetFullScreen(browser.ContainsFullScreenElement); };
            view.KeyDown += delegate(object s, KeyEventArgs e) {
                if (e.KeyData != Keys.F11) return;
                e.Handled = true;
                if (f11Down) return;
                f11Down = true;
                // WebView2 blocks browser calls inside an accelerator callback.
                BeginInvoke(new Action(ToggleFullScreen));
            };
            view.KeyUp += delegate(object s, KeyEventArgs e) { if (e.KeyCode == Keys.F11) f11Down = false; };
            view.LostFocus += delegate { f11Down = false; };
            browser.WebMessageReceived += OnMessage;
            browser.NavigationCompleted += Loaded;
            browser.Navigate(home.AbsoluteUri);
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
            if (smoke) {
                string ok = await view.CoreWebView2.ExecuteScriptAsync("!!document.querySelector('#openLocalBtn')?.getClientRects().length");
                if (ok != "true" || Controls.Contains(loading)) throw new IOException("Workspace unavailable or covered.");
                WindowState = FormWindowState.Maximized;
                var screen = Screen.FromControl(this);
                SetFullScreen(true);
                if (Bounds != screen.Bounds) throw new IOException("Full screen did not cover the monitor.");
                SetFullScreen(false);
                if (WindowState != FormWindowState.Maximized) throw new IOException("Maximized state lost.");
                loaded = true;
                Close();
            } else loaded = true;
        } catch (Exception ex) { Fail(ex); }
    }

    void Poll(object sender, EventArgs args)
    {
        if (finishing) return;
        if (activate.WaitOne(0)) {
            if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
            Activate();
        }
        if (worker.Exited) Fail(new IOException("Peek's local service stopped unexpectedly. " + worker.Error));
        else if (!loaded && clock.ElapsedMilliseconds > 60000) Fail(new TimeoutException("Peek did not start in 60 seconds."));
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
            result = smoke ? 1 : 0;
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
        if (!saving || !IsHub(e.Source)) return;
        if (e.WebMessageAsJson == "true") Finish();
        else if (e.WebMessageAsJson == "false") saving = false;
    }

    void ConfirmExit()
    {
        if (finishing) return;
        saving = false;
        if (MessageBox.Show(this, "Peek could not confirm that your changes were saved. Close anyway?",
            "Peek", MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) == DialogResult.Yes)
            Finish();
    }

    void Fail(Exception ex) { Finish(ex); }

    void Finish(Exception error = null)
    {
        if (finishing) return;
        finishing = true;
        result = error == null ? 0 : 1;
        // Leave WebView2's callback before opening a modal dialog or disposing the control.
        BeginInvoke((Action)delegate {
            if (error != null) Report(error, smoke);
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
