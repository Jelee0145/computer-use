using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

namespace CuSeat
{
    internal static class AtomicFile
    {
        private const uint MoveFileReplaceExisting = 0x1;
        private const uint MoveFileWriteThrough = 0x8;

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern bool MoveFileEx(
            string existingFileName,
            string newFileName,
            uint flags
        );

        public static void WriteAllText(string path, string contents, Encoding encoding)
        {
            if (string.IsNullOrEmpty(path)) return;
            string fullPath = Path.GetFullPath(path);
            string dir = Path.GetDirectoryName(fullPath);
            if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir))
            {
                Directory.CreateDirectory(dir);
            }

            string tempPath = Path.Combine(
                string.IsNullOrEmpty(dir) ? "." : dir,
                "." + Path.GetFileName(fullPath) + ".tmp-" + System.Diagnostics.Process.GetCurrentProcess().Id + "-" + Guid.NewGuid().ToString("N")
            );

            try
            {
                File.WriteAllText(tempPath, contents, encoding);
                int lastError = 0;
                for (int attempt = 0; attempt < 12; attempt++)
                {
                    if (MoveFileEx(
                        tempPath,
                        fullPath,
                        MoveFileReplaceExisting | MoveFileWriteThrough
                    ))
                    {
                        return;
                    }
                    lastError = Marshal.GetLastWin32Error();
                    Thread.Sleep(15);
                }
                throw new IOException("MoveFileEx failed after retries (win32=" + lastError + ")");
            }
            finally
            {
                try
                {
                    if (File.Exists(tempPath)) File.Delete(tempPath);
                }
                catch
                {
                }
            }
        }
    }
}
