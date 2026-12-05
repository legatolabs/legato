"""The time the loop itself takes per step, apart from the model call and the desktop.

    python benchmarks/loop_overhead.py                     # the table (--profile adds a cProfile top list per case)
    python benchmarks/loop_overhead.py --profile --out benchmarks/results/loop-overhead/after.txt

Harness.run goes 30 steps against a model that answers at once (httpx's MockTransport behind the real
PolicyClient, so building and encoding each request counts) and a desktop that returns a new screenshot at once. The
screenshots are drawn like a real screen (wallpaper, menu bar, windows full of text, a photo-like panel), at 1440x900
and 2880x1800 (Retina): a flat PNG compresses far better than a real one and would hide the cost of encoding it.
Every time the fake model and the fake desktop spend is taken off, so what is left is the loop's own work.

It also times the per-screenshot image work of the MCP server (`to_image`) and of the Mac app's engine (the
thumbnail it saves each turn, and run.json, written again each turn).
"""
from __future__ import annotations

import argparse
import cProfile
import io
import json
import pstats
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFilter, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import legato  # noqa: E402
from legato.desktops.env import Env, Obs, png_size  # noqa: E402

WORDS = ("the quarterly report revenue total invoice customer region north south east west draft final review "
         "budget forecast meeting notes project status update shipped pending approved q1 q2 q3 q4 sales cost "
         "margin growth team owner due date priority high low medium open closed").split()
SIZES = [(1440, 900), (2880, 1800)]


def screen(w: int, h: int, seed: int) -> bytes:
    """A desktop-like screenshot: varied enough that PNG compresses it about as well as a real one."""
    rnd = random.Random(seed)
    s = w / 1440
    im = Image.new("RGB", (w, h))
    # wallpaper: a smooth gradient with grain, as a photo wallpaper has
    grad = Image.linear_gradient("L").resize((w, h)).convert("RGB")
    tint = Image.new("RGB", (w, h), (40, 90, 140))
    im = Image.blend(grad, tint, 0.6)
    noise = Image.effect_noise((w // 4, h // 4), 24).resize((w, h)).convert("RGB")
    im = Image.blend(im, noise, 0.15)
    d = ImageDraw.Draw(im)
    font = ImageFont.load_default(size=max(10, int(13 * s)))
    big = ImageFont.load_default(size=max(12, int(18 * s)))
    d.rectangle([0, 0, w, int(24 * s)], fill=(236, 236, 236))
    d.text((int(12 * s), int(4 * s)), "  File  Edit  View  Insert  Format  Tools  Window  Help", fill=(20, 20, 20),
           font=font)
    for k in range(3):                                  # windows
        x0, y0 = int((60 + 280 * k) * s), int((60 + 40 * k) * s)
        x1, y1 = x0 + int(760 * s), y0 + int(620 * s)
        d.rectangle([x0 + 6, y0 + 6, x1 + 6, y1 + 6], fill=(30, 30, 30))
        d.rectangle([x0, y0, x1, y1], fill=(252, 252, 250), outline=(180, 180, 180))
        d.rectangle([x0, y0, x1, y0 + int(28 * s)], fill=(225, 225, 228))
        for c, col in enumerate(((255, 95, 87), (254, 188, 46), (40, 200, 64))):
            cx = x0 + int((14 + 20 * c) * s)
            d.ellipse([cx, y0 + int(8 * s), cx + int(12 * s), y0 + int(20 * s)], fill=col)
        d.text((x0 + int(300 * s), y0 + int(6 * s)), f"Report {seed % 7 + k}.xlsx", fill=(40, 40, 40), font=font)
        y = y0 + int(40 * s)
        d.text((x0 + int(16 * s), y), " ".join(rnd.choice(WORDS) for _ in range(5)).title(), fill=(10, 10, 10),
               font=big)
        y += int(30 * s)
        while y < y1 - int(20 * s):                      # rows of a table: text and numbers
            for col in range(5):
                cx = x0 + int((16 + 148 * col) * s)
                text = rnd.choice(WORDS) if col == 0 else f"{rnd.randint(0, 99999):,}"
                d.text((cx, y), text, fill=(30, 30, 30) if col else (20, 60, 140), font=font)
            d.line([x0 + 8, y + int(19 * s), x1 - 8, y + int(19 * s)], fill=(230, 230, 230))
            y += int(22 * s)
    # a photo-like panel (an image in a document)
    px, py, pw, ph = int(1000 * s), int(520 * s), int(380 * s), int(300 * s)
    photo = Image.effect_noise((pw // 8, ph // 8), 60).resize((pw, ph), Image.BICUBIC).filter(ImageFilter.SMOOTH)
    im.paste(Image.merge("RGB", (photo, photo.rotate(180), photo.transpose(Image.FLIP_LEFT_RIGHT))), (px, py))
    d.polygon([(w // 2 + seed % 50, h // 2), (w // 2 + seed % 50, h // 2 + int(18 * s)),   # the pointer
               (w // 2 + seed % 50 + int(12 * s), h // 2 + int(13 * s))], fill=(0, 0, 0))
    buf = io.BytesIO()
    im.save(buf, "PNG")                                  # what a desktop's screenshot is: a full-compression PNG
    return buf.getvalue()


class FakeDesktop(Env):
    """Returns the next prepared screenshot at once; counts its own time so it can be taken off."""

    def __init__(self, frames: list[bytes]):
        super().__init__(lambda: b"")
        self.frames, self.i, self.spent = frames, 0, 0.0

    def observe(self) -> Obs:
        t = time.perf_counter()
        png = self.frames[self.i % len(self.frames)]
        self.i += 1
        w, h = png_size(png)
        self.last = {"obs_s": 0.0}
        self.spent += time.perf_counter() - t
        return Obs(png, w, h)

    def act(self, action, *, settle: bool = True) -> Obs:
        obs = self.observe()
        self.last = {"act_s": 0.0, "settle_s": 0.0, "obs_s": 0.0}
        return obs


class FakeModel:
    """An OpenAI-compatible model that answers at once: a click, then typing, then a click... never done."""

    def __init__(self):
        self.n, self.spent, self.bytes = 0, 0.0, 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        t = time.perf_counter()
        self.bytes += len(request.content)
        self.n += 1
        args = ({"action": "left_click", "coordinate": [100 + self.n % 700, 300]} if self.n % 2 else
                {"action": "type", "text": f"row {self.n}"})
        out = {"choices": [{"message": {"content": "", "tool_calls": [
            {"id": f"c{self.n}", "type": "function", "function": {"name": "computer", "arguments": json.dumps(args)}}]},
            "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 1000, "completion_tokens": 20}}
        r = httpx.Response(200, json=out)
        self.spent += time.perf_counter() - t
        return r


def harness(model: str, fake: FakeModel) -> legato.Harness:
    h = legato.Harness(model, "http://model.invalid/v1", "k")
    h.client.http = httpx.Client(transport=httpx.MockTransport(fake))
    return h


CASES = {"open model": "qwen/qwen3-vl-235b-a22b-instruct",       # screen-size JPEG, 0-1000 coordinates
         "claude": "anthropic/claude-sonnet-4.5"}                # scaled to Anthropic's 1280x800, pixels


def run_once(model: str, frames: list[bytes], steps: int, profile: cProfile.Profile | None = None) -> dict:
    fake, env = FakeModel(), FakeDesktop(frames)
    h = harness(model, fake)
    t = time.perf_counter()
    if profile:
        profile.enable()
    res = h.run("Fill in the quarterly table", env, max_steps=steps)
    if profile:
        profile.disable()
    wall = time.perf_counter() - t
    assert res.steps == steps, res.error
    return {"wall_s": wall, "loop_s": wall - fake.spent - env.spent, "request_mb": fake.bytes / 1e6 / steps}


def top(profile: cProfile.Profile, n: int = 25) -> str:
    out = io.StringIO()
    st = pstats.Stats(profile, stream=out).strip_dirs()
    st.sort_stats("tottime").print_stats(n)
    text = out.getvalue()
    return text[text.find("   ncalls"):].rstrip()


def per_image(fn, frames: list[bytes], reps: int) -> float:
    """Median ms of fn(png) over fresh screenshots."""
    times = []
    for i in range(reps):
        png = frames[i % len(frames)]
        t = time.perf_counter()
        fn(png)
        times.append(time.perf_counter() - t)
    return statistics.median(times) * 1000


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--steps", type=int, default=30)
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--profile", action="store_true", help="add a cProfile top list per case")
    ap.add_argument("--out", help="also write the report here")
    a = ap.parse_args()
    lines = []

    def say(s: str = "") -> None:
        print(s, flush=True)
        lines.append(s)

    frames = {}
    n = a.steps + 2                                     # a new screen every step, as a real run has
    for w, h in SIZES:
        frames[(w, h)] = [screen(w, h, seed) for seed in range(n)]
        kb = statistics.median(len(f) for f in frames[(w, h)]) / 1000
        say(f"screenshots {w}x{h}: {n} distinct frames, median PNG {kb:.0f} KB")
    say(f"python {sys.version.split()[0]}, Pillow {Image.__version__}, {a.steps} steps, median of {a.repeats} runs")
    say()
    say("Harness.run, per step, with the model and desktop time taken off")
    say(f"{'case':<12} {'screen':<10} {'loop ms/step':>13} {'request MB/step':>16}")
    profiles = {}
    for name, model in CASES.items():
        for size in SIZES:
            runs = [run_once(model, frames[size], a.steps) for _ in range(a.repeats)]
            ms = statistics.median(r["loop_s"] for r in runs) / a.steps * 1000
            say(f"{name:<12} {size[0]}x{size[1]:<5} {ms:>13.1f} {runs[0]['request_mb']:>16.2f}")
            if a.profile:
                p = cProfile.Profile()
                run_once(model, frames[size], a.steps, p)
                profiles[(name, size)] = top(p)
    say()
    say("Per screenshot, median ms")
    from legato import mcp_server
    from legato.app_engine.run import _jpeg
    tmp = Path(tempfile.mkdtemp())
    for size in SIZES:
        f = frames[size]
        mcp = per_image(lambda png: mcp_server.to_image(png, "jpeg", desktop={}).to_image_content(), f, 12)
        thumb = per_image(lambda png: _jpeg(png, tmp / "t.jpg"), f, 12)
        h = harness(CASES["open model"], FakeModel())
        ep = h.begin("t", f[-1])
        shot = getattr(h, "_shot", h._png)

        def turn(png: bytes) -> None:          # what Run does with each turn's screen: its thumbnail, then feed()
            _jpeg(png, tmp / "t.jpg")
            h._image_url(shot(ep, png))
        both = per_image(turn, f, 12)
        say(f"{size[0]}x{size[1]:<5} MCP to_image + ImageContent {mcp:6.1f}   app engine: turn thumbnail {thumb:6.1f}, "
            f"thumbnail and the model's image {both:6.1f}")
    record = {"turns": [{"turn": i, "text": "x" * 400, "actions": ["click (1, 2)"] * 3, "shot": f"turn-{i:03d}.jpg",
                         "timing": {"model_s": 1.23, "act_s": 0.1}} for i in range(a.steps)]}
    t = time.perf_counter()
    for _ in range(20):
        (tmp / "run.json").write_text(json.dumps(record, indent=1))
    say(f"app engine run.json at turn {a.steps}: {(time.perf_counter() - t) / 20 * 1000:.2f} ms")
    if a.profile:
        for (name, size), text in profiles.items():
            say()
            say(f"cProfile, {name} {size[0]}x{size[1]}, {a.steps} steps, by own time")
            say(text)
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
