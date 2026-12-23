using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Threading;
using Microsoft.Win32;

namespace SeatFloatView
{
    internal sealed class DesktopCredentialStatus
    {
        public bool Exists;
        public string State = "missing";
        public string Account = "";
        public string Error = "";

        public bool IsMissing
        {
            get { return State == "missing"; }
        }

        public bool IsError
        {
            get { return State == "error"; }
        }
    }

    internal sealed class DesktopCredentialAccount
    {
        public string Domain;
        public string UserName;

        public string DisplayName
        {
            get { return (Domain ?? "") + "\\" + (UserName ?? ""); }
        }
    }

    internal static class DesktopCredential
    {
        internal const string TargetName = "Lyzi/ComputerUse/AnodeChildSession/v1";
        private const uint CredTypeGeneric = 1;
        private const uint CredPersistLocalMachine = 2;
        private const int ErrorNotFound = 1168;
        private const int MaxPasswordChars = 512;
        private const int GenerationBytes = 16;
        private const string GateName = @"Local\Lyzi_ComputerUse_AnodeChildSession_Credential";

        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        private struct NativeCredential
        {
            public uint Flags;
            public uint Type;
            public IntPtr TargetName;
            public IntPtr Comment;
            public long LastWritten;
            public uint CredentialBlobSize;
            public IntPtr CredentialBlob;
            public uint Persist;
            public uint AttributeCount;
            public IntPtr Attributes;
            public IntPtr TargetAlias;
            public IntPtr UserName;
        }

        [DllImport("advapi32.dll", EntryPoint = "CredReadW", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern bool CredRead(string target, uint type, uint flags, out IntPtr credential);

        [DllImport("advapi32.dll", EntryPoint = "CredWriteW", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern bool CredWrite(ref NativeCredential credential, uint flags);

        [DllImport("advapi32.dll", EntryPoint = "CredDeleteW", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern bool CredDelete(string target, uint type, uint flags);

        [DllImport("advapi32.dll")]
        private static extern void CredFree(IntPtr buffer);

        [DllImport("wtsapi32.dll", EntryPoint = "WTSQuerySessionInformationW", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern bool WTSQuerySessionInformation(
            IntPtr server,
            int sessionId,
            int infoClass,
            out IntPtr buffer,
            out int bytesReturned);

        [DllImport("wtsapi32.dll")]
        private static extern void WTSFreeMemory(IntPtr memory);

        public static DesktopCredentialStatus CheckStatus()
        {
            return ReadStatusCore(TargetName);
        }

        public static DesktopCredentialStatus Save(string accountText, char[] passwordChars)
        {
            string displayAccount = "";
            Mutex gate = null;
            bool acquired = false;
            byte[] blob = null;
            IntPtr targetPtr = IntPtr.Zero;
            IntPtr userPtr = IntPtr.Zero;
            IntPtr commentPtr = IntPtr.Zero;
            IntPtr blobPtr = IntPtr.Zero;

            try
            {
                DesktopCredentialAccount account = ResolveAccount(accountText);
                displayAccount = account.DisplayName;
                string passwordError = ValidatePassword(passwordChars);
                if (!string.IsNullOrEmpty(passwordError))
                {
                    return ErrorStatus(displayAccount, passwordError);
                }

                gate = new Mutex(false, GateName);
                acquired = Acquire(gate, 5000);
                if (!acquired)
                {
                    return ErrorStatus(displayAccount, "正在执行另一项凭据操作，请稍后再试");
                }

                blob = BuildBlob(passwordChars);
                targetPtr = Marshal.StringToCoTaskMemUni(TargetName);
                userPtr = Marshal.StringToCoTaskMemUni(displayAccount);
                commentPtr = Marshal.StringToCoTaskMemUni("Computer Use background desktop sign-in");
                blobPtr = Marshal.AllocHGlobal(blob.Length);
                Marshal.Copy(blob, 0, blobPtr, blob.Length);

                var native = new NativeCredential();
                native.Type = CredTypeGeneric;
                native.TargetName = targetPtr;
                native.Comment = commentPtr;
                native.CredentialBlobSize = (uint)blob.Length;
                native.CredentialBlob = blobPtr;
                native.Persist = CredPersistLocalMachine;
                native.UserName = userPtr;

                if (!CredWrite(ref native, 0))
                {
                    int err = Marshal.GetLastWin32Error();
                    return ErrorStatus(displayAccount, FormatWin32("保存凭据失败", err));
                }

                DesktopCredentialStatus written = ReadStatusCore(TargetName);
                if (!written.Exists || !string.Equals(written.Account, displayAccount, StringComparison.OrdinalIgnoreCase))
                {
                    return ErrorStatus(displayAccount, string.IsNullOrEmpty(written.Error)
                        ? "凭据写入后未能读回，请重新保存"
                        : written.Error);
                }
                return written;
            }
            catch (Exception ex)
            {
                return ErrorStatus(displayAccount, "保存凭据失败：" + ex.Message);
            }
            finally
            {
                ZeroUnmanaged(blobPtr, blob != null ? blob.Length : 0);
                if (blobPtr != IntPtr.Zero) Marshal.FreeHGlobal(blobPtr);
                if (targetPtr != IntPtr.Zero) Marshal.FreeCoTaskMem(targetPtr);
                if (userPtr != IntPtr.Zero) Marshal.FreeCoTaskMem(userPtr);
                if (commentPtr != IntPtr.Zero) Marshal.FreeCoTaskMem(commentPtr);
                if (blob != null) Array.Clear(blob, 0, blob.Length);
                if (passwordChars != null) Array.Clear(passwordChars, 0, passwordChars.Length);
                Release(gate, acquired);
            }
        }

        public static DesktopCredentialStatus Delete()
        {
            Mutex gate = null;
            bool acquired = false;
            try
            {
                gate = new Mutex(false, GateName);
                acquired = Acquire(gate, 5000);
                if (!acquired)
                {
                    return ErrorStatus("", "正在执行另一项凭据操作，请稍后再试");
                }

                bool deleted = CredDelete(TargetName, CredTypeGeneric, 0);
                int deleteError = deleted ? 0 : Marshal.GetLastWin32Error();
                if (!deleted && deleteError != ErrorNotFound)
                {
                    return ErrorStatus("", FormatWin32("清除凭据失败", deleteError));
                }

                DesktopCredentialStatus after = ReadStatusCore(TargetName);
                if (after.Exists)
                {
                    return ErrorStatus(after.Account, "清除后仍检测到凭据，请关闭占用程序后重试");
                }
                if (after.IsError)
                {
                    return after;
                }
                return after;
            }
            catch (Exception ex)
            {
                return ErrorStatus("", "清除凭据失败：" + ex.Message);
            }
            finally
            {
                Release(gate, acquired);
            }
        }

        public static DesktopCredentialAccount GetDefaultAccount()
        {
            string email = FindMicrosoftAccountEmail();
            if (!string.IsNullOrEmpty(email))
            {
                return new DesktopCredentialAccount
                {
                    Domain = "MicrosoftAccount",
                    UserName = email
                };
            }

            DesktopCredentialAccount local = GetSessionAccount();
            return local;
        }

        public static DesktopCredentialAccount ResolveAccount(string accountText)
        {
            string text = (accountText ?? "").Trim();
            if (text.Length == 0)
            {
                throw new ArgumentException("请输入 Windows 账号");
            }
            if (text.IndexOf('\0') >= 0 || text.IndexOf('\r') >= 0 || text.IndexOf('\n') >= 0)
            {
                throw new ArgumentException("Windows 账号包含无效字符");
            }

            int slash = text.IndexOf('\\');
            if (slash >= 0)
            {
                if (slash == 0 || slash == text.Length - 1 || text.IndexOf('\\', slash + 1) >= 0)
                {
                    throw new ArgumentException("账号格式应为 域\\用户名，例如 MicrosoftAccount\\name@example.com");
                }
                string domain = text.Substring(0, slash).Trim();
                string user = text.Substring(slash + 1).Trim();
                if (domain.Length == 0 || user.Length == 0)
                {
                    throw new ArgumentException("账号格式应为 域\\用户名");
                }
                if (domain.IndexOf('/') >= 0 || domain.IndexOf('@') >= 0)
                {
                    throw new ArgumentException("域名包含无效字符");
                }
                return new DesktopCredentialAccount { Domain = domain, UserName = user };
            }

            if (text.IndexOf('@') > 0)
            {
                return new DesktopCredentialAccount
                {
                    Domain = "MicrosoftAccount",
                    UserName = text
                };
            }

            DesktopCredentialAccount current = GetSessionAccount();
            return new DesktopCredentialAccount
            {
                Domain = current.Domain,
                UserName = text
            };
        }

        private static DesktopCredentialStatus ReadStatusCore(string target)
        {
            IntPtr raw = IntPtr.Zero;
            try
            {
                if (!CredRead(target, CredTypeGeneric, 0, out raw))
                {
                    int err = Marshal.GetLastWin32Error();
                    if (err == ErrorNotFound)
                    {
                        return new DesktopCredentialStatus { Exists = false, State = "missing" };
                    }
                    return ErrorStatus("", FormatWin32("读取凭据失败", err));
                }

                NativeCredential credential = (NativeCredential)Marshal.PtrToStructure(raw, typeof(NativeCredential));
                string user = credential.UserName != IntPtr.Zero
                    ? (Marshal.PtrToStringUni(credential.UserName) ?? "")
                    : "";
                ZeroUnmanaged(credential.CredentialBlob, (int)credential.CredentialBlobSize);
                return new DesktopCredentialStatus
                {
                    Exists = true,
                    State = "saved",
                    Account = user
                };
            }
            catch (Exception ex)
            {
                return ErrorStatus("", "读取凭据失败：" + ex.Message);
            }
            finally
            {
                if (raw != IntPtr.Zero) CredFree(raw);
            }
        }

        private static byte[] BuildBlob(char[] passwordChars)
        {
            byte[] generation = new byte[GenerationBytes];
            using (RandomNumberGenerator rng = RandomNumberGenerator.Create())
            {
                rng.GetBytes(generation);
            }

            byte[] blob = new byte[GenerationBytes + passwordChars.Length * 2];
            Buffer.BlockCopy(generation, 0, blob, 0, GenerationBytes);
            for (int i = 0; i < passwordChars.Length; i++)
            {
                char c = passwordChars[i];
                blob[GenerationBytes + i * 2] = (byte)(c & 0xff);
                blob[GenerationBytes + i * 2 + 1] = (byte)(c >> 8);
            }
            Array.Clear(generation, 0, generation.Length);
            return blob;
        }

        private static string ValidatePassword(char[] password)
        {
            if (password == null || password.Length == 0)
            {
                return "请输入 Windows 密码";
            }
            if (password.Length > MaxPasswordChars)
            {
                return "密码过长（最多 512 个字符）";
            }
            for (int i = 0; i < password.Length; i++)
            {
                if (password[i] == '\0')
                {
                    return "密码不能包含空字符";
                }
            }
            return "";
        }

        private static DesktopCredentialAccount GetSessionAccount()
        {
            string user = QueryWtsString(5);
            string domain = QueryWtsString(7);
            if (string.IsNullOrEmpty(user)) user = Environment.UserName;
            if (string.IsNullOrEmpty(domain)) domain = Environment.UserDomainName;
            if (string.IsNullOrEmpty(user)) user = "User";
            if (string.IsNullOrEmpty(domain)) domain = Environment.MachineName;
            return new DesktopCredentialAccount { Domain = domain, UserName = user };
        }

        private static string QueryWtsString(int infoClass)
        {
            IntPtr buffer = IntPtr.Zero;
            int bytes = 0;
            try
            {
                if (!WTSQuerySessionInformation(IntPtr.Zero, -1, infoClass, out buffer, out bytes) || buffer == IntPtr.Zero)
                {
                    return "";
                }
                return Marshal.PtrToStringUni(buffer) ?? "";
            }
            catch
            {
                return "";
            }
            finally
            {
                if (buffer != IntPtr.Zero) WTSFreeMemory(buffer);
            }
        }

        private static string FindMicrosoftAccountEmail()
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(
                    @"Software\Microsoft\IdentityCRL\UserExtendedProperties"))
                {
                    if (key == null) return "";
                    string[] names = key.GetSubKeyNames();
                    if (names == null || names.Length != 1) return "";
                    string email = (names[0] ?? "").Trim();
                    if (email.IndexOf('@') > 0 && email.IndexOf('\\') < 0 && email.IndexOf(' ') < 0)
                    {
                        return email;
                    }
                }
            }
            catch
            {
            }
            return "";
        }

        private static bool Acquire(Mutex gate, int timeoutMs)
        {
            if (gate == null) return false;
            try
            {
                return gate.WaitOne(timeoutMs);
            }
            catch (AbandonedMutexException)
            {
                return true;
            }
        }

        private static void Release(Mutex gate, bool acquired)
        {
            if (gate == null) return;
            try
            {
                if (acquired) gate.ReleaseMutex();
            }
            catch
            {
            }
            try { gate.Dispose(); } catch { }
        }

        private static void ZeroUnmanaged(IntPtr ptr, int length)
        {
            if (ptr == IntPtr.Zero || length <= 0) return;
            for (int i = 0; i < length; i++)
            {
                Marshal.WriteByte(ptr, i, 0);
            }
        }

        private static DesktopCredentialStatus ErrorStatus(string account, string error)
        {
            return new DesktopCredentialStatus
            {
                Exists = false,
                State = "error",
                Account = account ?? "",
                Error = error ?? "凭据操作失败"
            };
        }

        private static string FormatWin32(string prefix, int error)
        {
            string message;
            try
            {
                message = new Win32Exception(error).Message;
            }
            catch
            {
                message = "Windows 错误";
            }
            if (string.IsNullOrEmpty(message)) message = "Windows 错误";
            return prefix + "：" + message + "（" + error + "）";
        }
    }
}
