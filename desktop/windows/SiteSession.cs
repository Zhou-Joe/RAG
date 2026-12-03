using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.Wpf;

namespace EnGenie.Desktop
{
    internal sealed class SiteSession : IDisposable
    {
        internal readonly string Id = Guid.NewGuid().ToString("N"), Identity;
        internal readonly Uri Base;
        internal HttpService Http { get; private set; }
        private readonly CancellationTokenSource lifetime = new CancellationTokenSource();
        private readonly Dictionary<Window, WebView2> views = new Dictionary<Window, WebView2>();
        private readonly Dictionary<string, Window> windows = new Dictionary<string, Window>();
        private readonly Action<string, object> emit;
        private CoreWebView2Environment environment;
        private CoreWebView2Controller controller;
        private CoreWebView2CookieManager Cookies => controller.CoreWebView2.CookieManager;
        private string language;

        private SiteSession(Uri site, Action<string, object> emit)
        {
            Base = site; this.emit = emit;
            Identity = Json.Hash(Encoding.UTF8.GetBytes(site.AbsoluteUri)).Substring(0, 32);
        }
        internal static async Task<SiteSession> Create(string address, string language, string profiles, IntPtr parent, Action<string, object> emit)
        {
            if (!Uri.TryCreate(address, UriKind.Absolute, out var uri) || !HttpService.IsWeb(uri) ||
                uri.Host == DockHost.Domain || uri.Fragment.Length != 0 || uri.Query.Length != 0 || !address.EndsWith("/"))
                throw new InvalidDataException("请输入完整的 HTTP 或 HTTPS 服务地址，可包含部署路径。");
            var site = new SiteSession(uri, emit);
            try {
                site.environment = await CoreWebView2Environment.CreateAsync(null, Path.Combine(profiles, "site-" + site.Identity));
                site.controller = await site.environment.CreateCoreWebView2ControllerAsync(parent);
                site.controller.IsVisible = false;
                site.controller.CoreWebView2.Settings.IsWebMessageEnabled = false;
                site.Http = new HttpService(uri, site.CookieHeader, site.ReceiveCookies, site.lifetime.Token);
                site.SetLanguage(language);
                return site;
            } catch { site.Dispose(); throw; }
        }
        private async Task<string> CookieHeader(Uri uri)
        {
            var cookies = await Cookies.GetCookiesAsync(uri.AbsoluteUri);
            return string.Join("; ", cookies.OrderByDescending(c => c.Path.Length).Select(c => c.Name + "=" + c.Value));
        }
        private void ReceiveCookies(Uri uri, IEnumerable<string> updates)
        {
            // Django issues its CSRF cookie on the libraries GET; authentication cookies come from the actual sign-in window.
            foreach (var header in updates) {
                var jar = new CookieContainer();
                jar.SetCookies(uri, header);
                foreach (Cookie c in jar.GetCookies(uri)) {
                    var copy = Cookies.CreateCookie(c.Name, c.Value, c.Domain, c.Path);
                    copy.IsSecure = c.Secure; copy.IsHttpOnly = c.HttpOnly;
                    if (c.Expires != DateTime.MinValue) copy.Expires = c.Expires.ToUniversalTime();
                    Cookies.AddOrUpdateCookie(copy);
                }
            }
        }
        internal void SetLanguage(string value)
        {
            language = value == "en" ? "en" : "zh-hans";
            var cookie = Cookies.CreateCookie("fos_language", language, Base.Host, "/");
            cookie.IsSecure = Base.Scheme == "https"; cookie.IsHttpOnly = false;
            cookie.Expires = DateTime.UtcNow.AddYears(1); cookie.SameSite = CoreWebView2CookieSameSiteKind.Lax;
            Cookies.AddOrUpdateCookie(cookie);
            foreach (var view in views.Values.ToArray()) ApplyLanguage(view.CoreWebView2);
        }
        private async void ApplyLanguage(CoreWebView2 page)
        {
            if (page == null || !Uri.TryCreate(page.Source, UriKind.Absolute, out var uri) || !Base.IsBaseOf(uri)) return;
            try {
                await page.ExecuteScriptAsync("(()=>{if(!location.href.startsWith(" + Json.Encode(Base.AbsoluteUri) +
                    "))return;const l=" + Json.Encode(language) + ";let s=document.getElementById('engenie-desktop-language');" +
                    "if(!s){s=document.createElement('style');s.id='engenie-desktop-language';s.textContent='[data-language-toggle]{display:none!important}';document.head.append(s)}" +
                    "localStorage.setItem('fos-language',l);if(document.documentElement.dataset.language!==l)dispatchEvent(new StorageEvent('storage',{key:'fos-language',newValue:l}))})()");
            } catch (Exception) when (lifetime.IsCancellationRequested || !views.Values.Any(v => v.CoreWebView2 == page)) { }
            catch (System.Runtime.InteropServices.COMException) { /* The document was navigated away. */ }
        }
        private static bool AllowedNavigation(string address) => address == "about:blank" ||
            Uri.TryCreate(address, UriKind.Absolute, out var uri) && HttpService.IsWeb(uri) && uri.Host != DockHost.Domain;
        internal async Task Open(string kind, long id)
        {
            string route;
            switch (kind) {
                case "home": route = ""; break;
                case "chat": route = "kb/ask/?embed=1"; break;
                case "reports": route = "kb/desktop/reports/" + (id > 0 ? id + "/" : ""); break;
                default: throw new InvalidDataException("未知窗口。");
            }
            var address = new Uri(Base, route).AbsoluteUri;
            if (windows.TryGetValue(kind, out var existing)) {
                if (existing.WindowState == WindowState.Minimized) existing.WindowState = WindowState.Normal;
                existing.Activate();
                var page = views[existing].CoreWebView2;
                if (page != null && (kind == "reports" || (kind == "home" && page.Source != address) ||
                    string.IsNullOrEmpty(page.Source) || page.Source.StartsWith("chrome-error:", StringComparison.Ordinal)))
                    page.Navigate(address);
                return;
            }
            var view = await Browser(kind);
            view.Navigate(address);
        }
        private async Task<CoreWebView2> Browser(string kind)
        {
            lifetime.Token.ThrowIfCancellationRequested();
            var browser = new WebView2();
            var win = new Window { Title = "EnGenie", Width = 840, Height = 780, MinWidth = 430, MinHeight = 420,
                Content = browser, WindowStartupLocation = WindowStartupLocation.CenterScreen };
            views.Add(win, browser);
            if (kind != null) windows.Add(kind, win);
            win.Closed += (_, __) => { views.Remove(win); if (kind != null) windows.Remove(kind); browser.Dispose(); };
            win.Show();
            try {
                await browser.EnsureCoreWebView2Async(environment);
                lifetime.Token.ThrowIfCancellationRequested();
                var page = browser.CoreWebView2;
                page.Settings.AreHostObjectsAllowed = false; page.Settings.IsWebMessageEnabled = false;
                page.NavigationStarting += (_, e) => { if (!AllowedNavigation(e.Uri)) e.Cancel = true; };
                page.PermissionRequested += (_, e) => e.State = CoreWebView2PermissionState.Deny;
                page.DocumentTitleChanged += (_, __) => win.Title = string.IsNullOrWhiteSpace(page.DocumentTitle) ? "EnGenie" : page.DocumentTitle;
                page.NavigationCompleted += (_, e) => {
                    if (!e.IsSuccess || !Uri.TryCreate(page.Source, UriKind.Absolute, out var uri) || !Base.IsBaseOf(uri)) return;
                    ApplyLanguage(page);
                    if (kind == "reports" && e.HttpStatusCode >= 200 && e.HttpStatusCode < 300 &&
                        new Uri(Base, "kb/desktop/reports/").IsBaseOf(uri))
                        emit("inboxRead", new { session = Id });
                    else emit("siteLoaded", new { session = Id, login = uri.AbsolutePath.StartsWith(new Uri(Base, "accounts/login/").AbsolutePath, StringComparison.Ordinal) });
                };
                page.NewWindowRequested += async (_, e) => {
                    var deferred = e.GetDeferral();
                    try {
                        if (AllowedNavigation(e.Uri)) e.NewWindow = await Browser(null);
                    } catch (Exception ex) { if (!lifetime.IsCancellationRequested) MessageBox.Show(ex.Message, "EnGenie"); }
                    finally { e.Handled = true; deferred.Complete(); }
                };
                page.WindowCloseRequested += (_, __) => win.Dispatcher.BeginInvoke(new Action(win.Close));
                return page;
            } catch { if (views.ContainsKey(win)) win.Close(); throw; }
        }
        internal async Task<bool> SignOut()
        {
            foreach (var window in views.Keys.ToArray()) window.Close();
            bool confirmed = false;
            try {
                var cookies = await Cookies.GetCookiesAsync(Http.Endpoint("accounts/logout/").AbsoluteUri);
                confirmed = await Http.SignOut(cookies.FirstOrDefault(c => c.Name == "csrftoken")?.Value);
            }
            catch (CookieException) { }
            catch (System.Net.Http.HttpRequestException) { }
            catch (OperationCanceledException) { }
            finally {
                lifetime.Cancel();
                Cookies.DeleteAllCookies();
                await controller.CoreWebView2.Profile.ClearBrowsingDataAsync(CoreWebView2BrowsingDataKinds.AllSite |
                    CoreWebView2BrowsingDataKinds.DiskCache);
            }
            return confirmed;
        }
        internal void CloseReports() { if (windows.TryGetValue("reports", out var window)) window.Close(); }
        public void Dispose()
        {
            lifetime.Cancel();
            foreach (var window in views.Keys.ToArray()) window.Close();
            controller?.Close();
            Http?.Dispose();
        }
    }
}
