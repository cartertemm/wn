// Runs in each signed-in user's session. Connects to the wn agent on the Mac and puts each text the Mac
// copies on the Windows clipboard. UTM copies Windows text to the Mac, but copies Mac text to Windows only
// while the VM's window has focus, so a VM with no window needs this.
//
// A hidden window watches the clipboard and remembers the texts Windows copied in the last
// RecentCopySeconds. UTM copies each of them to the Mac, and the Mac sends it back here, sometimes after a
// newer copy. Setting it then would replace the newer copy, so skip it.
//
// Protocol: send "wn-clipboard 1 TOKEN\n" and read "ok\n". Then read frames: 'T', a 4-byte big-endian
// length, and UTF-8 text; or 'P' alone, which the Mac sends every 15 s.

using System;
using System.Collections.Generic;
using System.IO;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

static class WnClipboard {
	const string ConfigPath = @"C:\ProgramData\wn\clipboard\clipboard.conf";
	const string MutexName = @"Local\wn-clipboard";
	const string Greeting = "wn-clipboard 1 ";
	const string Accepted = "ok";
	const byte TextFrame = (byte)'T';
	const byte PingFrame = (byte)'P';
	const int MaxTextBytes = 4 * 1024 * 1024;
	const int MaxLineBytes = 256;
	const int ConnectTimeoutMilliseconds = 5000;
	const int ReadTimeoutMilliseconds = 45000;
	const int RetryMilliseconds = 3000;
	const int ClipboardRetries = 10;
	const int ClipboardRetryMilliseconds = 100;
	const long MaxLogBytes = 1024 * 1024;
	const int RecentCopySeconds = 30;
	const int MaxRecentCopies = 20;
	const int ClipboardUpdateMessage = 0x031D;

	static string logPath;
	static string lastLogged;
	static ClipboardWatcher watcher;
	static List<KeyValuePair<DateTime, string>> recentCopies = new List<KeyValuePair<DateTime, string>>();
	static uint ownSequence;

	[DllImport("user32.dll", SetLastError = true)]
	static extern bool AddClipboardFormatListener(IntPtr window);

	[DllImport("user32.dll")]
	static extern uint GetClipboardSequenceNumber();

	sealed class ClipboardWatcher : Form {
		public ClipboardWatcher() {
			ShowInTaskbar = false;
			CreateHandle();
		}

		protected override void OnHandleCreated(EventArgs e) {
			base.OnHandleCreated(e);
			if (!AddClipboardFormatListener(Handle)) {
				Log("cannot watch the clipboard, error " + Marshal.GetLastWin32Error());
			}
		}

		protected override void WndProc(ref Message message) {
			if (message.Msg == ClipboardUpdateMessage) {
				RememberWindowsCopy();
			}
			base.WndProc(ref message);
		}
	}

	[STAThread]
	static int Main() {
		bool created;
		using (Mutex mutex = new Mutex(true, MutexName, out created)) {
			if (!created) {
				return 0;
			}
			logPath = Path.Combine(Path.GetTempPath(), "wn-clipboard.log");
			watcher = new ClipboardWatcher();
			Thread connection = new Thread(Connect);
			connection.IsBackground = true;
			connection.Start();
			Application.Run();
			return 0;
		}
	}

	static void Connect() {
		while (true) {
			try {
				Dictionary<string, string> settings = ReadSettings();
				if (settings == null) {
					Log("no " + ConfigPath + ", stopping");
					Environment.Exit(0);
				}
				Serve(settings["host"], int.Parse(settings["port"]), settings["token"]);
			} catch (Exception error) {
				Log("not connected: " + error.Message);
			}
			Thread.Sleep(RetryMilliseconds);
		}
	}

	static Dictionary<string, string> ReadSettings() {
		if (!File.Exists(ConfigPath)) {
			return null;
		}
		Dictionary<string, string> settings = new Dictionary<string, string>();
		foreach (string line in File.ReadAllLines(ConfigPath)) {
			int equals = line.IndexOf('=');
			if (equals > 0) {
				settings[line.Substring(0, equals).Trim()] = line.Substring(equals + 1).Trim();
			}
		}
		foreach (string key in new string[] { "host", "port", "token" }) {
			if (!settings.ContainsKey(key)) {
				throw new InvalidDataException(ConfigPath + " has no " + key);
			}
		}
		return settings;
	}

	static void Serve(string host, int port, string token) {
		using (TcpClient client = new TcpClient()) {
			IAsyncResult attempt = client.BeginConnect(host, port, null, null);
			if (!attempt.AsyncWaitHandle.WaitOne(ConnectTimeoutMilliseconds)) {
				throw new TimeoutException("no answer from " + host + ":" + port);
			}
			client.EndConnect(attempt);
			NetworkStream stream = client.GetStream();
			stream.ReadTimeout = ReadTimeoutMilliseconds;
			byte[] greeting = Encoding.ASCII.GetBytes(Greeting + token + "\n");
			stream.Write(greeting, 0, greeting.Length);
			if (ReadLine(stream) != Accepted) {
				throw new InvalidDataException("the Mac refused the token");
			}
			Log("connected to " + host + ":" + port);
			while (true) {
				byte kind = ReadExactly(stream, 1)[0];
				if (kind == PingFrame) {
					continue;
				}
				if (kind != TextFrame) {
					throw new InvalidDataException("unknown frame " + kind);
				}
				byte[] header = ReadExactly(stream, 4);
				int length = (header[0] << 24) | (header[1] << 16) | (header[2] << 8) | header[3];
				if (length < 0 || length > MaxTextBytes) {
					throw new InvalidDataException("text of " + length + " bytes is too long");
				}
				watcher.Invoke(new Action<string>(SetText), Encoding.UTF8.GetString(ReadExactly(stream, length)));
			}
		}
	}

	static string ReadLine(Stream stream) {
		StringBuilder line = new StringBuilder();
		while (line.Length < MaxLineBytes) {
			byte value = ReadExactly(stream, 1)[0];
			if (value == (byte)'\n') {
				return line.ToString();
			}
			line.Append((char)value);
		}
		throw new InvalidDataException("the Mac's answer is too long");
	}

	static byte[] ReadExactly(Stream stream, int count) {
		byte[] buffer = new byte[count];
		int offset = 0;
		while (offset < count) {
			int read = stream.Read(buffer, offset, count - offset);
			if (read == 0) {
				throw new EndOfStreamException("the Mac closed the connection");
			}
			offset += read;
		}
		return buffer;
	}

	static string WindowsLineEndings(string text) {
		return text.Replace("\r\n", "\n").Replace("\n", "\r\n");
	}

	static void ForgetOldCopies() {
		DateTime oldest = DateTime.UtcNow.AddSeconds(-RecentCopySeconds);
		recentCopies.RemoveAll(copy => copy.Key < oldest);
		if (recentCopies.Count > MaxRecentCopies) {
			recentCopies.RemoveRange(0, recentCopies.Count - MaxRecentCopies);
		}
	}

	// Runs for each clipboard change, including the ones SetText makes, which leave the sequence number
	// at ownSequence.
	static void RememberWindowsCopy() {
		if (GetClipboardSequenceNumber() == ownSequence) {
			return;
		}
		try {
			if (Clipboard.ContainsText(TextDataFormat.UnicodeText)) {
				recentCopies.Add(new KeyValuePair<DateTime, string>(DateTime.UtcNow, WindowsLineEndings(Clipboard.GetText(TextDataFormat.UnicodeText))));
			}
		} catch (ExternalException) {
		}
		ForgetOldCopies();
	}

	// Text that Windows copied reaches the Mac through UTM and comes back here. Setting it again would
	// replace the richer formats Windows has, such as formatted text, so leave a clipboard with the same text.
	static void SetText(string text) {
		if (text.Length == 0) {
			return;
		}
		string wanted = WindowsLineEndings(text);
		ForgetOldCopies();
		if (recentCopies.Exists(copy => copy.Value == wanted)) {
			Log("skipped text that Windows copied in the last " + RecentCopySeconds + " s");
			return;
		}
		try {
			if (Clipboard.ContainsText(TextDataFormat.UnicodeText) && WindowsLineEndings(Clipboard.GetText(TextDataFormat.UnicodeText)) == wanted) {
				return;
			}
			Clipboard.SetDataObject(new DataObject(DataFormats.UnicodeText, wanted), true, ClipboardRetries, ClipboardRetryMilliseconds);
			ownSequence = GetClipboardSequenceNumber();
			Log("set the clipboard to " + wanted.Length + " characters from the Mac");
		} catch (ExternalException error) {
			Log("cannot set the clipboard: " + error.Message);
		}
	}

	static void Log(string message) {
		if (message == lastLogged) {
			return;
		}
		lastLogged = message;
		try {
			FileInfo file = new FileInfo(logPath);
			if (file.Exists && file.Length > MaxLogBytes) {
				file.Delete();
			}
			File.AppendAllText(logPath, DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + " " + message + "\r\n");
		} catch (IOException) {
		} catch (UnauthorizedAccessException) {
		}
	}
}
