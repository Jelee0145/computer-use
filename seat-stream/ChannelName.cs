using System;
using System.Security.Cryptography;
using System.Text;

namespace CuSeat
{
    internal static class ChannelName
    {
        public static string SafeChannel(string channel)
        {
            if (string.IsNullOrEmpty(channel)) return "main";
            var sb = new StringBuilder(channel.Length);
            bool safe = true;
            for (int index = 0; index < channel.Length; index++)
            {
                char value = channel[index];
                bool allowed =
                    (value >= 'A' && value <= 'Z')
                    || (value >= 'a' && value <= 'z')
                    || (value >= '0' && value <= '9')
                    || value == '_'
                    || value == '.'
                    || value == '-';
                if (!allowed) safe = false;
                sb.Append(allowed ? value : '_');
            }
            if (sb.Length == 0) return "main";
            if (safe) return sb.ToString();
            using (SHA256 sha = SHA256.Create())
            {
                byte[] digest = sha.ComputeHash(Encoding.UTF8.GetBytes(channel));
                var hex = new StringBuilder(16);
                for (int index = 0; index < 8; index++) hex.Append(digest[index].ToString("x2"));
                return sb + "--" + hex;
            }
        }
    }
}
