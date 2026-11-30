#!/usr/bin/env python3
"""Relight the home-page photo of El Capitan into a day: 05:00 to 22:00 in one
clip, for the booking page (book/) to scrub as the visitor hovers time slots.

The sky is masked and rebuilt as a gradient that keeps the photo's clouds; the
land is exposed, tinted and lit per hour from a handful of keyframes; stars come
out at night. Nothing moves but the light.

    python3 relight.py            # writes book/day.mp4 (1600x900) and book/day-small.mp4 (960x540)
    python3 relight.py stills     # a contact sheet of keyframes, for tuning

Needs numpy, Pillow and imageio-ffmpeg (python3 -m pip install --user numpy pillow imageio-ffmpeg).
The clip runs SEC_PER_HOUR seconds per hour from H0; book/index.html uses the same numbers.
"""
import sys, os, subprocess, math
import numpy as np
from PIL import Image, ImageFilter
from multiprocessing import Pool
import imageio_ffmpeg

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, 'assets', 'cmp-pasted-1786399118930-0.jpg')
OUT = os.path.join(HERE, 'book')

def sky_mask():
    """Which pixels are sky: blue or smooth-white, flood-filled from the top edge,
    never below the hand-traced skyline of the distant cliffs on the left."""
    src = Image.open(SRC).convert('RGB')
    a = np.asarray(src).astype(np.float32)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    mx = a.max(-1); mn = a.min(-1)
    h, w = r.shape
    yy, xx = np.mgrid[0:h, 0:w]
    blue = (b > r + 35) & (b > g + 8)
    gray = Image.fromarray((0.299*r+0.587*g+0.114*b).astype(np.uint8))
    gs = np.asarray(gray.filter(ImageFilter.GaussianBlur(3))).astype(np.float32)
    g2 = np.asarray(Image.fromarray(np.clip((np.asarray(gray).astype(np.float32)**2)/255, 0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(3))).astype(np.float32)*255
    std = np.sqrt(np.clip(g2 - gs**2, 0, None))
    white = (mn > 200) & (mx - mn < 45) & (std < 14)
    pts = [(0,552),(120,540),(240,545),(300,538),(360,548),(430,566),(500,582),(560,590),(600,600)]
    sky_line = np.interp(np.arange(w), [p[0] for p in pts], [p[1] for p in pts])
    cut = (xx < 600) & (yy > sky_line[None, :] - 4)   # distant cliffs on the left are never sky
    cand = (blue | white) & ~cut
    loose = (blue | ((mn > 165) & (mx - mn < 70))) & ~cut
    s = 4
    c = cand[::s, ::s]
    m = np.zeros_like(c); m[0] = c[0]
    for i in range(4000):
        d = m.copy()
        d[1:] |= m[:-1]; d[:-1] |= m[1:]; d[:, 1:] |= m[:, :-1]; d[:, :-1] |= m[:, 1:]
        d &= c
        if (d == m).all(): break
        m = d
    mfull = np.asarray(Image.fromarray((m*255).astype(np.uint8)).resize((w, h), Image.NEAREST)) > 0
    mfull = np.asarray(Image.fromarray((mfull*255).astype(np.uint8)).filter(ImageFilter.MaxFilter(15))) > 0
    sky = mfull & loose
    # close small holes (cloud edges) then reopen
    sky = np.asarray(Image.fromarray((sky*255).astype(np.uint8)).filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(5))) > 0
    sky = np.asarray(Image.fromarray((sky*255).astype(np.uint8)).filter(ImageFilter.MinFilter(7))) > 0
    skyf = np.asarray(Image.fromarray((sky*255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.0))).astype(np.float32)/255
    return skyf

Y0, Y1 = 60, 1140                       # 1920x1080 crop out of the 1920x1280 photo
FPS = 12
H0, H1 = 5.0, 22.0                      # the clip runs 05:00 -> 22:00
SEC_PER_HOUR = 1.25

img = np.asarray(Image.open(SRC).convert('RGB')).astype(np.float32)[Y0:Y1] / 255.0
sky = sky_mask()[Y0:Y1][..., None]
H, W = img.shape[:2]
def luma(a): return a[..., 0]*0.299 + a[..., 1]*0.587 + a[..., 2]*0.114
lum = luma(img)

# --- sky analysis: a per-row blue baseline, clouds are what rises above it ---
blue_px = (img[..., 2] > img[..., 0] + 0.14) & (sky[..., 0] > 0.5)
row_base = np.zeros(H, np.float32)
for y in range(H):
    v = lum[y][blue_px[y]]
    row_base[y] = np.median(v) if v.size > 50 else (row_base[y-1] if y else 0.5)
# smooth and extend the baseline down past the last sky row
rb = np.asarray(Image.fromarray((row_base*255).astype(np.uint8).reshape(-1,1)).filter(ImageFilter.GaussianBlur(12))).astype(np.float32).reshape(-1)/255
cloud = np.clip((lum - rb[:, None] - 0.04) / 0.22, 0, 1) * sky[..., 0]
cloud = np.asarray(Image.fromarray((cloud*255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.0))).astype(np.float32)/255
cloud = cloud[..., None]
cloud_tex = np.clip((lum - 0.45) / 0.55, 0, 1)[..., None]     # shading inside the clouds
sky_rows = np.where(sky[..., 0].max(1) > 0.5)[0]
horizon = np.zeros(W, np.float32)
for x in range(W):
    r = np.where(sky[:, x, 0] > 0.5)[0]
    horizon[x] = r.max() if r.size else sky_rows.max()
kern = np.ones(61, np.float32) / 61
horizon = np.convolve(np.pad(horizon, 30, mode='edge'), kern, mode='valid')
yy = np.arange(H, dtype=np.float32)[:, None]
xx = np.arange(W, dtype=np.float32)[None, :]
ny = np.clip(yy / np.maximum(horizon[None, :], 1), 0, 1)[..., None]   # 0 at the top, 1 at the skyline
nx = (xx / W)[..., None]

# stars
rng = np.random.default_rng(7)
N = 1500
sx = rng.integers(0, W, N); sy = (rng.random(N) ** 1.6 * H * 0.6).astype(int)
sb = rng.random(N) ** 1.8 * 1.1 + 0.15; sp = rng.random(N) * 6.28; sf = rng.random(N) * 3 + 1
star_base = np.zeros((H, W), np.float32)
big = sb > 0.6
star_base[sy, sx] = sb
star_base[sy[big], np.minimum(sx[big]+1, W-1)] += sb[big]*0.5
star_base[np.minimum(sy[big]+1, H-1), sx[big]] += sb[big]*0.5
star_base = np.asarray(Image.fromarray((np.clip(star_base,0,1)*255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(0.6))).astype(np.float32)/255
star_mask = (sky[..., 0] * (1 - cloud[..., 0]) ** 2)

# --- the day, as keyframes ---
# hour: exposure, land tint, saturation, zenith, horizon, cloud colour, stars, glow (strength, x, y)
K = [
 (5.00, .19, (.72,.80,1.12), .40, (6,9,26),    (22,26,58),   (26,30,48),   1.0, (0.0, .80, .22)),
 (5.60, .20, (.78,.84,1.08), .45, (10,16,44),  (110,62,78),  (90,60,80),   .6,  (.35, .80, .24)),
 (6.40, .30, (1.0,.90,.92),  .70, (36,56,118), (236,150,108),(250,170,130),0,   (.95, .80, .24)),
 (7.50, .62, (1.06,.99,.92), .88, (66,116,198),(206,198,190),(255,236,214),0,   (.55, .80, .24)),
 (9.00, .88, (1.03,1.0,.98), .97, (58,120,212),(172,204,236),(255,252,246),0,   (.2,  .80, .24)),
 (12.0, 1.0, (1,1,1),        1.0, (44,108,214),(166,200,236),(255,255,255),0,   (0,   .50, .10)),
 (15.5, 1.0, (1.02,1.0,.97), 1.0, (48,110,210),(176,202,232),(255,252,246),0,   (.15, .12, .42)),
 (17.5, .94, (1.06,1.0,.90), 1.05,(60,108,192),(214,190,168),(255,240,214),0,   (.4,  .12, .42)),
 (18.6, .74, (1.14,.95,.78), 1.1, (46,76,152), (240,148,86), (255,196,140),0,   (.95, .12, .42)),
 (19.5, .40, (1.10,.84,.80), .85, (22,28,82),  (196,88,70),  (190,100,90), .1,  (.7,  .12, .42)),
 (20.3, .24, (.86,.85,1.06), .58, (10,14,40),  (66,38,68),   (56,40,66),   .55, (.25, .12, .42)),
 (21.2, .19, (.74,.81,1.12), .42, (6,9,26),    (22,26,58),   (26,30,48),   .95, (0,   .12, .42)),
 (22.0, .19, (.72,.80,1.12), .40, (6,9,26),    (22,26,58),   (26,30,48),   1.0, (0,   .12, .42)),
]
def smooth(t): return t*t*(3-2*t)
def params(hour):
    for i in range(len(K)-1):
        a, b = K[i], K[i+1]
        if a[0] <= hour <= b[0]:
            t = smooth((hour - a[0]) / (b[0] - a[0]))
            def L(u, v):
                if isinstance(u, tuple): return tuple(L(p, q) for p, q in zip(u, v))
                return u + (v - u) * t
            return [L(u, v) for u, v in zip(a[1:], b[1:])]
    return list(K[-1][1:])

def frame(hour):
    exp, tint, sat, zen, hor, ccol, stars, glow = params(hour)
    tint = np.array(tint, np.float32); zen = np.array(zen, np.float32)/255; hor = np.array(hor, np.float32)/255; ccol = np.array(ccol, np.float32)/255
    # land ---------------------------------------------------------------
    # the sun walks from camera-right (morning) to camera-left (evening)
    sun = (hour - 5) / 17
    light = 1 + 0.10 * np.cos((nx - (1 - sun)) * math.pi)   # 1.1 near the lit side, 0.9 away
    # alpenglow: the first and last sun only reaches the top of the wall
    alp = math.exp(-((hour - 6.5) / 0.55) ** 2) * 1.6 + math.exp(-((hour - 18.9) / 0.6) ** 2) * 1.3
    top = np.clip(1 - yy / 640, 0, 1) ** 1.5
    light = light * (1 + alp * top[..., None] * np.array([1.0, 0.62, 0.42], np.float32))
    land = img * exp * tint * light
    l = luma(land)
    land = l[..., None] + (land - l[..., None]) * sat
    # night haze lifts the shadows a touch toward blue
    night = max(0.0, 1 - exp / 0.5)
    land = land + night * 0.035 * np.array([0.5, 0.65, 1.0], np.float32)
    # sky ----------------------------------------------------------------
    grad = zen + (hor - zen) * (ny ** 1.4)
    gx, gy = glow[1] * W, glow[2] * H
    d2 = ((xx - gx) ** 2 + (yy - gy) ** 2) / (0.42 * W) ** 2
    g = np.exp(-d2 * 2.2)[..., None] * glow[0]
    gcol = (hor * 0.55 + np.array([1.0, 0.72, 0.42], np.float32) * 0.45)
    s = grad + g * gcol * 0.9
    cl = ccol * (0.55 + 0.45 * cloud_tex) + g * 0.25 * gcol
    s = s * (1 - cloud) + cl * cloud
    # stars twinkle a little
    tw = 0.85 + 0.15 * np.sin(hour * 11.0 + 1.3)
    s = s + (star_base * star_mask * stars * tw)[..., None] * np.array([0.9, 0.95, 1.0], np.float32)
    out = land * (1 - sky) + s * sky
    # a soft bloom of the sky glow onto the rock rim at dawn/dusk
    out = np.clip(out, 0, 1)
    return (out * 255 + 0.5).astype(np.uint8)

def encode(out, width, height, crf):
    n = int(round((H1 - H0) * SEC_PER_HOUR * FPS))
    hours = [H0 + (H1 - H0) * i / (n - 1) for i in range(n)]
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [ff, '-y', '-loglevel', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', '%dx%d' % (W, H), '-r', str(FPS), '-i', '-',
           '-vf', 'scale=%d:%d:flags=lanczos' % (width, height),
           # a keyframe every half second keeps hover-scrubbing snappy
           '-c:v', 'libx264', '-preset', 'slow', '-crf', str(crf), '-g', '6', '-keyint_min', '6', '-sc_threshold', '0',
           '-pix_fmt', 'yuv420p', '-movflags', '+faststart', '-an', out]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    with Pool(max(2, os.cpu_count() // 2)) as pool:
        for i, fr in enumerate(pool.imap(frame, hours, chunksize=4)):
            p.stdin.write(fr.tobytes())
            if i % 60 == 0: print('  %s: %d / %d' % (os.path.basename(out), i, n), flush=True)
    p.stdin.close(); p.wait()
    print('wrote', out, '%.1f MB' % (os.path.getsize(out) / 1e6))

if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == 'stills':
        hours = [5, 5.8, 6.4, 7.5, 9.5, 12, 16, 18.6, 19.5, 20.3, 21.5]
        sheet = Image.new('RGB', (480*4, 270*3))
        for i, h in enumerate(hours):
            sheet.paste(Image.fromarray(frame(h)).resize((480, 270), Image.LANCZOS), ((i % 4)*480, (i // 4)*270))
        sheet.save(os.path.join(HERE, 'relight-sheet.jpg'), quality=88)
        print('wrote relight-sheet.jpg')
    else:
        encode(os.path.join(OUT, 'day.mp4'), 1600, 900, 23)
        encode(os.path.join(OUT, 'day-small.mp4'), 960, 540, 24)
