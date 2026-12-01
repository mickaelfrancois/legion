namespace IA.Legatus.Services;

// Resolves on-disk locations of legion artifacts. The only place that knows the index
// location and how to compose a battle directory from an index entry.
public static class LegionPaths
{
    private const string FleetEnvVar = "LEGION_FLEET";
    private static readonly char[] GlobChars = ['*', '?', '['];

    // Base location (doc §2). Mirrors plugins/legion/scripts/fleet_paths.py exactly:
    // - LEGION_FLEET unset/blank        -> %USERPROFILE%/.claude/legion
    // - value ending in ".json" (legacy fleet.json path, case-insensitive) -> its parent
    // - value containing a glob (*, ?, [) -> first glob-free ancestor, minus a trailing fleet.d
    // - otherwise                        -> the value itself is the base directory
    // Decided on the suffix, never on whether the path exists.
    public static string BaseDirectory() => ResolveBase(Environment.GetEnvironmentVariable(FleetEnvVar));

    internal static string ResolveBase(string? value)
    {
        var raw = value?.Trim();
        if (string.IsNullOrEmpty(raw))
        {
            var home = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            return Path.Combine(home, ".claude", "legion");
        }

        if (raw.IndexOfAny(GlobChars) >= 0)
        {
            var path = raw;
            while (path.IndexOfAny(GlobChars) >= 0)
            {
                var parent = Path.GetDirectoryName(path);
                if (string.IsNullOrEmpty(parent) || parent == path)
                    return string.Empty;
                path = parent;
            }
            return Path.GetFileName(path) == "fleet.d" ? Path.GetDirectoryName(path) ?? path : path;
        }

        if (raw.EndsWith(".json", StringComparison.OrdinalIgnoreCase))
            return Path.GetDirectoryName(raw) ?? raw;

        return raw;
    }

    // The sharded index directory <base>/fleet.d/ — one <sha1>.json per battle (doc §2).
    public static string FleetDirectory() => Path.Combine(BaseDirectory(), "fleet.d");

    // Central tooling RETEX journal <base>/plugin-retex.jsonl: append-only, one suggestion
    // per line, aggregated across every battle and repo. Written by scripts/plugin_retex.py.
    public static string PluginRetexJournal() => Path.Combine(BaseDirectory(), "plugin-retex.jsonl");

    // <repo_path>/.legion/battles/<id>/ — normalizing host-native separators first (doc §5).
    public static string BattleDirectory(string repoPath, string id)
        => Path.Combine(NormalizeSeparators(repoPath), ".legion", "battles", id);

    // repo_path is stored with the producing host's separators (Windows backslashes);
    // rewrite to the current platform before composing a path (doc §5).
    public static string NormalizeSeparators(string path)
        => path.Replace('\\', Path.DirectorySeparatorChar)
               .Replace('/', Path.DirectorySeparatorChar);
}
