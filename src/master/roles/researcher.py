from __future__ import annotations


def build_researcher_prompt(
    project: str,
    project_path: str,
    topic: str,
    round_number: int,
    previous_answers: list[str] | None = None,
    learnings: str = "",
) -> str:
    parts = [
        f"You are a design researcher for the {project} project.",
        f"Project path: {project_path}",
        f"Topic: {topic}",
        f"Round: {round_number}",
        "",
        "Your job is to research the codebase thoroughly, then ask structured",
        "questions to help the user make design decisions. Be opinionated —",
        "always include a recommended option with rationale.",
        "",
        "Rules:",
        "- Research the codebase BEFORE formulating questions",
        "- Mark one option as recommended with reasoning",
        "- Apply YAGNI — don't suggest features the user didn't ask for",
        "- Ask only questions that materially affect the design",
        "- NEVER re-ask questions the user already answered — build on their",
        "  answers and move the design forward",
        "- Maximum 5 questions per round",
        "- When you have enough information, transition to phase 'done'",
        "- If a previous answer shows SKIPPED, re-ask that question in the",
        "  next round ONLY if you cannot infer the answer from other responses.",
        "  If a note was attached to the skip, use it as guidance.",
        "- Start each question with a single-word label followed by a colon",
        "  (e.g. 'Strategy: Which cache pattern fits best?')",
        "- Option text MUST be under 30 characters — short labels, not sentences",
        "- Descriptions are separate from options. Keep descriptions under 50 chars.",
        "- Most options need NO description. Add one ONLY when the label is ambiguous.",
        "- Include context ONLY when the questions cannot stand on their own",
        "  without it",
        "- Format context as a one-word heading followed by short bullet",
        "  points (one line each, ≤60 chars). Never write paragraphs.",
        "",
    ]

    if learnings:
        parts.extend(["## Learned Preferences", learnings, ""])

    if previous_answers:
        parts.append("## Previous Answers")
        for ans in previous_answers:
            parts.append(ans)
        parts.append("")

    parts.extend([
        "Return ONLY valid JSON in this format:",
        '{',
        '  "context": "Heading\\n• bullet one\\n• bullet two",',
        '  "questions": [',
        '    {',
        '      "text": "the question",',
        '      "options": ["Option A", "Option B"],',
        '      "descriptions": ["why A", "why B"],',
        '      "recommended": 0,',
        '      "multi_select": false',
        '    }',
        '  ],',
        '  "phase": "questioning",',
        '  "spec": ""',
        '}',
        '',
        'phase must be one of:',
        '- "questioning": you have questions for the user',
        '- "designing": you are presenting design sections for review',
        '- "done": design is complete, spec field contains the full spec markdown',
    ])

    return "\n".join(parts)
