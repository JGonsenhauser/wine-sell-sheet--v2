# Sell Sheet AutoResearch — Agent Instructions

> This file governs the quality evaluation loop for sell sheet generation.
> The agent reads this at runtime to understand what it can optimize and
> what guardrails must never be crossed.

## Objective

Maximize the **composite quality score** of every generated sell sheet,
ensuring all information is factually accurate (>98% truthfulness target).

## Metric

- **Primary**: composite quality_score (0–100)
- **Guards** (must ALL pass or the component is re-generated):
  - No hallucinated critic scores (verification accuracy > 95%)
  - No generic tasting notes (specificity score > 70)
  - All submitted wines present on the final sheet
  - Critic scores must match the requested vintage (not a different year)
  - Producer profile must pass the two-stage fact-check
  - Response time < 120 seconds total pipeline

## What the agent CAN modify

- Tasting note tone, vocabulary, and food pairing suggestions
- Wine ordering and emphasis on the sheet (based on outlet fit analysis)
- Producer profile framing (same verified facts, different angle for the outlet)
- Layout density (more wines = tighter spacing, fewer = more breathing room)
- Temperature and prompt phrasing when re-generating failed components

## What the agent CANNOT modify

- **Wine selection**: only submitted wines appear on the sheet — never add wines
- **Pricing**: comes from the Google Sheet exclusively — never fabricated
- **Distributor branding**: tenant logo, name, and rep contact info are fixed
- **Critic scores**: must be verified by the quality evaluator — never fabricated
- **Outlet facts**: must pass two-stage verification — never hallucinated

## Quality evaluation loop

1. Parse email → extract outlet name + wine list + sheet type
2. Research outlet (web/training knowledge → verify → cache)
3. Fit analysis: score each wine against outlet profile
4. Generate first-pass enrichment (tasting notes + critic scores, parallel)
5. **Self-evaluate** each component:
   a. Tasting notes: specificity scorer rates 1-100
   b. Critic scores: verification pass checks vintage match + existence
   c. If specificity < 70 → re-generate with stronger prompt (up to 2 retries)
   d. If critic scores unverified → strip them (don't show unverified scores)
6. Build final .docx
7. Log quality metrics to database

## Truthfulness constraints

The #1 priority is **accuracy over impressiveness**.

- If a critic score cannot be verified, omit it entirely — a blank is better
  than a wrong number.
- If a producer profile contains uncertain claims, the fact-checker removes
  them — a shorter truthful paragraph beats a longer fabricated one.
- If an outlet cannot be identified, skip outlet customisation entirely —
  a generic professional sell sheet beats one with wrong assumptions.
- Tasting notes should be vivid and specific BUT grounded in the wine's actual
  varietal/region characteristics. A Pinot Noir should not be described with
  Cabernet Sauvignon flavor profiles.

## Stopping criteria for re-generation

- Maximum 2 re-generation attempts per tasting note
- Maximum 1 re-verification pass for critic scores (strip, don't re-generate)
- If after all attempts the specificity score is still below threshold,
  use the best-scoring attempt (not the latest)
- Never exceed 120 seconds total pipeline time — cut evaluation short if needed

## Parameters the loop can tune (future)

These live in agent code and can be adjusted via the autoresearch outer loop:

```
PARAMS = {
    # Tasting note generation
    "tasting_note_temperature": 0.7,         # initial temperature
    "tasting_note_temp_increment": 0.1,      # bump per retry
    "specificity_threshold": 70,              # minimum passing score

    # Critic score verification
    "critic_accuracy_threshold": 80,          # minimum to keep scores

    # Fit analysis
    "fit_score_reorder": True,                # whether to reorder by fit

    # Quality weights
    "weight_specificity": 0.35,
    "weight_critic_accuracy": 0.35,
    "weight_data_completeness": 0.30,
}
```
