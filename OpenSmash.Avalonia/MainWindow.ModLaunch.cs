using System.Text.Json;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Controls.Primitives;
using Avalonia.Input;
using Avalonia.Layout;
using Avalonia.Media;
using Avalonia.Platform.Storage;
using Avalonia.Threading;
using OpenSmash.Core;
using OpenSmash.Launcher;

namespace OpenSmash;

// Play Modded launcher flow:
//   Step 1: 1. Play Modded without HDR   |   2. Play Modded with HDR   |   [Update HDR...]
//   Step 2 (if With HDR): Offline Mode   |   Online Mode               |   [Update HDR...]
//   Step 3 (if Online Mode): Scrollable checklist of optional plugins & mods with file-based tags,
//                            persisted in config/hdr_online_selection.json.
//   Update HDR dialog: checks GitHub HDR-Development/HDR-PreReleases, downloads delta/full package,
//                      applies symbol-collision patch + CSS fix + conflicts/SUTE/voice sync + rebuild.
public sealed partial class MainWindow
{
    sealed class OnlineEntry
    {
        public string Kind { get; init; } = "mods";
        public string Name { get; init; } = "";
        public string Desc { get; init; } = "";
        public List<string> Tags { get; init; } = new();
        public bool Risky { get; init; }
        public bool ClientCosmetic { get; init; }
        public bool Selected { get; set; }
        public bool Enabled { get; init; } = true;
    }

    sealed class OnlineListData
    {
        public bool HdrInstalled { get; init; }
        public string HdrVersion { get; init; } = "";
        public string LastProfile { get; init; } = "hdr-offline";
        public bool ClientCosmetics { get; set; } = true;
        public List<OnlineEntry> Entries { get; init; } = new();
    }

    static readonly string[] GameplayTags = ["PLUGIN", "ANIM", "PARAM", "STAGE", "ADDED-SLOTS"];

    async Task<OnlineListData?> LoadHdrOnlineList()
    {
        string raw = await Python("os_mods.py", "hdr-online-list");
        using var doc = JsonDocument.Parse(raw);
        var root = doc.RootElement;
        bool installed = root.TryGetProperty("hdr_installed", out var hi) && hi.GetBoolean();
        string version = root.TryGetProperty("hdr_version", out var hv) ? (hv.GetString() ?? "") : "";
        string last = root.TryGetProperty("last_profile", out var lp) ? (lp.GetString() ?? "hdr-offline") : "hdr-offline";
        bool clientCosmetics = !root.TryGetProperty("client_cosmetics", out var cc) || cc.GetBoolean();
        var entries = new List<OnlineEntry>();
        if (root.TryGetProperty("entries", out var arr) && arr.ValueKind == JsonValueKind.Array)
        {
            foreach (var el in arr.EnumerateArray())
            {
                var tags = new List<string>();
                if (el.TryGetProperty("tags", out var ta) && ta.ValueKind == JsonValueKind.Array)
                    foreach (var t in ta.EnumerateArray())
                        if (t.GetString() is string ts) tags.Add(ts);
                entries.Add(new OnlineEntry
                {
                    Kind = el.TryGetProperty("kind", out var k) ? (k.GetString() ?? "mods") : "mods",
                    Name = el.TryGetProperty("name", out var n) ? (n.GetString() ?? "") : "",
                    Desc = el.TryGetProperty("desc", out var d) ? (d.GetString() ?? "") : "",
                    Tags = tags,
                    Risky = el.TryGetProperty("risky", out var r) && r.GetBoolean(),
                    ClientCosmetic = el.TryGetProperty("client_cosmetic", out var cm) && cm.GetBoolean(),
                    Selected = el.TryGetProperty("selected", out var s) && s.GetBoolean(),
                    Enabled = !el.TryGetProperty("enabled", out var en) || en.GetBoolean(),
                });
            }
        }
        return new OnlineListData
        {
            HdrInstalled = installed,
            HdrVersion = version,
            LastProfile = last,
            ClientCosmetics = clientCosmetics,
            Entries = entries,
        };
    }

    async Task SaveHdrOnlineSelection(Project project, OnlineListData data)
    {
        var entries = data.Entries;
        var payload = new
        {
            mods = entries.Where(e => e.Kind == "mods" && e.Selected).Select(e => e.Name).ToArray(),
            plugins = entries.Where(e => e.Kind == "plugins" && e.Selected).Select(e => e.Name).ToArray(),
            visible_mods = entries.Where(e => e.Kind == "mods").Select(e => e.Name).ToArray(),
            visible_plugins = entries.Where(e => e.Kind == "plugins").Select(e => e.Name).ToArray(),
            client_cosmetics = data.ClientCosmetics,
        };
        Directory.CreateDirectory(project.PathIn("build"));
        string tmp = project.PathIn("build", "hdr_online_selection_save.tmp.json");
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(tmp)!);
            await File.WriteAllTextAsync(tmp, JsonSerializer.Serialize(payload));
            string res = await Python("os_mods.py", "hdr-online-save", tmp);
            string? line = res.Split('\n').LastOrDefault(l => l.StartsWith("RESULT "));
            if (line == null) throw new InvalidOperationException(res);
            using var doc = JsonDocument.Parse(line[7..]);
            if (!doc.RootElement.GetProperty("ok").GetBoolean()) throw new InvalidOperationException(res);
        }
        finally
        {
            try { if (File.Exists(tmp)) File.Delete(tmp); } catch (IOException) { }
        }
    }

    async Task OpenHdrManager()
    {
        if (Surface.OperationRunning || Surface.GameRunning || Surface.IsInstalling) return;
        var project = RequireProject();
        bool installed = false;
        string version = "";
        try
        {
            var data = await LoadHdrOnlineList();
            if (data != null) { installed = data.HdrInstalled; version = data.HdrVersion; }
        }
        catch (Exception)
        {
            installed = File.Exists(project.PathIn("dump", "hdr", "installed.json")) || Directory.Exists(project.PathIn("mods", "hdr"));
        }
        await ShowHdrUpdateDialog(project, installed, version);
        Surface.InvalidateVisual();
    }

    async Task<string?> ChooseModdedLaunchMode(Project project)
    {
        OnlineListData? data = null;
        try { data = await LoadHdrOnlineList(); }
        catch (Exception) { }
        data ??= new OnlineListData
        {
            HdrInstalled = File.Exists(project.PathIn("dump", "hdr", "installed.json")) || Directory.Exists(project.PathIn("mods", "hdr")),
            HdrVersion = "",
            LastProfile = "no-hdr",
            ClientCosmetics = true,
            Entries = new List<OnlineEntry>(),
        };

        while (true)
        {
            string hdrQueueLine = HdrQueue.CardLine(project.Root);
            string? step1 = await AskHdrOrNoHdr(data.HdrInstalled, data.HdrVersion, data.LastProfile, hdrQueueLine);
            if (step1 == null) return null;
            if (step1 == "update-hdr")
            {
                await ShowHdrUpdateDialog(project, data.HdrInstalled, data.HdrVersion);
                try { data = await LoadHdrOnlineList() ?? data; } catch (Exception) { }
                Surface.InvalidateVisual();
                continue;
            }
            if (step1 == "no-hdr") return "no-hdr";
            if (!data.HdrInstalled) continue;

            // Step 2: HDR -> Offline Mode or Online Mode
            while (true)
            {
                int savedCount = data.Entries.Count(e => e.Selected);
                hdrQueueLine = HdrQueue.CardLine(project.Root);
                string? step2 = await AskHdrOfflineOrOnline(data.HdrVersion, data.LastProfile, savedCount, hdrQueueLine);
                if (step2 == null) return null;
                if (step2 == "back") break;
                if (step2 == "update-hdr")
                {
                    await ShowHdrUpdateDialog(project, data.HdrInstalled, data.HdrVersion);
                    try { data = await LoadHdrOnlineList() ?? data; } catch (Exception) { }
                    Surface.InvalidateVisual();
                    continue;
                }
                if (step2 == "hdr-offline") return "hdr-offline";

                // Step 3: HDR Online Mode -> Pick mods/plugins to keep
                string? step3 = await AskHdrOnlineSelection(data);
                if (step3 == null) return null;
                if (step3 == "back") continue;
                await SaveHdrOnlineSelection(project, data);
                return "hdr-online";
            }
        }
    }

    static Button ChoiceCard(string badge, string title, string subtitle, bool accent, bool lastUsed)
    {
        var head = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
        head.Children.Add(new TextBlock
        {
            Text = badge,
            FontWeight = FontWeight.Bold,
            FontSize = 11,
            Foreground = Brush.Parse(accent ? "#FB7185" : "#93C5FD"),
            VerticalAlignment = VerticalAlignment.Center,
        });
        if (lastUsed)
        {
            head.Children.Add(new TextBlock
            {
                Text = "• LAST USED",
                FontWeight = FontWeight.SemiBold,
                FontSize = 11,
                Foreground = Brush.Parse("#9CA3AF"),
                VerticalAlignment = VerticalAlignment.Center,
            });
        }
        var stack = new StackPanel { Spacing = 4 };
        stack.Children.Add(head);
        stack.Children.Add(new TextBlock
        {
            Text = title,
            FontWeight = FontWeight.Bold,
            FontSize = 16,
            Foreground = Brushes.White,
        });
        stack.Children.Add(new TextBlock
        {
            Text = subtitle,
            FontSize = 12.5,
            Foreground = Brush.Parse("#D1D5DB"),
            TextWrapping = TextWrapping.Wrap,
        });
        return new Button
        {
            Content = stack,
            HorizontalAlignment = HorizontalAlignment.Stretch,
            HorizontalContentAlignment = HorizontalAlignment.Left,
            Padding = new Thickness(16, 12),
            Background = Brush.Parse(accent ? "#26161B" : "#1B1B22"),
            BorderBrush = Brush.Parse(accent ? "#E11D48" : "#343440"),
            BorderThickness = new Thickness(1.5),
            CornerRadius = new CornerRadius(6),
        };
    }

    static Button UpdateHdrButton(bool hdrInstalled = true) => new()
    {
        Content = hdrInstalled ? "Update HDR…" : "Install HDR…",
        Padding = new Thickness(14, 8),
        Background = Brush.Parse(hdrInstalled ? "#1D2636" : "#2D1820"),
        BorderBrush = Brush.Parse(hdrInstalled ? "#3B82F6" : "#E11D48"),
        BorderThickness = new Thickness(1),
        Foreground = Brush.Parse(hdrInstalled ? "#DBEAFE" : "#FFE4E6"),
        FontWeight = FontWeight.SemiBold,
    };

    async Task<string?> AskHdrOrNoHdr(bool hdrInstalled, string hdrVersion, string lastProfile, string hdrQueueLine)
    {
        var rows = new StackPanel { Margin = new Thickness(22), Spacing = 12 };
        var window = new Window
        {
            Title = "Play Modded",
            Width = 520,
            SizeToContent = SizeToContent.Height,
            CanResize = false,
            WindowStartupLocation = WindowStartupLocation.CenterOwner,
            Background = Brush.Parse("#141418"),
            Foreground = Brushes.White,
            Content = rows,
        };

        rows.Children.Add(new TextBlock
        {
            Text = "PLAY MODDED",
            FontSize = 20,
            FontWeight = FontWeight.Bold,
            Foreground = Brushes.White,
        });
        rows.Children.Add(new TextBlock
        {
            Text = hdrInstalled
                ? $"Choose how to start your modded game ({(string.IsNullOrEmpty(hdrVersion) ? "HDR" : "HDR " + hdrVersion)} installed):"
                : "Choose how to start your modded game (HDR is not installed yet):",
            FontSize = 13,
            Foreground = Brush.Parse("#9CA3AF"),
            TextWrapping = TextWrapping.Wrap,
        });

        var noHdr = ChoiceCard(
            "1 / BASE MODS",
            "1. Play Modded without HDR",
            "Runs your enabled mods on standard Smash Ultimate without HewDraw Remix or its stage plugins.",
            accent: false,
            lastUsed: hdrInstalled && lastProfile == "no-hdr");
        var withHdr = hdrInstalled
            ? ChoiceCard(
                "2 / HEWDRAW REMIX",
                "2. Play Modded with HDR",
                $"Runs HewDraw Remix — Offline Mode (all mods) or Online Mode (choose mods). {hdrQueueLine}.",
                accent: true,
                lastUsed: lastProfile is "hdr-offline" or "hdr-online")
            : ChoiceCard(
                "2 / HEWDRAW REMIX (NOT INSTALLED)",
                "2. Install HDR (HewDraw Remix)",
                "Downloads the latest HDR prerelease from GitHub (or lets you pick a local ZIP), applies OpenSmash patches, and builds plugins.",
                accent: true,
                lastUsed: false);

        var footer = new Grid
        {
            ColumnDefinitions = new ColumnDefinitions("Auto,*,Auto"),
            Margin = new Thickness(0, 4, 0, 0),
        };
        var updateBtn = UpdateHdrButton(hdrInstalled);
        var cancel = new Button { Content = "Cancel", Padding = new Thickness(18, 8) };
        Grid.SetColumn(updateBtn, 0);
        Grid.SetColumn(cancel, 2);
        footer.Children.Add(updateBtn);
        footer.Children.Add(cancel);

        noHdr.Click += (_, _) => window.Close("no-hdr");
        withHdr.Click += (_, _) => window.Close(hdrInstalled ? "with-hdr" : "update-hdr");
        updateBtn.Click += (_, _) => window.Close("update-hdr");
        cancel.Click += (_, _) => window.Close(null);
        window.KeyDown += (_, e) =>
        {
            if (e.Key == Key.Escape) window.Close(null);
            else if (e.Key is Key.D1 or Key.NumPad1) window.Close("no-hdr");
            else if (e.Key is Key.D2 or Key.NumPad2) window.Close(hdrInstalled ? "with-hdr" : "update-hdr");
        };

        rows.Children.Add(noHdr);
        rows.Children.Add(withHdr);
        rows.Children.Add(footer);
        return await window.ShowDialog<string?>(this);
    }

    async Task<string?> AskHdrOfflineOrOnline(string hdrVersion, string lastProfile, int savedCount, string hdrQueueLine)
    {
        var rows = new StackPanel { Margin = new Thickness(22), Spacing = 12 };
        var window = new Window
        {
            Title = "Play Modded with HDR",
            Width = 520,
            SizeToContent = SizeToContent.Height,
            CanResize = false,
            WindowStartupLocation = WindowStartupLocation.CenterOwner,
            Background = Brush.Parse("#141418"),
            Foreground = Brushes.White,
            Content = rows,
        };

        rows.Children.Add(new TextBlock
        {
            Text = "PLAY MODDED WITH HDR",
            FontSize = 20,
            FontWeight = FontWeight.Bold,
            Foreground = Brushes.White,
        });
        rows.Children.Add(new TextBlock
        {
            Text = $"Select an HDR mod preset ({(string.IsNullOrEmpty(hdrVersion) ? "HDR" : hdrVersion)}):",
            FontSize = 13,
            Foreground = Brush.Parse("#9CA3AF"),
            TextWrapping = TextWrapping.Wrap,
        });

        var offline = ChoiceCard(
            "1 / ALL MODS",
            "1. Offline Mode",
            "HDR + all your enabled mods (movesets, added slots, custom stages, skins, music).",
            accent: false,
            lastUsed: lastProfile == "hdr-offline");
        var online = ChoiceCard(
            "2 / WIFI-SAFE PICKER",
            "2. Online Mode",
            $"Stock HDR + pick extra mods & plugins ({savedCount} saved). {hdrQueueLine}.",
            accent: true,
            lastUsed: lastProfile == "hdr-online");

        var footer = new Grid
        {
            ColumnDefinitions = new ColumnDefinitions("Auto,*,Auto,Auto"),
            ColumnSpacing = 8,
            Margin = new Thickness(0, 4, 0, 0),
        };
        var back = new Button { Content = "← Back", Padding = new Thickness(16, 8) };
        var updateBtn = UpdateHdrButton();
        var cancel = new Button { Content = "Cancel", Padding = new Thickness(16, 8) };
        Grid.SetColumn(back, 0);
        Grid.SetColumn(updateBtn, 2);
        Grid.SetColumn(cancel, 3);
        footer.Children.Add(back);
        footer.Children.Add(updateBtn);
        footer.Children.Add(cancel);

        offline.Click += (_, _) => window.Close("hdr-offline");
        online.Click += (_, _) => window.Close("hdr-online");
        back.Click += (_, _) => window.Close("back");
        updateBtn.Click += (_, _) => window.Close("update-hdr");
        cancel.Click += (_, _) => window.Close(null);
        window.KeyDown += (_, e) =>
        {
            if (e.Key == Key.Escape) window.Close("back");
            else if (e.Key is Key.D1 or Key.NumPad1) window.Close("hdr-offline");
            else if (e.Key is Key.D2 or Key.NumPad2) window.Close("hdr-online");
        };

        rows.Children.Add(offline);
        rows.Children.Add(online);
        rows.Children.Add(footer);
        return await window.ShowDialog<string?>(this);
    }

    async Task ShowHdrUpdateDialog(Project project, bool hdrInstalled, string installedVersion)
    {
        bool running = false;
        bool isInstalled = hdrInstalled;
        string currentVer = installedVersion;
        bool updateAvailable = false;

        var rootGrid = new Grid
        {
            Margin = new Thickness(22),
            RowDefinitions = new RowDefinitions("Auto,Auto,Auto,Auto,*,Auto"),
            RowSpacing = 10,
        };
        var window = new Window
        {
            Title = isInstalled ? "Update & Patch HDR" : "Install & Patch HDR",
            Width = 740,
            Height = 530,
            MinWidth = 580,
            MinHeight = 400,
            CanResize = true,
            WindowStartupLocation = WindowStartupLocation.CenterOwner,
            Background = Brush.Parse("#141418"),
            Foreground = Brushes.White,
            Content = rootGrid,
        };

        // Row 0: Header
        var header = new StackPanel { Spacing = 3 };
        var headerTitle = new TextBlock
        {
            Text = isInstalled ? "UPDATE & PATCH HDR PRERELEASE" : "INSTALL & PATCH HDR PRERELEASE",
            FontSize = 19,
            FontWeight = FontWeight.Bold,
            Foreground = Brushes.White,
        };
        header.Children.Add(headerTitle);
        header.Children.Add(new TextBlock
        {
            Text = "Checks GitHub HDR-Development/HDR-PreReleases, downloads the latest package (or installs from a local ZIP), applies OpenSmash patches (plugin symbol-collision fix, CSS icon order, conflict/voice sync, hdr-motion), and builds/links HDR plugins.",
            FontSize = 12,
            Foreground = Brush.Parse("#9CA3AF"),
            TextWrapping = TextWrapping.Wrap,
        });
        Grid.SetRow(header, 0);
        rootGrid.Children.Add(header);

        // Row 1: Release status card
        var statusTitle = new TextBlock
        {
            Text = "Checking for HDR prereleases…",
            FontSize = 14,
            FontWeight = FontWeight.SemiBold,
            Foreground = Brushes.White,
            TextWrapping = TextWrapping.Wrap,
        };
        var statusDetail = new TextBlock
        {
            Text = isInstalled
                ? $"Installed: {(string.IsNullOrEmpty(currentVer) ? "(unknown)" : currentVer)}"
                : "Installed: (not installed yet)",
            FontSize = 12.5,
            Foreground = Brush.Parse("#D1D5DB"),
            TextWrapping = TextWrapping.Wrap,
        };
        var statusCard = new Border
        {
            Background = Brush.Parse("#1B1B22"),
            BorderBrush = Brush.Parse("#343442"),
            BorderThickness = new Thickness(1),
            CornerRadius = new CornerRadius(6),
            Padding = new Thickness(14, 10),
            Child = new StackPanel { Spacing = 4, Children = { statusTitle, statusDetail } },
        };
        Grid.SetRow(statusCard, 1);
        rootGrid.Children.Add(statusCard);

        // Row 2: Action buttons row
        var actionRow = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
        var updateNowBtn = new Button
        {
            Content = isInstalled ? "Update & Patch HDR" : "Install & Patch HDR",
            Padding = new Thickness(18, 8),
            FontWeight = FontWeight.Bold,
            Background = Brush.Parse("#E11D48"),
            Foreground = Brushes.White,
            IsEnabled = false,
        };
        var localZipBtn = new Button
        {
            Content = "Install from ZIP…",
            Padding = new Thickness(14, 8),
            IsEnabled = false,
        };
        var repatchBtn = new Button
        {
            Content = "Re-apply Patches & Rebuild",
            Padding = new Thickness(14, 8),
            IsEnabled = false,
        };
        var recheckBtn = new Button
        {
            Content = "Check Again",
            Padding = new Thickness(14, 8),
            IsEnabled = false,
        };
        actionRow.Children.Add(updateNowBtn);
        actionRow.Children.Add(localZipBtn);
        actionRow.Children.Add(repatchBtn);
        actionRow.Children.Add(recheckBtn);
        Grid.SetRow(actionRow, 2);
        rootGrid.Children.Add(actionRow);

        // Row 3: Progress bar + percentage
        var progGrid = new Grid { ColumnDefinitions = new ColumnDefinitions("*,Auto"), ColumnSpacing = 10 };
        var progBar = new ProgressBar { Minimum = 0, Maximum = 100, Value = 0, Height = 10, VerticalAlignment = VerticalAlignment.Center };
        var progPct = new TextBlock { Text = "0%", FontSize = 12, Foreground = Brush.Parse("#9CA3AF"), VerticalAlignment = VerticalAlignment.Center };
        Grid.SetColumn(progBar, 0);
        Grid.SetColumn(progPct, 1);
        progGrid.Children.Add(progBar);
        progGrid.Children.Add(progPct);
        Grid.SetRow(progGrid, 3);
        rootGrid.Children.Add(progGrid);

        // Row 4: Live log viewer
        var logBox = new TextBox
        {
            IsReadOnly = true,
            AcceptsReturn = true,
            TextWrapping = TextWrapping.Wrap,
            FontFamily = new FontFamily("monospace"),
            FontSize = 11.5,
            Background = Brush.Parse("#0B0B0F"),
            Foreground = Brush.Parse("#E5E7EB"),
            BorderBrush = Brush.Parse("#2B2B36"),
            BorderThickness = new Thickness(1),
            Text = "",
        };
        Grid.SetRow(logBox, 4);
        rootGrid.Children.Add(logBox);

        // Row 5: Footer
        var footer = new Grid { ColumnDefinitions = new ColumnDefinitions("*,Auto") };
        var closeBtn = new Button { Content = "Close", Padding = new Thickness(18, 8) };
        Grid.SetColumn(closeBtn, 1);
        footer.Children.Add(closeBtn);
        Grid.SetRow(footer, 5);
        rootGrid.Children.Add(footer);

        void AppendLog(string line)
        {
            Dispatcher.UIThread.Post(() =>
            {
                logBox.Text = string.IsNullOrEmpty(logBox.Text) ? line : logBox.Text + "\n" + line;
                logBox.CaretIndex = logBox.Text.Length;
            });
        }

        void SetProgress(int val)
        {
            Dispatcher.UIThread.Post(() =>
            {
                progBar.Value = Math.Clamp(val, 0, 100);
                progPct.Text = $"{Math.Clamp(val, 0, 100)}%";
            });
        }

        async Task RunCheck()
        {
            updateNowBtn.IsEnabled = false;
            localZipBtn.IsEnabled = false;
            repatchBtn.IsEnabled = false;
            recheckBtn.IsEnabled = false;
            statusTitle.Text = "Checking GitHub for latest HDR prerelease…";
            statusTitle.Foreground = Brushes.White;
            statusCard.BorderBrush = Brush.Parse("#343442");
            try
            {
                string raw = await Python("os_mods.py", "hdr-check");
                string? resLine = raw.Split('\n').LastOrDefault(l => l.StartsWith("RESULT "));
                if (resLine == null) throw new InvalidOperationException(raw);
                using var doc = JsonDocument.Parse(resLine[7..]);
                var r = doc.RootElement;
                if (r.TryGetProperty("installed_flag", out var ifEl)) isInstalled = ifEl.GetBoolean();
                if (r.TryGetProperty("reason", out var reasonEl) && !string.IsNullOrEmpty(reasonEl.GetString()))
                {
                    updateAvailable = false;
                    statusTitle.Text = "Could not check GitHub right now.";
                    statusTitle.Foreground = Brush.Parse("#FBBF24");
                    statusDetail.Text = reasonEl.GetString() + " You can still install from a local switch-package.zip.";
                    localZipBtn.IsEnabled = true;
                    repatchBtn.IsEnabled = isInstalled;
                    recheckBtn.IsEnabled = true;
                    return;
                }
                string inst = r.TryGetProperty("installed", out var iEl) ? (iEl.GetString() ?? currentVer) : currentVer;
                if (!string.IsNullOrEmpty(inst)) { isInstalled = true; currentVer = inst; }
                string latest = r.TryGetProperty("latest", out var lEl) ? (lEl.GetString() ?? "") : "";
                bool newer = r.TryGetProperty("newer", out var nEl) && nEl.GetBoolean();
                bool delta = r.TryGetProperty("delta", out var dEl) && dEl.GetBoolean();
                string asset = r.TryGetProperty("asset", out var aEl) ? (aEl.GetString() ?? "") : "";
                long size = r.TryGetProperty("size", out var sEl) ? sEl.GetInt64() : 0;
                updateAvailable = !isInstalled || newer;

                window.Title = isInstalled ? "Update & Patch HDR" : "Install & Patch HDR";
                headerTitle.Text = isInstalled ? "UPDATE & PATCH HDR PRERELEASE" : "INSTALL & PATCH HDR PRERELEASE";

                if (!isInstalled)
                {
                    double gb = size / (1024.0 * 1024.0 * 1024.0);
                    statusTitle.Text = $"HDR is not installed — Latest prerelease: {latest}";
                    statusTitle.Foreground = Brush.Parse("#6EE7B7");
                    statusCard.BorderBrush = Brush.Parse("#059669");
                    statusDetail.Text = $"Package: {asset} ({(gb >= 1.0 ? $"{gb:F2} GB" : $"{size / (1024.0 * 1024.0):F0} MB")} full package). Click Install below to download, patch, bake motions, and build plugins automatically.";
                    updateNowBtn.Content = $"Install {latest} & Patch";
                    updateNowBtn.IsEnabled = true;
                }
                else if (newer)
                {
                    double mb = size / (1024.0 * 1024.0);
                    statusTitle.Text = $"Update available: {inst} → {latest}";
                    statusTitle.Foreground = Brush.Parse("#6EE7B7");
                    statusCard.BorderBrush = Brush.Parse("#059669");
                    statusDetail.Text = $"Package: {asset} ({mb:F0} MB {(delta ? "delta upgrade" : "full package")}). Your HDR patches & conflict backups will be re-applied automatically.";
                    updateNowBtn.Content = $"Update to {latest} & Patch";
                    updateNowBtn.IsEnabled = true;
                }
                else
                {
                    statusTitle.Text = $"Already up to date ({inst})";
                    statusTitle.Foreground = Brush.Parse("#93C5FD");
                    statusCard.BorderBrush = Brush.Parse("#3B82F6");
                    statusDetail.Text = $"Latest prerelease on GitHub: {latest}. You can still re-apply patches & conflict sync if needed.";
                    updateNowBtn.Content = "Update & Patch HDR";
                    updateNowBtn.IsEnabled = false;
                }
                localZipBtn.IsEnabled = true;
                repatchBtn.IsEnabled = isInstalled;
                recheckBtn.IsEnabled = true;
            }
            catch (Exception ex)
            {
                statusTitle.Text = "HDR release check failed";
                statusTitle.Foreground = Brush.Parse("#FCA5A5");
                statusDetail.Text = ex.Message;
                localZipBtn.IsEnabled = true;
                repatchBtn.IsEnabled = isInstalled;
                recheckBtn.IsEnabled = true;
            }
        }

        async Task RunUpdate(bool forceRepatch, string? localPackage = null)
        {
            if (running) return;
            running = true;
            updateNowBtn.IsEnabled = false;
            localZipBtn.IsEnabled = false;
            repatchBtn.IsEnabled = false;
            recheckBtn.IsEnabled = false;
            closeBtn.IsEnabled = false;
            logBox.Text = "";
            SetProgress(0);
            statusTitle.Text = !string.IsNullOrEmpty(localPackage)
                ? "Installing & patching HDR from local ZIP…"
                : (!isInstalled
                    ? "Downloading, installing & patching HDR…"
                    : (forceRepatch && !updateAvailable ? "Re-applying HDR patches & rebuilding…" : "Updating & patching HDR…"));
            statusTitle.Foreground = Brush.Parse("#FDE68A");
            statusCard.BorderBrush = Brush.Parse("#B45309");
            try
            {
                var argList = new List<string> { "hdr-patch-update" };
                if (forceRepatch) argList.Add("--force");
                if (!string.IsNullOrEmpty(localPackage)) { argList.Add("--package"); argList.Add(localPackage); }
                string output = await Python("os_mods.py", argList.ToArray(), line =>
                {
                    if (line.StartsWith("LOG percent ") && int.TryParse(line[12..].Trim(), out int p))
                        SetProgress(p);
                    else if (line.StartsWith("LOG "))
                        AppendLog(line[4..]);
                    else if (!line.StartsWith("RESULT "))
                        AppendLog(line);
                });
                string? resLine = output.Split('\n').LastOrDefault(l => l.StartsWith("RESULT "));
                if (resLine == null) throw new InvalidOperationException("Updater exited without a result.");
                using var doc = JsonDocument.Parse(resLine[7..]);
                var r = doc.RootElement;
                if (!r.GetProperty("ok").GetBoolean())
                {
                    string err = r.TryGetProperty("error", out var eEl) ? (eEl.GetString() ?? resLine) : resLine;
                    throw new InvalidOperationException(err);
                }
                string newVer = r.TryGetProperty("new_version", out var nv) ? (nv.GetString() ?? currentVer) : currentVer;
                bool fresh = r.TryGetProperty("installed_fresh", out var fr) && fr.GetBoolean();
                int newConflicts = r.TryGetProperty("new_conflicts", out var nc) ? nc.GetInt32() : 0;
                bool rebuilt = r.TryGetProperty("rebuilt", out var rb) && rb.GetBoolean();
                isInstalled = true;
                currentVer = newVer;
                window.Title = "Update & Patch HDR";
                headerTitle.Text = "UPDATE & PATCH HDR PRERELEASE";
                SetProgress(100);
                statusTitle.Text = fresh
                    ? $"HDR {newVer} installed & patched successfully!"
                    : $"HDR {newVer} updated & patched successfully!";
                statusTitle.Foreground = Brush.Parse("#6EE7B7");
                statusCard.BorderBrush = Brush.Parse("#059669");
                statusDetail.Text = $"Patches applied • {newConflicts} new conflict(s) auto-resolved • OpenSmash {(rebuilt ? "rebuilt & linked" : "binary up to date")}.";
                updateAvailable = false;
                updateNowBtn.Content = "Update & Patch HDR";
                await RefreshMods();
                Surface.InvalidateVisual();
            }
            catch (Exception ex)
            {
                statusTitle.Text = isInstalled ? "HDR update/patch failed" : "HDR install failed";
                statusTitle.Foreground = Brush.Parse("#FCA5A5");
                statusCard.BorderBrush = Brush.Parse("#DC2626");
                statusDetail.Text = ex.Message;
                AppendLog("ERROR: " + ex.Message);
            }
            finally
            {
                running = false;
                closeBtn.IsEnabled = true;
                localZipBtn.IsEnabled = true;
                repatchBtn.IsEnabled = isInstalled;
                recheckBtn.IsEnabled = true;
                updateNowBtn.IsEnabled = updateAvailable;
            }
        }

        updateNowBtn.Click += async (_, _) => await RunUpdate(forceRepatch: false);
        localZipBtn.Click += async (_, _) =>
        {
            var picked = await window.StorageProvider.OpenFilePickerAsync(new FilePickerOpenOptions
            {
                Title = "Select HDR switch-package.zip",
                AllowMultiple = false,
                FileTypeFilter = [new FilePickerFileType("ZIP Archives") { Patterns = ["*.zip"] }],
            });
            if (picked.FirstOrDefault()?.TryGetLocalPath() is string zipPath && !string.IsNullOrEmpty(zipPath))
                await RunUpdate(forceRepatch: true, localPackage: zipPath);
        };
        repatchBtn.Click += async (_, _) => await RunUpdate(forceRepatch: true);
        recheckBtn.Click += async (_, _) => await RunCheck();
        closeBtn.Click += (_, _) => { if (!running) window.Close(); };
        window.Closing += (_, e) => { if (running) e.Cancel = true; };
        window.KeyDown += (_, e) => { if (e.Key == Key.Escape && !running) window.Close(); };
        window.Opened += async (_, _) => await RunCheck();

        await window.ShowDialog(this);
    }

    async Task<string?> AskHdrOnlineSelection(OnlineListData data)
    {
        var entries = data.Entries;
        var original = entries.Select(e => e.Selected).ToArray();
        bool originalClientCosmetics = data.ClientCosmetics;
        var rootGrid = new Grid
        {
            Margin = new Thickness(20),
            RowDefinitions = new RowDefinitions("Auto,Auto,Auto,*,Auto,Auto"),
            RowSpacing = 10,
        };
        var window = new Window
        {
            Title = "HDR Online Mode — Choose Mods & Plugins",
            Width = 880,
            Height = 650,
            MinWidth = 680,
            MinHeight = 460,
            CanResize = true,
            WindowStartupLocation = WindowStartupLocation.CenterOwner,
            Background = Brush.Parse("#141418"),
            Foreground = Brushes.White,
            Content = rootGrid,
        };

        // Row 0: Title & live counter
        var headerStack = new StackPanel { Spacing = 3 };
        var titleBlock = new TextBlock
        {
            Text = "HDR ONLINE MODE — CHOOSE MODS & PLUGINS TO KEEP",
            FontSize = 18,
            FontWeight = FontWeight.Bold,
            Foreground = Brushes.White,
        };
        var countBlock = new TextBlock
        {
            FontSize = 12.5,
            Foreground = Brush.Parse("#D1D5DB"),
            TextWrapping = TextWrapping.Wrap,
        };
        headerStack.Children.Add(titleBlock);
        headerStack.Children.Add(countBlock);
        Grid.SetRow(headerStack, 0);
        rootGrid.Children.Add(headerStack);

        // Row 1: Filter box + quick action buttons
        var toolRow = new DockPanel { LastChildFill = true };
        var clearBtn = new Button { Content = "Clear All", Padding = new Thickness(12, 6), Margin = new Thickness(8, 0, 0, 0) };
        var visBtn = new Button { Content = "Visual/Audio Only", Padding = new Thickness(12, 6), Margin = new Thickness(8, 0, 0, 0) };
        var searchBox = new TextBox
        {
            PlaceholderText = "Filter mods & plugins by name or tag (e.g. visual/audio, SKEL, PLUGIN)...",
        };
        DockPanel.SetDock(clearBtn, Dock.Right);
        DockPanel.SetDock(visBtn, Dock.Right);
        toolRow.Children.Add(clearBtn);
        toolRow.Children.Add(visBtn);
        toolRow.Children.Add(searchBox);
        Grid.SetRow(toolRow, 1);
        rootGrid.Children.Add(toolRow);

        // Row 2: Client-side cosmetics online matching toggle
        var cosmeticToggle = new CheckBox
        {
            IsChecked = data.ClientCosmetics,
            Content = "Allow client-side visual/audio skins online (hide non-gameplay visual/audio mods from online mod check)",
            FontSize = 12.5,
            Foreground = Brush.Parse("#E5E7EB"),
        };
        var cosmeticBox = new Border
        {
            Background = Brush.Parse("#181822"),
            BorderBrush = Brush.Parse("#2F3346"),
            BorderThickness = new Thickness(1),
            CornerRadius = new CornerRadius(6),
            Padding = new Thickness(10, 6),
            Child = cosmeticToggle,
        };
        Grid.SetRow(cosmeticBox, 2);
        rootGrid.Children.Add(cosmeticBox);

        // Row 3: Scrollable list of entries
        var listPanel = new StackPanel { Spacing = 2 };
        var scroll = new ScrollViewer
        {
            Content = listPanel,
            VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
            HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled,
        };
        var listBorder = new Border
        {
            Background = Brush.Parse("#0D0D11"),
            BorderBrush = Brush.Parse("#2B2B36"),
            BorderThickness = new Thickness(1),
            CornerRadius = new CornerRadius(6),
            Padding = new Thickness(6),
            Child = scroll,
        };
        Grid.SetRow(listBorder, 3);
        rootGrid.Children.Add(listBorder);

        // Row 4: Dynamic warning banner
        var warnText = new TextBlock
        {
            FontSize = 12,
            TextWrapping = TextWrapping.Wrap,
        };
        var warnBox = new Border
        {
            Background = Brush.Parse("#1C1B22"),
            BorderBrush = Brush.Parse("#343442"),
            BorderThickness = new Thickness(1),
            CornerRadius = new CornerRadius(6),
            Padding = new Thickness(12, 8),
            Child = warnText,
        };
        Grid.SetRow(warnBox, 4);
        rootGrid.Children.Add(warnBox);

        // Row 5: Footer buttons
        var footer = new Grid { ColumnDefinitions = new ColumnDefinitions("Auto,*,Auto") };
        var leftBtns = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
        var backBtn = new Button { Content = "← Back", Padding = new Thickness(16, 8) };
        var cancelBtn = new Button { Content = "Cancel", Padding = new Thickness(16, 8) };
        leftBtns.Children.Add(backBtn);
        leftBtns.Children.Add(cancelBtn);

        var playBtn = new Button
        {
            Content = "Save & Play Online",
            Padding = new Thickness(20, 8),
            FontWeight = FontWeight.Bold,
            Background = Brush.Parse("#E11D48"),
            Foreground = Brushes.White,
        };
        Grid.SetColumn(leftBtns, 0);
        Grid.SetColumn(playBtn, 2);
        footer.Children.Add(leftBtns);
        footer.Children.Add(playBtn);
        Grid.SetRow(footer, 5);
        rootGrid.Children.Add(footer);

        // Build row UI controls once; filter toggles visibility cleanly.
        var rowControls = new List<(OnlineEntry entry, Border border, CheckBox box)>(entries.Count);

        void RefreshSummary()
        {
            int ticked = entries.Count(e => e.Selected);
            int tickedMods = entries.Count(e => e.Kind == "mods" && e.Selected);
            int tickedPlugins = entries.Count(e => e.Kind == "plugins" && e.Selected);
            int clientHidden = data.ClientCosmetics
                ? entries.Count(e => e.Kind == "mods" && e.Selected && e.ClientCosmetic)
                : 0;
            int syncedExtra = tickedMods - clientHidden;
            string syncNote = data.ClientCosmetics
                ? (syncedExtra == 0
                    ? $"Online check: stock HDR ({clientHidden} visual/audio mod(s) client-side only)."
                    : $"Online check: HDR + {syncedExtra} synced mod(s) ({clientHidden} visual/audio client-side only).")
                : $"Online check (strict): HDR + all {tickedMods} ticked mod(s) must match opponent.";
            countBlock.Text = $"HDR + core HDR plugins stay on. {ticked} ticked ({tickedMods} mod(s), {tickedPlugins} plugin(s)). {syncNote}";

            var warnings = new List<string>();
            var riskyMods = entries.Where(e => e.Kind == "mods" && e.Selected && e.Tags.Any(t => GameplayTags.Contains(t))).ToList();
            if (riskyMods.Count > 0)
                warnings.Add($"WARNING: {riskyMods.Count} ticked mod(s) touch gameplay data ({string.Join(", ", riskyMods.Take(4).Select(m => m.Name))}{(riskyMods.Count > 4 ? ", ..." : "")}) — both players need the exact same files or you may desync.");

            var hdrOverrideMods = entries.Where(e => e.Kind == "mods" && e.Selected && e.Tags.Contains("REPLACES-HDR") && !e.Tags.Any(t => GameplayTags.Contains(t))).ToList();
            if (data.ClientCosmetics && hdrOverrideMods.Count > 0)
                warnings.Add($"NOTE: {hdrOverrideMods.Count} ticked mod(s) override HDR files (REPLACES-HDR: {string.Join(", ", hdrOverrideMods.Take(3).Select(m => m.Name))}{(hdrOverrideMods.Count > 3 ? ", ..." : "")}), which changes the HDR folder hash — untick them to match friends on stock HDR.");

            var skelMods = entries.Where(e => e.Kind == "mods" && e.Selected && e.Tags.Contains("SKEL") && !e.Tags.Any(t => GameplayTags.Contains(t))).ToList();
            if (skelMods.Count > 0)
                warnings.Add($"NOTE: {skelMods.Count} ticked mod(s) include custom skeletons (SKEL), which can shift hurtboxes online.");

            bool hasOneSlotPlugin = entries.Any(e => e.Kind == "plugins" && e.Name == "libone_slot_eff.nro");
            bool oneSlotTicked = entries.Any(e => e.Kind == "plugins" && e.Name == "libone_slot_eff.nro" && e.Selected);
            if (hasOneSlotPlugin && !oneSlotTicked && entries.Any(e => e.Kind == "mods" && e.Selected && e.Tags.Contains("1SLOT-FX")))
                warnings.Add("NOTE: Some ticked mods use one-slot effects (1SLOT-FX), but libone_slot_eff.nro is not ticked.");

            bool hasCskPlugin = entries.Any(e => e.Kind == "plugins" && e.Name == "libthe_csk_collection.nro");
            bool cskTicked = entries.Any(e => e.Kind == "plugins" && e.Name == "libthe_csk_collection.nro" && e.Selected);
            if (hasCskPlugin && !cskTicked && entries.Any(e => e.Kind == "mods" && e.Selected && e.Tags.Contains("NEEDS-CSK")))
                warnings.Add("NOTE: Some ticked mods use CSK flags/databases (NEEDS-CSK), but libthe_csk_collection.nro is not ticked.");

            if (warnings.Count > 0)
            {
                warnText.Text = string.Join("\n", warnings);
                warnText.Foreground = Brush.Parse("#FDE68A");
                warnBox.BorderBrush = Brush.Parse("#B45309");
            }
            else
            {
                warnText.Text = "Gameplay-affecting tags: PLUGIN, ANIM, PARAM, STAGE, ADDED-SLOTS (SKEL can move hurtboxes). Tags are guessed from filenames; verify Wi-Fi safety on the mod page.";
                warnText.Foreground = Brush.Parse("#9CA3AF");
                warnBox.BorderBrush = Brush.Parse("#343442");
            }
        }

        bool suppress = false;
        for (int i = 0; i < entries.Count; i++)
        {
            var entry = entries[i];
            var rowGrid = new Grid
            {
                ColumnDefinitions = new ColumnDefinitions("Auto,62,*,Auto"),
                ColumnSpacing = 8,
            };
            var cb = new CheckBox
            {
                IsChecked = entry.Selected,
                VerticalAlignment = VerticalAlignment.Center,
                Margin = new Thickness(4, 0, 0, 0),
            };
            var kindText = new TextBlock
            {
                Text = entry.Kind == "plugins" ? "PLUGIN" : "MOD",
                FontSize = 11,
                FontWeight = FontWeight.Bold,
                Foreground = Brush.Parse(entry.Kind == "plugins" ? "#38BDF8" : "#9CA3AF"),
                VerticalAlignment = VerticalAlignment.Center,
            };
            var nameText = new TextBlock
            {
                Text = entry.Name,
                FontSize = 13,
                FontWeight = entry.Kind == "plugins" ? FontWeight.SemiBold : FontWeight.Normal,
                Foreground = Brushes.White,
                TextTrimming = TextTrimming.CharacterEllipsis,
                VerticalAlignment = VerticalAlignment.Center,
            };
            var descText = new TextBlock
            {
                Text = entry.Desc,
                FontSize = 12,
                Foreground = Brush.Parse(entry.Risky ? "#FBBF24" : "#6EE7B7"),
                VerticalAlignment = VerticalAlignment.Center,
                Margin = new Thickness(8, 0, 6, 0),
            };
            Grid.SetColumn(cb, 0);
            Grid.SetColumn(kindText, 1);
            Grid.SetColumn(nameText, 2);
            Grid.SetColumn(descText, 3);
            rowGrid.Children.Add(cb);
            rowGrid.Children.Add(kindText);
            rowGrid.Children.Add(nameText);
            rowGrid.Children.Add(descText);

            var border = new Border
            {
                Background = Brush.Parse(i % 2 == 0 ? "#121218" : "#16161E"),
                CornerRadius = new CornerRadius(4),
                Padding = new Thickness(4, 3),
                Child = rowGrid,
            };

            cb.IsCheckedChanged += (_, _) =>
            {
                if (suppress) return;
                entry.Selected = cb.IsChecked == true;
                RefreshSummary();
            };
            border.PointerPressed += (_, e) =>
            {
                if (e.Source is CheckBox) return;
                cb.IsChecked = !(cb.IsChecked == true);
            };

            listPanel.Children.Add(border);
            rowControls.Add((entry, border, cb));
        }

        void ApplyFilter()
        {
            string q = (searchBox.Text ?? "").Trim();
            foreach (var (entry, border, _) in rowControls)
            {
                border.IsVisible = q.Length == 0
                    || entry.Name.Contains(q, StringComparison.OrdinalIgnoreCase)
                    || entry.Desc.Contains(q, StringComparison.OrdinalIgnoreCase)
                    || entry.Kind.Contains(q, StringComparison.OrdinalIgnoreCase);
            }
        }

        searchBox.TextChanged += (_, _) => ApplyFilter();

        clearBtn.Click += (_, _) =>
        {
            suppress = true;
            foreach (var (entry, _, cb) in rowControls) { entry.Selected = false; cb.IsChecked = false; }
            suppress = false;
            RefreshSummary();
        };

        cosmeticToggle.IsCheckedChanged += (_, _) =>
        {
            data.ClientCosmetics = cosmeticToggle.IsChecked == true;
            RefreshSummary();
        };

        visBtn.Click += (_, _) =>
        {
            suppress = true;
            foreach (var (entry, _, cb) in rowControls)
            {
                bool keep = data.ClientCosmetics
                    ? (entry.Kind == "mods" ? entry.ClientCosmetic : !entry.Risky)
                    : !entry.Risky;
                entry.Selected = keep;
                cb.IsChecked = keep;
            }
            suppress = false;
            RefreshSummary();
        };

        void RestoreOriginal()
        {
            for (int i = 0; i < entries.Count; i++) entries[i].Selected = original[i];
            data.ClientCosmetics = originalClientCosmetics;
        }

        backBtn.Click += (_, _) => { RestoreOriginal(); window.Close("back"); };
        cancelBtn.Click += (_, _) => { RestoreOriginal(); window.Close(null); };
        playBtn.Click += (_, _) => window.Close("play");
        window.KeyDown += (_, e) =>
        {
            if (e.Key == Key.Escape) { RestoreOriginal(); window.Close("back"); }
        };

        RefreshSummary();
        return await window.ShowDialog<string?>(this);
    }
}
