"""Research Swarm — 14-agent AI research orchestrator.

Usage:
    python3 orchestrator.py "topic"
    python3 orchestrator.py "topic" --dry-run
    python3 orchestrator.py "topic" --codebase ~/path/to/code
    python3 orchestrator.py "topic" --phases scout,research
    python3 orchestrator.py "topic" --no-gate
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import uuid
from datetime import datetime
from pathlib import Path

from agents import ResearchAgent, build_agents, get_agents_by_phase, CAPABILITY_REGISTRY
from consensus import evaluate_critic, evaluate_judge, format_gate_report
from context import prioritized_context
from dedup import deduplicate_techniques
from memory import ResearchMemory
from metrics import (MetricsCollector, load_all_metrics, format_metrics_report,
                     compare_to_baseline, format_experiment_report)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CONFIG_PATH = Path(__file__).parent / "config.toml"
PROGRAM_PATH = Path(__file__).parent / "program.md"
LOG_PATH = Path(__file__).parent / "research-log.tsv"
OUTPUT_DIR = Path(__file__).parent / "output"
# Token budgeting: reserve 40% of context window for reasoning + output.
# Budget expressed in chars (~4 chars/token). Applied in _build_prompt().
MODEL_CONTEXT_BUDGET = {
    "haiku": 30_000,   # ~7.5K tokens — keeps scouts fast
    "sonnet": 50_000,  # ~12.5K tokens — balanced for researchers/applied
    "opus": 80_000,    # ~20K tokens — generous for synthesis/judge
}
DEFAULT_CONTEXT_BUDGET = 50_000

# MCP config for scout web search — spawns search_server.py as stdio child process.
SEARCH_MCP_CONFIG = json.dumps({
    "mcpServers": {
        "research-search": {
            "type": "stdio",
            "command": "python3",
            "args": [os.path.join(os.path.dirname(__file__), "search_server.py")],
        }
    }
})

# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


def load_config() -> dict:
    """Load config from config.toml."""
    if not CONFIG_PATH.exists():
        return {}
    with open(CONFIG_PATH, "rb") as f:
        return tomllib.load(f)


def load_program() -> str:
    """Load the research program markdown."""
    if not PROGRAM_PATH.exists():
        return ""
    return PROGRAM_PATH.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Codebase pre-reading (avoids applied agent filesystem exploration timeouts)
# ---------------------------------------------------------------------------


def _summarize_codebase(codebase_path: str) -> str:
    """Pre-read codebase structure for applied agents.

    Returns a summary of files and their first-line docstrings so applied
    agents can reason about the codebase without exploring the filesystem.
    """
    p = Path(codebase_path).expanduser().resolve()
    if not p.is_dir():
        return ""

    lines = [f"Directory: {p}", ""]
    py_files = sorted(p.glob("*.py"))
    other_files = sorted(
        f for f in p.iterdir()
        if f.is_file() and f.suffix != ".py" and not f.name.startswith(".")
    )

    for f in py_files:
        try:
            content = f.read_text(encoding="utf-8", errors="replace")
            # Extract module docstring or first comment
            first_lines = content.split("\n")[:5]
            docstring = ""
            for line in first_lines:
                line = line.strip()
                if line.startswith('"""') or line.startswith("'''"):
                    docstring = line.strip("\"'")[:100]
                    break
                elif line.startswith("#"):
                    docstring = line.lstrip("# ")[:100]
                    break

            line_count = content.count("\n") + 1
            lines.append(f"- {f.name} ({line_count} lines): {docstring}")
        except Exception:
            lines.append(f"- {f.name}: (unreadable)")

    if other_files:
        lines.append("")
        for f in other_files[:10]:
            lines.append(f"- {f.name}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Agent invocation
# ---------------------------------------------------------------------------


def invoke_agent(agent: ResearchAgent, context: str, task: str,
                  max_retries: int = 1) -> dict:
    """Invoke a single agent via claude CLI subprocess.

    Retries once on parse failure (PARSE research: 92% error reduction
    within first retry). Each invocation gets a trace_id for failure attribution.
    """
    label = f"{agent.role}({agent.id})"
    trace_id = str(uuid.uuid4())
    _envelope_cost = {}  # cost data extracted from CLI envelope

    def _tag(output: dict) -> dict:
        """Inject trace metadata and cost data into every output."""
        output["_trace_id"] = trace_id
        output["_wall_clock_s"] = round(time.monotonic() - _invoke_start, 1)
        output.update(_envelope_cost)
        return output

    _invoke_start = time.monotonic()

    for attempt in range(1 + max_retries):
        prompt = _build_prompt(agent, context, task)

        cmd = [
            "claude", "-p", prompt,
            "--system-prompt", agent.system_prompt,
            "--output-format", "json",
            "--model", agent.model,
            "--dangerously-skip-permissions",
        ]
        # Scouts get web search tools via MCP server.
        # 10 turns: search (2-3) + fetch (1-2) + synthesize (1) with margin.
        if agent.phase == "scout":
            cmd.extend(["--mcp-config", SEARCH_MCP_CONFIG])
            cmd.extend(["--max-turns", "10"])
        # Applied agents get max-turns=1 to prevent filesystem exploration
        # (which causes timeouts). Other agents need unrestricted turns.
        if agent.phase == "applied":
            cmd.extend(["--max-turns", "1"])

        start = time.monotonic()

        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=agent.timeout,
            )
            elapsed = time.monotonic() - start

            # Extract cost data from CLI envelope before parsing
            try:
                _env = json.loads(result.stdout)
                if isinstance(_env, dict):
                    _envelope_cost["_cost_usd"] = _env.get("total_cost_usd", 0)
                    _usage = _env.get("usage", {})
                    _envelope_cost["_input_tokens"] = _usage.get("input_tokens", 0)
                    _envelope_cost["_output_tokens"] = _usage.get("output_tokens", 0)
            except (json.JSONDecodeError, TypeError):
                pass

            if result.returncode != 0:
                stderr = (result.stderr or "")[:300]
                stdout_preview = (result.stdout or "")[:300]
                print(f"  {label} ERROR: exit {result.returncode}")
                if stderr:
                    print(f"    stderr: {stderr}")
                if stdout_preview:
                    print(f"    stdout: {stdout_preview}")
                return _tag(_error_output(agent, f"Exit code {result.returncode}"))

            output = _parse_output(agent, result.stdout)

            # Check if output is usable (not raw text, not error)
            if output.get("_raw") and attempt < max_retries:
                print(f"  {label} malformed output, retrying [{elapsed:.1f}s]")
                # Strengthen the task prompt for retry
                task = (
                    f"{task}\n\n"
                    f"IMPORTANT: Your previous response was not valid JSON. "
                    f"Respond with ONLY a JSON object, no other text."
                )
                continue

            if not output.get("_error"):
                print(f"  {label} done [{elapsed:.1f}s]"
                      + (f" (retry {attempt})" if attempt > 0 else ""))
            return _tag(output)

        except subprocess.TimeoutExpired as e:
            elapsed = time.monotonic() - start
            # Try to recover partial output from the timed-out process
            partial_stdout = ""
            if e.stdout:
                partial_stdout = e.stdout if isinstance(e.stdout, str) else e.stdout.decode("utf-8", errors="replace")
            if partial_stdout.strip():
                output = _parse_output(agent, partial_stdout)
                if not output.get("_raw") and not output.get("_error"):
                    output["_partial"] = True
                    print(f"  {label} TIMEOUT [{elapsed:.1f}s] (recovered partial output)")
                    return _tag(output)
            print(f"  {label} TIMEOUT [{elapsed:.1f}s]")
            return _tag(_error_output(agent, f"Timed out after {agent.timeout}s"))
        except Exception as e:
            print(f"  {label} EXCEPTION: {e}")
            return _tag(_error_output(agent, str(e)))

    return _tag(_error_output(agent, "All retries exhausted"))


def _get_context_budget(agent: ResearchAgent) -> int:
    """Get the context budget for an agent, checking role overrides first."""
    config = load_config()
    role_budgets = config.get("context", {}).get("role_budgets", {})

    # Check role-specific override first (by agent role name)
    role_budget = role_budgets.get(agent.role)
    if role_budget:
        return int(role_budget)

    # Fall back to model-tier budget
    return MODEL_CONTEXT_BUDGET.get(agent.model, DEFAULT_CONTEXT_BUDGET)


def _build_prompt(agent: ResearchAgent, context: str, task: str) -> str:
    """Build the user prompt for an agent.

    Token budget: role-specific budget if configured, else model-tier budget.
    Uses priority-aware compression when context exceeds budget:
    high-confidence, well-evidenced sections are preserved in full
    while low-priority sections are compressed or dropped.
    """
    sections = [f"## Task\n{task}"]

    if context:
        budget = _get_context_budget(agent)
        if len(context) > budget:
            context = prioritized_context(context, budget)
        sections.append(f"## Context\n{context}")

    sections.append(
        "## Output\nRespond with a JSON object. Be concise and specific."
    )
    return "\n\n".join(sections)


def _parse_output(agent: ResearchAgent, stdout: str) -> dict:
    """Parse agent stdout into a dict."""
    stdout = stdout.strip()
    if not stdout:
        return _error_output(agent, "Empty output")

    # --output-format json wraps response in a CLI envelope.
    # Unwrap the "result" field first.
    try:
        envelope = json.loads(stdout)
        if isinstance(envelope, dict) and "result" in envelope:
            stdout = envelope["result"]
            if isinstance(stdout, dict):
                stdout["_agent_id"] = agent.id
                stdout["_role"] = agent.role
                stdout["_phase"] = agent.phase
                return stdout
            # result might be None (model exhausted turns with no text)
            if stdout is None:
                return _error_output(agent, "No result (model may have exhausted turns on tool calls)")
            # result is a string — continue parsing below
            stdout = str(stdout).strip()
        elif isinstance(envelope, dict) and "type" in envelope and "num_turns" in envelope:
            # CLI envelope without result — model exhausted turns on tool calls
            return {
                "_agent_id": agent.id,
                "_role": agent.role,
                "_phase": agent.phase,
                "findings": f"Agent exhausted {envelope.get('num_turns', '?')} turns (stop_reason: {envelope.get('stop_reason', '?')})",
                "_raw": True,
            }
    except (json.JSONDecodeError, TypeError):
        pass

    if not stdout:
        return _error_output(agent, "Empty result after envelope unwrap")

    # Try direct JSON parse
    try:
        data = json.loads(stdout)
        if isinstance(data, dict):
            data["_agent_id"] = agent.id
            data["_role"] = agent.role
            data["_phase"] = agent.phase
            return data
    except json.JSONDecodeError:
        pass

    # Try extracting JSON from markdown code blocks
    json_match = re.search(r"```(?:json)?\s*\n(.*?)\n```", stdout, re.DOTALL)
    if json_match:
        try:
            data = json.loads(json_match.group(1))
            if isinstance(data, dict):
                data["_agent_id"] = agent.id
                data["_role"] = agent.role
                data["_phase"] = agent.phase
                return data
        except json.JSONDecodeError:
            pass

    # Try finding any JSON object
    brace_match = re.search(r"\{.*\}", stdout, re.DOTALL)
    if brace_match:
        try:
            data = json.loads(brace_match.group(0))
            if isinstance(data, dict):
                data["_agent_id"] = agent.id
                data["_role"] = agent.role
                data["_phase"] = agent.phase
                return data
        except json.JSONDecodeError:
            pass

    # Last resort: wrap raw text
    return {
        "_agent_id": agent.id,
        "_role": agent.role,
        "_phase": agent.phase,
        "findings": stdout[:2000],
        "_raw": True,
    }


def _error_output(agent: ResearchAgent, msg: str) -> dict:
    """Standardized error output."""
    return {
        "_agent_id": agent.id,
        "_role": agent.role,
        "_phase": agent.phase,
        "_error": True,
        "_error_msg": msg,
    }


# ---------------------------------------------------------------------------
# Parallel execution
# ---------------------------------------------------------------------------


async def blast_agents(agents: list[ResearchAgent], context: str,
                       task: str) -> list[dict]:
    """Invoke all agents in parallel."""
    coros = [
        asyncio.to_thread(invoke_agent, agent, context, task)
        for agent in agents
    ]
    return list(await asyncio.gather(*coros))


def validate_phase_output(phase_name: str, outputs: list[dict],
                          required_keys: list[str]) -> tuple[int, int]:
    """Validate phase outputs and log warnings.

    Returns (ok_count, total_count). Logs warnings if >50% failed.
    Checks for required keys and flags raw/error outputs.
    """
    total = len(outputs)
    ok = 0
    for o in outputs:
        if o.get("_error") or o.get("_raw"):
            continue
        # Check at least one required key has non-empty content
        has_content = any(
            o.get(k) and (
                (isinstance(o[k], str) and len(o[k]) > 10) or
                (isinstance(o[k], list) and len(o[k]) > 0) or
                (isinstance(o[k], (int, float)) and o[k] > 0)
            )
            for k in required_keys
        )
        if has_content:
            ok += 1

    if total > 0 and ok / total < 0.5:
        print(f"  WARNING: {phase_name} quality low — "
              f"only {ok}/{total} agents produced usable output")

    return ok, total


# ---------------------------------------------------------------------------
# Context builders
# ---------------------------------------------------------------------------


def build_scout_context(scout_outputs: list[dict]) -> str:
    """Build context string from scout findings.

    Agents don't always follow the output schema exactly, so we
    extract whatever we can from the returned keys.
    """
    sections = []
    for o in scout_outputs:
        if o.get("_error"):
            continue
        agent_id = o.get("_agent_id", "scout")

        sections.append(f"### {agent_id}")

        # Extract summary from any plausible key
        summary = o.get("summary", "")
        if not summary:
            for k in ("research_topic", "overview", "description"):
                if k in o and isinstance(o[k], str):
                    summary = o[k]
                    break

        if summary:
            sections.append(str(summary)[:500])

        # Extract list of sources/findings from any plausible key
        sources = o.get("sources", [])
        if not isinstance(sources, list):
            sources = []
        if not sources:
            for k in ("papers", "scout_findings", "benchmarks_and_evaluations",
                       "implementations", "findings", "results",
                       "key_research_directions"):
                val = o.get(k)
                if isinstance(val, list) and val:
                    sources = val
                    break
                elif isinstance(val, dict):
                    sources = [val]
                    break

        for s in sources[:5]:
            if isinstance(s, dict):
                title = s.get("title", s.get("name", ""))
                s_summary = s.get("summary", s.get("description", ""))[:100]
                sections.append(f"- **{title}**: {s_summary}")
            elif isinstance(s, str):
                sections.append(f"- {s[:150]}")
        sections.append("")

    return "\n".join(sections)


def build_research_context(researcher_outputs: list[dict]) -> str:
    """Build context string from researcher findings."""
    sections = []
    for o in researcher_outputs:
        if o.get("_error"):
            continue
        agent_id = o.get("_agent_id", "researcher")

        # Extract findings from any plausible key
        findings = ""
        for k in ("findings", "analysis", "research_findings", "summary", "overview"):
            val = o.get(k)
            if isinstance(val, str) and val:
                findings = val[:600]
                break

        # If findings is still empty, grab the longest string value
        if not findings:
            for k, v in o.items():
                if not k.startswith("_") and isinstance(v, str) and len(v) > len(findings):
                    findings = v[:600]

        key_points = o.get("key_points", [])
        if not isinstance(key_points, list):
            key_points = []

        techniques = o.get("techniques", [])
        if not isinstance(techniques, list):
            techniques = []

        confidence = o.get("confidence", 0.5)
        if not isinstance(confidence, (int, float)):
            confidence = 0.5
        conf_label = "HIGH" if confidence >= 0.8 else "MED" if confidence >= 0.5 else "LOW"
        sections.append(f"### {agent_id} [Confidence: {confidence:.2f} {conf_label}]")
        if findings:
            sections.append(findings)
        if key_points:
            sections.append("Key points: " + "; ".join(str(k) for k in key_points[:5]))
        if techniques:
            for t in techniques[:3]:
                name = t.get("name", "") if isinstance(t, dict) else str(t)
                desc = t.get("description", "")[:80] if isinstance(t, dict) else ""
                sections.append(f"- Technique: **{name}** — {desc}")
        sections.append("")

    return "\n".join(sections)


def build_applied_context(applied_outputs: list[dict]) -> str:
    """Build context string from applied agent findings."""
    sections = []
    for o in applied_outputs:
        if o.get("_error"):
            continue
        agent_id = o.get("_agent_id", "applied")

        # Extract analysis from any plausible key
        analysis = ""
        for k in ("analysis", "findings", "summary", "overview", "audit"):
            val = o.get(k)
            if isinstance(val, str) and val:
                analysis = val[:500]
                break

        if not analysis:
            for k, v in o.items():
                if not k.startswith("_") and isinstance(v, str) and len(v) > len(analysis):
                    analysis = v[:500]

        recs = o.get("recommendations", [])
        if not isinstance(recs, list):
            recs = []
        # Also try alternate keys
        if not recs:
            for k in ("experiments", "suggestions", "actions", "gaps"):
                val = o.get(k)
                if isinstance(val, list) and val:
                    recs = val
                    break

        sections.append(f"### {agent_id}")
        if analysis:
            sections.append(analysis)
        for r in recs[:5]:
            if isinstance(r, dict):
                action = r.get("action", r.get("description", r.get("name", "")))[:80]
                priority = r.get("priority", "?")
                sections.append(f"- [{priority}] {action}")
            elif isinstance(r, str):
                sections.append(f"- {r[:100]}")
        sections.append("")

    return "\n".join(sections)


# ---------------------------------------------------------------------------
# Narrative casting — frame handoffs as story continuation, not data dumps.
# Research finding: LLMs comprehend narrative context better than structured
# state dumps, improving downstream accuracy by 3%+ (EXP-2 threshold).
# ---------------------------------------------------------------------------


def narrative_cast_scouts(scout_outputs: list[dict], topic: str) -> str:
    """Cast scout findings as narrative for researchers."""
    valid = [o for o in scout_outputs if not o.get("_error")]
    if not valid:
        return (f"The scout team found no results for '{topic}'. "
                f"Analyze based on your domain knowledge.")

    all_sources = []
    summaries = []

    for o in valid:
        agent_id = o.get("_agent_id", "scout")
        summary = o.get("summary", "")
        if summary:
            summaries.append(summary)

        sources = o.get("sources", [])
        if not isinstance(sources, list):
            sources = []
        if not sources:
            for k in ("papers", "scout_findings", "benchmarks_and_evaluations",
                       "implementations", "findings", "results",
                       "key_research_directions"):
                val = o.get(k)
                if isinstance(val, list) and val:
                    sources = val
                    break
                elif isinstance(val, dict):
                    sources = [val]
                    break

        for s in sources:
            if isinstance(s, dict):
                all_sources.append({
                    "title": s.get("title", s.get("name", "untitled")),
                    "summary": s.get("summary", s.get("description", ""))[:150],
                    "relevance": s.get("relevance", 0.5),
                    "scout": agent_id,
                })

    all_sources.sort(key=lambda x: x.get("relevance", 0), reverse=True)

    lines = [
        f"The scout team investigated \"{topic}\" across {len(valid)} scouts "
        f"and identified {len(all_sources)} relevant sources.",
        "",
    ]

    if summaries:
        lines.append("Scout assessments:")
        for s in summaries:
            lines.append(f"- {str(s)[:300]}")
        lines.append("")

    if all_sources:
        lines.append("Most relevant sources (ranked by relevance):")
        for s in all_sources[:10]:
            rel = s.get("relevance", "?")
            lines.append(
                f"- **{s['title']}** (relevance: {rel}, via {s['scout']}): "
                f"{s['summary']}"
            )
        lines.append("")

    lines.append(
        "Analyze these findings through your specific domain lens. "
        "Extract named techniques with concrete descriptions and trade-offs."
    )
    return "\n".join(lines)


def narrative_cast_research(research_outputs: list[dict], topic: str) -> str:
    """Cast research findings as narrative for applied agents."""
    valid = [o for o in research_outputs if not o.get("_error")]
    if not valid:
        return f"No researcher findings available for '{topic}'."

    lines = [
        f"{len(valid)} domain researchers analyzed \"{topic}\" and produced "
        f"these findings:",
        "",
    ]

    all_techniques = []

    for o in valid:
        agent_id = o.get("_agent_id", "researcher")
        domain = agent_id.replace("-researcher", "").replace("-", " ").title()

        findings = ""
        for k in ("findings", "analysis", "research_findings", "summary"):
            val = o.get(k)
            if isinstance(val, str) and val:
                findings = val[:400]
                break
        if not findings:
            for k, v in o.items():
                if (not k.startswith("_") and isinstance(v, str)
                        and len(v) > len(findings)):
                    findings = v[:400]

        key_points = o.get("key_points", [])
        if not isinstance(key_points, list):
            key_points = []

        techniques = o.get("techniques", [])
        if not isinstance(techniques, list):
            techniques = []

        # Propagate confidence so applied agents can prioritize
        confidence = o.get("confidence", 0.5)
        if not isinstance(confidence, (int, float)):
            confidence = 0.5
        conf_label = "HIGH" if confidence >= 0.8 else "MED" if confidence >= 0.5 else "LOW"
        lines.append(f"**{domain} perspective** ({agent_id}, confidence={confidence:.2f} [{conf_label}]):")
        if findings:
            lines.append(findings)
        if key_points:
            lines.append(
                "Key takeaways: "
                + "; ".join(str(k)[:80] for k in key_points[:3])
            )
        lines.append("")

        for t in techniques:
            if isinstance(t, dict):
                all_techniques.append({
                    "name": t.get("name", ""),
                    "description": t.get("description", "")[:100],
                    "from": agent_id,
                    "evidence_type": t.get("evidence_type", "unverified"),
                    "source_url": t.get("source_url", ""),
                })
            elif isinstance(t, str):
                all_techniques.append({
                    "name": t, "description": "", "from": agent_id,
                    "evidence_type": "unverified", "source_url": "",
                })

    # Semantic deduplication: cluster techniques by meaning, not just prefix.
    # Combines Jaccard similarity + bigram overlap + synonym canonicalization.
    # Replaces naive 3-word prefix matching which left 76% overlap.
    raw_count = len(all_techniques)
    if all_techniques:
        config = load_config()
        dedup_thresh = config.get("quality", {}).get("dedup_threshold", 0.50)
        all_techniques = deduplicate_techniques(all_techniques, threshold=dedup_thresh)

        # Compute grounding stats for the critic
        grounded = sum(
            1 for t in all_techniques
            if t.get("evidence_type") in ("peer_reviewed", "preprint", "repo")
        )
        ungrounded = len(all_techniques) - grounded
        grounding_pct = (grounded / len(all_techniques) * 100) if all_techniques else 0

        lines.append(
            f"Techniques discovered across all researchers "
            f"({len(all_techniques)} unique from {raw_count} raw, "
            f"{grounded} grounded / {ungrounded} ungrounded = {grounding_pct:.0f}% grounded):"
        )
        for t in all_techniques:
            desc = f" — {t['description']}" if t.get("description") else ""
            merged = ""
            if t.get("_merged_count", 1) > 1:
                merged = f" [merged {t['_merged_count']} duplicates]"
            ev = t.get("evidence_type", "unverified")
            ev_tag = f" [{ev}]" if ev != "unverified" else " [UNVERIFIED]"
            lines.append(f"- **{t['name']}**{desc} (via {t['from']}){ev_tag}{merged}")
        lines.append("")

    # Inject capability registry so applied agents know who covers what
    lines.append("Researcher capability registry:")
    for agent_id, caps in CAPABILITY_REGISTRY.items():
        covers = ", ".join(caps["covers"])
        lines.append(f"- {agent_id}: {covers}")
    lines.append("")

    lines.append(
        "Map these findings to the codebase. Produce concrete, actionable "
        "recommendations ordered by impact/effort ratio. Attribute findings "
        "to the correct researcher using the registry above."
    )
    return "\n".join(lines)


def build_conflicts_section(all_outputs: dict) -> str:
    """Build explicit conflicts section for synthesizer.

    Research finding: synthesizer should receive an explicit "conflicts"
    section listing disagreements between upstream agents.
    """
    conflicts = []

    # Check for researcher confidence divergence
    researchers = all_outputs.get("research", [])
    valid_researchers = [o for o in researchers if not o.get("_error")]

    confidences = {}
    for o in valid_researchers:
        agent_id = o.get("_agent_id", "?")
        conf = o.get("confidence", 0)
        if isinstance(conf, (int, float)) and conf > 0:
            confidences[agent_id] = conf

    if confidences:
        high_conf = {k: v for k, v in confidences.items() if v >= 0.7}
        low_conf = {k: v for k, v in confidences.items() if v < 0.5}
        if high_conf and low_conf:
            conflicts.append(
                f"Confidence divergence: {list(high_conf.keys())} report high "
                f"confidence while {list(low_conf.keys())} are uncertain — "
                f"investigate why."
            )

    # Check for critic high-severity flags
    quality = all_outputs.get("quality", [])
    for o in quality:
        if o.get("_agent_id") == "critic" and not o.get("_error"):
            issues = o.get("issues", [])
            high_issues = [i for i in issues if isinstance(i, dict)
                          and i.get("severity") == "high"]
            if high_issues:
                for issue in high_issues[:3]:
                    claim = issue.get("claim", "")[:80]
                    problem = issue.get("problem", "")[:80]
                    conflicts.append(f"Critic flags: \"{claim}\" — {problem}")

    if not conflicts:
        return ""

    lines = ["## Conflicts and Disagreements", ""]
    for c in conflicts:
        lines.append(f"- {c}")
    lines.append("")
    lines.append(
        "Address each conflict explicitly in the brief. Do not merge "
        "conflicting findings without noting the disagreement."
    )
    return "\n".join(lines)


def build_full_context(all_outputs: dict, topic: str = "") -> str:
    """Build full narrative context from all phases for quality gate and synthesis.

    Uses narrative format for each section and appends an explicit
    conflicts section so the synthesizer addresses disagreements.
    """
    sections = []

    if "scout" in all_outputs:
        sections.append("## Scout Findings")
        if topic:
            sections.append(narrative_cast_scouts(all_outputs["scout"], topic))
        else:
            sections.append(build_scout_context(all_outputs["scout"]))

    if "research" in all_outputs:
        sections.append("## Research Findings")
        if topic:
            sections.append(narrative_cast_research(all_outputs["research"], topic))
        else:
            sections.append(build_research_context(all_outputs["research"]))

    if "applied" in all_outputs:
        sections.append("## Applied Analysis")
        sections.append(build_applied_context(all_outputs["applied"]))

    if "quality" in all_outputs:
        for o in all_outputs["quality"]:
            if o.get("_agent_id") == "critic" and not o.get("_error"):
                sections.append("## Critic Assessment")
                verdict = o.get("verdict", "?")
                issues = o.get("issues", [])
                sections.append(f"Verdict: {verdict}")
                for issue in issues[:5]:
                    if isinstance(issue, dict):
                        sections.append(
                            f"- [{issue.get('severity', '?')}] "
                            f"{issue.get('claim', '')[:60]}: "
                            f"{issue.get('problem', '')[:80]}"
                        )
                sections.append("")

    # Grounding summary: count evidence types across all researcher techniques
    if "research" in all_outputs:
        grounded_count = 0
        total_count = 0
        for o in all_outputs["research"]:
            if o.get("_error"):
                continue
            for t in o.get("techniques", []):
                if isinstance(t, dict):
                    total_count += 1
                    if t.get("evidence_type") in ("peer_reviewed", "preprint", "repo"):
                        grounded_count += 1
        if total_count > 0:
            pct = grounded_count / total_count * 100
            sections.append(
                f"## Grounding Summary\n"
                f"{grounded_count}/{total_count} techniques have cited evidence "
                f"({pct:.0f}% grounded). "
                f"{'WARNING: <50% grounded — factuality ceiling is 5.' if pct < 50 else ''}"
            )

    # Explicit conflicts section (research finding: helps synthesizer
    # address disagreements instead of silently merging conflicting data)
    conflicts = build_conflicts_section(all_outputs)
    if conflicts:
        sections.append(conflicts)

    return "\n".join(sections)


# ---------------------------------------------------------------------------
# Output formatting
# ---------------------------------------------------------------------------


def format_research_brief(topic: str, synth_output: dict,
                          gate_report: str) -> str:
    """Format the final research brief markdown."""
    lines = [
        f"# Research Brief: {topic}",
        "",
        f"*Generated by Research Swarm on {datetime.now().strftime('%Y-%m-%d %H:%M')}*",
        "",
    ]

    brief = synth_output.get("brief", "")
    if brief:
        lines.append(brief)
    else:
        lines.append("*Synthesizer produced no brief.*")

    experiments = synth_output.get("experiments_to_try", [])
    if experiments:
        lines.extend(["", "## Experiments to Try", ""])
        for i, exp in enumerate(experiments, 1):
            lines.append(f"{i}. {exp}")

    techniques = synth_output.get("techniques_found", [])
    if techniques:
        lines.extend(["", "## Techniques Discovered", ""])
        for t in techniques:
            lines.append(f"- {t}")

    lines.extend(["", "---", "", gate_report])

    return "\n".join(lines)


def save_output(topic: str, content: str) -> Path:
    """Save research brief to output directory."""
    OUTPUT_DIR.mkdir(exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "_", topic.lower().strip())[:50].strip("_")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filepath = OUTPUT_DIR / f"{slug}_{timestamp}.md"
    filepath.write_text(content, encoding="utf-8")
    return filepath


def log_to_tsv(topic: str, agent_count: int, phases: str,
               actionability: float, status: str, output_file: str,
               key_finding: str, experiment_tag: str = ""):
    """Append entry to research-log.tsv."""
    date = datetime.now().strftime("%Y-%m-%d")
    finding_clean = key_finding.replace("\t", " ").replace("\n", " ")[:200]
    line = (
        f"{date}\t{topic}\t{agent_count}\t{phases}\t"
        f"{actionability}\t{status}\t{output_file}\t{finding_clean}\t"
        f"{experiment_tag}\n"
    )
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line)


# ---------------------------------------------------------------------------
# Dry run
# ---------------------------------------------------------------------------


def dry_run(topic: str, agents: list[ResearchAgent]):
    """Show agent plan without executing."""
    print(f"\n{'=' * 60}")
    print(f"RESEARCH SWARM — DRY RUN")
    print(f"Topic: {topic}")
    print(f"{'=' * 60}\n")

    phases = ["scout", "research", "applied", "quality", "synthesis"]
    phase_names = {
        "scout": "SCOUT", "research": "RESEARCH", "applied": "APPLIED",
        "quality": "QUALITY GATE", "synthesis": "SYNTHESIS",
    }

    for phase in phases:
        phase_agents = get_agents_by_phase(agents, phase)
        if not phase_agents:
            continue
        exec_mode = "sequential" if phase == "quality" else "parallel"
        print(f"Phase: {phase_names[phase]} ({len(phase_agents)} agents, {exec_mode})")
        for a in phase_agents:
            print(f"  {a.id:22s} | model={a.model:8s} | timeout={a.timeout}s")
        print()

    print(f"Total: {len(agents)} agents")
    print(f"No agents will be invoked. Run without --dry-run to execute.\n")


# ---------------------------------------------------------------------------
# Main swarm execution
# ---------------------------------------------------------------------------


async def run_swarm(
    topic: str,
    agents: list[ResearchAgent],
    codebase: str = "",
    phases_filter: set | None = None,
    skip_gate: bool = False,
    verbose: bool = False,
    experiment_tag: str = "",
    baseline_run_ids: list | None = None,
) -> Path | None:
    """Run the full 5-phase research swarm."""

    print(f"\n{'=' * 60}")
    print(f"RESEARCH SWARM — {topic}")
    print(f"{'=' * 60}\n")

    all_phases = ["scout", "research", "applied", "quality", "synthesis"]
    active_phases = phases_filter or set(all_phases)

    # Load research program and memory
    program = load_program()
    config = load_config()
    mem_config = config.get("memory", {})
    mem = ResearchMemory()
    mem.decay_lambda = mem_config.get("decay_lambda", 0.01)
    mem.promotion_threshold = mem_config.get("promotion_threshold", 5)
    max_age_days = mem_config.get("max_technique_age_days", 90)
    mem.max_technique_age = max_age_days * 86400
    mem.initialize()
    memory_context = mem.build_memory_context(topic)

    stats = mem.stats
    meta = stats.get('meta_insights', 0)
    invalidated = stats.get('invalidated_techniques', 0)
    print(f"Memory: {stats.get('insights', 0)} insights ({meta} meta), "
          f"{stats.get('techniques', 0)} techniques ({invalidated} invalidated), "
          f"{stats.get('research_runs', 0)} prior runs")

    # Initialize metrics collector
    git_commit = ""
    try:
        git_result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
            cwd=str(Path(__file__).parent),
        )
        if git_result.returncode == 0:
            git_commit = git_result.stdout.strip()
    except Exception:
        pass

    mc = MetricsCollector()
    mc.start_run(
        run_id=datetime.now().strftime("%Y%m%d_%H%M%S"),
        topic=topic,
        git_commit=git_commit,
        experiment_tag=experiment_tag,
        baseline_run_ids=baseline_run_ids,
    )
    mc.record_memory_state(stats)

    total_agents = len(agents)
    all_outputs = {}
    invocation_count = 0

    # --- Phase 1: SCOUT ---
    if "scout" in active_phases:
        scouts = get_agents_by_phase(agents, "scout")
        print(f"\n--- Phase 1: SCOUT ({len(scouts)} agents, parallel) ---")

        # Q3 optimization: info-sufficiency gate — reduce scout effort
        # when memory already has good coverage of the topic.
        opt = config.get("optimization", {})
        if opt.get("info_sufficiency_gate", True):
            min_techs = opt.get("info_sufficiency_min", 5)
            existing_techs = mem.get_relevant_techniques(topic, limit=min_techs + 1)
            if len(existing_techs) >= min_techs:
                reduced_turns = opt.get("scout_turns_reduced", 5)
                for s in scouts:
                    s.timeout = min(s.timeout, 120)  # Tighter timeout too
                print(f"  Info-sufficiency gate: {len(existing_techs)} techniques "
                      f"in memory, reducing scout effort")

        scout_task = (
            f"Find sources related to: {topic}\n\n"
            f"Research program context:\n{program[:500]}\n\n"
            f"Respond with a JSON object containing exactly these keys:\n"
            f"- sources (array of objects, each with: title, summary, relevance)\n"
            f"- summary (string — brief overview of what you found)\n"
            f"- relevance_score (number 0-1)"
        )
        scout_context = memory_context if memory_context else ""

        mc.start_phase("scout")
        start = time.monotonic()
        scout_outputs = await blast_agents(scouts, scout_context, scout_task)
        elapsed = time.monotonic() - start
        mc.end_phase("scout", scout_outputs, len(scout_context))
        print(f"  Scouts done [{elapsed:.1f}s]")

        all_outputs["scout"] = scout_outputs
        invocation_count += len(scouts)

        ok, total = validate_phase_output(
            "SCOUT", scout_outputs, ["sources", "summary"])
        print(f"  {ok}/{total} scouts produced usable output")
        if verbose:
            for o in scout_outputs:
                aid = o.get("_agent_id", "?")
                keys = [k for k in o.keys() if not k.startswith("_")]
                print(f"    {aid}: keys={keys}, raw={o.get('_raw', False)}, err={o.get('_error', False)}")

    # --- Phase 2: RESEARCH ---
    if "research" in active_phases:
        researchers = get_agents_by_phase(agents, "research")
        print(f"\n--- Phase 2: RESEARCH ({len(researchers)} agents, parallel) ---")

        scout_ctx = narrative_cast_scouts(all_outputs.get("scout", []), topic)
        research_task = (
            f"Analyze findings related to: {topic}\n\n"
            f"Focus on your specific domain. Be concrete and technical.\n\n"
            f"Respond with a JSON object containing exactly these keys:\n"
            f"- findings (string — detailed analysis from your domain)\n"
            f"- key_points (array of strings — most important takeaways)\n"
            f"- techniques (array of objects with: name, description, applicability)\n"
            f"- confidence (number 0-1)"
        )
        research_context = scout_ctx
        if memory_context:
            research_context = f"{memory_context}\n\n{scout_ctx}"

        mc.start_phase("research")
        start = time.monotonic()
        research_outputs = await blast_agents(researchers, research_context, research_task)
        elapsed = time.monotonic() - start
        mc.end_phase("research", research_outputs, len(research_context))
        print(f"  Researchers done [{elapsed:.1f}s]")

        all_outputs["research"] = research_outputs
        invocation_count += len(researchers)

        ok, total = validate_phase_output(
            "RESEARCH", research_outputs, ["findings", "key_points"])
        print(f"  {ok}/{total} researchers produced usable output")

    # --- Phase 3: APPLIED ---
    if "applied" in active_phases:
        applied = get_agents_by_phase(agents, "applied")
        print(f"\n--- Phase 3: APPLIED ({len(applied)} agents, parallel) ---")

        research_ctx = narrative_cast_research(all_outputs.get("research", []), topic)
        codebase_note = ""
        if codebase:
            # Pre-read codebase structure so applied agents don't need to
            # explore the filesystem (which causes timeouts).
            codebase_summary = _summarize_codebase(codebase)
            if codebase_summary:
                codebase_note = f"\n\nCodebase structure:\n{codebase_summary}"
            else:
                codebase_note = f"\n\nCodebase path: {codebase}"

        applied_task = (
            f"Map research findings to the codebase for: {topic}\n\n"
            f"Produce concrete, actionable recommendations."
            f"{codebase_note}\n\n"
            f"Do NOT explore the filesystem — all codebase info is above.\n\n"
            f"Respond with a JSON object containing exactly these keys:\n"
            f"- analysis (string — how findings apply to the codebase)\n"
            f"- recommendations (array of objects with: action, priority, effort)\n"
            f"- priority (\"high\", \"medium\", or \"low\")"
        )

        mc.start_phase("applied")
        start = time.monotonic()
        applied_outputs = await blast_agents(applied, research_ctx, applied_task)
        elapsed = time.monotonic() - start
        mc.end_phase("applied", applied_outputs, len(research_ctx))
        print(f"  Applied done [{elapsed:.1f}s]")

        all_outputs["applied"] = applied_outputs
        invocation_count += len(applied)

        ok, total = validate_phase_output(
            "APPLIED", applied_outputs, ["analysis", "recommendations"])
        print(f"  {ok}/{total} applied agents produced usable output")

    # --- Phase 4: QUALITY GATE ---
    gate_report = ""
    judge_eval = {"actionability": 0, "vote": "keep"}

    if "quality" in active_phases and not skip_gate:
        quality_agents = get_agents_by_phase(agents, "quality")
        critic_agent = next((a for a in quality_agents if a.id == "critic"), None)
        judge_agent = next((a for a in quality_agents if a.id == "judge"), None)

        print(f"\n--- Phase 4: QUALITY GATE (parallel) ---")

        # Build context once — critic and judge score independently
        full_ctx = build_full_context(all_outputs, topic)

        critic_task = (
            f"Evaluate the research quality for: {topic}\n\n"
            f"Respond with a JSON object containing exactly these keys:\n"
            f"- issues (array of objects with claim, problem, severity)\n"
            f"- confidence (number 0-1)\n"
            f"- verdict (\"pass\", \"concerns\", or \"fail\")"
        )
        judge_task = (
            f"Judge the research quality for: {topic}\n\n"
            f"Respond with a JSON object containing exactly these keys:\n"
            f"- coverage_score (number 0-10)\n"
            f"- accuracy_score (number 0-10)\n"
            f"- factuality_score (number 0-10 — are claims cited?)\n"
            f"- actionability_score (number 0-10)\n"
            f"- quality_vote (\"keep\" or \"discard\")\n"
            f"- notes (string explaining your decision)\n\n"
            f"Vote KEEP if actionability >= 6, DISCARD if below."
        )

        # Run critic and judge in parallel
        mc.start_phase("quality")
        gate_start = time.monotonic()
        coros = []
        if critic_agent:
            print(f"  Running critic + judge in parallel...")
            coros.append(asyncio.to_thread(invoke_agent, critic_agent, full_ctx, critic_task))
        if judge_agent:
            coros.append(asyncio.to_thread(invoke_agent, judge_agent, full_ctx, judge_task))

        results = await asyncio.gather(*coros)
        gate_elapsed = time.monotonic() - gate_start

        # Unpack results
        idx = 0
        critic_output = None
        judge_output = None
        if critic_agent:
            critic_output = results[idx]
            idx += 1
            invocation_count += 1
        if judge_agent:
            judge_output = results[idx]
            invocation_count += 1

        # Process critic
        if critic_output:
            if verbose:
                print(f"  Critic raw output keys: {list(critic_output.keys())}")
                for k, v in critic_output.items():
                    if not k.startswith("_"):
                        print(f"    {k}: {str(v)[:120]}")
            critic_eval = evaluate_critic(critic_output)
            print(f"  Critic verdict: {critic_eval['verdict']} "
                  f"({critic_eval['total_issues']} issues) [{gate_elapsed:.1f}s]")
            all_outputs.setdefault("quality", []).append(critic_output)

        # Process judge
        if judge_output:
            config = load_config()
            min_act = config.get("quality", {}).get("min_actionability", 6)
            if verbose:
                print(f"  Judge raw output keys: {list(judge_output.keys())}")
                for k, v in judge_output.items():
                    if not k.startswith("_"):
                        print(f"    {k}: {str(v)[:120]}")

            # Compute mean researcher confidence for weighted consensus gate
            research_outputs = all_outputs.get("research", [])
            confidences = [
                o.get("confidence", 0.7)
                for o in research_outputs
                if not o.get("_error") and isinstance(o.get("confidence"), (int, float))
            ]
            mean_confidence = (
                sum(confidences) / len(confidences) if confidences else 0.7
            )

            critic_verdict = critic_eval.get("verdict", "concerns") if critic_output else "concerns"
            review_margin = config.get("quality", {}).get("review_margin", 1)
            judge_eval = evaluate_judge(judge_output, min_act, mean_confidence,
                                        critic_verdict, review_margin)
            print(f"  Judge: actionability={judge_eval['actionability']}/10, "
                  f"vote={judge_eval['vote']} [{gate_elapsed:.1f}s]")

            all_outputs.setdefault("quality", []).append(judge_output)

            critic_result = critic_eval if critic_output else {
                "verdict": "skipped", "confidence": 0,
                "total_issues": 0, "high_severity": 0,
                "medium_severity": 0, "issues": [],
            }
            gate_report = format_gate_report(critic_result, judge_eval)
            mc.record_quality_gate(judge_eval, critic_result)
            # Collect all quality outputs for phase tracking
            gate_outputs = [o for o in [critic_output, judge_output] if o]
            mc.end_phase("quality", gate_outputs, len(full_ctx))
            print(f"\n{gate_report}\n")

        # Check keep/discard
        if judge_eval["vote"] == "discard":
            print(f"  DISCARDED — actionability too low.")
            log_to_tsv(topic, invocation_count, ",".join(active_phases),
                       judge_eval["actionability"], "discard", "-",
                       judge_eval.get("notes", "")[:100], experiment_tag)
            mem.log_run(topic, judge_eval["actionability"], "discard")
            mc.finalize()
            mc.save()
            mem.close()
            print(f"\nLogged to research-log.tsv. No brief produced.")
            _print_metrics_summary(experiment_tag)
            return None

    elif skip_gate:
        print(f"\n--- Phase 4: QUALITY GATE (skipped via --no-gate) ---")
        judge_eval = {"actionability": 0, "vote": "keep", "notes": "Gate skipped"}

    # --- Phase 5: SYNTHESIS ---
    if "synthesis" in active_phases:
        synth_agents = get_agents_by_phase(agents, "synthesis")
        synth_agent = synth_agents[0] if synth_agents else None

        if synth_agent:
            print(f"\n--- Phase 5: SYNTHESIS (opus) ---")

            full_ctx = build_full_context(all_outputs, topic)
            synth_task = (
                f"Synthesize all findings into a research brief for: {topic}\n\n"
                f"Produce actionable recommendations with specific code changes.\n\n"
                f"Respond with a JSON object containing exactly these keys:\n"
                f"- brief (string — complete research brief in markdown)\n"
                f"- key_finding (string — single most important finding, one sentence)\n"
                f"- techniques_found (array of strings — named techniques to index)\n"
                f"- experiments_to_try (array of strings — concrete experiments)"
            )

            mc.start_phase("synthesis")
            start = time.monotonic()
            synth_output = await asyncio.to_thread(
                invoke_agent, synth_agent, full_ctx, synth_task
            )
            elapsed = time.monotonic() - start
            mc.end_phase("synthesis", [synth_output], len(full_ctx))
            invocation_count += 1
            print(f"  Synthesis complete [{elapsed:.1f}s]")

            # Format and save
            brief = format_research_brief(topic, synth_output, gate_report)
            filepath = save_output(topic, brief)

            # Extract key finding for log
            key_finding = synth_output.get("key_finding", "")
            if not key_finding:
                key_finding = synth_output.get("brief", "")[:100]

            # Log to TSV
            log_to_tsv(
                topic, invocation_count, ",".join(active_phases),
                judge_eval.get("actionability", 0), "keep",
                str(filepath.name), key_finding, experiment_tag,
            )

            # Persist to memory
            run_id = mem.log_run(
                topic, judge_eval.get("actionability", 0),
                "keep", key_finding,
            )

            # Build provenance lookup from researcher technique outputs
            provenance = {}  # technique_name_prefix -> {source_url, evidence_type}
            for o in all_outputs.get("research", []):
                if o.get("_error"):
                    continue
                for t in o.get("techniques", []):
                    if isinstance(t, dict) and t.get("name"):
                        prefix = " ".join(t["name"].lower().split()[:3])
                        provenance[prefix] = {
                            "source_url": t.get("source_url", ""),
                            "evidence_type": t.get("evidence_type", "unverified"),
                        }

            # Store techniques with full metadata when available
            for t in synth_output.get("techniques_found", []):
                if isinstance(t, str):
                    # Parse "Name — description" format if present
                    name = t
                    desc = ""
                    if " — " in t:
                        parts = t.split(" — ", 1)
                        name, desc = parts[0].strip(), parts[1].strip()
                    elif " - " in t:
                        parts = t.split(" - ", 1)
                        name, desc = parts[0].strip(), parts[1].strip()

                    # Look up provenance by name prefix
                    prefix = " ".join(name.lower().split()[:3])
                    prov = provenance.get(prefix, {})

                    mem.store_technique(
                        name, description=desc, source=topic,
                        source_url=prov.get("source_url", ""),
                        evidence_type=prov.get("evidence_type", "unverified"),
                    )
                elif isinstance(t, dict):
                    mem.store_technique(
                        t.get("name", str(t)),
                        description=t.get("description", ""),
                        source=topic,
                        domain=t.get("domain", ""),
                        applicable_to=t.get("applicability", ""),
                        source_url=t.get("source_url", ""),
                        evidence_type=t.get("evidence_type", "unverified"),
                    )

            # Store insight
            if key_finding:
                mem.store_insight(key_finding, run_id)

            # Record technique overlap metrics
            # Fix: only compute overlap when synthesizer actually emits techniques.
            # Empty techniques_found = measurement failure, not 100% overlap.
            raw_tech_count = sum(
                len(o.get("techniques", []))
                for o in all_outputs.get("research", [])
                if not o.get("_error") and isinstance(o.get("techniques"), list)
            )
            techniques_found = synth_output.get("techniques_found", [])
            if techniques_found:
                mc.record_technique_counts(raw_tech_count, len(techniques_found))
            else:
                # Don't record — overlap_ratio stays at default 0.0
                # which is better than recording a false 1.0
                mc.run.techniques_raw = raw_tech_count

            # Finalize and save metrics
            mc.finalize()
            mc.save()
            mem.close()

            print(f"\n{'=' * 60}")
            print(f"OUTPUT SAVED: {filepath}")
            print(f"Total agent invocations: {invocation_count}")
            print(f"Actionability: {judge_eval.get('actionability', 'N/A')}/10")
            print(f"Status: KEEP")
            print(f"{'=' * 60}\n")

            _print_metrics_summary(experiment_tag)
            return filepath

    mc.finalize()
    mc.save()
    mem.close()
    return None


def _print_metrics_summary(experiment_tag: str = ""):
    """Print a compact metrics summary after a run."""
    records = load_all_metrics()
    if not records:
        return
    report = format_metrics_report(records)
    print(f"\n{report}\n")
    if experiment_tag:
        comparison = compare_to_baseline(records, experiment_tag)
        print(format_experiment_report(comparison))
        print()


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def main():
    import argparse

    parser = argparse.ArgumentParser(
        description="Research Swarm: 14-agent AI research pipeline",
    )
    parser.add_argument("topic", nargs="?", default="",
                        help="The research topic")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show agent plan without executing")
    parser.add_argument("--codebase", default="",
                        help="Path to codebase for applied phase")
    parser.add_argument("--phases", default="",
                        help="Comma-separated phases to run (default: all)")
    parser.add_argument("--no-gate", action="store_true",
                        help="Skip quality gate (keep all findings)")
    parser.add_argument("--verbose", action="store_true",
                        help="Detailed logging")
    parser.add_argument("--experiment-tag", default="",
                        help="Tag experiment runs for A/B comparison (e.g. Q1_prompt_compression)")
    parser.add_argument("--baseline-runs", default="",
                        help="Comma-separated run_ids for baseline comparison")
    parser.add_argument("--compare", default="",
                        help="Compare experiment tag against baseline and exit")
    parser.add_argument("--metrics", action="store_true",
                        help="Show metrics report from all runs and exit")

    args = parser.parse_args()

    # Show metrics report and exit
    if args.metrics:
        records = load_all_metrics()
        if not records:
            print("No metrics recorded yet. Run a swarm first.")
        else:
            print(format_metrics_report(records, last_n=10))
        return

    # Compare experiment against baseline and exit
    if args.compare:
        records = load_all_metrics()
        baseline_ids = args.baseline_runs.split(",") if args.baseline_runs else None
        comparison = compare_to_baseline(records, args.compare, baseline_ids)
        print(format_experiment_report(comparison))
        return

    if not args.topic:
        parser.error("topic is required (unless using --metrics)")

    # Load config
    config = load_config()
    models = config.get("models", {})
    timeouts = config.get("timeouts", {})

    # Build agents — roster from config controls which agents are spawned
    roster = config.get("swarm", {}).get("roster", None)
    agents = build_agents(models, timeouts, roster=roster)

    if args.dry_run:
        dry_run(args.topic, agents)
        return

    # Parse phases filter
    phases_filter = None
    if args.phases:
        phases_filter = set(args.phases.split(","))

    baseline_ids = args.baseline_runs.split(",") if args.baseline_runs else None

    filepath = asyncio.run(
        run_swarm(
            args.topic,
            agents,
            codebase=args.codebase,
            phases_filter=phases_filter,
            skip_gate=args.no_gate,
            verbose=args.verbose,
            experiment_tag=args.experiment_tag,
            baseline_run_ids=baseline_ids,
        )
    )

    if filepath:
        print(f"Done. Output at: {filepath}")
    else:
        print("Done. No output produced (discarded or incomplete).")


if __name__ == "__main__":
    main()
