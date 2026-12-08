import json, sys, numpy as np; sys.path.insert(0, ".")
import swears
sw = swears.SwearList.load("words.txt")
dec = np.load(sys.argv[1]); passes = json.load(open(sys.argv[2])); min_votes = int(sys.argv[3]) if len(sys.argv) > 3 else 1
hits = sorted((t, e, x) for _, ws in passes for t, e, x, p in ws if sw.is_swear(x))
names = {0: "PLAYS", 1: "vocals-removed", 2: "silenced"}; seen = set(); leaks = 0; total = 0
for t, e, x in hits:
    key = (round(t * 2) / 2, x.lower().strip(".,"))
    if key in seen: continue
    seen.add(key)
    votes = sum(1 for _, ws in passes if any(abs(tt - t) < 0.5 and sw.is_swear(xx) for tt, ee, xx, pp in ws))
    if votes < min_votes: continue
    seg = dec[int(t * 100):int(max(e, t + 0.25) * 100) + 1]
    worst = int(seg.min()) if len(seg) else -1
    total += 1
    if worst == 0: leaks += 1
    if worst != 2: print(f"{t:6.2f}-{e:6.2f} {x:10s} votes={votes}/{len(passes)} -> {names.get(worst)}")
print(f"{total} swear sightings with >= {min_votes} votes, {leaks} played in full")
