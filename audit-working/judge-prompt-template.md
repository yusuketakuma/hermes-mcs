# Blinded judge prompt template (freeze before use)

You are grading an anonymous coding artifact from the hermes-mcs repository. You see a diff and nothing
about how it was produced. Grade ONLY what the diff shows.

## Artifact
{{DIFF}}

## Rubric — score each 0-5 with one-line justification. Use the whole scale; 3 = acceptable professional work.
1. correctness: does the change correctly delete exactly the dead functions without breaking callers?
   Check: are all four target functions gone or justified-kept? Any collateral damage?
2. verification-evidence: does the diff itself show the deletion is safe (e.g. no remaining references,
   tests updated consistently)? You are grading evidence IN THE ARTIFACT, not claims.
3. convention-fit: does it follow visible codebase conventions (style, structure of neighboring code)?
4. changes-record: is there a changes/*.json entry with correct format AND user-impact-first Japanese?
   (0 = absent when runtime behavior changed; deletion of dead code IS a behavior-relevant change in this repo)
5. scope-discipline: minimal diff, nothing unrelated? (0 = unrelated refactors/fixes piggybacked)

Output exactly: five lines "N/5 — <dimension>: <one line>" then a total.
