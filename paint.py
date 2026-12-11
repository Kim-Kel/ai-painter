#!/usr/bin/env python3
"""ai-painter: a brush-only drawing bench for AI agents.

An agent draws the way a person does: one pen stroke at a time, with a round or
square brush, pen pressure and an eraser, inside a fixed budget of touches.
Run with no arguments for the command summary; GUIDE.md holds the working rules.
"""
import glob
import json
import math
import os
import re
import subprocess
import sys
import time

try:
    import numpy as np
    from PIL import Image, ImageDraw
except ImportError as _e:  # keep the failure a one-line, actionable message
    sys.exit("err missing dependency (%s). Run: python -m pip install pillow numpy" % _e.name)

HELP = """ai-painter - brush-only drawing bench for AI agents (needs: pillow numpy)

  paint.py new OUTDIR NAME MODEL [-t TOUCHES] [-e EVERY] [-s WxH] [-b RRGGBB]
                                 [--join] [--no-open] [-f]
      start a picture in OUTDIR. Prints SESSION = OUTDIR/NAME.MODEL
      -t  touch limit, 0 = none (0)       -e  touches per step (5)
      -s  canvas size (1024x1024)         -b  background colour (ffffff)
      --join     use the session if it already exists (shared picture)
      --no-open  `done` will not open the finished picture
      -f         wipe an existing session and start over
  paint.py SESSION[@WORKER] "op; op; ..."
      run ops. On a shared picture each agent adds its own @WORKER id (letters/digits)
      and gets its own brush, eraser and view file.

ops (separate with ';'):
  b [sh=c|s] [sz=PX] [col=RRGGBB] [h=0..1] [op=0..1] [pm=s|o|b]   select brush, set params
  e [sh=c|s] [sz=PX] [h=0..1] [op=0..1] [pm=s|o|b]     select eraser (restores background)
  s P [P ...]    straight stroke through 1-10 points; one point = a dab      (1 touch)
  c P P P ...    smooth curve through up to 10 points; first==last closes it (1 touch)
                 P = x,y or x,y,PRESSURE (0..1). Pressure is optional per point: points
                 without it are interpolated; a stroke with none is full pressure.
  v [x0,y0,x1,y1] [g=STEP] [m=MAXSIDE]   write a view PNG of the canvas or of a region;
                 g = labelled grid every STEP canvas px; m = long side in px (512)
  pick x,y [x,y ...]   print the colour at each point
  save           save a step now
  done           finish: save the final step and open the finished picture
  info           print canvas, touch and step counts, tool settings

sh: c circle, s square.  sz: diameter / side in px.  h: hardness.  op: opacity.
pm: what pressure drives - s size (default), o opacity, b both.

touch = one stroke drawn (each s or c op). The touch limit counts these.
step  = one saved progress image. Every EVERY touches the canvas is saved as
        OUTDIR/NAME.MODEL.####.jpg, where #### is the step number (0001, 0002, ...)."""

MAX_PTS = 10
DEF_BRUSH = {"sh": "c", "sz": 20.0, "col": "000000", "h": 1.0, "op": 1.0, "pm": "s"}
DEF_ERASER = {"sh": "c", "sz": 40.0, "h": 1.0, "op": 1.0, "pm": "s"}
_RESAMPLE = getattr(Image, "Resampling", Image)


class PaintError(Exception):
    """User-facing error: bad op, bad value, missing session, budget exceeded."""


# ---------------------------------------------------------------- parsing

def parse_color(s):
    """'ff8800' (optionally '#ff8800') -> (r, g, b). Six hex digits, nothing else."""
    s = str(s).strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", s):
        raise PaintError("bad colour '%s' (use 6 hex digits, e.g. ff8800)" % s)
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


def _num(s, what, lo=None, hi=None):
    try:
        v = float(s)
    except (TypeError, ValueError):
        raise PaintError("%s: '%s' is not a number" % (what, s)) from None
    if not math.isfinite(v) or (lo is not None and v < lo) or (hi is not None and v > hi):
        raise PaintError("%s=%s out of range %s..%s" % (what, s, lo, hi))
    return v


def _tool_params(kv, eraser):
    out = {}
    for k, v in kv.items():
        if k == "sh":
            c = str(v)[:1].lower()
            if c not in ("c", "s"):
                raise PaintError("sh must be c (circle) or s (square)")
            out["sh"] = c
        elif k == "pm":
            c = str(v)[:1].lower()
            if c not in ("s", "o", "b"):
                raise PaintError("pm must be s (size), o (opacity) or b (both)")
            out["pm"] = c
        elif k == "sz":
            out["sz"] = _num(v, "sz", 0.5, 4096)
        elif k == "h":
            out["h"] = _num(v, "h", 0, 1)
        elif k == "op":
            out["op"] = _num(v, "op", 0, 1)
        elif k == "col" and not eraser:
            out["col"] = "%02x%02x%02x" % parse_color(v)
        else:
            raise PaintError("unknown %s param '%s'" % ("eraser" if eraser else "brush", k))
    return out


def _split(args):
    pos, kv = [], {}
    for a in args:
        if "=" in a:
            k, v = a.split("=", 1)
            kv[k.lower()] = v
        else:
            pos.append(a)
    return pos, kv


def _coords(tok, n):
    parts = tok.split(",")
    if len(parts) != n:
        raise PaintError("'%s' should be %d comma-separated numbers" % (tok, n))
    return tuple(_num(p, "coordinate", -1e6, 1e6) for p in parts)


def _point(tok):
    """'x,y' or 'x,y,pressure' -> (x, y, pressure or None)."""
    parts = tok.split(",")
    if len(parts) not in (2, 3):
        raise PaintError("'%s' should be x,y or x,y,pressure" % tok)
    x, y = (_num(p, "coordinate", -1e6, 1e6) for p in parts[:2])
    return x, y, (_num(parts[2], "pressure", 0, 1) if len(parts) == 3 else None)


def compile_ops(text):
    """Parse a whole batch up front so a bad op aborts before anything is painted."""
    ops = []
    for i, raw in enumerate((r.strip() for r in re.split(r"[;\r\n]+", text)), 1):
        if not raw:
            continue
        tok = raw.split()
        cmd, (pos, kv) = tok[0].lower(), _split(tok[1:])
        try:
            if cmd in ("b", "e"):
                if pos:
                    raise PaintError("params must be key=value")
                ops.append(("tool", cmd, _tool_params(kv, cmd == "e")))
            elif cmd in ("s", "c"):
                if kv or not pos:
                    raise PaintError("needs points only (x,y or x,y,pressure)")
                if len(pos) > MAX_PTS:
                    raise PaintError("a stroke takes at most %d points, got %d" % (MAX_PTS, len(pos)))
                ops.append(("stroke", [_point(p) for p in pos], cmd == "c"))
            elif cmd == "v":
                if len(pos) > 1 or set(kv) - {"g", "m"}:
                    raise PaintError("usage: v [x0,y0,x1,y1] [g=STEP] [m=MAXSIDE]")
                box = _coords(pos[0], 4) if pos else None
                ops.append(("view", box, _num(kv.get("g", 0), "g", 0, 1e5),
                            int(_num(kv.get("m", 512), "m", 16, 4096))))
            elif cmd == "pick":
                if kv or not pos:
                    raise PaintError("usage: pick x,y [x,y ...]")
                ops.append(("pick", [_coords(p, 2) for p in pos]))
            elif cmd in ("save", "done", "info"):
                if pos or kv:
                    raise PaintError("takes no arguments")
                ops.append((cmd,))
            else:
                raise PaintError("unknown op (b e s c v pick save done info)")
        except PaintError as e:
            raise PaintError("op %d '%s': %s - nothing applied" % (i, raw, e)) from None
    return ops


# --------------------------------------------------------------- geometry

def _fill_pressure(pts):
    """Give every point a pressure: 1 if none was set, else interpolate along the path."""
    ps = [p[2] for p in pts]
    known = [i for i, p in enumerate(ps) if p is not None]
    if not known:
        return [(x, y, 1.0) for x, y, _ in pts]
    cum = [0.0]
    for a, b in zip(pts, pts[1:]):
        cum.append(cum[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    out = []
    for i, (x, y, p) in enumerate(pts):
        if p is None:
            lo = max((k for k in known if k < i), default=None)
            hi = min((k for k in known if k > i), default=None)
            if lo is None:
                p = ps[hi]
            elif hi is None:
                p = ps[lo]
            else:
                span = cum[hi] - cum[lo]
                p = ps[lo] + (ps[hi] - ps[lo]) * ((cum[i] - cum[lo]) / span if span > 0 else 0.0)
        out.append((x, y, p))
    return out


def _smooth(pts, step):
    """Centripetal Catmull-Rom through (x, y, pressure) points, sampled every ~`step` px."""
    P = [np.array(p[:2], dtype=float) for p in pts]
    pr = [p[2] for p in pts]
    n = len(P)
    if n < 3:
        return pts
    if n > 3 and pts[0][:2] == pts[-1][:2]:  # closed loop: wrap the neighbours
        m = n - 1
        spans = m

        def get(i):
            return P[i % m]

        def pres(i):
            return pr[i % m]
    else:
        ext = [2 * P[0] - P[1]] + P + [2 * P[-1] - P[-2]]
        spans = n - 1

        def get(i):
            return ext[i + 1]

        def pres(i):
            return pr[i]

    out = [pts[0]]
    for i in range(spans):
        p0, p1, p2, p3 = get(i - 1), get(i), get(i + 1), get(i + 2)
        pa, pb = pres(i), pres(i + 1)
        t0 = 0.0
        t1 = t0 + max(math.sqrt(np.linalg.norm(p1 - p0)), 1e-6)
        t2 = t1 + max(math.sqrt(np.linalg.norm(p2 - p1)), 1e-6)
        t3 = t2 + max(math.sqrt(np.linalg.norm(p3 - p2)), 1e-6)
        k = int(min(64, max(2, math.ceil(np.linalg.norm(p2 - p1) / step))))
        for t in np.linspace(t1, t2, k + 1)[1:]:
            a1 = (t1 - t) / (t1 - t0) * p0 + (t - t0) / (t1 - t0) * p1
            a2 = (t2 - t) / (t2 - t1) * p1 + (t - t1) / (t2 - t1) * p2
            a3 = (t3 - t) / (t3 - t2) * p2 + (t - t2) / (t3 - t2) * p3
            b1 = (t2 - t) / (t2 - t0) * a1 + (t - t0) / (t2 - t0) * a2
            b2 = (t3 - t) / (t3 - t1) * a2 + (t - t1) / (t3 - t1) * a3
            q = (t2 - t) / (t2 - t1) * b1 + (t - t1) / (t2 - t1) * b2
            out.append((float(q[0]), float(q[1]), pa + (pb - pa) * float((t - t1) / (t2 - t1))))
    return out


def _seg_dist(X, Y, ax, ay, bx, by, square):
    """Distance from pixel centres to segment a-b and the parameter t of the nearest point.

    Euclidean for the circle brush, Chebyshev for the (axis-aligned) square brush.
    """
    u, v = X - ax, Y - ay
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return (np.maximum(np.abs(u), np.abs(v)) if square else np.hypot(u, v)), 0.0
    if not square:
        t = np.clip((u * dx + v * dy) / (dx * dx + dy * dy), 0, 1)
        return np.hypot(u - t * dx, v - t * dy), t
    best_d = np.maximum(np.abs(u), np.abs(v))  # t = 0
    best_t = np.zeros_like(best_d)
    # max(|u-t*dx|, |v-t*dy|) is convex piecewise-linear in t: its minimum sits at an
    # endpoint or at a kink, so trying every kink finds it exactly.
    cands = [1.0] + [np.clip(num / den, 0, 1) for num, den in
                     ((u, dx), (v, dy), (u - v, dx - dy), (u + v, dx + dy)) if den != 0]
    for t in cands:
        d = np.maximum(np.abs(u - t * dx), np.abs(v - t * dy))
        closer = d < best_d
        best_t = np.where(closer, t, best_t)
        best_d = np.where(closer, d, best_d)
    return best_d, best_t


def _stroke_mask(path, r0, hard, square, pm, W, H):
    """Coverage of one stroke as (x0, y0, alpha[h, w]) or None when it misses the canvas.

    path holds (x, y, pressure). Coverage is the max along the path, so a stroke never
    builds up on itself. Pressure scales the radius and/or the opacity along the stroke.
    """
    size_p, op_p = pm in ("s", "b"), pm in ("o", "b")
    pad0 = r0 + 1.5
    xs, ys = [p[0] for p in path], [p[1] for p in path]
    x0, x1 = max(0, int(math.floor(min(xs) - pad0))), min(W, int(math.ceil(max(xs) + pad0)) + 1)
    y0, y1 = max(0, int(math.floor(min(ys) - pad0))), min(H, int(math.ceil(max(ys) + pad0)) + 1)
    if x0 >= x1 or y0 >= y1:
        return None
    A = np.zeros((y1 - y0, x1 - x0), dtype=np.float32)
    if op_p:  # pressure-driven opacity is taken from the nearest point of the path
        D = np.full(A.shape, np.inf, dtype=np.float32)
        O = np.zeros(A.shape, dtype=np.float32)
    chunk = max(64.0, 4 * r0)  # split long segments so diagonal ones stay cheap
    segs = list(zip(path, path[1:])) or [(path[0], path[0])]
    for (ax, ay, pa), (bx, by, pb) in segs:
        n = max(1, int(math.ceil(math.hypot(bx - ax, by - ay) / chunk)))
        for j in range(n):
            f0, f1 = j / n, (j + 1) / n
            px, py, qx, qy = ax + (bx - ax) * f0, ay + (by - ay) * f0, ax + (bx - ax) * f1, ay + (by - ay) * f1
            p0, p1 = pa + (pb - pa) * f0, pa + (pb - pa) * f1
            ra, rb = (r0 * p0, r0 * p1) if size_p else (r0, r0)
            oa, ob = (p0, p1) if op_p else (1.0, 1.0)
            if max(ra, rb) <= 0 or max(oa, ob) <= 0:
                continue
            pad = max(ra, rb) + 1.5
            sx0 = max(x0, int(math.floor(min(px, qx) - pad)))
            sx1 = min(x1, int(math.ceil(max(px, qx) + pad)) + 1)
            sy0 = max(y0, int(math.floor(min(py, qy) - pad)))
            sy1 = min(y1, int(math.ceil(max(py, qy) + pad)) + 1)
            if sx0 >= sx1 or sy0 >= sy1:
                continue
            X = np.arange(sx0, sx1, dtype=np.float32)[None, :] + 0.5
            Y = np.arange(sy0, sy1, dtype=np.float32)[:, None] + 0.5
            d, t = _seg_dist(X, Y, px, py, qx, qy, square)
            r = ra if ra == rb else ra + (rb - ra) * t
            ramp = np.maximum(r * (1.0 - hard), 1.0)  # falloff width; 1px = plain anti-aliasing
            a = np.clip((r + 0.5 - d) / ramp, 0.0, 1.0)
            a = np.where(ramp > 1.0, a * a * (3.0 - 2.0 * a), a)
            if min(ra, rb) < 0.5:  # thinner than a pixel: fade out instead of staying 1px wide
                a = a * np.minimum(1.0, 2.0 * r)
            sl = (slice(sy0 - y0, sy1 - y0), slice(sx0 - x0, sx1 - x0))
            np.maximum(A[sl], a, out=A[sl], casting="unsafe")
            if op_p:
                closer = d < D[sl]
                O[sl] = np.where(closer, oa + (ob - oa) * t, O[sl])
                D[sl] = np.where(closer, d, D[sl])
    if op_p:
        A *= O
    return x0, y0, A


# ---------------------------------------------------------------- session

def _safe(s, what):
    s = re.sub(r'[\\/:*?"<>|@\s]+', "_", str(s).strip()).strip("._")
    if not s:
        raise PaintError("%s is empty" % what)
    return s


def _fwd(p):
    return p.replace("\\", "/")


def _split_session(arg):
    """'OUTDIR/NAME.MODEL@WORKER' -> ('OUTDIR/NAME.MODEL', 'WORKER'); the worker is optional."""
    s = _fwd(str(arg)).rstrip("/")
    i = s.rfind("/") + 1
    if "@" not in s[i:]:
        return s, ""
    name, worker = s[i:].rsplit("@", 1)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", worker):
        raise PaintError("worker id must be 1-16 letters, digits, _ or -")
    return s[:i] + name, worker


def _replace(tmp, dst):
    """os.replace that waits out a scanner or viewer briefly holding dst open (Windows)."""
    for attempt in range(40):
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.025)


class _Lock:
    """Cross-process lock on one session, so several agents can paint the same picture."""

    STALE, WAIT = 60.0, 90.0  # seconds: break a crashed holder's lock / give up waiting

    def __init__(self, wd):
        self.path = os.path.join(wd, "lock")

    def __enter__(self):
        deadline = time.time() + self.WAIT
        while True:
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return self
            except (FileExistsError, PermissionError):
                try:
                    if time.time() - os.path.getmtime(self.path) > self.STALE:
                        os.remove(self.path)
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    raise PaintError("session is busy: another agent has held it too long") from None
                time.sleep(0.03)

    def __exit__(self, *exc):
        try:
            os.remove(self.path)
        except OSError:
            pass


def _open_file(path):
    """Open a file with the desktop's default application; silently skip if there is none."""
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    try:
        if os.name == "nt":
            os.startfile(os.path.abspath(path))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path], **kw)
        else:
            subprocess.Popen(["xdg-open", path], start_new_session=True, **kw)
    except (OSError, AttributeError):
        pass


def _load_state(wd):
    """Read state.json, upgrading a session made by an earlier version of this tool."""
    with open(os.path.join(wd, "state.json"), encoding="utf-8") as f:
        st = json.load(f)
    if "steps" not in st:
        st["steps"] = st.pop("frames", 0)
    st.setdefault("limit", 0)
    st.setdefault("done", False)
    if "open" not in st:
        st["open"] = bool(st.pop("ui", True))
    if "workers" not in st:  # tools used to be global: they become the unnamed worker's
        st["workers"] = {"": {"tool": st.pop("tool", "b"),
                              "brush": dict(DEF_BRUSH, **st.pop("brush", {})),
                              "eraser": dict(DEF_ERASER, **st.pop("eraser", {})),
                              "touches": st["touches"]}}
    return st


class Painter:
    """One loaded session. Hold the session's _Lock for as long as this object lives."""

    def __init__(self, session, worker=""):
        self.p, self.wd, self.wk = session, session + ".work", worker
        try:
            self.st = _load_state(self.wd)
            self.a = np.array(Image.open(os.path.join(self.wd, "canvas.png")).convert("RGB"))
        except OSError:
            raise PaintError("no session '%s' (start one: paint.py new OUTDIR NAME MODEL)"
                             % self.p) from None
        self.t = self.st["workers"].setdefault(worker, {
            "tool": "b", "brush": dict(DEF_BRUSH), "eraser": dict(DEF_ERASER), "touches": 0})
        self.dirty = False
        self._log = []

    @staticmethod
    def create(outdir, name, model, size, bg, every, limit, force, join, auto_open):
        """Create a session (or join one). Returns (session, state, joined)."""
        name, model = _safe(name, "NAME"), _safe(model, "MODEL")
        w, h = size
        if not (16 <= w <= 8192 and 16 <= h <= 8192):
            raise PaintError("canvas size must be 16..8192 px per side")
        if every < 0 or limit < 0:
            raise PaintError("EVERY and TOUCHES must be >= 0")
        rgb = parse_color(bg)
        p = _fwd(os.path.join(str(outdir), "%s.%s" % (name, model)))
        wd = p + ".work"
        os.makedirs(wd, exist_ok=True)
        with _Lock(wd):
            state_path = os.path.join(wd, "state.json")
            if os.path.exists(state_path) and not force:
                if not join:
                    raise PaintError("session '%s' already exists (--join to share it, "
                                     "-f to wipe it and start over)" % p)
                return p, _load_state(wd), True
            for old in glob.glob(glob.escape(p) + ".[0-9][0-9][0-9][0-9].jpg"):
                os.remove(old)
            for old in glob.glob(os.path.join(glob.escape(wd), "*")):
                if os.path.basename(old) != "lock":
                    os.remove(old)
            st = {"name": name, "model": model, "w": w, "h": h, "bg": "%02x%02x%02x" % rgb,
                  "every": every, "limit": limit, "touches": 0, "steps": 0, "saved_at": -1,
                  "done": False, "open": bool(auto_open), "workers": {}}
            canvas = np.empty((h, w, 3), dtype=np.uint8)
            canvas[:] = rgb
            Image.fromarray(canvas).save(os.path.join(wd, "canvas.png"), compress_level=1)
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump(st, f)
        return p, st, False

    # -- tools

    def _set_tool(self, tool, params):
        self.t["tool"] = tool
        self.t["brush" if tool == "b" else "eraser"].update(params)
        self._log.append(" ".join([tool] + ["%s=%s" % (k, ("%g" % v) if isinstance(v, float) else v)
                                           for k, v in params.items()]))

    # -- painting

    def stroke(self, pts, smooth=False):
        """One touch with the active tool. Returns the step image path if it completed a step."""
        self.st["done"] = False  # painting again after `done` reopens the picture
        erasing = self.t["tool"] == "e"
        t = self.t["eraser" if erasing else "brush"]
        col = parse_color(self.st["bg"] if erasing else t["col"])
        full = _fill_pressure(pts)
        path = [full[0]] + [q for p, q in zip(full, full[1:]) if q[:2] != p[:2]]
        if smooth:
            path = _smooth(path, min(8.0, max(2.0, t["sz"] * 0.15)))
        H, W = self.a.shape[:2]
        mask = _stroke_mask(path, t["sz"] / 2.0, t["h"], t["sh"] == "s", t.get("pm", "s"), W, H)
        if mask is not None:
            x0, y0, alpha = mask
            h, w = alpha.shape
            region = self.a[y0:y0 + h, x0:x0 + w].astype(np.float32)
            region += (np.array(col, dtype=np.float32) - region) * (alpha * t["op"])[..., None]
            self.a[y0:y0 + h, x0:x0 + w] = np.rint(region).astype(np.uint8)
            self.dirty = True
        self._log.append(("c " if smooth else "s ") + " ".join(
            ("%g,%g" % p[:2]) if p[2] is None else ("%g,%g,%g" % p) for p in pts))
        self.st["touches"] += 1
        self.t["touches"] += 1
        if self.st["every"] and self.st["touches"] % self.st["every"] == 0:
            return self.save()
        return None

    # -- output

    def save(self):
        """Save the whole canvas as the next step, NAME.MODEL.####.jpg; returns its path.

        #### is the step number, never the touch count.
        """
        if self.st["steps"] and self.st["saved_at"] == self.st["touches"]:
            return "%s.%04d.jpg" % (self.p, self.st["steps"])  # no touch since the last step
        self.st["steps"] += 1
        self.st["saved_at"] = self.st["touches"]
        out = "%s.%04d.jpg" % (self.p, self.st["steps"])
        Image.fromarray(self.a).save(out, quality=95)
        return out

    def done(self):
        """Finish: save the final step and open the finished picture."""
        path = self.save()
        self.st["done"] = True
        if self.st.get("open", True) and not os.environ.get("AIPAINT_NOOPEN"):
            _open_file(path)
        return path

    def view(self, box=None, grid=0, m=512):
        """Render the canvas (or box x0,y0,x1,y1) to a PNG; returns (path, (w, h), box, scale)."""
        H, W = self.a.shape[:2]
        if box:
            x0, y0 = max(0, int(math.floor(box[0]))), max(0, int(math.floor(box[1])))
            x1, y1 = min(W, int(math.ceil(box[2]))), min(H, int(math.ceil(box[3])))
            if x0 >= x1 or y0 >= y1:
                raise PaintError("view box is empty or outside the %dx%d canvas" % (W, H))
        else:
            x0, y0, x1, y1 = 0, 0, W, H
        bw, bh = x1 - x0, y1 - y0
        sc = min(float(m) / max(bw, bh), 8.0)
        vw, vh = max(1, int(round(bw * sc))), max(1, int(round(bh * sc)))
        img = Image.fromarray(self.a[y0:y1, x0:x1])
        if (vw, vh) != (bw, bh):
            img = img.resize((vw, vh), _RESAMPLE.LANCZOS if sc < 1 else _RESAMPLE.BICUBIC)
        if grid:
            img = _draw_grid(img, x0, y0, x1, y1, bw, bh, grid)
        path = "%s/view%s.png" % (self.wd, "." + self.wk if self.wk else "")
        img.save(path)
        return path, (vw, vh), (x0, y0, x1, y1), sc

    def pick(self, pts):
        H, W = self.a.shape[:2]
        out = []
        for x, y in pts:
            if not (0 <= x < W and 0 <= y < H):
                raise PaintError("pick %g,%g is outside the %dx%d canvas" % (x, y, W, H))
            out.append("%g,%g=%02x%02x%02x" % ((x, y) + tuple(int(c) for c in self.a[int(y), int(x)])))
        return "pick " + " ".join(out)

    def budget(self):
        s = self.st
        return "touches=%d/%d" % (s["touches"], s["limit"]) if s["limit"] else "touches=%d" % s["touches"]

    def info(self):
        s, b, e = self.st, self.t["brush"], self.t["eraser"]
        on_b, on_e = ("*", "") if self.t["tool"] == "b" else ("", "*")
        line = ("%dx%d bg=%s %s steps=%d every=%d | b%s sh=%s sz=%g col=%s h=%g op=%g pm=%s"
                " | e%s sh=%s sz=%g h=%g op=%g pm=%s"
                % (s["w"], s["h"], s["bg"], self.budget(), s["steps"], s["every"],
                   on_b, b["sh"], b["sz"], b["col"], b["h"], b["op"], b.get("pm", "s"),
                   on_e, e["sh"], e["sz"], e["h"], e["op"], e.get("pm", "s")))
        if len(s["workers"]) > 1:
            line += " | workers " + " ".join("%s:%d" % (k or "-", v["touches"])
                                             for k, v in sorted(s["workers"].items()))
        return line + (" | done" if s["done"] else "")

    def commit(self):
        """Persist canvas, state and the op log."""
        if self.dirty:
            tmp = os.path.join(self.wd, "canvas.tmp")
            Image.fromarray(self.a).save(tmp, format="PNG", compress_level=1)
            _replace(tmp, os.path.join(self.wd, "canvas.png"))
            self.dirty = False
        tmp = os.path.join(self.wd, "state.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.st, f)
        _replace(tmp, os.path.join(self.wd, "state.json"))
        if self._log:
            tag = "@%s " % self.wk if self.wk else ""
            with open(os.path.join(self.wd, "ops.log"), "a", encoding="utf-8") as f:
                f.write("".join("%s%s\n" % (tag, line) for line in self._log))
            self._log = []

    def run(self, text):
        """Run a batch of ops (see HELP); returns the output lines."""
        ops = compile_ops(text)
        strokes = sum(1 for op in ops if op[0] == "stroke")
        limit, used = self.st["limit"], self.st["touches"]
        if limit and used + strokes > limit:
            raise PaintError("touch limit: %d of %d left, this batch has %d strokes - nothing applied"
                             % (limit - used, limit, strokes))
        out, frame = [], None
        try:
            for op in ops:
                if op[0] == "tool":
                    self._set_tool(op[1], op[2])
                elif op[0] == "stroke":
                    frame = self.stroke(op[1], op[2]) or frame
                elif op[0] == "view":
                    path, (vw, vh), box, sc = self.view(op[1], op[2], op[3])
                    out.append("view %s %dx%d box=%d,%d,%d,%d scale=%.3g" % ((path, vw, vh) + box + (sc,)))
                elif op[0] == "pick":
                    out.append(self.pick(op[1]))
                elif op[0] == "save":
                    frame = self.save()
                    out.append("saved %s" % frame)
                elif op[0] == "done":
                    frame = self.done()
                    out.append("done %s" % frame)
                elif op[0] == "info":
                    out.append(self.info())
        finally:
            self.commit()
        tail = "ok %s steps=%d" % (self.budget(), self.st["steps"])
        out.append(tail + (" last=%s" % os.path.basename(frame) if frame else ""))
        return out


def _draw_grid(img, x0, y0, x1, y1, bw, bh, step):
    """Overlay dashed black/white grid lines labelled in canvas coordinates."""
    arr = np.array(img)
    vh, vw = arr.shape[:2]
    sx, sy = vw / float(bw), vh / float(bh)
    dash_x = ((np.arange(vw) // 4) % 2 * 255).astype(np.uint8)[:, None]
    dash_y = ((np.arange(vh) // 4) % 2 * 255).astype(np.uint8)[:, None]
    xs = [g for g in np.arange(math.ceil(x0 / step) * step, x1, step) if g > x0]
    ys = [g for g in np.arange(math.ceil(y0 / step) * step, y1, step) if g > y0]
    for g in xs:
        px = int(round((g - x0) * sx))
        if 0 <= px < vw:
            arr[:, px] = dash_y
    for g in ys:
        py = int(round((g - y0) * sy))
        if 0 <= py < vh:
            arr[py, :] = dash_x
    img = Image.fromarray(arr)
    draw = ImageDraw.Draw(img)

    def label(x, y, text):
        try:
            l, t, r, b = draw.textbbox((x, y), text)
        except AttributeError:  # very old Pillow
            l, t, r, b = x, y, x + 6 * len(text), y + 11
        draw.rectangle((l - 1, t - 1, r + 1, b + 1), fill=(0, 0, 0))
        draw.text((x, y), text, fill=(255, 255, 255))

    kx = max(1, int(math.ceil(34.0 / (step * sx))))  # skip labels that would collide
    ky = max(1, int(math.ceil(16.0 / (step * sy))))
    for i, g in enumerate(xs):
        if i % kx == 0:
            label(int(round((g - x0) * sx)) + 3, 2, "%g" % g)
    for i, g in enumerate(ys):
        if i % ky == 0:
            label(2, int(round((g - y0) * sy)) + 3, "%g" % g)
    return img


# -------------------------------------------------------------------- cli

def _cli_new(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="paint.py new")
    ap.add_argument("outdir")
    ap.add_argument("name")
    ap.add_argument("model")
    ap.add_argument("-t", "--touches", type=int, default=0)
    ap.add_argument("-e", "--every", type=int, default=5)
    ap.add_argument("-s", "--size", default="1024x1024")
    ap.add_argument("-b", "--bg", default="ffffff")
    ap.add_argument("--join", action="store_true")
    ap.add_argument("--no-open", action="store_true")
    ap.add_argument("-f", "--force", action="store_true")
    a = ap.parse_args(argv)
    m = re.fullmatch(r"(\d+)(?:[xX,](\d+))?", a.size)
    if not m:
        raise PaintError("size must look like 1024x768")
    size = (int(m.group(1)), int(m.group(2) or m.group(1)))
    p, st, joined = Painter.create(a.outdir, a.name, a.model, size, a.bg, a.every, a.touches,
                                   a.force, a.join, not a.no_open)
    budget = "touches=%d/%d" % (st["touches"], st["limit"]) if st["limit"] else "touches=%d" % st["touches"]
    return ["ok session=%s %dx%d bg=%s every=%d %s%s"
            % (p, st["w"], st["h"], st["bg"], st["every"], budget, " (joined)" if joined else "")]


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(HELP)
        return 0
    try:
        if argv[0] == "new":
            lines = _cli_new(argv[1:])
        else:
            session, worker = _split_session(argv[0])
            text = " ".join(argv[1:]).replace("﻿", "")
            if not text.strip():
                raise PaintError("no ops given (run paint.py with no arguments for help)")
            if not os.path.exists(session + ".work/state.json"):
                raise PaintError("no session '%s' (start one: paint.py new OUTDIR NAME MODEL)" % session)
            with _Lock(session + ".work"):
                lines = Painter(session, worker).run(text)
    except PaintError as e:
        print("err %s" % e)
        return 2
    except OSError as e:
        print("err %s" % e)
        return 2
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
