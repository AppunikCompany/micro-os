"""python app/test_humanize.py -- the mouse-path math (pure, no browser)."""
import math, random, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from humanize import bezier_path, _ease  # noqa: E402

fails = 0
def check(ok, m):
    global fails
    print(f"  {'PASS' if ok else 'FAIL'}  {m}"); fails += 0 if ok else 1

rng = random.Random(42)
path = bezier_path((100, 100), (500, 400), rng=rng)
check(len(path) >= 8, f"path has enough samples ({len(path)})")
check(path[-1] == (500, 400), "path ends exactly on the target")
check(path[0] != (100, 100), "path starts moving from near the origin, not sitting still")

# Not a straight line: at least one sample is off the direct line.
def dist_to_line(p, a, b):
    (px, py), (ax, ay), (bx, by) = p, a, b
    num = abs((by - ay) * px - (bx - ax) * py + bx * ay - by * ax)
    return num / (math.hypot(bx - ax, by - ay) or 1)
maxdev = max(dist_to_line(p, (100, 100), (500, 400)) for p in path)
check(maxdev > 4, f"path curves off the straight line (max deviation {maxdev:.1f}px) -- human, not a teleport")

# Eased: motion is slow-fast-slow. Step sizes in the middle exceed the ends.
steps = [math.hypot(path[i+1][0]-path[i][0], path[i+1][1]-path[i][1]) for i in range(len(path)-1)]
mid = steps[len(steps)//2]
check(mid > steps[0] and mid > steps[-1], "accelerates then decelerates (eased), not constant speed")

# Long moves overshoot then settle (the last-but-one point goes past the target).
long_path = bezier_path((0, 0), (600, 0), rng=random.Random(1))
overshoot = any(p[0] > 600 for p in long_path)
check(overshoot and long_path[-1] == (600, 0), "long move overshoots then corrects to the target")

# ease curve sanity
check(abs(_ease(0)) < 1e-9 and abs(_ease(1) - 1) < 1e-9 and abs(_ease(0.5) - 0.5) < 1e-9, "ease(0)=0, ease(1)=1, ease(.5)=.5")

# short move: fewer steps, still valid
short = bezier_path((10, 10), (25, 12))
check(short[-1] == (25, 12) and len(short) >= 8, "short move stays valid")

print("ALL PASS" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
