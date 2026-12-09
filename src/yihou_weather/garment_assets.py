"""Resolve and cache the approved monochrome garment assets."""

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from threading import Lock
from xml.etree import ElementTree

from PIL import Image

from .recommendation_contract import GARMENT_IDS

ASSET_ROOT = Path(__file__).resolve().parent / "assets" / "garment-assets"
SIZES = (36, 40, 56, 64)


class InvalidLibrary(ValueError):
    """A garment asset or its manifest failed validation."""


def _require(condition, message):
    if not condition:
        raise InvalidLibrary(message)


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, f"Duplicate manifest key: {key}")
        result[key] = value
    return result


def _fields(obj, keys, label):
    _require(isinstance(obj, dict) and obj.keys() == set(keys), f"Invalid manifest entry: {label}")


class Resolver:
    def __init__(self, root: Path = ASSET_ROOT):
        self.root = Path(root).resolve()
        self._icons = {}
        self._lock = Lock()
        self._names, self._entries = self.load_manifest()

    def load_manifest(self):
        manifest = self.root / "manifest.json"
        _require(manifest.is_file() and not manifest.is_symlink(), f"Missing or unsafe manifest: {manifest}")
        try:
            document = json.loads(manifest.read_text(encoding="utf-8"), object_pairs_hook=_json_object)
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise InvalidLibrary(f"Cannot read manifest: {manifest}") from error
        return self.validate_manifest(document)

    def validate_manifest(self, document):
        _fields(document, ("schema_version", "garments"), "root")
        version = document["schema_version"]
        _require(type(version) is int and version == 1, f"Unsupported manifest version: {version!r}")
        _require(isinstance(document["garments"], list), "Manifest garments must be an array.")
        names, entries = {}, {}
        expected_files = {self.root / "manifest.json"}
        for garment in document["garments"]:
            _fields(garment, ("garment_id", "name", "svg", "png"), "garment")
            garment_id, name = garment["garment_id"], garment["name"]
            _require(isinstance(garment_id, str) and garment_id in GARMENT_IDS,
                     f"Unknown garment_id: {garment_id!r}")
            _require(garment_id not in names, f"Duplicate garment_id: {garment_id}")
            _require(isinstance(name, str) and name.strip(), f"Missing garment name: {garment_id}")
            names[garment_id] = name
            svg = garment["svg"]
            _fields(svg, ("path", "format", "sha256"), f"{garment_id} SVG")
            _require(svg["format"] == "SVG", f"Invalid SVG declaration: {garment_id}")
            path = self._resource_path(svg, f"{garment_id}/{garment_id}.svg")
            expected_files.add(path)
            try:
                svg_root = ElementTree.fromstring(self._verified_bytes(path, svg["sha256"]))
            except ElementTree.ParseError as error:
                raise InvalidLibrary(f"Invalid SVG: {path}") from error
            _require(svg_root.tag == "{http://www.w3.org/2000/svg}svg", f"Invalid SVG root: {path}")

            variants = garment["png"]
            _require(isinstance(variants, list), f"PNG variants must be an array: {garment_id}")
            sizes = set()
            for png in variants:
                _fields(png, ("path", "format", "size_px", "mode", "bit_depth", "sha256"), f"{garment_id} PNG")
                size = png["size_px"]
                _require(type(size) is int and size in SIZES and size not in sizes,
                         f"Invalid or repeated PNG size: {garment_id} {size!r}")
                _require(png["format"] == "PNG" and png["mode"] == "1"
                         and type(png["bit_depth"]) is int and png["bit_depth"] == 1,
                         f"Invalid PNG declaration: {garment_id} {size}")
                expected_files.add(self._resource_path(png, f"{garment_id}/{garment_id}_{size}.png"))
                entries[garment_id, size] = png
                sizes.add(size)
            _require(sizes == set(SIZES), f"Missing PNG sizes: {garment_id}")
        _require(names.keys() == GARMENT_IDS, f"Missing garment IDs: {sorted(GARMENT_IDS - names.keys())}")
        actual_files = {path for path in self.root.rglob("*") if path.is_symlink() or not path.is_dir()}
        _require(actual_files == expected_files,
                 f"Unexpected or missing resources: {sorted(actual_files ^ expected_files)}")
        return names, entries

    def _resource_path(self, entry, expected):
        relative = entry["path"]
        # Canonical filenames rule out absolute paths, aliases and traversal before resolving.
        _require(relative == expected, f"Invalid resource path: {relative!r}, expected {expected}")
        path = self.root / expected
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError) as error:
            raise InvalidLibrary(f"Cannot resolve asset: {path}") from error
        _require(resolved == path and path.is_file(), f"Missing or unsafe resource: {path}")
        digest = entry["sha256"]
        _require(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest),
                 f"Invalid SHA-256 declaration: {path}")
        return path

    @staticmethod
    def _verified_bytes(path, digest):
        try:
            data = path.read_bytes()
        except OSError as error:
            raise InvalidLibrary(f"Cannot read asset: {path}") from error
        _require(sha256(data).hexdigest() == digest, f"SHA-256 mismatch: {path}")
        return data

    def name(self, garment_id):
        _require(isinstance(garment_id, str) and garment_id in self._names,
                 f"Unknown garment_id: {garment_id!r}")
        return self._names[garment_id]

    def get_asset_path(self, garment_id, size):
        self.name(garment_id)
        _require(type(size) is int and size in SIZES, f"Unsupported icon size: {size!r}")
        return self._resource_path(self._entries[garment_id, size], f"{garment_id}/{garment_id}_{size}.png")

    def load_icon(self, garment_id, size):
        """Verify/decode once, then return a caller-owned copy of the exact-size bitmap."""
        self.name(garment_id)
        _require(type(size) is int and size in SIZES, f"Unsupported icon size: {size!r}")
        key = garment_id, size
        with self._lock:
            if key not in self._icons:
                path = self.get_asset_path(garment_id, size)
                data = self._verified_bytes(path, self._entries[key]["sha256"])
                try:
                    with Image.open(BytesIO(data), formats=["PNG"]) as icon:
                        _require(icon.size == (size, size), f"Wrong PNG size: {path}")
                        _require(icon.mode == "1" and data[24:26] == bytes((1, 0)),
                                 f"PNG is not strict 1-bit: {path}")
                        icon.load()
                        _require({pixel for _, pixel in icon.getcolors()} == {0, 255},
                                 f"PNG must contain both black and white: {path}")
                        self._icons[key] = icon.copy()
                except (OSError, SyntaxError) as error:
                    raise InvalidLibrary(f"Cannot decode PNG: {path}") from error
            return self._icons[key].copy()


_resolver_lock = Lock()
_resolver = None


def garment_resolver() -> Resolver:
    """A single lazy resolver for the immutable asset snapshot in this process."""
    global _resolver
    with _resolver_lock:
        if _resolver is None:
            _resolver = Resolver()
        return _resolver
