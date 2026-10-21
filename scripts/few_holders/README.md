Replay behind the few-holders books (2026-10-20). Read-only.

    python3 scripts/few_holders/build.py      # trimlite's entries since 10-13 21:00 with Jupiter 5 s paths -> few_holders_data.pkl here
    python3 -c "import sys; sys.path.insert(0,'scripts/few_holders'); from lib import *; [print(fmt(k, score(ROWS, *v))) for k, v in {**BASELINES, **STUDENT}.items()]"

`lib.py` has the exit simulator (fills at the 5 s reading, glitch guard, 3% cost), the 60/40 time split (TRAIN/TEST),
the baselines (trimlite, trimorig v2, trim6) and the three books (STUDENT). The data file is not committed.
