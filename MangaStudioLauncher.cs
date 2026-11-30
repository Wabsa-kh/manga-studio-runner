using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

internal static class MangaStudioLauncher
{
    [STAThread]
    private static void Main()
    {
        var root = AppDomain.CurrentDomain.BaseDirectory;
        var script = Path.Combine(root, "desktop.py");
        if (!File.Exists(script))
        {
            MessageBox.Show("Keep Manga Studio.exe in the Manga Studio folder. You can place a shortcut anywhere.",
                "Manga Studio", MessageBoxButtons.OK, MessageBoxIcon.Information);
            return;
        }

        var local = Path.Combine(root, @".venv\Scripts\python.exe");
        var installed = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments),
            @"ChatGPT\f\manga-benchmark-retry\.venv\Scripts\python.exe");
        var python = Environment.GetEnvironmentVariable("STUDIO_PYTHON");
        if (String.IsNullOrWhiteSpace(python))
            python = File.Exists(local) ? local : File.Exists(installed) ? installed : "python.exe";

        var directory = Path.Combine(root, @".private\desktop");
        var log = Path.Combine(directory, "launcher.log");
        try
        {
            Directory.CreateDirectory(directory);
            using (var process = new Process())
            {
                process.StartInfo = new ProcessStartInfo(python, "-u desktop.py --open")
                {
                    WorkingDirectory = root,
                    UseShellExecute = false,
                    CreateNoWindow = true,
                    RedirectStandardOutput = true,
                    RedirectStandardError = true
                };
                DataReceivedEventHandler record = (_, e) =>
                {
                    if (e.Data == null) return;
                    lock (process)
                    {
                        try { File.AppendAllText(log, e.Data + Environment.NewLine); }
                        catch (IOException) { }
                    }
                };
                process.OutputDataReceived += record;
                process.ErrorDataReceived += record;
                process.Start();
                process.BeginOutputReadLine();
                process.BeginErrorReadLine();
                process.WaitForExit();
                if (process.ExitCode != 0)
                    ShowFailure("The dashboard could not start. Check that Python, Node.js and GitHub CLI are available.", log);
            }
        }
        catch (Exception error)
        {
            ShowFailure(error.Message, log);
        }
    }

    private static void ShowFailure(string message, string log)
    {
        MessageBox.Show(message + "\n\nStartup log\n" + log, "Manga Studio",
            MessageBoxButtons.OK, MessageBoxIcon.Error);
    }
}
