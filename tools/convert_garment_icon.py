"""Offline conversion of a Catalog SVG to a new 1-bit PNG."""

import argparse
import ctypes as C
from ctypes.util import find_library
import os
from pathlib import Path
import re
import tempfile
from xml.etree import ElementTree as ET

from PIL import Image


class Cairo:
    """Render the absolute M/L/Q/C/Z path subset used by the Catalog SVG masters."""

    def __init__(self):
        library = find_library("cairo")
        if library is None:
            raise RuntimeError("The offline converter requires libcairo")
        self.lib = C.CDLL(library)
        pointer, number, integer = C.c_void_p, C.c_double, C.c_int
        for name, out, args in (
            ("image_surface_create", pointer, (integer, integer, integer)),
            ("create", pointer, (pointer,)),
            ("scale", None, (pointer, number, number)),
            ("set_source_rgb", None, (pointer, number, number, number)),
            ("set_line_width", None, (pointer, number)),
            ("set_line_join", None, (pointer, integer)),
            ("set_line_cap", None, (pointer, integer)),
            ("move_to", None, (pointer, number, number)),
            ("line_to", None, (pointer, number, number)),
            ("curve_to", None, (pointer, number, number, number, number, number, number)),
            ("new_path", None, (pointer,)),
            ("close_path", None, (pointer,)),
            ("fill_preserve", None, (pointer,)),
            ("stroke", None, (pointer,)),
            ("surface_write_to_png", integer, (pointer, C.c_char_p)),
            ("destroy", None, (pointer,)),
            ("surface_destroy", None, (pointer,)),
            ("version_string", C.c_char_p, ()),
        ):
            method=getattr(self.lib, "cairo_" + name)
            method.restype=out
            method.argtypes=args
            setattr(self,name,method)

    def raster(self, group, side):
        surface = self.image_surface_create(0, side, side)
        ctx = self.create(surface)
        try:
            self.scale(ctx, side / 36, side / 36)
            self.set_line_join(ctx, 1)
            self.set_line_cap(ctx, 1)
            for path in group:
                self.new_path(ctx)
                tokens = iter(re.findall(r"[A-Za-z]|[-+]?(?:\d+(?:\.\d*)?|\.\d+)", path.attrib["d"]))
                for command in tokens:
                    if command in ("M","L"):
                        x, y = float(next(tokens)), float(next(tokens))
                        (self.move_to if command == "M" else self.line_to)(ctx, x, y)
                    elif command=="Q":
                        qx, qy, ex, ey = (float(next(tokens)) for _ in range(4))
                        self.curve_to(ctx, x + 2 * (qx - x) / 3, y + 2 * (qy - y) / 3,
                                      ex + 2 * (qx - ex) / 3, ey + 2 * (qy - ey) / 3, ex, ey)
                        x, y = ex, ey
                    elif command=="C":
                        v = tuple(float(next(tokens)) for _ in range(6))
                        self.curve_to(ctx, *v)
                        x, y = v[-2:]
                    else:
                        if command != "Z":
                            raise ValueError(f"Unsupported path command: {command}")
                        self.close_path(ctx)
                if path.get("fill", "white") == "white":
                    self.set_source_rgb(ctx, 1, 1, 1)
                    self.fill_preserve(ctx)
                self.set_source_rgb(ctx, 0, 0, 0)
                width = float(path.get("stroke-width", group.attrib["stroke-width"]))
                self.set_line_width(ctx, width)
                self.stroke(ctx)
            with tempfile.NamedTemporaryFile(suffix=".png") as temp:
                if self.surface_write_to_png(surface, os.fsencode(temp.name)) != 0:
                    raise RuntimeError("Cairo failed to write the intermediate PNG")
                with Image.open(temp.name) as raster:
                    return raster.convert("RGBA")
        finally:
            self.destroy(ctx)
            self.surface_destroy(surface)


def to_monochrome(raster, size):
    white = Image.new("RGBA", raster.size, "white")
    gray = Image.alpha_composite(white, raster).convert("L")
    return gray.resize((size, size), Image.Resampling.BOX).point([0] * 160 + [255] * 96, "1")


def validate_master(svg):
    namespace = "{http://www.w3.org/2000/svg}"
    root = ET.fromstring(svg)
    if root.tag != namespace + "svg" or root.attrib != {
        "width": "36", "height": "36", "viewBox": "0 0 36 36"
    } or len(root) != 1:
        raise ValueError("Expected a 36 × 36 Catalog SVG with one path group")
    group = root[0]
    group_style = {
        "fill": "white",
        "stroke": "black",
        "stroke-linecap": "round",
        "stroke-linejoin": "round",
    }
    if (group.tag != namespace + "g" or not len(group)
            or set(group.attrib) != group_style.keys() | {"stroke-width"}
            or any(group.get(k) != v for k, v in group_style.items())):
        raise ValueError("Unsupported Catalog SVG group style")
    for path in group:
        if (path.tag != namespace + "path" or len(path) or not path.get("d")
                or set(path.attrib) - {"d", "fill", "stroke-width"}
                or path.get("fill", "white") not in ("white", "none")):
            raise ValueError("Expected plain Catalog SVG paths")
    return group


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("svg", type=Path)
    parser.add_argument("size", type=int, choices=(36, 40, 56, 64))
    parser.add_argument("output", type=Path, help="New PNG path in a scratch directory")
    args = parser.parse_args()
    svg = args.svg.read_bytes()
    group = validate_master(svg)
    icon = to_monochrome(Cairo().raster(group, args.size * 8), args.size)
    with args.output.open("xb") as output:
        icon.save(output, format="PNG")


if __name__ == "__main__":
    main()
