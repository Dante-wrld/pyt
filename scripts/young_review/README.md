Young-token review (2026-10-23). Read-only.

    python3 scripts/young_review/build.py    # 5 s pool-price paths for every graduation the pool recorder watched -> young_pool.pkl
    python3 scripts/young_review/study.py    # buy at +90..+360 s with filters, take/stop/time exits, chosen on the older 60%, scored on the newest 40%

Result: the best rule on the older 60% (+$50.91) lost -$19.60 on the newest 40%; 15 of 2,565 settings were positive in both.
