using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Interop;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.Wpf;
using Microsoft.Win32;
using Forms = System.Windows.Forms;

namespace EnGenie.Desktop
{
    using Map = Dictionary<string, object>;

    internal sealed class DockHost : Window
    {
        internal const string Domain = "dock.engenie.invalid";
        private const string Page = "https://" + Domain + "/dock.html";
        private static readonly string Ui = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "ui");
        private readonly WebView2CompositionControl view = new WebView2CompositionControl();
        private readonly LocalProfile profile;
        private readonly Forms.NotifyIcon tray;
        private readonly Forms.ContextMenuStrip menu = new Forms.ContextMenuStrip();
        private readonly Icon icon;
        private readonly Bitmap atlas;
        private IntPtr handle;
        private DockPosition position;
        private SiteSession site;
        private bool english, closed;
        private int connections;
        private string noticeUser, noticeSession, downloaded;
        private long noticeId;
        private CancellationTokenSource download;

        internal DockHost(LocalProfile profile)
        {
            this.profile = profile;
            Title = "EnGenie"; Width = 104; Height = 104;
            WindowStyle = WindowStyle.None; AllowsTransparency = true; Background = System.Windows.Media.Brushes.Transparent;
            ResizeMode = ResizeMode.NoResize; Topmost = true; ShowInTaskbar = false; ShowActivated = false;
            view.DefaultBackgroundColor = Color.Transparent;
            AllowDrop = true; view.AllowDrop = true;
            Content = view;
            // Unhandled Explorer drops on the WPF surface use the same queue as File drops inside WebView2.
            DragOver += (_, e) => {
                if (!e.Data.GetDataPresent(DataFormats.FileDrop)) return;
                e.Effects = DragDropEffects.Copy; e.Handled = true;
            };
            Drop += (_, e) => {
                if (!(e.Data.GetData(DataFormats.FileDrop) is string[] paths)) return;
                e.Handled = true; Emit("files", Describe(paths));
            };
            icon = System.Drawing.Icon.ExtractAssociatedIcon(System.Reflection.Assembly.GetExecutingAssembly().Location);
            atlas = new Bitmap(Path.Combine(Ui, "assets", "menu-icons.png"));
            tray = new Forms.NotifyIcon { Icon = icon, Text = "EnGenie", ContextMenuStrip = menu, Visible = true };
            tray.DoubleClick += (_, __) => BringForward();
            tray.BalloonTipClicked += (_, __) => { if (noticeSession == site?.Id && noticeUser != null)
                Emit("openReport", new { session = noticeSession, user = noticeUser, id = noticeId > 0 ? (long?)noticeId : null }); };
            BuildMenu();
            Loaded += async (_, __) => {
                try {
                    handle = new WindowInteropHelper(this).Handle;
                    position = new DockPosition(handle, Emit);
                    position.Layout();
                    var environment = await CoreWebView2Environment.CreateAsync(null, Path.Combine(profile.BrowserPath, "dock"));
                    await view.EnsureCoreWebView2Async(environment);
                    var core = view.CoreWebView2;
                    core.Settings.AreHostObjectsAllowed = false; core.Settings.AreDefaultContextMenusEnabled = false;
                    core.Settings.IsStatusBarEnabled = false; core.Settings.IsZoomControlEnabled = false;
                    core.SetVirtualHostNameToFolderMapping(Domain, Ui, CoreWebView2HostResourceAccessKind.Deny);
                    core.NavigationStarting += (_, e) => { if (e.Uri != Page) e.Cancel = true; };
                    core.FrameNavigationStarting += (_, e) => e.Cancel = true;
                    core.NewWindowRequested += (_, e) => e.Handled = true;
                    core.DownloadStarting += (_, e) => e.Cancel = true;
                    core.PermissionRequested += (_, e) => e.State = CoreWebView2PermissionState.Deny;
                    core.WebMessageReceived += Received;
                    core.Navigate(Page);
                    SystemEvents.DisplaySettingsChanged += DisplayChanged;
                } catch (Exception ex) { if (!closed) { MessageBox.Show(App.RuntimeHelp + "\n\n" + ex.Message, "EnGenie"); Close(); } }
            };
        }
        private void DisplayChanged(object sender, EventArgs e) => Dispatcher.BeginInvoke(new Action(() => position?.Layout()));
        internal void BringForward()
        {
            if (closed) return;
            Activate(); Emit("command", new { name = "panel", data = "actions" });
        }
        private void BuildMenu()
        {
            while (menu.Items.Count > 0) { var previous = menu.Items[0]; menu.Items.RemoveAt(0); previous.Image?.Dispose(); previous.Dispose(); }
            void Item(string zh, string en, int column, string name, string data = null)
            {
                var image = atlas.Clone(new Rectangle(32 * column, 0, 32, 32), atlas.PixelFormat);
                menu.Items.Add(english ? en : zh, image, (_, __) => Emit("command", new { name, data }));
            }
            Item("打开主页", "Open home", 0, "home"); Item("打开聊天", "Open chat", 1, "chat");
            Item("上传文件", "Upload files", 2, "panel", "uploads"); Item("投递收件箱", "Report inbox", 3, "reports");
            Item("设置", "Settings", 4, "panel", "settings"); Item("检查更新", "Check for updates", 5, "checkUpdate");
            menu.Items.Add(new Forms.ToolStripSeparator()); Item("退出 EnGenie", "Quit EnGenie", 6, "quit");
        }
        private void Publish(object message)
        {
            if (!closed && view.CoreWebView2?.Source == Page) view.CoreWebView2.PostWebMessageAsJson(Json.Encode(message));
        }
        private void ClearNotice()
        {
            if (noticeUser == null) return;
            noticeUser = null; noticeSession = null;
            tray.Visible = false; tray.Visible = true;
        }
        private void Emit(string name, object data)
        {
            if (!Dispatcher.CheckAccess()) { Dispatcher.BeginInvoke(new Action(() => Emit(name, data))); return; }
            Publish(new { @event = name, data });
        }
        private void Received(object sender, CoreWebView2WebMessageReceivedEventArgs e)
        {
            if (closed || e.Source != Page) return;
            var message = Json.Parse(e.WebMessageAsJson);
            string method = message.Text("method");
            var id = message.Number("id");
            // Consume the COM event objects on this thread before opening a modal dialog or awaiting site operations.
            string[] files = method == "drop" ? e.AdditionalObjects.OfType<CoreWebView2File>().Select(f => f.Path).ToArray() : null;
            Dispatcher.BeginInvoke(new Action(async () => {
                try { var result = await Dispatch(method, message.Object("data") ?? new Map(), files); Publish(new { id, result }); }
                catch (Exception ex) { if (!closed) Publish(new { id, error = ex.Message, status = (ex as ServiceFailure)?.Status ?? 0 }); }
            }));
        }
        private static object Describe(IEnumerable<string> paths)
        {
            var files = new List<object>(); var skipped = new List<string>();
            foreach (string path in paths) {
                try {
                    var file = new FileInfo(path);
                    if (!file.Exists) { skipped.Add(file.Name); continue; }
                    files.Add(new { path = file.FullName, name = file.Name, size = file.Length, mtime = (file.LastWriteTimeUtc.Ticks - 621355968000000000L) / 10000.0 });
                } catch (IOException) { skipped.Add(Path.GetFileName(path)); }
                catch (UnauthorizedAccessException) { skipped.Add(Path.GetFileName(path)); }
            }
            return new { files, skipped };
        }
        private async Task<object> Dispatch(string method, Map data, string[] files)
        {
            switch (method) {
                case "start":
                    var raw = profile.Read(); var state = raw == null ? null : Json.Parse(raw);
                    position.Restore(state);
                    string address = Environment.GetEnvironmentVariable("ENGENIE_SERVER") ?? Bundled.Server();
                    return new { profile = state, version = App.Version, target = DockPosition.Target, server = address,
                        bundled = address != null && Environment.GetEnvironmentVariable("ENGENIE_SERVER") == null };
                case "save": profile.Save(data.Text("json")); return null;
                case "layout": position.Resize((int)data.Number("width"), (int)data.Number("height")); return null;
                case "dragStart": case "dragMove": case "dragEnd": position.Drag(method); return null;
                case "menu": menu.Show(Forms.Cursor.Position); return null;
                case "quit": _ = Dispatcher.BeginInvoke(new Action(Close)); return null;
                case "language": english = data.Text("language") == "en"; BuildMenu(); site?.SetLanguage(data.Text("language")); return null;
                case "drop": return Describe(files);
                case "pick":
                    var picker = new OpenFileDialog { Multiselect = true, CheckFileExists = true, Title = english ? "Choose files" : "选择文件" };
                    return picker.ShowDialog(this) == true ? Describe(picker.FileNames) : null;
                case "connect":
                    int generation = ++connections;
                    var next = await SiteSession.Create(data.Text("base"), data.Text("language"), profile.BrowserPath, handle, Emit);
                    if (closed || generation != connections) { next.Dispose(); throw new OperationCanceledException(); }
                    var previous = site; site = next; previous?.Dispose(); download?.Cancel(); downloaded = null; ClearNotice();
                    return new { session = next.Id, identity = next.Identity };
            }
            var current = site;
            if (current == null || current.Id != data.Text("session")) throw new InvalidOperationException("服务已切换，请重新选库。");
            string user = data.Text("user") ?? "";
            switch (method) {
                case "signOut":
                    ClearNotice(); download?.Cancel(); downloaded = null;
                    return await current.SignOut();
                case "json":
                    string route = data.Text("route");
                    if (route != "kb/desktop/libraries/" && route != "desktop/releases/latest/" + DockPosition.Target + "/") throw new InvalidDataException();
                    return await current.Http.Get(route);
                case "progress":
                    var ids = ((IEnumerable)data["ids"]).Cast<string>().ToArray();
                    if (ids.Length > 50 || ids.Any(i => !Guid.TryParse(i, out _))) throw new InvalidDataException();
                    return await current.Http.Get("kb/desktop/progress/?" + string.Join("&", ids.Select(i => "id=" + i)), user);
                case "reports":
                    return await current.Http.Get("kb/desktop/reports/updates/?user=" + Uri.EscapeDataString(user) + "&after=" + (long)data.Number("after"));
                case "post":
                    var job = data.Object("job");
                    await current.Http.Post(job, data.Text("csrf"), Equals(data["retry"], true),
                        bytes => Emit("uploadProgress", new { session = current.Id, job = job.Text("id"), bytes }));
                    return null;
                case "open": await current.Open(data.Text("kind"), (long)data.Number("id")); return null;
                case "notice":
                    ClearNotice();
                    noticeUser = user; noticeSession = current.Id; noticeId = (long)data.Number("id");
                    tray.ShowBalloonTip(8000, data.Text("title"), data.Text("body"), Forms.ToolTipIcon.Info); return null;
                case "dismissNotices": ClearNotice(); current.CloseReports(); return null;
                case "download": return await Download(current, data.Object("release"));
                case "cancelDownload": download?.Cancel(); return null;
                case "reveal":
                    if (downloaded != null && File.Exists(downloaded)) Process.Start("explorer.exe", "/select,\"" + downloaded + "\"");
                    return null;
                default: throw new InvalidDataException("未知操作。");
            }
        }
        private async Task<bool> Download(SiteSession current, Map release)
        {
            string version = release.Text("version"), target = release.Text("target");
            if (download != null || target != DockPosition.Target || !Regex.IsMatch(version ?? "", @"^\d{1,6}\.\d{1,6}\.\d{1,6}$")) throw new InvalidDataException();
            var installer = release.Object("installer"); bool exe = installer != null;
            string extension = exe ? "exe" : "zip";
            var dialog = new SaveFileDialog { FileName = "EnGenie-" + version + "-" + target + "." + extension,
                Filter = "EnGenie (*." + extension + ")|*." + extension, DefaultExt = "." + extension, AddExtension = true };
            if (dialog.ShowDialog(this) != true) return false;
            using (var token = new CancellationTokenSource()) {
                download = token; downloaded = null;
                void Progress(int percent) => Emit("updateProgress", new { session = current.Id, percent });
                try {
                    Progress(0);
                    await current.Http.Download("desktop/releases/" + version + "/" + target + (exe ? "/installer/" : "/download/"),
                        installer ?? release, dialog.FileName, exe, token.Token, Progress);
                    if (site == current) downloaded = dialog.FileName;
                    return true;
                } catch (OperationCanceledException) when (token.IsCancellationRequested) { return false; }
                finally { if (download == token) download = null; }
            }
        }
        protected override void OnClosed(EventArgs e)
        {
            closed = true; SystemEvents.DisplaySettingsChanged -= DisplayChanged;
            site?.Dispose(); download?.Cancel(); tray.Visible = false; tray.Dispose(); menu.Dispose();
            icon?.Dispose(); atlas.Dispose(); view.Dispose(); base.OnClosed(e);
        }
    }
}
