using System;
using System.Collections.Generic;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Web.Script.Serialization;

namespace EnGenie.Desktop
{
    using Map = Dictionary<string, object>;

    internal static class Json
    {
        internal static readonly JavaScriptSerializer Codec = new JavaScriptSerializer { MaxJsonLength = 32 * 1024 * 1024 };
        internal static string Encode(object value) => Codec.Serialize(value);
        internal static Map Parse(string value) => Codec.Deserialize<Map>(value);
        internal static string Text(this Map data, string key) =>
            data != null && data.TryGetValue(key, out var value) ? value as string : null;
        internal static Map Object(this Map data, string key) =>
            data != null && data.TryGetValue(key, out var value) ? value as Map : null;
        internal static double Number(this Map data, string key) =>
            data != null && data.TryGetValue(key, out var value) ? Convert.ToDouble(value) : 0;
        internal static string Hash(byte[] bytes)
        {
            using (var hash = SHA256.Create()) return Hex(hash.ComputeHash(bytes));
        }
        internal static string Hex(byte[] bytes) => BitConverter.ToString(bytes).Replace("-", "").ToLowerInvariant();
    }

    internal sealed class LocalProfile
    {
        internal readonly string DirectoryPath, BrowserPath;
        private readonly string file;

        internal LocalProfile()
        {
            string custom = Environment.GetEnvironmentVariable("ENGENIE_PROFILE");
            string roaming = Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData);
            string primary = Path.Combine(roaming, "EnGenie"), legacy = Path.Combine(roaming, "engenie-desktop");
            DirectoryPath = !string.IsNullOrEmpty(custom) ? Path.GetFullPath(custom) :
                !File.Exists(Path.Combine(primary, "companion.json")) && File.Exists(Path.Combine(legacy, "companion.json")) ? legacy : primary;
            BrowserPath = string.IsNullOrEmpty(custom) ? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "EnGenie", "WebView2") : Path.Combine(DirectoryPath, "WebView2");
            Directory.CreateDirectory(DirectoryPath);
            file = Path.Combine(DirectoryPath, "companion.json");
        }

        internal string Read() => File.Exists(file) ? File.ReadAllText(file, Encoding.UTF8) : null;

        internal void Save(string json)
        {
            if (json == null || json.Length > 32 * 1024 * 1024 || Json.Parse(json) == null)
                throw new InvalidDataException("Invalid companion profile.");
            string temp = file + ".new";
            File.WriteAllText(temp, json, new UTF8Encoding(false));
            if (File.Exists(file)) File.Replace(temp, file, null);
            else File.Move(temp, file);
        }
    }
}
