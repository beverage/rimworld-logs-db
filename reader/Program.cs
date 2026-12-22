// workshop-reader: the file list and About/About.xml of many RimWorld Workshop items, over one
// anonymous Steam login.
//
// stdin:  one item a line, "<workshop id> <manifest id>". The end of the input ends the program.
// stdout: one JSON object a line for each item, in the order they finish:
//           {"id", "hcontent", "files": [[path, size, sha1], ...], "about": base64 or null,
//            "about_state": "read" | "missing" | "not read" | "too large", "error": null}
//         or, for an item that could not be read, {"id", "hcontent", "error": "why"}.
// stderr: logins and what went wrong with them.
// exit:   0 at the end of the input, 3 when Steam refuses the login or cannot be reached.
//
// It writes no file and fetches nothing of a mod but its manifest and that one XML file. Nothing is
// asked of Steam between lines, so a caller pauses it by not writing the next one.

using System.Text.Json;
using SteamKit2;
using SteamKit2.CDN;
using SteamKit2.Internal;

const uint App = 294100; // RimWorld; its Workshop items are in the depot of the same number
const ulong MaxAbout = 1_000_000;
const int Attempts = 4;
const string About = "about/about.xml";

int workers = args.Length > 0 ? int.Parse(args[0]) : 4;
using var session = new Session(App);
await session.EnsureAsync();

var output = new object();
using var slots = new SemaphoreSlim(workers);
var running = new List<Task>();
while (await Console.In.ReadLineAsync() is { } line)
{
    var parts = line.Split(' ', StringSplitOptions.RemoveEmptyEntries);
    if (parts.Length == 0)
        continue;
    await slots.WaitAsync();
    running.RemoveAll(task => task.IsCompleted);
    running.Add(Task.Run(async () =>
    {
        try
        {
            Write(await ReadAsync(parts));
        }
        finally
        {
            slots.Release();
        }
    }));
}
await Task.WhenAll(running);
return 0;

void Write(object answer)
{
    var text = JsonSerializer.Serialize(answer);
    lock (output)
    {
        Console.Out.WriteLine(text);
        Console.Out.Flush();
    }
}

async Task<object> ReadAsync(string[] parts)
{
    string id = parts[0], hcontent = parts.Length > 1 ? parts[1] : "";
    if (!ulong.TryParse(hcontent, out var manifest))
        return new { id, hcontent, error = "not a manifest id" };
    var error = "";
    for (var attempt = 0; attempt < Attempts; attempt++)
    {
        if (attempt > 0)
            await Task.Delay(TimeSpan.FromSeconds(2 << attempt));
        // Outside the try: when Steam cannot be reached at all, the program ends here.
        await session.EnsureAsync();
        try
        {
            return await FetchAsync(id, hcontent, manifest).WaitAsync(TimeSpan.FromMinutes(3));
        }
        catch (Exception exc)
        {
            error = exc switch
            {
                NoCode refusal => refusal.Message,
                SteamKitWebRequestException web => $"HTTP {(int)web.StatusCode}",
                _ => exc.GetType().Name,
            };
            // Asked twice, and of two servers: Steam does not serve this one.
            if ((error is "HTTP 404" or "no request code") && attempt > 0)
                break;
        }
    }
    return new { id, hcontent, error };
}

async Task<object> FetchAsync(string id, string hcontent, ulong manifest)
{
    // Steam's leave to fetch this manifest, good for a few minutes. None for an item it will not serve.
    // Asked here and not through SteamContent, which returns 0 for every failure and drops the reason.
    var leave = await session.Directory.GetManifestRequestCode(new() { app_id = App, depot_id = App, manifest_id = manifest });
    var code = leave.Body.manifest_request_code;
    if (code == 0)
        throw new NoCode(leave.Result);
    var server = session.NextServer();
    var list = await session.Cdn.DownloadManifestAsync(App, manifest, code, server, session.DepotKey);
    var files = new List<object[]>();
    DepotManifest.FileData? about = null;
    var state = "missing";
    foreach (var file in list.Files ?? [])
    {
        if (file.Flags.HasFlag(EDepotFileFlag.Directory))
            continue;
        var path = file.FileName.Replace('\\', '/');
        files.Add([path, file.TotalSize, Convert.ToHexString(file.FileHash ?? []).ToLowerInvariant()]);
        if (about is not null || !path.Equals(About, StringComparison.OrdinalIgnoreCase))
            continue;
        if (!string.IsNullOrEmpty(file.LinkTarget) || file.Flags.HasFlag(EDepotFileFlag.Symlink))
            state = "not read";
        else if (file.TotalSize > MaxAbout)
            state = "too large";
        else
            about = file;
    }
    byte[]? xml = null;
    if (about is not null)
    {
        xml = new byte[about.TotalSize];
        foreach (var chunk in about.Chunks)
        {
            var piece = new byte[chunk.UncompressedLength];
            var length = await session.Cdn.DownloadDepotChunkAsync(App, chunk, server, piece, session.DepotKey);
            Array.Copy(piece, 0, xml, checked((long)chunk.Offset), length);
        }
        state = "read";
    }
    return new
    {
        id,
        hcontent,
        files,
        about = xml is null ? null : Convert.ToBase64String(xml),
        about_state = state,
        error = (string?)null,
    };
}

/// <summary>Steam gave no request code. When it denies access, the item is private, banned or gone; any
/// other reason is trouble with Steam, and says nothing about the item.</summary>
sealed class NoCode(EResult said)
    : Exception(said == EResult.AccessDenied ? "no request code" : $"no request code: {said}");

/// <summary>One anonymous login, made again only when the connection drops.</summary>
sealed class Session : IDisposable
{
    // Steam limits logins per address, so a failed one is tried again slowly and only a few times.
    static readonly int[] Waits = [0, 10, 30, 90, 180];

    readonly uint app;
    readonly SteamClient client = new();
    readonly CallbackManager callbacks;
    readonly SteamUser user;
    readonly SteamApps apps;
    readonly SemaphoreSlim gate = new(1);
    readonly CancellationTokenSource stop = new();
    TaskCompletionSource<string> answer = new(TaskCreationOptions.RunContinuationsAsynchronously);
    volatile bool ready;
    Server[] servers = [];
    int next, logins;

    public SteamContent Content { get; }
    public ContentServerDirectory Directory { get; }
    public Client Cdn { get; }
    public byte[] DepotKey { get; private set; } = [];

    public Session(uint app)
    {
        this.app = app;
        callbacks = new CallbackManager(client);
        user = client.GetHandler<SteamUser>()!;
        apps = client.GetHandler<SteamApps>()!;
        Content = client.GetHandler<SteamContent>()!;
        Directory = client.GetHandler<SteamUnifiedMessages>()!.CreateService<ContentServerDirectory>();
        Cdn = new Client(client);
        callbacks.Subscribe<SteamClient.ConnectedCallback>(_ => user.LogOnAnonymous());
        callbacks.Subscribe<SteamUser.LoggedOnCallback>(c => answer.TrySetResult(c.Result.ToString()));
        callbacks.Subscribe<SteamUser.LoggedOffCallback>(_ => ready = false);
        callbacks.Subscribe<SteamClient.DisconnectedCallback>(_ =>
        {
            ready = false;
            answer.TrySetResult("Disconnected");
        });
        _ = Task.Run(() =>
        {
            while (!stop.IsCancellationRequested)
                callbacks.RunWaitCallbacks(TimeSpan.FromMilliseconds(200));
        });
    }

    public Server NextServer() => servers[(uint)Interlocked.Increment(ref next) % servers.Length];

    /// <summary>Returns once logged in. Ends the program when Steam will not have it.</summary>
    public async Task EnsureAsync()
    {
        if (ready)
            return;
        await gate.WaitAsync();
        try
        {
            if (ready)
                return;
            var last = "";
            foreach (var wait in Waits)
            {
                await Task.Delay(TimeSpan.FromSeconds(wait));
                try
                {
                    last = await LogInAsync().WaitAsync(TimeSpan.FromMinutes(1));
                }
                catch (Exception exc)
                {
                    last = exc.GetType().Name;
                }
                // A drop while the login was finishing has already been told, so look again here.
                if (last == "" && !client.IsConnected)
                    last = "Disconnected";
                if (last == "")
                {
                    ready = true;
                    Console.Error.WriteLine($"  Steam login {++logins}");
                    return;
                }
                Console.Error.WriteLine($"  Steam login failed: {last}");
            }
            Console.Error.WriteLine($"  Steam cannot be used now, last {last}");
            Environment.Exit(3);
        }
        finally
        {
            gate.Release();
        }
    }

    /// <summary>Connects, logs in, and gets the depot key and the content servers. "" when all went well.</summary>
    async Task<string> LogInAsync()
    {
        if (client.IsConnected)
        {
            client.Disconnect();
            await Task.Delay(1000);
        }
        answer = new(TaskCreationOptions.RunContinuationsAsynchronously);
        client.Connect();
        var result = await answer.Task;
        if (result != nameof(EResult.OK))
            return result;
        var key = await apps.GetDepotDecryptionKey(app, app);
        if (key.Result != EResult.OK)
            return $"depot key {key.Result}";
        DepotKey = key.DepotKey;
        servers = [.. (await Content.GetServersForSteamPipe()).Where(s => s.Type is "SteamCache" or "CDN").Take(4)];
        return servers.Length == 0 ? "no content servers" : "";
    }

    public void Dispose()
    {
        ready = false;
        user.LogOff();
        client.Disconnect();
        stop.Cancel();
        Cdn.Dispose();
    }
}
