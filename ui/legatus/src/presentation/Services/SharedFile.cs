using System.Text;

namespace IA.Legatus.Services;

// Read-only file access that never gets in the writer's way. The producers replace files
// atomically (temp + os.replace); on Windows that fails while a reader holds the file open
// without FileShare.Delete, so every read goes through here with Read|Write|Delete sharing.
internal static class SharedFile
{
    public static FileStream OpenRead(string path)
        => new(path, FileMode.Open, FileAccess.Read,
               FileShare.ReadWrite | FileShare.Delete, 4096, useAsync: true);

    public static async Task<string> ReadAllTextAsync(string path, CancellationToken ct = default)
    {
        await using var stream = OpenRead(path);
        using var reader = new StreamReader(stream, Encoding.UTF8);
        return await reader.ReadToEndAsync(ct);
    }

    public static async Task<List<string>> ReadAllLinesAsync(string path, CancellationToken ct = default)
    {
        await using var stream = OpenRead(path);
        using var reader = new StreamReader(stream, Encoding.UTF8);
        var lines = new List<string>();
        while (await reader.ReadLineAsync(ct) is { } line)
            lines.Add(line);
        return lines;
    }
}
