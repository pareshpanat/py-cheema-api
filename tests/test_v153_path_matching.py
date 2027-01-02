import random
import re
import time

from cheema.routing import Router, _pattern, _segment_parts, _split_segment


def _as_regex(parts):
    return re.compile("".join(re.escape(p) if isinstance(p, str) else "(.+?)" for p in parts))


def test_segments_split_as_the_pattern_would():
    rng = random.Random(7)
    texts = ["-", ".", "--", "a", "ab", "aa", "-.", "日"]
    matched = 0
    for _ in range(1500):
        count = rng.randint(1, 4)
        seg = rng.choice(["", rng.choice(texts)])
        for i in range(count):
            seg += "{p%d}" % i + (rng.choice(texts) if i < count - 1 else "")
        seg += rng.choice(["", rng.choice(texts)])
        parts = _segment_parts(seg)
        if len(parts) == 1:
            continue
        regex, pattern = _as_regex(parts), _pattern(parts)
        for _ in range(40):
            value = "".join(rng.choice("-.ab日\n" if rng.random() < 0.1 else "-.ab日") for _ in range(rng.randint(0, 12)))
            hit = regex.fullmatch(value)
            assert _split_segment(pattern, value) == (hit.groups() if hit else None), (seg, value)
            matched += hit is not None
    assert matched > 500


def test_a_long_segment_is_matched_quickly():
    router = Router()
    router.add("GET", "/reports/{y}-{m}-{d}.csv", object())
    router.add("GET", "/files/{a}-{b}.txt", object())
    began = time.perf_counter()
    assert router.match("GET", "/reports/" + "-" * 60_000) is None
    assert router.match("GET", "/files/" + "-" * 60_000) is None
    assert time.perf_counter() - began < 0.5
    assert router.match("GET", "/reports/2027-01-02.csv").params == {"y": "2027", "m": "01", "d": "02"}
