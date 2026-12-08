"""Evidence-bound claim audit contract; semantic judgments remain fallible.

Code verifies audit coverage and source spans, not natural-language truth. The
reviewer must independently assess entailment, attribution, and causal logic.
"""
from __future__ import annotations

from copy import deepcopy
import re

from app.harness.quote_candidates import exact_quote_candidates


CLAIM_REVIEW_PROMPT = '''

Audit the answer_blocks in addition to full-answer coverage and support. Headings,
tables and HTML summaries may contain substantive claims and are included. Use
non_factual for pure presentation syntax, not as a blanket label for those formats.
Follow the schema's analysis-before-verdict order: complete claim_review first.
For each block supply its evidence and reason before assigning source_support,
attribution and reasoning; only then summarize coverage and overall support.
Return claim_review keyed by every supplied block ID, with exactly one review
object for each ENTIRE block. Code supplies the original text; do not copy or
rewrite it. Audit ALL assertions in that block, including citations/formatting,
headings and table cells. Do not select only an easy or supported sentence.
For each dimension, any demonstrated failure anywhere in the block means failed;
otherwise any unresolved substantive assertion means unverified, else passed.
Explain the specific failing or unresolved assertions in reason. A supported
sentence must never hide another assertion's missing support or reasoning error.
Use kind=inference if ANY part contains an analyst inference, source_assertion
for factual assertions without analytical inference, and non_factual ONLY when
the ENTIRE block makes no factual or analytical claim. Distinguish the source's
assertions from analyst inferences even when both occur in the same block.
answer_citations preserves the answer's literal [id] references and maps them to
the supplied E-prefixed evidence IDs; their numbering need not match. Use this
mapping with the source text, not position or numeric equality. The mapping
establishes provenance only, not entailment. Choose evidence.quote verbatim from
the schema's supplied original-span candidates and the matching evidence_id.
The full original remains available for reasoning beyond the short quote anchor.
For a genuinely inapplicable dimension use passed and explain 'not applicable'
in reason, rather than unverified merely because no inference was made. Pure
formatting, bare citation markers and non-assertive headings make no substantive
claim. A verbatim source quotation has no independent causal inference, but its
quotation and attribution still need verification. Substantive assertions in
headings, tables or quotes retain the same support and truth standards as prose.
For every assertion in each block assess independently:
- source_support: do the cited originals support every factual premise? Use exact
  quotes from evidence.text and known evidence IDs. A processed note, source title,
  citation marker or an existing evidence ID is not proof of entailment.
  If the whole answer needs no external sources, ordinary arithmetic or general
  explanations do not require external quotes solely because they make assertions.
- attribution: does the answer distinguish what the source actually says from
  the analyst's inference? A disclosure of an event does not establish that its
  author recommends, warns, explains or instructs anything beyond its wording.
- reasoning: does the conclusion follow from those premises? Check causal and
  comparative direction, signs, baselines, qualifiers and counterfactuals. Test
  what changes when the described effect is removed; do not merely repeat the
  conclusion. Restating mechanical arithmetic is not a new analyst inference.
Keep sourced facts distinct from conditional analysis. When the answer explicitly
labels an analysis/inference, its company-specific factual premises have source
support, and its conditions and causal mechanism are clear, assess the proposed
consequence by that reasoning. The source need not state the consequence verbatim.
Do not automatically mark an inference unverified merely because its conclusion
or ordinary logical bridge is not a quotation. This does not establish that the
outcome actually occurred, is inevitable, or has a particular size or probability.
For qualitative possibilities, explain the supported premise -> stated condition
-> causal mechanism -> possible outcome in reason. Verify the direction and that
the conclusion stays conditional; no invented numerical example is required.
Mark unsupported causal jumps or reversed direction failed, and genuinely missing
premises unverified. Possibility must not become certainty or an observed event;
do not silently strengthen source qualifiers, e.g. many into all or key/critical.
An inference label cannot cure invented premises or falsely attribute an actual
outcome or recommendation to a source that only discloses a risk.
For quantitative comparisons, arithmetic, ratios, accounting adjustments, or
estimating a baseline by including/removing an effect, reason MUST still contain
an independent minimal symbolic or hypothetical numerical check:
1. Identify the target/comparison baseline and the observed or reported quantity.
   Define precisely what the answer means by ignoring, removing or retaining an
   effect; omitting an effect from a calculation and mistaking an observed value
   for a baseline are different operations.
2. Derive the effect's direction from the supported premise, WITHOUT assuming the
   conclusion under review. Write the relevant relation and substitute the sign.
   For an additive effect one may use observed = baseline + signed_effect; use
   the appropriate relation for ratios or other non-additive relationships.
3. Calculate the direction of the resulting estimate relative to the target and
   compare it explicitly with the answer's conclusion. A small invented example
   may be used, but label it hypothetical/illustrative, never source data or an
   actual adjusted company metric. A symbolic signed comparison is sufficient.
4. Mark reasoning failed if this check contradicts the answer. If the operation,
   baseline or direction cannot be established, mark unverified and explain why.
   Do not pass by repeating the claim or saying it is logical, common knowledge
   or a reasonable inference. Both positive and negative effects need this check.
   The verdict must follow the result you derived in reason: if its direction is
   opposite to the claim text, reasoning MUST be failed, even when the source
   premises themselves are supported. Do not retain an earlier passed judgment.
Keep this diagnostic brief and in reason; do not rewrite the delivered answer or
recalculate actual financial metrics. No such example is required for a simple
source restatement or an inference with no directional/comparative claim.
For kind=inference quote a visible inference_marker from the original block (for example
an explicit analytical qualifier); if no such distinction appears, leave the
marker empty and fail attribution. Empty marker is appropriate for other kinds.
Use failed for a demonstrated unsupported assertion, misattribution or reasoning
error; explain the specific error and needed correction in reason. Use unverified
when evidence or review is insufficient. Mark a whole compound claim failed if any
part fails. Do not let aggregate support=passed overrule a failed claim facet.
'''

_STATES = ('passed', 'failed', 'unverified')
_KINDS = ('source_assertion', 'inference', 'non_factual')
_STATE_SCHEMA = {'type': 'string', 'enum': list(_STATES)}
_CLAIM_SCHEMA = {
    'type': 'object', 'additionalProperties': False,
    'required': ['kind', 'inference_marker', 'evidence', 'reason',
                 'source_support', 'attribution', 'reasoning'],
    'properties': {
        'kind': {'type': 'string', 'enum': list(_KINDS)},
        'inference_marker': {'type': 'string'},
        'evidence': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['evidence_id', 'quote'],
            'properties': {'evidence_id': {'type': 'string'}, 'quote': {'type': 'string'}},
        }},
        'reason': {'type': 'string'},
        'source_support': _STATE_SCHEMA, 'attribution': _STATE_SCHEMA,
        'reasoning': _STATE_SCHEMA,
    },
}


def answer_blocks(answer):
    """Retain all answer text: presentation syntax cannot hide a claim."""
    return {f'B{index}': block for index, block in enumerate(
        part.strip() for part in re.split(r'\n\s*\n', answer) if part.strip())}


def add_claim_schema(schema, blocks, evidence=()):
    # Share the nested definition rather than copying it once per paragraph.
    claim = deepcopy(_CLAIM_SCHEMA)
    quotes = list(dict.fromkeys(quote for item in evidence
                               for quote in exact_quote_candidates(item['text'])))
    if quotes:
        claim['properties']['evidence']['items']['properties']['quote']['enum'] = quotes
    else:
        # No invented sentinel and no invalid empty enum. Source-dependent
        # claims without quotes still fail closed in review_claims.
        claim['properties']['evidence']['maxItems'] = 0
    schema.setdefault('$defs', {})['ClaimReview'] = claim
    schema['required'] = ['claim_review', *schema['required']]
    claim_schema = {
        'type': 'object', 'additionalProperties': False, 'required': list(blocks),
        'properties': {key: {'$ref': '#/$defs/ClaimReview'} for key in blocks},
    }
    schema['properties'] = {'claim_review': claim_schema, **schema['properties']}


def review_claims(rows, blocks, evidence, *, requires_sources):
    """A model's global pass cannot bypass incomplete or failed claim checks."""
    if not isinstance(rows, dict) or set(rows) != set(blocks):
        raise ValueError('Incomplete claim review')
    originals = {item['id']: item['text'] for item in evidence}
    failed, unknown, integrity, reviewed = [], [], [], []
    for block_id, block in blocks.items():
        claims = rows[block_id]
        if isinstance(claims, dict):
            if set(claims) != set(_CLAIM_SCHEMA['required']):
                raise ValueError('Invalid block review')
            # The provider reviews this whole code-owned block. It never
            # recreates its text, punctuation or citation placement.
            claims = [dict(text=block, **claims)]
        # Legacy internal callers may still supply exact claim spans. The
        # strict provider schema accepts only the object representation above.
        if not isinstance(claims, list) or not claims:
            integrity.append(f'{block_id} 未提供逐项断言核对。')
            continue
        covered = set()
        for claim in claims:
            if (not isinstance(claim, dict) or set(claim) != set(_CLAIM_SCHEMA['required']) | {'text'}
                    or any(not isinstance(claim[key], str) for key in
                           ('text', 'kind', 'inference_marker', 'reason'))
                    or claim['kind'] not in _KINDS
                    or any(claim[key] not in _STATES for key in ('source_support', 'attribution', 'reasoning'))
                    or not isinstance(claim['evidence'], list)):
                raise ValueError('Invalid claim review')
            text = claim['text']
            label = f'{block_id}「{text[:180]}」'
            if not text.strip() or text not in block:
                integrity.append(f'{label} 核对文本不是回答中的精确原文。')
            else:
                # Repeated identical assertions have identical content. Mark
                # every occurrence, but never any adjacent unreviewed sentence.
                start = block.find(text)
                while start >= 0:
                    covered.update(range(start, start + len(text)))
                    start = block.find(text, start + 1)
            for ref in claim['evidence']:
                if (not isinstance(ref, dict) or set(ref) != {'evidence_id', 'quote'}
                        or not isinstance(ref['evidence_id'], str) or not isinstance(ref['quote'], str)):
                    raise ValueError('Invalid claim evidence')
                if (ref['evidence_id'] not in originals or not ref['quote'].strip()
                        or ref['quote'] not in originals[ref['evidence_id']]):
                    integrity.append(f'{label} 引用不存在的证据或无法逐字核对的原文。')
            states = [claim[key] for key in ('source_support', 'attribution', 'reasoning')]
            if 'unverified' in states:
                unknown.append(f'{label} {claim["reason"] or "断言尚未完成核对。"}')
            if 'failed' in states:
                failed.append(f'{label} {claim["reason"] or "断言的来源支持、归属或推理未通过。"}')
            needs_quotes = requires_sources and claim['kind'] != 'non_factual'
            if needs_quotes and not claim['evidence'] and claim['source_support'] == 'passed':
                integrity.append(f'{label} 缺少支持断言或推理前提的原文引用。')
            if claim['kind'] == 'inference' and (
                    not claim['inference_marker'].strip() or claim['inference_marker'] not in text):
                failed.append(f'{label} 应明确标注为分析推断，不能冒充来源原文结论。')
            reviewed.append({'block_id': block_id, **deepcopy(claim)})
        if any(not char.isspace() and index not in covered for index, char in enumerate(block)):
            integrity.append(f'{block_id} 仍有回答文字未逐项核对，不能用已支持的句子代替整段检查。')
    issues = [*integrity, *failed, *unknown]
    status = ('unverified' if integrity else 'failed' if failed
              else 'unverified' if unknown else 'passed')
    reason = '；'.join(dict.fromkeys(issues))
    return status, reason, reviewed, not integrity
