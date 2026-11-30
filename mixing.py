"""Paint-mixing recipes: which of a painter's pigments, in what proportions, approximate a target colour.

Model: single-constant Kubelka-Munk, applied per linear-RGB channel. Each pigment's
K/S comes from its swatch colour, and is weighted by a relative tinting strength, so a
strong pigment (Prussian blue, black) moves a mix far more per unit of volume than a weak
one (smalt, green earth). Mixture K/S = sum(w_i * t_i * KS_i) / sum(w_i * t_i).

This is a coarse model (three channels, not spectra; approximate swatches and strengths),
so the recipes are starting points for mixing by eye, not exact formulas.
"""

import itertools
import math

import numpy as np
from scipy.optimize import minimize

# Relative tinting strength per unit volume (lead white = 1). Rough, from painters' handbooks.
STRENGTH = {
    "Lead white": 1.0, "Zinc white": 0.6, "Lime white": 0.8,
    "Yellow ochre": 1.0, "Red ochre": 1.6, "Green earth": 0.4, "Raw umber": 1.5, "Burnt umber": 1.6,
    "Bone black": 4.0, "Ivory black": 4.0, "Carbon black": 6.0, "Sumi ink": 6.0,
    "Vermilion": 2.0, "Red lake": 1.5, "Madder lake": 1.3, "Geranium lake": 1.5,
    "Alizarin crimson": 2.5, "Cadmium red": 3.0,
    "Lead-tin yellow": 0.8, "Naples yellow": 0.8, "Orpiment / pararealgar": 1.0, "Chrome yellow": 2.5,
    "Zinc yellow": 1.0, "Cadmium yellow": 2.5, "Indian yellow": 1.5, "Weld (yellow lake)": 0.6,
    "Natural ultramarine (lapis lazuli)": 1.2, "Synthetic ultramarine": 1.5, "Azurite": 0.6, "Smalt": 0.3,
    "Prussian blue": 8.0, "Indigo": 4.0, "Cobalt blue": 1.0, "Cerulean blue": 1.0,
    "Verdigris / copper green": 1.2, "Emerald green": 1.2, "Viridian": 1.5, "Cobalt violet": 0.6,
}

# Not mixable paints.
NOT_PAINT = {"Gold leaf", "Silver leaf"}

# What to buy today when the historical pigment is toxic, discontinued or rare.
SUBSTITUTE = {
    "Lead white": "flake white, or titanium white",
    "Lime white": "titanium white",
    "Vermilion": "cadmium red light or pyrrole red",
    "Red lake": "alizarin crimson",
    "Madder lake": "rose madder or alizarin crimson",
    "Geranium lake": "quinacridone rose",
    "Lead-tin yellow": "lead-tin yellow hue or Naples yellow hue",
    "Naples yellow": "Naples yellow hue",
    "Orpiment / pararealgar": "cadmium yellow deep",
    "Chrome yellow": "cadmium yellow medium",
    "Zinc yellow": "cadmium lemon or hansa lemon",
    "Indian yellow": "Indian yellow hue",
    "Weld (yellow lake)": "transparent yellow (e.g. Indian yellow hue)",
    "Natural ultramarine (lapis lazuli)": "French ultramarine",
    "Azurite": "cobalt blue",
    "Smalt": "cobalt blue, slightly greyed",
    "Indigo": "indigo hue",
    "Verdigris / copper green": "phthalo green, sparingly",
    "Emerald green": "permanent green light",
    "Cobalt violet": "cobalt violet hue",
    "Sumi ink": "lamp black",
    "Carbon black": "lamp black",
    "Bone black": "ivory black",
}

PAPER_WHITE = "Titanium white"
STRENGTH[PAPER_WHITE] = 1.2
SUBSTITUTE[PAPER_WHITE] = "not in the original: the bare paper supplied the light"

PAPER_TONE = "Yellow ochre"
LIKELY_PENALTY = 0.4  # ΔE handicap per undocumented pigment, so documented ones win near-ties
STRONG = 2.5  # strength at or above which a pigment gets "add a speck at a time"
R_FLOOR = 0.02  # no real paint reflects less than ~2% in any band (surface reflection alone)
MAX_PIGMENTS = 4
GOOD_ENOUGH = 2.0
TWO_STAGE_WHITE = 0.8  # white share above which the recipe is given as white : premixed base  # CIEDE2000: about the limit of a visible difference side by side


# --- colour maths -----------------------------------------------------------------
def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def srgb_to_lin(c):
    c = c / 255
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def lin_to_srgb(c):
    c = min(max(c, 0.0), 1.0)
    c = 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055
    return round(c * 255)


def lin_to_lab(rgb):
    r, g, b = rgb
    x = 0.4124 * r + 0.3576 * g + 0.1805 * b
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = 0.0193 * r + 0.1192 * g + 0.9505 * b
    f = [v ** (1 / 3) if v > 0.008856 else 7.787 * v + 16 / 116
         for v in (x / 0.95047, y / 1.0, z / 1.08883)]
    return 116 * f[1] - 16, 500 * (f[0] - f[1]), 200 * (f[1] - f[2])


def lab_vec(rgb):
    """lin_to_lab for an (n, 3) array."""
    m = np.array([[0.4124, 0.3576, 0.1805], [0.2126, 0.7152, 0.0722], [0.0193, 0.1192, 0.9505]])
    xyz = rgb @ m.T / np.array([0.95047, 1.0, 1.08883])
    f = np.where(xyz > 0.008856, np.cbrt(xyz), 7.787 * xyz + 16 / 116)
    return np.stack([116 * f[:, 1] - 16, 500 * (f[:, 0] - f[:, 1]), 200 * (f[:, 1] - f[:, 2])], axis=1)


def de2000(lab1, lab2):
    L1, a1, b1 = lab1
    L2, a2, b2 = lab2
    C1, C2 = math.hypot(a1, b1), math.hypot(a2, b2)
    Cm = (C1 + C2) / 2
    G = 0.5 * (1 - math.sqrt(Cm ** 7 / (Cm ** 7 + 25 ** 7)))
    a1p, a2p = a1 * (1 + G), a2 * (1 + G)
    C1p, C2p = math.hypot(a1p, b1), math.hypot(a2p, b2)
    h1p = math.degrees(math.atan2(b1, a1p)) % 360
    h2p = math.degrees(math.atan2(b2, a2p)) % 360
    dL, dC = L2 - L1, C2p - C1p
    dh = 0.0
    if C1p * C2p:
        dh = h2p - h1p
        dh = dh - 360 if dh > 180 else dh + 360 if dh < -180 else dh
    dH = 2 * math.sqrt(C1p * C2p) * math.sin(math.radians(dh / 2))
    Lm, Cmp = (L1 + L2) / 2, (C1p + C2p) / 2
    if C1p * C2p == 0:
        hm = h1p + h2p
    elif abs(h1p - h2p) <= 180:
        hm = (h1p + h2p) / 2
    else:
        hm = (h1p + h2p + 360) / 2 if h1p + h2p < 360 else (h1p + h2p - 360) / 2
    T = (1 - 0.17 * math.cos(math.radians(hm - 30)) + 0.24 * math.cos(math.radians(2 * hm))
         + 0.32 * math.cos(math.radians(3 * hm + 6)) - 0.20 * math.cos(math.radians(4 * hm - 63)))
    Sl = 1 + 0.015 * (Lm - 50) ** 2 / math.sqrt(20 + (Lm - 50) ** 2)
    Sc, Sh = 1 + 0.045 * Cmp, 1 + 0.015 * Cmp * T
    Rt = (-2 * math.sqrt(Cmp ** 7 / (Cmp ** 7 + 25 ** 7))
          * math.sin(math.radians(60 * math.exp(-(((hm - 275) / 25) ** 2)))))
    return math.sqrt((dL / Sl) ** 2 + (dC / Sc) ** 2 + (dH / Sh) ** 2 + Rt * (dC / Sc) * (dH / Sh))


# --- Kubelka-Munk ---------------------------------------------------------------------
def ks_of(hexv):
    out = []
    for c in hex_rgb(hexv):
        r = min(max(srgb_to_lin(c), R_FLOOR), 0.995)
        out.append((1 - r) ** 2 / (2 * r))
    return np.array(out)


def mix_lin(weights, ks, strength):
    eff = np.asarray(weights) * strength
    k = eff @ ks / eff.sum()
    return 1 + k - np.sqrt(k * k + 2 * k)


def mix_hex(weights, ks, strength):
    return "#{:02X}{:02X}{:02X}".format(*(lin_to_srgb(c) for c in mix_lin(weights, ks, strength)))


# --- solver -------------------------------------------------------------------------------
class Palette:
    def __init__(self, palette, swatches):
        """palette: [(pigment name, "D" documented | "L" likely), ...]"""
        palette = [(n, b) for n, b in palette if n not in NOT_PAINT]
        if not any(STRENGTH[n] <= 1 and n.endswith("white") for n, _ in palette):
            # e.g. a woodblock print: the paper gave the light (and, aged, its warm tone)
            palette += [(PAPER_WHITE, "X"), (PAPER_TONE, "X")]
        self.names = [n for n, _ in palette]
        self.likely = [b != "D" for _, b in palette]
        self.ks = np.array([ks_of(swatches[n]) for n in self.names])
        self.t = np.array([STRENGTH[n] for n in self.names])

    def error(self, idx, w, target_lab):
        rgb = mix_lin(w, self.ks[list(idx)], self.t[list(idx)])
        return de2000(target_lab, lin_to_lab(rgb))

    def fit(self, idx, target_lab):
        """Best volume fractions for the pigments `idx` (softmax parameterisation).

        A coarse log-spaced grid (vectorised, CIE76) picks the start, Nelder-Mead on
        CIEDE2000 refines it; the grid matters because strong pigments often belong at <1%.
        """
        if len(idx) == 1:
            return np.array([1.0]), self.error(idx, [1.0], target_lab)
        ks, t = self.ks[list(idx)], self.t[list(idx)]
        levels = np.array([-6.0, -4.5, -3, -1.5, 0])
        z = np.array(list(itertools.product(levels, repeat=len(idx))))
        z = z[z.max(axis=1) == 0]  # softmax is shift-invariant: pin the largest at 0
        w = np.exp(z)
        eff = w * t
        k = eff @ ks / eff.sum(axis=1, keepdims=True)
        lab = lab_vec(1 + k - np.sqrt(k * k + 2 * k))
        d = np.linalg.norm(lab - np.array(target_lab), axis=1)
        best = None
        for start in z[np.argsort(d)[:2]]:
            def f(zz):
                ww = np.exp(zz - zz.max())
                return self.error(idx, ww / ww.sum(), target_lab)
            r = minimize(f, start, method="Nelder-Mead",
                         options={"xatol": 1e-3, "fatol": 1e-3, "maxiter": 800})
            if best is None or r.fun < best[1]:
                ww = np.exp(r.x - r.x.max())
                best = (ww / ww.sum(), r.fun)
        return best

    def solve(self, target_hex, beam=10):
        """Fewest pigments that reach GOOD_ENOUGH, else the best with up to MAX_PIGMENTS."""
        lab = lin_to_lab([srgb_to_lin(c) for c in hex_rgb(target_hex)])
        n = len(self.names)
        levels = {}
        frontier = [(i,) for i in range(n)]
        for k in range(1, min(MAX_PIGMENTS, n) + 1):
            if k == 2:
                frontier = list(itertools.combinations(range(n), 2))
            elif k > 2:
                seeds = sorted(levels[k - 1], key=lambda r: r[2])[:beam]
                frontier = sorted({tuple(sorted(s[0] + (j,))) for s in seeds for j in range(n) if j not in s[0]})
            results = []
            for idx in frontier:
                w, err = self.fit(idx, lab)
                # drop pigments the optimiser pushed to ~zero; they are covered by a smaller subset
                if w.min() >= 1e-4:
                    results.append((idx, w, err + LIKELY_PENALTY * sum(self.likely[i] for i in idx)))
            levels[k] = results
        # Judge candidates by the recipe a painter can actually measure out (whole parts),
        # not the exact optimum: a strong pigment at 0.3% can't survive rounding to "1 part".
        best_per_k = {}
        for k, res in levels.items():
            for idx, w, score in sorted(res, key=lambda r: r[2])[:4]:
                rec = self.recipe(idx, w, lab)
                penalty = score - self.error(idx, w, lab)
                cand = (rec, rec["delta_e"] + penalty)
                if k not in best_per_k or cand[1] < best_per_k[k][1]:
                    best_per_k[k] = cand
        chosen = None
        for k in sorted(best_per_k):
            cand = best_per_k[k]
            if chosen is None or cand[1] < chosen[1] - 1.0:  # an extra paint must earn its place
                chosen = cand
            if chosen[1] <= GOOD_ENOUGH:
                break
        return chosen[0]

    def recipe(self, idx, w, lab):
        order = np.argsort(-w)
        idx = [idx[i] for i in order]
        w = w[order]
        err = self.error(idx, w, lab)
        names = [self.names[i] for i in idx]
        recipe = self.single_stage(idx, w, lab, err)
        if is_white(names[0]) and len(idx) >= 2:
            # a pale mix whose tints are too small to measure out: premix them first
            two = self.two_stage(idx, w, lab)
            if w[0] >= TWO_STAGE_WHITE or (self.error(idx, two["fractions"], lab)
                                           < self.error(idx, recipe["fractions"], lab) - 0.5):
                recipe = two
        fr = recipe["fractions"]
        return {
            "pigments": names,
            "fractions": fr,
            "recipe": recipe,
            "mix_hex": mix_hex(fr, self.ks[idx], self.t[idx]),
            "delta_e": self.error(idx, fr, lab),
            "hints": self.hints(idx, fr),
        }

    def single_stage(self, idx, w, lab, err):
        """Smallest whole-number ratio (at most 60 parts) within ~0.7 ΔE of the exact fit."""
        best = None
        for total in range(len(idx), 61):
            p = np.maximum(1, np.round(w * total)).astype(int)
            e = self.error(idx, p / p.sum(), lab)
            if best is None or e < best[1] - 1e-9:
                best = (p, e)
            if e <= err + 0.7:
                break
        p = best[0] if e > err + 0.7 else p
        p = p // math.gcd(*p.tolist())
        return {"kind": "single", "parts": [int(x) for x in p], "fractions": [float(x) for x in p / p.sum()]}

    def two_stage(self, idx, w, lab):
        """Very pale mixes: tint parts are too small to measure, so premix the colours into a
        'base' (whole-number ratio, at most 60 parts) and give white : base as one number."""
        tint = w[1:] / w[1:].sum()
        best = None
        for total in range(len(tint), 61):
            p = np.maximum(1, np.round(tint * total)).astype(int)
            fr = np.concatenate([[w[0]], (1 - w[0]) * p / p.sum()])
            e = self.error(idx, fr, lab)
            if best is None or e < best[1] - 0.3:
                best = (p, e)
        p = best[0] // math.gcd(*best[0].tolist())
        ratio = w[0] / (1 - w[0])
        ratio = float(f"{ratio:.2g}") if ratio >= 10 else round(float(ratio), 1)
        white = ratio / (ratio + 1)
        fr = np.concatenate([[white], (1 - white) * p / p.sum()])
        return {"kind": "two", "white_ratio": ratio, "base_parts": [int(x) for x in p],
                "fractions": [float(x) for x in fr]}

    def hints(self, idx, w):
        """Which paint in the recipe to nudge if the mix comes out too light/dark/warm/cool."""
        base = lin_to_lab(mix_lin(w, self.ks[idx], self.t[idx]))
        effect = {}
        for j, i in enumerate(idx):
            w2 = np.array(w, float)
            w2[j] *= 1.25  # "a little more of this one"
            L, a, b = lin_to_lab(mix_lin(w2 / w2.sum(), self.ks[idx], self.t[idx]))
            effect[self.names[i]] = (L - base[0], a - base[1], b - base[2])
        warmth = lambda n: effect[n][1] * 0.5 + effect[n][2]
        chromatic = [n for n in effect if not is_white(n) and not is_black(n)]
        hints = {}
        if effect:
            darker = min(effect, key=lambda n: effect[n][0])
            lighter = max(effect, key=lambda n: effect[n][0])
            if effect[darker][0] < -0.2:
                hints["too light"] = darker
            if effect[lighter][0] > 0.2:
                hints["too dark"] = lighter
        if chromatic:
            cooler = min(chromatic, key=warmth)
            warmer = max(chromatic, key=warmth)
            if warmth(cooler) < -0.2:
                hints["too warm"] = cooler
            if warmth(warmer) > 0.2 and warmer != cooler:
                hints["too cool"] = warmer
        return hints


def is_white(name):
    return name.endswith("white")


def is_black(name):
    return name.endswith("black") or name == "Sumi ink"
