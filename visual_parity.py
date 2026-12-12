"""Visual parity : comparaison pixel par pixel de captures PNG contre une référence figée.

Contrat d'origine (pstack `playbooks/visual-parity.md`) : la référence est la
spécification, on n'y touche pas ; l'équivalence se prouve par différence
d'images, pas à l'œil ; un écart non nul est un échec.

Ce que fait Potato, exactement :
- entrées : deux dossiers de fichiers PNG (référence, candidat), appariés par
  chemin relatif ; PNG 8 bits non entrelacés (niveaux de gris, RVB, palette,
  avec ou sans alpha). Tout autre format est refusé, jamais deviné ;
- la référence est figée par empreinte (`.potato/visual-parity.json` dans le
  projet) : une image de référence modifiée, ajoutée ou retirée après le gel
  fait refuser la comparaison. La remplacer est une décision explicite
  (`freeze --replace-baseline`) ;
- résultat : par image, pixels différents (RGBA exact), rectangle englobant,
  et une image d'écart (pixels différents en rouge) gardée comme preuve ;
  identique seulement si 0 pixel diffère et que les tailles sont égales ;
- capture : Potato ne lance aucun outil de capture (ce serait exécuter du code du
  dépôt) ; les PNG sont fournis par l'utilisateur. Sans images, il refuse : il ne
  produit jamais un avis textuel présenté comme une comparaison d'images.
"""

from __future__ import annotations

import hashlib
import json
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

MANIFEST = Path(".potato") / "visual-parity.json"
_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


class VisualParityError(ValueError):
    """Entrée refusée : rien n'est comparé ni déclaré identique."""


@dataclass(frozen=True)
class Image:
    width: int
    height: int
    pixels: bytes  # RGBA, 4 octets par pixel


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else (b if pb <= pc else c)


def decode_png(data: bytes) -> Image:
    if not data.startswith(_SIGNATURE):
        raise VisualParityError("pas un fichier PNG")
    position, header, palette, alpha, chunks = 8, None, None, None, []
    while position < len(data):
        if position + 8 > len(data):
            raise VisualParityError("PNG tronqué")
        length, kind = struct.unpack(">I4s", data[position:position + 8])
        body = data[position + 8:position + 8 + length]
        if len(body) != length:
            raise VisualParityError("PNG tronqué")
        position += 12 + length
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            palette = body
        elif kind == b"tRNS":
            alpha = body
        elif kind == b"IDAT":
            chunks.append(body)
        elif kind == b"IEND":
            break
    if header is None:
        raise VisualParityError("PNG sans en-tête")
    width, height, depth, color, _, _, interlace = header
    if depth != 8 or color not in _CHANNELS or interlace:
        raise VisualParityError(f"PNG non pris en charge (profondeur {depth}, couleur {color}, "
                                f"entrelacé {interlace}) : seuls les PNG 8 bits non "
                                "entrelacés sont comparés")
    if color == 3 and palette is None:
        raise VisualParityError("PNG à palette sans palette")
    channels = _CHANNELS[color]
    stride = width * channels
    try:
        raw = zlib.decompress(b"".join(chunks))
    except zlib.error as error:
        raise VisualParityError(f"données PNG illisibles ({error})") from None
    if len(raw) != height * (stride + 1):
        raise VisualParityError("taille des données PNG incohérente")
    rows, previous = [], bytearray(stride)
    for row in range(height):
        start = row * (stride + 1)
        kind, line = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        for index in range(stride):
            left = line[index - channels] if index >= channels else 0
            up = previous[index]
            corner = previous[index - channels] if index >= channels else 0
            if kind == 1:
                line[index] = (line[index] + left) & 0xFF
            elif kind == 2:
                line[index] = (line[index] + up) & 0xFF
            elif kind == 3:
                line[index] = (line[index] + ((left + up) >> 1)) & 0xFF
            elif kind == 4:
                line[index] = (line[index] + _paeth(left, up, corner)) & 0xFF
            elif kind != 0:
                raise VisualParityError(f"filtre PNG inconnu ({kind})")
        rows.append(bytes(line))
        previous = line
    out = bytearray()
    for line in rows:
        for x in range(width):
            pixel = line[x * channels:(x + 1) * channels]
            if color == 0:
                out += bytes((pixel[0],) * 3) + b"\xff"
            elif color == 2:
                out += pixel + b"\xff"
            elif color == 3:
                index = pixel[0]
                out += palette[index * 3:index * 3 + 3] + bytes(
                    (alpha[index] if alpha and index < len(alpha) else 255,))
            elif color == 4:
                out += bytes((pixel[0],) * 3) + pixel[1:2]
            else:
                out += pixel
    return Image(width, height, bytes(out))


def encode_png(image: Image) -> bytes:
    """PNG RGBA minimal (filtre 0) : images d'écart et tests."""

    stride = image.width * 4
    raw = b"".join(b"\x00" + image.pixels[row * stride:(row + 1) * stride]
                   for row in range(image.height))

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (struct.pack(">I", len(body)) + kind + body
                + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF))

    return (_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", image.width, image.height,
                                                    8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def compare(baseline: Image, candidate: Image) -> dict[str, Any]:
    if (baseline.width, baseline.height) != (candidate.width, candidate.height):
        return {"identical": False, "reason": "tailles différentes",
                "baseline_size": [baseline.width, baseline.height],
                "candidate_size": [candidate.width, candidate.height],
                "differing_pixels": None, "box": None}
    differing, xs, ys = 0, [], []
    diff = bytearray(candidate.pixels)
    for index in range(baseline.width * baseline.height):
        start = index * 4
        if baseline.pixels[start:start + 4] != candidate.pixels[start:start + 4]:
            differing += 1
            x, y = index % baseline.width, index // baseline.width
            xs.append(x)
            ys.append(y)
            diff[start:start + 4] = b"\xff\x00\x00\xff"
    return {"identical": differing == 0, "reason": None if not differing else "pixels différents",
            "differing_pixels": differing, "total_pixels": baseline.width * baseline.height,
            "box": [min(xs), min(ys), max(xs), max(ys)] if differing else None,
            "diff": Image(baseline.width, baseline.height, bytes(diff)) if differing else None}


def _digests(folder: Path) -> dict[str, str]:
    if not folder.is_dir():
        raise VisualParityError(f"dossier introuvable : {folder}")
    found = {}
    for path in sorted(folder.rglob("*.png")):
        if path.is_symlink():
            raise VisualParityError(f"lien symbolique refusé : {path}")
        found[path.relative_to(folder).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    if not found:
        raise VisualParityError(f"aucune image PNG dans {folder}")
    return found


def _inside(workspace: Path, relative: str) -> Path:
    path = (workspace / relative).resolve()
    if not path.is_relative_to(workspace.resolve()):
        raise VisualParityError(f"chemin hors du projet : {relative}")
    return path


def load_manifest(workspace: Path) -> dict[str, Any] | None:
    path = workspace / MANIFEST
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise VisualParityError(f"manifeste illisible ({error})") from None
    if not isinstance(data, dict) or not isinstance(data.get("baseline"), str) \
            or not isinstance(data.get("images"), dict):
        raise VisualParityError("manifeste invalide : baseline et images attendus")
    if "capture" in data:
        raise VisualParityError("champ capture refusé : Polvito ne lance aucun outil de "
                                "capture, fournis les PNG")
    return data


def freeze(workspace: Path, baseline: str, *, replace: bool = False) -> dict[str, Any]:
    """Fige la référence. Un gel existant n'est remplacé que sur demande explicite."""

    workspace = workspace.resolve()
    current = load_manifest(workspace)
    if current is not None and not replace:
        raise VisualParityError("référence déjà figée : la remplacer est une décision "
                                "explicite (--replace-baseline)")
    manifest = {"baseline": baseline,
                "images": _digests(_inside(workspace, baseline))}
    target = workspace / MANIFEST
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {"manifest": manifest, "previous": current}


def check_baseline(workspace: Path, manifest: Mapping[str, Any]) -> None:
    actual = _digests(_inside(workspace, manifest["baseline"]))
    expected = manifest["images"]
    changed = sorted(name for name in set(actual) | set(expected)
                     if actual.get(name) != expected.get(name))
    if changed:
        raise VisualParityError("référence modifiée depuis son gel (" + ", ".join(changed[:5])
                                + ") : comparaison refusée ; la référence ne se retouche pas")


def run(workspace: Path, candidate: str, evidence: Path) -> dict[str, Any]:
    """Compare chaque image figée à son homologue ; images d'écart dans ``evidence``."""

    workspace = workspace.resolve()
    manifest = load_manifest(workspace)
    if manifest is None:
        raise VisualParityError("aucune référence figée : `potato visual-parity freeze` d'abord")
    check_baseline(workspace, manifest)
    base_dir, cand_dir = _inside(workspace, manifest["baseline"]), _inside(workspace, candidate)
    candidates = _digests(cand_dir)
    results = []
    for name in sorted(manifest["images"]):
        if name not in candidates:
            results.append({"image": name, "identical": False, "reason": "capture absente"})
            continue
        found = compare(decode_png((base_dir / name).read_bytes()),
                        decode_png((cand_dir / name).read_bytes()))
        diff = found.pop("diff", None)
        if diff is not None:
            path = evidence / f"{name}.diff.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(encode_png(diff))
            found["diff_image"] = str(path)
        results.append({"image": name, **found})
    extra = sorted(set(candidates) - set(manifest["images"]))
    return {"kind": "image_diff", "baseline": manifest["baseline"], "candidate": candidate,
            "images": results, "unmatched_candidates": extra,
            "identical": all(item["identical"] for item in results)}


def render(result: Mapping[str, Any]) -> list[str]:
    lines = [f"Comparaison d'images (pixel par pixel, RGBA exact) : référence "
             f"{result['baseline']} ↔ candidat {result['candidate']}."]
    for item in result["images"]:
        if item["identical"]:
            lines.append(f"  = {item['image']} : identique (0 pixel différent)")
        elif item.get("differing_pixels"):
            lines.append(f"  ≠ {item['image']} : {item['differing_pixels']} pixel(s) différent(s) "
                         f"sur {item['total_pixels']}, zone {item['box']} ; écart : "
                         f"{item.get('diff_image')}")
        else:
            lines.append(f"  ≠ {item['image']} : {item['reason']}")
    for name in result.get("unmatched_candidates", []):
        lines.append(f"  ? {name} : capture sans référence figée (non comparée)")
    lines.append("PARITÉ : OUI" if result["identical"] else
                 "PARITÉ : NON — un écart non nul est un échec ; la référence ne se retouche pas.")
    return lines
