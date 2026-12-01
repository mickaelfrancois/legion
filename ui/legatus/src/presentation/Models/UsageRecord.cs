namespace IA.Legatus.Models;

// One line of usage.jsonl (append-only): a single contribution to a battle's cost,
// from the main agent or a subagent (doc §2/§3). The UI aggregates these for live detail.
public sealed class UsageRecord
{
    public string? Scope { get; set; }       // "main" | "subagent" (free string — read defensively)
    public string? AgentType { get; set; }   // agent_type, present for subagent contributions
    private List<string> _skills = [];
    private TokenUsage _tokens = new();
    public List<string> Skills { get => _skills; set => _skills = value ?? []; }     // "skills": null tolerated
    public TokenUsage Tokens { get => _tokens; set => _tokens = value ?? new(); }    // "tokens": null tolerated
}
