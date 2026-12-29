// Інсталятор Вжика. Збирається вбудованим у Windows компілятором: installer\build.ps1
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("Вжик")]
[assembly: AssemblyProduct("Вжик")]
[assembly: AssemblyVersion("1.0.0.0")]

class SetupError : Exception { public SetupError(string text) : base(text) { } }

static class Program
{
    public static string Arg(string name)
    {
        foreach (string a in Environment.GetCommandLineArgs().Skip(1))
        {
            if (a == "/" + name) return "";
            if (a.StartsWith("/" + name + "=")) return a.Substring(name.Length + 2);
        }
        return null;
    }

    [STAThread]
    static int Main()
    {
        ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12;
        Application.EnableVisualStyles();
        bool quiet = Arg("quiet") != null;
        try
        {
            if (Arg("uninstall") != null) return Remover.Run(quiet);
#if TEST
            if (Arg("shot") != null)
            {
                var form = new SetupForm { StartPosition = FormStartPosition.Manual, Location = new Point(-5000, -5000), ShowInTaskbar = false };
                form.Show(); Application.DoEvents();
                using (var image = new Bitmap(form.Width, form.Height)) { form.DrawToBitmap(image, new Rectangle(Point.Empty, form.Size)); image.Save(Arg("shot")); }
                return 0;
            }
#endif
            if (!quiet) { Application.Run(new SetupForm()); return 0; }
            var setup = new Installer(Arg("dir") ?? Installer.DefaultDir, true);
            setup.Status = text => Console.WriteLine(text);
            setup.Run();
            return 0;
        }
        catch (Exception e)
        {
            if (quiet) Console.WriteLine("ПОМИЛКА: " + e.Message); else MessageBox.Show(e.Message, "Вжик", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}

class Installer
{
    const string PythonVersion = "3.12.10", FfmpegVersion = "9.1";
    public const string Marker = ".vzhyk", UninstallKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\Vzhyk";
    public static readonly string DefaultDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Vzhyk");

    public readonly string Dir;
    readonly bool desktop;
    public Action<string> Status = delegate { };
    public Action<double> Progress = delegate { };  // від 0 до 1, менше нуля - невідомо скільки
    public volatile bool Cancelled;
    Process child;

    public Installer(string dir, bool desktopLink)
    {
        dir = Path.GetFullPath(dir);
        // у чужу непорожню папку не пишемо
        if (Directory.Exists(dir) && !File.Exists(Path.Combine(dir, Marker)) && Directory.EnumerateFileSystemEntries(dir).Any())
            dir = Path.Combine(dir, "Vzhyk");
        if (Directory.Exists(dir) && !File.Exists(Path.Combine(dir, Marker)) && Directory.EnumerateFileSystemEntries(dir).Any())
            throw new SetupError("Папка вже зайнята іншими файлами:\n" + dir);
        Dir = dir;
        desktop = desktopLink;
    }

    public static bool HasNvidia { get { return File.Exists(Path.Combine(Environment.SystemDirectory, "nvcuda.dll")); } }

    public static bool HasRuntime
    {
        get { return new[] { "msvcp140.dll", "vcruntime140_1.dll" }.All(f => File.Exists(Path.Combine(Environment.SystemDirectory, f))); }
    }

    public void Run()
    {
        if (!Environment.Is64BitOperatingSystem) throw new SetupError("Потрібна 64-бітна Windows 10 або 11.");
        if (!HasRuntime) throw new SetupError("Спершу встановіть Microsoft Visual C++ (безкоштовно, з сайту Microsoft):\nhttps://aka.ms/vs/17/release/vc_redist.x64.exe\nПотім запустіть інсталятор ще раз.");
        CloseRunning(Dir);
        bool fresh = !Done("python", PythonVersion);
        long need = (fresh ? (HasNvidia ? 7L : 4L) : 1L) << 30;
        if (new DriveInfo(Path.GetPathRoot(Dir)).AvailableFreeSpace < need)
            throw new SetupError("Замало місця на диску " + Path.GetPathRoot(Dir) + ": потрібно " + (need >> 30) + " ГБ.");
        Directory.CreateDirectory(Dir);
        File.WriteAllText(Path.Combine(Dir, Marker), "1.0.0");

        Status("Копіюю програму…");
        foreach (string old in Directory.GetFiles(Dir, "*.py")) File.Delete(old);  // модулі старої версії
        using (var zip = new ZipArchive(Resource("app.zip")))
            foreach (ZipArchiveEntry e in zip.Entries) Extract(e, Path.Combine(Dir, e.FullName));
        File.Copy(Application.ExecutablePath, Path.Combine(Dir, "uninstall.exe"), true);

        Component("python", PythonVersion, "https://api.nuget.org/v3-flatcontainer/python/3.12.10/python.3.12.10.nupkg",
            "bbda4dcf688a94211b62d50968a91b38f305d0b8d1ecd90269f74a86f8a0a4fcebb7ca162a0753a47691eb3df0c964009bd3d8194c6fd19afae8d5fd01e1cc0f", name => name.StartsWith("tools/") ? name.Substring(6) : null);
        Component("ffmpeg", FfmpegVersion, "https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip",
            "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd",
            name => new[] { "ffmpeg.exe", "ffprobe.exe", "LICENSE" }.FirstOrDefault(f => name.EndsWith("/" + f)));

        Progress(-1);
        Status("Готую Python…");
        Python("-m ensurepip --default-pip");
        Status("Завантажую бібліотеки. Це найдовший крок…");
        Packages("packages.txt");
        if (HasNvidia)
        {
            Status("Завантажую бібліотеки NVIDIA, 1,2 ГБ…");
            Packages("packages-nvidia.txt");
        }
        Status("Перевіряю, чи все працює…");
#if TEST
        if (Environment.GetEnvironmentVariable("VZHYK_ANYHASH") == null)
#endif
        Python("-c \"import shutil, config; assert shutil.which('deno')\"");
        Python("-X utf8 -c \"import app, main, render, youtube, cv2, onnxruntime, faster_whisper; import shutil; assert shutil.which('ffmpeg')\"");

        Status("Створюю ярлики…");
        foreach (string link in Links(desktop)) Shortcut.Create(link, Path.Combine(Dir, @"python\pythonw.exe"), "-s -X utf8 app.py", Dir, Path.Combine(Dir, @"assets\brand\vzhyk.ico"));
        using (RegistryKey key = Registry.CurrentUser.CreateSubKey(UninstallKey))
        {
            key.SetValue("DisplayName", "Вжик");
            key.SetValue("DisplayVersion", "1.0.0");
            key.SetValue("DisplayIcon", Path.Combine(Dir, @"assets\brand\vzhyk.ico"));
            key.SetValue("InstallLocation", Dir);
            key.SetValue("UninstallString", "\"" + Path.Combine(Dir, "uninstall.exe") + "\" /uninstall");
            key.SetValue("NoModify", 1);
            key.SetValue("NoRepair", 1);
        }
        Progress(1);
        Status("Готово!");
    }

    public static List<string> Links(bool desktop)
    {
        string test = null;
#if TEST
        test = Environment.GetEnvironmentVariable("VZHYK_LINKS");
#endif
        var list = new List<string> { Path.Combine(test ?? Environment.GetFolderPath(Environment.SpecialFolder.Programs), "Вжик.lnk") };
        if (desktop) list.Add(Path.Combine(test ?? Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), test == null ? "Вжик.lnk" : "Вжик (стіл).lnk"));
        return list;
    }

    static bool Running(string dir)
    {
        string prefix = Path.Combine(dir, "python") + "\\";
        foreach (Process p in Process.GetProcesses().Where(p => p.ProcessName.StartsWith("python")))
            try { if (p.MainModule.FileName.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)) return true; }
            catch (System.ComponentModel.Win32Exception) { }  // чужий процес, до якого немає доступу
            catch (InvalidOperationException) { }             // уже завершився
        return false;
    }

    // З увімкненим автопошуком Вжик працює і без вікна, тому просимо його закритися. Зайнятий відмовить
    public static void CloseRunning(string dir)
    {
        if (!Running(dir)) return;
        string quit = "http://127.0.0.1:47321/api/quit";
#if TEST
        quit = Environment.GetEnvironmentVariable("VZHYK_QUIT") ?? quit;
#endif
        try
        {
            using (var web = new WebClient { Proxy = null })
            {
                web.Headers["X-Studio"] = "1";
                web.UploadString(quit, "{}");
            }
        }
        catch (WebException) { throw new SetupError("Вжик зараз працює: збирає або публікує ролик. Дочекайтеся кінця й спробуйте ще раз."); }
        for (int i = 0; Running(dir); i++)
        {
            if (i > 100) throw new SetupError("Вжик не закрився. Перезавантажте комп'ютер і спробуйте ще раз.");
            Thread.Sleep(100);
        }
    }

    public static string Installed()
    {
        using (RegistryKey key = Registry.CurrentUser.OpenSubKey(UninstallKey)) return key == null ? null : key.GetValue("InstallLocation") as string;
    }

    public static Stream Resource(string name) { return Assembly.GetExecutingAssembly().GetManifestResourceStream(name); }

    bool Done(string name, string version)
    {
        string mark = Path.Combine(Dir, name, ".version");
        return File.Exists(mark) && File.ReadAllText(mark) == version;
    }

    // Завантажує архів, звіряє контрольну суму й розпаковує у власну папку. Позначка .version з'являється останньою.
    void Component(string name, string version, string url, string hash, Func<string, string> target)
    {
        if (Done(name, version)) return;
        string file = Path.Combine(Dir, name + ".download"), folder = Path.Combine(Dir, name);
        Download(url, file, hash, name == "python" ? "Python" : "FFmpeg");
        Status("Розпаковую…");
        Progress(-1);
        if (Directory.Exists(folder)) Directory.Delete(folder, true);
        using (ZipArchive zip = ZipFile.OpenRead(file))
            foreach (ZipArchiveEntry e in zip.Entries)
            {
                Check();
                string path = target(Uri.UnescapeDataString(e.FullName));
                if (!string.IsNullOrEmpty(path)) Extract(e, Path.Combine(folder, path));
            }
        File.Delete(file);
        File.WriteAllText(Path.Combine(folder, ".version"), version);
    }

    void Extract(ZipArchiveEntry entry, string path)
    {
        path = Path.GetFullPath(path);
        if (!path.StartsWith(Dir + "\\", StringComparison.OrdinalIgnoreCase)) throw new SetupError("Пошкоджений архів");
        if (entry.FullName.EndsWith("/")) return;
        Directory.CreateDirectory(Path.GetDirectoryName(path));
        entry.ExtractToFile(path, true);
    }

    void Download(string url, string file, string hash, string title)
    {
#if TEST
        url = Environment.GetEnvironmentVariable("VZHYK_" + title.ToUpper()) ?? url;
#endif
        try
        {
            var request = (HttpWebRequest)WebRequest.Create(url);
            request.ReadWriteTimeout = 60000;
            long done = File.Exists(file) ? new FileInfo(file).Length : 0;  // продовжуємо обірване
            if (done > 0) request.AddRange(done);
            using (var response = (HttpWebResponse)request.GetResponse())
            using (Stream from = response.GetResponseStream())
            using (var to = new FileStream(file, response.StatusCode == HttpStatusCode.PartialContent ? FileMode.Append : FileMode.Create))
            {
                var buffer = new byte[1 << 16];
                done = to.Position;
                long total = response.ContentLength < 0 ? -1 : response.ContentLength + done;
                int n, shown = -1;
                while ((n = from.Read(buffer, 0, buffer.Length)) > 0)
                {
                    Check();
                    to.Write(buffer, 0, n);
                    done += n;
                    if (total <= 0 || (int)(100 * done / total) == shown) continue;
                    shown = (int)(100 * done / total);
                    Status(string.Format("Завантажую {0}: {1} з {2} МБ", title, done >> 20, total >> 20));
                    Progress((double)done / total);
                }
            }
        }
        catch (WebException e)
        {
            var answer = e.Response as HttpWebResponse;
            // 416: файл уже цілий, лишилося звірити суму
            if (answer == null || (int)answer.StatusCode != 416) throw new SetupError(Lost(title) + e.Message);
        }
        catch (IOException e) { throw new SetupError(Lost(title) + e.Message); }
        string actual;
        using (HashAlgorithm algorithm = hash.Length == 64 ? (HashAlgorithm)SHA256.Create() : SHA512.Create())
        using (FileStream s = File.OpenRead(file)) actual = BitConverter.ToString(algorithm.ComputeHash(s)).Replace("-", "").ToLowerInvariant();
#if TEST
        if (Environment.GetEnvironmentVariable("VZHYK_ANYHASH") != null) return;
#endif
        if (actual == hash) return;
        File.Delete(file);
        throw new SetupError("Файл " + title + " не збігається з офіційним, тому його видалено. Спробуйте ще раз пізніше.");
    }

    static string Lost(string title) { return "Не вдалося завантажити " + title + ". Перевірте інтернет і спробуйте ще раз: завантаження продовжиться з місця зупинки.\n"; }

    void Packages(string list)
    {
        string file = Path.Combine(Dir, list);
        using (Stream from = Resource(list)) using (FileStream to = File.Create(file)) from.CopyTo(to);
#if TEST
        if (Environment.GetEnvironmentVariable("VZHYK_ANYHASH") != null) File.WriteAllLines(file, File.ReadAllLines(file).Where(l => !l.StartsWith("deno")));
#endif
        Python("-m pip --isolated install --no-input --disable-pip-version-check --no-warn-script-location --only-binary :all: -r " + list);
        File.Delete(file);
    }

    void Python(string args)
    {
        var info = new ProcessStartInfo(Path.Combine(Dir, @"python\python.exe"), "-s " + args)
        {
            WorkingDirectory = Dir, UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
        };
        info.EnvironmentVariables["PYTHONUTF8"] = "1";
        foreach (string name in new[] { "PYTHONHOME", "PYTHONPATH" }) info.EnvironmentVariables.Remove(name);
        var tail = new Queue<string>();
        DataReceivedEventHandler line = (s, e) =>
        {
            if (string.IsNullOrWhiteSpace(e.Data)) return;
            lock (tail)
            {
                File.AppendAllText(Path.Combine(Dir, "install.log"), e.Data + "\r\n");
                tail.Enqueue(e.Data);
                if (tail.Count > 6) tail.Dequeue();
            }
        };
        using (child = new Process { StartInfo = info })
        {
            child.OutputDataReceived += line;
            child.ErrorDataReceived += line;
            child.Start();
            child.BeginOutputReadLine();
            child.BeginErrorReadLine();
            while (!child.WaitForExit(200))
                if (Cancelled) { try { child.Kill(); } catch (InvalidOperationException) { } }
            child.WaitForExit();  // дочитати вивід
            Check();
            if (child.ExitCode != 0) lock (tail) throw new SetupError("Крок не вдався. Перевірте інтернет і запустіть ще раз: готове вдруге не завантажується.\n\n" + string.Join("\n", tail) + "\n\nПовний журнал: " + Path.Combine(Dir, "install.log"));
        }
    }

    void Check() { if (Cancelled) throw new OperationCanceledException(); }
}

static class Remover
{
    // Прибирає лише своє. Відео, ролики, профілі, реклама, музика й ключ YouTube лишаються.
    public static int Run(bool quiet)
    {
        string dir = Program.Arg("dir") ?? Path.GetDirectoryName(Application.ExecutablePath);
        if (!File.Exists(Path.Combine(dir, Installer.Marker))) throw new SetupError("У цій папці Вжика немає:\n" + dir);
        if (Program.Arg("dir") == null)
        {
            if (!quiet && MessageBox.Show("Видалити Вжика?\n\nВаші відео, ролики, профілі й ключ YouTube залишаться в папці:\n" + dir, "Вжик", MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes) return 0;
            Installer.CloseRunning(dir);
            // програма не може видалити сама себе, тож працює копія
            string copy = Path.Combine(Path.GetTempPath(), "vzhyk-uninstall.exe");
            File.Copy(Application.ExecutablePath, copy, true);
            Process.Start(new ProcessStartInfo(copy, "/uninstall \"/dir=" + dir + "\"" + (quiet ? " /quiet" : "")) { UseShellExecute = false });
            return 0;
        }
        Installer.CloseRunning(dir);
        string self = Path.Combine(dir, "uninstall.exe");
        for (int i = 0; File.Exists(self); i++)
            try { File.Delete(self); } catch (Exception) { if (i > 50) throw; Thread.Sleep(100); }
        foreach (string folder in new[] { "python", "ffmpeg", "models", "__pycache__" })
            if (Directory.Exists(Path.Combine(dir, folder))) Directory.Delete(Path.Combine(dir, folder), true);
        using (var zip = new ZipArchive(Installer.Resource("app.zip")))
            foreach (ZipArchiveEntry e in zip.Entries)
                if (!e.FullName.EndsWith("/")) File.Delete(Path.Combine(dir, e.FullName));
        foreach (string file in new[] { "install.log", "studio.log", "packages.txt", "packages-nvidia.txt", "python.download", "ffmpeg.download", Installer.Marker }) File.Delete(Path.Combine(dir, file));
        foreach (string link in Installer.Links(true)) if (Shortcut.Target(link).StartsWith(dir + "\\", StringComparison.OrdinalIgnoreCase)) File.Delete(link);
        if (dir.Equals(Installer.Installed(), StringComparison.OrdinalIgnoreCase)) Registry.CurrentUser.DeleteSubKeyTree(Installer.UninstallKey);
        DeleteEmpty(dir);
        if (!quiet) MessageBox.Show(Directory.Exists(dir) ? "Вжика видалено. Ваші файли лишилися тут:\n" + dir : "Вжика видалено.", "Вжик");
        return 0;
    }

    static void DeleteEmpty(string dir)
    {
        foreach (string sub in Directory.GetDirectories(dir)) DeleteEmpty(sub);
        if (!Directory.EnumerateFileSystemEntries(dir).Any()) try { Directory.Delete(dir); } catch (IOException) { }
    }
}

// Ярлики через IShellLinkW: WScript.Shell губить кирилицю на нечеських і неукраїнських Windows
static class Shortcut
{
    [ComImport, Guid("00021401-0000-0000-C000-000000000046")] class ShellLink { }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("000214F9-0000-0000-C000-000000000046")]
    interface IShellLinkW
    {
        void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder file, int max, IntPtr data, int flags);
        void GetIDList(out IntPtr id); void SetIDList(IntPtr id);
        void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder name, int max); void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string name);
        void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder dir, int max); void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string dir);
        void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder args, int max); void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string args);
        void GetHotkey(out short key); void SetHotkey(short key);
        void GetShowCmd(out int cmd); void SetShowCmd(int cmd);
        void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int max, out int icon); void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string path, int icon);
        void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string path, int reserved);
        void Resolve(IntPtr window, int flags);
        void SetPath([MarshalAs(UnmanagedType.LPWStr)] string file);
    }

    public static void Create(string link, string target, string args, string dir, string icon)
    {
        var shell = (IShellLinkW)new ShellLink();
        shell.SetPath(target); shell.SetArguments(args); shell.SetWorkingDirectory(dir); shell.SetIconLocation(icon, 0);
        shell.SetDescription("Вертикальні ролики зі стрімів");
        ((IPersistFile)shell).Save(link, true);
    }

    public static string Target(string link)
    {
        if (!File.Exists(link)) return "";
        var shell = (IShellLinkW)new ShellLink();
        ((IPersistFile)shell).Load(link, 0);
        var path = new StringBuilder(1024);
        shell.GetPath(path, path.Capacity, IntPtr.Zero, 0);
        return path.ToString();
    }
}

class SetupForm : Form
{
    readonly TextBox path = new TextBox();
    readonly CheckBox desktop = new CheckBox { Text = "Ярлик на робочому столі", Checked = true, AutoSize = true };
    readonly Button browse = Make("Змінити…"), go = Make("Встановити");
    readonly ProgressBar bar = new ProgressBar { Maximum = 1000, Visible = false };
    readonly Label status = new Label { AutoSize = false };
    Installer work;
    bool finished;

    static Button Make(string text) { return new Button { Text = text, FlatStyle = FlatStyle.Flat, AutoSize = true, MinimumSize = new Size(100, 32) }; }

    public SetupForm()
    {
        Text = "Встановлення Вжика";
        Font = new Font("Segoe UI", 10);
        AutoScaleDimensions = new SizeF(96, 96);
        AutoScaleMode = AutoScaleMode.Dpi;
        ClientSize = new Size(600, 430);
        FormBorderStyle = FormBorderStyle.FixedSingle;
        MaximizeBox = false;
        StartPosition = FormStartPosition.CenterScreen;
        BackColor = Color.FromArgb(16, 21, 29);
        ForeColor = Color.FromArgb(230, 235, 242);
        Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);

        var logo = new PictureBox { Image = Image.FromStream(Installer.Resource("logo.png")), SizeMode = PictureBoxSizeMode.Zoom, Bounds = new Rectangle(24, 24, 96, 96) };
        var title = new Label { Text = "Вжик", Font = new Font("Segoe UI Semibold", 24), AutoSize = true, Location = new Point(136, 26) };
        var about = new Label { Text = "Робить вертикальні ролики зі стрімів", AutoSize = true, Location = new Point(141, 78) };
        var info = new Label
        {
            Bounds = new Rectangle(24, 140, 552, 84), ForeColor = Color.FromArgb(146, 158, 173),
            Text = "З інтернету завантажаться Python, FFmpeg і бібліотеки" + (Installer.HasNvidia ? ", зокрема для вашої відеокарти NVIDIA: близько 1,8 ГБ." : ": близько 0,5 ГБ. Без відеокарти NVIDIA розпізнавання мови працюватиме повільніше.") +
                   " Під час першої нарізки додасться модель мови. Права адміністратора не потрібні."
        };
        path.Text = Installer.Installed() ?? Installer.DefaultDir;
        path.Bounds = new Rectangle(24, 236, 436, 27);
        path.AccessibleName = "Папка для програми";
        path.BackColor = Color.FromArgb(32, 43, 57); path.ForeColor = ForeColor; path.BorderStyle = BorderStyle.FixedSingle;
        browse.Location = new Point(472, 233);
        desktop.Location = new Point(24, 276);
        status.Bounds = new Rectangle(24, 312, 552, 24);
        bar.Bounds = new Rectangle(24, 340, 552, 14);
        var licences = new LinkLabel { Text = "Ліцензії компонентів", AutoSize = true, Location = new Point(24, 388), LinkColor = Color.FromArgb(87, 153, 214) };
        go.Location = new Point(440, 378); go.Size = new Size(136, 36); go.BackColor = Color.FromArgb(59, 113, 161); go.ForeColor = Color.White; go.FlatAppearance.BorderSize = 0;
        browse.FlatAppearance.BorderColor = Color.FromArgb(58, 74, 95);
        Controls.AddRange(new Control[] { logo, title, about, info, path, browse, desktop, status, bar, licences, go });
        AcceptButton = go;

        browse.Click += delegate
        {
            using (var dialog = new FolderBrowserDialog { Description = "Куди встановити? Тут лежатимуть і ваші відео, тож виберіть диск із запасом місця." })
                if (dialog.ShowDialog(this) == DialogResult.OK) path.Text = Path.Combine(dialog.SelectedPath, "Vzhyk");
        };
        licences.LinkClicked += delegate
        {
            using (var reader = new StreamReader(Installer.Resource("licences.txt"), Encoding.UTF8))
            using (var window = new Form { Text = "Ліцензії компонентів", ClientSize = new Size(700, 480), StartPosition = FormStartPosition.CenterParent, Font = Font })
            {
                window.Controls.Add(new TextBox { Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical, Dock = DockStyle.Fill, Text = reader.ReadToEnd().Replace("\r", "").Replace("\n", "\r\n"), SelectionStart = 0 });
                window.ShowDialog(this);
            }
        };
        go.Click += delegate { if (finished) Launch(); else Begin(); };
        FormClosing += (s, e) =>
        {
            if (work == null || finished) return;
            e.Cancel = true;
            if (MessageBox.Show(this, "Зупинити встановлення? Завантажене збережеться.", Text, MessageBoxButtons.YesNo) == DialogResult.Yes && work != null) work.Cancelled = true;
        };
    }

    void Begin()
    {
        if (!Installer.HasRuntime)
        {
            if (MessageBox.Show(this, "Потрібен безкоштовний компонент Microsoft Visual C++. Відкрити завантаження з сайту Microsoft?\n\nВстановіть його й натисніть «Встановити» ще раз.", Text, MessageBoxButtons.YesNo) == DialogResult.Yes)
                Process.Start("https://aka.ms/vs/17/release/vc_redist.x64.exe");
            return;
        }
        try { work = new Installer(path.Text.Trim(), desktop.Checked); }
        catch (Exception e) { MessageBox.Show(this, e.Message, Text); return; }
        path.Text = work.Dir;
        Busy(true);
        work.Status = text => BeginInvoke((Action)(() => status.Text = text));
        work.Progress = part => BeginInvoke((Action)(() =>
        {
            bar.Style = part < 0 ? ProgressBarStyle.Marquee : ProgressBarStyle.Continuous;
            if (part >= 0) bar.Value = (int)(1000 * Math.Min(1, part));
        }));
        new Thread(() =>
        {
            Exception error = null;
            try { work.Run(); } catch (Exception e) { error = e; }
            BeginInvoke((Action)(() => End(error)));
        }) { IsBackground = true }.Start();
    }

    void End(Exception error)
    {
        finished = error == null;
        work = null;
        Busy(false);
        if (finished) { go.Text = "Запустити"; path.Enabled = browse.Enabled = desktop.Enabled = false; status.Text = "Готово! Вжик є в меню «Пуск»."; bar.Visible = true; }
        else if (error is OperationCanceledException) status.Text = "Зупинено. Можна продовжити будь-коли.";
        else { status.Text = "Не вдалося встановити"; MessageBox.Show(this, error.Message, Text, MessageBoxButtons.OK, MessageBoxIcon.Error); }
    }

    void Busy(bool on) { path.Enabled = browse.Enabled = desktop.Enabled = go.Enabled = !on; bar.Visible = on; }

    void Launch()
    {
        Process.Start(new ProcessStartInfo(Path.Combine(path.Text, @"python\pythonw.exe"), "-s -X utf8 app.py") { WorkingDirectory = path.Text, UseShellExecute = false });
        Close();
    }
}
