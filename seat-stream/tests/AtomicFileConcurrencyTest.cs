using System;
using System.IO;
using System.Text;
using System.Threading;
using CuSeat;

internal static class AtomicFileConcurrencyTest
{
    private static volatile bool _stop;
    private static string _firstReadError = "";
    private static string _firstStrictReadError = "";

    private static int Main()
    {
        Encoding encoding = new UTF8Encoding(false);
        string directory = Path.Combine(
            Path.GetTempPath(),
            "cu-atomic-file-test-" + Guid.NewGuid().ToString("N")
        );
        string path = Path.Combine(directory, "state.json");
        Directory.CreateDirectory(directory);
        try
        {
            if (ChannelName.SafeChannel(null) != "main"
                || ChannelName.SafeChannel("") != "main"
                || !ChannelName.SafeChannel("A b/c").StartsWith("A_b_c--", StringComparison.Ordinal))
            {
                Console.Error.WriteLine("FAILED channel name sanitization");
                return 1;
            }
            AtomicFile.WriteAllText(path, Payload(0, 1), encoding);
            int readErrors = 0;
            int incompleteReads = 0;
            int strictReadErrors = 0;
            int strictIncompleteReads = 0;
            int strictReadRetries = 0;
            int strictReadSuccesses = 0;
            _stop = false;

            Thread reader = new Thread(delegate()
            {
                while (!_stop)
                {
                    try
                    {
                        string text;
                        using (var stream = new FileStream(
                            path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
                        using (var streamReader = new StreamReader(stream, encoding, true))
                        {
                            text = streamReader.ReadToEnd();
                        }
                        if (text.Length == 0 || text[0] != '{' || text[text.Length - 1] != '}')
                        {
                            Interlocked.Increment(ref incompleteReads);
                        }
                    }
                    catch (FileNotFoundException ex)
                    {
                        if (Interlocked.Increment(ref readErrors) == 1) _firstReadError = ex.GetType().Name + ":" + ex.Message;
                    }
                    catch (IOException ex)
                    {
                        if (Interlocked.Increment(ref readErrors) == 1) _firstReadError = ex.GetType().Name + ":" + ex.HResult + ":" + ex.Message;
                    }
                    Thread.Sleep(1);
                }
            });
            reader.IsBackground = true;
            reader.Start();

            Thread strictReader = new Thread(delegate()
            {
                while (!_stop)
                {
                    string text = null;
                    int attempts = 0;
                    while (!_stop && text == null && attempts < 200)
                    {
                        attempts++;
                        try
                        {
                            using (var stream = new FileStream(
                                path, FileMode.Open, FileAccess.Read, FileShare.Read))
                            using (var streamReader = new StreamReader(stream, encoding, true))
                            {
                                text = streamReader.ReadToEnd();
                            }
                        }
                        catch (FileNotFoundException ex)
                        {
                            Interlocked.Increment(ref strictReadRetries);
                            if (attempts == 200) _firstStrictReadError = ex.GetType().Name + ":" + ex.Message;
                            Thread.Sleep(1);
                        }
                        catch (IOException ex)
                        {
                            Interlocked.Increment(ref strictReadRetries);
                            if (attempts == 200) _firstStrictReadError = ex.GetType().Name + ":" + ex.HResult + ":" + ex.Message;
                            Thread.Sleep(1);
                        }
                    }
                    if (text == null)
                    {
                        if (!_stop) Interlocked.Increment(ref strictReadErrors);
                    }
                    else
                    {
                        Interlocked.Increment(ref strictReadSuccesses);
                        if (text.Length == 0 || text[0] != '{' || text[text.Length - 1] != '}')
                        {
                            Interlocked.Increment(ref strictIncompleteReads);
                        }
                    }
                    Thread.Sleep(1);
                }
            });
            strictReader.IsBackground = true;
            strictReader.Start();

            for (int sequence = 1; sequence <= 1500; sequence++)
            {
                AtomicFile.WriteAllText(path, Payload(sequence, 64 + (sequence % 4096)), encoding);
            }
            _stop = true;
            reader.Join(5000);
            strictReader.Join(5000);

            string finalText = File.ReadAllText(path, encoding);
            if (readErrors != 0
                || incompleteReads != 0
                || strictReadErrors != 0
                || strictReadSuccesses == 0
                || strictIncompleteReads != 0
                || finalText != Payload(1500, 64 + (1500 % 4096)))
            {
                Console.Error.WriteLine(
                    "FAILED readErrors=" + readErrors +
                    " incompleteReads=" + incompleteReads +
                    " strictReadErrors=" + strictReadErrors +
                    " strictIncompleteReads=" + strictIncompleteReads +
                    " strictReadRetries=" + strictReadRetries +
                    " strictReadSuccesses=" + strictReadSuccesses +
                    " finalLength=" + finalText.Length +
                    " firstError=" + _firstReadError +
                    " firstStrictError=" + _firstStrictReadError
                );
                return 1;
            }
            Console.WriteLine(
                "ATOMIC_FILE_OK writes=1500 readErrors=0 incompleteReads=0 " +
                "strictReadErrors=0 strictIncompleteReads=0 strictReadRetries=" +
                strictReadRetries + " strictReadSuccesses=" + strictReadSuccesses + " CHANNEL_NAME_OK"
            );
            return 0;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine("ATOMIC_FILE_EXCEPTION " + ex.GetType().FullName + ": " + ex.Message);
            return 2;
        }
        finally
        {
            try { if (File.Exists(path)) File.Delete(path); } catch { }
            try { if (Directory.Exists(directory)) Directory.Delete(directory, true); } catch { }
        }
    }

    private static string Payload(int sequence, int payloadLength)
    {
        return "{\"seq\":" + sequence + ",\"payload\":\"" + new string('x', payloadLength) + "\"}";
    }
}
