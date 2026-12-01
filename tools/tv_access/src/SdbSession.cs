// Persistent, idle-expiring loopback root session for fast repeated TV commands.
// Bound strictly to 127.0.0.1:<port> (reachable only via SDB tcp: forwarding).
// Every request must authenticate with the per-session 256-bit secret.
// Never installed as a boot service; cleans up its own staging directory on exit.
using System;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Diagnostics;
using System.Text;
using System.Threading;
using System.Runtime.InteropServices;

class SdbSession {
    [DllImport("libc")] static extern uint geteuid();
    [DllImport("libc", SetLastError=true)] static extern int kill(int pid, int sig);

    const int ExecCap = 1048576;
    const int PullCap = 33554432;
    const int MaxCmdLen = 65536;
    const int MaxPathLen = 4096;

    sealed class Capture {
        public MemoryStream Data = new MemoryStream();
        public bool Truncated;
        public void Drain(Stream input) {
            try {
                byte[] b = new byte[8192];
                int n;
                while ((n = input.Read(b, 0, b.Length)) > 0) {
                    int take = Math.Min(n, ExecCap - (int)Data.Length);
                    if (take > 0) Data.Write(b, 0, take);
                    if (take < n) Truncated = true;
                }
            } catch (IOException) { }
        }
    }

    static bool ReadExact(Stream stream, byte[] b) {
        int pos = 0, n;
        while (pos < b.Length) {
            n = stream.Read(b, pos, b.Length - pos);
            if (n <= 0) return false;
            pos += n;
        }
        return true;
    }

    static bool ReadUInt32(Stream stream, out uint val) {
        byte[] b = new byte[4];
        if (!ReadExact(stream, b)) { val = 0; return false; }
        val = (uint)(b[0] | (b[1] << 8) | (b[2] << 16) | (b[3] << 24));
        return true;
    }

    static bool Equal(byte[] a, byte[] b) {
        if (a.Length != b.Length) return false;
        int diff = 0;
        for (int i = 0; i < a.Length; i++) diff |= a[i] ^ b[i];
        return diff == 0;
    }

    static void Cleanup(string dir) {
        string prefix = "/home/owner/share/tmp/sdk_tools/archive-root-";
        if (!dir.StartsWith(prefix, StringComparison.Ordinal) || dir.Length != prefix.Length + 16) return;
        foreach (char ch in dir.Substring(prefix.Length))
            if ("0123456789abcdef".IndexOf(ch) < 0) return;
        string name = Path.GetFileName(dir);
        if (name.IndexOfAny(new char[] { '/', '\\' }) >= 0) return;
        try { Directory.Delete(dir, true); } catch { }
        foreach (string ext in new string[] { ".tar.gz", ".tar.gz.signature" }) {
            try { File.Delete("/home/owner/share/tmp/sdk_tools/on-demand/" + name + ext); } catch { }
        }
    }

    static byte[] RunCommand(string command, int timeout) {
        uint uid = geteuid();
        if (uid != 0) throw new InvalidOperationException("Not running as root");
        var psi = new ProcessStartInfo("/usr/bin/setsid", "/bin/sh");
        psi.UseShellExecute = false;
        psi.RedirectStandardInput = true;
        psi.RedirectStandardOutput = true;
        psi.RedirectStandardError = true;
        var stdout = new Capture();
        var stderr = new Capture();
        int code = 125, flags = 0;
        using (var p = new Process()) {
            p.StartInfo = psi;
            p.Start();
            var outThread = new Thread(() => stdout.Drain(p.StandardOutput.BaseStream));
            var errThread = new Thread(() => stderr.Drain(p.StandardError.BaseStream));
            outThread.IsBackground = true;
            errThread.IsBackground = true;
            outThread.Start();
            errThread.Start();
            var inputThread = new Thread(() => {
                try { p.StandardInput.Write(command + "\n"); p.StandardInput.Close(); }
                catch (IOException) { }
                catch (ObjectDisposedException) { }
            });
            inputThread.IsBackground = true;
            inputThread.Start();
            if (!p.WaitForExit(timeout * 1000)) {
                flags |= 1;
                kill(-p.Id, 9);
                try { p.Kill(); } catch { }
                p.WaitForExit(3000);
                code = 124;
            } else {
                code = p.ExitCode;
            }
            bool outDone = outThread.Join(3000), errDone = errThread.Join(3000);
            if (!outDone || !errDone) {
                kill(-p.Id, 9);
                flags |= 8;
                outThread.Join(2000);
                errThread.Join(2000);
            }
        }
        if (stdout.Truncated) flags |= 2;
        if (stderr.Truncated) flags |= 4;
        using (var result = new MemoryStream())
        using (var writer = new BinaryWriter(result)) {
            writer.Write(Encoding.ASCII.GetBytes("TSR1"));
            writer.Write(code);
            writer.Write((int)stdout.Data.Length);
            writer.Write((int)stderr.Data.Length);
            writer.Write(flags);
            writer.Write(uid);
            writer.Write(stdout.Data.ToArray());
            writer.Write(stderr.Data.ToArray());
            return result.ToArray();
        }
    }

    static void WritePullError(Stream stream, string message) {
        byte[] msg = Encoding.UTF8.GetBytes(message);
        using (var ms = new MemoryStream())
        using (var w = new BinaryWriter(ms)) {
            w.Write(Encoding.ASCII.GetBytes("ERR1"));
            w.Write(msg.Length);
            w.Write(msg);
            byte[] buf = ms.ToArray();
            stream.Write(buf, 0, buf.Length);
            stream.Flush();
        }
    }

    static void HandlePull(Stream stream) {
        uint pathLen;
        if (!ReadUInt32(stream, out pathLen) || pathLen == 0 || pathLen > MaxPathLen) {
            WritePullError(stream, "Invalid path length");
            return;
        }
        byte[] pathBytes = new byte[pathLen];
        if (!ReadExact(stream, pathBytes)) return;
        string path = Encoding.UTF8.GetString(pathBytes);
        if (path.IndexOf('\0') >= 0 || !path.StartsWith("/", StringComparison.Ordinal)) {
            WritePullError(stream, "Absolute NUL-free path required");
            return;
        }
        try {
            var fi = new FileInfo(path);
            if (!fi.Exists) { WritePullError(stream, "File not found"); return; }
            if (fi.Length > PullCap) { WritePullError(stream, "File exceeds 32 MiB limit"); return; }
            int total = (int)fi.Length;
            byte[] header = new byte[8];
            Encoding.ASCII.GetBytes("OK01").CopyTo(header, 0);
            BitConverter.GetBytes(total).CopyTo(header, 4);
            stream.Write(header, 0, header.Length);
            using (var fs = File.OpenRead(path)) {
                byte[] chunk = new byte[65536];
                int remaining = total;
                while (remaining > 0) {
                    int n = fs.Read(chunk, 0, Math.Min(chunk.Length, remaining));
                    if (n <= 0) break;
                    stream.Write(chunk, 0, n);
                    remaining -= n;
                }
            }
            stream.Flush();
        } catch (Exception e) {
            WritePullError(stream, e.GetType().Name + ": " + e.Message);
        }
    }

    static int Main(string[] args) {
        if (args.Length != 3) return 2;
        string dir = args[0];
        int port = Int32.Parse(args[1]);
        int idleSeconds = Int32.Parse(args[2]);
        if (port < 1024 || port > 65535 || idleSeconds < 10 || idleSeconds > 86400) return 2;
        uint uid = geteuid();
        if (uid != 0) return 3;
        byte[] secret = File.ReadAllBytes(Path.Combine(dir, "session.key"));
        if (secret.Length != 32) return 2;
        // Remove key file from disk once loaded into memory? Keep dir until exit;
        // delete the key immediately so it does not linger on /home/owner/share/tmp.
        try { File.Delete(Path.Combine(dir, "session.key")); } catch { }

        var listener = new TcpListener(IPAddress.Loopback, port);
        try {
            listener.Start(4);
            DateTime expiry = DateTime.UtcNow.AddSeconds(idleSeconds);
            bool stopping = false;
            while (!stopping && DateTime.UtcNow < expiry) {
                if (!listener.Pending()) {
                    Thread.Sleep(10);
                    continue;
                }
                using (TcpClient client = listener.AcceptTcpClient()) {
                    client.NoDelay = true;
                    client.ReceiveTimeout = 10000;
                    client.SendTimeout = 60000;
                    try {
                        using (NetworkStream stream = client.GetStream()) {
                            byte[] received = new byte[32];
                            if (!ReadExact(stream, received) || !Equal(received, secret)) continue;
                            byte[] opBytes = new byte[4];
                            if (!ReadExact(stream, opBytes)) continue;
                            string op = Encoding.ASCII.GetString(opBytes);
                            expiry = DateTime.UtcNow.AddSeconds(idleSeconds);

                            if (op == "PING") {
                                using (var ms = new MemoryStream())
                                using (var w = new BinaryWriter(ms)) {
                                    w.Write(Encoding.ASCII.GetBytes("PONG"));
                                    w.Write(uid);
                                    int rem = Math.Max(0, (int)(expiry - DateTime.UtcNow).TotalSeconds);
                                    w.Write((uint)rem);
                                    byte[] buf = ms.ToArray();
                                    stream.Write(buf, 0, buf.Length);
                                    stream.Flush();
                                }
                            } else if (op == "STOP") {
                                byte[] bye = Encoding.ASCII.GetBytes("BYE1");
                                stream.Write(bye, 0, bye.Length);
                                stream.Flush();
                                stopping = true;
                            } else if (op == "EXEC") {
                                uint timeoutSec, cmdLen;
                                if (!ReadUInt32(stream, out timeoutSec) || !ReadUInt32(stream, out cmdLen)) continue;
                                if (timeoutSec < 1 || timeoutSec > 300 || cmdLen > MaxCmdLen) continue;
                                byte[] cmdBytes = new byte[cmdLen];
                                if (cmdLen > 0 && !ReadExact(stream, cmdBytes)) continue;
                                string cmd = Encoding.UTF8.GetString(cmdBytes);
                                client.SendTimeout = ((int)timeoutSec + 15) * 1000;
                                byte[] result = RunCommand(cmd, (int)timeoutSec);
                                stream.Write(result, 0, result.Length);
                                stream.Flush();
                                expiry = DateTime.UtcNow.AddSeconds(idleSeconds);
                            } else if (op == "PULL") {
                                HandlePull(stream);
                                expiry = DateTime.UtcNow.AddSeconds(idleSeconds);
                            }
                        }
                    } catch (IOException) { } catch (SocketException) { }
                }
            }
            return 0;
        } catch (Exception e) {
            Console.Error.WriteLine(e.GetType().Name + ": " + e.Message);
            return 3;
        } finally {
            listener.Stop();
            Cleanup(dir);
        }
    }
}
