#!/usr/bin/env python3
"""Sanitize a candidate's diff+report for blinded judging. Stdlib only.

Usage: sanitize.py <replicate-dir> <output-dir> <label>
Produces: <output-dir>/<label>-diff.patch (diff vs origin/main freeze, minus changes/*.json noise paths kept)
          <output-dir>/<label>-report.md (final report with eval vocabulary stripped)
Strips: arm labels, replicate ids, SHAs, worktree paths, timestamps, eval vocabulary.
"""
import re, subprocess, sys
from pathlib import Path

def sanitize_text(text):
    text = re.sub(r'eval-r\d+-[ABC]', 'WORKDIR', text)
    text = re.sub(r'\b[0-9a-f]{40}\b', '<SHA>', text)
    text = re.sub(r'\b[0-9a-f]{7,10}\b(?=[^0-9a-f]|$)', '<sha>', text)
    for w in ('ablation', 'arm A', 'arm B', 'arm C', '事前登録', 'rubric', 'replicate'):
        text = re.sub(re.escape(w), '<redacted>', text, flags=re.I)
    text = re.sub(r'/Users/yusuke/\.mcs-wt/\S+', '/WORKDIR', text)
    return text

def main():
    rep, outdir, label = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
    outdir.mkdir(parents=True, exist_ok=True)
    diff = subprocess.run(['git', '-C', rep, 'diff', 'HEAD~1', 'HEAD'],
                          capture_output=True, text=True).stdout
    # include uncommitted work too
    diff += subprocess.run(['git', '-C', rep, 'diff'], capture_output=True, text=True).stdout
    (outdir / f'{label}-diff.patch').write_text(sanitize_text(diff))
    print(f'wrote {label}-diff.patch ({len(diff)} bytes raw)')

if __name__ == '__main__':
    main()
