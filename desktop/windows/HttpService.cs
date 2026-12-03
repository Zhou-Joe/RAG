using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace EnGenie.Desktop
{
    using Map = Dictionary<string, object>;

    internal sealed class ServiceFailure : Exception
    {
        internal int Status { get; }
        internal ServiceFailure(int status, string message) : base(message) { Status = status; }
    }

    internal sealed class HttpService : IDisposable
    {
        internal readonly Uri Base;
        private readonly HttpClient http;
        private readonly Func<Uri, Task<string>> cookies;
        private readonly Action<Uri, IEnumerable<string>> receiveCookies;
        private readonly CancellationToken lifetime;

        internal HttpService(Uri site, Func<Uri, Task<string>> cookies, Action<Uri, IEnumerable<string>> receiveCookies, CancellationToken lifetime)
        {
            Base = site;
            this.cookies = cookies;
            this.receiveCookies = receiveCookies;
            this.lifetime = lifetime;
            http = new HttpClient(new HttpClientHandler { UseCookies = false, AllowAutoRedirect = false,
                AutomaticDecompression = DecompressionMethods.GZip | DecompressionMethods.Deflate }) { Timeout = Timeout.InfiniteTimeSpan };
        }

        internal static bool IsWeb(Uri value) => value != null && value.IsAbsoluteUri &&
            (value.Scheme == Uri.UriSchemeHttp || value.Scheme == Uri.UriSchemeHttps) && value.UserInfo.Length == 0;
        internal Uri Endpoint(string route)
        {
            if (string.IsNullOrEmpty(route) || !Uri.TryCreate(Base, route, out var uri) ||
                !IsWeb(uri) || !Base.IsBaseOf(uri) || route.StartsWith("/") || route.Contains("\\") || uri.Fragment.Length != 0)
                throw new InvalidDataException("无效的站点路径。");
            return uri;
        }

        private async Task<HttpResponseMessage> Send(HttpRequestMessage request, CancellationToken token)
        {
            token.ThrowIfCancellationRequested();
            var cookie = await cookies(request.RequestUri);
            token.ThrowIfCancellationRequested();
            if (!string.IsNullOrEmpty(cookie)) request.Headers.TryAddWithoutValidation("Cookie", cookie);
            var reply = await http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, token);
            try {
                token.ThrowIfCancellationRequested();
                if (reply.Headers.TryGetValues("Set-Cookie", out var updates)) receiveCookies(request.RequestUri, updates);
                return reply;
            } catch { reply.Dispose(); throw; }
        }
        private static async Task<Map> ReadJson(HttpResponseMessage response, CancellationToken token)
        {
            var code = (int)response.StatusCode;
            if (code == 401 || (code >= 300 && code < 400)) throw new ServiceFailure(401, "请登录 EnGenie 后继续。");
            Map result = null;
            using (var stream = await response.Content.ReadAsStreamAsync())
            using (var buffer = new MemoryStream()) {
                byte[] bytes = new byte[16384];
                int n;
                while ((n = await stream.ReadAsync(bytes, 0, bytes.Length, token)) != 0) {
                    if (buffer.Length + n > 4 * 1024 * 1024) throw new InvalidDataException("服务器响应过大。");
                    buffer.Write(bytes, 0, n);
                }
                try { result = Json.Parse(Encoding.UTF8.GetString(buffer.ToArray())); }
                catch (ArgumentException) { }
                catch (InvalidOperationException) { }
            }
            if (code == 403 && result == null) throw new ServiceFailure(401, "登录会话需要刷新。");
            if (!response.IsSuccessStatusCode || result == null)
                throw new ServiceFailure(code, result.Text("message") ?? "服务请求失败（" + code + "）。");
            return result;
        }

        internal async Task<bool> SignOut(string csrf)
        {
            if (string.IsNullOrEmpty(csrf)) return false;
            using (var timer = CancellationTokenSource.CreateLinkedTokenSource(lifetime))
            using (var request = new HttpRequestMessage(HttpMethod.Post, Endpoint("accounts/logout/"))) {
                timer.CancelAfter(5000);
                request.Content = new ByteArrayContent(new byte[0]);
                request.Headers.Referrer = Base; request.Headers.Add("Origin", Base.GetLeftPart(UriPartial.Authority));
                request.Headers.Add("X-CSRFToken", csrf);
                using (var response = await Send(request, timer.Token)) {
                    if ((int)response.StatusCode >= 400) return false;
                    var door = Endpoint("_auth/logout");
                    if (response.Headers.Location != null && new Uri(request.RequestUri, response.Headers.Location) == door) {
                        using (var exit = new HttpRequestMessage(HttpMethod.Get, door))
                        using (var result = await Send(exit, timer.Token)) return (int)result.StatusCode < 400;
                    }
                    return true;
                }
            }
        }

        internal async Task<Map> Get(string route, string user = null)
        {
            using (var timer = CancellationTokenSource.CreateLinkedTokenSource(lifetime))
            using (var request = new HttpRequestMessage(HttpMethod.Get, Endpoint(route))) {
                timer.CancelAfter(20000);
                if (user != null) request.Headers.Add("X-EnGenie-User", user);
                using (var response = await Send(request, timer.Token)) return await ReadJson(response, timer.Token);
            }
        }

        internal async Task Post(Map job, string csrf, bool retry, Action<long> progress)
        {
            if (job.Text("base") != Base.AbsoluteUri || !Guid.TryParse(job.Text("id"), out var id) ||
                string.IsNullOrEmpty(job.Text("user")) || string.IsNullOrEmpty(job.Text("slug")) || string.IsNullOrEmpty(csrf))
                throw new ServiceFailure(422, "待上传文件已变化，请重新选择。");
            bool grouped = job.ContainsKey("members");
            string action = retry ? "retry" : grouped ? "record" : "upload";
            var uri = Endpoint("kb/desktop/" + Uri.EscapeDataString(job.Text("slug")) + "/" + action + "/" + id + "/");
            using (var timer = CancellationTokenSource.CreateLinkedTokenSource(lifetime))
            using (var request = new HttpRequestMessage(HttpMethod.Post, uri)) {
                timer.CancelAfter(120000);
                request.Headers.Referrer = Base;
                request.Headers.Add("Origin", Base.GetLeftPart(UriPartial.Authority));
                request.Headers.Add("X-CSRFToken", csrf);
                request.Headers.Add("X-EnGenie-User", job.Text("user"));
                request.Headers.Accept.ParseAdd("application/json");
                if (retry) request.Content = new ByteArrayContent(new byte[0]);
                else {
                    var parts = new MultipartFormDataContent("EnGenie" + Guid.NewGuid().ToString("N"));
                    request.Content = parts;
                    var members = grouped ? ((IEnumerable)job["members"]).Cast<Map>().ToArray() : new[] { job };
                    if (grouped) {
                        parts.Add(new StringContent(job.Text("name")), "item_name");
                        parts.Add(new StringContent(members.Length.ToString(CultureInfo.InvariantCulture)), "file_count");
                    } else if (job.TryGetValue("splitReports", out var split) && Equals(split, true))
                        parts.Add(new StringContent("1"), "split_pdf_reports");
                    long total = 0;
                    var clock = Stopwatch.StartNew();
                    foreach (var file in members) {
                        parts.Add(new UploadFile(file, timer.Token, count => {
                            total += count;
                            timer.CancelAfter(120000);
                            if (clock.ElapsedMilliseconds >= 150) { clock.Restart(); progress(total); }
                        }));
                    }
                }
                try {
                    using (var response = await Send(request, timer.Token)) await ReadJson(response, timer.Token);
                } catch (HttpRequestException ex) when (ex.GetBaseException() is ServiceFailure) {
                    throw new ServiceFailure(422, ex.GetBaseException().Message);
                }
            }
        }

        private sealed class UploadFile : HttpContent
        {
            private readonly Map source;
            private readonly long length;
            private readonly Action<int> progress;
            private readonly CancellationToken token;
            internal UploadFile(Map source, CancellationToken token, Action<int> progress)
            {
                this.source = source; this.progress = progress; this.token = token;
                length = checked((long)source.Number("size"));
                var name = Path.GetFileName(source.Text("name")).Replace('"', '_').Replace('\r', '_').Replace('\n', '_');
                Headers.ContentType = new MediaTypeHeaderValue("application/octet-stream");
                Headers.ContentDisposition = new ContentDispositionHeaderValue("form-data") { Name = "\"file\"",
                    FileName = "\"" + Regex.Replace(name, @"[^\x20-\x7E]", "_") + "\"", FileNameStar = name };
                Check();
            }
            private void Check()
            {
                var file = new FileInfo(source.Text("path"));
                if (!file.Exists) throw new ServiceFailure(422, "找不到原文件，请重新拖入。");
                var stamp = (file.LastWriteTimeUtc.Ticks - 621355968000000000L) / 10000.0;
                if (file.Length != length || Math.Abs(stamp - source.Number("mtime")) > 0.001)
                    throw new ServiceFailure(422, "文件在确认后已修改，请重新拖入。");
            }
            protected override async Task SerializeToStreamAsync(Stream stream, TransportContext context)
            {
                FileStream original;
                try { original = new FileStream(source.Text("path"), FileMode.Open, FileAccess.Read, FileShare.Read, 65536, true); }
                catch (FileNotFoundException) { throw new ServiceFailure(422, "找不到原文件，请重新拖入。"); }
                catch (DirectoryNotFoundException) { throw new ServiceFailure(422, "找不到原文件，请重新拖入。"); }
                using (var file = original) {
                    Check();
                    var bytes = new byte[65536];
                    int count;
                    while ((count = await file.ReadAsync(bytes, 0, bytes.Length, token).ConfigureAwait(false)) > 0) {
                        await stream.WriteAsync(bytes, 0, count, token).ConfigureAwait(false);
                        progress(count);
                    }
                }
            }
            protected override bool TryComputeLength(out long value) { value = length; return true; }
        }

        internal async Task Download(string route, Map artifact, string destination, bool executable, CancellationToken cancel, Action<int> progress)
        {
            long size = checked((long)artifact.Number("size"));
            string digest = artifact.Text("sha256");
            if (size <= 0 || !Regex.IsMatch(digest ?? "", "^[a-f0-9]{64}$")) throw new InvalidDataException("无效的发布信息。");
            string temp = Path.Combine(Path.GetDirectoryName(destination), ".engenie-" + Guid.NewGuid() + ".partial");
            using (var timer = CancellationTokenSource.CreateLinkedTokenSource(lifetime, cancel))
            using (var request = new HttpRequestMessage(HttpMethod.Get, Endpoint(route))) {
                timer.CancelAfter(TimeSpan.FromMinutes(30));
                try {
                    using (var response = await Send(request, timer.Token)) {
                        var type = response.Content.Headers.ContentType?.MediaType;
                        if (!response.IsSuccessStatusCode || type != (executable ? "application/octet-stream" : "application/zip"))
                            throw new InvalidDataException("安装包不可用。");
                        using (var input = await response.Content.ReadAsStreamAsync())
                        using (var output = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None, 65536, true))
                        using (var hash = SHA256.Create()) {
                            byte[] buffer = new byte[65536]; long received = 0; int count, last = -1;
                            while ((count = await input.ReadAsync(buffer, 0, buffer.Length, timer.Token)) > 0) {
                                received += count;
                                if (received > size) throw new InvalidDataException("安装包大小校验失败。");
                                hash.TransformBlock(buffer, 0, count, buffer, 0);
                                await output.WriteAsync(buffer, 0, count, timer.Token);
                                int percent = (int)(100 * received / size);
                                if (last != percent) { last = percent; progress(percent); }
                            }
                            hash.TransformFinalBlock(new byte[0], 0, 0);
                            if (received != size || Json.Hex(hash.Hash) != digest) throw new InvalidDataException("安装包 SHA-256 校验失败。");
                        }
                    }
                    timer.Token.ThrowIfCancellationRequested();
                    if (File.Exists(destination)) File.Replace(temp, destination, null);
                    else File.Move(temp, destination);
                } finally { if (File.Exists(temp)) File.Delete(temp); }
            }
        }
        public void Dispose() => http.Dispose();
    }
}
