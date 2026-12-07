import json

from solana_launch_guard import attention_watch as aw


def lp(name, d, m, cat="Launchpad"):
    return {"name": name, "slug": name.lower(), "category": cat, "total24h": d, "total7d": d * 7, "total30d": m}


def test_launchpad_shares_and_surge():
    data = {"protocols": [lp("Pump", 600_000, 25_000_000), lp("NewPad", 300_000, 1_000_000), lp("Tiny", 900, 30_000),
                          lp("A DEX", 9e9, 9e9, "Dexs")]}
    rows = aw.launchpad_rows(data, 100.0)
    assert {r["name"] for r in rows} == {"Pump", "NewPad", "Tiny"}
    new = next(r for r in rows if r["name"] == "NewPad")
    assert round(new["share_24h"]) == 33 and round(new["share_30d"]) == 4
    surges = aw.launchpad_surges(rows, mult=2, min_share=5, min_usd=5000)
    assert len(surges) == 1 and surges[0].startswith("NewPad is taking off")


def test_words_drop_filler_and_numbers():
    assert aw.words("The official GTA VI coin on Solana! 2026 Vice-City") == {"gta", "vice", "city"}


def test_themes_need_distinct_recent_tokens():
    rows = [{"at": 1000, "mint": f"M{i}", "name": "GTA Vice", "description": ""} for i in range(3)]
    rows += [{"at": 1000, "mint": "M0", "name": "Claudia", "description": "claudia claudia"},
             {"at": 1000 - 7 * 3600, "mint": "OLD", "name": "Claudia", "description": ""}]
    themes = aw.hot_themes(rows, now=1000, hours=6, min_tokens=3)
    assert set(themes) == {"gta", "vice"} and themes["gta"] == ["M0", "M1", "M2"]


def feeds_get(items_by_url):
    def get(url):
        for key, value in items_by_url.items():
            if url.startswith(key):
                return value
        return []
    return get


def test_theme_cycle_logs_new_tokens_once_and_alerts_once_a_day(tmp_path):
    path = tmp_path / "t.jsonl"
    prof = [{"chainId": "solana", "tokenAddress": f"T{i}", "description": "GTA six hype",
             "links": [{"type": "twitter", "url": f"https://x.com/gta{i}"}]} for i in range(3)]
    prof.append({"chainId": "base", "tokenAddress": "B1", "description": "gta"})
    get = feeds_get({aw.FEEDS["profile"]: prof, aw.FEEDS["boost"]: [dict(prof[0], totalAmount=50)],
                     aw.TOKENS_URL: [{"baseToken": {"address": "T0", "name": "Grand Theft", "symbol": "GTA6"}}]})
    sent, alerted = [], {}
    themes = aw.theme_cycle(get, now=10_000, path=path, hours=6, min_tokens=3, alerted=alerted, alert=sent.append)
    assert "gta" in themes and len(themes["gta"]) == 3
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == 3 and rows[0]["kinds"] == ["profile", "boost"] and rows[0]["boost"] == 50
    assert rows[0]["x"] == "https://x.com/gta0" and rows[0]["name"] == "Grand Theft GTA6"
    assert sum("'gta'" in s for s in sent) == 1
    aw.theme_cycle(get, now=10_600, path=path, hours=6, min_tokens=3, alerted=alerted, alert=sent.append)
    assert len(path.read_text().splitlines()) == 3           # the same tokens are not logged twice
    assert sum("'gta'" in s for s in sent) == 1              # nor alerted twice in a day


def test_launchpad_cycle_logs_and_alerts(tmp_path):
    data = {"protocols": [lp("Pump", 600_000, 25_000_000), lp("NewPad", 300_000, 1_000_000)]}
    sent, alerted = [], {}
    surges = aw.launchpad_cycle(lambda url: data, now=1.0, path=tmp_path / "l.jsonl", mult=2, min_share=5,
                                min_usd=5000, alerted=alerted, alert=sent.append)
    assert len(surges) == 1 and len(sent) == 1 and len((tmp_path / "l.jsonl").read_text().splitlines()) == 2
    aw.launchpad_cycle(lambda url: data, now=3600.0, path=tmp_path / "l.jsonl", mult=2, min_share=5, min_usd=5000,
                       alerted=alerted, alert=sent.append)
    assert len(sent) == 1
