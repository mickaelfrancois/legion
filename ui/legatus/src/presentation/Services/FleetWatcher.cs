using Microsoft.Extensions.Logging;

namespace IA.Legatus.Services;

// Watches the fleet.d/ shard directory and the tooling RETEX journal (plugin-retex.jsonl)
// and raises Changed / RetexChanged after a quiet period. The orchestrator's hook rewrites a
// battle's shard on every phase transition (doc §5), sometimes in bursts — debouncing
// collapses those into a single UI refresh. Read-only: the watcher never touches any file.
//
// A FileSystemWatcher needs an existing directory, which may not exist yet at startup (index
// never written) or may be created later. Until both watchers are armed, a retry timer
// re-checks every RetryEvery and arms what has become available; a late arrival also raises
// the matching event once, since data may already be there.
public sealed class FleetWatcher : IDisposable
{
    private static readonly TimeSpan Quiet = TimeSpan.FromMilliseconds(300);
    private static readonly TimeSpan RetryEvery = TimeSpan.FromSeconds(5);

    private readonly ILogger<FleetWatcher> _logger;
    private readonly object _gate = new();
    private readonly Timer _debounce;
    private readonly Timer _retexDebounce;
    private readonly Timer _retry;

    private FileSystemWatcher? _shards;
    private FileSystemWatcher? _journal;
    private bool _disposed;

    // Shard added/rewritten/removed (fleet.d/*.json).
    public event Action? Changed;

    // plugin-retex.jsonl appended/rewritten/removed.
    public event Action? RetexChanged;

    public FleetWatcher(ILogger<FleetWatcher> logger)
    {
        _logger = logger;
        _debounce = new Timer(_ => Raise(Changed, "fleet.d"), null, Timeout.Infinite, Timeout.Infinite);
        _retexDebounce = new Timer(_ => Raise(RetexChanged, "plugin-retex.jsonl"), null, Timeout.Infinite, Timeout.Infinite);
        _retry = new Timer(_ => TryArm(initial: false), null, Timeout.Infinite, Timeout.Infinite);
        TryArm(initial: true);
    }

    private void TryArm(bool initial)
    {
        var armedShards = false;
        var armedJournal = false;
        lock (_gate)
        {
            if (_disposed)
                return;

            if (_shards is null)
            {
                var directory = LegionPaths.FleetDirectory();
                if (Directory.Exists(directory))
                {
                    _shards = Arm(directory, "*.json", _debounce);
                    armedShards = _shards is not null;
                }
                else if (initial)
                    _logger.LogInformation("fleet.d directory absent ({Directory}); will retry until it appears.", directory);
            }

            if (_journal is null)
            {
                var journal = LegionPaths.PluginRetexJournal();
                var directory = Path.GetDirectoryName(journal);
                if (!string.IsNullOrEmpty(directory) && Directory.Exists(directory))
                {
                    _journal = Arm(directory, Path.GetFileName(journal), _retexDebounce);
                    armedJournal = _journal is not null;
                }
            }

            // Keep retrying while something is still unarmed; stop once both are live.
            _retry.Change(_shards is null || _journal is null ? RetryEvery : Timeout.InfiniteTimeSpan,
                          Timeout.InfiniteTimeSpan);
        }

        // Data may have been written before we could watch: refresh subscribers once.
        if (!initial && armedShards)
            _debounce.Change(Quiet, Timeout.InfiniteTimeSpan);
        if (!initial && armedJournal)
            _retexDebounce.Change(Quiet, Timeout.InfiniteTimeSpan);
    }

    private FileSystemWatcher? Arm(string directory, string filter, Timer debounce)
    {
        try
        {
            var watcher = new FileSystemWatcher(directory, filter)
            {
                NotifyFilter = NotifyFilters.LastWrite | NotifyFilters.Size
                             | NotifyFilters.FileName | NotifyFilters.CreationTime,
                EnableRaisingEvents = true,
            };
            // Add/rewrite/rename (new battle, phase transition) and delete (/fleet prune).
            FileSystemEventHandler onEvent = (_, _) => debounce.Change(Quiet, Timeout.InfiniteTimeSpan);
            watcher.Changed += onEvent;
            watcher.Created += onEvent;
            watcher.Deleted += onEvent;
            watcher.Renamed += (_, _) => debounce.Change(Quiet, Timeout.InfiniteTimeSpan);
            return watcher;
        }
        catch (Exception e) when (e is IOException or ArgumentException or UnauthorizedAccessException)
        {
            _logger.LogWarning(e, "Cannot watch {Directory}; will retry.", directory);
            return null;
        }
    }

    private void Raise(Action? handlers, string what)
    {
        _logger.LogInformation("{What} changed; notifying subscribers.", what);
        handlers?.Invoke();
    }

    public void Dispose()
    {
        lock (_gate)
        {
            _disposed = true;
            _shards?.Dispose();
            _journal?.Dispose();
        }
        _retry.Dispose();
        _debounce.Dispose();
        _retexDebounce.Dispose();
    }
}
