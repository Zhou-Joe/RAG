using System;
using System.Collections.Generic;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Windows.Forms;

namespace EnGenie.Desktop
{
    internal sealed class DockPosition
    {
        private readonly IntPtr handle;
        private readonly Action<string, object> emit;
        private Point anchor, dragPoint, dragAnchor;
        private bool dragging, left, below;
        private int width = 104, height = 104;

        [DllImport("user32.dll")] private static extern IntPtr MonitorFromPoint(Point point, int flags);
        [DllImport("shcore.dll")] private static extern int GetDpiForMonitor(IntPtr monitor, int type, out uint x, out uint y);
        [DllImport("user32.dll")] private static extern bool SetWindowPos(IntPtr window, IntPtr order, int x, int y, int w, int h, uint flags);
        [DllImport("kernel32.dll")] private static extern void GetNativeSystemInfo(out SystemInfo info);
        [DllImport("kernel32.dll")] private static extern IntPtr GetCurrentProcess();
        [DllImport("kernel32.dll")] private static extern bool IsWow64Process2(IntPtr process, out ushort processMachine, out ushort nativeMachine);
        [StructLayout(LayoutKind.Sequential)]
        private struct SystemInfo { public ushort Architecture, Reserved; public uint PageSize; public IntPtr Min, Max, Mask; public uint Count, Type, Granularity; public ushort Level, Revision; }
        internal static string Target {
            get {
                try {
                    if (IsWow64Process2(GetCurrentProcess(), out _, out var machine))
                        return machine == 0xAA64 ? "win32-arm64" : "win32-x64";
                } catch (EntryPointNotFoundException) { }
                GetNativeSystemInfo(out var info);
                return info.Architecture == 12 ? "win32-arm64" : "win32-x64";
            }
        }

        internal DockPosition(IntPtr handle, Action<string, object> emit)
        {
            this.handle = handle; this.emit = emit;
            var area = Screen.PrimaryScreen.WorkingArea;
            anchor = new Point(area.Right - 22, area.Bottom - 26);
        }
        private static double Scale(Point p)
        {
            return GetDpiForMonitor(MonitorFromPoint(p, 2), 0, out var dpi, out _) == 0 ? dpi / 96.0 : 1;
        }
        internal void Restore(Dictionary<string, object> profile)
        {
            var pixels = profile.Object("webviewAnchor");
            var previous = pixels ?? profile.Object("anchor");
            if (previous != null) {
                var p = new Point((int)previous.Number("x"), (int)previous.Number("y"));
                double scale = pixels != null ? 1 : Scale(p);
                anchor = new Point((int)Math.Round(p.X * scale), (int)Math.Round(p.Y * scale));
            }
            Layout();
        }
        internal void Resize(int w, int h) { width = Math.Min(800, Math.Max(104, w)); height = Math.Min(800, Math.Max(104, h)); Layout(); }
        private static int Clamp(int value, int low, int high) => Math.Max(low, Math.Min(high, value));
        internal void Layout()
        {
            double scale = Scale(anchor);
            int Px(int value) => (int)Math.Round(value * scale);
            var area = Screen.FromPoint(anchor).WorkingArea;
            int ax = Px(52), ay = Px(51);
            int x = Clamp(anchor.X - ax, area.Left + ax, area.Right - ax), y = Clamp(anchor.Y - ay, area.Top + ay, area.Bottom - ay);
            int beforeX = x - area.Left, beforeY = y - area.Top, afterX = area.Right - x, afterY = area.Bottom - y;
            bool oldLeft = left, oldBelow = below;
            left = beforeX < Px(width) - ax && afterX > beforeX; below = beforeY < Px(height) - ay && afterY > beforeY;
            int w = Math.Min(Px(width), area.Width), h = Math.Min(Px(height), Math.Min(area.Height, Math.Max(Px(330), (below ? afterY : beforeY) + ay)));
            x = Clamp(x - (left ? ax : w - ax), area.Left, area.Right - w);
            y = Clamp(y - (below ? ay : h - ay), area.Top, area.Bottom - h);
            SetWindowPos(handle, IntPtr.Zero, x, y, w, h, 0x14); // Keep focus and Z-order.
            if (left != oldLeft || below != oldBelow) emit("direction", new { left, below });
        }
        internal void Drag(string method)
        {
            var cursor = Cursor.Position;
            if (method == "dragStart") { dragging = true; dragPoint = cursor; dragAnchor = anchor; }
            else if (dragging && method == "dragMove") {
                var area = Screen.FromPoint(cursor).WorkingArea;
                int gap = (int)Math.Round(82 * Scale(cursor));
                anchor = new Point(Clamp(dragAnchor.X + cursor.X - dragPoint.X, area.Left + gap, area.Right),
                    Clamp(dragAnchor.Y + cursor.Y - dragPoint.Y, area.Top + gap, area.Bottom));
                Layout();
            } else if (dragging && method == "dragEnd") {
                dragging = false; emit("anchor", new { x = anchor.X, y = anchor.Y });
            }
        }
    }
}
