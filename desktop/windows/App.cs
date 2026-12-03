using System;
using System.IO;
using System.Reflection;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Threading;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.Wpf;
using Microsoft.Win32;

namespace EnGenie.Desktop
{
    internal static class App
    {
        internal static readonly string Version = Assembly.GetExecutingAssembly().GetName().Version.ToString(3);
        internal const string RuntimeHelp = "EnGenie 需要 Microsoft Edge WebView2 Runtime 和 .NET Framework 4.8 或更高版本。请通过公司软件中心安装后重试。\n\nInstall the Microsoft Edge WebView2 Runtime and .NET Framework 4.8 or later from your company software center, then try again.";
        [STAThread]
        private static int Main(string[] args)
        {
            bool probe = Array.IndexOf(args, "--check-runtime") >= 0;
            try {
                string runtime = CoreWebView2Environment.GetAvailableBrowserVersionString();
                object release = Registry.GetValue(@"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full", "Release", 0);
                if (string.IsNullOrEmpty(runtime) || Convert.ToInt32(release) < 528040)
                    throw new InvalidOperationException(RuntimeHelp);
            } catch { if (!probe) MessageBox.Show(RuntimeHelp, "EnGenie"); return 2; }
            try {
                var profile = new LocalProfile();
                if (probe) return ProbeRuntime(profile);
                string key = @"Local\EnGenie.WebView2." + Json.Hash(Encoding.UTF8.GetBytes(profile.DirectoryPath.ToUpperInvariant())).Substring(0, 24);
                using (var signal = new EventWaitHandle(false, EventResetMode.AutoReset, key + ".show"))
                using (var mutex = new Mutex(true, key, out bool first)) {
                    if (!first) { signal.Set(); return 0; }
                    var app = new Application { ShutdownMode = ShutdownMode.OnMainWindowClose };
                    var dock = new DockHost(profile);
                    var registration = ThreadPool.RegisterWaitForSingleObject(signal, (_, __) =>
                        dock.Dispatcher.BeginInvoke(new Action(dock.BringForward)), null, Timeout.Infinite, false);
                    try { return app.Run(dock); }
                    finally { registration.Unregister(null); mutex.ReleaseMutex(); }
                }
            } catch (Exception ex) { if (!probe) MessageBox.Show(ex.Message, "EnGenie"); return 1; }
        }

        // Exercise the same transparent control and drop API before setup replaces a working installation.
        private static int ProbeRuntime(LocalProfile profile)
        {
            var app = new Application { ShutdownMode = ShutdownMode.OnExplicitShutdown };
            using (var view = new WebView2CompositionControl { DefaultBackgroundColor = System.Drawing.Color.Transparent }) {
                var win = new Window { WindowStyle = WindowStyle.None, AllowsTransparency = true, Opacity = 0,
                    ShowActivated = false, ShowInTaskbar = false, Width = 64, Height = 64, Content = view };
                var timeout = new DispatcherTimer { Interval = TimeSpan.FromSeconds(45) };
                timeout.Tick += (_, __) => { timeout.Stop(); app.Shutdown(2); };
                win.Loaded += async (_, __) => {
                    try {
                        var env = await CoreWebView2Environment.CreateAsync(null, Path.Combine(profile.BrowserPath, "dock"));
                        await view.EnsureCoreWebView2Async(env);
                        var loaded = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
                        view.CoreWebView2.NavigationCompleted += (sender, args) => loaded.TrySetResult(args.IsSuccess);
                        view.CoreWebView2.NavigateToString("<!doctype html><title>EnGenie</title>");
                        if (!await loaded.Task) { app.Shutdown(2); return; }
                        var result = await view.CoreWebView2.ExecuteScriptAsync("typeof chrome.webview.postMessageWithAdditionalObjects === 'function'");
                        app.Shutdown(result == "true" ? 0 : 2);
                    } catch { app.Shutdown(2); }
                };
                timeout.Start();
                try { return app.Run(win); } finally { timeout.Stop(); }
            }
        }
    }
}
