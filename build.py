#!/usr/bin/env python3
"""
Turn a Claude Design single-file export into a fast, deployable GitHub Pages site.

Claude Design exports one self-contained index.html with every image, font and
script inlined as base64 inside a __bundler/manifest blob. That is convenient to
download and terrible to serve: ~8.7 MB must arrive before anything renders, and
none of it can be cached, lazy-loaded or fetched in parallel.

This script applies a set of display fixes to an export, then extracts its
assets. See README.md for the full list and the measurements behind each one.

  1. WIDE-VIEWPORT ZOOM
     Claude Design lays the site out for a 1280px preview, so above ~1500px the
     whole design shrinks into the frame. We scale the root wrapper back up.

  2. ASSET EXTRACTION
     Every manifest asset is decoded (and gunzipped) to a real file under
     assets/, and the manifest is rewritten to hold URLs instead of base64.
     JPEGs are downscaled to what the layout can actually use (--max-edge,
     hero exempt) and recompressed. index.html drops from ~8.7 MB to ~120 KB.

All changes are idempotent, and re-running on an already-built index.html is
supported: the asset extraction is skipped (there is nothing left to extract)
and only patches that are not yet present are applied. That is how changes are
made between Claude Design exports.

Template copy, Experience/Projects, routing, covers and accessibility patches
live in content_patches.py. Pass --strict to fail the build when any patch
cannot find its target, instead of printing SKIPPED and carrying on.

USAGE
    python build.py "path/to/claude-design-export.html"
    python build.py "export.html" --out . --quality 85

After a new Claude Design export, run this on the download, then commit.
"""

import argparse
import base64
import gzip
import io
import json
import os
import re
import shutil
import sys
from datetime import date

import content_patches

# Every patch that cannot find its target reports here; --strict fails on any.
SKIPS = []


def skip(msg):
    print(msg)
    SKIPS.append(msg.strip())

# ── 1. Wide-viewport zoom ────────────────────────────────────────────────────
# The root wrapper is laid out for Claude Design's 1280px preview. `zoom` scales
# everything (text, photos, spacing) uniformly, which is what we want.
#
# The height must be divided by the same factor: zoom scales viewport units, so
# a bare `height: 100vh` under zoom:1.35 renders 1.35 viewports tall, and the
# body's `overflow: hidden` then clips the bottom ~26% with no way to scroll to
# it. Verified in Chrome: with the division, the box measures exactly
# innerHeight at every width.
#
# clamp() floors the factor at 1 so viewports at or below 1280px are untouched
# (never shrunk), then scales linearly and caps at 1.35 so ultrawide displays
# don't get comically large text.
ZOOM_FROM = ("font-size: 16px; line-height: 1.6; "
             "height: 100vh; overflow: hidden; position: relative;")
#
# Firefox (and Zen) don't support dividing a length by a length, so the
# calc() below is invalid there; inline, that made --z invalid, the height
# calc invalid with it, and the wrapper collapsed to 0px tall: a blank black
# page. So --z defaults to 1 inline, and content_patches.ZOOM_CSS raises it
# only where @supports says the division works.
ZOOM_TO = ("font-size: 16px; line-height: 1.6; "
           "--z: 1; zoom: var(--z); "
           "height: calc(100vh / var(--z)); height: calc(100dvh / var(--z)); "
           "overflow: hidden; position: relative;")
ZOOM_TO_V1 = ("font-size: 16px; line-height: 1.6; "
              "--z: clamp(1, calc(100vw / 1280px), 1.35); zoom: var(--z); "
              "height: calc(100vh / var(--z)); height: calc(100dvh / var(--z)); "
              "overflow: hidden; position: relative;")
# The dvh line is not a nicety. On iOS Safari 100vh is the LARGE viewport — it
# includes the strip behind the bottom toolbar — while the page is only ever
# painted in the smaller visible area. With body { overflow: hidden } and a
# 100vh wrapper, the last ~80px of every scrolling page sits behind the toolbar
# and cannot be reached: the Recently timeline stopped at "Oracle P&L" with the
# Yosemite row unreachable, and the hero headline was sheared by the toolbar.
# dvh tracks the *visible* viewport. The plain vh line stays first as a fallback
# for browsers without dvh; the later declaration wins where it is supported.

# ── 2. Asset externalization ─────────────────────────────────────────────────
# The runtime decodes each manifest entry to a Blob and substitutes the literal
# uuid throughout the template. We give entries a `url` instead and short-circuit
# the decode, so the same substitution emits relative paths the browser fetches,
# caches and lazy-loads normally. The decode path below stays intact as a
# fallback for any entry that still carries base64.
RUNTIME_FROM = "      const entry = manifest[uuid];\n      try {"
RUNTIME_TO = (
    "      const entry = manifest[uuid];\n"
    "      // [build.py] Externalized asset: use the real file URL and skip the\n"
    "      // base64 decode. Relative paths are safe because the runtime swaps\n"
    "      // documentElement in place, so the document URL is the site's own.\n"
    "      if (entry.url) { blobUrls[uuid] = entry.url; return; }\n"
    "      try {"
)

# ── 3. Nav blur: off the element, onto an outside overlay ────────────────────
# The nav applied backdrop-filter: blur(12px) everywhere. On home it smeared a
# frosted band across the hero photo (dropped by design). On the other tabs it
# hit a Chromium compositor bug: the whole app sits in a wrapper scaled with
# zoom (--z, 1-1.35x by viewport), and backdrop-filter under zoom missamples
# the backdrop, so content scrolling beneath the bar smeared and jittered
# whenever zoom != 1.
#
# The frost itself is wanted, so it moves rather than dies: the nav element
# keeps backdrop-filter: none, and nav-frost.js + the FROST_CSS overlay below
# redraw the same 12px blur with a position: fixed body::before OUTSIDE the
# zoom wrapper, in unzoomed screen space, where Chromium samples correctly.
# The nav's translucent tint and text paint over the overlay (z-index 20 over
# 19), so the composite matches the original one-element frost.
#
# This edits the value of an EXISTING binding rather than adding a new one:
# the template is precompiled (data-dc-tpl indices), so a brand new {{ token }}
# would not resolve.
BLUR_FROM = 'navBlur: \\"blur(12px)\\",'
BLUR_TO = 'navBlur: \\"none\\",'

# Without the blur, the flat translucent navBg left a hard horizontal edge
# across the hero photo where the bar ended. Fade it out instead: full strength
# behind the nav text, transparent by the bottom edge, so there is nothing to
# see the seam of. Only home needs this — the other tabs sit over a flat dark
# page where the band is invisible anyway.
NAVBG_FROM = 'navBg: s.tab === \\"home\\" ? \\"oklch(0.13 0.005 260 / 0.18)\\"'
NAVBG_TO = ('navBg: s.tab === \\"home\\" ? \\"linear-gradient(to bottom, '
            'oklch(0.13 0.005 260 / 0.5) 0%, oklch(0.13 0.005 260 / 0.38) 45%, '
            'oklch(0.13 0.005 260 / 0) 100%)\\"')

# ── 3b. About page snap ──────────────────────────────────────────────────────
# Native CSS scroll-snap has the same zoom problem as the blur: Chromium
# computes the snap offsets in pre-zoom units, so the snap lands off-target
# and re-corrects mid-gesture — it read as jagged. Turn the native snap off
# (the attribute string stays in the style, and about-snap.js keys on it as a
# marker) and let that script reimplement the snap with zoom-immune math.
SNAP_FROM = 'scroll-snap-type: y proximity;'
SNAP_TO = 'scroll-snap-type: none;'

# ── 5. Book spines: fit the title to the spine ───────────────────────────────
# Spine titles are vertical text in a fixed-height box with overflow: hidden, so
# anything too long is hard-clipped mid-word. Book height scales by 0.82 on
# mobile while the font only drops 13px -> 12px, so the text shrinks far less
# than its container: 19 of 24 spines clipped at 390px (worst, "Classroom of
# the Elite", by 45px) and 6 of 24 even at 1600px.
#
# Give mobile spines more height (0.82 -> 0.95) and size each title to the space
# it actually has, with a readable floor. Both are values of existing bindings
# (b.h / b.fs), computed where b.title is in scope.
SPINE_FROM = ('title: b.title, mark: b.mark, fs: mob ? \\"12px\\" : \\"13px\\",\\n'
              '        h: Math.round(b.h * (mob ? 0.82 : 1.08)) + \\"px\\",')
SPINE_TO = (
    'title: b.title, mark: b.mark,\\n'
    '        fs: (function (bh, n) {\\n'
    '          // ~0.66em per character vertically, plus ~32px of cap, padding\\n'
    '          // and the volume mark at the foot of the spine. Calibrated by\\n'
    '          // measuring scrollHeight vs clientHeight on every spine.\\n'
    '          var fit = (bh - 32) / (n * 0.66);\\n'
    '          var max = mob ? 12 : 13;\\n'
    '          return Math.max(8.5, Math.min(max, Math.floor(fit * 10) / 10)) + \\"px\\";\\n'
    '        })(Math.round(b.h * (mob ? 0.95 : 1.08)), b.title.length),\\n'
    '        h: Math.round(b.h * (mob ? 0.95 : 1.08)) + \\"px\\",')

# ── 11. The Valley ───────────────────────────────────────────────────────────
# An interactive west-to-east section of Yosemite with the About page's eight
# captioned photographs pinned where they were taken. See valley.js for why it
# mounts outside the app's root and binds its trigger by delegation.
#
# The script tag goes in the OUTER head. That head is replaced along with
# documentElement, but the file has already executed by then and its listeners
# live on `document`, so it survives — the same reason the icon link had to be
# duplicated into the template instead.
# The loading cover must be FIRST: it has to be up before the bundler
# replaces documentElement and the raw {{ }} template flashes.
#
# Each is injected if its file exists at the site root, independently of the
# others. Everything but loading.js is `defer`: deferred scripts still run
# before DOMContentLoaded — i.e. before the bundler unpacks — so their
# listeners are in place exactly as before, but they no longer block the
# first paint of the loading cover.
#   hero-parallax.js  PROTOTYPE. Parallax between the hero photo and its type.
#   about-snap.js, nav-frost.js   see sections 3 and 3b.
#   a11y.js           section 14 (Enter/Space on role=button elements).
#   watching.js       the watching.txt window's hand-editable watching.json.
#   stacks-motion.js  The Stacks' hover still -> official-trailer clip.
SCRIPTS = [               # (file, defer) — order is execution order
    ("loading.js", False),
    ("valley.js", True),
    ("hero-parallax.js", True),
    ("about-snap.js", True),
    ("nav-frost.js", True),
    ("a11y.js", True),
    ("watching.js", True),
    ("stacks-motion.js", True),   # The Stacks: banner still -> trailer clip
]
SCRIPT_TAG_RE = r'\n?[ \t]*<script(?: defer)? src="(?:%s)"></script>' % "|".join(
    re.escape(f) for f, _ in SCRIPTS)

# The overlay half of section 3: nav-frost.js measures the nav into --frost-h
# (physical px — getBoundingClientRect is post-zoom, exactly what a fixed
# overlay needs) and toggles .nav-frost on every tab but home. body is outside
# the zoom wrapper, so this backdrop-filter samples correctly.
FROST_CSS = (
    "\\n  /* [build.py] The frosted nav band, drawn OUTSIDE the zoom wrapper.\\n"
    "     backdrop-filter inside the zoomed subtree missamples in Chromium\\n"
    "     (content scrolling under the bar smeared and jittered), so the nav\\n"
    "     itself keeps backdrop-filter: none and nav-frost.js drives this\\n"
    "     fixed overlay in unzoomed screen space instead: same 12px frost,\\n"
    "     sampled correctly. z-index 19 slides it just under the nav (20),\\n"
    "     so the nav's tint and text paint over the blur exactly as the\\n"
    "     original one-element frost composited. */\\n"
    "  html.nav-frost body::before {\\n"
    "    content: '';\\n"
    "    position: fixed;\\n"
    "    top: 0;\\n"
    "    left: 0;\\n"
    "    right: 0;\\n"
    "    height: var(--frost-h, 0px);\\n"
    "    z-index: 19;\\n"
    "    pointer-events: none;\\n"
    "    backdrop-filter: blur(12px);\\n"
    "    -webkit-backdrop-filter: blur(12px);\\n"
    "  }\\n"
)

# The doorway is the existing photo caption, styled to look like one. A stylesheet
# rule rather than injected markup, because anything injected into the app's
# subtree is wiped on its next re-render.
VALLEY_CSS = (
    "\\n  /* [build.py] The photo caption opens The Valley (see valley.js). */\\n"
    "  div[style*='margin-top: 9px'] {\\n"
    "    cursor: pointer;\\n"
    "    transition: color 0.2s ease;\\n"
    "  }\\n"
    "  div[style*='margin-top: 9px']:hover { color: oklch(0.86 0.13 85) !important; }\\n"
    "  div[style*='margin-top: 9px']::after {\\n"
    "    content: 'VIEW THE VALLEY';\\n"
    "    margin-left: 10px;\\n"
    "    opacity: 0.55;\\n"
    "    border-bottom: 1px solid currentColor;\\n"
    "  }\\n"
)

# ── 12. Experience page ──────────────────────────────────────────────────────
# The page is a stack of six big serif names in a flat grey, with the selected
# one merely a little brighter. Nothing signals that it is a list you can move
# through, and the selected entry gets no more visual weight than a hover state.
#
# Three changes, no new content:
#   - number the entries, so it reads as an index of work rather than a pile of
#     logos, and the empty left margin does some work
#   - the selected company takes the site's gold gradient, the same treatment as
#     the rotating headline word and the scene quotes, tying the page in
#   - the row responds to the pointer: it steps right and its number lights
#
# Selectors verified against every tab: the row matcher hits 6 elements on
# Experience and 0 everywhere else, and the "selected" matcher resolves to
# exactly the one highlighted name.
EXPERIENCE_CSS = (
    "\\n  /* [build.py] Experience: the selected company in the site's gold, the\\n"
    "     same treatment as the rotating headline word and the scene quotes, so\\n"
    "     the page belongs to the rest of the site instead of reading as flat\\n"
    "     grey.\\n"
    "\\n"
    "     A background-image swap cannot transition, so the gold used to snap\\n"
    "     in. Instead every name carries the gradient at all times, hidden\\n"
    "     under an opaque currentColor text fill; selecting a row only fades\\n"
    "     the fill to transparent, and fill-color is animatable. The fade\\n"
    "     shares the 0.45s curve of the inline color/transform transition, so\\n"
    "     the gold eases in together with the step-right. The transition list\\n"
    "     needs !important to widen the inline one, and therefore restates\\n"
    "     the inline color/transform entries verbatim.\\n"
    "\\n"
    "     The padding / negative margin pairs are required: background-clip:\\n"
    "     text paints only inside the padding box. Bottom protects the\\n"
    "     descender on 'Google'; right protects the italic overhang of the\\n"
    "     selected row's last glyph (a final capital I's top serif leans\\n"
    "     well past the advance width in Newsreader italic).\\n"
    "\\n"
    "     The selector was validated against every tab: it hits the six\\n"
    "     company names on Experience and nothing anywhere else. */\\n"
    "  [style*='clamp(38px, 4.6vw, 58px)'] {\\n"
    "    background: linear-gradient(105deg, oklch(0.78 0.14 78),\\n"
    "      oklch(0.94 0.11 95) 50%, oklch(0.82 0.13 85));\\n"
    "    -webkit-background-clip: text;\\n"
    "    background-clip: text;\\n"
    "    -webkit-text-fill-color: currentColor;\\n"
    "    padding-bottom: 0.34em;\\n"
    "    margin-bottom: -0.34em;\\n"
    "    padding-right: 0.18em;\\n"
    "    margin-right: -0.18em;\\n"
    "    transition: color 0.45s cubic-bezier(0.22, 1, 0.36, 1),\\n"
    "      transform 0.45s cubic-bezier(0.22, 1, 0.36, 1),\\n"
    "      -webkit-text-fill-color 0.45s cubic-bezier(0.22, 1, 0.36, 1)\\n"
    "      !important;\\n"
    "  }\\n"
    "  [style*='clamp(38px, 4.6vw, 58px)']:not([style*='oklch(0.36']) {\\n"
    "    -webkit-text-fill-color: transparent;\\n"
    "  }\\n"
)

# ── 13. DarylOS: house style + resizable windows ─────────────────────────────
# The OS page shipped as a half-hearted macOS clone: emoji dock, traffic-light
# buttons, frosted-grey glass (whose backdrop-filters also hit the Chromium
# zoom missampling bug — see section 3). Reskin to the site's own identity:
# matte near-black panels, hairline borders, gold accents, Geist Mono chrome,
# Newsreader window titles, text glyphs. No emoji, no blur.
#
# Windows also become resizable from the bottom-right corner. The template is
# precompiled, so no new {{ bindings }} or handlers can be added; instead the
# resize rides existing ones:
#   - the window's whole-surface focus mousedown starts a resize when the
#     pointer is within 26px of the bottom-right corner
#   - the app's own onLiveMove/onLiveUp handlers grow resize branches
#   - the height is smuggled through the existing w.w width binding as
#     "NNNpx; height: MMMpx" (bindings interpolate into the style string)
#   - w/h land in liveWins state, so the existing localStorage persistence
#     picks them up; the restore path learns to copy them back
# Mouse deltas are divided by the effective zoom (rect.width / offsetWidth)
# to convert screen px into the pre-zoom units the layout uses.
#
# Every FROM was count-verified against the export. The glyph map appears
# twice (desktop icons + dock) — both become the same text glyphs.
DARYLOS = [
    ("menubar surface",
     "background: oklch(0.15 0.005 260 / 0.5); backdrop-filter: blur(16px);",
     "background: oklch(0.14 0.005 260 / 0.88); border-bottom: 1px solid oklch(0.35 0.01 260 / 0.5);",
     1),
    ("wordmark gold star",
     "<span style=\\\"font-weight: 500; white-space: nowrap;\\\">✦ DarylOS<\\u002Fspan>",
     "<span style=\\\"font-weight: 500; white-space: nowrap;\\\"><span style=\\\"color: oklch(0.82 0.13 85);\\\">✦<\\u002Fspan> DarylOS<\\u002Fspan>",
     1),
    ("window shell",
     "background: oklch(0.17 0.005 260 / 0.82); backdrop-filter: blur(20px); border: 1px solid oklch(0.32 0.005 260 / 0.7); border-radius: 10px;",
     "background: oklch(0.155 0.005 260 / 0.97); border: 1px solid oklch(0.38 0.012 260 / 0.55); border-radius: 8px;",
     1),
    ("titlebar surface",
     "background: oklch(0.24 0.012 260 / 0.6); border-bottom: 1px solid oklch(0.40 0.01 260 / 0.4); cursor: grab;",
     "background: oklch(0.18 0.008 260 / 0.92); border-bottom: 1px solid oklch(0.78 0.14 78 / 0.25); cursor: grab;",
     1),
    # Traffic lights out; in: gold diamond, Newsreader title, x close on the
    # right that golds on hover.
    ("titlebar contents",
     "<span sc-camel-on-click=\\\"{{ w.close }}\\\" style=\\\"width: 12px; height: 12px; border-radius: 50%; background: oklch(0.65 0.18 25); cursor: pointer; flex-shrink: 0;\\\" style-hover=\\\"filter: brightness(1.25);\\\"><\\u002Fspan>\\n              <span style=\\\"width: 12px; height: 12px; border-radius: 50%; background: oklch(0.78 0.15 85); flex-shrink: 0;\\\"><\\u002Fspan>\\n              <span style=\\\"width: 12px; height: 12px; border-radius: 50%; background: oklch(0.70 0.17 145); flex-shrink: 0;\\\"><\\u002Fspan>\\n              <span style=\\\"font-family: 'Geist Mono', monospace; font-size: 11px; letter-spacing: 0.08em; color: oklch(0.78 0.008 260); margin-left: 6px;\\\">{{ w.title }}<\\u002Fspan>",
     "<span style=\\\"width: 7px; height: 7px; background: oklch(0.82 0.13 85); flex-shrink: 0; transform: rotate(45deg);\\\"><\\u002Fspan>\\n              <span style=\\\"font-family: 'Newsreader', Georgia, serif; font-size: 14px; color: oklch(0.90 0.006 260); margin-left: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;\\\">{{ w.title }}<\\u002Fspan>\\n              <span sc-camel-on-click=\\\"{{ w.close }}\\\" style=\\\"margin-left: auto; width: 20px; height: 20px; display: grid; place-items: center; font-family: 'Geist Mono', monospace; font-size: 14px; line-height: 1; color: oklch(0.60 0.005 260); cursor: pointer; border-radius: 4px; flex-shrink: 0;\\\" style-hover=\\\"color: oklch(0.82 0.13 85); background: oklch(1 0 0 / 0.07);\\\">×<\\u002Fspan>",
     1),
    # Desktop icons: 30px emoji becomes a small hairline file tile holding the
    # same text glyph the dock uses.
    ("desktop icon tile",
     "<span style=\\\"font-size: 30px; filter: drop-shadow(0 2px 5px oklch(0 0 0 / 0.45));\\\">{{ ic.glyph }}<\\u002Fspan>",
     "<span style=\\\"width: 54px; height: 40px; display: grid; place-items: center; font-family: 'Geist Mono', monospace; font-size: 11px; letter-spacing: 0.06em; color: oklch(0.88 0.006 260); background: oklch(0.15 0.005 260 / 0.85); border: 1px solid oklch(0.42 0.012 260 / 0.6); border-radius: 6px; box-shadow: 0 3px 10px oklch(0 0 0 / 0.35);\\\">{{ ic.glyph }}<\\u002Fspan>",
     1),
    ("dock surface",
     "background: oklch(0.15 0.005 260 / 0.6); backdrop-filter: blur(18px); border: 1px solid oklch(0.32 0.005 260 / 0.5); border-radius: 14px; padding: 8px 10px;",
     "background: oklch(0.14 0.005 260 / 0.92); border: 1px solid oklch(0.40 0.012 260 / 0.55); border-radius: 10px; padding: 7px 9px;",
     1),
    # Dock tiles: emoji squares become mono text chips that lift and gold on
    # hover instead of the macOS bounce-scale.
    ("dock tile",
     "style=\\\"width: 46px; height: 46px; border-radius: 12px; display: grid; place-items: center; font-size: 24px; cursor: pointer; background: {{ d.bg }}; transition: transform 0.18s cubic-bezier(0.34, 1.56, 0.64, 1);\\\" style-hover=\\\"transform: translateY(-6px) scale(1.12);\\\"",
     "style=\\\"height: 38px; padding: 0 12px; border-radius: 7px; display: grid; place-items: center; font-family: 'Geist Mono', monospace; font-size: 11px; letter-spacing: 0.08em; color: oklch(0.87 0.005 260); cursor: pointer; background: {{ d.bg }}; transition: transform 0.18s cubic-bezier(0.34, 1.56, 0.64, 1), color 0.18s ease;\\\" style-hover=\\\"transform: translateY(-3px); color: oklch(0.82 0.13 85);\\\"",
     1),
    ("terminal prompt gold",
     "font-size: 12.5px; color: oklch(0.70 0.17 145);\\\">❯<",
     "font-size: 12.5px; color: oklch(0.82 0.13 85);\\\">❯<",
     1),
    ("glyph maps",
     "{ tasks: \\\"\U0001F4CB\\\", zeta: \\\"⚡\\\", music: \\\"\U0001F3A7\\\", watching: \\\"\U0001F4FA\\\", photos: \\\"\U0001F3D4️\\\", term: \\\"\U0001F4BB\\\" }",
     "{ tasks: \\\"QUE\\\", zeta: \\\"ZET\\\", music: \\\"MP3\\\", watching: \\\"EPS\\\", photos: \\\"IMG\\\", term: \\\">_\\\" }",
     2),
    ("dock open tint gold",
     "bg: s.liveWins[id].open ? \\\"oklch(1 0 0 / 0.16)\\\" : \\\"transparent\\\",",
     "bg: s.liveWins[id].open ? \\\"oklch(0.78 0.14 78 / 0.17)\\\" : \\\"transparent\\\",",
     1),
    ("icon label tint gold",
     "labelBg: s.liveWins[id].open ? \\\"oklch(0.45 0.10 255 / 0.75)\\\" : \\\"transparent\\\",",
     "labelBg: s.liveWins[id].open ? \\\"oklch(0.35 0.06 78 / 0.8)\\\" : \\\"transparent\\\",",
     1),
    # ── resize ──
    ("width mapping carries height",
     "w: mob ? \\\"auto\\\" : this.liveWinWidths[id] + \\\"px\\\",",
     "w: mob ? \\\"auto\\\" : (w.w || this.liveWinWidths[id]) + \\\"px\\\" + (w.h ? \\\"; height: \\\" + w.h + \\\"px\\\" : \\\"\\\"),",
     1),
    ("focus starts corner resize",
     "focus: () => this.focusLiveWin(id),",
     "focus: (e) => { this.focusLiveWin(id); if (!mob && e && e.currentTarget && e.clientX !== undefined) { const el = e.currentTarget, r = el.getBoundingClientRect(), zz = (r.width / el.offsetWidth) || 1; if (r.right - e.clientX < 26 && r.bottom - e.clientY < 26) { this.liveResize = { id, sx: e.clientX, sy: e.clientY, w0: s.liveWins[id].w || this.liveWinWidths[id], h0: Math.round(r.height / zz), z: zz }; e.preventDefault(); } } },",
     1),
    ("move handler resize branch",
     "this.onLiveMove = (e) => {\\n      if (!this.liveDrag) return;",
     "this.onLiveMove = (e) => {\\n      if (this.liveResize) { const rz = this.liveResize; const minW = { tasks: 300, zeta: 260, music: 300, watching: 240, photos: 240, term: 320 }[rz.id] || 240; const nw = Math.max(minW, Math.min(760, Math.round(rz.w0 + (e.clientX - rz.sx) / rz.z))); const nh = Math.max(120, Math.min(680, Math.round(rz.h0 + (e.clientY - rz.sy) / rz.z))); this.setState(s => ({ liveWins: { ...s.liveWins, [rz.id]: { ...s.liveWins[rz.id], w: nw, h: nh } } })); return; }\\n      if (!this.liveDrag) return;",
     1),
    ("up handler persists resize",
     "this.onLiveUp = () => {\\n      if (this.liveDrag) { try { localStorage.setItem(\\\"darylos-wins\\\", JSON.stringify(this.state.liveWins)); } catch (e) {} }\\n      this.liveDrag = null;\\n    };",
     "this.onLiveUp = () => {\\n      if (this.liveDrag || this.liveResize) { try { localStorage.setItem(\\\"darylos-wins\\\", JSON.stringify(this.state.liveWins)); } catch (e) {} }\\n      this.liveDrag = null;\\n      this.liveResize = null;\\n    };",
     1),
    ("restore copies size",
     "Object.keys(liveWins).forEach(id => { if (savedWins[id]) liveWins[id] = { ...liveWins[id], x: savedWins[id].x, y: savedWins[id].y }; });",
     "Object.keys(liveWins).forEach(id => { if (savedWins[id]) liveWins[id] = { ...liveWins[id], x: savedWins[id].x, y: savedWins[id].y, w: savedWins[id].w, h: savedWins[id].h }; });",
     1),
    # ── queue.app: hand-editable tasks.json instead of TickTick ──
    # The TickTick route needed a bearer token in the page (public to anyone
    # who views source) and the owner declined it. The window now reads
    # /tasks.json — each key a list (counted) or a plain number — and shows
    # zeros if the file is missing or malformed. The empty ticktickToken prop
    # becomes fully dead.
    ("queue.app reads tasks.json",
     "loadTasks() {\\n"
     "    const token = this.props.ticktickToken || \\\"\\\";\\n"
     "    if (!token) { this.setState({ tasks: { open: 14, today: 5, overdue: 3 } }); return; }\\n"
     "    fetch(\\\"https://api.ticktick.com/open/v1/project/inbox/data\\\", { headers: { Authorization: \\\"Bearer \\\" + token } })\\n"
     "      .then(r => r.json())\\n"
     "      .then(d => {\\n"
     "        const tasks = (d && d.tasks) || [];\\n"
     "        const now = new Date(); now.setHours(0, 0, 0, 0);\\n"
     "        const end = new Date(now); end.setDate(end.getDate() + 1);\\n"
     "        let today = 0, overdue = 0;\\n"
     "        tasks.forEach(t => {\\n"
     "          if (!t.dueDate) return;\\n"
     "          const due = new Date(t.dueDate);\\n"
     "          if (due < now) overdue++;\\n"
     "          else if (due < end) today++;\\n"
     "        });\\n"
     "        this.setState({ tasks: { open: tasks.length, today, overdue } });\\n"
     "      })\\n"
     "      .catch(() => this.setState({ tasks: { open: 14, today: 5, overdue: 3 } }));\\n"
     "  }",
     "loadTasks() {\\n"
     "    fetch(\\\"tasks.json\\\", { cache: \\\"no-store\\\" })\\n"
     "      .then(r => { if (!r.ok) throw new Error(\\\"http \\\" + r.status); return r.json(); })\\n"
     "      .then(d => {\\n"
     "        const n = k => Array.isArray(d && d[k]) ? d[k].length : (Number(d && d[k]) || 0);\\n"
     "        this.setState({ tasks: { open: n(\\\"open\\\"), today: n(\\\"today\\\"), overdue: n(\\\"overdue\\\") } });\\n"
     "      })\\n"
     "      .catch(() => this.setState({ tasks: { open: 0, today: 0, overdue: 0 } }));\\n"
     "  }",
     1),
    # ── terminal: history, `open <app>`, more commands ──
    ("terminal history + open",
     "onTermKey = (e) => {\\n"
     "    if (e.key !== \\\"Enter\\\") return;\\n"
     "    const raw = this.state.termInput.trim();\\n"
     "    const cmd = raw.toLowerCase().split(\\\" \\\")[0];\\n"
     "    if (!raw) return;\\n"
     "    if (cmd === \\\"clear\\\") { this.setState({ termLines: [], termInput: \\\"\\\" }); return; }\\n"
     "    const out = this.termCommands[cmd] || (\\\"command not found: \\\" + cmd + \\\" — try `help`\\\");\\n"
     "    this.setState(s => ({ termLines: [...s.termLines.slice(-14), \\\"❯ \\\" + raw, out], termInput: \\\"\\\" }));\\n"
     "  };",
     "onTermKey = (e) => {\\n"
     "    const h = this.termHist || [];\\n"
     "    if (e.key === \\\"ArrowUp\\\") { if (!h.length) return; this.termHistIdx = this.termHistIdx === undefined ? h.length - 1 : Math.max(0, this.termHistIdx - 1); this.setState({ termInput: h[this.termHistIdx] }); e.preventDefault(); return; }\\n"
     "    if (e.key === \\\"ArrowDown\\\") { if (this.termHistIdx === undefined) return; this.termHistIdx += 1; if (this.termHistIdx >= h.length) { this.termHistIdx = undefined; this.setState({ termInput: \\\"\\\" }); } else { this.setState({ termInput: h[this.termHistIdx] }); } e.preventDefault(); return; }\\n"
     "    if (e.key !== \\\"Enter\\\") return;\\n"
     "    const raw = this.state.termInput.trim();\\n"
     "    const cmd = raw.toLowerCase().split(\\\" \\\")[0];\\n"
     "    if (!raw) return;\\n"
     "    this.termHist = [...h, raw].slice(-30);\\n"
     "    this.termHistIdx = undefined;\\n"
     "    if (cmd === \\\"clear\\\") { this.setState({ termLines: [], termInput: \\\"\\\" }); return; }\\n"
     "    if (cmd === \\\"open\\\") {\\n"
     "      const arg = (raw.toLowerCase().split(\\\" \\\")[1] || \\\"\\\").split(\\\".\\\")[0];\\n"
     "      const alias = { queue: \\\"tasks\\\", tasks: \\\"tasks\\\", zetamac: \\\"zeta\\\", zeta: \\\"zeta\\\", music: \\\"music\\\", \\\"on-repeat\\\": \\\"music\\\", watching: \\\"watching\\\", eps: \\\"watching\\\", photos: \\\"photos\\\", yosemite: \\\"photos\\\", img: \\\"photos\\\", terminal: \\\"term\\\", term: \\\"term\\\" };\\n"
     "      const id = alias[arg];\\n"
     "      const out = id ? \\\"opening \\\" + this.liveWinTitles[id] + \\\" …\\\" : \\\"usage: open <app> — queue · zetamac · music · watching · photos\\\";\\n"
     "      if (id) this.openLiveWin(id);\\n"
     "      this.setState(s => ({ termLines: [...s.termLines.slice(-14), \\\"❯ \\\" + raw, out], termInput: \\\"\\\" }));\\n"
     "      return;\\n"
     "    }\\n"
     "    const out = this.termCommands[cmd] || (\\\"command not found: \\\" + cmd + \\\" — try `help`\\\");\\n"
     "    this.setState(s => ({ termLines: [...s.termLines.slice(-14), \\\"❯ \\\" + raw, out], termInput: \\\"\\\" }));\\n"
     "  };",
     1),
    ("help mentions open",
     "help: \\\"commands: whoami · work · anime · shelf · zetamac · music · hike · clear\\\",",
     "help: \\\"commands: whoami · work · anime · shelf · zetamac · music · hike · open <app> · clear — plus the classics\\\",",
     1),
    # Seen in the 390px headless screenshots: the zetamac CTA was the last
    # white macOS-ish element, and the phone window stack needs more bottom
    # room now that the dock is a single row of text chips.
    ("zeta button gold",
     "style=\\\"margin-top: 14px; background: oklch(0.94 0.005 260); color: oklch(0.13 0.005 260); border: none; border-radius: 8px; padding: 10px 22px; font-family: 'Geist Mono', monospace; font-size: 12px; letter-spacing: 0.06em; cursor: pointer;\\\" style-hover=\\\"background: oklch(1 0 0);\\\"",
     "style=\\\"margin-top: 14px; background: linear-gradient(105deg, oklch(0.78 0.14 78), oklch(0.94 0.11 95) 50%, oklch(0.82 0.13 85)); color: oklch(0.18 0.02 78); border: none; border-radius: 8px; padding: 10px 22px; font-family: 'Geist Mono', monospace; font-size: 12px; letter-spacing: 0.06em; cursor: pointer;\\\" style-hover=\\\"filter: brightness(1.07);\\\"",
     1),
    ("phone bottom pad clears dock",
     "livePad: mob ? \\\"100px 0 110px\\\" : \\\"0\\\",",
     "livePad: mob ? \\\"100px 0 128px\\\" : \\\"0\\\",",
     1),
    ("classic commands",
     "sudo: \\\"nice try.\\\"",
     "sudo: \\\"nice try.\\\",\\n"
     "    ls: \\\"queue.app  zetamac.app  on-repeat.mp3  watching.txt  yosemite.png\\\",\\n"
     "    pwd: \\\"/users/daryl/os\\\",\\n"
     "    uname: \\\"DarylOS 1.0 (gold) — handcrafted, no dependencies\\\",\\n"
     "    vim: \\\"you live here now. :q! will not save you.\\\",\\n"
     "    touch: \\\"grass touched. streak intact.\\\"",
     1),
]

# The CSS half of the resize: the corner affordance, and content scroll for
# windows the user has given a fixed height. The max-height percentage only
# resolves once the resize code sets a height — against height: auto it
# computes away harmlessly. Phones stack windows and never resize.
DARYLOS_CSS = (
    "\\n  /* [build.py] DarylOS: resize affordance + content scroll for\\n"
    "     fixed-height windows. See build.py section 13. */\\n"
    "  div[style*='winPop']::after {\\n"
    "    content: '';\\n"
    "    position: absolute;\\n"
    "    right: 4px;\\n"
    "    bottom: 4px;\\n"
    "    width: 11px;\\n"
    "    height: 11px;\\n"
    "    border-right: 2px solid oklch(0.78 0.14 78 / 0.55);\\n"
    "    border-bottom: 2px solid oklch(0.78 0.14 78 / 0.55);\\n"
    "    border-radius: 0 0 5px 0;\\n"
    "    cursor: nwse-resize;\\n"
    "  }\\n"
    "  div[style*='winPop'] > div:last-child {\\n"
    "    overflow-y: auto;\\n"
    "    max-height: calc(100% - 41px);\\n"
    "    box-sizing: border-box;\\n"
    "  }\\n"
    "  @media (max-width: 760px) {\\n"
    "    div[style*='winPop']::after { display: none; }\\n"
    "    /* Six text chips run wider than six emoji tiles did; keep the dock\\n"
    "       inside the phone viewport. The z-index is the dock's only stable\\n"
    "       inline hook, same trick as the nav. */\\n"
    "    div[style*='z-index: 400'] { max-width: calc(100vw - 8px); gap: 4px !important; justify-content: center; padding: 6px 7px !important; }\\n"
    "    div[style*='z-index: 400'] > div { height: 30px !important; padding: 0 7px !important; font-size: 9.5px !important; }\\n"
    "  }\\n"
)

# ── 14. Accessibility: Experience rows by keyboard ───────────────────────────
# The six company rows respond only to mouse-enter and click. tabindex/role
# make them reachable by Tab (static attributes are safe to add — only new
# {{ tokens }} are impossible in the precompiled template), a11y.js translates
# Enter/Space on any div[role=button] into a click, and the gold
# focus-visible ring below makes keyboard position visible. sc-camel-on-click
# stays where it was, so mouse behavior is untouched.
A11Y_ROW_FROM = ('<div sc-camel-on-mouse-enter=\\"{{ w.activate }}\\" '
                 'sc-camel-on-click=\\"{{ w.activate }}\\" '
                 'style=\\"padding: 9px 0;')
A11Y_ROW_TO = ('<div tabindex=\\"0\\" role=\\"button\\" '
               'sc-camel-on-mouse-enter=\\"{{ w.activate }}\\" '
               'sc-camel-on-click=\\"{{ w.activate }}\\" '
               'style=\\"padding: 9px 0;')

A11Y_CSS = (
    "\\n  /* [build.py] Keyboard focus ring for rows promoted to buttons\\n"
    "     (see a11y.js). focus-visible only, so mouse clicks stay clean. */\\n"
    "  [role='button']:focus-visible {\\n"
    "    outline: 2px solid oklch(0.78 0.14 78 / 0.8);\\n"
    "    outline-offset: 4px;\\n"
    "    border-radius: 4px;\\n"
    "  }\\n"
)

# ── 10. Accessibility: language attribute ────────────────────────────────────
# Neither <html> carried a lang attribute. Screen readers use it to pick a
# pronunciation dictionary, so without it an English page may be read with the
# wrong phonetics; search engines use it too. Both tags need it: the outer one
# is what crawlers parse, and the template's is what actually becomes
# documentElement after the runtime swaps it in.
LANG = [
    ("<!DOCTYPE html>\n<html>\n<head>", '<!DOCTYPE html>\n<html lang="en">\n<head>'),
    ("<!DOCTYPE html>\\n<html><head>", '<!DOCTYPE html>\\n<html lang=\\"en\\"><head>'),
    # The icon link in the outer head is replaced along with documentElement, so
    # after the swap the browser falls back to requesting /favicon.ico and 404s.
    # The template needs its own copy.
    ('<html lang=\\"en\\"><head>\\n<meta charset=\\"utf-8\\">',
     '<html lang=\\"en\\"><head>\\n<meta charset=\\"utf-8\\">'
     '\\n<link rel=\\"icon\\" type=\\"image/png\\" href=\\"favicon.png\\">'
     '\\n<link rel=\\"apple-touch-icon\\" href=\\"favicon.png\\">'
     # theme-color has the same one-way problem in reverse: the outer head's
     # copy dies with the swap, so the mobile address-bar tint reverted at boot.
     '\\n<meta name=\\"theme-color\\" content=\\"#17181c\\">'),
]

# ── 10b. Drop the export's emoji favicon ───────────────────────────────────────
# The template's helmet carries its own <link rel="icon"> — a data: SVG of the
# mountain emoji — declared AFTER the favicon.png links injected above, so
# browsers that honour the last icon show the emoji instead of the committed
# "DE on gold" favicon. (That SVG is also malformed: the export writes
# sc-camel-view-box where viewBox should be.) Matched by regex because the
# data URI is regenerated with every export.
EMOJI_ICON_RE = r'(?:\\n)?<link rel=\\"icon\\" href=\\"data:image/svg\+xml[^>]*?>'

# ── 13. Noscript: real content instead of an apology ─────────────────────────────
# Crawlers and readers without JavaScript saw only "This page requires
# JavaScript to display." Give them the actual page in one card: the name and
# the site's own line, and the ways to reach Daryl (the Inbox needs JS).
NOSCRIPT_FROM = (
    '<div style="position:fixed;bottom:12px;left:12px;font:13px/1.4 '
    '-apple-system,BlinkMacSystemFont,sans-serif;color:#999;'
    'background:rgba(255,255,255,0.9);padding:6px 12px;border-radius:6px;'
    'box-shadow:0 1px 4px rgba(0,0,0,0.08);z-index:10000;">\n'
    '      This page requires JavaScript to display.\n'
    '    </div>'
)
NOSCRIPT_TO = (
    '<div style="position:fixed;inset:0;display:flex;align-items:center;'
    'justify-content:center;background:#17181c;color:#f0ede6;'
    "font-family:Georgia,'Times New Roman',serif;text-align:center;"
    'padding:24px;z-index:10001;">\n'
    '      <div style="max-width:34em;">\n'
    '        <h1 style="font-size:2em;font-weight:normal;letter-spacing:0.02em;">'
    'Daryl Echeazu</h1>\n'
    '        <p style="margin-top:0.8em;font-size:1.05em;line-height:1.6;color:#c7c4bc;">'
    + content_patches.DESCRIPTION + '</p>\n'
    '        <p style="margin-top:1.4em;font-size:0.95em;letter-spacing:0.04em;">'
    '<a style="color:#e8c46a;" href="' + content_patches.LINKEDIN_URL + '">LinkedIn</a> · '
    '<a style="color:#e8c46a;" href="' + content_patches.GITHUB_URL + '">GitHub</a> · '
    '<a style="color:#e8c46a;" href="mailto:' + content_patches.EMAIL + '">Email</a></p>\n'
    '        <p style="margin-top:1.6em;font-size:0.8em;letter-spacing:0.08em;color:#8b8880;">'
    'THE FULL SITE NEEDS JAVASCRIPT</p>\n'
    '      </div>\n'
    '    </div>'
)

# ── 9. Rotating headline word: quicker cycle ─────────────────────────────────
# The word changed every 7s with a 0.7s crossfade. Down to 4.5s with a 0.5s
# crossfade — noticeably livelier, still long enough to read a two-word phrase
# like "grinding LeetCode".
#
# The three values are coupled and must move together: the swap is scheduled
# with a timeout that has to outlast the CSS transition, otherwise the word
# changes while still partly visible and you see it pop mid-fade. Keeping the
# delay just above the transition (530ms vs 500ms) preserves that, matching the
# original's 730/700 relationship.
ROTATION = [
    # Cycle period only. The crossfade stays at the original 0.7s (and its
    # 730ms swap delay) — shortening it to 0.5s read as harried. The word
    # changes more often; each change is as gentle as it was.
    ("Date.now() / 7000", "Date.now() / 4500"),
]

# ── 8. Link previews (Open Graph / Twitter cards) ────────────────────────────
# Discord, iMessage, Slack, WhatsApp and Twitter fetch the URL and read meta
# tags WITHOUT running JavaScript. The bundler replaces documentElement at
# runtime, so anything in the template's <head> is invisible to them — these
# have to go in the raw outer <head> that ships in the file.
#
# og:image must be an absolute URL. social-preview.jpg lives at the repo root
# rather than under assets/, because the build wipes and rebuilds assets/.
SITE_URL = "https://darylecheazu.me"
SOCIAL_IMAGE = "social-preview.jpg"
SOCIAL_MARK = "<!-- [build.py] link preview -->"
SOCIAL_END = "<!-- [build.py] /link preview -->"
SOCIAL_TITLE = "Daryl Echeazu"
SOCIAL_DESC = content_patches.DESCRIPTION
SOCIAL_ALT = "Daryl Echeazu's site: El Capitan, Yosemite, with the site title over it."


def social_block(version):
    """Meta tags for link unfurling. `version` cache-busts the image: Discord
    and iMessage cache preview images hard, so a changed card needs a new URL."""
    img = "%s/%s?v=%d" % (SITE_URL, SOCIAL_IMAGE, version)
    return "\n".join([
        "  " + SOCIAL_MARK,
        '  <meta name="description" content="%s">' % SOCIAL_DESC,
        '  <link rel="canonical" href="%s/">' % SITE_URL,
        '  <meta property="og:type" content="website">',
        '  <meta property="og:site_name" content="%s">' % SOCIAL_TITLE,
        '  <meta property="og:title" content="%s">' % SOCIAL_TITLE,
        '  <meta property="og:description" content="%s">' % SOCIAL_DESC,
        '  <meta property="og:url" content="%s/">' % SITE_URL,
        '  <meta property="og:image" content="%s">' % img,
        '  <meta property="og:image:type" content="image/jpeg">',
        '  <meta property="og:image:width" content="1200">',
        '  <meta property="og:image:height" content="630">',
        '  <meta property="og:image:alt" content="%s">' % SOCIAL_ALT,
        '  <meta name="twitter:card" content="summary_large_image">',
        '  <meta name="twitter:title" content="%s">' % SOCIAL_TITLE,
        '  <meta name="twitter:description" content="%s">' % SOCIAL_DESC,
        '  <meta name="twitter:image" content="%s">' % img,
        '  <meta name="theme-color" content="#17181c">',
        # The template carries its own viewport, but it only takes effect after
        # the runtime swaps documentElement in. Without one here, phones lay
        # out the pre-swap document (the loading screen) at the default 980px.
        '  <meta name="viewport" content="width=device-width, initial-scale=1">',
        '  <link rel="icon" type="image/png" href="favicon.png">',
        '  <link rel="apple-touch-icon" href="favicon.png">',
        '  <script type="application/ld+json">%s</script>' % content_patches.person_jsonld(),
        "  " + SOCIAL_END,
    ])


# ── 7. Descenders on gradient text ───────────────────────────────────────────
# The rotating hero word and the scene quote are painted with a gradient via
# -webkit-background-clip: text, which paints only inside the PADDING box. Both
# set a bottom padding shallower than the italic serif's descenders, so the
# tails of g/j/p/q/y got no paint and rendered sheared flat. Verified by forcing
# "gjpqy" into the hero word: clipped at 0.18em, fully painted at 0.32em.
#
# Each fix keeps layout identical by pairing the extra padding with an equal
# negative margin (the hero word already does this; the quote gets one added,
# sized to preserve its current 0.15em of real spacing).
DESCENDERS = [
    ('padding: 0.05em 0.12em 0.18em 0.05em; margin: -0.05em -0.12em -0.18em -0.05em;',
     'padding: 0.05em 0.12em 0.34em 0.05em; margin: -0.05em -0.12em -0.34em -0.05em;'),
    ('padding: 0.05em 0.1em 0.15em 0.1em;',
     'padding: 0.05em 0.1em 0.34em 0.1em; margin-bottom: -0.19em;'),
]

# ── 6b. Recently: gold the Apple entry ───────────────────────────────────────
# The Recently list mixes plain entries with gold ones (`this.goldTextStyle`) —
# "Met Tim Cook and John Ternus" and "Zetamac PB hit 125" are gold, and joining
# Apple sat in plain grey between them. Wrapped exactly the way the Zetamac
# entry is, so it inherits the same colour rather than a hand-matched copy of it.
RECENTLY = [
    ('what: \\"Joined Apple as a Machine Learning Engineering intern.\\" }',
     'what: React.createElement(\\"span\\", { style: this.goldTextStyle }, '
     '\\"Joined Apple as a Machine Learning Engineering intern.\\") }'),
]

# ── 6. Trailing space at the bottom of scrolling pages ───────────────────────
# Each scrolling section carries a large bottom padding (70/60/80px). Under the
# wide-viewport zoom that is multiplied too, so scrolled fully to the bottom the
# last line of real content stopped 110-119px above the bottom edge on desktop
# (78-82px on phones) — the page visibly stops short of where it ends. Trim the
# bottom value only; the top and side padding are untouched.
PADS = [
    ('aboutPad: mob ? \\"104px 20px 60px\\" : \\"130px 40px 70px\\"',
     'aboutPad: mob ? \\"104px 20px 22px\\" : \\"130px 40px 18px\\"'),
    ('workPad: mob ? \\"104px 20px 60px\\" : \\"130px 48px 60px\\"',
     'workPad: mob ? \\"104px 20px 22px\\" : \\"130px 48px 18px\\"'),
    ('inboxPad: mob ? \\"104px 20px 60px\\" : \\"150px 40px 80px\\"',
     'inboxPad: mob ? \\"104px 20px 22px\\" : \\"150px 40px 24px\\"'),
]

# ── 7. Unfinished sections (--hide) ──────────────────────────────────────────
# `main` ships the finished site; DarylOS and the Inbox are still being worked
# on and live on `development` only. Rather than cut them out of the template —
# which is precompiled, so excising blocks means renumbering bindings — this
# removes the only two ways in: the nav's tab list, and the arrow-key order.
# The sections stay in the bundle, unreachable and inert, and a rebuild of
# `development` restores them by simply not passing the flag.
#
# Keyed by the tab id the app uses internally, not the label.
HIDEABLE = {              # the tab's entry in tabDefs (JSON-escaped)
    "live":  '[\\"live\\", \\"DarylOS\\"]',
    "inbox": '[\\"inbox\\", \\"INBOX\\"]',
}
# The arrow-key walk is a separate list and has to agree with the nav, or the
# hidden pages stay one keypress away.
KEY_ORDER_FROM = 'const order = [\\"home\\", \\"meanwhile\\", \\"work\\", \\"live\\", \\"inbox\\"];'
KEY_ORDER_FMT = 'const order = [%s];'

# ── 4. Mobile nav layout ─────────────────────────────────────────────────────
# The nav is grid-template-columns: 1fr auto 1fr — an empty third column so the
# tabs sit optically centred. That splits the leftover space evenly, so on a
# 390px phone the name column gets ~57px and "DARYL ECHEAZU" breaks mid-name
# onto two lines, making the bar tall and lopsided. On desktop there is enough
# slack that it never shows.
#
# Below 760px (the app's own `mob` breakpoint) give the name its natural width
# and let the tabs take the remainder. Done in CSS rather than a new binding,
# for the precompiled-template reason above; !important because the grid is set
# in an inline style attribute. The selector keys off the nav's z-index, which
# is the only stable thing about an inline-styled element.
NAV_CSS_ANCHOR = "\\n<\\u002Fstyle>\\n<\\u002Fhelmet>"
NAV_CSS = (
    VALLEY_CSS +
    EXPERIENCE_CSS +
    FROST_CSS +
    DARYLOS_CSS +
    A11Y_CSS +
    "\\n  /* [build.py] Scale the whole phone view up. The wrapper's zoom and\\n"
    "     height both resolve through --z, so overriding that one property\\n"
    "     scales everything uniformly — text, photos, shelf — exactly as the\\n"
    "     desktop zoom does. !important because --z is set in the inline style.\\n"
    "     The cost is layout width: at 393px an effective 351px is left, which\\n"
    "     is why the nav metrics below are tuned down to compensate (they still\\n"
    "     render larger than before, since the zoom scales them back up). */\\n"
    "  @media (max-width: 760px) {\\n"
    "    div[data-theme] { --z: 1.12 !important; }\\n"
    "  }\\n"
    "  /* [build.py] Hold the headline still as the rotating word changes.\\n"
    "     The word sits inline after \\\"occasionally\\\", so a long one wraps and the\\n"
    "     headline goes from two lines to three. The block is bottom-anchored,\\n"
    "     so the last line stays put but everything above it jumps a full line.\\n"
    "     Measured on a 393px phone: 2 lines for \\\"cooking\\\", 3 for \\\"touching\\n"
    "     grass\\\" and \\\"grinding LeetCode\\\".\\n"
    "\\n"
    "     Fixed by sizing the headline so even the longest word stays on line\\n"
    "     two, making it always two lines. Binary-searched per width: the\\n"
    "     largest size that keeps \\\"grinding LeetCode...\\\" inline is a steady\\n"
    "     7.49vw from 320px to 430px, so 7.3vw leaves a margin. The 44px cap is\\n"
    "     the original's and still clears at 600-759px.\\n"
    "\\n"
    "     The cost is a smaller headline on phones — about 19% down at 393px\\n"
    "     (35.4 -> 28.7 CSS px). It is set by the longest entry in rotWords, so\\n"
    "     shortening those in Claude Design would buy the size back. Phones\\n"
    "     only: desktop already measures two lines for every word. */\\n"
    "  @media (max-width: 760px) {\\n"
    "    h1 { font-size: clamp(22px, 7.3vw, 44px) !important; }\\n"
    "  }\\n"
    "  /* [build.py] Phone nav: keep the name on one line. */\\n"
    "  @media (max-width: 760px) {\\n"
    "    div[style*='z-index: 20'] { grid-template-columns: auto 1fr !important; }\\n"
    "    div[style*='z-index: 20'] > a { white-space: nowrap !important; }\\n"
    "  }\\n"
    "  /* [build.py] Narrow phones (<=400px): the name plus four tabs no longer\\n"
    "     fit on one line, so tighten the tab metrics rather than let the row\\n"
    "     wrap to two lines. */\\n"
    "  @media (max-width: 400px) {\\n"
    "    div[style*='z-index: 20'] {\\n"
    "      font-size: 10.4px !important;\\n"
    "      letter-spacing: 0.03em !important;\\n"
    "    }\\n"
    "    div[style*='z-index: 20'] > a { font-size: 12px !important; }\\n"
    "    div[style*='z-index: 20'] > span { gap: 6px !important; }\\n"
    "    /* The phone zoom leaves less layout width, so buy the nav's row back\\n"
    "       from the gutters instead of shrinking the type any further. */\\n"
    "    div[style*='z-index: 20'] {\\n"
    "      padding-left: 12px !important;\\n"
    "      padding-right: 12px !important;\\n"
    "    }\\n"
    "  }\\n"
    "  /* [build.py] Any title still too long for its spine gets an ellipsis\\n"
    "     rather than a hard mid-word cut, so it reads as deliberate. */\\n"
    "  span[style*='vertical-rl'] { text-overflow: ellipsis; }\\n"
    "  /* [build.py] The sticky panel sits directly under the nav so their bands\\n"
    "     read as one surface, with no strip of sharp scrolling content between\\n"
    "     them. The value is in the ZOOMED coordinate space, not screen pixels:\\n"
    "     the nav measures 56-57 physical px, which under the 1.12 phone zoom is\\n"
    "     50 CSS px here. Setting the screen figure leaves a 6px seam. Re-measure\\n"
    "     (and divide by the zoom) if the nav's type or padding changes. */\\n"
    "  /* [build.py] Phone shelf: the scene panel is a flex item that wraps\\n"
    "     BELOW the three-row bookshelf, landing ~1030px down — off screen, so\\n"
    "     you cannot see the stack and the scene you just tapped at the same\\n"
    "     time. Spines carry a click handler, so pin the panel above the shelf\\n"
    "     and let it stick while you scroll and tap. The inline top: 200px is a\\n"
    "     desktop offset and is pure harm here. */\\n"
    "  @media (max-width: 760px) {\\n"
    "    div[style*='top: 200px'] {\\n"
    "      order: -1 !important;\\n"
    "      position: sticky !important;\\n"
    "      top: 50px !important;\\n"
    "      /* Full-bleed across the section's 20px side padding, with the\\n"
    "         padding added back inside, so the band is a clean opaque strip\\n"
    "         that fully contains the panel. Otherwise shelf text scrolling\\n"
    "         past peeks down the sides and just under the tile. */\\n"
    "      margin: 0 -20px 22px !important;\\n"
    "      /* 26px, not 16: the cover carries an 18px offset drop-shadow that\\n"
    "         is not part of its box, so at 16px the grey backing poked 1px\\n"
    "         past the band's bottom edge and read as misaligned. */\\n"
    "      padding: 0 20px 26px !important;\\n"
    "      box-sizing: border-box !important;\\n"
    "      width: calc(100% + 40px) !important;\\n"
    "      z-index: 5 !important;\\n"
    "      /* Fully opaque: at 0.94 the shelf caption ghosted through the band\\n"
    "         as it scrolled under, which reads as text overlapping the image.\\n"
    "         Same colour as the page, so at rest the band is invisible. */\\n"
    "      background: oklch(0.13 0.005 260) !important;\\n"
    "    }\\n"
    "    /* The panel's inner row is sized for the desktop column: a 200px tile\\n"
    "       plus a 26px indent leaves the quote only 96px of a 350px panel, so\\n"
    "       it gets cut off. Shrink the tile and drop the indent. */\\n"
    "    div[style*='height: 330px'] {\\n"
    "      height: auto !important;\\n"
    "      padding-left: 0 !important;\\n"
    "      gap: 16px !important;\\n"
    "    }\\n"
    "    /* Two shapes appear here: a real cover <img> (225x350 natural, sized\\n"
    "       300px tall for the desktop column) and, before a spine is picked,\\n"
    "       a placeholder <div> tile. An earlier rule only matched the div, so\\n"
    "       the cover kept its full 300px and squeezed the quote into 144px.\\n"
    "       Size both: height only for the img, so its own aspect ratio is\\n"
    "       preserved and the art is never squashed or cropped. */\\n"
    "    div[style*='height: 330px'] > img {\\n"
    "      height: 235px !important;\\n"
    "      width: auto !important;\\n"
    "      max-width: 46% !important;\\n"
    "      flex: 0 0 auto !important;\\n"
    "    }\\n"
    "    div[style*='height: 330px'] > div:first-child {\\n"
    "      width: 151px !important;\\n"
    "      height: 235px !important;\\n"
    "      flex: 0 0 auto !important;\\n"
    "    }\\n"
    "    /* The mono caps labels are 9-11px, which is fine on a desktop column\\n"
    "       and too small to read on a phone. Lift them a step. Keyed off their\\n"
    "       letter-spacing so book spines — whose size is computed to fit the\\n"
    "       spine and would re-clip if enlarged — are not matched. */\\n"
    "    [style*='font-size: 9px'][style*='letter-spacing: 0.22em'] { font-size: 11px !important; }\\n"
    "    [style*='font-size: 10px'][style*='letter-spacing: 0.08em'] { font-size: 11.5px !important; }\\n"
    "    [style*='font-size: 11px'][style*='letter-spacing: 0.08em'] { font-size: 12.5px !important; }\\n"
    "    div[style*='height: 330px'] > div:last-child { padding: 0 4px !important; }\\n"
    "    /* The card is released by the bottom of its containing block — the\\n"
    "       shelf row — which ends right above the shelf's caption. That is\\n"
    "       where it should stop: the caption stays clear and the card is\\n"
    "       never caught half-scrolled with its cover art sheared by the nav.\\n"
    "       An earlier revision extended that range by 120px; on a real phone\\n"
    "       it rode up over the caption and the Recently heading, so it is\\n"
    "       gone and the natural release point stands. */\\n"
    "    /* The credit line is nowrap at 0.22em tracking — ~222px of text in a\\n"
    "       210px column, so it runs off the edge. Let it wrap and tighten. */\\n"
    "    div[style*='height: 330px'] div[style*='nowrap'] {\\n"
    "      white-space: normal !important;\\n"
    "      font-size: 10px !important;\\n"
    "      letter-spacing: 0.06em !important;\\n"
    "    }\\n"
    "  }\\n"
)

EXT_BY_MIME = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
    "image/webp": ".webp", "image/svg+xml": ".svg", "image/avif": ".avif",
    "font/woff2": ".woff2", "font/woff": ".woff", "font/ttf": ".ttf",
    "font/otf": ".otf", "text/javascript": ".js", "application/javascript": ".js",
    "text/css": ".css", "application/json": ".json",
}


def section(html, kind):
    """Extract the JSON text of a <script type="__bundler/KIND"> block."""
    m = re.search(r'<script type="__bundler/%s">(.*?)</script>' % kind, html, re.S)
    if not m:
        sys.exit("ERROR: missing __bundler/%s block — is this a Claude Design export?" % kind)
    return m


def safe_name(name):
    """Keep filenames tame: no directory traversal, no surprises."""
    name = os.path.basename(name.strip().replace("\\", "/"))
    return re.sub(r"[^A-Za-z0-9._-]", "_", name) or "asset"


def recompress_jpeg(raw, quality, max_edge=None):
    """Re-encode a JPEG smaller. If max_edge is set and the long edge exceeds
    it, downscale first: the layout is a 1280px frame zoomed at most 1.35x, so
    no non-hero photo ever renders anywhere near its native 2000px+, and the
    intrinsic size was pure payload. Returns raw unchanged on failure or if
    the untouched original is already smaller."""
    try:
        from PIL import Image
    except ImportError:
        return raw, "Pillow not installed"
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        resized = None
        if max_edge and max(im.size) > max_edge:
            before_px = "%dx%d" % im.size
            im.thumbnail((max_edge, max_edge), Image.LANCZOS)
            resized = "%s -> %dx%d" % (before_px, im.size[0], im.size[1])
        out = io.BytesIO()
        # progressive renders top-down on slow links; optimize runs a better
        # Huffman pass; EXIF/thumbnails are dropped by not passing them through.
        im.save(out, "JPEG", quality=quality, optimize=True, progressive=True)
        new = out.getvalue()
        # A resized image is kept even if it somehow encoded larger; matching
        # intrinsic size to display size is the point of the exercise.
        if resized or len(new) < len(raw):
            return new, resized
        return raw, "already smaller"
    except Exception as exc:
        return raw, "recompress failed: %s" % exc


# ── Routes ───────────────────────────────────────────────────────────────────
# Each tab gets a real page: about/index.html, experience/index.html. GitHub
# Pages is static, so /about only works if a file is there; each is the same
# app, which opens on the tab named by the path (content_patches routeTab).
# Root-relative URLs come from a <base href="/"> in both heads.
ROUTES = [("about", "About"), ("experience", "Experience")]
# What a link to each route unfurls as. The home card stays the site's own.
ROUTE_DESC = {
    "about": "Daryl Echeazu: CS + Math at UChicago, building Gemini Enterprise Agents at "
             "Google Cloud. A Roblox MMO at sixteen, Yosemite when he can get there, "
             "The Stacks, and anime one episode at a time.",
    "experience": "Daryl Echeazu's selected work: Google Cloud, Apple, Oracle Trading, "
                  "Scale AI, Texas A&M and Answer AI.",
}
BASE_TAG = '<base href="/">'
DARK_META_OUTER = '<meta name="darkreader-lock">\n  <meta name="color-scheme" content="dark">'
# Pages that are their own files, not this app: listed in the sitemap only.
# stacks/index.html is written by fetch_catalogue.py from stacks/anime.json.
PAGES = ["stacks", "book"]

# ── Images ───────────────────────────────────────────────────────────────────
# The hero is served as WebP at the width the screen needs (srcset), with the
# JPEG — capped at HERO_MAX_EDGE — as the fallback src and og:image. Other
# photos become WebP at --max-edge; logo PNGs shrink to what a 28px slot needs.
HERO_WIDTHS = (828, 1280, 1920)
HERO_MAX_EDGE = 1920
HERO_MARK_RE = r'<!-- \[build\.py\] hero: ([A-Za-z0-9._-]+) -->'
WEBP_PHOTO_Q = 80
WEBP_LOGO_Q = 90
LOGO_MAX_EDGE = 128       # rendered at most 28 CSS px; 4x covers zoom + Retina
PNG_MIN_BYTES = 64000     # leave small PNGs alone

# Latin subsets drawn on the home view; preloaded so text doesn't wait on them.
# (Geist Mono was here until labels moved to Newsreader; it's DarylOS-only now.)
PRELOAD_FONTS = {("Instrument Serif", "normal"), ("Instrument Serif", "italic"),
                 ("Newsreader", "normal")}


def hero_variant(hero_name, width):
    return "%s-%d.webp" % (os.path.splitext(hero_name)[0], width)


def optimize_assets(slim, assetdir, prefix, hero_name, max_edge):
    """Hero variants + WebP conversion, in place on assets/ and the manifest.
    Safe to rerun: converted files are skipped, variants only made if absent."""
    try:
        from PIL import Image
    except ImportError:
        return ["images: Pillow not installed — skipped (pip install pillow)"]
    notes = []
    for uuid, e in sorted(slim.items()):
        name = e.get("url", "").rsplit("/", 1)[-1]
        path = os.path.join(assetdir, name)
        if e["mime"] not in ("image/jpeg", "image/png"):
            continue
        webp = os.path.splitext(name)[0] + ".webp"
        if not os.path.isfile(path):
            # Converted by an earlier run whose index.html was not written:
            # point the manifest at the WebP rather than at a missing file.
            if name != hero_name and os.path.isfile(os.path.join(assetdir, webp)):
                slim[uuid] = {"mime": "image/webp", "url": "%s/%s" % (prefix, webp)}
                notes.append("%s: already converted -> %s" % (name, webp))
            continue
        im = Image.open(path)
        im.load()
        if name == hero_name:
            rgb = im.convert("RGB")
            for w in HERO_WIDTHS:
                dest = os.path.join(assetdir, hero_variant(name, w))
                if not os.path.exists(dest):
                    v = rgb if rgb.width <= w else rgb.resize(
                        (w, round(rgb.height * w / rgb.width)), Image.LANCZOS)
                    v.save(dest, "WEBP", quality=WEBP_PHOTO_Q, method=6)
                    notes.append("%s: %dpx WebP %.0f KB" % (name, v.width, os.path.getsize(dest) / 1e3))
            if max(im.size) > HERO_MAX_EDGE:
                before = os.path.getsize(path)
                rgb.thumbnail((HERO_MAX_EDGE, HERO_MAX_EDGE), Image.LANCZOS)
                rgb.save(path, "JPEG", quality=85, optimize=True, progressive=True)
                notes.append("%s: JPEG fallback capped at %dpx (%.0f -> %.0f KB)"
                             % (name, HERO_MAX_EDGE, before / 1e3, os.path.getsize(path) / 1e3))
            continue
        png = e["mime"] == "image/png"
        if png and os.path.getsize(path) < PNG_MIN_BYTES:
            continue
        before = os.path.getsize(path)
        cap = LOGO_MAX_EDGE if png else (max_edge or max(im.size))
        if max(im.size) > cap:
            im.thumbnail((cap, cap), Image.LANCZOS)
        if not png and im.mode != "RGB":
            im = im.convert("RGB")
        new = os.path.splitext(name)[0] + ".webp"
        im.save(os.path.join(assetdir, new), "WEBP",
                quality=WEBP_LOGO_Q if png else WEBP_PHOTO_Q, method=6)
        os.remove(path)
        slim[uuid] = {"mime": "image/webp", "url": "%s/%s" % (prefix, new)}
        notes.append("%s -> %s (%.0f -> %.0f KB)" % (name, new, before / 1e3,
                                                    os.path.getsize(os.path.join(assetdir, new)) / 1e3))
    return notes


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("export", help="Claude Design .html export to build from")
    ap.add_argument("--out", default=".", help="output directory (default: cwd)")
    ap.add_argument("--assets", default="assets", help="asset subdirectory name")
    ap.add_argument("--quality", type=int, default=85, help="JPEG quality (default: 85)")
    ap.add_argument("--no-recompress", action="store_true", help="extract byte-identical images")
    ap.add_argument("--max-edge", type=int, default=1600,
                    help="downscale JPEGs (except the hero) so their long edge is "
                         "at most this many pixels (default: 1600; 0 disables). "
                         "1600 covers the widest non-hero slot (the Valley's "
                         "~580 CSS px photo column) at 2x DPR with the 1.35 "
                         "zoom on top.")
    ap.add_argument("--card-version", type=int, default=1,
                    help="bump when social-preview.jpg changes; busts Discord/iMessage caches")
    ap.add_argument("--hide", default="",
                    help="comma-separated tabs to remove from the nav: %s. "
                         "main is built with --hide live,inbox; development with none."
                         % ",".join(sorted(HIDEABLE)))
    ap.add_argument("--strict", action="store_true",
                    help="fail (write nothing) if any patch reports SKIPPED")
    args = ap.parse_args()

    hide = [t.strip() for t in args.hide.split(",") if t.strip()]
    bad = [t for t in hide if t not in HIDEABLE]
    if bad:
        sys.exit("ERROR: --hide got unknown tab(s) %s; known: %s"
                 % (", ".join(bad), ", ".join(sorted(HIDEABLE))))

    with open(args.export, encoding="utf-8") as fh:
        html = fh.read()
    original_size = len(html.encode("utf-8"))

    # ── Zoom patch ───────────────────────────────────────────────────────────
    if ZOOM_TO_V1 in html:
        html = html.replace(ZOOM_TO_V1, ZOOM_TO)
        print("zoom patch  : upgraded (Firefox-safe)")
    elif ZOOM_TO in html:
        print("zoom patch  : already present")
    elif ZOOM_FROM in html:
        if html.count(ZOOM_FROM) != 1:
            sys.exit("ERROR: expected 1 root wrapper, found %d" % html.count(ZOOM_FROM))
        html = html.replace(ZOOM_FROM, ZOOM_TO)
        print("zoom patch  : applied")
    else:
        skip("zoom patch  : SKIPPED — wrapper style not found (Claude Design markup changed?)")

    # ── Nav blur ─────────────────────────────────────────────────────────────
    if BLUR_TO in html:
        print("nav blur     : already removed")
    elif BLUR_FROM in html:
        if html.count(BLUR_FROM) != 1:
            sys.exit("ERROR: expected 1 navBlur binding, found %d" % html.count(BLUR_FROM))
        html = html.replace(BLUR_FROM, BLUR_TO)
        print("nav blur     : removed (all tabs)")
    else:
        skip("nav blur     : SKIPPED — navBlur binding not found")

    # ── Nav background gradient ──────────────────────────────────────────────
    if NAVBG_TO in html:
        print("nav gradient : already present")
    elif NAVBG_FROM in html:
        html = html.replace(NAVBG_FROM, NAVBG_TO)
        print("nav gradient : applied")
    else:
        skip("nav gradient : SKIPPED — navBg binding not found")

    # ── About page snap (native off; about-snap.js takes over) ───────────────
    if SNAP_TO in html:
        print("about snap   : already native-off")
    elif SNAP_FROM in html:
        if html.count(SNAP_FROM) != 1:
            sys.exit("ERROR: expected 1 scroll-snap-type, found %d"
                     % html.count(SNAP_FROM))
        html = html.replace(SNAP_FROM, SNAP_TO)
        print("about snap   : native off, about-snap.js drives it")
    else:
        skip("about snap   : SKIPPED — scroll-snap-type not found")

    # ── DarylOS: house style + resizable windows ─────────────────────────────
    dos_done = dos_already = 0
    # content_patches adds accessibility attributes inside markup these
    # patches wrote; ignore them when checking for an already-applied patch.
    html_cmp = html.replace(content_patches.CLOSE_ATTRS_ESCAPED, "")
    for label, frm, to, want in DARYLOS:
        n = html.count(frm)
        # `to` first: some patches append to their anchor (to contains frm),
        # and checking n first re-applied those on every rebuild.
        if to in html or to in html_cmp:
            dos_already += 1
        elif n == want:
            html = html.replace(frm, to)
            dos_done += 1
        else:
            sys.exit("ERROR: darylos patch %r matched %d (want %d)"
                     % (label, n, want))
    print("darylos      : %d patched%s"
          % (dos_done,
             ", %d already" % dos_already if dos_already else ""))

    # ── Experience rows: keyboard access ─────────────────────────────────────
    if A11Y_ROW_TO in html:
        print("a11y rows    : already patched")
    elif A11Y_ROW_FROM in html:
        if html.count(A11Y_ROW_FROM) != 1:
            sys.exit("ERROR: expected 1 experience row, found %d"
                     % html.count(A11Y_ROW_FROM))
        html = html.replace(A11Y_ROW_FROM, A11Y_ROW_TO)
        print("a11y rows    : tabindex + role on company rows")
    else:
        skip("a11y rows    : SKIPPED — row markup not found")

    # ── Book spine fitting ───────────────────────────────────────────────────
    if SPINE_TO in html:
        print("spine fit    : already present")
    elif SPINE_FROM in html:
        html = html.replace(SPINE_FROM, SPINE_TO)
        print("spine fit    : applied")
    else:
        skip("spine fit    : SKIPPED — shelfBooks map not found")

    # ── Link preview meta ────────────────────────────────────────────────────
    block = social_block(args.card_version)
    if not os.path.isfile(os.path.join(os.path.abspath(args.out), SOCIAL_IMAGE)):
        skip("link preview : SKIPPED — %s missing at the site root" % SOCIAL_IMAGE)
    elif block in html:
        print("link preview : already present")
    elif SOCIAL_MARK in html:
        # Rebuild: swap the old block for the current one (copy may have
        # changed). Builds before SOCIAL_END existed end at the touch icon.
        old = re.escape("  " + SOCIAL_MARK) + r".*?(?:%s|%s)" % (
            re.escape(SOCIAL_END), re.escape('<link rel="apple-touch-icon" href="favicon.png">'))
        html = re.sub(old, lambda m: block, html, count=1, flags=re.S)
        print("link preview : refreshed (card v%d)" % args.card_version)
    else:
        m = re.search(r"</title>", html)
        if not m:
            skip("link preview : SKIPPED — no <title> in the outer head")
        else:
            html = html[:m.end()] + "\n" + block + html[m.end():]
            print("link preview : meta added (card v%d)" % args.card_version)

    # ── Base URL (outer head) ────────────────────────────────────────────────
    # First thing in the head, before any relative URL, so route pages one
    # folder down resolve loading.js, assets/ and covers/ from the root.
    if BASE_TAG in html[:html.index("</head>")]:
        print("base url     : already present")
    else:
        m = re.search(r'<meta charset="utf-8">', html)
        if m:
            html = html[:m.end()] + "\n  " + BASE_TAG + html[m.end():]
            print("base url     : <base href=\"/\"> added")
        else:
            skip("base url     : SKIPPED — no <meta charset> to anchor to")

    # ── Dark Reader opt-out (outer head) ─────────────────────────────────────
    # The template's head carries the same two metas (content_patches); the
    # outer head needs them too so the extension stands down before the swap.
    if DARK_META_OUTER in html[:html.index("</head>")]:
        print("dark reader  : already present")
    else:
        html = html.replace(BASE_TAG, BASE_TAG + "\n  " + DARK_META_OUTER, 1)
        print("dark reader  : darkreader-lock + color-scheme metas added")

    # ── Loose scripts (outer head) ───────────────────────────────────────────
    # Remove whatever an earlier build injected, then insert the current set:
    # each file independently, so deleting one never drops the others.
    html = re.sub(SCRIPT_TAG_RE, "", html)
    tags, missing = [], []
    for name, deferred in SCRIPTS:
        if os.path.isfile(os.path.join(os.path.abspath(args.out), name)):
            tags.append('  <script%s src="%s"></script>' % (" defer" if deferred else "", name))
        else:
            missing.append(name)
    m = re.search(r"</title>", html)
    if not m:
        skip("scripts      : SKIPPED — no <title> to anchor to")
    elif tags:
        html = html[:m.end()] + "\n" + "\n".join(tags) + html[m.end():]
        print("scripts      : %d injected (all but loading.js deferred)%s"
              % (len(tags), "; not found: " + ", ".join(missing) if missing else ""))

    # ── Language attribute ───────────────────────────────────────────────────
    ln = 0
    # content_patches puts <base href="/"> first in the template head; ignore it
    # when checking whether these head patches are already applied.
    html_nobase = html.replace('<head>\\n<base href=\\"/\\">\\n', '<head>\\n')
    # Likewise the Dark Reader opt-out metas content_patches slots in after charset.
    html_nobase = html_nobase.replace('<meta name=\\"darkreader-lock\\">\\n<meta name=\\"color-scheme\\" content=\\"dark\\">\\n', '')
    for frm, to in LANG:
        if to in html or to in html_nobase:
            ln += 1
        elif frm in html:
            html = html.replace(frm, to, 1)
            ln += 1
        else:
            skip("lang attr    : SKIPPED — an <html> tag did not match")
    print("lang attr    : %d of %d html tags tagged" % (ln, len(LANG)))

    # ── Emoji favicon ────────────────────────────────────────────────────────
    html, en = re.subn(EMOJI_ICON_RE, "", html, count=1)
    print("emoji icon   : removed" if en else "emoji icon   : none present")

    # ── Noscript ─────────────────────────────────────────────────────────────
    old_card = re.compile(r'(<noscript>\s*<style>[^<]*</style>\s*)'
                          r'(<div style="position:fixed;inset:0;.*?\n    </div>)(\s*</noscript>)', re.S)
    if NOSCRIPT_TO in html:
        print("noscript     : already patched")
    elif NOSCRIPT_FROM in html:
        html = html.replace(NOSCRIPT_FROM, NOSCRIPT_TO, 1)
        print("noscript     : real content added")
    elif old_card.search(html):
        html = old_card.sub(lambda m: m.group(1) + NOSCRIPT_TO + m.group(3), html, count=1)
        print("noscript     : card refreshed")
    else:
        skip("noscript     : SKIPPED — stock notice not found")

    # ── Rotating headline word ───────────────────────────────────────────────
    rn = 0
    for frm, to in ROTATION:
        if to in html:
            rn += 1
        elif frm in html:
            if html.count(frm) != 1:
                sys.exit("ERROR: rotation string %r appears %d times" % (frm[:30], html.count(frm)))
            html = html.replace(frm, to)
            rn += 1
        else:
            skip("word cycle   : SKIPPED — %r not found" % frm[:30])
    print("word cycle   : %d of %d values retimed" % (rn, len(ROTATION)))

    # ── Gradient-text descenders ─────────────────────────────────────────────
    dn = 0
    for frm, to in DESCENDERS:
        if to in html:
            dn += 1
        elif frm in html:
            html = html.replace(frm, to)
            dn += 1
        else:
            skip("descenders   : SKIPPED — a gradient-text padding not found")
    print("descenders   : %d of %d gradient texts un-clipped" % (dn, len(DESCENDERS)))

    # ── Recently: gold the Apple entry ───────────────────────────────────────
    gn = 0
    for frm, to in RECENTLY:
        if to in html:
            gn += 1
        elif frm in html:
            if html.count(frm) != 1:
                sys.exit("ERROR: Recently entry %r appears %d times"
                         % (frm[:40], html.count(frm)))
            html = html.replace(frm, to)
            gn += 1
        else:
            skip("recently    : SKIPPED — %r not found" % frm[:40])
    print("recently    : %d of %d entries golded" % (gn, len(RECENTLY)))

    # ── Bottom padding of scrolling pages ────────────────────────────────────
    done = sum(1 for _, to in PADS if to in html)
    for frm, to in PADS:
        if to in html:
            continue
        if frm in html:
            html = html.replace(frm, to)
            done += 1
        else:
            skip("bottom pad   : SKIPPED — %s not found" % frm.split(":")[0])
    print("bottom pad   : %d of %d sections trimmed" % (done, len(PADS)))

    # ── Phone nav layout ─────────────────────────────────────────────────────
    if NAV_CSS in html:
        print("phone nav   : already patched")
    elif NAV_CSS_ANCHOR in html:
        if html.count(NAV_CSS_ANCHOR) != 1:
            sys.exit("ERROR: expected 1 stylesheet anchor, found %d" % html.count(NAV_CSS_ANCHOR))
        html = html.replace(NAV_CSS_ANCHOR, NAV_CSS + NAV_CSS_ANCHOR)
        print("phone nav   : patched")
    else:
        skip("phone nav   : SKIPPED — stylesheet anchor not found")

    # ── Hidden sections ──────────────────────────────────────────────────────
    if hide:
        for tab in hide:
            entry = HIDEABLE[tab]
            # Remove the entry with whichever separator it has: ", " before it
            # if it is last in the list, after it otherwise.
            for frm in (", " + entry, entry + ", "):
                if frm in html:
                    html = html.replace(frm, "", 1)
                    break
            else:
                if entry not in html:
                    continue                # already hidden by an earlier build
                sys.exit("ERROR: --hide %s could not find its nav entry; the "
                         "export's tabDefs changed and this patch needs updating." % tab)
        keep = [t for t in ["home", "meanwhile", "work", "live", "inbox"] if t not in hide]
        want_order = KEY_ORDER_FMT % ", ".join('\\"%s\\"' % t for t in keep)
        # Match any order list, not just the export's: a built file already
        # has one rewritten by an earlier --hide.
        order_re = r'const order = \[(?:\\"[a-z]+\\"(?:, )?)+\];'
        if want_order in html:
            pass                            # already reordered
        elif len(re.findall(order_re, html)) != 1:
            sys.exit("ERROR: --hide could not find the arrow-key order; hidden "
                     "tabs would stay reachable by keyboard.")
        else:
            html = re.sub(order_re, lambda m: want_order, html, count=1)
        print("hidden tabs  : %s (nav + arrow keys)" % ", ".join(hide))
    else:
        print("hidden tabs  : none — full site")

    # ── Parse bundle sections ────────────────────────────────────────────────
    manifest = json.loads(section(html, "manifest").group(1))
    id2uuid = {e["id"]: e["uuid"] for e in json.loads(section(html, "ext_resources").group(1))}
    template = section(html, "template").group(1)

    pages = json.loads(section(html, "page_order").group(1))
    if pages:
        sys.exit("ERROR: nested page bundles present (%d); extraction not supported." % len(pages))

    # The app already falls back to "assets/<name>" when window.__resources is
    # missing, so reusing those names keeps the fallbacks valid.
    fallback = dict(re.findall(
        r'\(window\.__resources\|\|\{\}\)\.(res\d+)\|\|\\"assets/([^"\\]+)', template))
    uuid2name = {id2uuid[rid]: nm for rid, nm in fallback.items() if rid in id2uuid}

    # A built index.html has no inlined data left. There is nothing to
    # extract, and wiping assets/ would delete the only copy of every file.
    built = not any("data" in e for e in manifest.values())

    # The hero photograph fills the frame edge to edge. An export names it in
    # the template's og:image (authored in Claude Design); a build records it
    # in a marker, because content_patches points og:image at the social card.
    hm = re.search(r'og:image[^>]*?assets/([A-Za-z0-9._-]+' + chr(92) + '.jpe?g)', template)
    hero_name = hm.group(1) if hm else None
    if not hero_name:
        mm = re.search(HERO_MARK_RE, html)
        hero_name = mm.group(1) if mm else None
    if not hero_name:
        skip("hero         : SKIPPED — could not identify the hero image")
    hero_uuid = None
    for u, e in manifest.items():
        nm = e["url"].rsplit("/", 1)[-1] if "url" in e else safe_name(uuid2name.get(u, ""))
        if hero_name and nm == hero_name:
            hero_uuid = u

    # ── Template patches (content_patches.py) ────────────────────────────────
    tmpl_m = section(html, "template")
    raw_t = tmpl_m.group(1)
    lead, core = raw_t[:len(raw_t) - len(raw_t.lstrip())], raw_t.strip()
    trail = raw_t[len(raw_t.rstrip()):]
    srcset = (", ".join("%s/%s %dw" % (args.assets, hero_variant(hero_name, w), w)
                        for w in HERO_WIDTHS) if hero_name else None)
    text, patched = content_patches.apply(
        content_patches.decode(core), hero_uuid=hero_uuid, hero_srcset=srcset,
        covers_dir=os.path.join(os.path.abspath(args.out), "covers"),
        social_image="%s/%s?v=%d" % (SITE_URL, SOCIAL_IMAGE, args.card_version))
    html = (html[:tmpl_m.start(1)] + lead + content_patches.encode(text) + trail
            + html[tmpl_m.end(1):])
    print("content      : %d applied, %d already present"
          % (len(patched.applied), len(patched.already)))
    for problem in patched.problems:
        skip("content      : SKIPPED — " + problem)

    # Props edited in Claude Design ship in the public bundle. A token or key
    # with a non-empty default is a leaked secret, so refuse to build.
    for m in re.finditer(r'&quot;(\w*(?:[Tt]oken|[Ss]ecret|[Aa]pi[Kk]ey)\w*)&quot;:\{[^}]*?'
                         r'&quot;default&quot;:&quot;(?!&quot;)', html):
        sys.exit("ERROR: Claude Design prop %r has a non-empty default; it would be "
                 "published in index.html. Clear it before building." % m.group(1))

    # Fail before anything on disk changes: the steps below rewrite assets/.
    if args.strict and SKIPS:
        sys.exit("ERROR: --strict and %d patch(es) were skipped; nothing written:\n  %s"
                 % (len(SKIPS), "\n  ".join(SKIPS)))

    outdir = os.path.abspath(args.out)
    assetdir = os.path.join(outdir, args.assets)
    slim, used, saved_bytes, notes = {}, set(), 0, []
    total_raw = 0

    if built:
        slim = dict(manifest)
        print("assets       : already extracted (rebuilding a built index.html)")
    else:
        if os.path.isdir(assetdir):
            shutil.rmtree(assetdir)      # stale assets from a previous export
        os.makedirs(assetdir, exist_ok=True)

    for uuid, entry in ([] if built else sorted(manifest.items())):
        if "data" not in entry:
            slim[uuid] = entry           # already externalized
            continue
        raw = base64.b64decode(entry["data"])
        if entry.get("compressed"):
            raw = gzip.decompress(raw)
        before = len(raw)

        mime = entry["mime"]
        # The filename is decided before recompression so the hero can be
        # treated differently by name.
        name = uuid2name.get(uuid) or (uuid + EXT_BY_MIME.get(mime, ".bin"))
        name = safe_name(name)
        stem, ext = os.path.splitext(name)
        n = 2
        while name in used:              # never silently overwrite
            name = "%s-%d%s" % (stem, n, ext)
            n += 1
        used.add(name)

        # Other photos are written as-is: optimize_assets() below turns them
        # into WebP straight from the original, avoiding a JPEG generation.
        if mime == "image/jpeg" and name == hero_name and not args.no_recompress:
            raw, why = recompress_jpeg(raw, args.quality)
            if why:
                notes.append("%s: %s" % (name, why))
        saved_bytes += before - len(raw)

        with open(os.path.join(assetdir, name), "wb") as fh:
            fh.write(raw)
        slim[uuid] = {"mime": mime, "url": "%s/%s" % (args.assets, name)}

    if not args.no_recompress:
        notes += optimize_assets(slim, assetdir, args.assets, hero_name, args.max_edge)
    total_raw = sum(os.path.getsize(os.path.join(outdir, e["url"]))
                    for e in slim.values() if os.path.isfile(os.path.join(outdir, e.get("url", ""))))

    # ── Rewrite manifest + runtime ───────────────────────────────────────────
    slim_json = json.dumps(slim, indent=None, sort_keys=True)
    if "</script>" in slim_json:
        sys.exit("ERROR: manifest JSON would break out of its script tag")
    man_m = section(html, "manifest")
    html = html[:man_m.start(1)] + "\n" + slim_json + "\n" + html[man_m.end(1):]

    # ── Preloads (outer head) ────────────────────────────────────────────────
    # Everything the first paint waits on, fetched with the first bytes of the
    # page instead of being discovered one step at a time (HTML -> unpack ->
    # runtime -> React -> mount -> hero/fonts):
    #   - the hero, at the size this screen will use (imagesrcset)
    #   - the DC runtime and React, which load in sequence otherwise
    #   - the latin subsets of the fonts the home view draws with
    # This runs AFTER the manifest rewrite above: that splice uses match
    # offsets captured earlier, and inserting into html before it would shift
    # them (learned the hard way — the first attempt corrupted the bundle).
    head_end = html.index("</head>")
    head = re.sub(r'\n[ \t]*<link rel="preload"[^>]*>', "", html[:head_end])
    head = re.sub(r'\n[ \t]*' + HERO_MARK_RE, "", head)
    lines = []
    if hero_name:
        lines.append("  <!-- [build.py] hero: %s -->" % hero_name)
        lines.append('  <link rel="preload" as="image" href="%s/%s" imagesrcset="%s" '
                     'imagesizes="100vw" fetchpriority="high">' % (args.assets, hero_name, srcset))
    url_of = lambda u: slim.get(u, {}).get("url")
    rt = re.search(r'<script src="([0-9a-f-]{36})">', text)
    for u in ([rt.group(1)] if rt else []) + [v for k, v in id2uuid.items() if "react" in k]:
        if url_of(u):
            lines.append('  <link rel="preload" as="script" href="%s">' % url_of(u))
    for fam, style, u, rng in re.findall(
            r"@font-face \{\s*font-family: '([^']+)';\s*font-style: (\w+);[^}]*?"
            r'src: url\("([0-9a-f-]{36})"\)[^}]*?unicode-range: ([^;]+);', text):
        if (fam, style) in PRELOAD_FONTS and rng.startswith("U+0000-00FF") and url_of(u):
            lines.append('  <link rel="preload" as="font" type="font/woff2" href="%s" crossorigin>'
                         % url_of(u))
    # After the viewport meta (inside the link-preview block): a preload's
    # imagesrcset is resolved when it is parsed, and before the viewport meta
    # a phone is still laid out 980px wide — it would fetch the 1920px hero.
    tm = re.search(re.escape(SOCIAL_END), head) or re.search(r"</title>", head)
    if tm:
        head = head[:tm.end()] + "\n" + "\n".join(lines) + head[tm.end():]
        print("preloads     : %d (hero, runtime/React, fonts)" % len(lines))
    else:
        skip("preloads     : SKIPPED — no <title> anchor")
    html = head + html[head_end:]

    if RUNTIME_TO in html:
        print("runtime     : already patched")
    elif RUNTIME_FROM in html:
        if html.count(RUNTIME_FROM) != 1:
            sys.exit("ERROR: expected 1 decode site, found %d" % html.count(RUNTIME_FROM))
        html = html.replace(RUNTIME_FROM, RUNTIME_TO)
        print("runtime     : patched")
    else:
        sys.exit("ERROR: could not find the asset decode loop to patch")

    # ── Sanity gate ──────────────────────────────────────────────────────────
    # The template is a JSON string inside a <script> tag. A patch that injects
    # a raw newline, an unescaped quote, or a literal "</" silently produces a
    # file that parses as HTML but explodes at JSON.parse, leaving a blank page.
    # Cheap to check, so never ship without checking.
    for kind in ("template", "manifest", "ext_resources", "page_order"):
        text = section(html, kind).group(1)
        try:
            json.loads(text)
        except ValueError as exc:
            sys.exit("ERROR: %s block is not valid JSON after patching (%s).\n"
                     "       A patch probably injected a raw newline or quote."
                     % (kind, exc))
    if "</" in section(html, "template").group(1):
        sys.exit("ERROR: template contains a literal '</' — it would terminate "
                 "its own <script> tag. Escape it as '<\\\\u002F'.")

    if args.strict and SKIPS:
        sys.exit("ERROR: --strict and %d patch(es) were skipped; nothing written:\n  %s"
                 % (len(SKIPS), "\n  ".join(SKIPS)))

    index = os.path.join(outdir, "index.html")
    with open(index, "w", encoding="utf-8", newline="") as fh:
        fh.write(html)

    # ── Route pages ─────────────────────────────────────────────────────────
    # Same document; its own title and canonical, and no hero preload (those
    # tabs don't show the hero, so it would be a wasted download).
    for slug, label in ROUTES:
        page = html
        url = "%s/%s/" % (SITE_URL, slug)
        title = "%s · Daryl Echeazu" % label
        swaps = [('<title>Daryl Echeazu</title>', '<title>%s</title>' % title)]
        # The outer head only (the template's copies are \"-escaped, so the
        # plain-quoted forms never match them): the card for a link to this
        # page names the page, not just the site.
        for attr, prop in (("property", "og:title"), ("name", "twitter:title")):
            swaps.append(('<meta %s="%s" content="%s">' % (attr, prop, SOCIAL_TITLE),
                          '<meta %s="%s" content="%s">' % (attr, prop, title)))
        for attr, prop in (("name", "description"), ("property", "og:description"), ("name", "twitter:description")):
            if slug in ROUTE_DESC:
                swaps.append(('<meta %s="%s" content="%s">' % (attr, prop, SOCIAL_DESC),
                              '<meta %s="%s" content="%s">' % (attr, prop, ROUTE_DESC[slug])))
        for frm, to in swaps:
            page = page.replace(frm, to, 1)
        for q in ('"', '\\"'):
            page = page.replace('rel=%scanonical%s href=%s%s/%s' % (q, q, q, SITE_URL, q),
                                'rel=%scanonical%s href=%s%s%s' % (q, q, q, url, q))
            page = page.replace('property=%sog:url%s content=%s%s/%s' % (q, q, q, SITE_URL, q),
                                'property=%sog:url%s content=%s%s%s' % (q, q, q, url, q))
        head_end = page.index("</head>")
        page = re.sub(r'\n[ \t]*<link rel="preload" as="image"[^>]*>', "", page[:head_end]) + page[head_end:]
        os.makedirs(os.path.join(outdir, slug), exist_ok=True)
        with open(os.path.join(outdir, slug, "index.html"), "w", encoding="utf-8", newline="") as fh:
            fh.write(page)
    print("routes       : %s" % ", ".join("/%s/" % s for s, _ in ROUTES))

    # The sitemap's lastmod was edited by hand and drifted; stamp it.
    sitemap = os.path.join(outdir, "sitemap.xml")
    if os.path.isfile(sitemap):
        xml = open(sitemap, encoding="utf-8").read()
        today = date.today().isoformat()
        urls = ["%s/" % SITE_URL] + ["%s/%s/" % (SITE_URL, s) for s, _ in ROUTES] + ["%s/%s/" % (SITE_URL, s) for s in PAGES]
        xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
               '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
               + "".join("  <url><loc>%s</loc><lastmod>%s</lastmod></url>\n" % (u, today) for u in urls)
               + "</urlset>\n")
        with open(sitemap, "w", encoding="utf-8") as fh:
            fh.write(xml)

    new_size = len(html.encode("utf-8"))
    if SKIPS:
        print("\n%d patch(es) SKIPPED — rerun with --strict to make this fatal." % len(SKIPS))
    print("\nassets      : %d files, %.2f MB in %s/" % (len(slim), total_raw / 1e6, args.assets))
    if saved_bytes:
        print("recompressed: saved %.2f MB" % (saved_bytes / 1e6))
    for n in notes:
        print("              note: %s" % n)
    print("index.html  : %.2f MB -> %.1f KB  (%.1fx smaller)"
          % (original_size / 1e6, new_size / 1e3, original_size / max(new_size, 1)))
    print("initial load: %.2f MB -> %.1f KB before first paint"
          % (original_size / 1e6, new_size / 1e3))


if __name__ == "__main__":
    main()
