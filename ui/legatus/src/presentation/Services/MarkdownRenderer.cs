using System.Text.RegularExpressions;
using Markdig;
using Markdig.Extensions.GenericAttributes;
using Markdig.Syntax;
using Markdig.Syntax.Inlines;
using Microsoft.AspNetCore.Components;

namespace IA.Legatus.Services;

// Renders GitHub-flavored Markdown (tables, task lists, autolinks, …) to HTML.
// The content is UNTRUSTED: spec.md carries a GitHub issue body and pr-feedback.md PR review
// comments, both written by third parties. The result is injected as a MarkupString, so:
//  - raw HTML is disabled (DisableHtml): it is escaped, never passed through;
//  - the generic-attributes extension ({onclick=…}) is removed from the advanced set;
//  - link/image targets are restricted to http, https, mailto and relative/anchor URLs
//    (see LinkPolicy); anything else (javascript:, data:, vbscript:…) is rendered as plain text.
public sealed class MarkdownRenderer
{
    private static readonly MarkdownPipeline Pipeline = BuildPipeline();

    private static MarkdownPipeline BuildPipeline()
    {
        var builder = new MarkdownPipelineBuilder().UseAdvancedExtensions().DisableHtml();
        builder.Extensions.RemoveAll(e => e is GenericAttributesExtension);
        return builder.Build();
    }

    public MarkupString ToHtml(string markdown)
    {
        var document = Markdown.Parse(markdown ?? "", Pipeline);
        foreach (var link in document.Descendants<LinkInline>().ToList())
        {
            if (!LinkPolicy.IsSafeMarkdownUrl(link.Url))
                Neutralize(link);
        }
        // CommonMark autolinks (<javascript:alert(1)>) are a separate node type from LinkInline
        // and would otherwise bypass the policy: any scheme matching [A-Za-z][A-Za-z0-9+.-]{1,31}: is accepted.
        foreach (var auto in document.Descendants<AutolinkInline>().ToList())
        {
            if (!auto.IsEmail && !LinkPolicy.IsSafeMarkdownUrl(auto.Url))
                auto.ReplaceBy(new LiteralInline(auto.Url));
        }
        return (MarkupString)document.ToHtml(Pipeline);
    }

    // Replaces a link by its own children (label text), so no <a href>/<img src> is emitted.
    private static void Neutralize(LinkInline link)
    {
        var children = link.ToList();
        foreach (var child in children)
            child.Remove();
        Inline anchor = link;
        foreach (var child in children)
        {
            anchor.InsertAfter(child);
            anchor = child;
        }
        link.Remove();
    }
}

// URL allow-list shared by the Markdown renderer and the PR links of the shard.
public static class LinkPolicy
{
    private static readonly Regex Scheme = new(@"^([A-Za-z][A-Za-z0-9+.\-]*):", RegexOptions.Compiled);

    // Markdown links: http, https, mailto, plus relative URLs and anchors (no scheme).
    public static bool IsSafeMarkdownUrl(string? url)
    {
        if (string.IsNullOrEmpty(url))
            return true;
        // Browsers ignore control characters and spaces inside a scheme ("java\tscript:").
        var stripped = new string(url.Where(c => c > ' ' && c != (char)127).ToArray());
        var match = Scheme.Match(stripped);
        if (!match.Success)
            return true;
        var scheme = match.Groups[1].Value;
        return scheme.Equals("http", StringComparison.OrdinalIgnoreCase)
            || scheme.Equals("https", StringComparison.OrdinalIgnoreCase)
            || scheme.Equals("mailto", StringComparison.OrdinalIgnoreCase);
    }

    // Shard pr_url: an absolute http(s) URL only; null when absent or anything else.
    public static string? SafeHttpUrl(string? url)
        => Uri.TryCreate(url?.Trim(), UriKind.Absolute, out var uri)
           && (uri.Scheme == Uri.UriSchemeHttp || uri.Scheme == Uri.UriSchemeHttps)
            ? uri.AbsoluteUri
            : null;
}
