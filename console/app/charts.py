"""Line charts as SVG text, drawn on the server. Colours come from the style sheet, numbers are repeated as text under the chart."""
import json

from markupsafe import Markup, escape

W, H, LEFT, RIGHT, TOP, BOTTOM = 560, 170, 64, 10, 10, 22
SLOTS = 8       # colours in style.css; more nodes than that share the last one


def nice(top):
    """The next round number, so that the axis has readable steps."""
    if top <= 0:
        return 1
    size = 10 ** (len(str(int(top))) - 1) if top >= 1 else 0.1 if top >= 0.1 else 0.01
    return next(size * m for m in (1, 2, 2.5, 4, 5, 8, 10, 20) if size * m >= top)


def nice_bytes(top):
    size = 1
    while size * 1024 <= top:
        size *= 1024
    return next((size * m for m in (1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024) if size * m >= top), top) or 1


def line(title, times, series, show, binary=False, limit=None):
    """series: {name: [value or None per time]}. show: number -> text. All series share one scale."""
    values = [v for points in series.values() for v in points if v is not None]
    if not values or len(times) < 2:
        return {"title": title, "svg": "", "rows": [], "points": ""}
    top = (nice_bytes if binary else nice)(max(max(values), 0))
    first, last = times[0], times[-1]
    x = lambda t: LEFT + (W - LEFT - RIGHT) * (t - first) / max(1, last - first)
    y = lambda v: TOP + (H - TOP - BOTTOM) * (1 - v / top)
    out = []
    for i in range(3):
        v = top * i / 2
        out.append('<line class="grid" x1="%d" x2="%d" y1="%.1f" y2="%.1f"/><text class="tick" x="%d" y="%.1f" text-anchor="end">%s</text>' % (LEFT, W - RIGHT, y(v), y(v), LEFT - 6, y(v) + 4, escape(show(v))))
    rows = []
    for n, (name, points) in enumerate(series.items()):
        path, pen, step = [], False, min((b - a for a, b in zip(times, times[1:])), default=1)
        before = None
        for t, v in zip(times, points):
            if v is None:
                continue
            pen = before is not None and t - before <= 2.5 * step       # a gap in the data stays a gap
            path.append("%s%.1f %.1f" % ("L" if pen else "M", x(t), y(v)))
            before = t
        out.append('<path class="s%d" d="%s"/>' % (min(n, SLOTS - 1) + 1, "".join(path)))
        known = [v for v in points if v is not None]
        if known:
            rows.append({"slot": min(n, SLOTS - 1) + 1, "name": name, "now": show(known[-1]), "average": show(sum(known) / len(known)), "highest": show(max(known))})
    summary = "%s. %s" % (title, "; ".join("%(name)s: now %(now)s, average %(average)s, highest %(highest)s" % r for r in rows))
    svg = ('<svg viewBox="0 0 %d %d" role="img" aria-label="%s" preserveAspectRatio="none">%s</svg>' % (W, H, escape(summary), "".join(out)))
    data = {"t": times, "x": [round(x(t), 1) for t in times], "w": W, "s": {k: [None if v is None else show(v) for v in p] for k, p in series.items()}}
    return {"title": title, "svg": Markup(svg), "rows": rows, "points": json.dumps(data, separators=(",", ":")), "first": first, "last": last}
