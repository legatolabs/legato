from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from legato.desktops.env import Obs
from legato.desktops.visual_wait import wait_visual


def png(image):
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def compare(before, after, region=None):
    obs = Obs(png(after), *after.size)
    result = wait_visual(SimpleNamespace(observe=lambda: obs), png(before),
                         until="change", region=region, timeout_s=0)
    assert result.obs is obs
    return result.status


@pytest.mark.parametrize("region", [None, [1, 0, 2, 1]])
def test_opaque_rgba_matches_rgb_and_a_change_in_opacity_wakes(region):
    rgb = Image.new("RGB", (2, 1), "black")
    rgba = rgb.convert("RGBA")
    assert compare(rgb, rgba, region) == "unchanged"
    rgba.putpixel((1, 0), (0, 0, 0, 254))
    assert compare(rgb, rgba, region) == "changed"


def test_hidden_colors_compare_equal_but_partly_visible_colors_still_count():
    first = Image.new("RGBA", (2, 1), (10, 20, 30, 0))
    first.putpixel((1, 0), (80, 81, 82, 1))
    second = first.copy()
    second.putpixel((0, 0), (64, 100, 130, 0))
    assert compare(first, second) == "unchanged"
    second.putpixel((1, 0), (81, 81, 82, 1))
    assert compare(first, second) == "changed"


@pytest.mark.parametrize("mode", ["P", "RGB"])
def test_png_transparency_chunk_respected_even_without_an_alpha_band(mode):
    opaque = Image.new(mode, (2, 1))
    if mode == "P":
        opaque.putpalette([60, 70, 80, 100, 110, 120])
    transparent = opaque.copy()
    transparent.info["transparency"] = 0 if mode == "P" else (0, 0, 0)
    assert compare(opaque, transparent, [1, 0, 2, 1]) == "changed"
    assert compare(transparent, Image.new("RGBA", (2, 1), (70, 100, 8, 0))) == "unchanged"
